from __future__ import annotations

import os
import re
import threading
import time
from base64 import b64encode
from collections.abc import Callable


def normalize_address(value: str) -> str:
    """Create a comparison key for a Messages or Contacts address."""
    address = value.strip().lower()
    for prefix in ("tel:", "mailto:"):
        if address.startswith(prefix):
            address = address[len(prefix) :]
    if "@" in address:
        return address
    digits = re.sub(r"\D", "", address)
    # Messages and Contacts commonly disagree only about the country prefix.
    return digits[-10:] if len(digits) >= 10 else digits


class ContactBook:
    """Cached contact names loaded through Apple's native Contacts framework."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        ttl_seconds: float = 300,
        loader: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        self.enabled = enabled and os.getenv("TOTALMESSAGE_NO_CONTACTS") != "1"
        self.ttl_seconds = ttl_seconds
        self._loader = loader
        self._names: dict[str, str] = {}
        self._avatars: dict[str, str] = {}
        self._loaded_at = 0.0
        self._lock = threading.Lock()
        self.state = "not_loaded" if self.enabled else "disabled"

    def _native_fetch(self) -> dict[str, str]:
        try:
            import Contacts
        except ImportError:
            self.state = "unavailable"
            return {}

        store = Contacts.CNContactStore.alloc().init()
        status = Contacts.CNContactStore.authorizationStatusForEntityType_(Contacts.CNEntityTypeContacts)
        if status == Contacts.CNAuthorizationStatusNotDetermined:
            finished = threading.Event()
            granted = False

            def authorization_complete(allowed: bool, _error: object) -> None:
                nonlocal granted
                granted = bool(allowed)
                finished.set()

            store.requestAccessForEntityType_completionHandler_(
                Contacts.CNEntityTypeContacts,
                authorization_complete,
            )
            if not finished.wait(30) or not granted:
                self.state = "denied"
                return {}
        elif status not in {
            Contacts.CNAuthorizationStatusAuthorized,
            getattr(Contacts, "CNAuthorizationStatusLimited", -1),
        }:
            self.state = "denied"
            return {}

        keys = [
            Contacts.CNContactFormatter.descriptorForRequiredKeysForStyle_(
                Contacts.CNContactFormatterStyleFullName
            ),
            Contacts.CNContactPhoneNumbersKey,
            Contacts.CNContactEmailAddressesKey,
            Contacts.CNContactThumbnailImageDataKey,
        ]
        request = Contacts.CNContactFetchRequest.alloc().initWithKeysToFetch_(keys)
        names: dict[str, str] = {}
        avatars: dict[str, str] = {}

        def collect(contact: object, _stop: object) -> None:
            name = Contacts.CNContactFormatter.stringFromContact_style_(
                contact,
                Contacts.CNContactFormatterStyleFullName,
            )
            if not name:
                return
            thumbnail = contact.thumbnailImageData()
            avatar = None
            if thumbnail:
                try:
                    avatar = "data:image/jpeg;base64," + b64encode(bytes(thumbnail)).decode("ascii")
                except (TypeError, ValueError):
                    avatar = None
            for labeled_value in contact.phoneNumbers():
                key = normalize_address(labeled_value.value().stringValue())
                if key:
                    names.setdefault(key, str(name))
                    if avatar:
                        avatars.setdefault(key, avatar)
            for labeled_value in contact.emailAddresses():
                key = normalize_address(str(labeled_value.value()))
                if key:
                    names.setdefault(key, str(name))
                    if avatar:
                        avatars.setdefault(key, avatar)

        try:
            succeeded, _error = store.enumerateContactsWithFetchRequest_error_usingBlock_(
                request,
                None,
                collect,
            )
        except Exception:
            self.state = "unavailable"
            return {}
        self.state = "ready" if succeeded else "unavailable"
        self._avatars = avatars if succeeded else {}
        return names if succeeded else {}

    def _fetch(self) -> dict[str, str]:
        if self._loader is not None:
            names = self._loader()
            self.state = "ready"
            return names
        return self._native_fetch()

    def _refresh_if_needed(self) -> None:
        if not self.enabled or time.monotonic() - self._loaded_at < self.ttl_seconds:
            return
        with self._lock:
            if time.monotonic() - self._loaded_at < self.ttl_seconds:
                return
            self._names = self._fetch()
            # Cache failures too, so denied permission does not trigger a new
            # request on every API call.
            self._loaded_at = time.monotonic()

    def resolve(self, address: str | None) -> str | None:
        if not address:
            return None
        self._refresh_if_needed()
        return self._names.get(normalize_address(address))

    def avatar(self, address: str | None) -> str | None:
        """Return a small Contacts thumbnail as a browser-safe data URL."""
        if not address:
            return None
        self._refresh_if_needed()
        return self._avatars.get(normalize_address(address))

    def summary(self) -> dict[str, str]:
        details = {
            "ready": "Contact names connected.",
            "denied": "Allow Contacts access to show names.",
            "unavailable": "Contact names are currently unavailable.",
            "disabled": "Contact lookup is disabled.",
            "not_loaded": "Contact names have not loaded yet.",
        }
        return {"state": self.state, "detail": details[self.state]}
