from __future__ import annotations

import hashlib
import mimetypes
import os
import plistlib
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .contacts import ContactBook


APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=UTC)
DEFAULT_DB_PATH = Path.home() / "Library" / "Messages" / "chat.db"


class MessagesPermissionError(RuntimeError):
    """Raised when macOS has not allowed this process to read Messages."""


class SendMessageError(RuntimeError):
    """Raised when Messages could not send an outgoing message."""


@dataclass(frozen=True, slots=True)
class StoreStatus:
    connected: bool
    mode: str
    detail: str


def _apple_time(value: int | float | None) -> str | None:
    if not value:
        return None
    # Newer Messages databases store nanoseconds; older versions used seconds.
    seconds = float(value) / 1_000_000_000 if abs(float(value)) > 10_000_000_000 else float(value)
    return (APPLE_EPOCH + timedelta(seconds=seconds)).isoformat()


def _initials(label: str) -> str:
    pieces = [piece for piece in label.replace("@", " ").replace("+", " ").split() if piece]
    if not pieces:
        return "?"
    return "".join(piece[0].upper() for piece in pieces[:2])


def _typedstream_integer(data: bytes, offset: int) -> tuple[int, int] | None:
    """Read the compact integer used for byte-string lengths in typedstreams."""
    if offset >= len(data):
        return None
    marker = data[offset]
    if marker <= 0x7F:
        return marker, offset + 1
    sizes = {0x81: 2, 0x82: 4, 0x83: 8}
    size = sizes.get(marker)
    if size is None or offset + 1 + size > len(data):
        return None
    start = offset + 1
    return int.from_bytes(data[start : start + size], "little", signed=False), start + size


def _decode_typedstream_string(data: bytes) -> str | None:
    """Extract the backing NSString from an NSArchiver attributed string."""
    class_offset = data.find(b"NSString")
    if class_offset < 0:
        class_offset = data.find(b"NSMutableString")
    if class_offset < 0:
        return None

    # NSArchiver writes the NSString as a typed byte array (the '+' token),
    # followed by a compact byte count and UTF-8 data.
    search_start = class_offset + len(b"NSString")
    type_offset = data.find(b"+", search_start, min(len(data), search_start + 32))
    if type_offset < 0:
        return None
    decoded_length = _typedstream_integer(data, type_offset + 1)
    if decoded_length is None:
        return None
    length, text_offset = decoded_length
    if length < 0 or text_offset + length > len(data):
        return None
    try:
        return data[text_offset : text_offset + length].decode("utf-8")
    except UnicodeDecodeError:
        return None


def _plist_uid(value: Any) -> int | None:
    if isinstance(value, plistlib.UID):
        return value.data
    if isinstance(value, dict) and isinstance(value.get("CF$UID"), int):
        return value["CF$UID"]
    return None


def _decode_keyed_string(data: bytes) -> str | None:
    """Resolve NSString from an NSKeyedArchiver attributed string."""
    try:
        archive = plistlib.loads(data)
    except (plistlib.InvalidFileException, ValueError, TypeError, OverflowError):
        return None
    if not isinstance(archive, dict) or archive.get("$archiver") != "NSKeyedArchiver":
        return None
    objects = archive.get("$objects")
    top = archive.get("$top")
    if not isinstance(objects, list) or not isinstance(top, dict):
        return None
    root_index = _plist_uid(top.get("root"))
    if root_index is None or not 0 <= root_index < len(objects):
        return None
    root = objects[root_index]
    if not isinstance(root, dict):
        return None
    string_index = _plist_uid(root.get("NSString"))
    if string_index is None or not 0 <= string_index < len(objects):
        return None
    value = objects[string_index]
    return value if isinstance(value, str) else None


def decode_attributed_body(value: bytes | memoryview | None) -> str | None:
    """Decode message text stored in Apple's archived attributedBody column."""
    if value is None:
        return None
    data = bytes(value)
    if data.startswith(b"bplist00"):
        return _decode_keyed_string(data)
    if data.startswith(b"\x04\x0bstreamtyped"):
        return _decode_typedstream_string(data)
    return None


