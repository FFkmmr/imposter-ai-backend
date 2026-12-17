"""Настройки и тариф, которые CRM переопределяет без редеплоя (таблица crm_overrides).

Значение читается из БД на каждом запросе, поэтому правка действует на всех воркерах
со следующего запроса. Секреты и инфраструктура сюда не входят.
"""
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import rate_limit
from models import CrmOverride
from provider_costs import OPENAI_PROVIDER, OPENAI_SELECTABLE_MODELS

SETTING = "setting"
TARIFF = "tariff"
AI_THEME_TARIFF_ID = "ai_theme"
TARIFF_TOKENS_MAX = 1_000_000
CLOUDPAYMENTS_APP_ID = "cloudpayments.app_id"


class BadRequestError(ValueError):
    pass


class ConflictError(ValueError):
    pass


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def same_version(current: datetime | None, expected: datetime) -> bool:
    return current is not None and as_utc(current) == as_utc(expected)


@dataclass(frozen=True)
class SettingSpec:
    setting_id: str
    kind: str  # "integer" | "model" | "text"
    label: str
    group: str
    description: str
    base: Callable[[Any], Any]
    minimum: int = 0
    maximum: int = 0

    def options(self, settings: Any) -> list[str]:
        return list(dict.fromkeys((*OPENAI_SELECTABLE_MODELS, str(self.base(settings)))))

    def parse(self, value: Any, settings: Any) -> str | int:
        if self.kind == "model":
            if not isinstance(value, str) or value not in self.options(settings):
                raise BadRequestError(f"{self.setting_id} must be one of the declared options")
            return value
        if self.kind == "text":
            # Пустая строка допустима: «выключено».
            if not isinstance(value, str):
                raise BadRequestError(f"{self.setting_id} must be a string")
            text = value.strip()
            if len(text) > self.maximum:
                raise BadRequestError(f"{self.setting_id} must be at most {self.maximum} characters")
            if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in text):
                raise BadRequestError(f"{self.setting_id} must not contain whitespace or control characters")
            return text
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise BadRequestError(f"{self.setting_id} must be an integer")
        text = str(value).strip()
        if not text.isascii() or not text.isdigit() or len(text) > len(str(self.maximum)):
            raise BadRequestError(f"{self.setting_id} must be an integer")
        number = int(text)
        if not self.minimum <= number <= self.maximum:
            raise BadRequestError(
                f"{self.setting_id} must be between {self.minimum} and {self.maximum}"
            )
        return number


SETTING_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        "openai_model",
        "model",
        "Модель генерации слов",
        "Модели",
        "Модель OpenAI для POST /ai/generate-theme и /ai/generate-words.",
        lambda s: s.openai_model,
    ),
    SettingSpec(
        "ai_theme_premium_daily_limit",
        "integer",
        "Лимит AI-тем в сутки (premium)",
        "Лимиты",
        "Потолок запросов AI-темы на устройство за 24 часа; публикуется в /config.",
        lambda s: rate_limit.LIMITS["ai_theme_premium"],
        1,
        10_000,
    ),
    SettingSpec(
        "subscription_tokens_grant",
        "integer",
        "Грант токенов для неизвестного продукта",
        "Токены",
        "Начисляется при покупке подписки с product_id, которого нет в каталоге.",
        lambda s: s.subscription_tokens_grant,
        0,
        TARIFF_TOKENS_MAX,
    ),
    SettingSpec(
        CLOUDPAYMENTS_APP_ID,
        "text",
        "UUID CloudPayments",
        "CloudPayments",
        "Идентификатор приложения (app_id) в платёжном агрегаторе BroadApps (CLOUDPAYMENTS_APP_ID). "
        "Оплата картой доступна, когда заданы и он, и API KEY CloudPayments.",
        lambda s: s.cloudpayments_app_id.strip(),
        0,
        128,
    ),
)
_SPEC_BY_ID = {spec.setting_id: spec for spec in SETTING_SPECS}


async def _rows(db: AsyncSession, resource: str) -> dict[str, CrmOverride]:
    result = await db.execute(select(CrmOverride).where(CrmOverride.resource == resource))
    return {row.item_id: row for row in result.scalars()}


def _effective(spec: SettingSpec, row: CrmOverride | None, settings: Any) -> str | int:
    if row is not None:
        try:
            return spec.parse(row.value.get("value"), settings)
        except (BadRequestError, AttributeError):
            pass
    return spec.base(settings)


async def setting_value(db: AsyncSession, setting_id: str, settings: Any) -> Any:
    """Действующее значение одной настройки (переопределение из CRM → .env)."""
    spec = _SPEC_BY_ID[setting_id]
    row = await db.get(CrmOverride, (SETTING, setting_id))
    return _effective(spec, row, settings)


