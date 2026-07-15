from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any


NOW = datetime.now(UTC)


def _stamp(minutes_ago: int) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


DEMO_CHATS: list[dict[str, Any]] = [
    {
        "id": -1,
        "guid": "demo-family",
        "title": "Family",
        "initials": "FA",
        "preview": "Mom: Dinner Sunday?",
        "updated_at": _stamp(5),
        "service": "iMessage",
        "participants": ["Mom", "Dad"],
        "is_group": True,
        "messages": [
            {"id": -11, "text": "Dinner Sunday?", "sent_at": _stamp(12), "from_me": False, "sender": "Mom", "service": "iMessage", "has_text": True, "is_read": True},
            {"id": -12, "text": "I can make it! What time?", "sent_at": _stamp(8), "from_me": True, "sender": None, "service": "iMessage", "has_text": True, "is_read": True},
            {"id": -13, "text": "How about 6:30?", "sent_at": _stamp(5), "from_me": False, "sender": "Mom", "service": "iMessage", "has_text": True, "is_read": True},
        ],
    },
    {
        "id": -2,
        "guid": "demo-maya",
        "title": "Maya Chen",
        "initials": "MC",
        "preview": "The photos turned out so well!",
        "updated_at": _stamp(47),
        "service": "iMessage",
        "participants": ["maya@example.com"],
        "is_group": False,
        "messages": [
            {"id": -21, "text": "Made it home — thanks for such a fun weekend.", "sent_at": _stamp(56), "from_me": True, "sender": None, "service": "iMessage", "has_text": True, "is_read": True},
            {"id": -22, "text": "The photos turned out so well!", "sent_at": _stamp(47), "from_me": False, "sender": "Maya", "service": "iMessage", "has_text": True, "is_read": True},
        ],
    },
    {
        "id": -3,
        "guid": "demo-alex",
        "title": "Alex Rivera",
        "initials": "AR",
        "preview": "You: Yep, I'll take a look tonight.",
        "updated_at": _stamp(180),
        "service": "iMessage",
        "participants": ["+15555550123"],
        "is_group": False,
        "messages": [
            {"id": -31, "text": "Can you look over the trip plan when you get a chance?", "sent_at": _stamp(192), "from_me": False, "sender": "Alex", "service": "iMessage", "has_text": True, "is_read": True},
            {"id": -32, "text": "Yep, I'll take a look tonight.", "sent_at": _stamp(180), "from_me": True, "sender": None, "service": "iMessage", "has_text": True, "is_read": True},
        ],
    },
    {
        "id": -4,
        "guid": "demo-security",
        "title": "AWS",
        "initials": "AW",
        "preview": "Your verification code is 482193. It expires in 10 minutes.",
        "updated_at": _stamp(22),
        "service": "SMS",
        "participants": ["262966"],
        "participant_names": ["262966"],
        "is_group": False,
        "messages": [
            {"id": -41, "text": "Your verification code is 482193. It expires in 10 minutes.", "sent_at": _stamp(22), "from_me": False, "sender": "AWS", "service": "SMS", "has_text": True, "is_read": False},
        ],
    },
    {
        "id": -5,
        "guid": "demo-tickets",
        "title": "Luma",
        "initials": "LU",
        "preview": "RSVP reminder — your event starts tomorrow. View your ticket: luma.link/ticket",
        "updated_at": _stamp(95),
        "service": "SMS",
        "participants": ["+15555550991"],
        "participant_names": ["Luma"],
        "is_group": False,
        "messages": [
            {"id": -51, "text": "RSVP reminder — your event starts tomorrow. View your ticket: luma.link/ticket", "sent_at": _stamp(95), "from_me": False, "sender": "Luma", "service": "SMS", "has_text": True, "is_read": True},
        ],
    },
    {
        "id": -6,
        "guid": "demo-myprotein",
        "title": "Myprotein",
        "initials": "MY",
        "preview": "50% off + free shipping! Use code 50FREE. Shop now.",
        "updated_at": _stamp(260),
        "service": "SMS",
        "participants": ["+15555550777"],
        "participant_names": ["Myprotein"],
        "is_group": False,
        "messages": [
            {"id": -61, "text": "Best offer of the season — 50% off + free shipping! Use code 50FREE. Shop now: myprotein.attn.tv/deal", "sent_at": _stamp(260), "from_me": False, "sender": "Myprotein", "service": "SMS", "has_text": True, "is_read": True},
        ],
    },
]


def list_demo_chats() -> list[dict[str, Any]]:
    chats = []
    for chat in DEMO_CHATS:
        summary = {key: value for key, value in chat.items() if key != "messages"}
        unread_count = sum(
            1 for message in chat["messages"] if not message["from_me"] and not message["is_read"]
        )
        summary.update(
            unread_count=unread_count,
            is_unread=unread_count > 0,
            needs_reply=not chat["messages"][-1]["from_me"],
        )
        chats.append(summary)
    return chats


def get_demo_chat(chat_id: int, limit: int | None = None, offset: int = 0) -> dict[str, Any] | None:
    chat = next((chat for chat in DEMO_CHATS if chat["id"] == chat_id), None)
    if chat is None:
        return None
    summary = next(item for item in list_demo_chats() if item["id"] == chat_id)
    page_limit = max(1, limit or len(chat["messages"]))
    end = max(0, len(chat["messages"]) - max(0, offset))
    start = max(0, end - page_limit)
    messages = chat["messages"][start:end]
    return {
        **summary,
        "messages": messages,
        "has_more": start > 0,
        "next_offset": max(0, offset) + len(messages),
    }
