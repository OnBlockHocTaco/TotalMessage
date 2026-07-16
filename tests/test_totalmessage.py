from __future__ import annotations

import sqlite3
import plistlib
import subprocess
import json
import zipfile
from base64 import b64decode
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from totalmessage.app import app
from totalmessage.classification import ClassificationStore, MessageClassifier
from totalmessage.contacts import ContactBook, normalize_address
from totalmessage.imessage import IMessageStore, decode_attributed_body
from totalmessage.messenger import MessengerImportError, MessengerStore, _normalize_timestamp_ms
from totalmessage.messenger_browser import (
    MessengerBrowser,
    MessengerBrowserError,
    MessengerRateLimitError,
    _MESSAGE_EXTRACTOR,
    _SCROLL_MESSAGE_TO_BOTTOM,
    _SCROLL_MESSAGE_HISTORY,
    _THREAD_IDENTITY_EXTRACTOR,
)
from totalmessage.providers import MessengerProvider
from totalmessage.outgoing import OutgoingStore


TYPEDSTREAM_MESSAGE = b64decode(
    "BAtzdHJlYW10eXBlZIHoA4QBQISEhBJOU0F0dHJpYnV0ZWRTdHJpbmcAhIQITlNPYmplY3QAhZKEhIQITlNTdHJpbmcBlIQBKyBTeW50aGV0aWMgaGVsbG8g8J+OiQpzZWNvbmQgbGluZYaEAmlJAR6ShISEDE5TRGljdGlvbmFyeQCUhAFpAIaG"
)


@pytest.fixture(autouse=True)
def isolate_default_messenger_store(tmp_path: Path, monkeypatch) -> None:
    """Keep API tests independent from a developer's real Messenger cache."""
    monkeypatch.setattr(
        "totalmessage.app.messenger_store",
        MessengerStore(tmp_path / "default-messenger.db", tmp_path / "default-imports"),
    )


def make_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE chat (
            ROWID INTEGER PRIMARY KEY, guid TEXT, display_name TEXT, chat_identifier TEXT,
            last_read_message_timestamp INTEGER DEFAULT 0
        );
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
        CREATE TABLE message (
            ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT, date INTEGER, is_from_me INTEGER,
            is_read INTEGER, service TEXT, handle_id INTEGER, attributedBody BLOB
        );
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        INSERT INTO chat VALUES (1, 'iMessage;-;friend@example.com', NULL, 'friend@example.com', 0);
        INSERT INTO handle VALUES (1, 'friend@example.com');
        INSERT INTO chat_handle_join VALUES (1, 1);
        INSERT INTO message VALUES (1, 'message-1', 'Hello', 700000000000000000, 0, 1, 'iMessage', 1, NULL);
        INSERT INTO message VALUES (2, 'message-2', 'Hi there', 700000060000000000, 1, 1, 'iMessage', NULL, NULL);
        INSERT INTO chat_message_join VALUES (1, 1);
        INSERT INTO chat_message_join VALUES (1, 2);
        """
    )
    connection.commit()
    connection.close()


def test_store_reads_chats_and_messages(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    store = IMessageStore(database)

    assert store.status().connected is True
    chats = store.list_chats()
    assert chats[0]["title"] == "friend@example.com"
    assert chats[0]["preview"] == "You: Hi there"
    assert chats[0]["is_unread"] is False
    assert chats[0]["needs_reply"] is False

    chat = store.get_chat(1)
    assert chat is not None
    assert [message["text"] for message in chat["messages"]] == ["Hello", "Hi there"]
    assert chat["messages"][1]["from_me"] is True
    assert chat["has_more"] is False


def test_imessage_group_messages_include_each_incoming_sender(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE chat SET display_name = 'Weekend plans' WHERE ROWID = 1")
        connection.execute("INSERT INTO handle VALUES (2, 'second@example.com')")
        connection.execute("INSERT INTO chat_handle_join VALUES (1, 2)")
        connection.execute(
            "INSERT INTO message VALUES (3, 'message-3', 'I can come', ?, 0, 1, 'iMessage', 2, NULL)",
            (700000120000000000,),
        )
        connection.execute("INSERT INTO chat_message_join VALUES (1, 3)")

    chat = IMessageStore(database).get_chat(1)

    assert chat is not None
    assert chat["is_group"] is True
    assert [message["sender"] for message in chat["messages"] if not message["from_me"]] == [
        "friend@example.com",
        "second@example.com",
    ]


def test_store_reports_unread_and_reply_states(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    connection = sqlite3.connect(database)
    connection.execute("UPDATE message SET is_read = 0 WHERE ROWID = 1")
    connection.execute("DELETE FROM chat_message_join WHERE message_id = 2")
    connection.commit()
    connection.close()

    chat = IMessageStore(database).list_chats()[0]
    assert chat["unread_count"] == 1
    assert chat["is_unread"] is True
    assert chat["needs_reply"] is True


def test_store_counts_only_messages_after_chat_read_marker(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    connection = sqlite3.connect(database)
    connection.execute("DELETE FROM chat_message_join WHERE message_id = 2")
    connection.execute("UPDATE chat SET last_read_message_timestamp = 700000000000000000")
    connection.execute(
        "INSERT INTO message VALUES (3, 'message-3', 'Actually unread', 700000030000000000, 0, 0, 'iMessage', 1, NULL)"
    )
    connection.execute("INSERT INTO chat_message_join VALUES (1, 3)")
    connection.commit()
    connection.close()

    chat = IMessageStore(database).list_chats()[0]
    assert chat["unread_count"] == 1
    assert chat["is_unread"] is True


def test_store_ignores_latest_incoming_message_before_read_marker(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    connection = sqlite3.connect(database)
    connection.execute("DELETE FROM chat_message_join WHERE message_id = 2")
    connection.execute("UPDATE chat SET last_read_message_timestamp = 700000000000000000")
    connection.commit()
    connection.close()

    chat = IMessageStore(database).list_chats()[0]
    assert chat["unread_count"] == 0
    assert chat["is_unread"] is False


def test_chat_history_paginates_older_messages(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    store = IMessageStore(database)

    newest = store.get_chat(1, limit=1)
    older = store.get_chat(1, limit=1, offset=1)

    assert newest is not None and older is not None
    assert [message["text"] for message in newest["messages"]] == ["Hi there"]
    assert newest["has_more"] is True
    assert [message["text"] for message in older["messages"]] == ["Hello"]
    assert older["has_more"] is False


def test_contact_book_normalizes_and_resolves_addresses() -> None:
    contacts = ContactBook(
        ttl_seconds=300,
        loader=lambda: {
            normalize_address("+1 (760) 557-9095"): "Kai Newkirk",
            normalize_address("Maya@Example.com"): "Maya Chen",
        },
    )

    assert normalize_address("tel:+1 760-557-9095") == "7605579095"
    assert contacts.resolve("+17605579095") == "Kai Newkirk"
    assert contacts.resolve("maya@example.com") == "Maya Chen"


def test_store_uses_contact_names_without_changing_recipient(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    connection = sqlite3.connect(database)
    connection.execute("UPDATE handle SET id = '+17605579095' WHERE ROWID = 1")
    connection.commit()
    connection.close()
    contacts = ContactBook(loader=lambda: {"7605579095": "Kai Newkirk"})

    store = IMessageStore(database, contacts=contacts)
    chat = store.list_chats()[0]
    assert chat["title"] == "Kai Newkirk"
    assert chat["participants"] == ["+17605579095"]
    assert chat["participant_names"] == ["Kai Newkirk"]


def test_chat_preview_uses_latest_date_not_highest_rowid(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    connection = sqlite3.connect(database)
    connection.execute(
        "INSERT INTO message VALUES (99, 'old-message', 'Older despite its ID', 1, 0, 1, 'iMessage', 1, NULL)"
    )
    connection.execute("INSERT INTO chat_message_join VALUES (1, 99)")
    connection.commit()
    connection.close()

    store = IMessageStore(database)
    assert store.list_chats()[0]["preview"] == "You: Hi there"


def test_decodes_attributed_body_typedstream() -> None:
    assert decode_attributed_body(TYPEDSTREAM_MESSAGE) == "Synthetic hello 🎉\nsecond line"


def test_decodes_long_typedstream_message() -> None:
    text = "x" * 200
    archive = b"\x04\x0bstreamtypedNSString\x00\x01\x94\x84\x01+\x81\xc8\x00" + text.encode()
    assert decode_attributed_body(archive) == text


def test_decodes_keyed_archive_message() -> None:
    archive = plistlib.dumps(
        {
            "$archiver": "NSKeyedArchiver",
            "$objects": ["$null", {"NSString": plistlib.UID(2)}, "Keyed hello"],
            "$top": {"root": plistlib.UID(1)},
            "$version": 100000,
        },
        fmt=plistlib.FMT_BINARY,
    )
    assert decode_attributed_body(archive) == "Keyed hello"


def test_store_uses_attributed_body_for_modern_messages(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    connection = sqlite3.connect(database)
    connection.execute(
        "UPDATE message SET text = NULL, attributedBody = ? WHERE ROWID = 2",
        (TYPEDSTREAM_MESSAGE,),
    )
    connection.commit()
    connection.close()

    store = IMessageStore(database)
    assert store.list_chats()[0]["preview"] == "You: Synthetic hello 🎉\nsecond line"
    chat = store.get_chat(1)
    assert chat is not None
    assert chat["messages"][1]["text"] == "Synthetic hello 🎉\nsecond line"
    assert chat["messages"][1]["has_text"] is True


def test_store_returns_and_safely_serves_image_attachments(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    attachment_dir = tmp_path / "Attachments" / "ab" / "cd"
    attachment_dir.mkdir(parents=True)
    image = attachment_dir / "photo.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\npreview")

    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE attachment (
            ROWID INTEGER PRIMARY KEY, filename TEXT, mime_type TEXT, transfer_name TEXT
        );
        CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
        """
    )
    connection.execute(
        "INSERT INTO attachment VALUES (1, ?, 'image/png', 'Shared photo.png')",
        (str(image),),
    )
    connection.execute("INSERT INTO message_attachment_join VALUES (2, 1)")
    connection.commit()
    connection.close()

    attachment_store = IMessageStore(database)
    chat = attachment_store.get_chat(1)
    assert chat is not None
    assert chat["messages"][1]["attachments"] == [
        {
            "id": 1,
            "name": "Shared photo.png",
            "mime_type": "image/png",
            "is_image": True,
            "url": "/api/attachments/1",
        }
    ]

    monkeypatch.setattr("totalmessage.app.store", attachment_store)
    response = TestClient(app).get("/api/providers/imessage/attachments/1")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG")


