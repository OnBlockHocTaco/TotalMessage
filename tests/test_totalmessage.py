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
from totalmessage.messenger import MessengerImportError, MessengerStore
from totalmessage.providers import MessengerProvider
from totalmessage.outgoing import OutgoingStore


TYPEDSTREAM_MESSAGE = b64decode(
    "BAtzdHJlYW10eXBlZIHoA4QBQISEhBJOU0F0dHJpYnV0ZWRTdHJpbmcAhIQITlNPYmplY3QAhZKEhIQITlNTdHJpbmcBlIQBKyBTeW50aGV0aWMgaGVsbG8g8J+OiQpzZWNvbmQgbGluZYaEAmlJAR6ShISEDE5TRGljdGlvbmFyeQCUhAFpAIaG"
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
    assert detail is not None
    assert len(detail["messages"]) == 2
    assert store.web_chat_url(chat_id) == "https://www.messenger.com/t/987654321"
    assert store.latest_message_id(chat_id) == detail["messages"][-1]["id"]
    assert store.find_outgoing_message(chat_id, "My response", detail["messages"][0]["id"])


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
