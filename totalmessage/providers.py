from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from typing import Any, Callable, Protocol, runtime_checkable

from .demo import get_demo_chat, list_demo_chats
from .imessage import IMessageStore, SendMessageError
from .messenger import MessengerStore


class InvalidChatIdentifier(ValueError):
    """Raised when an API chat ID is not a valid provider-scoped identifier."""


def scoped_chat_id(provider: str, native_id: str) -> str:
    if not provider or ":" in provider or not native_id:
        raise InvalidChatIdentifier("Chat identifiers require a provider and native ID.")
    return f"{provider}:{native_id}"


def split_chat_id(chat_id: str) -> tuple[str, str]:
    provider, separator, native_id = chat_id.partition(":")
    if not separator or not provider or not native_id:
        raise InvalidChatIdentifier(
            "Chat ID must be provider-scoped, for example imessage:<guid>."
        )
    return provider, native_id


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    history: bool = True
    send: bool = False
    attachments: bool = False
    sync: bool = True

    def public(self) -> dict[str, bool]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ProviderStatus:
    connected: bool
    mode: str
    detail: str


@dataclass(frozen=True, slots=True)
class ChatPage:
    chats: list[dict[str, Any]]
    next_cursor: str | None
    sync_cursor: str


@dataclass(frozen=True, slots=True)
class HistoryPage:
    chat: dict[str, Any] | None
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class SendResult:
    message_id: str | int | None
    error: str | None = None


@runtime_checkable
class MessageProvider(Protocol):
    """Boundary every messaging provider implements.

    Native identifiers and pagination tokens are opaque outside the adapter.
    """

    provider: str

    def status(self) -> ProviderStatus: ...

    def capabilities(self) -> ProviderCapabilities: ...

    def metadata(self) -> dict[str, Any]: ...

    def list_chats(self, limit: int, cursor: str | None = None) -> ChatPage: ...

    def fetch_history(
        self, native_chat_id: str, limit: int, cursor: str | None = None
    ) -> HistoryPage: ...

    def sync_cursor(self) -> str: ...

    def send_cursor(self, native_chat_id: str) -> str: ...

    def send_message(
        self, native_chat_id: str, text: str, after_cursor: str, *, dispatch: bool = True
    ) -> SendResult: ...

    def attachment_file(self, attachment_id: str): ...

    def migrate_legacy_chat_id(self, legacy_id: str) -> str | None: ...


def _offset(cursor: str | None) -> int:
    if cursor is None:
        return 0
    try:
        value = int(cursor)
    except (TypeError, ValueError) as error:
        raise InvalidChatIdentifier("Invalid pagination cursor.") from error
    if value < 0:
        raise InvalidChatIdentifier("Invalid pagination cursor.")
    return value


