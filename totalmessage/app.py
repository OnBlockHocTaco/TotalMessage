from __future__ import annotations

import os
import threading
import uuid
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from dotenv import load_dotenv

from .classification import Category, ClassificationStore, MessageClassifier
from .imessage import IMessageStore, MessagesPermissionError, SendMessageError
from .messenger import MessengerImportError, MessengerStore
from .messenger_browser import MessengerBrowser, MessengerBrowserError
from .outgoing import IdempotencyConflict, OutgoingStore
from .providers import (
    DemoProvider,
    IMessageProvider,
    InvalidChatIdentifier,
    MessageProvider,
    MessengerProvider,
    ProviderRegistry,
)


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
load_dotenv(ROOT.parent / ".env")
store = IMessageStore()
messenger_store = MessengerStore()
messenger_browser = MessengerBrowser(messenger_store)
providers = ProviderRegistry(
    IMessageProvider(lambda: store),
    MessengerProvider(lambda: messenger_store, lambda: messenger_browser),
    fallback=DemoProvider(),
)
classification_store = ClassificationStore()
classifier = MessageClassifier(classification_store)
outgoing_store = OutgoingStore()
app = FastAPI(title="TotalMessage", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.on_event("startup")
def start_messenger_browser() -> None:
    if "PYTEST_CURRENT_TEST" not in os.environ:
        messenger_browser.autostart()


@app.on_event("shutdown")
def stop_messenger_browser() -> None:
    messenger_browser.shutdown()


class OutgoingMessage(BaseModel):
    text: str = Field(min_length=1, max_length=10_000)
    request_id: str = Field(
        default_factory=lambda: uuid.uuid4().hex,
        min_length=8,
        max_length=100,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )


class ManualClassification(BaseModel):
    category: Category


class ClassificationRun(BaseModel):
    limit: int = Field(default=30, ge=1, le=100)
    force: bool = False


def _provider_for_chat(chat_id: str) -> tuple[MessageProvider, str]:
    try:
        return providers.for_chat(chat_id)
    except InvalidChatIdentifier as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


def _cursor(cursor: str | None, offset: int | None) -> str | None:
    """Keep offset as a temporary client compatibility shim; adapters see cursors."""
    return cursor if cursor is not None else (str(offset) if offset is not None else None)


def _with_classification(chat_item: dict) -> dict:
    return {**chat_item, "classification": classifier.display_for(chat_item)}


def _messenger_http_error(error: MessengerBrowserError) -> HTTPException:
    """Translate browser failures without presenting them as data conflicts."""
    detail = str(error)
    normalized = detail.lower()
    if any(
        phrase in normalized
        for phrase in ("not signed in", "login expired", "not connected", "reconnect messenger")
    ):
        status_code = 401
    elif "timed out" in normalized or "timeout" in normalized:
        status_code = 504
    elif any(
        phrase in normalized
        for phrase in ("only in the export", "not been matched to a live thread")
    ):
        status_code = 409
    else:
        status_code = 503
    return HTTPException(status_code=status_code, detail=detail)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/status")
def status() -> dict:
    provider = providers.inbox()
    current = provider.status()
    provider_statuses = {}
    for name in ("imessage", "messenger"):
        item = providers.get(name)
        if item is None:
            continue
        item_status = item.status()
        provider_statuses[name] = {
            "connected": item_status.connected,
            "mode": item_status.mode,
            "detail": item_status.detail,
            "capabilities": item.capabilities().public(),
            "metadata": item.metadata(),
        }
    return {
        "connected": current.connected,
        "mode": current.mode,
        "provider": provider.provider,
        "detail": current.detail,
        "capabilities": providers.capabilities(),
        "providers": provider_statuses,
    }


@app.put("/api/providers/messenger/import")
async def import_messenger(
    request: Request,
    owner_name: str = Query("", max_length=300),
    filename: str = Query("messenger-export.zip", max_length=500),
) -> dict:
    """Stream a local Meta export to disk, then build the local Messenger index."""
    if not owner_name.strip():
        raise HTTPException(
            status_code=422,
            detail="Enter your Facebook profile name so TotalMessage can identify your sent messages.",
        )
    suffix = Path(filename).suffix.lower()
    if suffix != ".zip":
        raise HTTPException(status_code=422, detail="Choose the ZIP file downloaded from Messenger.")
    upload_dir = messenger_store.imports_dir / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    upload = upload_dir / f"{uuid.uuid4().hex}.zip"
    size = 0
    try:
        with upload.open("wb") as target:
            async for chunk in request.stream():
                size += len(chunk)
                if size > 20 * 1024**3:
                    raise HTTPException(status_code=413, detail="Messenger ZIP exceeds the 20 GB upload limit.")
                target.write(chunk)
        if size == 0:
            raise HTTPException(status_code=422, detail="The selected Messenger ZIP is empty.")
        result = messenger_store.import_path(upload, owner_name)
        return {"ok": True, **result.public(), "sync_cursor": messenger_store.sync_cursor()}
    except MessengerImportError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    finally:
        upload.unlink(missing_ok=True)


@app.post("/api/providers/messenger/connect")
def connect_messenger() -> dict:
    """Open the dedicated Messenger Chrome profile for interactive login."""
    try:
        return {"ok": True, "browser": messenger_browser.begin_login()}
    except MessengerBrowserError as error:
        raise _messenger_http_error(error) from error


@app.post("/api/providers/messenger/connect/complete")
def complete_messenger_login() -> dict:
    """Verify login, persist the profile, switch to headless mode, and sync."""
    try:
        result = messenger_browser.finish_login()
        return {"ok": True, "sync": result, "browser": messenger_browser.status()}
    except MessengerBrowserError as error:
        raise _messenger_http_error(error) from error


@app.post("/api/providers/messenger/sync")
def sync_messenger() -> dict:
    try:
        result = messenger_browser.sync_now()
        return {"ok": True, "sync": result, "browser": messenger_browser.status()}
    except MessengerBrowserError as error:
        raise _messenger_http_error(error) from error


@app.delete("/api/providers/messenger/cache")
def delete_messenger_cache() -> dict:
    """Irreversibly delete all app-owned Messenger data without syncing."""
    try:
        result = messenger_browser.delete_cache()
        return {"ok": True, "deleted": result, "browser": messenger_browser.status()}
    except MessengerBrowserError as error:
        raise _messenger_http_error(error) from error


@app.post("/api/providers/messenger/conversations/older")
def sync_older_messenger_conversations() -> dict:
    """Scroll Messenger's rendered inbox and cache the next conversation batch."""
    try:
        result = messenger_browser.sync_older_conversations()
        return {"ok": True, "sync": result, "browser": messenger_browser.status()}
    except MessengerBrowserError as error:
        raise _messenger_http_error(error) from error


@app.get("/api/classifications/status")
def classification_status() -> dict:
    return {
        "api_configured": classifier.api_configured,
        "model": classifier.model,
        "database": str(classification_store.database),
    }


@app.get("/api/chats")
def chats(
    limit: int = Query(60, ge=1, le=200),
    cursor: str | None = Query(None),
    sync_cursor: str | None = Query(None),
    offset: int | None = Query(None, ge=0, deprecated=True),
) -> dict:
    provider = providers.inbox()
    try:
        current_sync_cursor = provider.sync_cursor()
        if sync_cursor is not None and sync_cursor == current_sync_cursor:
            return {
                "mode": provider.provider,
                "provider": provider.provider,
                "unchanged": True,
                "sync_cursor": current_sync_cursor,
                "chats": [],
                "capabilities": provider.capabilities().public(),
                **provider.metadata(),
            }
        page = provider.list_chats(limit, _cursor(cursor, offset))
        return {
            "mode": provider.provider,
            "provider": provider.provider,
            "chats": [_with_classification(item) for item in page.chats],
            **provider.metadata(),
            "has_more": page.next_cursor is not None,
            "next_cursor": page.next_cursor,
            "sync_cursor": page.sync_cursor,
            "capabilities": provider.capabilities().public(),
        }
    except InvalidChatIdentifier as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except MessagesPermissionError:
        # The database can become unavailable between status and listing.
        fallback = providers.fallback
        if fallback is None:
            raise
        page = fallback.list_chats(limit, _cursor(cursor, offset))
        return {
            "mode": fallback.provider,
            "provider": fallback.provider,
            "chats": [_with_classification(item) for item in page.chats],
            "has_more": page.next_cursor is not None,
            "next_cursor": page.next_cursor,
            "sync_cursor": page.sync_cursor,
            "capabilities": fallback.capabilities().public(),
        }


@app.get("/api/chats/{chat_id}")
def chat(
    chat_id: str,
    limit: int = Query(100, ge=1, le=500),
    cursor: str | None = Query(None),
    offset: int | None = Query(None, ge=0, deprecated=True),
) -> dict:
    provider, native_id = _provider_for_chat(chat_id)
    try:
        result = provider.fetch_history(native_id, limit, _cursor(cursor, offset)).chat
    except InvalidChatIdentifier as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except MessagesPermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    if result is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return _with_classification(result)


@app.post("/api/chats/{chat_id}/sync")
def sync_chat_history(
    chat_id: str,
    older: bool = Query(False),
    target_count: int = Query(30, ge=1, le=500),
) -> dict:
    provider, native_id = _provider_for_chat(chat_id)
    if provider.provider != "messenger":
        raise HTTPException(status_code=409, detail="This conversation is not a Messenger chat.")
    try:
        result = messenger_browser.sync_chat(
            native_id,
            older=older,
            target_count=target_count,
        )
        return {"ok": True, "sync": result, "browser": messenger_browser.status()}
    except MessengerBrowserError as error:
        raise _messenger_http_error(error) from error


@app.get("/api/providers/{provider_name}/attachments/{attachment_id}", include_in_schema=False)
def attachment(provider_name: str, attachment_id: str) -> FileResponse:
    provider = providers.get(provider_name)
    if provider is None or not provider.capabilities().attachments:
        raise HTTPException(status_code=404, detail="Attachment provider not found.")
    try:
        current = provider.attachment_file(attachment_id)
    except MessagesPermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    if current is None:
        raise HTTPException(status_code=404, detail="Attachment not found.")
    path, mime_type, name = current
    disposition = "inline" if mime_type.startswith("image/") else "attachment"
    return FileResponse(
        path,
        media_type=mime_type,
        filename=name,
        content_disposition_type=disposition,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/attachments/{attachment_id}", include_in_schema=False, deprecated=True)
def legacy_attachment(attachment_id: str) -> FileResponse:
    """Compatibility route for attachment URLs emitted before providers were scoped."""
    return attachment(providers.active().provider, attachment_id)


@app.post("/api/classifications/run")
def run_classifications(request: ClassificationRun) -> dict:
    provider = providers.inbox()
    source = provider.list_chats(request.limit).chats
    classified = 0
    reused = 0
    errors: list[str] = []
    for summary in source:
        detail_provider, native_id = _provider_for_chat(summary["id"])
        detail = detail_provider.fetch_history(native_id, 30).chat
        if detail is None:
            continue
        before = classifier.cached_for(detail)
        try:
            result = classifier.classify(detail, force=request.force)
        except Exception as error:  # keep one API failure from breaking the inbox
            errors.append(f"{detail['title']}: {error}")
            continue
        if before and before.updated_at == result.updated_at:
            reused += 1
        else:
            classified += 1
    return {
        "classified": classified,
        "reused": reused,
        "errors": errors[:3],
        "api_configured": classifier.api_configured,
    }


@app.put("/api/chats/{chat_id}/classification")
def set_chat_classification(chat_id: str, selection: ManualClassification) -> dict:
    provider, native_id = _provider_for_chat(chat_id)
    detail = provider.fetch_history(native_id, 30).chat
    if detail is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {"classification": classifier.set_manual(detail, selection.category).public()}


@app.delete("/api/chats/{chat_id}/classification")
def reset_chat_classification(chat_id: str) -> dict:
    provider, native_id = _provider_for_chat(chat_id)
    detail = provider.fetch_history(native_id, 30).chat
    if detail is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    classification_store.unlock(classifier.sender_key(detail))
    return {"classification": classifier.classify(detail).public()}


@app.post("/api/chats/{chat_id}/messages")
def send_message(chat_id: str, outgoing: OutgoingMessage) -> dict:
    text = outgoing.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Message cannot be blank.")
    provider, native_id = _provider_for_chat(chat_id)
    if not provider.capabilities().send:
        raise HTTPException(status_code=409, detail="Sending is not available for this conversation. Connect its provider first.")
    try:
        baseline = provider.send_cursor(native_id)
        attempt, created = outgoing_store.begin(outgoing.request_id, chat_id, text, baseline)
    except IdempotencyConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except MessagesPermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error

    if attempt.state != "sending":
        return attempt.public()

    dispatch_error: str | None = None
    message_id: str | int | None = None
    try:
        result = provider.send_message(
            native_id, text, attempt.baseline_message_id, dispatch=created
        )
        message_id = result.message_id
        dispatch_error = result.error
    except (MessagesPermissionError, SendMessageError) as error:
        dispatch_error = str(error)
    if message_id is not None:
        return outgoing_store.transition(
            outgoing.request_id, "confirmed", message_id=message_id
        ).public()

    detail = dispatch_error or "Message did not appear in the conversation before confirmation timed out."
    return outgoing_store.transition(outgoing.request_id, "failed", error=detail).public()


def main() -> None:
    host = "127.0.0.1"
    port = int(os.getenv("TOTALMESSAGE_PORT", "8765"))
    configured_export = os.getenv("MESSENGER_EXPORT_PATH")
    configured_owner = os.getenv("MESSENGER_OWNER_NAME", "")
    if configured_export and not messenger_store.status().connected:
        try:
            messenger_store.import_path(Path(configured_export), configured_owner)
        except MessengerImportError as error:
            print(f"Messenger import skipped: {error}")
    if os.getenv("TOTALMESSAGE_NO_BROWSER") != "1":
        threading.Timer(0.8, lambda: webbrowser.open(f"http://{host}:{port}")).start()
    uvicorn.run("totalmessage.app:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
