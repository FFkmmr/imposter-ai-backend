"""Секреты провайдеров, управляемые из CRM: Fernet-оверлей поверх значений .env.

Значение не покидает процесс: API и логи несут только источник и отпечаток.
Порядок: оверлей CRM ("" = явно выключено) → .env.
"""
import hashlib
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from models import CrmCredential
from runtime_settings import BadRequestError, as_utc

OPENAI_API_KEY = "openai.api_key"
CLOUDPAYMENTS_API_TOKEN = "cloudpayments.api_token"
MAX_LENGTH = 4096
FINGERPRINT_LENGTH = 12


class CredentialUnavailableError(RuntimeError):
    """Ключ шифрования не задан либо сохранённое значение не расшифровывается."""


@dataclass(frozen=True)
class CredentialSpec:
    credential_id: str
    label: str
    env_field: str
    group: str
    description: str


DECLARED: tuple[CredentialSpec, ...] = (
    CredentialSpec(
        OPENAI_API_KEY,
        "Ключ OpenAI",
        "openai_api_key",
        "Провайдер",
        "Ключ API для генерации слов и модерации (OPENAI_API_KEY).",
    ),
    CredentialSpec(
        CLOUDPAYMENTS_API_TOKEN,
        "API KEY CloudPayments",
        "cloudpayments_api_token",
        "CloudPayments",
        "Bearer-токен приложения в платёжном агрегаторе BroadApps: ссылки на оплату картой, сверка "
        "платежей и отмена подписок (CLOUDPAYMENTS_API_TOKEN). Пустое значение выключает оплату картой.",
    ),
)
_SPEC_BY_ID = {spec.credential_id: spec for spec in DECLARED}


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]


@lru_cache
def _fernet(raw: str) -> MultiFernet | None:
    keys = [key.strip() for key in raw.split(",") if key.strip()]
    try:
        return MultiFernet([Fernet(key.encode("ascii")) for key in keys]) if keys else None
    except ValueError:
        return None


def encryption_configured() -> bool:
    return _fernet(get_settings().credentials_encryption_key) is not None


def _require_fernet() -> MultiFernet:
    fernet = _fernet(get_settings().credentials_encryption_key)
    if fernet is None:
        raise CredentialUnavailableError("CREDENTIALS_ENCRYPTION_KEY is not configured")
    return fernet


def _decrypt(token: str) -> str:
    try:
        return _require_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError) as exc:
        raise CredentialUnavailableError("stored credential cannot be decrypted") from exc


def _env(spec: CredentialSpec) -> str:
    value = getattr(get_settings(), spec.env_field, "")
    return value if isinstance(value, str) else ""


async def resolve(db: AsyncSession, credential_id: str) -> str:
    """Действующее значение; "" — не задано или выключено. Нерасшифровываемый
    оверлей не подменяется значением .env."""
    spec = _SPEC_BY_ID[credential_id]
    row = await db.get(CrmCredential, credential_id)
    return _decrypt(row.value_enc) if row is not None else _env(spec)


def _item(spec: CredentialSpec, row: CrmCredential | None) -> dict:
    if row is not None:
        source, stamp, updated_at = "overlay", row.fingerprint or None, as_utc(row.updated_at)
    else:
        value = _env(spec)
        source, stamp, updated_at = ("env" if value else "unset"), None, None
        if value:
            stamp = fingerprint(value)
    return {
        "credential_id": spec.credential_id,
        "label": spec.label,
        "group": spec.group,
        "description": spec.description,
        "constraints": {"max_length": MAX_LENGTH},
        "configured": stamp is not None,
        "source": source,
        "fingerprint": stamp,
        "updated_at": updated_at,
    }


async def describe(db: AsyncSession) -> list[dict]:
    rows = {row.credential_id: row for row in (await db.execute(select(CrmCredential))).scalars()}
    return [_item(spec, rows.get(spec.credential_id)) for spec in DECLARED]


def _validate(value: str) -> None:
    # Отказ никогда не цитирует значение.
    if len(value) > MAX_LENGTH:
        raise BadRequestError(f"Value is longer than {MAX_LENGTH} characters")
    if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in value):
        raise BadRequestError("Value contains whitespace or control characters")


async def update(db: AsyncSession, credential_id: str, value: str | None) -> dict:
    """Строка → оверлей ("" выключает); None → вернуться к значению .env."""
    spec = _SPEC_BY_ID.get(credential_id)
    if spec is None:
        raise BadRequestError("Unknown credential")
    if value is not None:
        _validate(value)
    row = (
        await db.execute(
            select(CrmCredential).where(CrmCredential.credential_id == credential_id).with_for_update()
        )
    ).scalar_one_or_none()
    if value is None:
        changed = row is not None
        if changed:
            await db.delete(row)
            row = None
    else:
        fernet = _require_fernet()
        stamp = fingerprint(value) if value else ""
        changed = row is None or row.fingerprint != stamp
        if changed:
            encrypted = fernet.encrypt(value.encode("utf-8")).decode("ascii")
            now = datetime.now(timezone.utc)
            if row is None:
                row = CrmCredential(
                    credential_id=credential_id, value_enc=encrypted, fingerprint=stamp, updated_at=now
                )
                db.add(row)
            else:
                row.value_enc = encrypted
                row.fingerprint = stamp
                row.updated_at = now
    if changed:
        await db.commit()
    return {**_item(spec, row), "changed": changed, "effective_after_seconds": 0}