class IMessageProvider:
    provider = "imessage"

    def __init__(self, store: IMessageStore | Callable[[], IMessageStore]) -> None:
        self._store_source = store

    @property
    def store(self) -> IMessageStore:
        return self._store_source() if callable(self._store_source) else self._store_source

    def status(self) -> ProviderStatus:
        current = self.store.status()
        return ProviderStatus(current.connected, current.mode, current.detail)

    def capabilities(self) -> ProviderCapabilities:
        connected = self.status().connected
        return ProviderCapabilities(send=connected, attachments=True)

    def metadata(self) -> dict[str, Any]:
        return {"contacts": self.store.contacts.summary()}

    def _public_chat(self, chat: dict[str, Any]) -> dict[str, Any]:
        guid = chat.get("guid")
        if not guid:
            raise InvalidChatIdentifier("An iMessage conversation is missing its GUID.")
        result = {**chat, "id": scoped_chat_id(self.provider, str(guid))}
        result["provider"] = self.provider
        result["source_app"] = "imessage"
        result["capabilities"] = self.capabilities().public()
        for message in result.get("messages", []):
            for attachment in message.get("attachments", []):
                attachment["url"] = (
                    f"/api/providers/{self.provider}/attachments/{attachment['id']}"
                )
        return result

    def list_chats(self, limit: int, cursor: str | None = None) -> ChatPage:
        offset = _offset(cursor)
        rows = self.store.list_chats(limit + 1, offset=offset)
        has_more = len(rows) > limit
        rows = rows[:limit]
        return ChatPage(
            chats=[self._public_chat(chat) for chat in rows],
            next_cursor=str(offset + len(rows)) if has_more else None,
            sync_cursor=self.sync_cursor(),
        )

    def fetch_history(
        self, native_chat_id: str, limit: int, cursor: str | None = None
    ) -> HistoryPage:
        offset = _offset(cursor)
        row_id = self.store.chat_row_id(native_chat_id)
        if row_id is None:
            return HistoryPage(None, None)
        chat = self.store.get_chat(row_id, limit, offset)
        if chat is None:
            return HistoryPage(None, None)
        public = self._public_chat(chat)
        next_offset = public.pop("next_offset")
        next_cursor = str(next_offset) if public["has_more"] else None
        public["next_cursor"] = next_cursor
        return HistoryPage(public, next_cursor)

    def sync_cursor(self) -> str:
        return self.store.sync_cursor()

    def send_cursor(self, native_chat_id: str) -> str:
        row_id = self.store.chat_row_id(native_chat_id)
        if row_id is None:
            raise SendMessageError("Conversation not found.")
        return str(self.store.latest_message_id(row_id))

    def send_message(
        self, native_chat_id: str, text: str, after_cursor: str, *, dispatch: bool = True
    ) -> SendResult:
        row_id = self.store.chat_row_id(native_chat_id)
        if row_id is None:
            raise SendMessageError("Conversation not found.")
        dispatch_error: str | None = None
        if dispatch:
            try:
                self.store.send(row_id, text)
            except SendMessageError as error:
                # AppleScript can time out after Messages accepted the send.
                dispatch_error = str(error)
        message_id = self.store.wait_for_outgoing_message(row_id, text, int(after_cursor))
        return SendResult(str(message_id) if message_id is not None else None, dispatch_error)

    def attachment_file(self, attachment_id: str):
        try:
            native_id = int(attachment_id)
        except ValueError:
            return None
        return self.store.attachment_file(native_id)

    def migrate_legacy_chat_id(self, legacy_id: str) -> str | None:
        """Resolve pre-provider API row IDs during the identifier migration."""
        try:
            row_id = int(legacy_id)
        except ValueError:
            return None
        chats = self.store.list_chats(1, chat_id=row_id)
        return str(chats[0]["guid"]) if chats and chats[0].get("guid") else None


class MessengerProvider:
    provider = "messenger"

    def __init__(
        self,
        store: MessengerStore | Callable[[], MessengerStore],
        browser: Any | Callable[[], Any] | None = None,
    ) -> None:
        self._store_source = store
        self._browser_source = browser

    @property
    def store(self) -> MessengerStore:
        return self._store_source() if callable(self._store_source) else self._store_source

    @property
    def browser(self) -> Any | None:
        return self._browser_source() if callable(self._browser_source) else self._browser_source

    def status(self) -> ProviderStatus:
        if self.browser is not None and self.browser.ready:
            current = self.browser.status()
            return ProviderStatus(True, "messenger-live", current["detail"])
        current = self.store.status()
        return ProviderStatus(current.connected, current.mode, current.detail)

    def capabilities(self) -> ProviderCapabilities:
        live = bool(self.browser is not None and self.browser.ready)
        return ProviderCapabilities(send=live, attachments=True, sync=live)

    def metadata(self) -> dict[str, Any]:
        browser = self.browser.status() if self.browser is not None else None
        return {
            "snapshot": not bool(browser and browser["authenticated"]),
            "owner_name": self.store.owner_name(),
            "cache_present": self.store.cache_present(),
            "browser": browser,
        }

    def _public_chat(self, chat: dict[str, Any]) -> dict[str, Any]:
        result = {**chat, "id": scoped_chat_id(self.provider, str(chat["id"]))}
        result["provider"] = self.provider
        result["source_app"] = self.provider
        result["capabilities"] = self.capabilities().public()
        return result

    def list_chats(self, limit: int, cursor: str | None = None) -> ChatPage:
        offset = _offset(cursor)
        rows = self.store.list_chats(limit + 1, offset=offset)
        has_more = len(rows) > limit
        rows = rows[:limit]
        return ChatPage(
            [self._public_chat(chat) for chat in rows],
            str(offset + len(rows)) if has_more else None,
            self.sync_cursor(),
        )

    def fetch_history(
        self, native_chat_id: str, limit: int, cursor: str | None = None
    ) -> HistoryPage:
        offset = _offset(cursor)
        live = bool(self.browser is not None and self.browser.ready)
        chat = self.store.get_chat(native_chat_id, limit, offset)
        if chat is None:
            return HistoryPage(None, None)
        public = self._public_chat(chat)
        next_offset = public.pop("next_offset")
        local_has_more = bool(public.pop("local_has_more", public["has_more"]))
        remote_has_more = bool(public.pop("remote_has_more", False))
        public["history_complete"] = not remote_has_more
        public["has_more"] = local_has_more or (live and remote_has_more)
        next_cursor = str(next_offset) if public["has_more"] else None
        public["next_cursor"] = next_cursor
        return HistoryPage(public, next_cursor)

    def sync_cursor(self) -> str:
        return self.store.sync_cursor()

    def send_cursor(self, native_chat_id: str) -> str:
        if not self.browser or not self.browser.ready:
            raise SendMessageError("Messenger is not connected. Reconnect its browser profile first.")
        return self.store.latest_message_id(native_chat_id)

    def send_message(
        self, native_chat_id: str, text: str, after_cursor: str, *, dispatch: bool = True
    ) -> SendResult:
        if not self.browser or not self.browser.ready:
            raise SendMessageError("Messenger is not connected. Reconnect its browser profile first.")
        try:
            message_id = self.browser.send_message(
                native_chat_id, text, after_cursor, dispatch=dispatch
            )
        except RuntimeError as error:
            raise SendMessageError(str(error)) from error
        return SendResult(message_id)

    def attachment_file(self, attachment_id: str):
        try:
            native_id = int(attachment_id)
        except ValueError:
            return None
        return self.store.attachment_file(native_id)

    def migrate_legacy_chat_id(self, legacy_id: str) -> str | None:
        return None


