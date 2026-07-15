from __future__ import annotations

import importlib.util
import json
import os
import queue
import re
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .messenger import MessengerStore, _default_data_dir


MESSENGER_URL = "https://www.messenger.com/"


class MessengerBrowserError(RuntimeError):
    """Raised when the local Messenger browser cannot complete an operation."""


@dataclass(slots=True)
class BrowserState:
    state: str = "disconnected"
    running: bool = False
    authenticated: bool = False
    headless: bool = True
    detail: str = "Connect a dedicated Chrome profile to Messenger."
    last_sync: str | None = None
    last_error: str | None = None

    def public(self, profile_dir: Path, available: bool) -> dict[str, Any]:
        return {
            **asdict(self),
            "available": available,
            "profile_dir": str(profile_dir),
        }


@dataclass(slots=True)
class _Command:
    action: str
    args: tuple[Any, ...]
    complete: threading.Event
    result: Any = None
    error: BaseException | None = None


class MessengerBrowser:
    """Own a persistent Messenger Chrome profile on one browser-safe thread."""

    def __init__(
        self,
        store: MessengerStore,
        profile_dir: Path | None = None,
        poll_seconds: float | None = None,
    ) -> None:
        self.store = store
        self.profile_dir = profile_dir or _default_data_dir() / "messenger-browser-profile"
        self.marker = self.profile_dir / ".totalmessage-authenticated"
        self.poll_seconds = poll_seconds or float(os.getenv("MESSENGER_POLL_SECONDS", "20"))
        self.chat_limit = max(1, min(int(os.getenv("MESSENGER_SYNC_CHAT_LIMIT", "20")), 100))
        self._commands: queue.Queue[_Command] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._state = BrowserState()
        self._state_lock = threading.RLock()

    @property
    def available(self) -> bool:
        try:
            return importlib.util.find_spec("playwright.sync_api") is not None
        except ModuleNotFoundError:
            return False

    @property
    def ready(self) -> bool:
        with self._state_lock:
            return self._state.running and self._state.authenticated

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            return self._state.public(self.profile_dir, self.available)

    def autostart(self) -> None:
        if self.marker.exists() and os.getenv("TOTALMESSAGE_NO_MESSENGER_BROWSER") != "1":
            try:
                self.start(headless=os.getenv("MESSENGER_BROWSER_HEADLESS", "1") != "0", wait=False)
            except MessengerBrowserError:
                pass

    def start(self, *, headless: bool = True, wait: bool = True) -> dict[str, Any]:
        return self._request("start", headless, wait=wait, timeout=90)

    def begin_login(self) -> dict[str, Any]:
        return self._request("begin_login", timeout=90)

    def finish_login(self) -> dict[str, Any]:
        return self._request("finish_login", timeout=180)

    def sync_now(self) -> dict[str, Any]:
        return self._request("sync", timeout=180)

    def send_message(
        self, chat_id: str, text: str, after_cursor: str, *, dispatch: bool
    ) -> str | None:
        return self._request("send", chat_id, text, after_cursor, dispatch, timeout=90)

    def shutdown(self) -> None:
        if self._thread and self._thread.is_alive():
            try:
                self._request("stop", timeout=15)
            except MessengerBrowserError:
                pass

    def _request(
        self,
        action: str,
        *args: Any,
        wait: bool = True,
        timeout: float = 60,
    ) -> Any:
        if not self.available:
            raise MessengerBrowserError(
                "Messenger browser support is not installed. Run `uv sync` and restart TotalMessage."
            )
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run,
                name="totalmessage-messenger-browser",
                daemon=True,
            )
            self._thread.start()
        command = _Command(action, args, threading.Event())
        self._commands.put(command)
        if not wait:
            return self.status()
        if not command.complete.wait(timeout):
            raise MessengerBrowserError(f"Messenger browser timed out while trying to {action.replace('_', ' ')}.")
        if command.error:
            if isinstance(command.error, MessengerBrowserError):
                raise command.error
            raise MessengerBrowserError(str(command.error)) from command.error
        return command.result

    def _set_state(self, **changes: Any) -> None:
        with self._state_lock:
            for key, value in changes.items():
                setattr(self._state, key, value)

    def _run(self) -> None:
        playwright = context = page = None
        next_poll: float | None = None
        try:
            from playwright.sync_api import sync_playwright

            playwright = sync_playwright().start()
            while True:
                timeout = 0.5
                if next_poll is not None:
                    timeout = max(0.05, min(0.5, next_poll - time.monotonic()))
                try:
                    command = self._commands.get(timeout=timeout)
                except queue.Empty:
                    command = None

                if command is not None:
                    try:
                        if command.action == "stop":
                            command.result = self.status()
                            command.complete.set()
                            break
                        if command.action in {"start", "begin_login"}:
                            headless = bool(command.args[0]) if command.action == "start" else False
                            if context is not None:
                                context.close()
                            context, page = self._launch(playwright, headless)
                            authenticated = self._is_logged_in(page)
                            state = "connected" if authenticated else ("awaiting_login" if not headless else "login_required")
                            detail = (
                                "Messenger is connected and syncing in the background."
                                if authenticated
                                else "Sign in to Messenger in the Chrome window, including any PIN or security check."
                            )
                            self._set_state(
                                state=state,
                                running=True,
                                authenticated=authenticated,
                                headless=headless,
                                detail=detail,
                                last_error=None,
                            )
                            next_poll = time.monotonic() if authenticated and headless else None
                            command.result = self.status()
                        elif command.action == "finish_login":
                            if page is None:
                                raise MessengerBrowserError("Open the Messenger sign-in window first.")
                            if not self._is_logged_in(page):
                                raise MessengerBrowserError(
                                    "Messenger is not signed in yet. Finish login, any 2FA prompt, and encrypted-history PIN first."
                                )
                            self.profile_dir.mkdir(parents=True, exist_ok=True)
                            self.marker.write_text(datetime.now(UTC).isoformat(), encoding="utf-8")
                            if context is not None:
                                context.close()
                            background_headless = os.getenv("MESSENGER_BROWSER_HEADLESS", "1") != "0"
                            context, page = self._launch(playwright, background_headless)
                            self._set_state(
                                state="syncing",
                                running=True,
                                authenticated=True,
                                headless=background_headless,
                                detail="Messenger login saved; performing the first sync.",
                                last_error=None,
                            )
                            command.result = self._sync(page)
                            next_poll = time.monotonic() + self.poll_seconds
                        elif command.action == "sync":
                            if page is None:
                                context, page = self._launch(playwright, True)
                            if not self._is_logged_in(page):
                                self._set_state(
                                    state="login_required",
                                    running=True,
                                    authenticated=False,
                                    detail="Messenger needs you to reconnect the dedicated Chrome profile.",
                                )
                                raise MessengerBrowserError("Messenger login expired. Reconnect Messenger first.")
                            command.result = self._sync(page)
                            next_poll = time.monotonic() + self.poll_seconds
                        elif command.action == "send":
                            if page is None or not self._is_logged_in(page):
                                raise MessengerBrowserError("Messenger is not connected. Reconnect it before sending.")
                            command.result = self._send(page, *command.args)
                            next_poll = time.monotonic() + self.poll_seconds
                        else:
                            raise MessengerBrowserError(f"Unknown Messenger browser action: {command.action}")
                    except BaseException as error:
                        command.error = error
                        if not isinstance(error, MessengerBrowserError):
                            self._diagnostic(page, error)
                        self._set_state(last_error=str(error))
                    finally:
                        command.complete.set()

                if (
                    command is None
                    and page is not None
                    and next_poll is not None
                    and time.monotonic() >= next_poll
                ):
                    try:
                        self._sync(page)
                    except BaseException as error:
                        self._diagnostic(page, error)
                        self._set_state(last_error=str(error), detail="Messenger sync paused after a browser error.")
                    next_poll = time.monotonic() + self.poll_seconds
        except BaseException as error:
            self._set_state(
                state="error",
                running=False,
                authenticated=False,
                detail="Messenger browser could not start.",
                last_error=str(error),
            )
            while True:
                try:
                    pending = self._commands.get_nowait()
                except queue.Empty:
                    break
                pending.error = error
                pending.complete.set()
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if playwright is not None:
                try:
                    playwright.stop()
                except Exception:
                    pass
            self._set_state(running=False)

    def _launch(self, playwright: Any, headless: bool) -> tuple[Any, Any]:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        channel = os.getenv("MESSENGER_BROWSER_CHANNEL", "chrome")
        try:
            context = playwright.chromium.launch_persistent_context(
                str(self.profile_dir),
                channel=channel,
                headless=headless,
                viewport={"width": 1440, "height": 1000},
                locale="en-US",
                args=["--disable-background-timer-throttling"],
            )
        except Exception as error:
            raise MessengerBrowserError(
                f"Could not open {channel.title()}. Install Google Chrome or set MESSENGER_BROWSER_CHANNEL to a Playwright Chromium channel. ({error})"
            ) from error
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(15_000)
        page.goto(MESSENGER_URL, wait_until="domcontentloaded", timeout=60_000)
        return context, page

    @staticmethod
    def _is_logged_in(page: Any) -> bool:
        url = page.url.lower()
        if any(part in url for part in ("/login", "/checkpoint", "recover")):
            return False
        if page.locator('input[name="email"], input[name="pass"]').count():
            return False
        return bool(
            page.locator('a[href*="/t/"], [aria-label="Chats"], [aria-label*="New message"]').count()
        )

    def _sync(self, page: Any) -> dict[str, Any]:
        self._set_state(state="syncing", detail="Fetching recent Messenger conversations.")
        page.goto(MESSENGER_URL, wait_until="domcontentloaded", timeout=60_000)
        try:
            page.wait_for_selector('a[href*="/t/"]', timeout=20_000)
        except Exception:
            if not self._is_logged_in(page):
                self._set_state(
                    state="login_required",
                    authenticated=False,
                    detail="Messenger needs you to reconnect the dedicated Chrome profile.",
                )
                raise MessengerBrowserError("Messenger login expired. Reconnect Messenger first.")

        conversations = page.evaluate(_CONVERSATION_EXTRACTOR)
        unique: dict[str, dict[str, Any]] = {}
        for item in conversations:
            match = re.search(r"/t/([^/?#]+)", str(item.get("href") or ""))
            if not match:
                continue
            thread_id = match.group(1)
            if thread_id not in unique:
                item["thread_id"] = thread_id
                unique[thread_id] = item

        synced = 0
        changed = 0
        for conversation in list(unique.values())[: self.chat_limit]:
            preview = str(conversation.get("preview") or "").strip()
            needs_history = self.store.web_conversation_needs_sync(conversation["thread_id"], preview)
            self.store.upsert_web_conversation(conversation, [])
            if not needs_history:
                continue
            page.goto(conversation["href"], wait_until="domcontentloaded", timeout=60_000)
            try:
                page.wait_for_selector('[role="main"]', timeout=15_000)
            except Exception:
                pass
            messages = page.evaluate(_MESSAGE_EXTRACTOR)
            if messages:
                self.store.upsert_web_conversation(conversation, messages)
                changed += 1
            synced += 1

        now = datetime.now(UTC).isoformat()
        self._set_state(
            state="connected",
            running=True,
            authenticated=True,
            headless=True,
            detail=f"Messenger is live; checked {len(unique)} recent conversations.",
            last_sync=now,
            last_error=None,
        )
        return {"ok": True, "conversations": len(unique), "opened": synced, "changed": changed, "last_sync": now}

    def _send(
        self, page: Any, chat_id: str, text: str, after_cursor: str, dispatch: bool
    ) -> str | None:
        existing = self.store.find_outgoing_message(chat_id, text, after_cursor)
        if not dispatch and existing:
            return existing
        url = self.store.web_chat_url(chat_id)
        if not url:
            raise MessengerBrowserError("This conversation is only in the export and has not been matched to a live Messenger thread yet.")
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        composer = page.locator(
            '[role="textbox"][contenteditable="true"][aria-label*="Message"], '
            '[contenteditable="true"][data-lexical-editor="true"]'
        ).last
        composer.wait_for(state="visible", timeout=20_000)
        if dispatch:
            composer.click()
            composer.fill(text)
            composer.press("Enter")
        page.get_by_text(text, exact=True).last.wait_for(state="visible", timeout=25_000)
        thread_id = self.store.web_thread_id(chat_id)
        conversation = {
            "thread_id": thread_id,
            "href": url,
            "title": self.store.chat_title(chat_id) or "Messenger conversation",
            "preview": text,
            "unread": False,
        }
        messages = page.evaluate(_MESSAGE_EXTRACTOR)
        self.store.upsert_web_conversation(conversation, messages)
        return self.store.find_outgoing_message(chat_id, text, after_cursor)

    def _diagnostic(self, page: Any, error: BaseException) -> None:
        if page is None:
            return
        diagnostic_dir = self.profile_dir.parent / "messenger-diagnostics"
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        try:
            page.screenshot(path=str(diagnostic_dir / f"{stamp}.png"), full_page=False)
            (diagnostic_dir / f"{stamp}.json").write_text(
                json.dumps(
                    {"url": page.url, "title": page.title(), "error": str(error)},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass


_CONVERSATION_EXTRACTOR = r"""
() => {
  const result = [];
  const seen = new Set();
  for (const link of document.querySelectorAll('a[href*="/t/"]')) {
    const href = new URL(link.href, location.href).href;
    const match = href.match(/\/t\/([^/?#]+)/);
    if (!match || seen.has(match[1])) continue;
    const label = (link.getAttribute('aria-label') || '').trim();
    const lines = (link.innerText || '').split('\n').map(v => v.trim()).filter(Boolean);
    const title = label || lines[0] || 'Messenger conversation';
    const preview = lines.slice(1).filter(v => !/^\d{1,2}:\d{2}/.test(v)).join(' · ').slice(0, 1000);
    const unread = link.querySelector('[aria-label*="unread" i], [data-visualcompletion="ignore-dynamic"]') !== null
      || /unread/i.test(label);
    seen.add(match[1]);
    result.push({ href, title, preview, unread });
  }
  return result;
}
"""


_MESSAGE_EXTRACTOR = r"""
() => {
  const scope = document.querySelector('[data-scope="messages_table"]') || document.querySelector('[role="main"]');
  if (!scope) return [];
  let rows = [...scope.querySelectorAll('[role="row"]')];
  if (!rows.length) rows = [...scope.querySelectorAll('[data-message-id], [aria-label*="sent" i]')];
  const captured = Date.now();
  return rows.map((row, index) => {
    const aria = row.getAttribute('aria-label') || '';
    const headings = [...row.querySelectorAll('h4, h5, [role="heading"]')]
      .map(node => (node.innerText || '').trim()).filter(Boolean);
    const sender = headings[0] || (/^you sent/i.test(aria) ? 'You' : null);
    const candidates = [...row.querySelectorAll('[dir="auto"]')]
      .map(node => (node.innerText || '').trim())
      .filter(value => value && value !== sender && value.length < 10000);
    const text = [...new Set(candidates)].join('\n').trim();
    const time = row.querySelector('time, abbr');
    const rawTime = time?.getAttribute('datetime') || time?.getAttribute('title') || '';
    const parsed = Date.parse(rawTime);
    const box = row.getBoundingClientRect();
    const fromMe = /^you sent/i.test(aria) || (!sender && box.left + box.width / 2 > window.innerWidth * .56);
    const images = [...row.querySelectorAll('img[src]')]
      .map(image => ({ url: image.currentSrc || image.src, name: image.alt || 'Messenger image', mime_type: 'image/jpeg', is_image: true }))
      .filter(item => /^https?:/.test(item.url) && !/emoji|profile|static\.xx\.fbcdn/i.test(item.url));
    return {
      external_id: row.getAttribute('data-message-id') || row.id || null,
      sender: fromMe ? 'You' : (sender || 'Messenger contact'),
      from_me: fromMe,
      text,
      has_text: Boolean(text),
      timestamp_ms: Number.isFinite(parsed) ? parsed : captured - (rows.length - index),
      attachments: images,
    };
  }).filter(item => item.has_text || item.attachments.length);
}
"""
