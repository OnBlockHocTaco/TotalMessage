from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from openai import OpenAI
from pydantic import BaseModel, Field


Category = Literal["people", "attention", "spam"]
CLASSIFIER_VERSION = "1"
DEFAULT_MODEL = "gpt-5.4-nano"


def _default_database() -> Path:
    configured = os.getenv("TOTALMESSAGE_DATA_DIR")
    if configured:
        return Path(configured).expanduser() / "classifications.db"
    return Path.home() / "Library" / "Application Support" / "TotalMessage" / "classifications.db"


@dataclass(frozen=True, slots=True)
class SenderProfile:
    sender_key: str
    category: Category
    confidence: float
    source: str
    reason: str
    manually_locked: bool
    last_message_hash: str | None
    model: str | None
    classifier_version: str
    updated_at: str

    def public(self) -> dict[str, Any]:
        return asdict(self)


class ClassificationResult(BaseModel):
    category: Category
    confidence: float = Field(ge=0, le=1)
    reason: str = Field(description="A short reusable reason, no more than eight words.")


class ClassificationStore:
    """Small, app-owned cache. The macOS Messages database remains read-only."""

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
            CREATE TABLE IF NOT EXISTS sender_profiles (
                sender_key TEXT PRIMARY KEY,
                category TEXT NOT NULL CHECK(category IN ('people', 'attention', 'spam')),
                confidence REAL NOT NULL,
                source TEXT NOT NULL,
                reason TEXT NOT NULL,
                manually_locked INTEGER NOT NULL DEFAULT 0,
                last_message_hash TEXT,
                model TEXT,
                classifier_version TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        return connection

    @staticmethod
    def _from_row(row: sqlite3.Row | None) -> SenderProfile | None:
        if row is None:
            return None
        return SenderProfile(
            sender_key=row["sender_key"],
            category=row["category"],
            confidence=float(row["confidence"]),
            source=row["source"],
            reason=row["reason"],
            manually_locked=bool(row["manually_locked"]),
            last_message_hash=row["last_message_hash"],
            model=row["model"],
            classifier_version=row["classifier_version"],
            updated_at=row["updated_at"],
        )

    def get(self, sender_key: str) -> SenderProfile | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM sender_profiles WHERE sender_key = ?", (sender_key,)
            ).fetchone()
        return self._from_row(row)

    def save(
        self,
        sender_key: str,
        category: Category,
        confidence: float,
        source: str,
        reason: str,
        message_hash: str | None,
        *,
        manually_locked: bool = False,
        model: str | None = None,
    ) -> SenderProfile:
        updated_at = datetime.now(UTC).isoformat()
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO sender_profiles (
                    sender_key, category, confidence, source, reason, manually_locked,
                    last_message_hash, model, classifier_version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sender_key) DO UPDATE SET
                    category = excluded.category,
                    confidence = excluded.confidence,
                    source = excluded.source,
                    reason = excluded.reason,
                    manually_locked = excluded.manually_locked,
                    last_message_hash = excluded.last_message_hash,
                    model = excluded.model,
                    classifier_version = excluded.classifier_version,
                    updated_at = excluded.updated_at
                """,
                (
                    sender_key,
                    category,
                    max(0, min(float(confidence), 1)),
                    source,
                    reason[:120],
                    int(manually_locked),
                    message_hash,
                    model,
                    CLASSIFIER_VERSION,
                    updated_at,
                ),
            )
        return self.get(sender_key)  # type: ignore[return-value]

    def unlock(self, sender_key: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM sender_profiles WHERE sender_key = ?", (sender_key,))


class MessageClassifier:
    ATTENTION_RE = re.compile(
        r"\b(?:verification|security|authentication|login|sign[- ]?in|one[- ]?time|"
        r"confirmation|ticket|boarding pass|reservation|appointment|delivery|package|"
        r"password reset|verify your|expires? in)\b",
        re.IGNORECASE,
    )
    CODE_RE = re.compile(r"\b(?:code|otp|pin)\D{0,18}\d{4,8}\b", re.IGNORECASE)
    SPAM_RE = re.compile(
        r"\b(?:% off|flash sale|free shipping|use code|donate|donation|super pac|"
        r"fundrais|rush \$?\d+|stop to (?:end|opt out)|unsubscribe|limited time|"
        r"shop now|buy now|actblue|best offer|black friday)\b",
        re.IGNORECASE,
    )

    def __init__(self, profiles: ClassificationStore, model: str | None = None) -> None:
        self.profiles = profiles
        self.model = model or os.getenv("TOTALMESSAGE_CLASSIFIER_MODEL", DEFAULT_MODEL)

    @property
    def api_configured(self) -> bool:
        return bool(os.getenv("OPENAI_API_KEY"))

    @staticmethod
    def sender_key(chat: dict[str, Any]) -> str:
        guid = str(chat.get("guid") or "").strip()
        if guid:
            return guid
        participants = ",".join(sorted(str(item) for item in chat.get("participants", [])))
        return participants or f"chat:{chat.get('id')}"

    @staticmethod
    def message_hash(chat: dict[str, Any]) -> str:
        newest = next((message for message in reversed(chat.get("messages", [])) if message.get("has_text")), None)
        value = newest.get("text", "") if newest else chat.get("preview", "")
        return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:20]

    @staticmethod
    def _context(chat: dict[str, Any]) -> tuple[str, bool, int, int]:
        messages = [message for message in chat.get("messages", []) if message.get("has_text")]
        received = [message for message in messages if not message.get("from_me")]
        sent = [message for message in messages if message.get("from_me")]
        recent = messages[-6:]
        transcript = "\n".join(
            f"{'ME' if item.get('from_me') else 'SENDER'}: {str(item.get('text', ''))[:700]}" for item in recent
        )
        return transcript, bool(sent), len(received), len(sent)

    def cached_for(self, chat: dict[str, Any]) -> SenderProfile | None:
        return self.profiles.get(self.sender_key(chat))

    def display_for(self, chat: dict[str, Any]) -> dict[str, Any]:
        profile = self.cached_for(chat)
        if profile:
            return profile.public()
        return {
            "sender_key": self.sender_key(chat),
            "category": "people",
            "confidence": 0,
            "source": "pending",
            "reason": "Not classified yet",
            "manually_locked": False,
            "last_message_hash": None,
            "model": None,
            "classifier_version": CLASSIFIER_VERSION,
            "updated_at": None,
        }

    def _rule_result(self, chat: dict[str, Any]) -> ClassificationResult | None:
        transcript, has_reply, received_count, sent_count = self._context(chat)
        incoming_text = "\n".join(
            str(message.get("text", ""))
            for message in chat.get("messages", [])[-4:]
            if not message.get("from_me")
        )
        if has_reply and sent_count >= 1 and received_count >= 1:
            return ClassificationResult(category="people", confidence=0.98, reason="You have replied")
        if self.CODE_RE.search(incoming_text):
            return ClassificationResult(category="attention", confidence=0.99, reason="Authentication code")
        if self.SPAM_RE.search(incoming_text):
            return ClassificationResult(category="spam", confidence=0.97, reason="Promotional or fundraising language")
        if self.ATTENTION_RE.search(incoming_text):
            return ClassificationResult(category="attention", confidence=0.93, reason="Useful transactional message")
        if chat.get("is_group") and transcript:
            return ClassificationResult(category="people", confidence=0.92, reason="Group conversation")
        return None

    def _llm_result(self, chat: dict[str, Any]) -> ClassificationResult:
        transcript, has_reply, received_count, sent_count = self._context(chat)
        participant_names = chat.get("participant_names") or []
        participants = chat.get("participants") or []
        known_contact = bool(participant_names and participant_names != participants)
        prompt = f"""Classify this message thread into exactly one inbox category.