class DemoProvider:
    provider = "demo"

    def status(self) -> ProviderStatus:
        return ProviderStatus(False, "demo", "Preview data; no messaging provider is connected.")

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(send=False, attachments=False)

    def metadata(self) -> dict[str, Any]:
        return {}

    def _public_chat(self, chat: dict[str, Any]) -> dict[str, Any]:
        result = {**chat, "id": scoped_chat_id(self.provider, str(chat["guid"]))}
        result["provider"] = self.provider
        # Demo conversations mirror Apple's Messages app, even though their
        # provider is the local preview adapter.
        result["source_app"] = "imessage"
        result["capabilities"] = self.capabilities().public()
        return result

    def list_chats(self, limit: int, cursor: str | None = None) -> ChatPage:
        offset = _offset(cursor)
        available = list_demo_chats()
        rows = available[offset : offset + limit]
        next_offset = offset + len(rows)
        return ChatPage(
            [self._public_chat(chat) for chat in rows],
            str(next_offset) if next_offset < len(available) else None,
            self.sync_cursor(),
        )

    def fetch_history(
        self, native_chat_id: str, limit: int, cursor: str | None = None
    ) -> HistoryPage:
        offset = _offset(cursor)
        summary = next(
            (chat for chat in list_demo_chats() if str(chat["guid"]) == native_chat_id), None
        )
        if summary is None:
            return HistoryPage(None, None)
        chat = get_demo_chat(int(summary["id"]), limit, offset)
        if chat is None:
            return HistoryPage(None, None)
        public = self._public_chat(chat)
        next_offset = public.pop("next_offset")
        next_cursor = str(next_offset) if public["has_more"] else None
        public["next_cursor"] = next_cursor
        return HistoryPage(public, next_cursor)

    def sync_cursor(self) -> str:
        return "demo-v1"

    def send_cursor(self, native_chat_id: str) -> str:
        raise SendMessageError("Sending is disabled in demo mode. Connect Messages first.")

    def send_message(
        self, native_chat_id: str, text: str, after_cursor: str, *, dispatch: bool = True
    ) -> SendResult:
        raise SendMessageError("Sending is disabled in demo mode. Connect Messages first.")

    def attachment_file(self, attachment_id: str):
        return None

    def migrate_legacy_chat_id(self, legacy_id: str) -> str | None:
        try:
            row_id = int(legacy_id)
        except ValueError:
            return None
        chat = next((chat for chat in list_demo_chats() if chat["id"] == row_id), None)
        return str(chat["guid"]) if chat else None


