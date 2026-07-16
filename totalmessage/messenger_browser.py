from __future__ import annotations

import importlib.util
import json
import os
import queue
import random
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


class MessengerRateLimitError(MessengerBrowserError):
    """Raised when Messenger asks the connector to stop making requests."""


@dataclass(slots=True)
class BrowserState:
    state: str = "disconnected"
    running: bool = False
    authenticated: bool = False
    headless: bool = True
    detail: str = "Connect a dedicated Chrome profile to Messenger."
    last_sync: str | None = None
    last_error: str | None = None
    cooldown_until: str | None = None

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
        self.cooldown_marker = self.profile_dir / ".totalmessage-cooldown-until"
        configured_poll = poll_seconds if poll_seconds is not None else float(
            os.getenv("MESSENGER_POLL_SECONDS", "180")
        )
        self.poll_seconds = max(60.0, configured_poll)
        self.chat_limit = max(1, min(int(os.getenv("MESSENGER_SYNC_CHAT_LIMIT", "10")), 50))
        self.navigation_delay_seconds = max(
            0.0, float(os.getenv("MESSENGER_NAVIGATION_DELAY_SECONDS", "2"))
        )
        self.cooldown_seconds = max(
            300.0, float(os.getenv("MESSENGER_BLOCK_COOLDOWN_SECONDS", "3600"))
        )
        self.history_scroll_limit = max(
            1, min(int(os.getenv("MESSENGER_HISTORY_SCROLL_LIMIT", "12")), 50)
        )
        self._commands: queue.Queue[_Command] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._state = BrowserState()
        self._state_lock = threading.RLock()
        self._blocked_until = self._saved_cooldown_until()
        if self._blocked_until > time.time():
            self._set_state(
                state="cooldown",
                detail="Messenger temporarily limited access. Remote syncing is paused automatically.",
                cooldown_until=datetime.fromtimestamp(self._blocked_until, tz=UTC).isoformat(),
            )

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
            return {
                **self._state.public(self.profile_dir, self.available),
                "saved_login": self.marker.exists(),
            }

    def autostart(self) -> None:
        if self.marker.exists() and os.getenv("TOTALMESSAGE_NO_MESSENGER_BROWSER") != "1":
            try:
                self._ensure_not_cooling_down()
                self.start(headless=os.getenv("MESSENGER_BROWSER_HEADLESS", "1") != "0", wait=False)
            except MessengerBrowserError:
                pass

    def start(self, *, headless: bool = True, wait: bool = True) -> dict[str, Any]:
        return self._request("start", headless, wait=wait, timeout=90)

    def begin_login(self) -> dict[str, Any]:
        return self._request("begin_login", timeout=90)

    def finish_login(self) -> dict[str, Any]:
        # Kept for API compatibility. Sync now owns both login finalization and
        # ordinary refreshes so callers do not have to choose the right action.
        return self.sync_now()

    def sync_now(self) -> dict[str, Any]:
        return self._request("sync", timeout=180)

    def sync_chat(
        self, chat_id: str, *, older: bool = False, target_count: int | None = None
    ) -> dict[str, Any]:
        return self._request("sync_chat", chat_id, older, target_count, timeout=180)

    def sync_older_conversations(self) -> dict[str, Any]:
        return self._request("sync_older_conversations", timeout=180)

    def delete_cache(self) -> dict[str, int | bool]:
        """Delete all app-owned Messenger data and leave remote syncing paused."""
        if self._thread is not None and self._thread.is_alive():
            return self._request("delete_cache", timeout=60)
        deleted = self.store.delete_cache()
        self._set_state(
            state="disconnected",
            running=False,
            authenticated=False,
            detail="Messenger data deleted. Log in or sync when you are ready.",
            last_sync=None,
            last_error=None,
        )
        return deleted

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
        if action not in {"stop", "delete_cache"}:
            self._ensure_not_cooling_down()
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

    def _next_poll_delay(self) -> float:
        """Spread background checks out so restarts do not create a fixed request pattern."""
        return self.poll_seconds * random.uniform(0.9, 1.1)

    def _saved_cooldown_until(self) -> float:
        try:
            return float(self.cooldown_marker.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0.0

    def _begin_cooldown(self, error: BaseException) -> None:
        self._blocked_until = time.time() + self.cooldown_seconds
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.cooldown_marker.write_text(str(self._blocked_until), encoding="utf-8")
        cooldown_until = datetime.fromtimestamp(self._blocked_until, tz=UTC).isoformat()
        self._set_state(
            state="cooldown",
            detail="Messenger temporarily limited access. Remote syncing is paused automatically.",
            last_error=str(error),
            cooldown_until=cooldown_until,
        )

    def _ensure_not_cooling_down(self) -> None:
        remaining = self._blocked_until - time.time()
        if remaining > 0:
            minutes = max(1, int((remaining + 59) // 60))
            raise MessengerBrowserError(
                f"Messenger syncing is cooling down for about {minutes} more minute"
                f"{'s' if minutes != 1 else ''}."
            )
        if self._blocked_until:
            self._blocked_until = 0.0
            self.cooldown_marker.unlink(missing_ok=True)
            self._set_state(cooldown_until=None)

    def _profile_is_locked(self) -> bool:
        """Return whether Chrome currently owns the persistent profile lock."""
        return os.path.lexists(self.profile_dir / "SingletonLock")

    def _wait_for_profile_release(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        released_at: float | None = None
        while time.monotonic() < deadline:
            if self._profile_is_locked():
                released_at = None
            elif released_at is None:
                released_at = time.monotonic()
            elif time.monotonic() - released_at >= 0.5:
                return True
            time.sleep(0.05)
        return bool(released_at is not None and not self._profile_is_locked())

    @staticmethod
    def _page_is_open(page: Any) -> bool:
        if page is None:
            return False
        try:
            return not bool(page.is_closed())
        except (AttributeError, TypeError):
            # Lightweight test doubles and older Playwright pages may not expose
            # is_closed. Treat them as open until an operation proves otherwise.
            return True
        except Exception:
            return False

    def _release_browser_session(self, playwright: Any, context: Any) -> Any:
        """Close the current persistent context and recover a wedged driver once."""
        if context is not None:
            try:
                context.close()
            except Exception:
                # A lost Playwright connection can leave its Chrome child alive.
                # The driver restart below is the safe owner-scoped cleanup path.
                pass
        if self._wait_for_profile_release():
            return playwright

        try:
            playwright.stop()
        except Exception:
            pass
        if not self._wait_for_profile_release():
            raise MessengerBrowserError(
                "The dedicated Messenger Chrome profile is still in use by another process. "
                "Close the other TotalMessage Messenger browser and try again."
            )

        from playwright.sync_api import sync_playwright

        return sync_playwright().start()

    def _run(self) -> None:
        playwright = context = page = None
        next_poll: float | None = None
        next_inbox_watch = 0.0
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
                            playwright = self._release_browser_session(playwright, context)
                            context = page = None
                            context, page = self._launch(playwright, headless)
                            self._raise_if_restricted(page)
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
                        elif command.action == "delete_cache":
                            authenticated = bool(
                                self.status()["authenticated"] and self._page_is_open(page)
                            )
                            self._set_state(
                                state="deleting",
                                detail="Deleting every cached Messenger conversation and message.",
                                last_sync=None,
                                last_error=None,
                            )
                            deleted = self.store.delete_cache()
                            self._set_state(
                                state="connected" if authenticated else "disconnected",
                                running=True,
                                authenticated=authenticated,
                                detail="Messenger data deleted. Press Sync now when you are ready.",
                                last_sync=None,
                                last_error=None,
                            )
                            command.result = deleted
                            # Deletion must leave the cache empty. Only an explicit
                            # Sync action may resume remote fetching and polling.
                            next_poll = None
                        elif command.action == "sync":
                            self._ensure_not_cooling_down()
                            playwright, context, page = self._prepare_sync_session(
                                playwright, context, page
                            )
                            synced = self._sync(page)
                            command.result = synced
                            next_poll = time.monotonic() + self._next_poll_delay()
                        elif command.action in {"sync_chat", "sync_older_conversations"}:
                            self._ensure_not_cooling_down()
                            if page is not None:
                                self._raise_if_restricted(page)
                            if page is None or not self._is_logged_in(page):
                                self._set_state(
                                    state="login_required",
                                    authenticated=False,
                                    detail="Messenger needs you to reconnect the dedicated Chrome profile.",
                                )
                                raise MessengerBrowserError("Messenger is not connected. Reconnect it before syncing.")
                            if command.action == "sync_chat":
                                command.result = self._sync_chat(page, *command.args)
                                self._park_on_inbox(page)
                            else:
                                command.result = self._sync_older_conversations(page)
                                self._inbox_changed(page)
                            next_poll = time.monotonic() + self._next_poll_delay()
                        elif command.action == "send":
                            self._ensure_not_cooling_down()
                            if page is not None:
                                self._raise_if_restricted(page)
                            if page is None or not self._is_logged_in(page):
                                raise MessengerBrowserError("Messenger is not connected. Reconnect it before sending.")
                            command.result = self._send(page, *command.args)
                            self._park_on_inbox(page)
                            next_poll = time.monotonic() + self._next_poll_delay()
                        else:
                            raise MessengerBrowserError(f"Unknown Messenger browser action: {command.action}")
                    except BaseException as error:
                        command.error = error
                        if isinstance(error, MessengerRateLimitError):
                            self._begin_cooldown(error)
                            next_poll = time.monotonic() + self.cooldown_seconds
                        if not isinstance(error, MessengerBrowserError):
                            self._diagnostic(page, error)
                        self._set_state(last_error=str(error))
                        if not self._page_is_open(page):
                            context = page = None
                        if not self.status()["authenticated"]:
                            # Authentication/checkpoint failures require user
                            # action. Do not keep navigating the same failing
                            # page in the background while reporting it paused.
                            next_poll = None
                    finally:
                        command.complete.set()

                if (
                    command is None
                    and page is not None
                    and next_poll is not None
                    and time.monotonic() >= next_poll
                ):
                    try:
                        self._ensure_not_cooling_down()
                        self._sync(page)
                    except BaseException as error:
                        self._diagnostic(page, error)
                        if isinstance(error, MessengerRateLimitError):
                            self._begin_cooldown(error)
                            next_poll = time.monotonic() + self.cooldown_seconds
                            continue
                        self._set_state(last_error=str(error), detail="Messenger sync paused after a browser error.")
                    next_poll = time.monotonic() + self._next_poll_delay()
                elif (
                    command is None
                    and page is not None
                    and next_poll is not None
                    and time.monotonic() >= next_inbox_watch
                ):
                    # Messenger's loaded inbox receives updates over its own live
                    # connection. Reading a MutationObserver flag is local-only:
                    # it does not reload a page or make another Meta request.
                    next_inbox_watch = time.monotonic() + 1.0
                    try:
                        self._ensure_not_cooling_down()
                        if self._inbox_changed(page):
                            self._sync(page, navigate=False)
                            next_poll = time.monotonic() + self._next_poll_delay()
                    except BaseException as error:
                        if isinstance(error, MessengerRateLimitError):
                            self._begin_cooldown(error)
                            next_poll = time.monotonic() + self.cooldown_seconds
                            continue
                        self._diagnostic(page, error)
                        self._set_state(
                            last_error=str(error),
                            detail="Messenger live inbox watch paused after a browser error.",
                        )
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

    @staticmethod
    def _restriction_reason(page: Any) -> str | None:
        """Recognize Meta stop pages before they are mistaken for an expired login."""
        url = str(getattr(page, "url", "") or "").lower()
        if "/checkpoint/blocked" in url:
            return "Messenger opened an account checkpoint; automatic access has been paused."

        body = ""
        try:
            # Reading innerText in the page avoids Playwright's locator action
            # waiting for a continuously changing Messenger DOM to stabilize.
            evaluator = getattr(page, "evaluate", None)
            if callable(evaluator):
                body = str(evaluator("() => document.body?.innerText || ''") or "")
        except Exception:
            body = ""
        if not body:
            try:
                body = str(page.locator("body").inner_text(timeout=2_000) or "")
            except Exception:
                return None
        body = body.casefold()
        phrases = (
            "you're temporarily blocked",
            "you are temporarily blocked",
            "temporarily blocked from using it",
            "misusing this feature by going too fast",
            "we limit how often you can",
            "try again later",
        )
        if any(phrase in body for phrase in phrases):
            return "Messenger reported a temporary rate limit; automatic access has been paused."
        return None

    def _raise_if_restricted(self, page: Any) -> None:
        reason = self._restriction_reason(page)
        if reason:
            raise MessengerRateLimitError(reason)

    def _prepare_sync_session(
        self, playwright: Any, context: Any, page: Any
    ) -> tuple[Any, Any, Any]:
        """Verify login and finish first-time/reconnect setup before syncing."""
        if page is None:
            # With no saved session, Sync also starts the interactive login so
            # a direct caller is not left with an inaccessible headless page.
            launch_headless = self.marker.exists()
            context, page = self._launch(playwright, launch_headless)
            self._set_state(running=True, headless=launch_headless)

        self._raise_if_restricted(page)
        if not self._is_logged_in(page):
            reconnect = self.marker.exists()
            detail = (
                "Messenger needs you to reconnect the dedicated Chrome profile."
                if reconnect
                else "Finish signing in, including any security prompts, then press Sync now again."
            )
            self._set_state(
                state="login_required" if reconnect else "awaiting_login",
                running=True,
                authenticated=False,
                detail=detail,
                last_error=None,
            )
            if reconnect:
                raise MessengerBrowserError("Messenger login expired. Reconnect Messenger first.")
            raise MessengerBrowserError(
                "Messenger is not signed in yet. Finish login, any 2FA prompt, and encrypted-history PIN, then press Sync now again."
            )

        first_setup = not self.marker.exists()
        if first_setup:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self.marker.write_text(datetime.now(UTC).isoformat(), encoding="utf-8")

        # Keep using the authenticated interactive context for this process.
        # Closing a persistent Chrome context and immediately reopening the same
        # profile can race Chrome's ProcessSingleton teardown. A normal app
        # restart will use the saved marker to open this profile headlessly.

        self._set_state(
            state="syncing",
            running=True,
            authenticated=True,
            detail=(
                "Messenger login saved; performing the first sync."
                if first_setup
                else "Checking Messenger for new messages."
            ),
            last_error=None,
        )
        return playwright, context, page

    @staticmethod
    def _inbox_changed(page: Any) -> bool:
        try:
            if re.search(r"/t/", str(page.url or ""), re.IGNORECASE):
                return False
            return bool(page.evaluate(_INBOX_ACTIVITY_WATCHER))
        except Exception:
            return False

    def _park_on_inbox(self, page: Any) -> None:
        """Return the worker page to the live inbox after targeted chat work."""
        current_url = str(getattr(page, "url", "") or "")
        if not current_url or re.search(r"/t/", current_url, re.IGNORECASE):
            page.goto(MESSENGER_URL, wait_until="domcontentloaded", timeout=60_000)
        self._raise_if_restricted(page)
        try:
            page.wait_for_selector('a[href*="/t/"]', timeout=20_000)
        except Exception:
            self._raise_if_restricted(page)
            raise
        self._inbox_changed(page)

    def _sync(self, page: Any, *, navigate: bool = True) -> dict[str, Any]:
        self._set_state(
            state="syncing",
            detail="Checking Messenger for new messages.",
        )
        if navigate:
            page.goto(MESSENGER_URL, wait_until="domcontentloaded", timeout=60_000)
        self._raise_if_restricted(page)
        try:
            page.wait_for_selector('a[href*="/t/"]', timeout=20_000)
        except Exception:
            self._raise_if_restricted(page)
            if not self._is_logged_in(page):
                self._set_state(
                    state="login_required",
                    authenticated=False,
                    detail="Messenger needs you to reconnect the dedicated Chrome profile.",
                )
                raise MessengerBrowserError("Messenger login expired. Reconnect Messenger first.")

        unique = self._extract_conversations(page)

        conversations = list(unique.values())[: self.chat_limit]
        pending = [
            conversation
            for conversation in conversations
            if self.store.web_conversation_needs_sync(
                str(conversation.get("thread_id") or ""),
                str(conversation.get("preview") or ""),
            )
        ]

        synced = 0
        changed = 0
        failures: list[dict[str, str]] = []
        for index, conversation in enumerate(pending):
            # Capture first and publish second. A newly discovered thread never
            # appears with a guessed sidebar timestamp while its messages load.
            try:
                if (
                    index
                    and self.navigation_delay_seconds
                    and callable(getattr(page, "wait_for_timeout", None))
                ):
                    page.wait_for_timeout(
                        int(self.navigation_delay_seconds * random.uniform(0.8, 1.2) * 1000)
                    )
                messages = self._capture_recent_messages(page, conversation)
                chat_id = self.store.upsert_web_conversation(
                    conversation,
                    messages,
                    publish_if_empty=False,
                )
            except MessengerRateLimitError:
                # Never continue navigating once Meta has shown a stop page.
                raise
            except Exception as error:
                self._diagnostic(page, error)
                failures.append(
                    {
                        "thread_id": str(conversation.get("thread_id") or ""),
                        "title": str(conversation.get("title") or "Messenger conversation"),
                        "error": str(error),
                    }
                )
                continue
            if chat_id is not None:
                changed += 1
            synced += 1

        # Park on the inbox so Messenger's own live connection can update the
        # sidebar and our local MutationObserver can notice new previews.
        if pending:
            self._park_on_inbox(page)
        else:
            self._inbox_changed(page)  # Install/reset the observer after each pass.

        now = datetime.now(UTC).isoformat()
        failure_detail = (
            f"; {len(failures)} conversation{'s' if len(failures) != 1 else ''} will retry later"
            if failures
            else ""
        )
        self._set_state(
            state="connected",
            running=True,
            authenticated=True,
            detail=f"Messenger is connected; checked {synced} recent conversations{failure_detail}.",
            last_sync=now,
            last_error=(
                f"Could not refresh {failures[0]['title']}: {failures[0]['error']}"
                if failures
                else None
            ),
        )
        return {
            "ok": True,
            "conversations": len(conversations),
            "opened": synced,
            "skipped_unchanged": len(conversations) - len(pending),
            "changed": changed,
            "failures": failures,
            "last_sync": now,
        }

    @staticmethod
    def _extract_conversations(page: Any) -> dict[str, dict[str, Any]]:
        unique: dict[str, dict[str, Any]] = {}
        for item in page.evaluate(_CONVERSATION_EXTRACTOR):
            match = re.search(r"/t/([^/?#]+)", str(item.get("href") or ""))
            if not match:
                continue
            thread_id = match.group(1)
            if thread_id not in unique:
                item["thread_id"] = thread_id
                unique[thread_id] = item
        return unique

    def _capture_recent_messages(
        self, page: Any, conversation: dict[str, Any]
    ) -> list[dict[str, Any]]:
        page.goto(str(conversation["href"]), wait_until="domcontentloaded", timeout=60_000)
        self._raise_if_restricted(page)
        try:
            page.wait_for_selector(
                '[data-scope="messages_table"][data-message-id][aria-roledescription="message" i]',
                timeout=20_000,
            )
        except Exception:
            self._raise_if_restricted(page)
        # Messenger remembers the profile's last scroll position. A clean cache
        # must still start from the actual newest messages, not whichever older
        # viewport happened to be open when the previous process stopped.
        stable_signature: tuple[int, str] | None = None
        stable_rounds = 0
        identity: dict[str, Any] = {"matched": False, "candidates": []}
        for iteration in range(12):
            scroll = page.evaluate(_SCROLL_MESSAGE_TO_BOTTOM)
            identity = page.evaluate(
                _THREAD_IDENTITY_EXTRACTOR,
                {"expected_title": str(conversation.get("title") or "")},
            )
            page.wait_for_timeout(500)
            signature = (
                int(scroll.get("message_count") or 0),
                str(scroll.get("last_message") or ""),
            )
            stable_rounds = stable_rounds + 1 if signature == stable_signature else 0
            stable_signature = signature
            # A same-thread navigation can initially retain the previous DOM.
            # Observe at least 3.5 seconds and two stable newest-message reads
            # before accepting the viewport as fully hydrated.
            if (
                iteration >= 6
                and scroll.get("at_bottom")
                and stable_rounds >= 2
                and identity.get("matched")
            ):
                break
        if not identity.get("matched"):
            expected = str(conversation.get("title") or "Messenger conversation")
            candidates = ", ".join(
                str(value) for value in identity.get("candidates", [])[:3]
            )
            detail = f" (rendered: {candidates})" if candidates else ""
            raise MessengerBrowserError(
                f"Messenger did not finish loading {expected}; refusing to cache another conversation's messages{detail}."
            )
        messages = page.evaluate(
            _MESSAGE_EXTRACTOR,
            {
                "fallback_timestamp_ms": int(conversation.get("timestamp_ms") or 0),
                "fallback_date_trusted": not bool(conversation.get("timestamp_is_ambiguous")),
                "fallback_sender": str(conversation.get("title") or "Messenger contact"),
            },
        )
        if not messages:
            self._diagnostic(
                page,
                MessengerBrowserError("No rendered Messenger message rows were recognized."),
            )
        return messages

    def _sync_chat(
        self, page: Any, chat_id: str, older: bool, target_count: int | None = None
    ) -> dict[str, Any]:
        conversation = self.store.web_chat_context(chat_id)
        if conversation is None:
            raise MessengerBrowserError("This Messenger conversation has not been matched to a live thread.")
        self._set_state(
            state="syncing",
            detail="Loading older Messenger messages." if older else "Refreshing this Messenger conversation.",
        )
        before = self.store.web_message_count(chat_id)
        messages = self._capture_recent_messages(page, conversation)
        if messages:
            self.store.upsert_web_conversation(conversation, messages)
        history_baseline = self.store.web_message_count(chat_id)

        known_exhausted = bool(conversation.get("history_exhausted"))
        target_count = max(1, int(target_count)) if target_count else None
        should_backfill = not known_exhausted and (
            older or bool(target_count and history_baseline < target_count)
        )
        exhausted = False
        stalled = 0
        attempts = 0
        if should_backfill:
            while attempts < self.history_scroll_limit:
                scroll = page.evaluate(_SCROLL_MESSAGE_HISTORY)
                if not scroll.get("found"):
                    exhausted = True
                    break
                page.wait_for_timeout(900)
                expanded = page.evaluate(
                    _MESSAGE_EXTRACTOR,
                    {
                        "fallback_timestamp_ms": int(conversation.get("timestamp_ms") or 0),
                        "fallback_date_trusted": False,
                        "fallback_sender": str(conversation.get("title") or "Messenger contact"),
                    },
                )
                if expanded:
                    self.store.upsert_web_conversation(conversation, expanded)
                attempts += 1
                current = self.store.web_message_count(chat_id)
                if current > history_baseline:
                    messages = expanded
                    history_baseline = current
                    stalled = 0
                    if target_count is None or current >= target_count:
                        break
                    continue
                if not scroll.get("moved"):
                    stalled += 1
                    if stalled >= 2:
                        exhausted = True
                        break
                else:
                    stalled = 0

        if should_backfill and exhausted:
            self.store.upsert_web_conversation(
                conversation, messages, history_exhausted=True
            )
        after = self.store.web_message_count(chat_id)
        history_complete = known_exhausted or exhausted
        self._set_state(
            state="connected",
            detail=(
                f"Messenger is connected; all {after} available messages in this conversation are cached."
                if history_complete
                else f"Messenger is connected; {after} recent messages are cached and older history remains available."
            ),
            last_sync=datetime.now(UTC).isoformat(),
            last_error=None,
        )
        return {
            "ok": True,
            "chat_id": chat_id,
            "messages": after,
            "added": max(0, after - before),
            "history_exhausted": history_complete,
            "scrolls": attempts,
        }

    def _sync_older_conversations(self, page: Any) -> dict[str, Any]:
        self._set_state(state="syncing", detail="Loading older Messenger conversations.")
        page.goto(MESSENGER_URL, wait_until="domcontentloaded", timeout=60_000)
        self._raise_if_restricted(page)
        try:
            page.wait_for_selector('a[href*="/t/"]', timeout=20_000)
        except Exception:
            self._raise_if_restricted(page)
            raise
        before = self.store.web_chat_count()
        target = before + self.chat_limit
        unique = self._extract_conversations(page)
        stalled = 0
        for _ in range(30):
            for conversation in unique.values():
                self.store.upsert_web_conversation(conversation, [])
            if self.store.web_chat_count() >= target:
                break
            scroll = page.evaluate(_SCROLL_CONVERSATION_LIST)
            if not scroll.get("found"):
                break
            page.wait_for_timeout(700)
            latest = self._extract_conversations(page)
            previous_size = len(unique)
            unique.update(latest)
            stalled = stalled + 1 if len(unique) == previous_size and not scroll.get("moved") else 0
            if stalled >= 2:
                break
        for conversation in unique.values():
            self.store.upsert_web_conversation(conversation, [])
        after = self.store.web_chat_count()
        now = datetime.now(UTC).isoformat()
        self._set_state(
            state="connected",
            detail=f"Messenger is live; cached {after} conversations.",
            last_sync=now,
            last_error=None,
        )
        return {"ok": True, "conversations": after, "added": max(0, after - before), "last_sync": now}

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
        self._raise_if_restricted(page)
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
        messages = page.evaluate(
            _MESSAGE_EXTRACTOR,
            {
                "fallback_timestamp_ms": int(datetime.now(UTC).timestamp() * 1000),
                "fallback_date_trusted": True,
                "fallback_sender": conversation["title"],
            },
        )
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


_INBOX_ACTIVITY_WATCHER = r"""
() => {
  const grids = [...document.querySelectorAll('[role="grid"]')]
    .sort((left, right) =>
      right.querySelectorAll('a[href*="/t/"]').length
      - left.querySelectorAll('a[href*="/t/"]').length
    );
  const root = grids[0];
  if (!root || !root.querySelector('a[href*="/t/"]')) return false;

  const key = '__totalMessageInboxActivity';
  let state = window[key];
  if (!state || state.root !== root) {
    if (state?.observer) state.observer.disconnect();
    state = { root, dirty: false, observer: null };
    state.observer = new MutationObserver(() => { state.dirty = true; });
    state.observer.observe(root, {
      subtree: true,
      childList: true,
      characterData: true,
      attributes: true,
      attributeFilter: ['aria-label', 'aria-live', 'class'],
    });
    window[key] = state;
    return false;
  }
  const changed = state.dirty;
  state.dirty = false;
  return changed;
}
"""


_CONVERSATION_EXTRACTOR = r"""
() => {
  const parseStamp = (raw) => {
    const value = String(raw || '').replace(/\s+/g, ' ').trim();
    if (!value) return null;
    const now = new Date();
    const clock = (hour, meridiem) =>
      Number(hour) % 12 + (String(meridiem).toLowerCase() === 'pm' ? 12 : 0);
    if (/^\d{10,19}$/.test(value)) {
      let numeric = Number(value);
      if (numeric < 100000000000) numeric *= 1000;
      while (numeric > 4102444800000) numeric = Math.floor(numeric / 1000);
      return numeric;
    }
    const relative = value.match(/^(\d+)\s*(min|mins|minute|minutes|m|hr|hrs|hour|hours|h|day|days|d|week|weeks|w)(?:\s+ago)?$/i);
    if (relative) {
      const unit = relative[2].toLowerCase()[0];
      const factor = unit === 'm' ? 60000 : unit === 'h' ? 3600000 : unit === 'd' ? 86400000 : 604800000;
      return now.getTime() - Number(relative[1]) * factor;
    }
    const time = value.match(/^(?:(today|yesterday)\s+(?:at\s+)?)?(\d{1,2}):(\d{2})(?:\s*)(am|pm)$/i);
    if (time) {
      const date = new Date(now.getFullYear(), now.getMonth(), now.getDate(), clock(time[2], time[4]), Number(time[3]));
      if (time[1]?.toLowerCase() === 'yesterday') date.setDate(date.getDate() - 1);
      return date.getTime();
    }
    if (/^(?:today|yesterday)$/i.test(value)) {
      const date = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      if (/^yesterday$/i.test(value)) date.setDate(date.getDate() - 1);
      return date.getTime();
    }
    const weekday = value.match(/^(sun(?:day)?|mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?),?(?:\s+(?:at\s+)?(\d{1,2}):(\d{2})\s*(am|pm))?$/i);
    if (weekday) {
      const weekdays = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'];
      const target = weekdays.indexOf(weekday[1].slice(0, 3).toLowerCase());
      const date = new Date(
        now.getFullYear(), now.getMonth(), now.getDate(),
        weekday[2] ? clock(weekday[2], weekday[4]) : 0,
        weekday[3] ? Number(weekday[3]) : 0,
      );
      date.setDate(date.getDate() - ((now.getDay() - target + 7) % 7));
      if (date.getTime() > now.getTime() + 300000) date.setDate(date.getDate() - 7);
      return date.getTime();
    }
    const calendar = value.match(/^(?:(?:sun(?:day)?|mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?),?\s+)?(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(\d{1,2})(?:,?\s+(\d{4}))?(?:,?\s+(?:at\s+)?(\d{1,2}):(\d{2})\s*(am|pm))?$/i);
    if (calendar) {
      const months = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
      const hasYear = Boolean(calendar[3]);
      const date = new Date(
        hasYear ? Number(calendar[3]) : now.getFullYear(),
        months.indexOf(calendar[1].slice(0, 3).toLowerCase()),
        Number(calendar[2]),
        calendar[4] ? clock(calendar[4], calendar[6]) : 0,
        calendar[5] ? Number(calendar[5]) : 0,
      );
      if (!hasYear && date.getTime() > now.getTime() + 86400000) date.setFullYear(date.getFullYear() - 1);
      return date.getTime();
    }
    if (!/\b\d{4}\b/.test(value)) return null;
    const parsed = Date.parse(value.replace(/\bat\b/i, ''));
    return Number.isFinite(parsed) ? parsed : null;
  };
  const result = [];
  const seen = new Set();
  const grids = [...document.querySelectorAll('[role="grid"]')]
    .sort((left, right) => right.querySelectorAll('a[href*="/t/"]').length - left.querySelectorAll('a[href*="/t/"]').length);
  const conversationRoot = grids[0];
  if (!conversationRoot) return [];
  for (const link of conversationRoot.querySelectorAll('a[href*="/t/"]')) {
    const href = new URL(link.href, location.href).href;
    const match = href.match(/\/t\/([^/?#]+)/);
    if (!match || seen.has(match[1])) continue;
    const label = (link.getAttribute('aria-label') || '').trim();
    const renderedLines = (link.innerText || '').split('\n').map(v => v.trim()).filter(Boolean);
    const leafLines = [...link.querySelectorAll('[dir="auto"], span, div')]
      .filter(node => !node.querySelector('[dir="auto"], span, div'))
      .map(node => (node.innerText || '').trim()).filter(Boolean);
    const lines = renderedLines.length > 1 ? renderedLines : [...new Set(leafLines)];
    const title = (lines[0] || label.replace(/^(?:chat|conversation) with\s+/i, '') || 'Messenger conversation').slice(0, 500);
    const timestampCandidates = [
      ...[...link.querySelectorAll('time, abbr, [datetime], [title], [aria-label]')].flatMap(node => [
        node.getAttribute('datetime'), node.getAttribute('title'), node.getAttribute('aria-label'), node.textContent,
      ]),
      ...lines,
    ];
    const timestampMatch = timestampCandidates
      .map(raw => ({ raw: String(raw || '').replace(/\s+/g, ' ').trim(), value: parseStamp(raw) }))
      .find(item => item.value !== null);
    const timestamp = timestampMatch?.value || null;
    const timestampIsAmbiguous = /^(?:\d{1,2}):(\d{2})\s*(?:am|pm)$/i.test(timestampMatch?.raw || '');
    const preview = lines.slice(1).find(value =>
      parseStamp(value) === null && !/^(?:active|seen|delivered|sent|unread|read)\b/i.test(value)
    ) || '';
    const unread = link.querySelector('[aria-label*="unread" i]') !== null || /\bunread\b/i.test(label);
    const avatarImage = [...link.querySelectorAll('img')].find(image => {
      const url = String(image.currentSrc || image.src || '');
      const description = `${image.alt || ''} ${image.getAttribute('aria-label') || ''}`;
      return /^(?:https?:\/\/|data:image\/)/i.test(url)
        && !/\b(?:emoji|sticker)\b/i.test(description);
    });
    seen.add(match[1]);
    result.push({
      href,
      title,
      preview: preview.slice(0, 1000),
      unread,
      from_me: /^(?:you:|you sent\b)/i.test(preview),
      timestamp_ms: timestamp,
      timestamp_is_ambiguous: timestampIsAmbiguous,
      avatar_url: avatarImage ? String(avatarImage.currentSrc || avatarImage.src || '') : null,
    });
  }
  return result;
}
"""


_THREAD_IDENTITY_EXTRACTOR = r"""
(options = {}) => {
  const normalize = raw => String(raw || '')
    .normalize('NFKC')
    .replace(/\s+/g, ' ')
    .replace(/\s*,\s*/g, ', ')
    .trim()
    .toLocaleLowerCase();
  const expected = normalize(options.expected_title);
  if (!expected) return { matched: false, candidates: [] };

  const rows = [...document.querySelectorAll(
    '[data-scope="messages_table"][data-message-id][aria-roledescription="message" i]'
  )];
  const main = rows[0]?.closest('[role="main"]')
    || document.querySelector('[role="main"]')
    || document;
  const values = new Set();
  const add = raw => {
    const value = String(raw || '').replace(/\s+/g, ' ').trim();
    if (value && value.length <= 500) values.add(value);
  };
  for (const node of main.querySelectorAll(
    'h1, h2, [role="heading"], header [dir="auto"], [aria-label]'
  )) {
    if (node.closest('[data-message-id][aria-roledescription="message" i]')) continue;
    const box = node.getBoundingClientRect();
    if (!box.width || !box.height) continue;
    add(node.textContent);
    const label = node.getAttribute('aria-label');
    add(label);
    const labeledName = String(label || '').match(
      /^(?:conversation information for|audio call with|video call with|call)\s+(.+)$/i
    );
    if (labeledName) add(labeledName[1]);
  }
  const candidates = [...values];
  return {
    matched: candidates.some(value => normalize(value) === expected),
    candidates: candidates.slice(0, 20),
  };
}
"""


_MESSAGE_EXTRACTOR = r"""
(options = {}) => {
  const parseStamp = (raw) => {
    const value = String(raw || '').replace(/\s+/g, ' ').trim();
    if (!value || value.length > 100) return null;
    const now = new Date();
    const clock = (hour, meridiem) =>
      Number(hour) % 12 + (String(meridiem).toLowerCase() === 'pm' ? 12 : 0);
    if (/^\d{10,19}$/.test(value)) {
      let numeric = Number(value);
      if (numeric < 100000000000) numeric *= 1000;
      while (numeric > 4102444800000) numeric = Math.floor(numeric / 1000);
      return numeric;
    }
    const time = value.match(/^(?:(today|yesterday)\s+(?:at\s+)?)?(\d{1,2}):(\d{2})(?:\s*)(am|pm)$/i);
    if (time) {
      const date = new Date(now.getFullYear(), now.getMonth(), now.getDate(), clock(time[2], time[4]), Number(time[3]));
      if (time[1]?.toLowerCase() === 'yesterday') date.setDate(date.getDate() - 1);
      return date.getTime();
    }
    if (/^(?:today|yesterday)$/i.test(value)) {
      const date = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      if (/^yesterday$/i.test(value)) date.setDate(date.getDate() - 1);
      return date.getTime();
    }
    const weekday = value.match(/^(sun(?:day)?|mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?),?(?:\s+(?:at\s+)?(\d{1,2}):(\d{2})\s*(am|pm))?$/i);
    if (weekday) {
      const weekdays = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'];
      const target = weekdays.indexOf(weekday[1].slice(0, 3).toLowerCase());
      const date = new Date(
        now.getFullYear(), now.getMonth(), now.getDate(),
        weekday[2] ? clock(weekday[2], weekday[4]) : 0,
        weekday[3] ? Number(weekday[3]) : 0,
      );
      date.setDate(date.getDate() - ((now.getDay() - target + 7) % 7));
      if (date.getTime() > now.getTime() + 300000) date.setDate(date.getDate() - 7);
      return date.getTime();
    }
    const calendar = value.match(/^(?:(?:sun(?:day)?|mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?),?\s+)?(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(\d{1,2})(?:,?\s+(\d{4}))?(?:,?\s+(?:at\s+)?(\d{1,2}):(\d{2})\s*(am|pm))?$/i);
    if (calendar) {
      const months = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
      const hasYear = Boolean(calendar[3]);
      const date = new Date(
        hasYear ? Number(calendar[3]) : now.getFullYear(),
        months.indexOf(calendar[1].slice(0, 3).toLowerCase()),
        Number(calendar[2]),
        calendar[4] ? clock(calendar[4], calendar[6]) : 0,
        calendar[5] ? Number(calendar[5]) : 0,
      );
      if (!hasYear && date.getTime() > now.getTime() + 86400000) date.setFullYear(date.getFullYear() - 1);
      return date.getTime();
    }
    if (!/\b\d{4}\b/.test(value)) return null;
    const parsed = Date.parse(value.replace(/\bat\b/i, ''));
    return Number.isFinite(parsed) ? parsed : null;
  };
  const clockOnly = (raw) => String(raw || '').replace(/\s+/g, ' ').trim()
    .match(/^(\d{1,2}):(\d{2})\s*(am|pm)$/i);
  const dayOnly = (raw) => /^(?:today|yesterday|(?:sun(?:day)?|mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?)|(?:(?:sun(?:day)?|mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?),?\s+)?(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2}(?:,?\s+\d{4})?)$/i
    .test(String(raw || '').replace(/\s+/g, ' ').trim());
  const rows = [...document.querySelectorAll(
    '[data-scope="messages_table"][data-message-id][aria-roledescription="message" i]'
  )];
  if (!rows.length) return [];
  // querySelectorAll already returns document order. Preserve it exactly: the
  // rendered order is authoritative when Messenger exposes only minute-level
  // timestamps for several adjacent messages.
  let messageRoot = rows[0].parentElement;
  while (messageRoot && !rows.every(row => messageRoot.contains(row))) messageRoot = messageRoot.parentElement;
  const markerRoot = messageRoot || document;
  const groupMarkers = [...markerRoot.querySelectorAll('time, abbr, [datetime], [role="heading"], [role="separator"], span, div')]
    .filter(node => !node.closest('[data-message-id][aria-roledescription="message" i]'))
    .map(node => ({
      node,
      raw: [node.getAttribute('datetime'), node.getAttribute('title'), node.getAttribute('aria-label'), node.textContent]
        .map(value => String(value || '').replace(/\s+/g, ' ').trim())
        .find(value => dayOnly(value) || clockOnly(value)),
    }))
    .filter(item => item.raw && parseStamp(item.raw) !== null);
  return rows.map((row, index) => {
    const aria = (row.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    const canonical = aria.match(/^At\s+(.+?[AP]M),\s*([^:]+?)(?::\s*([\s\S]*))?$/i);
    const renderedStamp = canonical?.[1] || '';
    const renderedClock = clockOnly(renderedStamp);
    let timestamp = canonical ? parseStamp(renderedStamp) : null;
    let timestampIsFallback = false;
    let sender = canonical?.[2]?.trim() || options.fallback_sender || 'Messenger contact';
    const text = (canonical?.[3] || '').trim();
    const attachmentSender = sender.match(/^(.+?)\s+(?:sent|shared)\s+(?:an?\s+)?(?:attachment|image|photo|sticker|gif|video)\.?$/i);
    if (attachmentSender) sender = attachmentSender[1].trim();
    if (renderedClock) {
      const precedingMarkers = groupMarkers.filter(item =>
        item.node.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING
      );
      const marker = precedingMarkers[precedingMarkers.length - 1];
      const markerHasDay = marker && dayOnly(marker.raw);
      const trustedFallback = Boolean(options.fallback_date_trusted)
        && Number(options.fallback_timestamp_ms || 0) > 0;
      if (markerHasDay || trustedFallback) {
        // Messenger often renders today's group as only "6:41 PM" while
        // older groups include a weekday/date. In that case, the recent
        // thread-list relative time (for example "6h") supplies only the
        // calendar day; the message row still supplies the exact clock time.
        const anchor = markerHasDay
          ? parseStamp(marker.raw)
          : Number(options.fallback_timestamp_ms);
        const date = new Date(anchor);
        const hour = Number(renderedClock[1]) % 12 + (renderedClock[3].toLowerCase() === 'pm' ? 12 : 0);
        date.setHours(hour, Number(renderedClock[2]), 0, 0);
        if (!markerHasDay && date.getTime() > Date.now() + 300000) date.setDate(date.getDate() - 1);
        timestamp = date.getTime();
      } else {
        // A bare clock time has no trustworthy calendar date until Messenger's
        // surrounding day divider has rendered.
        timestamp = null;
      }
    }
    if (timestamp === null) {
      timestampIsFallback = true;
      const fallback = Number(options.fallback_timestamp_ms || 0);
      timestamp = fallback ? fallback - (rows.length - 1 - index) * 1000 : 0;
    }
    const fromMe = /^(?:you|me)$/i.test(sender);
    if (fromMe) sender = 'You';
    const firstMediaUrl = values => {
      for (const raw of values) {
        const value = String(raw || '').trim();
        if (!value) continue;
        if (/^data:image\/(?:jpeg|png|webp|gif|avif);base64,/i.test(value)) return value;
        const css = value.match(/url\(["']?(https?:\/\/[^"')]+)["']?\)/i);
        if (css) return css[1];
        for (const candidate of value.split(/\s*,\s*/)) {
          const url = candidate.trim().split(/\s+/)[0];
          if (/^https?:\/\//i.test(url)) return url;
        }
      }
      return '';
    };
    const imageMime = url => {
      const embedded = String(url || '').match(/^data:(image\/(?:jpeg|png|webp|gif|avif));base64,/i);
      if (embedded) return embedded[1].toLowerCase();
      const path = String(url || '').split(/[?#]/)[0];
      if (/\.gif$/i.test(path)) return 'image/gif';
      if (/\.png$/i.test(path)) return 'image/png';
      if (/\.webp$/i.test(path)) return 'image/webp';
      if (/\.avif$/i.test(path)) return 'image/avif';
      return 'image/jpeg';
    };
    const mediaByUrl = new Map();
    const addImage = (node, values, fallbackName = 'Messenger image') => {
      const url = firstMediaUrl(values);
      if (!url) return;
      const label = String(
        node.getAttribute?.('alt') || node.getAttribute?.('aria-label') || fallbackName
      ).trim() || fallbackName;
      const box = node.getBoundingClientRect();
      const size = Math.max(box.width, box.height);
      const mediaHint = /sticker|gif|photo|image|attachment/i.test(label);
      const looksLikeAvatar = /avatar|profile (?:picture|photo)|contact photo/i.test(label);
      const profilePhotoUrl = /\/v\/t\d+\.\d+-1\//i.test(url);
      if (/emoji/i.test(label) || /emoji/i.test(url) || looksLikeAvatar || profilePhotoUrl) return;
      if (size <= 64 && !mediaHint) return;
      mediaByUrl.set(url, {
        url,
        name: label,
        mime_type: imageMime(url),
        is_image: true,
      });
    };
    for (const image of row.querySelectorAll('img')) {
      addImage(image, [
        image.currentSrc,
        image.getAttribute('src'),
        image.getAttribute('data-src'),
        image.getAttribute('srcset'),
      ], image.alt || 'Messenger image');
    }
    for (const image of row.querySelectorAll('svg image, image')) {
      addImage(image, [
        image.getAttribute('href'),
        image.getAttribute('xlink:href'),
      ], image.getAttribute('aria-label') || 'Messenger image');
    }
    for (const video of row.querySelectorAll('video[poster]')) {
      addImage(video, [video.poster, video.getAttribute('poster')], 'Messenger video preview');
    }
    for (const background of row.querySelectorAll('[role="img"], [style*="background"]')) {
      addImage(background, [
        background.getAttribute('style'),
        getComputedStyle(background).backgroundImage,
      ], background.getAttribute('aria-label') || 'Messenger image');
    }
    const images = [...mediaByUrl.values()];
    const files = [...row.querySelectorAll('a[href]')].map(link => ({
      url: link.href,
      name: link.getAttribute('download') || link.getAttribute('aria-label') || 'Messenger attachment',
      mime_type: 'application/octet-stream',
      is_image: false,
    })).filter(item => /^https?:/.test(item.url) && /attachment|download|file/i.test(item.name));
    return {
      external_id: row.getAttribute('data-message-id'),
      sender: fromMe ? 'You' : (sender || options.fallback_sender || 'Messenger contact'),
      from_me: fromMe,
      text,
      has_text: Boolean(text),
      timestamp_ms: timestamp,
      timestamp_is_fallback: timestampIsFallback,
      capture_order: index,
      attachments: [...images, ...files],
    };
  }).filter(item => item.has_text || item.attachments.length);
}
"""


_SCROLL_MESSAGE_TO_BOTTOM = r"""
() => {
  const messages = [...document.querySelectorAll(
    '[data-scope="messages_table"][data-message-id][aria-roledescription="message" i]'
  )];
  const lastMessage = messages[messages.length - 1];
  const state = {
    message_count: messages.length,
    last_message: lastMessage?.getAttribute('aria-label') || '',
  };
  if (!lastMessage) return { ...state, found: false, moved: false, at_bottom: false };
  const visible = node => {
    const box = node.getBoundingClientRect();
    return box.width > 0 && box.height > 0;
  };
  const candidates = [];
  for (let node = lastMessage.parentElement; node && node !== document.body; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (visible(node) && /(auto|scroll)/.test(style.overflowY)
        && node.scrollHeight > node.clientHeight + 80) candidates.push(node);
  }
  candidates.sort((left, right) => right.clientHeight - left.clientHeight);
  const target = candidates[0];
  if (!target) return { ...state, found: false, moved: false, at_bottom: true };
  const before = target.scrollTop;
  const bottom = Math.max(0, target.scrollHeight - target.clientHeight);
  target.scrollTop = target.scrollHeight;
  target.dispatchEvent(new Event('scroll', { bubbles: true }));
  return {
    ...state,
    found: true,
    moved: target.scrollTop > before + 1,
    at_bottom: target.scrollTop >= bottom - 2,
    before,
    after: target.scrollTop,
    height: target.scrollHeight,
  };
}
"""


_SCROLL_MESSAGE_HISTORY = r"""
() => {
  const visible = node => {
    const box = node.getBoundingClientRect();
    return box.width > 0 && box.height > 0;
  };
  const firstMessage = document.querySelector(
    '[data-scope="messages_table"][data-message-id][aria-roledescription="message" i]'
  );
  if (!firstMessage) return { found: false, moved: false };
  const ancestors = [];
  for (let node = firstMessage.parentElement; node && node !== document.body; node = node.parentElement) ancestors.push(node);
  const candidates = ancestors.filter(node => {
    const style = getComputedStyle(node);
    return visible(node) && /(auto|scroll)/.test(style.overflowY)
      && node.scrollHeight > node.clientHeight + 80;
  }).sort((left, right) => right.clientHeight - left.clientHeight);
  const target = candidates[0];
  if (!target) return { found: false, moved: false };
  const before = target.scrollTop;
  target.scrollTop = 0;
  target.dispatchEvent(new Event('scroll', { bubbles: true }));
  return { found: true, moved: before > 1, before, height: target.scrollHeight };
}
"""


_SCROLL_CONVERSATION_LIST = r"""
() => {
  const grids = [...document.querySelectorAll('[role="grid"]')]
    .sort((left, right) => right.querySelectorAll('a[href*="/t/"]').length - left.querySelectorAll('a[href*="/t/"]').length);
  const links = grids[0] ? [...grids[0].querySelectorAll('a[href*="/t/"]')] : [];
  if (!links.length) return { found: false, moved: false };
  let target = links[0].parentElement;
  while (target && target !== document.body) {
    const style = getComputedStyle(target);
    if (/(auto|scroll)/.test(style.overflowY) && target.scrollHeight > target.clientHeight + 40) break;
    target = target.parentElement;
  }
  if (!target || target === document.body) {
    target = [...document.querySelectorAll('div')].filter(node =>
      node.querySelectorAll('a[href*="/t/"]').length >= links.length
      && node.scrollHeight > node.clientHeight + 40
    ).sort((left, right) => left.clientHeight - right.clientHeight)[0];
  }
  if (!target) return { found: false, moved: false };
  const before = target.scrollTop;
  target.scrollTop = Math.min(target.scrollHeight, before + Math.max(300, target.clientHeight * .85));
  target.dispatchEvent(new Event('scroll', { bubbles: true }));
  return { found: true, moved: target.scrollTop > before + 1, before, after: target.scrollTop };
}
"""
