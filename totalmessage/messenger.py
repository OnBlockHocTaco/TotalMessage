from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import stat
import threading
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterable


class MessengerImportError(RuntimeError):
    """Raised when a Messenger export cannot be safely imported."""


@dataclass(frozen=True, slots=True)
class MessengerStatus:
    connected: bool
    mode: str
    detail: str


@dataclass(frozen=True, slots=True)
class ImportResult:
    chats: int
    messages: int
    attachments: int
    owner_name: str
    source: str

    def public(self) -> dict[str, Any]:
        return {
            "chats": self.chats,
            "messages": self.messages,
            "attachments": self.attachments,
            "owner_name": self.owner_name,
            "source": self.source,
        }


def _default_data_dir() -> Path:
    configured = os.getenv("TOTALMESSAGE_DATA_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / "Library" / "Application Support" / "TotalMessage"


def _repair_meta_text(value: Any) -> Any:
    """Repair the UTF-8-as-Latin-1 strings used by older Meta JSON exports."""
    if isinstance(value, str):
        try:
            candidate = value.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return value
        suspicious = ("\u00c2", "\u00c3", "\u00e2", "\u00f0")
        return candidate if any(marker in value for marker in suspicious) else value
    if isinstance(value, list):
        return [_repair_meta_text(item) for item in value]
    if isinstance(value, dict):
        return {key: _repair_meta_text(item) for key, item in value.items()}
    return value


def _initials(label: str) -> str:
    pieces = [piece for piece in re.split(r"[\s@+]+", label) if piece]
    return "".join(piece[0].upper() for piece in pieces[:2]) or "?"


def _iso(timestamp_ms: int | None) -> str | None:
    if not timestamp_ms:
        return None
    normalized = _normalize_timestamp_ms(timestamp_ms)
    try:
        return datetime.fromtimestamp(normalized / 1000, tz=UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _is_group_conversation(
    row: sqlite3.Row, participants: list[str], owner_name: str | None
) -> bool:
    """Recognize groups from export participants or live message senders."""
    self_names = {"you", "me"}
    if owner_name:
        self_names.add(owner_name.strip().casefold())
    other_participants = {
        str(name).strip().casefold()
        for name in participants
        if str(name).strip() and str(name).strip().casefold() not in self_names
    }
    if len(other_participants) > 1:
        return True
    if str(row["source"]) != "web":
        return False
    # Live Messenger does not expose its participant list in the inbox row.
    # A named group is still identifiable when multiple people have spoken, or
    # when a message sender differs from the conversation's group title.
    return bool(row["incoming_sender_count"] > 1 or row["has_non_title_sender"])


def _normalize_timestamp_ms(value: Any) -> int:
    """Normalize rendered seconds/microseconds to milliseconds without rejecting test fixtures."""
    try:
        timestamp = int(float(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0
    # Messenger sometimes renders Unix seconds or microseconds depending on
    # which React surface supplied the accessibility timestamp.
    if 1_000_000_000 <= timestamp < 100_000_000_000:
        timestamp *= 1000
    while timestamp > 4_102_444_800_000:  # 2100-01-01 in milliseconds
        timestamp //= 1000
    return timestamp


def _valid_web_attachments(items: Any) -> list[dict[str, Any]]:
    """Keep durable message media while rejecting Messenger UI chrome."""
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        name = str(item.get("name") or "Messenger attachment").strip()
        if not _is_web_media_url(url) or url in seen:
            continue
        lowered = f"{name} {url[:512]}".casefold()
        # Meta's CDN uses the `-1` image class for profile photos. Those images
        # sit inside incoming message rows as sender chrome, not message media.
        is_profile_photo = bool(re.search(r"/v/t\d+\.\d+-1/", url, re.IGNORECASE))
        is_ui_image = bool(
            re.search(r"\b(?:avatar|profile picture|profile photo|contact photo)\b", lowered)
            or "emoji" in lowered
        )
        if is_profile_photo or is_ui_image:
            continue
        seen.add(url)
        result.append({**item, "url": url, "name": name})
    return result


def _is_web_media_url(url: str) -> bool:
    if url.startswith(("https://", "http://")):
        return True
    # Messenger renders encrypted-history photos as in-memory raster data
    # URLs. Keep only bounded, non-SVG image formats safe for an <img> source.
    return len(url) <= 15_000_000 and bool(
        re.match(r"^data:image/(?:jpeg|png|webp|gif|avif);base64,", url, re.IGNORECASE)
    )


def _safe_member(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise MessengerImportError(f"Unsafe path in Messenger archive: {name}")
    return path


class MessengerStore:
    """Local, normalized index of Meta's Messenger JSON export.

    The export is copied beneath TotalMessage's data directory. The SQLite index
    contains only normalized metadata and paths to those local export files.
    """

    ATTACHMENT_KEYS = ("photos", "videos", "audio_files", "files", "gifs")
    WEB_CAPTURE_VERSION = "8"

    def __init__(self, database: Path | None = None, imports_dir: Path | None = None) -> None:
        data_dir = _default_data_dir()
        self.database = database or data_dir / "messenger.db"
        self.imports_dir = imports_dir or data_dir / "messenger-imports"
        self._lock = threading.RLock()

    def _connect(self) -> sqlite3.Connection:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS import_roots (
                path TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY,
                thread_key TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                participants_json TEXT NOT NULL,
                updated_ms INTEGER NOT NULL,
                latest_from_me INTEGER NOT NULL,
                external_url TEXT NOT NULL,
                imported_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'export',
                unread_count INTEGER NOT NULL DEFAULT 0,
                history_exhausted INTEGER NOT NULL DEFAULT 0,
                avatar_url TEXT
            );
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                sender TEXT,
                timestamp_ms INTEGER NOT NULL,
                text TEXT,
                has_text INTEGER NOT NULL,
                from_me INTEGER NOT NULL,
                source TEXT NOT NULL DEFAULT 'export',
                capture_order INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(chat_id) REFERENCES chats(id)
            );
            CREATE INDEX IF NOT EXISTS messages_chat_time
                ON messages(chat_id, timestamp_ms DESC, id DESC);
            CREATE TABLE IF NOT EXISTS attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                path TEXT NOT NULL,
                name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                is_image INTEGER NOT NULL,
                remote_url TEXT,
                UNIQUE(message_id, path)
            );
            """
        )
        self._ensure_column(connection, "chats", "source", "TEXT NOT NULL DEFAULT 'export'")
        self._ensure_column(connection, "chats", "unread_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(connection, "chats", "history_exhausted", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(connection, "chats", "avatar_url", "TEXT")
        self._ensure_column(connection, "messages", "source", "TEXT NOT NULL DEFAULT 'export'")
        self._ensure_column(connection, "messages", "capture_order", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(connection, "attachments", "remote_url", "TEXT")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS messages_chat_sequence "
            "ON messages(chat_id, timestamp_ms DESC, capture_order DESC, id DESC)"
        )
        capture_version = connection.execute(
            "SELECT value FROM settings WHERE key = 'web_capture_version'"
        ).fetchone()
        if capture_version is None or str(capture_version[0]) != self.WEB_CAPTURE_VERSION:
            # Extractor upgrades are additive. Existing captures remain visible
            # until corrected rows with the same Messenger IDs replace them.
            connection.execute(
                "UPDATE chats SET history_exhausted = 0 WHERE source = 'web'"
            )
            max_plausible_timestamp = int(datetime.now(UTC).timestamp() * 1000) + 86_400_000
            connection.execute(
                """
                UPDATE chats SET
                    updated_ms = COALESCE(
                        (SELECT timestamp_ms FROM messages
                         WHERE chat_id = chats.id
                           AND (timestamp_ms < 1000000000000 OR timestamp_ms <= ?)
                         ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1),
                        updated_ms
                    ),
                    latest_from_me = COALESCE(
                        (SELECT from_me FROM messages
                         WHERE chat_id = chats.id
                           AND (timestamp_ms < 1000000000000 OR timestamp_ms <= ?)
                         ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1),
                        latest_from_me
                    )
                WHERE source = 'web'
                """,
                (max_plausible_timestamp, max_plausible_timestamp),
            )
            connection.execute(
                "INSERT INTO settings(key, value) VALUES ('web_capture_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (self.WEB_CAPTURE_VERSION,),
            )
            connection.commit()
        return connection

    @staticmethod
    def _ensure_column(connection: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        columns = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _setting(self, key: str) -> str | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def status(self) -> MessengerStatus:
        try:
            with self._lock, self._connect() as connection:
                count = int(connection.execute("SELECT COUNT(*) FROM chats").fetchone()[0])
        except (sqlite3.Error, OSError) as error:
            return MessengerStatus(False, "messenger", f"Messenger index unavailable: {error}")
        if not count:
            return MessengerStatus(
                False,
                "messenger",
                "Ready for your Messenger JSON export.",
            )
        owner = self._setting("owner_name") or "your account"
        return MessengerStatus(True, "messenger", f"{count} Messenger chats imported for {owner}.")

    def owner_name(self) -> str | None:
        try:
            return self._setting("owner_name")
        except (sqlite3.Error, OSError):
            return None

    def cache_present(self) -> bool:
        """Report cache artifacts without opening a possibly corrupt database."""
        return self.imports_dir.exists() or any(
            path.exists()
            for path in (
                self.database,
                Path(f"{self.database}-wal"),
                Path(f"{self.database}-shm"),
                Path(f"{self.database}-journal"),
            )
        )

    def web_conversation_needs_sync(self, thread_id: str, preview: str) -> bool:
        thread_key = f"web/{thread_id}"
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT c.id,
                       (SELECT text FROM messages WHERE chat_id = c.id
                        ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1) AS latest_text
                FROM chats c
                WHERE c.thread_key = ? OR c.external_url LIKE ?
                LIMIT 1
                """,
                (thread_key, f"%/t/{thread_id}"),
            ).fetchone()
        if row is None:
            return True
        normalized = re.sub(r"^(?:you:\s*|you sent\s+)", "", preview, flags=re.IGNORECASE)
        latest = str(row["latest_text"] or "")
        if not latest:
            return True
        return bool(normalized and normalized not in latest and latest not in normalized)

    def delete_cache(self) -> dict[str, int | bool]:
        """Permanently discard every normalized Messenger row and copied import."""
        counts = {"chats": 0, "messages": 0, "attachments": 0}
        with self._lock:
            if self.database.exists():
                try:
                    with self._connect() as connection:
                        for table in counts:
                            counts[table] = int(
                                connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                            )
                except (sqlite3.Error, OSError):
                    # A corrupt database is still removable. Counts are only
                    # informational and must never prevent a destructive reset.
                    pass

            imports_deleted = self.imports_dir.exists()
            if imports_deleted:
                shutil.rmtree(self.imports_dir)

            database_deleted = self.database.exists()
            sidecars = (
                Path(f"{self.database}-wal"),
                Path(f"{self.database}-shm"),
                Path(f"{self.database}-journal"),
            )
            for path in (self.database, *sidecars):
                path.unlink(missing_ok=True)

        return {
            **counts,
            "database_deleted": database_deleted,
            "imports_deleted": imports_deleted,
        }

    def upsert_web_conversation(
        self,
        conversation: dict[str, Any],
        messages: list[dict[str, Any]],
        *,
        history_exhausted: bool | None = None,
        publish_if_empty: bool = True,
    ) -> str | None:
        """Merge the currently rendered Messenger thread into the normalized cache."""
        thread_id = str(conversation.get("thread_id") or "").strip()
        if not thread_id:
            raise MessengerImportError("Messenger returned a conversation without a thread ID.")
        thread_key = f"web/{thread_id}"
        external_url = f"https://www.messenger.com/t/{thread_id}"
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        now = datetime.now(UTC).isoformat()
        title = str(conversation.get("title") or "Messenger conversation").strip()
        participants = [title]
        # Timestamps read from a message's accessibility label are authoritative.
        # A thread-list time such as "6:00 PM" is only a guess at today's date,
        # and must not make an old conversation look new.
        max_plausible_timestamp = now_ms + 86_400_000
        verified_messages: list[dict[str, Any]] = []
        source_timestamps = []
        for item in messages:
            timestamp_ms = _normalize_timestamp_ms(item.get("timestamp_ms"))
            plausible = timestamp_ms < 1_000_000_000_000 or timestamp_ms <= max_plausible_timestamp
            attachments = _valid_web_attachments(item.get("attachments"))
            has_content = bool(str(item.get("text") or "").strip() or attachments)
            if (
                timestamp_ms > 0
                and plausible
                and not item.get("timestamp_is_fallback")
                and has_content
            ):
                verified_messages.append({**item, "attachments": attachments})
                source_timestamps.append(timestamp_ms)
        conversation_timestamp = _normalize_timestamp_ms(conversation.get("timestamp_ms"))
        updated_ms = (
            max(source_timestamps)
            if source_timestamps
            else conversation_timestamp
        ) or now_ms
        latest_from_me = (
            bool(verified_messages[-1].get("from_me"))
            if verified_messages
            else bool(conversation.get("from_me"))
        )
        unread_count = int(bool(conversation.get("unread")))
        avatar_url = str(conversation.get("avatar_url") or "").strip() or None
        if avatar_url and not _is_web_media_url(avatar_url):
            avatar_url = None

        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT id, thread_key, updated_ms, latest_from_me, history_exhausted FROM chats "
                "WHERE thread_key = ? OR external_url LIKE ? LIMIT 1",
                (thread_key, f"%/t/{thread_id}"),
            ).fetchone()
            if not verified_messages and not publish_if_empty:
                # A live scan is allowed to discover a thread, but it must not
                # publish or mutate that thread until at least one message has
                # a real calendar timestamp. This keeps guessed sidebar dates
                # from briefly appearing in the inbox and moving later.
                return None
            chat_id = str(existing["id"]) if existing else hashlib.sha256(thread_key.encode()).hexdigest()[:24]
            if existing and str(existing["thread_key"]) != thread_key:
                # Match a JSON-seeded chat to its live thread without changing its public ID.
                connection.execute("UPDATE chats SET thread_key = ? WHERE id = ?", (thread_key, chat_id))
            connection.execute(
                """
                INSERT INTO chats (
                    id, thread_key, title, participants_json, updated_ms,
                    latest_from_me, external_url, imported_at, source, unread_count,
                    history_exhausted, avatar_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'web', ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    participants_json = excluded.participants_json,
                    updated_ms = CASE WHEN ? THEN excluded.updated_ms ELSE chats.updated_ms END,
                    latest_from_me = CASE WHEN ? THEN excluded.latest_from_me ELSE chats.latest_from_me END,
                    external_url = excluded.external_url,
                    imported_at = excluded.imported_at,
                    source = 'web',
                    unread_count = excluded.unread_count,
                    avatar_url = COALESCE(excluded.avatar_url, chats.avatar_url),
                    history_exhausted = CASE WHEN ? THEN excluded.history_exhausted ELSE chats.history_exhausted END
                """,
                (
                    chat_id,
                    thread_key,
                    title,
                    json.dumps(participants, ensure_ascii=False),
                    updated_ms,
                    int(latest_from_me),
                    external_url,
                    now,
                    unread_count,
                    int(history_exhausted) if history_exhausted is not None else 0,
                    avatar_url,
                    int(bool(source_timestamps)),
                    int(bool(verified_messages)),
                    int(history_exhausted is not None),
                ),
            )

            if existing and not verified_messages:
                # Existing summaries always come from their accepted message
                # rows. A later sidebar scan may update unread/title metadata,
                # but can neither promote nor demote the chat's real date.
                connection.execute(
                    """
                    UPDATE chats SET
                        updated_ms = COALESCE(
                            (SELECT timestamp_ms FROM messages
                             WHERE chat_id = ?
                               AND (timestamp_ms < 1000000000000 OR timestamp_ms <= ?)
                             ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1),
                            updated_ms
                        ),
                        latest_from_me = COALESCE(
                            (SELECT from_me FROM messages
                             WHERE chat_id = ?
                               AND (timestamp_ms < 1000000000000 OR timestamp_ms <= ?)
                             ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1),
                            latest_from_me
                        )
                    WHERE id = ?
                    """,
                    (
                        chat_id,
                        max_plausible_timestamp,
                        chat_id,
                        max_plausible_timestamp,
                        chat_id,
                    ),
                )

            duplicate_counter: dict[str, int] = {}
            for index, message in enumerate(verified_messages):
                sender = str(message.get("sender") or ("You" if message.get("from_me") else title))
                timestamp_ms = _normalize_timestamp_ms(message.get("timestamp_ms"))
                text = str(message.get("text") or "").strip() or None
                external_id = str(message.get("external_id") or "").strip()
                attachment_urls = sorted(
                    str(item.get("url") or "") for item in message.get("attachments") or []
                )
                signature = json.dumps(
                    [thread_id, sender, timestamp_ms, text, attachment_urls],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                occurrence = duplicate_counter.get(signature, 0)
                duplicate_counter[signature] = occurrence + 1
                identity = external_id or f"{signature}:{occurrence}"
                message_id = hashlib.sha256(f"web:{thread_id}:{identity}".encode()).hexdigest()[:32]
                try:
                    capture_order = int(message.get("capture_order", index))
                except (TypeError, ValueError, OverflowError):
                    capture_order = index
                # Messenger may replace the provisional data-message-id on a
                # freshly sent bubble with its canonical server ID. The DOM
                # position and normalized message fields remain unchanged, so
                # remove the provisional row before inserting the canonical
                # one. Capture order keeps genuinely repeated messages sent in
                # the same minute distinct.
                alias_rows = connection.execute(
                    """
                    SELECT id FROM messages
                    WHERE chat_id = ? AND source = 'web' AND id != ?
                      AND sender IS ? AND timestamp_ms = ? AND text IS ?
                      AND from_me = ? AND capture_order = ?
                    """,
                    (
                        chat_id,
                        message_id,
                        sender,
                        timestamp_ms,
                        text,
                        int(bool(message.get("from_me"))),
                        capture_order,
                    ),
                ).fetchall()
                alias_ids = [str(row["id"]) for row in alias_rows]
                if alias_ids:
                    placeholders = ",".join("?" for _ in alias_ids)
                    connection.execute(
                        f"DELETE FROM attachments WHERE message_id IN ({placeholders})",
                        alias_ids,
                    )
                    connection.execute(
                        f"DELETE FROM messages WHERE id IN ({placeholders})",
                        alias_ids,
                    )
                connection.execute(
                    """
                    INSERT INTO messages
                        (id, chat_id, sender, timestamp_ms, text, has_text, from_me, source, capture_order)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'web', ?)
                    ON CONFLICT(id) DO UPDATE SET
                        sender = excluded.sender,
                        timestamp_ms = excluded.timestamp_ms,
                        text = excluded.text,
                        has_text = excluded.has_text,
                        from_me = excluded.from_me,
                        source = 'web',
                        capture_order = excluded.capture_order
                    """,
                    (
                        message_id,
                        chat_id,
                        sender,
                        timestamp_ms,
                        text,
                        int(bool(text)),
                        int(bool(message.get("from_me"))),
                        capture_order,
                    ),
                )
                # A browser recapture is authoritative for remote media on this
                # message. Remove expired URLs and any profile-photo artifacts
                # written by older extractors before inserting the clean set.
                connection.execute(
                    "DELETE FROM attachments WHERE message_id = ? AND remote_url IS NOT NULL",
                    (message_id,),
                )
                for attachment in message.get("attachments") or []:
                    remote_url = str(attachment.get("url") or "")
                    if not _is_web_media_url(remote_url):
                        continue
                    name = str(attachment.get("name") or "Messenger attachment")
                    mime_type = str(attachment.get("mime_type") or "application/octet-stream")
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO attachments
                            (message_id, path, name, mime_type, is_image, remote_url)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            message_id,
                            f"remote:{hashlib.sha256(remote_url.encode()).hexdigest()}",
                            name,
                            mime_type,
                            int(bool(attachment.get("is_image"))),
                            remote_url,
                        ),
                    )
            if verified_messages:
                # The conversation summary is derived from committed message
                # rows, never from Messenger's abbreviated thread-list clock.
                # The whole upsert is one SQLite transaction, so the chat and
                # its final timestamp become visible together.
                connection.execute(
                    """
                    UPDATE chats
                    SET updated_ms = COALESCE(
                            (SELECT timestamp_ms FROM messages
                             WHERE chat_id = chats.id
                               AND (timestamp_ms < 1000000000000 OR timestamp_ms <= ?)
                             ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1),
                            updated_ms
                        ),
                        latest_from_me = COALESCE(
                            (SELECT from_me FROM messages
                             WHERE chat_id = chats.id
                               AND (timestamp_ms < 1000000000000 OR timestamp_ms <= ?)
                             ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1),
                            latest_from_me
                        )
                    WHERE id = ?
                    """,
                    (max_plausible_timestamp, max_plausible_timestamp, chat_id),
                )
            connection.commit()
        return chat_id

    def web_message_count(self, chat_id: str) -> int:
        with self._lock, self._connect() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM messages WHERE chat_id = ? AND source = 'web'",
                    (chat_id,),
                ).fetchone()[0]
            )

    def web_chat_count(self) -> int:
        with self._lock, self._connect() as connection:
            return int(
                connection.execute("SELECT COUNT(*) FROM chats WHERE source = 'web'").fetchone()[0]
            )

    def latest_message_id(self, chat_id: str) -> str:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT id FROM messages WHERE chat_id = ? "
                "ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
        return str(row["id"]) if row else "0"

    def find_outgoing_message(self, chat_id: str, text: str, after_id: str | None) -> str | None:
        with self._lock, self._connect() as connection:
            after = connection.execute(
                "SELECT timestamp_ms FROM messages WHERE id = ? AND chat_id = ?", (after_id, chat_id)
            ).fetchone() if after_id and after_id != "0" else None
            row = connection.execute(
                """
                SELECT id FROM messages
                WHERE chat_id = ? AND from_me = 1 AND text = ? AND timestamp_ms >= ?
                ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1
                """,
                (chat_id, text, int(after["timestamp_ms"]) if after else 0),
            ).fetchone()
        return str(row["id"]) if row else None

    def web_chat_url(self, chat_id: str) -> str | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT external_url, source FROM chats WHERE id = ?", (chat_id,)).fetchone()
        if row is None or row["source"] != "web" or "/t/" not in row["external_url"]:
            return None
        return str(row["external_url"])

    def web_chat_context(self, chat_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT title, updated_ms, external_url, unread_count, source, history_exhausted "
                "FROM chats WHERE id = ?",
                (chat_id,),
            ).fetchone()
        if row is None or row["source"] != "web" or "/t/" not in row["external_url"]:
            return None
        match = re.search(r"/t/([^/?#]+)", str(row["external_url"]))
        if match is None:
            return None
        return {
            "thread_id": match.group(1),
            "href": str(row["external_url"]),
            "title": str(row["title"]),
            "timestamp_ms": int(row["updated_ms"]),
            "unread": bool(row["unread_count"]),
            "history_exhausted": bool(row["history_exhausted"]),
        }

    def web_thread_id(self, chat_id: str) -> str:
        url = self.web_chat_url(chat_id) or ""
        match = re.search(r"/t/([^/?#]+)", url)
        return match.group(1) if match else ""

    def web_chat_id_for_thread(self, thread_id: str) -> str | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT id FROM chats WHERE thread_key = ? OR external_url LIKE ? LIMIT 1",
                (f"web/{thread_id}", f"%/t/{thread_id}"),
            ).fetchone()
        return str(row["id"]) if row else None

    def chat_title(self, chat_id: str) -> str | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT title FROM chats WHERE id = ?", (chat_id,)).fetchone()
        return str(row["title"]) if row else None

    def sync_cursor(self) -> str:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT (SELECT COUNT(*) FROM chats) AS chats,
                       (SELECT COUNT(*) FROM messages) AS messages,
                       COALESCE((SELECT MAX(updated_ms) FROM chats), 0) AS updated_ms,
                       COALESCE((SELECT SUM(unread_count) FROM chats), 0) AS unread
                """
            ).fetchone()
        return f"{row['chats']}:{row['messages']}:{row['updated_ms']}:{row['unread']}"

    def import_path(self, source: Path, owner_name: str) -> ImportResult:
        source = source.expanduser().resolve()
        owner_name = owner_name.strip()
        if not owner_name:
            raise MessengerImportError("Enter your Facebook profile name so sent messages can be identified.")
        if not source.exists():
            raise MessengerImportError(f"Messenger export not found: {source}")

        if source.is_dir():
            root = source
            source_label = str(source)
        elif zipfile.is_zipfile(source):
            root = self._extract_archive(source)
            source_label = source.name
        else:
            raise MessengerImportError("Choose the ZIP file from Messenger's data download.")

        result = self._index_export(root, owner_name, source_label)
        if not result.chats:
            raise MessengerImportError(
                "No Messenger JSON conversations were found. Download Messenger data in JSON format and try again."
            )
        return result

    def _extract_archive(self, source: Path) -> Path:
        import_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
        destination = self.imports_dir / import_id
        destination.mkdir(parents=True, exist_ok=False)
        try:
            with zipfile.ZipFile(source) as archive:
                members = archive.infolist()
                if len(members) > 300_000:
                    raise MessengerImportError("Messenger archive contains too many files to import safely.")
                total_size = sum(member.file_size for member in members)
                if total_size > 50 * 1024**3:
                    raise MessengerImportError("Messenger archive expands beyond the 50 GB safety limit.")
                for member in members:
                    relative = _safe_member(member.filename)
                    mode = member.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        raise MessengerImportError("Messenger archive contains an unsupported symbolic link.")
                    target = destination.joinpath(*relative.parts)
                    if member.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source_file, target.open("wb") as target_file:
                        shutil.copyfileobj(source_file, target_file, length=1024 * 1024)
        except Exception:
            shutil.rmtree(destination, ignore_errors=True)
            raise
        return destination

    @staticmethod
    def _json_files(root: Path) -> Iterable[Path]:
        for path in root.rglob("*.json"):
            name = path.name.lower()
            if name == "message.json" or re.fullmatch(r"message_\d+\.json", name):
                yield path

    @staticmethod
    def _thread_key(root: Path, path: Path, document: dict[str, Any]) -> str:
        explicit = document.get("thread_path")
        if isinstance(explicit, str) and explicit:
            return explicit.strip("/")
        relative = path.relative_to(root)
        parts = list(relative.parts[:-1])
        for marker in ("inbox", "archived_threads", "filtered_threads", "message_requests"):
            if marker in parts:
                return "/".join(parts[parts.index(marker) :])
        return "/".join(parts) or str(document.get("title") or "unknown")

    @staticmethod
    def _external_url(thread_key: str) -> str:
        match = re.search(r"_(\d{5,})$", thread_key.rstrip("/"))
        return f"https://www.messenger.com/t/{match.group(1)}" if match else "https://www.messenger.com/"

    @staticmethod
    def _attachment_items(message: dict[str, Any]) -> Iterable[dict[str, Any]]:
        for key in MessengerStore.ATTACHMENT_KEYS:
            value = message.get(key)
            if isinstance(value, list):
                yield from (item for item in value if isinstance(item, dict))
        sticker = message.get("sticker")
        if isinstance(sticker, dict):
            yield sticker

    @staticmethod
    def _resolve_attachment(root: Path, json_path: Path, uri: str) -> Path | None:
        relative = PurePosixPath(uri.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            return None
        candidates = [root.joinpath(*relative.parts), json_path.parent.joinpath(*relative.parts)]
        json_relative = json_path.relative_to(root)
        if "messages" in relative.parts and "messages" in json_relative.parts:
            prefix = json_relative.parts[: json_relative.parts.index("messages")]
            message_suffix = relative.parts[relative.parts.index("messages") :]
            candidates.append(root.joinpath(*prefix, *message_suffix))
        for candidate in candidates:
            try:
                resolved = candidate.resolve(strict=True)
                resolved.relative_to(root.resolve())
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                return resolved
        return None

    def _index_export(self, root: Path, owner_name: str, source_label: str) -> ImportResult:
        now = datetime.now(UTC).isoformat()
        owner_key = owner_name.casefold()
        chat_ids: set[str] = set()
        message_ids: set[str] = set()
        attachment_count = 0

        with self._lock, self._connect() as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "INSERT OR IGNORE INTO import_roots(path) VALUES (?)",
                (str(root.resolve()),),
            )
            for json_path in self._json_files(root):
                try:
                    raw = json.loads(json_path.read_text(encoding="utf-8-sig"))
                except (OSError, UnicodeError, json.JSONDecodeError):
                    continue
                document = _repair_meta_text(raw)
                if not isinstance(document, dict) or not isinstance(document.get("messages"), list):
                    continue
                thread_key = self._thread_key(root, json_path, document)
                chat_id = hashlib.sha256(thread_key.encode()).hexdigest()[:24]
                participants = [
                    str(item.get("name")).strip()
                    for item in document.get("participants", [])
                    if isinstance(item, dict) and item.get("name")
                ]
                title = str(document.get("title") or ", ".join(participants) or "Messenger conversation")
                messages = [item for item in document["messages"] if isinstance(item, dict)]
                if not messages:
                    continue

                latest = max(messages, key=lambda item: int(item.get("timestamp_ms") or 0))
                updated_ms = int(latest.get("timestamp_ms") or 0)
                latest_from_me = str(latest.get("sender_name") or "").casefold() == owner_key
                connection.execute(
                    """
                    INSERT INTO chats (
                        id, thread_key, title, participants_json, updated_ms,
                        latest_from_me, external_url, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        title = excluded.title,
                        participants_json = excluded.participants_json,
                        updated_ms = MAX(chats.updated_ms, excluded.updated_ms),
                        latest_from_me = CASE
                            WHEN excluded.updated_ms >= chats.updated_ms THEN excluded.latest_from_me
                            ELSE chats.latest_from_me
                        END,
                        external_url = excluded.external_url,
                        imported_at = excluded.imported_at
                    """,
                    (
                        chat_id,
                        thread_key,
                        title,
                        json.dumps(participants, ensure_ascii=False),
                        updated_ms,
                        int(latest_from_me),
                        self._external_url(thread_key),
                        now,
                    ),
                )
                chat_ids.add(chat_id)

                duplicate_counter: dict[str, int] = {}
                for message in messages:
                    sender = str(message.get("sender_name") or "Unknown")
                    timestamp_ms = int(message.get("timestamp_ms") or 0)
                    content = message.get("content")
                    share = message.get("share")
                    shared_link = share.get("link") if isinstance(share, dict) else None
                    text = str(content) if content is not None else (str(shared_link) if shared_link else None)
                    attachment_uris = [
                        str(item.get("uri"))
                        for item in self._attachment_items(message)
                        if item.get("uri")
                    ]
                    signature = json.dumps(
                        [chat_id, sender, timestamp_ms, text, attachment_uris],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    occurrence = duplicate_counter.get(signature, 0)
                    duplicate_counter[signature] = occurrence + 1
                    message_id = hashlib.sha256(f"{signature}:{occurrence}".encode()).hexdigest()[:32]
                    from_me = sender.casefold() == owner_key
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO messages
                            (id, chat_id, sender, timestamp_ms, text, has_text, from_me)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (message_id, chat_id, sender, timestamp_ms, text, int(bool(text)), int(from_me)),
                    )
                    message_ids.add(message_id)

                    for item in self._attachment_items(message):
                        uri = item.get("uri")
                        if not isinstance(uri, str):
                            continue
                        attachment_path = self._resolve_attachment(root, json_path, uri)
                        if attachment_path is None:
                            continue
                        mime_type = (
                            str(item.get("mime_type"))
                            if item.get("mime_type")
                            else mimetypes.guess_type(attachment_path.name)[0] or "application/octet-stream"
                        )
                        cursor = connection.execute(
                            """
                            INSERT OR IGNORE INTO attachments
                                (message_id, path, name, mime_type, is_image)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                message_id,
                                str(attachment_path),
                                attachment_path.name,
                                mime_type,
                                int(mime_type.startswith("image/")),
                            ),
                        )
                        if cursor.rowcount:
                            attachment_count += 1

            connection.execute(
                "INSERT INTO settings(key, value) VALUES ('owner_name', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (owner_name,),
            )
            connection.execute(
                "INSERT INTO settings(key, value) VALUES ('last_source', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (source_label,),
            )
            connection.commit()

        return ImportResult(len(chat_ids), len(message_ids), attachment_count, owner_name, source_label)

    def list_chats(self, limit: int = 60, offset: int = 0) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT c.*,
                       (SELECT text FROM messages WHERE chat_id = c.id
                        ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT 1) AS preview_text,
                       (SELECT COUNT(DISTINCT LOWER(sender)) FROM messages
                        WHERE chat_id = c.id AND from_me = 0
                          AND sender IS NOT NULL AND TRIM(sender) != '') AS incoming_sender_count,
                       EXISTS(
                           SELECT 1 FROM messages
                           WHERE chat_id = c.id AND from_me = 0
                             AND sender IS NOT NULL AND TRIM(sender) != ''
                             AND LOWER(TRIM(sender)) != LOWER(TRIM(c.title))
                       ) AS has_non_title_sender
                FROM chats c
                ORDER BY updated_ms DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (max(1, min(limit, 1000)), max(0, offset)),
            ).fetchall()
        result = []
        owner = self.owner_name()
        for row in rows:
            participants = json.loads(row["participants_json"])
            preview = row["preview_text"] or "Attachment or Messenger activity"
            if row["latest_from_me"]:
                preview = f"You: {preview}"
            snapshot = row["source"] != "web"
            result.append(
                {
                    "id": row["id"],
                    "guid": row["id"],
                    "title": row["title"],
                    "initials": _initials(row["title"]),
                    "avatar_url": row["avatar_url"],
                    "preview": preview,
                    "updated_at": _iso(row["updated_ms"]),
                    "service": "Messenger export" if snapshot else "Messenger",
                    "participants": participants,
                    "participant_names": participants,
                    "is_group": _is_group_conversation(row, participants, owner),
                    "unread_count": int(row["unread_count"]),
                    "is_unread": bool(row["unread_count"]),
                    "needs_reply": not bool(row["latest_from_me"]),
                    "external_url": row["external_url"],
                    "snapshot": snapshot,
                }
            )
        return result

    def get_chat(self, chat_id: str, limit: int = 100, offset: int = 0) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            chat_row = connection.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(DISTINCT LOWER(sender)) FROM messages
                        WHERE chat_id = c.id AND from_me = 0
                          AND sender IS NOT NULL AND TRIM(sender) != '') AS incoming_sender_count,
                       EXISTS(
                           SELECT 1 FROM messages
                           WHERE chat_id = c.id AND from_me = 0
                             AND sender IS NOT NULL AND TRIM(sender) != ''
                             AND LOWER(TRIM(sender)) != LOWER(TRIM(c.title))
                       ) AS has_non_title_sender
                FROM chats c
                WHERE c.id = ?
                """,
                (chat_id,),
            ).fetchone()
            if chat_row is None:
                return None
            page_limit = max(1, min(limit, 500))
            rows = connection.execute(
                """
                SELECT * FROM messages WHERE chat_id = ?
                ORDER BY timestamp_ms DESC, capture_order DESC, id DESC LIMIT ? OFFSET ?
                """,
                (chat_id, page_limit + 1, max(0, offset)),
            ).fetchall()
            page_rows = rows[:page_limit]
            if page_rows:
                placeholders = ",".join("?" for _ in page_rows)
                attachment_rows = connection.execute(
                    f"SELECT * FROM attachments WHERE message_id IN ({placeholders}) ORDER BY id",
                    [row["id"] for row in page_rows],
                ).fetchall()
            else:
                attachment_rows = []
        attachments: dict[str, list[dict[str, Any]]] = {}
        for item in attachment_rows:
            attachments.setdefault(item["message_id"], []).append(
                {
                    "id": item["id"],
                    "name": item["name"],
                    "mime_type": item["mime_type"],
                    "is_image": bool(item["is_image"]),
                    "url": item["remote_url"] or f"/api/providers/messenger/attachments/{item['id']}",
                }
            )
        participants = json.loads(chat_row["participants_json"])
        owner = self.owner_name()
        snapshot = chat_row["source"] != "web"
        messages = []
        for row in reversed(page_rows):
            text = row["text"] or "Attachment or Messenger activity"
            messages.append(
                {
                    "id": row["id"],
                    "guid": row["id"],
                    "text": text,
                    "has_text": bool(row["has_text"]),
                    "sent_at": _iso(row["timestamp_ms"]),
                    "sequence": int(row["capture_order"]),
                    "from_me": bool(row["from_me"]),
                    "is_read": True,
                    "sender": row["sender"],
                    "sender_address": row["sender"],
                    "service": "Messenger",
                    "attachments": attachments.get(row["id"], []),
                }
            )
        return {
            "id": chat_row["id"],
            "guid": chat_row["id"],
            "title": chat_row["title"],
            "initials": _initials(chat_row["title"]),
            "avatar_url": chat_row["avatar_url"],
            "preview": messages[-1]["text"] if messages else "Messenger conversation",
            "updated_at": _iso(chat_row["updated_ms"]),
            "service": "Messenger export" if snapshot else "Messenger",
            "participants": participants,
            "participant_names": participants,
            "is_group": _is_group_conversation(chat_row, participants, owner),
            "unread_count": int(chat_row["unread_count"]),
            "is_unread": bool(chat_row["unread_count"]),
            "needs_reply": not bool(chat_row["latest_from_me"]),
            "external_url": chat_row["external_url"],
            "snapshot": snapshot,
            "messages": messages,
            "has_more": len(rows) > page_limit,
            "local_has_more": len(rows) > page_limit,
            "remote_has_more": chat_row["source"] == "web" and not bool(chat_row["history_exhausted"]),
            "next_offset": max(0, offset) + len(page_rows),
        }

    def attachment_file(self, attachment_id: int) -> tuple[Path, str, str] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
            roots = [Path(item["path"]) for item in connection.execute("SELECT path FROM import_roots")]
        if row is None:
            return None
        if row["remote_url"]:
            return None
        try:
            path = Path(row["path"]).resolve(strict=True)
        except OSError:
            return None
        if not any(_is_beneath(path, root) for root in roots):
            return None
        return path, row["mime_type"], row["name"]


def _is_beneath(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True