class ProviderRegistry:
    def __init__(self, *providers: MessageProvider, fallback: MessageProvider | None = None) -> None:
        self._providers = {provider.provider: provider for provider in providers}
        self.fallback = fallback

    def active(self) -> MessageProvider:
        connected = self.connected()
        if connected:
            return connected[0]
        if self.fallback is None:
            raise LookupError("No messaging provider is available.")
        return self.fallback

    def connected(self) -> list[MessageProvider]:
        return [provider for provider in self._providers.values() if provider.status().connected]

    def inbox(self) -> MessageProvider:
        connected = self.connected()
        if not connected:
            if self.fallback is None:
                raise LookupError("No messaging provider is available.")
            return self.fallback
        if len(connected) == 1:
            return connected[0]
        return CombinedProvider(connected)

    def for_chat(self, chat_id: str) -> tuple[MessageProvider, str]:
        if ":" not in chat_id:
            # Transitional read support for bookmarked v1 URLs. All responses
            # and current clients use scoped identifiers.
            provider = self.active()
            native_id = provider.migrate_legacy_chat_id(chat_id)
            if native_id is None:
                raise InvalidChatIdentifier(
                    "Chat ID must be provider-scoped, for example imessage:<guid>."
                )
            return provider, native_id
        provider_name, native_id = split_chat_id(chat_id)
        provider = self._providers.get(provider_name)
        if provider is None and self.fallback and self.fallback.provider == provider_name:
            provider = self.fallback
        if provider is None:
            raise LookupError(f"Unknown messaging provider: {provider_name}.")
        return provider, native_id

    def get(self, provider_name: str) -> MessageProvider | None:
        if self.fallback and self.fallback.provider == provider_name:
            return self.fallback
        return self._providers.get(provider_name)

    def capabilities(self) -> dict[str, dict[str, bool]]:
        providers = [*self._providers.values()]
        if self.fallback:
            providers.append(self.fallback)
        return {provider.provider: provider.capabilities().public() for provider in providers}


class CombinedProvider:
    """Chronological view over all connected provider adapters."""

    provider = "mixed"

    def __init__(self, providers: list[MessageProvider]) -> None:
        self.providers = providers

    def status(self) -> ProviderStatus:
        labels = " + ".join(provider.provider for provider in self.providers)
        return ProviderStatus(True, self.provider, f"Connected providers: {labels}.")

    def capabilities(self) -> ProviderCapabilities:
        capabilities = [provider.capabilities() for provider in self.providers]
        return ProviderCapabilities(
            history=any(item.history for item in capabilities),
            send=any(item.send for item in capabilities),
            attachments=any(item.attachments for item in capabilities),
            sync=any(item.sync for item in capabilities),
        )

    def metadata(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "sources": [provider.provider for provider in self.providers],
        }
        for provider in self.providers:
            result.update(provider.metadata())
        return result

    def list_chats(self, limit: int, cursor: str | None = None) -> ChatPage:
        offset = _offset(cursor)
        needed = offset + limit + 1
        chats: list[dict[str, Any]] = []
        for provider in self.providers:
            provider_cursor: str | None = None
            provider_chats: list[dict[str, Any]] = []
            while len(provider_chats) < needed:
                page = provider.list_chats(min(500, needed - len(provider_chats)), provider_cursor)
                provider_chats.extend(page.chats)
                provider_cursor = page.next_cursor
                if provider_cursor is None:
                    break
            chats.extend(provider_chats)
        chats.sort(
            key=lambda chat: (str(chat.get("updated_at") or ""), str(chat.get("id") or "")),
            reverse=True,
        )
        page = chats[offset : offset + limit]
        return ChatPage(
            page,
            str(offset + len(page)) if offset + len(page) < len(chats) else None,
            self.sync_cursor(),
        )

    def sync_cursor(self) -> str:
        state = "|".join(
            f"{provider.provider}:{provider.sync_cursor()}" for provider in self.providers
        )
        return hashlib.sha256(state.encode()).hexdigest()

    def fetch_history(
        self, native_chat_id: str, limit: int, cursor: str | None = None
    ) -> HistoryPage:
        raise InvalidChatIdentifier("Conversation history must use a provider-scoped ID.")

    def send_cursor(self, native_chat_id: str) -> str:
        raise SendMessageError("Conversation sending must use a provider-scoped ID.")

    def send_message(
        self, native_chat_id: str, text: str, after_cursor: str, *, dispatch: bool = True
    ) -> SendResult:
        raise SendMessageError("Conversation sending must use a provider-scoped ID.")

    def attachment_file(self, attachment_id: str):
        return None

    def migrate_legacy_chat_id(self, legacy_id: str) -> str | None:
        return None
