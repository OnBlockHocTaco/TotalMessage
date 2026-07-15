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
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC).isoformat()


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
                unread_count INTEGER NOT NULL DEFAULT 0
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
        self._ensure_column(connection, "messages", "source", "TEXT NOT NULL DEFAULT 'export'")
        self._ensure_column(connection, "attachments", "remote_url", "TEXT")
        return connection

    @staticmethod
    def _ensure_column(connection: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        columns = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _setting(self, key: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def status(self) -> MessengerStatus:
        try:
            with self._connect() as connection:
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
        return self._setting("owner_name")

    def web_conversation_needs_sync(self, thread_id: str, preview: str) -> bool:
        thread_key = f"web/{thread_id}"
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT c.id,
                       (SELECT text FROM messages WHERE chat_id = c.id
                        ORDER BY timestamp_ms DESC, id DESC LIMIT 1) AS latest_text
                FROM chats c
                WHERE c.thread_key = ? OR c.external_url LIKE ?
                LIMIT 1
                """,
                (thread_key, f"%/t/{thread_id}"),
            ).fetchone()
        if row is None:
            return True
        return bool(preview and preview not in str(row["latest_text"] or ""))

    def upsert_web_conversation(
        self, conversation: dict[str, Any], messages: list[dict[str, Any]]
    ) -> str:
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
        source_timestamps = [int(item.get("timestamp_ms") or 0) for item in messages]
        updated_ms = max(source_timestamps, default=0) or now_ms
        latest_from_me = bool(messages[-1].get("from_me")) if messages else False
        unread_count = int(bool(conversation.get("unread")))

        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT id, thread_key, updated_ms, latest_from_me FROM chats "
                "WHERE thread_key = ? OR external_url LIKE ? LIMIT 1",
                (thread_key, f"%/t/{thread_id}"),
            ).fetchone()
            chat_id = str(existing["id"]) if existing else hashlib.sha256(thread_key.encode()).hexdigest()[:24]
            if existing and str(existing["thread_key"]) != thread_key:
                # Match a JSON-seeded chat to its live thread without changing its public ID.
                connection.execute("UPDATE chats SET thread_key = ? WHERE id = ?", (thread_key, chat_id))
            connection.execute(
                """
                INSERT INTO chats (
                    id, thread_key, title, participants_json, updated_ms,
                    latest_from_me, external_url, imported_at, source, unread_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'web', ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    participants_json = excluded.participants_json,
                    updated_ms = CASE WHEN ? THEN MAX(chats.updated_ms, excluded.updated_ms) ELSE chats.updated_ms END,
                    latest_from_me = CASE WHEN ? THEN excluded.latest_from_me ELSE chats.latest_from_me END,
                    external_url = excluded.external_url,
                    imported_at = excluded.imported_at,
                    source = 'web',
                    unread_count = excluded.unread_count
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
                    int(bool(messages)),
                    int(bool(messages)),
                ),
            )

            duplicate_counter: dict[str, int] = {}
            for index, message in enumerate(messages):
                sender = str(message.get("sender") or ("You" if message.get("from_me") else title))
                timestamp_ms = int(message.get("timestamp_ms") or (updated_ms - len(messages) + index))
                text = str(message.get("text") or "").strip() or None
                external_id = str(message.get("external_id") or "").strip()
                signature = json.dumps(
                    [thread_id, sender, timestamp_ms if external_id else None, text],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                occurrence = duplicate_counter.get(signature, 0)
                duplicate_counter[signature] = occurrence + 1
                identity = external_id or f"{signature}:{occurrence}"
                message_id = hashlib.sha256(f"web:{thread_id}:{identity}".encode()).hexdigest()[:32]
                connection.execute(
                    """
                    INSERT INTO messages
                        (id, chat_id, sender, timestamp_ms, text, has_text, from_me, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'web')
                    ON CONFLICT(id) DO UPDATE SET
                        sender = excluded.sender,
                        timestamp_ms = excluded.timestamp_ms,
                        text = excluded.text,
                        has_text = excluded.has_text,
                        from_me = excluded.from_me,
                        source = 'web'
                    """,
                    (
                        message_id,
                        chat_id,
                        sender,
                        timestamp_ms,
                        text,
                        int(bool(text)),
                        int(bool(message.get("from_me"))),
                    ),
                )
                for attachment in message.get("attachments") or []:
                    remote_url = str(attachment.get("url") or "")
                    if not remote_url.startswith(("https://", "http://")):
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
            connection.commit()
        return chat_id

    def latest_message_id(self, chat_id: str) -> str:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id FROM messages WHERE chat_id = ? ORDER BY timestamp_ms DESC, id DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
        return str(row["id"]) if row else "0"

    def find_outgoing_message(self, chat_id: str, text: str, after_id: str | None) -> str | None:
        with self._connect() as connection:
            after = connection.execute(
                "SELECT timestamp_ms FROM messages WHERE id = ? AND chat_id = ?", (after_id, chat_id)
            ).fetchone() if after_id and after_id != "0" else None
            row = connection.execute(
                """
                SELECT id FROM messages
                WHERE chat_id = ? AND from_me = 1 AND text = ? AND timestamp_ms >= ?
                ORDER BY timestamp_ms DESC, id DESC LIMIT 1
                """,
                (chat_id, text, int(after["timestamp_ms"]) if after else 0),
            ).fetchone()
        return str(row["id"]) if row else None

    def web_chat_url(self, chat_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT external_url, source FROM chats WHERE id = ?", (chat_id,)).fetchone()
        if row is None or row["source"] != "web" or "/t/" not in row["external_url"]:
            return None
        return str(row["external_url"])

    def web_thread_id(self, chat_id: str) -> str:
        url = self.web_chat_url(chat_id) or ""
        match = re.search(r"/t/([^/?#]+)", url)
        return match.group(1) if match else ""

    def chat_title(self, chat_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT title FROM chats WHERE id = ?", (chat_id,)).fetchone()
        return str(row["title"]) if row else None

    def sync_cursor(self) -> str:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT (SELECT COUNT(*) FROM chats) AS chats,
                       (SELECT COUNT(*) FROM messages) AS messages,
                       COALESCE((SELECT MAX(imported_at) FROM chats), '') AS imported_at
                """
            ).fetchone()
        return f"{row['chats']}:{row['messages']}:{row['imported_at']}"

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
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT c.*,
                       (SELECT text FROM messages WHERE chat_id = c.id
                        ORDER BY timestamp_ms DESC, id DESC LIMIT 1) AS preview_text
                FROM chats c
                ORDER BY updated_ms DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (max(1, min(limit, 1000)), max(0, offset)),
            ).fetchall()
        result = []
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
                    "preview": preview,
                    "updated_at": _iso(row["updated_ms"]),
                    "service": "Messenger export" if snapshot else "Messenger",
                    "participants": participants,
                    "participant_names": participants,
                    "is_group": len(participants) > 2,
                    "unread_count": int(row["unread_count"]),
                    "is_unread": bool(row["unread_count"]),
                    "needs_reply": not bool(row["latest_from_me"]),
                    "external_url": row["external_url"],
                    "snapshot": snapshot,
                }
            )
        return result

    def get_chat(self, chat_id: str, limit: int = 100, offset: int = 0) -> dict[str, Any] | None:
        with self._connect() as connection:
            chat_row = connection.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
            if chat_row is None:
                return None
            page_limit = max(1, min(limit, 500))
            rows = connection.execute(
                """
                SELECT * FROM messages WHERE chat_id = ?
                ORDER BY timestamp_ms DESC, id DESC LIMIT ? OFFSET ?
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
            "preview": messages[-1]["text"] if messages else "Messenger conversation",
            "updated_at": _iso(chat_row["updated_ms"]),
            "service": "Messenger export" if snapshot else "Messenger",
            "participants": participants,
            "participant_names": participants,
            "is_group": len(participants) > 2,
            "unread_count": int(chat_row["unread_count"]),
            "is_unread": bool(chat_row["unread_count"]),
            "needs_reply": not bool(chat_row["latest_from_me"]),
            "external_url": chat_row["external_url"],
            "snapshot": snapshot,
            "messages": messages,
            "has_more": len(rows) > page_limit,
            "next_offset": max(0, offset) + len(page_rows),
        }

    def attachment_file(self, attachment_id: int) -> tuple[Path, str, str] | None:
        with self._connect() as connection:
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