def test_store_rejects_attachment_path_outside_messages_directory(tmp_path: Path) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    outside = tmp_path / "not-an-attachment.txt"
    outside.write_text("private")
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY, filename TEXT);
        INSERT INTO attachment VALUES (1, 'not-an-attachment.txt');
        """
    )
    connection.commit()
    connection.close()

    assert IMessageStore(database).attachment_file(1) is None


def test_api_has_demo_fallback(monkeypatch) -> None:
    monkeypatch.setattr("totalmessage.app.store", IMessageStore(Path("/definitely/missing/chat.db")))
    client = TestClient(app)

    assert client.get("/").status_code == 200
    status = client.get("/api/status").json()
    assert status["connected"] is False
    chats = client.get("/api/chats").json()
    assert chats["mode"] == "demo"
    assert len(chats["chats"]) >= 3
    assert chats["chats"][0]["id"].startswith("demo:")
    assert chats["chats"][0]["capabilities"]["send"] is False
    assert client.get(f"/api/chats/{chats['chats'][0]['id']}").status_code == 200


def make_messenger_export(root: Path) -> Path:
    thread = root / "messages" / "inbox" / "alice_123456"
    photo_dir = thread / "photos"
    photo_dir.mkdir(parents=True)
    (photo_dir / "hello.jpg").write_bytes(b"synthetic-jpeg")
    document = {
        "participants": [{"name": "Alice Example"}, {"name": "My Profile"}],
        "messages": [
            {
                "sender_name": "Alice Example",
                "timestamp_ms": 2_000,
                "content": "H\u00c3\u00a9llo from Messenger",
                "photos": [
                    {
                        "uri": "messages/inbox/alice_123456/photos/hello.jpg",
                        "creation_timestamp": 2,
                    }
                ],
            },
            {
                "sender_name": "My Profile",
                "timestamp_ms": 1_000,
                "content": "Earlier reply",
            },
        ],
        "title": "Alice Example",
        "is_still_participant": True,
        "thread_path": "messages/inbox/alice_123456",
    }
    (thread / "message_1.json").write_text(json.dumps(document), encoding="utf-8")
    return root


def test_messenger_import_reads_export_repairs_text_and_serves_media(tmp_path: Path) -> None:
    export = make_messenger_export(tmp_path / "export")
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")

    result = store.import_path(export, "My Profile")

    assert result.chats == 1
    assert result.messages == 2
    summary = store.list_chats()[0]
    assert summary["title"] == "Alice Example"
    assert summary["preview"] == "Héllo from Messenger"
    assert summary["needs_reply"] is True
    assert summary["external_url"] == "https://www.messenger.com/t/123456"
    detail = store.get_chat(summary["id"])
    assert detail is not None
    assert [message["from_me"] for message in detail["messages"]] == [True, False]
    assert detail["messages"][1]["attachments"][0]["is_image"] is True
    attachment_id = detail["messages"][1]["attachments"][0]["id"]
    attachment = store.attachment_file(attachment_id)
    assert attachment is not None and attachment[0].name == "hello.jpg"


def test_messenger_zip_reimport_is_deduplicated(tmp_path: Path) -> None:
    source = make_messenger_export(tmp_path / "source")
    archive = tmp_path / "facebook-messenger.zip"
    with zipfile.ZipFile(archive, "w") as target:
        for path in source.rglob("*"):
            if path.is_file():
                target.write(path, Path("facebook-export") / path.relative_to(source))
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")

    first = store.import_path(archive, "My Profile")
    second = store.import_path(archive, "My Profile")

    assert first.messages == second.messages == 2
    detail = store.get_chat(store.list_chats()[0]["id"])
    assert detail is not None and detail["messages"][1]["attachments"]
    with sqlite3.connect(store.database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_messenger_rejects_unsafe_zip_paths(tmp_path: Path) -> None:
    archive = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("../escape.json", "{}")
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")

    with pytest.raises(MessengerImportError, match="Unsafe path"):
        store.import_path(archive, "My Profile")


def test_messenger_web_sync_creates_live_chat_and_deduplicates(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "987654321",
        "href": "https://www.messenger.com/t/987654321",
        "title": "Live Friend",
        "avatar_url": "https://scontent.example/profile.jpg",
        "preview": "Latest reply",
        "unread": True,
    }
    messages = [
        {
            "external_id": "mid.1",
            "sender": "Live Friend",
            "timestamp_ms": 10_000,
            "text": "Latest reply",
            "has_text": True,
            "from_me": False,
            "attachments": [],
        },
        {
            "external_id": "mid.2",
            "sender": "You",
            "timestamp_ms": 11_000,
            "text": "My response",
            "has_text": True,
            "from_me": True,
            "attachments": [],
        },
    ]

    chat_id = store.upsert_web_conversation(conversation, messages)
    store.upsert_web_conversation(conversation, messages)

    summary = store.list_chats()[0]
    detail = store.get_chat(chat_id)
    assert summary["service"] == "Messenger"
    assert summary["snapshot"] is False
    assert summary["is_unread"] is True
    assert summary["avatar_url"] == "https://scontent.example/profile.jpg"
    assert detail is not None
    assert detail["avatar_url"] == "https://scontent.example/profile.jpg"
    assert len(detail["messages"]) == 2
    assert store.web_chat_url(chat_id) == "https://www.messenger.com/t/987654321"
    assert store.latest_message_id(chat_id) == detail["messages"][-1]["id"]
    assert store.find_outgoing_message(chat_id, "My response", detail["messages"][0]["id"])


def test_messenger_live_group_is_detected_from_message_senders(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    chat_id = store.upsert_web_conversation(
        {
            "thread_id": "group-thread",
            "title": "Weekend crew",
            "timestamp_ms": 1_700_000_000_000,
            "preview": "See you there",
        },
        [
            {
                "external_id": "group-message-1",
                "sender": "Alice Example",
                "timestamp_ms": 1_700_000_000_000,
                "text": "See you there",
                "from_me": False,
                "attachments": [],
            },
            {
                "external_id": "group-message-2",
                "sender": "Bob Example",
                "timestamp_ms": 1_700_000_001_000,
                "text": "Me too",
                "from_me": False,
                "attachments": [],
            },
        ],
    )

    summary = store.list_chats()[0]
    detail = store.get_chat(chat_id)

    assert summary["is_group"] is True
    assert detail is not None and detail["is_group"] is True
    assert [message["sender"] for message in detail["messages"]] == [
        "Alice Example",
        "Bob Example",
    ]


def test_messenger_recapture_reconciles_provisional_sent_message_id(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "provisional-send",
        "title": "Live Friend",
        "timestamp_ms": 1_700_000_000_000,
        "preview": "Same outgoing text",
    }
    sent = {
        "sender": "You",
        "timestamp_ms": 1_700_000_000_000,
        "capture_order": 14,
        "text": "Same outgoing text",
        "from_me": True,
        "attachments": [],
    }

    chat_id = store.upsert_web_conversation(
        conversation, [{**sent, "external_id": "provisional-dom-id"}]
    )
    provisional_id = store.get_chat(chat_id)["messages"][0]["id"]
    store.upsert_web_conversation(
        conversation, [{**sent, "external_id": "canonical-server-id"}]
    )

    detail = store.get_chat(chat_id)
    assert [message["text"] for message in detail["messages"]] == ["Same outgoing text"]
    assert detail["messages"][0]["id"] != provisional_id


def test_messenger_keeps_repeated_messages_at_distinct_dom_positions(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "intentional-repeat",
        "title": "Live Friend",
        "timestamp_ms": 1_700_000_000_000,
        "preview": "Again",
    }
    repeated = {
        "sender": "You",
        "timestamp_ms": 1_700_000_000_000,
        "text": "Again",
        "from_me": True,
        "attachments": [],
    }

    chat_id = store.upsert_web_conversation(
        conversation,
        [
            {**repeated, "external_id": "repeat-1", "capture_order": 14},
            {**repeated, "external_id": "repeat-2", "capture_order": 15},
        ],
    )

    detail = store.get_chat(chat_id)
    assert [message["text"] for message in detail["messages"]] == ["Again", "Again"]
    assert [message["sequence"] for message in detail["messages"]] == [14, 15]


def test_messenger_capture_order_breaks_equal_minute_timestamp_ties(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "same-minute-order",
        "title": "Ordered Friend",
        "timestamp_ms": 1_700_000_000_000,
        "preview": "Try putting aipac logo",
    }
    # Deliberately pass these out of order. The explicit order captured from
    # Messenger's DOM, rather than input/hash order, must win the tie.
    chat_id = store.upsert_web_conversation(
        conversation,
        [
            {
                "external_id": "try-aipac",
                "sender": "Ordered Friend",
                "timestamp_ms": 1_700_000_000_000,
                "capture_order": 11,
                "text": "Try putting aipac logo",
                "from_me": False,
                "attachments": [],
            },
            {
                "external_id": "works-first",
                "sender": "Ordered Friend",
                "timestamp_ms": 1_700_000_000_000,
                "capture_order": 10,
                "text": "So that one works",
                "from_me": False,
                "attachments": [],
            },
        ],
    )

    detail = store.get_chat(chat_id)
    assert [message["text"] for message in detail["messages"]] == [
        "So that one works",
        "Try putting aipac logo",
    ]
    assert [message["sequence"] for message in detail["messages"]] == [10, 11]


def test_messenger_keeps_image_only_static_sticker_rows(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    chat_id = store.upsert_web_conversation(
        {
            "thread_id": "static-sticker",
            "title": "Sticker Friend",
            "timestamp_ms": 1_700_000_000_000,
            "preview": "Sticker",
        },
        [
            {
                "external_id": "sticker-message",
                "sender": "You",
                "timestamp_ms": 1_700_000_000_000,
                "capture_order": 0,
                "text": "",
                "from_me": True,
                "attachments": [
                    {
                        "url": "https://static.xx.fbcdn.net/images/example-sticker.webp",
                        "name": "Sticker",
                        "mime_type": "image/webp",
                        "is_image": True,
                    }
                ],
            }
        ],
    )

    detail = store.get_chat(chat_id)
    assert len(detail["messages"]) == 1
    assert detail["messages"][0]["has_text"] is False
    assert detail["messages"][0]["attachments"][0]["name"] == "Sticker"


def test_messenger_keeps_safe_embedded_photos_but_rejects_embedded_svg(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    chat_id = store.upsert_web_conversation(
        {
            "thread_id": "embedded-photo",
            "title": "Photo Friend",
            "timestamp_ms": 1_700_000_000_000,
            "preview": "Photo",
        },
        [
            {
                "external_id": "safe-photo",
                "sender": "You",
                "timestamp_ms": 1_700_000_000_000,
                "capture_order": 0,
                "text": "",
                "from_me": True,
                "attachments": [
                    {
                        "url": "data:image/jpeg;base64,/9j/AA==",
                        "name": "Open photo",
                        "mime_type": "image/jpeg",
                        "is_image": True,
                    }
                ],
            },
            {
                "external_id": "unsafe-svg",
                "sender": "You",
                "timestamp_ms": 1_700_000_001_000,
                "capture_order": 1,
                "text": "",
                "from_me": True,
                "attachments": [
                    {
                        "url": "data:image/svg+xml;base64,PHN2Zy8+",
                        "name": "Open photo",
                        "mime_type": "image/svg+xml",
                        "is_image": True,
                    }
                ],
            },
        ],
    )

    detail = store.get_chat(chat_id)
    assert len(detail["messages"]) == 1
    assert detail["messages"][0]["attachments"][0]["url"].startswith("data:image/jpeg;base64,")


def test_messenger_rejects_profile_photos_as_message_attachments(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    profile_url = (
        "https://scontent-sjc3-1.xx.fbcdn.net/v/t39.30808-1/299995_profile.jpg"
        "?stp=dst-jpg_s200x200"
    )
    chat_id = store.upsert_web_conversation(
        {
            "thread_id": "profile-photo-chrome",
            "title": "Michael Lo",
            "timestamp_ms": 1_700_000_000_000,
            "preview": "Ok",
        },
        [
            {
                "external_id": "real-text",
                "sender": "Michael Lo",
                "timestamp_ms": 1_700_000_000_000,
                "capture_order": 0,
                "text": "Ok",
                "from_me": False,
                "attachments": [
                    {
                        "url": profile_url,
                        "name": "Michael Lo",
                        "mime_type": "image/jpeg",
                        "is_image": True,
                    }
                ],
            },
            {
                "external_id": "avatar-only-ui-row",
                "sender": "Michael Lo",
                "timestamp_ms": 1_700_000_001_000,
                "capture_order": 1,
                "text": "",
                "from_me": False,
                "attachments": [
                    {
                        "url": profile_url,
                        "name": "Michael Lo",
                        "mime_type": "image/jpeg",
                        "is_image": True,
                    }
                ],
            },
        ],
    )

    detail = store.get_chat(chat_id)
    assert [message["text"] for message in detail["messages"]] == ["Ok"]
    assert detail["messages"][0]["attachments"] == []


def test_messenger_recapture_replaces_stale_remote_attachments(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "authoritative-media",
        "title": "Media Friend",
        "timestamp_ms": 1_700_000_000_000,
        "preview": "Same message",
    }
    base = {
        "external_id": "stable-message-id",
        "sender": "Media Friend",
        "timestamp_ms": 1_700_000_000_000,
        "capture_order": 0,
        "text": "Same message",
        "from_me": False,
    }
    chat_id = store.upsert_web_conversation(
        conversation,
        [
            {
                **base,
                "attachments": [
                    {
                        "url": "https://scontent.example/v/t39.30808-6/real-photo.jpg",
                        "name": "Messenger image",
                        "mime_type": "image/jpeg",
                        "is_image": True,
                    }
                ],
            }
        ],
    )
    assert len(store.get_chat(chat_id)["messages"][0]["attachments"]) == 1

    store.upsert_web_conversation(conversation, [{**base, "attachments": []}])

    assert store.get_chat(chat_id)["messages"][0]["attachments"] == []


def test_messenger_screenshot_sequence_preserves_real_images_and_message_order(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    expected_text = [
        "Heading to yours in 5",
        "Ok",
        "I’ll be downstairs in 2-3",
        None,
        "No joke every sticker I made of the Israel flag gets corrupted",
        "Lmao it looks fond",
        "Why anti fenerbahce",
        "Galatasaray is bigger problem",
        "What if you save with the usa flag",
        "Will it work",
        "LMAO",
        None,
        "Took me a while get a sticker",
        "So that one works",
        "Try putting aipac logo",
        "True I should",
    ]
    incoming = {
        "Heading to yours in 5",
        "Ok",
        "Lmao it looks fond",
        "Why anti fenerbahce",
        "Galatasaray is bigger problem",
        "What if you save with the usa flag",
        "Will it work",
        "So that one works",
        "Try putting aipac logo",
    }
    base_timestamp = 1_720_998_000_000
    messages = []
    for index, value in enumerate(expected_text):
        is_image = value is None
        messages.append(
            {
                "external_id": f"screenshot-{index}",
                "sender": "Constantine" if value in incoming else "You",
                # Several screenshot rows share a minute. DOM capture order is
                # the authoritative tie breaker within those equal timestamps.
                "timestamp_ms": base_timestamp + (index // 3) * 60_000,
                "capture_order": index,
                "text": value or "",
                "from_me": value not in incoming,
                "attachments": (
                    [
                        {
                            "url": f"https://scontent.example/v/t39.30808-6/message-photo-{index}.jpg",
                            "name": "Messenger image",
                            "mime_type": "image/jpeg",
                            "is_image": True,
                        }
                    ]
                    if is_image
                    else []
                ),
            }
        )

    chat_id = store.upsert_web_conversation(
        {
            "thread_id": "constantine-screenshot-fixture",
            "title": "Constantine XI Palaiologos",
            "timestamp_ms": messages[-1]["timestamp_ms"],
            "preview": "True I should",
        },
        messages,
    )

    detail = store.get_chat(chat_id)
    assert [
        None if message["text"] == "Attachment or Messenger activity" else message["text"]
        for message in detail["messages"]
    ] == expected_text
    assert sum(len(message["attachments"]) for message in detail["messages"]) == 2
    assert [
        message["text"]
        for message in detail["messages"]
        if message["text"] in {"So that one works", "Try putting aipac logo"}
    ] == ["So that one works", "Try putting aipac logo"]


def test_messenger_web_summary_uses_verified_message_time_and_fallback_ids_are_stable(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "rendered-time",
        "title": "Recent Friend",
        "timestamp_ms": 1_700_000_000_000,
        "preview": "An actual message",
        "from_me": False,
        "unread": False,
    }
    chat_id = store.upsert_web_conversation(conversation, [])
    messages = [
        {
            "sender": "Recent Friend",
            "timestamp_ms": 1_699_999_999_000,
            "text": "An actual message",
            "from_me": False,
            "attachments": [],
        }
    ]

    store.upsert_web_conversation(conversation, messages)
    first_id = store.latest_message_id(chat_id)
    store.upsert_web_conversation(conversation, messages)

    assert store.list_chats()[0]["updated_at"] == "2023-11-14T22:13:19+00:00"
    assert store.latest_message_id(chat_id) == first_id
    assert store.web_message_count(chat_id) == 1
    assert store.web_conversation_needs_sync("rendered-time", "An actual message") is False


def test_messenger_live_discovery_waits_for_a_verified_message_before_publishing(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "atomic-publish",
        "title": "Atomic Friend",
        "timestamp_ms": 1_721_079_600_000,
        "preview": "Still parsing",
    }

    unpublished = store.upsert_web_conversation(
        conversation,
        [
            {
                "external_id": "unanchored",
                "sender": "Atomic Friend",
                "timestamp_ms": 1_721_079_600_000,
                "timestamp_is_fallback": True,
                "text": "Still parsing",
                "from_me": False,
                "attachments": [],
            }
        ],
        publish_if_empty=False,
    )

    assert unpublished is None
    assert store.web_chat_count() == 0

    chat_id = store.upsert_web_conversation(
        conversation,
        [
            {
                "external_id": "verified",
                "sender": "Atomic Friend",
                "timestamp_ms": 1_721_079_000_000,
                "text": "Properly loaded",
                "from_me": False,
                "attachments": [],
            }
        ],
        publish_if_empty=False,
    )

    assert chat_id is not None
    assert store.web_chat_count() == 1
    assert store.get_chat(chat_id)["updated_at"] == "2024-07-15T21:30:00+00:00"


def test_messenger_existing_summary_ignores_later_sidebar_timestamp_guesses(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "derived-summary",
        "title": "Derived Friend",
        "timestamp_ms": 1_700_000_100_000,
        "preview": "Latest",
    }
    chat_id = store.upsert_web_conversation(
        conversation,
        [
            {
                "external_id": "real-message",
                "sender": "Derived Friend",
                "timestamp_ms": 1_700_000_000_000,
                "text": "Latest",
                "from_me": False,
                "attachments": [],
            }
        ],
    )

    conversation["timestamp_ms"] = 1_600_000_000_000
    store.upsert_web_conversation(conversation, [])

    assert store.get_chat(chat_id)["updated_at"] == "2023-11-14T22:13:20+00:00"


def test_messenger_ambiguous_clock_time_does_not_promote_an_old_chat(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "old-clock-time",
        "title": "Old Friend",
        "timestamp_ms": 1_720_116_000_000,
        "timestamp_is_ambiguous": True,
        "preview": "Still old",
        "unread": False,
    }
    chat_id = store.upsert_web_conversation(
        conversation,
        [
            {
                "sender": "Old Friend",
                "timestamp_ms": 1_720_108_800_000,
                "text": "Still old",
                "from_me": False,
                "attachments": [],
            }
        ],
    )

    # A later inbox scan sees only a time-of-day and guesses a newer date.
    conversation["timestamp_ms"] = 1_721_079_600_000
    store.upsert_web_conversation(conversation, [])

    assert store.get_chat(chat_id)["updated_at"] == "2024-07-04T16:00:00+00:00"


def test_messenger_skips_unanchored_and_implausibly_future_web_messages(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "bad-dates",
        "title": "Date Trouble",
        "timestamp_ms": 1_700_000_000_000,
        "preview": "Reliable",
    }
    chat_id = store.upsert_web_conversation(
        conversation,
        [
            {
                "external_id": "reliable",
                "sender": "Date Trouble",
                "timestamp_ms": 1_700_000_000_000,
                "text": "Reliable",
                "from_me": False,
                "attachments": [],
            },
            {
                "external_id": "unanchored",
                "sender": "Date Trouble",
                "timestamp_ms": 1_700_000_001_000,
                "timestamp_is_fallback": True,
                "text": "No rendered day",
                "from_me": False,
                "attachments": [],
            },
            {
                "external_id": "future",
                "sender": "Date Trouble",
                "timestamp_ms": 2_451_398_200_000,
                "text": "Not from 2047",
                "from_me": False,
                "attachments": [],
            },
        ],
    )

    detail = store.get_chat(chat_id)
    assert detail is not None
    assert [message["text"] for message in detail["messages"]] == ["Reliable"]


def test_messenger_delete_cache_deletes_database_sidecars_and_copied_imports(
    tmp_path: Path,
) -> None:
    database = tmp_path / "messenger.db"
    imports = tmp_path / "imports"
    store = MessengerStore(database, imports)
    chat_id = store.upsert_web_conversation(
        {
            "thread_id": "delete-everything",
            "title": "Delete Everything",
            "timestamp_ms": 1_700_000_000_000,
            "preview": "Do not keep me",
        },
        [
            {
                "external_id": "cached-message",
                "sender": "Delete Everything",
                "timestamp_ms": 1_700_000_000_000,
                "text": "Do not keep me",
                "from_me": False,
                "attachments": [
                    {
                        "url": "https://example.test/cached.jpg",
                        "name": "cached.jpg",
                        "mime_type": "image/jpeg",
                        "is_image": True,
                    }
                ],
            }
        ],
    )
    copied = imports / "old-export" / "messages" / "message_1.json"
    copied.parent.mkdir(parents=True)
    copied.write_text("{}", encoding="utf-8")
    sidecars = [Path(f"{database}-wal"), Path(f"{database}-shm"), Path(f"{database}-journal")]
    for sidecar in sidecars:
        sidecar.touch(exist_ok=True)

    result = store.delete_cache()

    assert result == {
        "chats": 1,
        "messages": 1,
        "attachments": 1,
        "database_deleted": True,
        "imports_deleted": True,
    }
    assert not database.exists()
    assert not imports.exists()
    assert all(not sidecar.exists() for sidecar in sidecars)
    assert store.list_chats() == []
    assert database.exists()
    assert store.get_chat(chat_id) is None
    assert store.sync_cursor() == "0:0:0:0"


def test_messenger_browser_delete_does_not_start_or_sync(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    store.upsert_web_conversation(
        {
            "thread_id": "delete-without-sync",
            "title": "Delete Without Sync",
            "timestamp_ms": 1_700_000_000_000,
            "preview": "Cached",
        },
        [],
    )
    browser = MessengerBrowser(store, tmp_path / "profile")

    deleted = browser.delete_cache()

    assert deleted["chats"] == 1
    assert browser._thread is None
    assert not store.database.exists()
    assert browser.status()["last_sync"] is None


def test_messenger_browser_delete_succeeds_when_live_page_has_closed(
    tmp_path: Path, monkeypatch
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    store.upsert_web_conversation(
        {
            "thread_id": "delete-after-page-closed",
            "title": "Closed Page",
            "timestamp_ms": 1_700_000_000_000,
            "preview": "Cached",
        },
        [],
    )
    browser = MessengerBrowser(store, tmp_path / "profile")
    login_checks = 0

    class DeadPage:
        def is_closed(self):
            raise RuntimeError("Target page, context or browser has been closed")

    class FakeContext:
        def close(self):
            return None

    class FakePlaywright:
        def stop(self):
            return None

    class FakeManager:
        def start(self):
            return FakePlaywright()

    def logged_in(page):
        nonlocal login_checks
        login_checks += 1
        return True

    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: FakeManager())
    monkeypatch.setattr(browser, "_launch", lambda playwright, headless: (FakeContext(), DeadPage()))
    monkeypatch.setattr(browser, "_is_logged_in", logged_in)

    try:
        browser.start(headless=True)
        deleted = browser.delete_cache()
    finally:
        browser.shutdown()

    assert deleted["chats"] == 1
    assert login_checks == 1
    assert browser.status()["state"] == "disconnected"
    assert not store.database.exists()


def test_messenger_sync_reuses_interactive_login_before_fetching(
    tmp_path: Path, monkeypatch
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    browser = MessengerBrowser(store, tmp_path / "profile")
    interactive_page = object()
    class FakeContext:
        closed = False

        def close(self):
            self.closed = True

    interactive_context = FakeContext()
    browser._set_state(state="awaiting_login", running=True, headless=False)
    monkeypatch.setattr(browser, "_is_logged_in", lambda page: True)

    original_playwright = object()
    returned_playwright, context, page = browser._prepare_sync_session(
        original_playwright, interactive_context, interactive_page
    )

    assert returned_playwright is original_playwright
    assert browser.marker.exists()
    assert interactive_context.closed is False
    assert context is interactive_context
    assert page is interactive_page
    assert browser.status()["state"] == "syncing"
    assert browser.status()["authenticated"] is True
    assert browser.status()["headless"] is False


def test_messenger_sync_reports_unfinished_and_expired_logins(
    tmp_path: Path, monkeypatch
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    browser = MessengerBrowser(store, tmp_path / "profile")
    monkeypatch.setattr(browser, "_is_logged_in", lambda page: False)
    launched_headless = []
    monkeypatch.setattr(
        browser,
        "_launch",
        lambda playwright, headless: (
            launched_headless.append(headless) or object(),
            object(),
        ),
    )

    with pytest.raises(MessengerBrowserError, match="not signed in yet"):
        browser._prepare_sync_session(object(), None, None)

    assert launched_headless == [False]
    assert browser.status()["state"] == "awaiting_login"
    assert "press Sync now again" in browser.status()["detail"]

    browser.profile_dir.mkdir(parents=True, exist_ok=True)
    browser.marker.write_text("saved", encoding="utf-8")
    with pytest.raises(MessengerBrowserError, match="Reconnect Messenger"):
        browser._prepare_sync_session(object(), object(), object())

    assert browser.status()["state"] == "login_required"
    assert "reconnect" in browser.status()["detail"].lower()


def test_messenger_restarts_its_driver_when_owned_profile_does_not_release(
    tmp_path: Path, monkeypatch
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    browser = MessengerBrowser(store, tmp_path / "profile")
    events: list[str] = []

    class FakeContext:
        def close(self):
            events.append("context.close")

    class FakePlaywright:
        def stop(self):
            events.append("playwright.stop")

    replacement = object()

    class FakeManager:
        def start(self):
            events.append("playwright.start")
            return replacement

    releases = iter([False, True])
    monkeypatch.setattr(browser, "_wait_for_profile_release", lambda timeout=5: next(releases))
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: FakeManager())

    current = browser._release_browser_session(FakePlaywright(), FakeContext())

    assert current is replacement
    assert events == ["context.close", "playwright.stop", "playwright.start"]


def test_messenger_sync_captures_multiple_conversations_in_one_pass(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    target_id = "8979393438739026"

    class MultiChatBrowser(MessengerBrowser):
        def _extract_conversations(self, page):
            return {
                target_id: {
                    "thread_id": target_id,
                    "href": f"https://www.messenger.com/t/{target_id}",
                    "title": "Constantine XI Palaiologos",
                    "timestamp_ms": 1_721_079_600_000,
                },
                "other-thread": {
                    "thread_id": "other-thread",
                    "href": "https://www.messenger.com/t/other-thread",
                    "title": "Someone Else",
                    "timestamp_ms": 1_721_079_600_000,
                },
            }

        def _capture_recent_messages(self, page, conversation):
            return [
                {
                    "external_id": f"{conversation['thread_id']}-latest",
                    "sender": conversation["title"],
                    "timestamp_ms": 1_721_079_000_000,
                    "text": f"Latest from {conversation['title']}",
                    "from_me": False,
                    "attachments": [],
                }
            ]

    class FakePage:
        def goto(self, *args, **kwargs):
            return None

        def wait_for_selector(self, *args, **kwargs):
            return None

    browser = MultiChatBrowser(store, tmp_path / "profile")

    result = browser._sync(FakePage())

    assert result["conversations"] == 2
    assert result["opened"] == 2
    assert {chat["title"] for chat in store.list_chats()} == {
        "Constantine XI Palaiologos",
        "Someone Else",
    }


def test_messenger_background_sync_does_not_reopen_unchanged_conversations(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "quiet-thread",
        "href": "https://www.messenger.com/t/quiet-thread",
        "title": "Quiet Friend",
        "preview": "Nothing new",
        "timestamp_ms": 1_721_079_600_000,
    }
    store.upsert_web_conversation(
        conversation,
        [{
            "external_id": "quiet-latest",
            "sender": "Quiet Friend",
            "timestamp_ms": 1_721_079_600_000,
            "text": "Nothing new",
            "from_me": False,
            "attachments": [],
        }],
    )

    class SelectiveBrowser(MessengerBrowser):
        def _extract_conversations(self, page):
            return {"quiet-thread": conversation}

        def _capture_recent_messages(self, page, item):
            raise AssertionError("an unchanged conversation must not be opened")

    class FakePage:
        url = "https://www.messenger.com/"

        def __init__(self):
            self.navigations = 0

        def goto(self, *args, **kwargs):
            self.navigations += 1

        def wait_for_selector(self, *args, **kwargs):
            return None

    page = FakePage()
    result = SelectiveBrowser(store, tmp_path / "profile")._sync(page, navigate=False)

    assert result["opened"] == 0
    assert result["skipped_unchanged"] == 1
    assert page.navigations == 0


def test_messenger_recognizes_temporary_block_page_and_starts_cooldown(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    browser = MessengerBrowser(store, tmp_path / "profile")

    class Body:
        def inner_text(self, timeout):
            return "You're Temporarily Blocked. It looks like you were going too fast."

    class BlockedPage:
        url = "https://www.messenger.com/t/example"

        def locator(self, selector):
            assert selector == "body"
            return Body()

    with pytest.raises(MessengerRateLimitError, match="temporary rate limit") as raised:
        browser._raise_if_restricted(BlockedPage())

    browser._begin_cooldown(raised.value)
    assert browser.status()["state"] == "cooldown"
    assert browser.status()["cooldown_until"]
    with pytest.raises(MessengerBrowserError, match="cooling down"):
        browser._ensure_not_cooling_down()

    restarted = MessengerBrowser(store, tmp_path / "profile")
    assert restarted.status()["state"] == "cooldown"
    with pytest.raises(MessengerBrowserError, match="cooling down"):
        restarted._ensure_not_cooling_down()


def test_messenger_recognizes_block_page_when_locator_text_cannot_settle(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    browser = MessengerBrowser(store, tmp_path / "profile")

    class UnsettledBody:
        def inner_text(self, timeout):
            raise TimeoutError("DOM kept changing")

    class BlockedPage:
        url = "https://www.messenger.com/t/example"

        def evaluate(self, script):
            assert script == "() => document.body?.innerText || ''"
            return (
                "You're Temporarily Blocked\n"
                "It looks like you were misusing this feature by going too fast."
            )

        def locator(self, selector):
            assert selector == "body"
            return UnsettledBody()

    with pytest.raises(MessengerRateLimitError, match="temporary rate limit"):
        browser._raise_if_restricted(BlockedPage())


def test_messenger_sync_continues_after_one_conversation_times_out(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")

    class PartialBrowser(MessengerBrowser):
        def _extract_conversations(self, page):
            return {
                "stuck": {"thread_id": "stuck", "href": "https://example/stuck", "title": "Stuck"},
                "healthy": {"thread_id": "healthy", "href": "https://example/healthy", "title": "Healthy"},
            }

        def _capture_recent_messages(self, page, conversation):
            if conversation["thread_id"] == "stuck":
                raise TimeoutError("message pane did not hydrate")
            return [{
                "external_id": "healthy-latest",
                "sender": "Healthy",
                "timestamp_ms": 1_721_079_000_000,
                "text": "This still synced",
                "from_me": False,
                "attachments": [],
            }]

        def _diagnostic(self, page, error):
            return None

    class FakePage:
        def goto(self, *args, **kwargs):
            return None

        def wait_for_selector(self, *args, **kwargs):
            return None

    browser = PartialBrowser(store, tmp_path / "profile")

    result = browser._sync(FakePage())

    assert result["opened"] == 1
    assert result["failures"][0]["thread_id"] == "stuck"
    assert [chat["title"] for chat in store.list_chats()] == ["Healthy"]
    assert "retry later" in browser.status()["detail"]


def test_messenger_capture_forces_remembered_viewport_to_latest_messages(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")

    class FakePage:
        def __init__(self) -> None:
            self.scrolls = 0
            self.calls: list[str] = []

        def goto(self, *args, **kwargs):
            self.calls.append("goto")

        def wait_for_selector(self, *args, **kwargs):
            self.calls.append("wait")

        def wait_for_timeout(self, milliseconds):
            self.calls.append(f"timeout:{milliseconds}")

        def evaluate(self, script, *args):
            if script == _SCROLL_MESSAGE_TO_BOTTOM:
                self.calls.append("bottom")
                self.scrolls += 1
                return {
                    "found": True,
                    "moved": self.scrolls == 1,
                    "at_bottom": True,
                    "message_count": 1,
                    "last_message": "At Tuesday 6:41pm, You: True I should",
                }
            if script == _THREAD_IDENTITY_EXTRACTOR:
                self.calls.append("identity")
                assert args == ({"expected_title": "Constantine XI Palaiologos"},)
                return {
                    "matched": True,
                    "candidates": ["Constantine XI Palaiologos"],
                }
            assert script == _MESSAGE_EXTRACTOR
            self.calls.append("extract")
            return [
                {
                    "external_id": "actual-latest",
                    "sender": "You",
                    "timestamp_ms": 1_721_079_000_000,
                    "text": "True I should",
                    "from_me": True,
                    "attachments": [],
                }
            ]

    page = FakePage()
    browser = MessengerBrowser(store, tmp_path / "profile")

    messages = browser._capture_recent_messages(
        page,
        {
            "thread_id": "8979393438739026",
            "href": "https://www.messenger.com/t/8979393438739026",
            "title": "Constantine XI Palaiologos",
            "timestamp_ms": 1_721_079_000_000,
        },
    )

    assert messages[0]["text"] == "True I should"
    assert page.calls.index("bottom") < page.calls.index("extract")
    assert page.scrolls == 7


def test_messenger_capture_rejects_stale_message_pane_from_another_thread(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")

    class FakePage:
        url = "https://www.messenger.com/t/group-thread"

        def goto(self, *args, **kwargs):
            return None

        def wait_for_selector(self, *args, **kwargs):
            return None

        def wait_for_timeout(self, milliseconds):
            return None

        def evaluate(self, script, *args):
            if script == _SCROLL_MESSAGE_TO_BOTTOM:
                return {
                    "found": True,
                    "moved": False,
                    "at_bottom": True,
                    "message_count": 15,
                    "last_message": "At 8:20 PM, You: Just trying to see something",
                }
            if script == _THREAD_IDENTITY_EXTRACTOR:
                return {"matched": False, "candidates": ["Anupam Mishra"]}
            raise AssertionError("messages must not be extracted from the wrong pane")

    browser = MessengerBrowser(store, tmp_path / "profile")
    with pytest.raises(MessengerBrowserError, match="refusing to cache another conversation"):
        browser._capture_recent_messages(
            FakePage(),
            {
                "thread_id": "group-thread",
                "href": "https://www.messenger.com/t/group-thread",
                "title": "Anupam Mishra, Chhavi Tiwari Mishra, Avni Mishra",
                "timestamp_ms": 1_752_635_200_000,
            },
        )


def test_messenger_normalizes_rendered_microsecond_timestamps() -> None:
    assert _normalize_timestamp_ms(1_654_215_465_600_000) == 1_654_215_465_600
    assert _normalize_timestamp_ms(1_654_215_465) == 1_654_215_465_000


def test_messenger_extractor_upgrade_preserves_existing_web_capture_rows(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "stale-capture",
        "title": "Captured Friend",
        "timestamp_ms": 1_700_000_000_000,
        "preview": "Hello",
    }
    chat_id = store.upsert_web_conversation(
        conversation,
        [
            {
                "sender": "Captured Friend",
                "timestamp_ms": 1_700_000_000_000,
                "text": "Captured Friend\nHello",
                "from_me": False,
                "attachments": [],
            }
        ],
    )
    with sqlite3.connect(store.database) as connection:
        connection.execute(
            "UPDATE settings SET value = 'old' WHERE key = 'web_capture_version'"
        )
        connection.execute(
            "UPDATE chats SET updated_ms = 1600000000000 WHERE id = ?",
            (chat_id,),
        )

    rebuilt = MessengerStore(store.database, store.imports_dir)

    assert rebuilt.web_message_count(chat_id) == 1
    assert rebuilt.get_chat(chat_id)["remote_has_more"] is True
    assert rebuilt.get_chat(chat_id)["updated_at"] == "2023-11-14T22:13:20+00:00"


def test_messenger_provider_reads_cached_history_without_waiting_for_browser(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "scrollable",
        "title": "Scrollable Friend",
        "timestamp_ms": 30_000,
        "preview": "Newest",
        "unread": False,
    }
    chat_id = store.upsert_web_conversation(
        conversation,
        [
            {
                "external_id": "mid.newest",
                "sender": "Scrollable Friend",
                "timestamp_ms": 30_000,
                "text": "Newest",
                "from_me": False,
                "attachments": [],
            },
            {
                "external_id": "mid.reply",
                "sender": "You",
                "timestamp_ms": 29_000,
                "text": "Reply",
                "from_me": True,
                "attachments": [],
            },
            {
                "external_id": "mid.oldest",
                "sender": "Scrollable Friend",
                "timestamp_ms": 10_000,
                "text": "Oldest",
                "from_me": False,
                "attachments": [],
            },
        ],
        history_exhausted=True,
    )

    class FakeBrowser:
        ready = True

        def __init__(self) -> None:
            self.calls: list[tuple[bool, int | None]] = []

        def status(self):
            return {"authenticated": True, "detail": "Messenger is live."}

        def sync_chat(self, requested_chat_id, *, older, target_count=None):
            self.calls.append((older, target_count))
            raise AssertionError("Reading cached history must not invoke Messenger")

    browser = FakeBrowser()
    provider = MessengerProvider(store, browser)
    recent = provider.fetch_history(chat_id, 2)
    older = provider.fetch_history(chat_id, 2, recent.next_cursor)

    assert [message["text"] for message in recent.chat["messages"]] == ["Reply", "Newest"]
    assert recent.next_cursor == "2"
    assert [message["text"] for message in older.chat["messages"]] == ["Oldest"]
    assert older.next_cursor is None
    assert browser.calls == []


def test_messenger_first_open_backfills_toward_requested_message_count(
    tmp_path: Path,
) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    conversation = {
        "thread_id": "backfill-on-open",
        "title": "Backfill Friend",
        "timestamp_ms": 30_000,
        "preview": "Newest",
        "unread": False,
    }
    chat_id = store.upsert_web_conversation(conversation, [])

    def rendered(count: int) -> list[dict]:
        return [
            {
                "external_id": f"message-{index}",
                "sender": "Backfill Friend",
                "timestamp_ms": 10_000 + index,
                "text": f"Message {index}",
                "from_me": False,
                "attachments": [],
            }
            for index in range(count)
        ]

    class BackfillBrowser(MessengerBrowser):
        def _capture_recent_messages(self, page, context):
            return rendered(2)

    class FakePage:
        def __init__(self) -> None:
            self.expansions = 0

        def evaluate(self, script, *args):
            if script == _SCROLL_MESSAGE_HISTORY:
                return {"found": True, "moved": True}
            assert script == _MESSAGE_EXTRACTOR
            self.expansions += 1
            return rendered(2 + self.expansions * 2)

        def wait_for_timeout(self, milliseconds):
            return None

    browser = BackfillBrowser(store, tmp_path / "profile")

    result = browser._sync_chat(FakePage(), chat_id, False, target_count=5)

    assert result["messages"] == 6
    assert result["scrolls"] == 2
    assert result["history_exhausted"] is False


def test_messenger_provider_enables_send_only_for_live_browser(tmp_path: Path) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")

    class FakeBrowser:
        ready = True

        def status(self):
            return {"authenticated": True, "detail": "Messenger is live."}

        def send_message(self, chat_id, text, after_cursor, *, dispatch):
            assert (chat_id, text, after_cursor, dispatch) == ("chat-1", "Hello", "before", True)
            return "message-2"

    provider = MessengerProvider(store, FakeBrowser())

    assert provider.status().mode == "messenger-live"
    assert provider.capabilities().send is True
    assert provider.capabilities().sync is True
    assert provider.send_message("chat-1", "Hello", "before").message_id == "message-2"


def test_api_exposes_scoped_imessage_ids_capabilities_and_sync_cursor(
    tmp_path: Path, monkeypatch
) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    monkeypatch.setattr("totalmessage.app.store", IMessageStore(database))
    client = TestClient(app)

    listing = client.get("/api/chats?limit=1").json()

    assert listing["chats"][0]["id"] == "imessage:iMessage;-;friend@example.com"
    assert listing["chats"][0]["provider"] == "imessage"
    assert listing["chats"][0]["source_app"] == "imessage"
    assert listing["capabilities"]["send"] is True
    assert listing["sync_cursor"]
    unchanged = client.get(
        "/api/chats?limit=1", params={"sync_cursor": listing["sync_cursor"]}
    ).json()
    assert unchanged["unchanged"] is True
    assert unchanged["chats"] == []


def test_api_merges_imessage_and_messenger_chronologically(tmp_path: Path, monkeypatch) -> None:
    imessage_database = tmp_path / "chat.db"
    make_database(imessage_database)
    imported = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    imported.import_path(make_messenger_export(tmp_path / "export"), "My Profile")
    monkeypatch.setattr("totalmessage.app.store", IMessageStore(imessage_database))
    monkeypatch.setattr("totalmessage.app.messenger_store", imported)
    client = TestClient(app)

    status = client.get("/api/status").json()
    listing = client.get("/api/chats?limit=10").json()

    assert status["mode"] == "mixed"
    assert status["providers"]["imessage"]["connected"] is True
    assert status["providers"]["messenger"]["connected"] is True
    assert {chat["provider"] for chat in listing["chats"]} == {"imessage", "messenger"}
    assert listing["capabilities"]["send"] is True
    messenger = next(chat for chat in listing["chats"] if chat["provider"] == "messenger")
    detail = client.get(f"/api/chats/{messenger['id']}")
    assert detail.status_code == 200
    assert detail.json()["capabilities"]["send"] is False
    assert detail.json()["external_url"].startswith("https://www.messenger.com/")

    unchanged = client.get(
        "/api/chats?limit=10", params={"sync_cursor": listing["sync_cursor"]}
    ).json()
    assert unchanged["unchanged"] is True
    assert "browser" in unchanged


def test_api_destructively_deletes_messenger_cache_without_syncing(monkeypatch) -> None:
    class FakeBrowser:
        def delete_cache(self):
            return {"chats": 12, "messages": 345, "attachments": 6}

        def status(self):
            return {"state": "connected", "authenticated": True}

    monkeypatch.setattr("totalmessage.app.messenger_browser", FakeBrowser())
    client = TestClient(app)

    response = client.delete("/api/providers/messenger/cache")

    assert response.status_code == 200
    assert response.json()["deleted"]["messages"] == 345
    assert "sync" not in response.json()


@pytest.mark.parametrize(
    ("message", "expected_status"),
    [
        ("Messenger login expired. Reconnect Messenger first.", 401),
        ("Messenger browser timed out while trying to sync.", 504),
        ("Target page, context or browser has been closed", 503),
    ],
)
def test_api_reports_messenger_service_errors_without_false_conflicts(
    message: str, expected_status: int, monkeypatch
) -> None:
    class FailingBrowser:
        def sync_now(self):
            raise MessengerBrowserError(message)

    monkeypatch.setattr("totalmessage.app.messenger_browser", FailingBrowser())
    client = TestClient(app)

    response = client.post("/api/providers/messenger/sync")

    assert response.status_code == expected_status
    assert response.json()["detail"] == message


def test_api_syncs_one_messenger_chat_explicitly(tmp_path: Path, monkeypatch) -> None:
    store = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    chat_id = store.upsert_web_conversation(
        {
            "thread_id": "recent-friend",
            "title": "Recent Friend",
            "timestamp_ms": 30_000,
            "preview": "Newest",
        },
        [],
    )

    class FakeBrowser:
        ready = True

        def __init__(self) -> None:
            self.calls: list[tuple[str, bool, int | None]] = []

        def sync_chat(self, requested_chat_id, *, older=False, target_count=None):
            self.calls.append((requested_chat_id, older, target_count))
            return {"ok": True, "chat_id": requested_chat_id, "messages": 25, "added": 25}

        def status(self):
            return {"state": "connected", "running": True, "authenticated": True}

    browser = FakeBrowser()
    monkeypatch.setattr("totalmessage.app.messenger_store", store)
    monkeypatch.setattr("totalmessage.app.messenger_browser", browser)
    client = TestClient(app)

    response = client.post(
        f"/api/chats/messenger:{chat_id}/sync",
        params={"older": "true", "target_count": 25},
    )

    assert response.status_code == 200
    assert response.json()["sync"]["added"] == 25
    assert browser.calls == [(chat_id, True, 25)]


def test_api_imports_uploaded_messenger_zip(tmp_path: Path, monkeypatch) -> None:
    source = make_messenger_export(tmp_path / "source")
    archive = tmp_path / "messenger.zip"
    with zipfile.ZipFile(archive, "w") as target:
        for path in source.rglob("*"):
            if path.is_file():
                target.write(path, path.relative_to(source))
    imported = MessengerStore(tmp_path / "messenger.db", tmp_path / "imports")
    monkeypatch.setattr("totalmessage.app.messenger_store", imported)
    client = TestClient(app)

    response = client.put(
        "/api/providers/messenger/import",
        params={"owner_name": "My Profile", "filename": archive.name},
        content=archive.read_bytes(),
        headers={"Content-Type": "application/zip"},
    )

    assert response.status_code == 200
    assert response.json()["chats"] == 1
    assert imported.status().connected is True


def test_api_routes_scoped_ids_and_rejects_unknown_providers(
    tmp_path: Path, monkeypatch
) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    monkeypatch.setattr("totalmessage.app.store", IMessageStore(database))
    client = TestClient(app)
    chat_id = client.get("/api/chats").json()["chats"][0]["id"]

    detail = client.get(f"/api/chats/{chat_id}")

    assert detail.status_code == 200
    assert detail.json()["id"] == chat_id
    assert "next_offset" not in detail.json()
    assert "next_cursor" in detail.json()
    assert client.get("/api/chats/slack:channel-1").status_code == 404


def test_demo_mode_never_sends(monkeypatch) -> None:
    monkeypatch.setattr("totalmessage.app.store", IMessageStore(Path("/definitely/missing/chat.db")))
    client = TestClient(app)
    response = client.post("/api/chats/-2/messages", json={"text": "Hello"})
    assert response.status_code == 409


def test_blank_message_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr("totalmessage.app.store", IMessageStore(Path("/definitely/missing/chat.db")))
    client = TestClient(app)
    response = client.post("/api/chats/-2/messages", json={"text": "   "})
    assert response.status_code == 422


def test_send_targets_existing_sms_chat_by_guid(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    connection = sqlite3.connect(database)
    connection.execute(
        "UPDATE chat SET guid = 'SMS;-;+15555550100', chat_identifier = '+15555550100' WHERE ROWID = 1"
    )
    connection.execute("UPDATE handle SET id = '+15555550100' WHERE ROWID = 1")
    connection.execute("UPDATE message SET service = 'SMS' WHERE ROWID = 2")
    connection.commit()
    connection.close()
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("totalmessage.imessage.subprocess.run", fake_run)

    IMessageStore(database).send(1, "Reply in this thread")

    command, options = calls[0]
    assert command[0:2] == ["osascript", "-e"]
    assert command[-2:] == ["SMS;-;+15555550100", "Reply in this thread"]
    assert "first chat whose id is chatIdentifier" in command[2]
    assert "service type = iMessage" not in command[2]
    assert "buddy recipientAddress" not in command[2]
    assert options["timeout"] == 15


def test_send_targets_existing_group_chat_by_guid(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    connection = sqlite3.connect(database)
    connection.execute("UPDATE chat SET guid = 'iMessage;+;group-guid' WHERE ROWID = 1")
    connection.execute("INSERT INTO handle VALUES (2, 'second@example.com')")
    connection.execute("INSERT INTO chat_handle_join VALUES (1, 2)")
    connection.commit()
    connection.close()
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("totalmessage.imessage.subprocess.run", fake_run)

    IMessageStore(database).send(1, "Hello group")

    assert calls[0][0][-2:] == ["iMessage;+;group-guid", "Hello group"]


def test_api_confirms_send_and_deduplicates_retry(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    message_store = IMessageStore(database)
    attempts = []

    def fake_send(chat_id: int, text: str) -> None:
        attempts.append((chat_id, text))
        connection = sqlite3.connect(database)
        connection.execute(
            "INSERT INTO message VALUES (3, 'sent-guid', ?, 700000120000000000, 1, 1, 'iMessage', NULL, NULL)",
            (text,),
        )
        connection.execute("INSERT INTO chat_message_join VALUES (?, 3)", (chat_id,))
        connection.commit()
        connection.close()

    monkeypatch.setattr(message_store, "send", fake_send)
    monkeypatch.setattr("totalmessage.app.store", message_store)
    monkeypatch.setattr("totalmessage.app.outgoing_store", OutgoingStore(tmp_path / "outgoing.db"))
    client = TestClient(app)
    payload = {"text": "Confirmed reply", "request_id": "stable-request-1"}

    chat_id = "imessage:iMessage;-;friend@example.com"
    first = client.post(f"/api/chats/{chat_id}/messages", json=payload)
    retry = client.post(f"/api/chats/{chat_id}/messages", json=payload)

    assert first.status_code == 200
    assert first.json()["state"] == "confirmed"
    assert first.json()["message_id"] == 3
    assert retry.json()["state"] == "confirmed"
    assert attempts == [(1, "Confirmed reply")]


def test_api_reports_failed_when_send_is_not_confirmed(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "chat.db"
    make_database(database)
    message_store = IMessageStore(database)
    monkeypatch.setattr(message_store, "send", lambda chat_id, text: None)
    monkeypatch.setattr(
        message_store,
        "wait_for_outgoing_message",
        lambda chat_id, text, after_message_id: None,
    )
    monkeypatch.setattr("totalmessage.app.store", message_store)
    monkeypatch.setattr("totalmessage.app.outgoing_store", OutgoingStore(tmp_path / "outgoing.db"))

    response = TestClient(app).post(
        "/api/chats/imessage:iMessage;-;friend@example.com/messages",
        json={"text": "Missing reply", "request_id": "stable-request-2"},
    )

    assert response.status_code == 200
    assert response.json()["state"] == "failed"
    assert "did not appear" in response.json()["error"]


def classification_chat(text: str, *, sent_reply: bool = False) -> dict:
    messages = [
        {"id": 1, "text": text, "from_me": False, "has_text": True},
    ]
    if sent_reply:
        messages.append({"id": 2, "text": "Thanks!", "from_me": True, "has_text": True})
    return {
        "id": 10,
        "guid": "test-sender",
        "title": "Test sender",
        "preview": text,
        "participants": ["+15555550100"],
        "participant_names": ["+15555550100"],
        "is_group": False,
        "messages": messages,
    }


def test_local_rules_separate_people_attention_and_spam(tmp_path: Path) -> None:
    profiles = ClassificationStore(tmp_path / "classifications.db")
    classifier = MessageClassifier(profiles)

    attention = classifier.classify(classification_chat("Your verification code is 492193"))
    assert attention.category == "attention"

    profiles.unlock("test-sender")
    spam = classifier.classify(classification_chat("Flash sale: 50% off. Use code SAVE50"))
    assert spam.category == "spam"

    profiles.unlock("test-sender")
    people = classifier.classify(classification_chat("Want to grab coffee?", sent_reply=True))
    assert people.category == "people"


def test_unchanged_sender_result_is_reused(tmp_path: Path) -> None:
    class CountingClassifier(MessageClassifier):
        calls = 0

        @property
        def api_configured(self) -> bool:
            return True

        def _llm_result(self, chat):
            self.calls += 1
            from totalmessage.classification import ClassificationResult

            return ClassificationResult(category="people", confidence=0.9, reason="Personal outreach")

    classifier = CountingClassifier(ClassificationStore(tmp_path / "classifications.db"))
    chat = classification_chat("Hi, Maya gave me your number. Are you free tomorrow?")

    first = classifier.classify(chat)
    second = classifier.classify(chat)

    assert first.category == second.category == "people"
    assert classifier.calls == 1
    assert first.updated_at == second.updated_at


def test_manual_choice_is_locked_against_future_messages(tmp_path: Path) -> None:
    profiles = ClassificationStore(tmp_path / "classifications.db")
    classifier = MessageClassifier(profiles)
    chat = classification_chat("A message the user recognizes")

    manual = classifier.set_manual(chat, "people")
    chat["messages"][0]["text"] = "Flash sale: 50% off. Use code SAVE50"
    result = classifier.classify(chat)

    assert manual.manually_locked is True
    assert result.category == "people"
    assert result.source == "manual"
