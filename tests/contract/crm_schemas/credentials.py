"""Vendored snapshot of Broad CRM definitions — do not edit by hand.

Source: BroadApps-official/broad-crm @ 5d0cf97b
  backend/app/domain/fleet.py
  backend/app/domain/credentials.py
  backend/app/services/credential_core.py
  backend/app/services/backend_credentials_service.py

Definitions are copied verbatim; only those the CRM applies to a backend's responses (or sends to
it) are kept. When the contract moves, re-copy them from the new commit and update the pin here
and in ``docs/broad-crm-compatibility.md``.
"""

from __future__ import annotations

import hashlib
import secrets
import string
from collections.abc import Mapping
from datetime import datetime
from typing import Any

FINGERPRINT_HEX_LEN = 12


def fingerprint(value: str) -> str:
    """Отпечаток секрета: первые 12 hex SHA-256 (ADR-151 §7.1)."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:FINGERPRINT_HEX_LEN]


FEATURE_READ = "credentials.read"
FEATURE_WRITE = "credentials.write"
ADAPTY_WEBHOOK_SECRET = "adapty.webhook_secret"
DOCS_BASIC_AUTH = "docs.basic_auth"
_GENERATED_SECRET_BYTES = 32
_DOCS_LOGIN_PREFIX = "docs-"
_DOCS_LOGIN_LENGTH = 8
_DOCS_PASSWORD_LENGTH = 24
_DOCS_LOGIN_ALPHABET = string.ascii_lowercase + string.digits
_DOCS_PASSWORD_ALPHABET = string.ascii_letters + string.digits


def features_of(capabilities: Mapping[str, Any] | None) -> frozenset[str]:
    """`features` ответа `/capabilities`; `null` или ответ без `features` — пусто (fail-closed)."""
    if capabilities is None:
        return frozenset()
    raw = capabilities.get("features")
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(item for item in raw if isinstance(item, str))


def value_fingerprint(value: str) -> str:
    """Отпечаток значения на инстансе: первые 12 hex SHA-256 UTF-8 (claude-ios ADR-116 §2.4)."""
    return fingerprint(value)


def instance_matches(item: Mapping[str, Any], value: str) -> bool:
    """Значение CRM стоит на инстансе: источник — оверлей, отпечаток совпал.

    Пустое значение («выключено») — оверлей с пустой строкой: `configured = false`; его
    отпечаток — хэш пустой строки, если инстанс его отдаёт.
    """
    if item.get("source") != "overlay":
        return False
    reported = item.get("fingerprint")
    if value == "":
        return item.get("configured") is False and reported in (None, value_fingerprint(""))
    return isinstance(reported, str) and reported == value_fingerprint(value)


def generate_webhook_secret() -> str:
    """Новый секрет вебхука Adapty (32 случайных байта, hex — без пробельных символов)."""
    return secrets.token_hex(_GENERATED_SECRET_BYTES)


def generate_credential_value(credential_id: str) -> str:
    """Значение креденшла источника `generated` (ADR-231 §1.1, §1.5)."""
    if credential_id == ADAPTY_WEBHOOK_SECRET:
        return generate_webhook_secret()
    if credential_id == DOCS_BASIC_AUTH:
        login = "".join(secrets.choice(_DOCS_LOGIN_ALPHABET) for _ in range(_DOCS_LOGIN_LENGTH))
        password = "".join(
            secrets.choice(_DOCS_PASSWORD_ALPHABET) for _ in range(_DOCS_PASSWORD_LENGTH)
        )
        return f"{_DOCS_LOGIN_PREFIX}{login}:{password}"
    raise ValueError(f"{credential_id}: значение не генерируется CRM")


_VERIFY_DEFAULT_WINDOW_SEC = 5.0
_VERIFY_MAX_WINDOW_SEC = 30.0


def credential_items(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Элементы `GET {P}/credentials` (некорректные строки отбрасываются)."""
    items = raw.get("items")
    if not isinstance(items, list):
        return []
    return [
        dict(item)
        for item in items
        if isinstance(item, Mapping) and isinstance(item.get("credential_id"), str)
    ]


def find_item(raw: Mapping[str, Any], credential_id: str) -> dict[str, Any] | None:
    for item in credential_items(raw):
        if item["credential_id"] == credential_id:
            return item
    return None


def verify_window(patch_response: Mapping[str, Any] | None) -> float:
    """Окно ожидания сходимости после `PATCH {P}/credentials/{id}`, секунды."""
    raw = patch_response.get("effective_after_seconds") if patch_response else None
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return _VERIFY_DEFAULT_WINDOW_SEC
    return max(0.0, min(float(raw), _VERIFY_MAX_WINDOW_SEC))


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
