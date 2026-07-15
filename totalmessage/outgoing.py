from __future__ import annotations

import os
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal


OutgoingState = Literal["sending", "confirmed", "failed"]


def _default_database() -> Path:
    configured = os.getenv("TOTALMESSAGE_DATA_DIR")
    root = Path(configured).expanduser() if configured else (
        Path.home() / "Library" / "Application Support" / "TotalMessage"
    )
    return root / "outgoing.db"


@dataclass(frozen=True, slots=True)
class OutgoingRecord:
    request_id: str
    chat_id: str
    text: str
    state: OutgoingState
    baseline_message_id: str
    message_id: str | int | None
    error: str | None
    created_at: str
    updated_at: str

    def public(self) -> dict[str, Any]:
        result = asdict(self)
        result.pop("text")
        result.pop("baseline_message_id")
        return result


class IdempotencyConflict(RuntimeError):
    """Raised when a request ID is reused for different message content."""


class OutgoingStore:
    """Persistent state for retry-safe sends; Apple's Messages DB stays read-only."""

    def __init__(self, database: Path | None = None) -> None:
        self.database = database or _default_database()
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS outgoing_messages (
                request_id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL,
                text TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('sending', 'confirmed', 'failed')),
                baseline_message_id TEXT NOT NULL,
                message_id TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        return connection

    @staticmethod
    def _record(row: sqlite3.Row) -> OutgoingRecord:
        return OutgoingRecord(
            request_id=row["request_id"],
            chat_id=str(row["chat_id"]),
            text=row["text"],
            state=row["state"],
            baseline_message_id=str(row["baseline_message_id"]),
            message_id=(
                int(row["message_id"])
                if row["message_id"] is not None and str(row["message_id"]).isdigit()
                else (str(row["message_id"]) if row["message_id"] is not None else None)
            ),
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def begin(
        self, request_id: str, chat_id: str, text: str, baseline_message_id: str
    ) -> tuple[OutgoingRecord, bool]:
        """Create a sending record, or return the prior attempt for this request ID."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM outgoing_messages WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is not None:
                record = self._record(row)
                if record.chat_id != chat_id or record.text != text:
                    raise IdempotencyConflict(
                        "That send request ID was already used for a different message."
                    )
                return record, False

            now = datetime.now(UTC).isoformat()
            connection.execute(
                """
                INSERT INTO outgoing_messages (
                    request_id, chat_id, text, state, baseline_message_id,
                    message_id, error, created_at, updated_at
                ) VALUES (?, ?, ?, 'sending', ?, NULL, NULL, ?, ?)
                """,
                (request_id, chat_id, text, baseline_message_id, now, now),
            )
            row = connection.execute(
                "SELECT * FROM outgoing_messages WHERE request_id = ?", (request_id,)
            ).fetchone()
            return self._record(row), True

    def transition(
        self,
        request_id: str,
        state: Literal["confirmed", "failed"],
        *,
        message_id: str | int | None = None,
        error: str | None = None,
    ) -> OutgoingRecord:
        with self._lock, self._connect() as connection:
            now = datetime.now(UTC).isoformat()
            connection.execute(
                """
                UPDATE outgoing_messages
                SET state = ?, message_id = ?, error = ?, updated_at = ?
                WHERE request_id = ? AND state = 'sending'
                """,
                (state, message_id, error, now, request_id),
            )
            row = connection.execute(
                "SELECT * FROM outgoing_messages WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                raise KeyError(request_id)
            return self._record(row)