class IMessageStore:
    def __init__(self, database: Path | None = None, contacts: ContactBook | None = None) -> None:
        configured = os.getenv("IMESSAGE_DB_PATH")
        self.database = Path(configured).expanduser() if configured else (database or DEFAULT_DB_PATH)
        # Tests and imported databases should not unexpectedly request access
        # to the user's address book. The normal app store enables it.
        self.contacts = contacts or ContactBook(enabled=database is None and configured is None)

    def _connect(self) -> sqlite3.Connection:
        if not self.database.exists():
            raise MessagesPermissionError(f"Messages database was not found at {self.database}.")
        try:
            connection = sqlite3.connect(f"file:{self.database}?mode=ro", uri=True, timeout=2)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            return connection
        except (sqlite3.Error, PermissionError) as error:
            raise MessagesPermissionError(
                "macOS blocked access to Messages. Give your terminal Full Disk Access, then restart TotalMessage."
            ) from error

    def status(self) -> StoreStatus:
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1 FROM chat LIMIT 1").fetchone()
        except (sqlite3.Error, PermissionError, MessagesPermissionError) as error:
            return StoreStatus(False, "demo", str(error))
        return StoreStatus(True, "imessage", "Connected to your local Messages library.")

    def chat_row_id(self, guid: str) -> int | None:
        """Resolve a stable Messages GUID to its private SQLite row ID."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT ROWID AS id FROM chat WHERE guid = ?", (guid,)
            ).fetchone()
        return int(row["id"]) if row is not None else None

    def sync_cursor(self) -> str:
        """Return an opaque version for inbox polling.

        The cursor includes message growth and conversation read markers. Its
        representation belongs to this adapter and is not interpreted by the API.
        """
        with self._connect() as connection:
            chat_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(chat)").fetchall()
            }
            row = connection.execute(
                """
                SELECT (SELECT COALESCE(MAX(ROWID), 0) FROM message) AS message_id,
                       (SELECT COUNT(*) FROM message) AS message_count,
                       (SELECT COALESCE(MAX(ROWID), 0) FROM chat) AS chat_id
                """
            ).fetchone()
            read_rows = (
                connection.execute(
                    "SELECT ROWID, last_read_message_timestamp FROM chat ORDER BY ROWID"
                ).fetchall()
                if "last_read_message_timestamp" in chat_columns
                else []
            )
        read_state = "|".join(
            f"{item['ROWID']}:{item['last_read_message_timestamp'] or 0}" for item in read_rows
        )
        read_version = hashlib.sha256(read_state.encode()).hexdigest()[:16]
        return f"{row['message_id']}:{row['message_count']}:{row['chat_id']}:{read_version}"

    def list_chats(
        self, limit: int = 60, offset: int = 0, chat_id: int | None = None
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            chat_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(chat)").fetchall()
            }
            if "last_read_message_timestamp" in chat_columns:
                unread_count_sql = """
                    CASE
                        WHEN m.is_from_me = 0
                         AND m.date > COALESCE(c.last_read_message_timestamp, 0) THEN 1
                        ELSE 0
                    END
                """
            else:
                # Older/imported schemas may not have Apple's conversation-level
                # read marker. Never add up stale historical is_read values there.
                unread_count_sql = """
                    CASE
                        WHEN m.is_from_me = 0 AND COALESCE(m.is_read, 1) = 0 THEN 1
                        ELSE 0
                    END
                """
            ranked_filter = "WHERE cmj.chat_id = ?" if chat_id is not None else ""
            parameters: list[Any] = [chat_id] if chat_id is not None else []
            parameters.extend(
                [chat_id, chat_id, max(1, min(limit, 1000)), max(0, offset)]
            )
            rows = connection.execute(
                f"""
                WITH ranked AS (
                    SELECT cmj.chat_id, m.ROWID AS message_id,
                           ROW_NUMBER() OVER (
                               PARTITION BY cmj.chat_id
                               ORDER BY m.date DESC, m.ROWID DESC
                           ) AS message_rank
                    FROM chat_message_join cmj
                    JOIN message m ON m.ROWID = cmj.message_id
                    {ranked_filter}
                ), participants AS (
                    SELECT chj.chat_id, COUNT(*) AS participant_count,
                           GROUP_CONCAT(h.id, ', ') AS handles
                    FROM chat_handle_join chj
                    JOIN handle h ON h.ROWID = chj.handle_id
                    GROUP BY chj.chat_id
                )
                SELECT c.ROWID AS id, c.guid, c.display_name, c.chat_identifier,
                       COALESCE(p.participant_count, 0) AS participant_count,
                       p.handles, m.text, m.attributedBody, m.date, m.is_from_me, m.service,
                       {unread_count_sql} AS unread_count
                FROM ranked l
                JOIN chat c ON c.ROWID = l.chat_id
                JOIN message m ON m.ROWID = l.message_id
                LEFT JOIN participants p ON p.chat_id = c.ROWID
                WHERE l.message_rank = 1
                  AND (? IS NULL OR c.ROWID = ?)
                ORDER BY m.date DESC, m.ROWID DESC
                LIMIT ?
                OFFSET ?
                """,
                parameters,
            ).fetchall()

        chats: list[dict[str, Any]] = []
        for row in rows:
            handles = [part.strip() for part in (row["handles"] or "").split(",") if part.strip()]
            participant_names = [self.contacts.resolve(handle) or handle for handle in handles]
            if row["display_name"]:
                title = row["display_name"]
            elif len(participant_names) == 1:
                title = participant_names[0]
            elif participant_names:
                title = ", ".join(participant_names[:3])
            else:
                title = row["chat_identifier"]
            title = title or "Unknown conversation"
            text = row["text"] or decode_attributed_body(row["attributedBody"])
            preview = text or "Attachment or rich message"
            if row["is_from_me"]:
                preview = f"You: {preview}"
            chats.append(
                {
                    "id": row["id"],
                    "guid": row["guid"],
                    "title": title,
                    "initials": _initials(title),
                    "avatar_url": (
                        self.contacts.avatar(handles[0]) if len(handles) == 1 else None
                    ),
                    "preview": preview,
                    "updated_at": _apple_time(row["date"]),
                    "service": row["service"] or "iMessage",
                    "participants": handles,
                    "participant_names": participant_names,
                    "is_group": len(handles) > 1,
                    "unread_count": int(row["unread_count"]),
                    "is_unread": bool(row["unread_count"]),
                    "needs_reply": not bool(row["is_from_me"]),
                }
            )
        return chats

    def get_chat(self, chat_id: int, limit: int = 100, offset: int = 0) -> dict[str, Any] | None:
        chats = self.list_chats(1, chat_id=chat_id)
        chat = chats[0] if chats else None
        if chat is None:
            return None

        page_limit = max(1, min(limit, 500))
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT m.ROWID AS id, m.guid, m.text, m.attributedBody, m.date, m.is_from_me,
                       m.is_read, m.service, h.id AS sender
                FROM chat_message_join cmj
                JOIN message m ON m.ROWID = cmj.message_id
                LEFT JOIN handle h ON h.ROWID = m.handle_id
                WHERE cmj.chat_id = ?
                ORDER BY m.date DESC, m.ROWID DESC
                LIMIT ?
                OFFSET ?
                """,
                (chat_id, page_limit + 1, max(0, offset)),
            ).fetchall()

            message_ids = [int(row["id"]) for row in rows[:page_limit]]
            attachments_by_message = self._attachments_for_messages(connection, message_ids)

        has_more = len(rows) > page_limit
        rows = rows[:page_limit]
        messages = []
        for row in reversed(rows):
            text = row["text"] or decode_attributed_body(row["attributedBody"])
            messages.append(
                {
                    "id": row["id"],
                    "guid": row["guid"],
                    "text": text or "Attachment or rich message",
                    "has_text": bool(text),
                    "sent_at": _apple_time(row["date"]),
                    "from_me": bool(row["is_from_me"]),
                    "is_read": bool(row["is_read"]),
                    "sender": self.contacts.resolve(row["sender"]) or row["sender"],
                    "sender_address": row["sender"],
                    "service": row["service"] or "iMessage",
                    "attachments": attachments_by_message.get(int(row["id"]), []),
                }
            )
        return {
            **chat,
            "messages": messages,
            "has_more": has_more,
            "next_offset": max(0, offset) + len(rows),
        }

    @staticmethod
    def _attachments_for_messages(
        connection: sqlite3.Connection, message_ids: list[int]
    ) -> dict[int, list[dict[str, Any]]]:
        if not message_ids:
            return {}
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if not {"attachment", "message_attachment_join"}.issubset(tables):
            return {}

        attachment_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(attachment)").fetchall()
        }
        filename_sql = "a.filename" if "filename" in attachment_columns else "NULL"
        mime_sql = "a.mime_type" if "mime_type" in attachment_columns else "NULL"
        name_sql = "a.transfer_name" if "transfer_name" in attachment_columns else "NULL"
        placeholders = ",".join("?" for _ in message_ids)
        rows = connection.execute(
            f"""
            SELECT maj.message_id, a.ROWID AS id, {filename_sql} AS filename,
                   {mime_sql} AS mime_type, {name_sql} AS transfer_name
            FROM message_attachment_join maj
            JOIN attachment a ON a.ROWID = maj.attachment_id
            WHERE maj.message_id IN ({placeholders})
            ORDER BY a.ROWID
            """,
            message_ids,
        ).fetchall()

        result: dict[int, list[dict[str, Any]]] = {}
        image_extensions = {".avif", ".gif", ".heic", ".heif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
        for row in rows:
            filename = row["filename"] or ""
            mime_type = row["mime_type"] or mimetypes.guess_type(filename)[0] or "application/octet-stream"
            name = row["transfer_name"] or Path(filename).name or "Attachment"
            is_image = mime_type.startswith("image/") or Path(filename).suffix.lower() in image_extensions
            attachment = {
                "id": int(row["id"]),
                "name": name,
                "mime_type": mime_type,
                "is_image": is_image,
                "url": f"/api/attachments/{int(row['id'])}",
            }
            result.setdefault(int(row["message_id"]), []).append(attachment)
        return result

    def attachment_file(self, attachment_id: int) -> tuple[Path, str, str] | None:
        """Return a safe local attachment path without exposing it through chat JSON."""
        with self._connect() as connection:
            tables = {
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "attachment" not in tables:
                return None
            columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(attachment)").fetchall()
            }
            if "filename" not in columns:
                return None
            mime_sql = "mime_type" if "mime_type" in columns else "NULL AS mime_type"
            name_sql = "transfer_name" if "transfer_name" in columns else "NULL AS transfer_name"
            row = connection.execute(
                f"SELECT filename, {mime_sql}, {name_sql} FROM attachment WHERE ROWID = ?",
                (attachment_id,),
            ).fetchone()
        if row is None or not row["filename"]:
            return None

        raw_path = Path(os.path.expanduser(row["filename"]))
        path = raw_path if raw_path.is_absolute() else self.database.parent / raw_path
        try:
            resolved = path.resolve(strict=True)
            allowed_root = (self.database.parent / "Attachments").resolve(strict=True)
            resolved.relative_to(allowed_root)
        except (FileNotFoundError, OSError, ValueError):
            return None
        mime_type = row["mime_type"] or mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
        name = row["transfer_name"] or resolved.name
        return resolved, mime_type, name

    def latest_message_id(self, chat_id: int) -> int:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COALESCE(MAX(m.ROWID), 0) AS message_id
                FROM chat_message_join cmj
                JOIN message m ON m.ROWID = cmj.message_id
                WHERE cmj.chat_id = ?
                """,
                (chat_id,),
            ).fetchone()
        return int(row["message_id"])

    def find_outgoing_message(self, chat_id: int, text: str, after_message_id: int) -> int | None:
        """Find the exact outgoing text added to this chat after a send began."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT m.ROWID AS id, m.text, m.attributedBody
                FROM chat_message_join cmj
                JOIN message m ON m.ROWID = cmj.message_id
                WHERE cmj.chat_id = ? AND m.ROWID > ? AND m.is_from_me = 1
                ORDER BY m.ROWID
                """,
                (chat_id, after_message_id),
            ).fetchall()
        for row in rows:
            candidate = row["text"] or decode_attributed_body(row["attributedBody"])
            if candidate == text:
                return int(row["id"])
        return None

    def wait_for_outgoing_message(
        self,
        chat_id: int,
        text: str,
        after_message_id: int,
        *,
        timeout: float = 8,
        interval: float = 0.25,
    ) -> int | None:
        deadline = time.monotonic() + max(0, timeout)
        while True:
            message_id = self.find_outgoing_message(chat_id, text, after_message_id)
            if message_id is not None:
                return message_id
            if time.monotonic() >= deadline:
                return None
            time.sleep(interval)

    def send(self, chat_id: int, text: str) -> None:
        chat = self.get_chat(chat_id, 1)
        if chat is None:
            raise SendMessageError("Conversation not found.")
        if not chat["guid"]:
            raise SendMessageError("This conversation has no Messages chat identifier.")

        script = """
        on run argv
            set chatIdentifier to item 1 of argv
            set messageText to item 2 of argv
            tell application "Messages"
                set targetChat to first chat whose id is chatIdentifier
                send messageText to targetChat
            end tell
        end run
        """
        try:
            result = subprocess.run(
                ["osascript", "-e", script, chat["guid"], text],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SendMessageError("Messages did not respond while sending.") from error
        if result.returncode:
            detail = result.stderr.strip() or "Messages rejected the send request."
            raise SendMessageError(detail)