PEOPLE: a genuine interpersonal conversation or someone trying to start one. Unknown senders can be PEOPLE.
ATTENTION: useful automated/transactional content such as authentication, tickets, appointments, deliveries, or requested links.
SPAM: promotional, political, fundraising, mass outreach, scams, or unwanted bulk messages.

Prefer PEOPLE when genuinely uncertain between PEOPLE and another category. Judge the purpose, not whether a human wrote it.

Metadata:
- known_contact: {known_contact}
- is_group: {bool(chat.get('is_group'))}
- user_has_replied: {has_reply}
- received_messages_in_context: {received_count}
- sent_messages_in_context: {sent_count}

Recent transcript:
{transcript or str(chat.get('preview', ''))[:1800]}
"""
        client = OpenAI()
        response = client.responses.parse(
            model=self.model,
            input=[
                {"role": "system", "content": "You are a precise private-inbox routing classifier."},
                {"role": "user", "content": prompt},
            ],
            text_format=ClassificationResult,
        )
        if response.output_parsed is None:
            raise RuntimeError("The classifier returned no structured result.")
        return response.output_parsed

    def classify(self, chat: dict[str, Any], *, force: bool = False) -> SenderProfile:
        key = self.sender_key(chat)
        current_hash = self.message_hash(chat)
        existing = self.profiles.get(key)
        if existing and existing.manually_locked:
            return existing
        if existing and not force and existing.last_message_hash == current_hash:
            return existing

        rule = self._rule_result(chat)
        if rule:
            return self.profiles.save(
                key, rule.category, rule.confidence, "rule", rule.reason, current_hash
            )

        # A stable sender profile is reused unless the latest message trips a
        # contradictory rule. This is the main cost-control path.
        if existing and not force and existing.confidence >= 0.85:
            return self.profiles.save(
                key,
                existing.category,
                existing.confidence,
                "cache",
                existing.reason,
                current_hash,
                model=existing.model,
            )

        if not self.api_configured:
            if existing:
                return existing
            return self.profiles.save(
                key, "people", 0.2, "pending", "API key not configured", current_hash
            )

        result = self._llm_result(chat)
        return self.profiles.save(
            key,
            result.category,
            result.confidence,
            "model",
            result.reason,
            current_hash,
            model=self.model,
        )

    def set_manual(self, chat: dict[str, Any], category: Category) -> SenderProfile:
        return self.profiles.save(
            self.sender_key(chat),
            category,
            1,
            "manual",
            "Chosen by you",
            self.message_hash(chat),
            manually_locked=True,
        )