def _tariff_tokens(row: CrmOverride | None, settings: Any) -> int:
    if row is not None:
        value = row.value.get("value") if isinstance(row.value, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= TARIFF_TOKENS_MAX:
            return value
    return settings.ai_theme_token_cost


async def ai_theme_token_cost(db: AsyncSession, settings: Any) -> int:
    """Сколько токенов списывается за одну выдачу AI-слова."""
    return _tariff_tokens(await db.get(CrmOverride, (TARIFF, AI_THEME_TARIFF_ID)), settings)


def _setting_item(spec: SettingSpec, row: CrmOverride | None, settings: Any) -> dict:
    item = {
        "setting_id": spec.setting_id,
        "label": spec.label,
        "value": str(_effective(spec, row, settings)),
        "group": spec.group,
        "updated_at": as_utc(row.updated_at) if row is not None else None,
    }
    if spec.kind == "model":
        item["type"] = "enum"
        item["description"] = spec.description
        item["options"] = [{"value": m, "label": m} for m in spec.options(settings)]
    elif spec.kind == "text":
        item["type"] = "string"
        item["description"] = spec.description
        item["constraints"] = {"max_length": spec.maximum}
    else:
        item["type"] = "string"
        item["description"] = f"{spec.description} Допустимо: {spec.minimum}–{spec.maximum}."
        item["constraints"] = {"max_length": len(str(spec.maximum))}
    return item


async def list_settings(db: AsyncSession, settings: Any) -> list[dict]:
    rows = await _rows(db, SETTING)
    return [_setting_item(spec, rows.get(spec.setting_id), settings) for spec in SETTING_SPECS]


async def _store(
    db: AsyncSession, resource: str, item_id: str, row: CrmOverride | None, value: Any, actor: str | None
) -> CrmOverride:
    now = datetime.now(timezone.utc)
    if row is None:
        row = CrmOverride(resource=resource, item_id=item_id, value={"value": value}, actor=actor, updated_at=now)
        db.add(row)
    else:
        row.value = {"value": value}
        row.actor = actor
        row.updated_at = now
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("value was changed by another operator") from exc
    return row


async def _locked(db: AsyncSession, resource: str, item_id: str) -> CrmOverride | None:
    result = await db.execute(
        select(CrmOverride)
        .where(CrmOverride.resource == resource, CrmOverride.item_id == item_id)
        .with_for_update()
    )
    return result.scalar_one_or_none()


async def patch_setting(
    db: AsyncSession, settings: Any, setting_id: str, value: Any,
    if_updated_at: datetime | None, actor: str | None,
) -> dict:
    spec = _SPEC_BY_ID.get(setting_id)
    if spec is None:
        raise BadRequestError("unknown setting_id")
    row = await _locked(db, SETTING, setting_id)
    if if_updated_at is not None and not same_version(row.updated_at if row else None, if_updated_at):
        raise ConflictError("setting was changed by another operator")
    next_value = spec.parse(value, settings)
    previous = _effective(spec, row, settings)
    changed = next_value != previous
    if changed:
        row = await _store(db, SETTING, setting_id, row, next_value, actor)
    return {
        **_setting_item(spec, row, settings),
        "previous_value": str(previous),
        "changed": changed,
        "effective_after_seconds": 0,
    }


def _tariff_item(row: CrmOverride | None, settings: Any, model: str) -> dict:
    return {
        "tariff_id": AI_THEME_TARIFF_ID,
        "kind": "chat",
        "name": "Выдача AI-слова (POST /ai/generate-theme)",
        "provider": OPENAI_PROVIDER,
        "model": model,
        "unit": "generation",
        "options": None,
        "tokens": _tariff_tokens(row, settings),
        "updated_at": as_utc(row.updated_at) if row is not None else None,
    }


async def list_pricing(db: AsyncSession, settings: Any) -> list[dict]:
    row = await db.get(CrmOverride, (TARIFF, AI_THEME_TARIFF_ID))
    model = await setting_value(db, "openai_model", settings)
    return [_tariff_item(row, settings, model)]


async def patch_tariff(
    db: AsyncSession, settings: Any, tariff_id: str, tokens: float,
    if_updated_at: datetime | None, actor: str | None,
) -> dict:
    if tariff_id != AI_THEME_TARIFF_ID:
        raise BadRequestError("unknown tariff_id")
    if tokens != int(tokens) or not 0 <= tokens <= TARIFF_TOKENS_MAX:
        raise BadRequestError(f"tokens must be an integer between 0 and {TARIFF_TOKENS_MAX}")
    row = await _locked(db, TARIFF, tariff_id)
    if if_updated_at is not None and not same_version(row.updated_at if row else None, if_updated_at):
        raise ConflictError("tariff was changed by another operator")
    previous = _tariff_tokens(row, settings)
    changed = int(tokens) != previous
    if changed:
        row = await _store(db, TARIFF, tariff_id, row, int(tokens), actor)
    model = await setting_value(db, "openai_model", settings)
    return {
        **_tariff_item(row, settings, model),
        "previous_tokens": previous,
        "changed": changed,
        "effective_after_seconds": 0,
    }
