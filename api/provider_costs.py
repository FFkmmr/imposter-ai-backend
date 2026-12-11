"""Учёт платных апстримов: таблица цен, стоимость вызова, запись и дневной агрегат."""
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import openai
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models import ProviderUsage

logger = logging.getLogger(__name__)

OPENAI_PROVIDER = "openai"
OP_CHAT = "chat.completions"
OP_MODERATION = "moderations"
OP_HISTORIC = "historic"
MAX_COST_PERIOD_DAYS = 92

_MILLION = Decimal(1_000_000)
_COST_QUANTUM = Decimal("0.00000001")
_SNAPSHOT_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_STANDARD_SERVICE_TIERS = frozenset({"auto", "default"})


@dataclass(frozen=True)
class ModelPrice:
    """USD за 1M текстовых токенов, тариф Standard."""

    input_usd: Decimal
    cached_input_usd: Decimal
    output_usd: Decimal


# Единственное место цен. Источник: https://developers.openai.com/api/docs/pricing
# (таблица Standard, сверено 2026-12-11). Модель вне таблицы → стоимость «не измерена».
OPENAI_PRICES_PER_MILLION_TOKENS: dict[str, ModelPrice] = {
    "gpt-4.1": ModelPrice(Decimal("2.00"), Decimal("0.50"), Decimal("8.00")),
    "gpt-4.1-mini": ModelPrice(Decimal("0.40"), Decimal("0.10"), Decimal("1.60")),
    "gpt-4o": ModelPrice(Decimal("2.50"), Decimal("1.25"), Decimal("10.00")),
    "gpt-4o-mini": ModelPrice(Decimal("0.15"), Decimal("0.075"), Decimal("0.60")),
}
# Снапшот, цена которого отличалась от алиаса и больше не публикуется.
OPENAI_UNPRICED_SNAPSHOTS: frozenset[str] = frozenset({"gpt-4o-2024-05-13"})
OPENAI_SELECTABLE_MODELS: tuple[str, ...] = tuple(OPENAI_PRICES_PER_MILLION_TOKENS)
# Moderation API (omni-moderation-latest) на той же странице цен — «Free».
OPENAI_MODERATION_COST_USD = Decimal("0")


@dataclass(frozen=True)
class ProviderCall:
    """Один вызов апстрима; None = «не измерено»."""

    provider: str
    operation: str
    model: str | None = None
    status: str = "ok"
    token_metered: bool = True
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: Decimal | None = None


def openai_model_price(model: str) -> ModelPrice | None:
    if model in OPENAI_UNPRICED_SNAPSHOTS:
        return None
    exact = OPENAI_PRICES_PER_MILLION_TOKENS.get(model)
    if exact is not None:
        return exact
    return OPENAI_PRICES_PER_MILLION_TOKENS.get(_SNAPSHOT_SUFFIX.sub("", model))


def openai_cost_usd(
    model: str, *, input_tokens: int, cached_input_tokens: int, output_tokens: int
) -> Decimal | None:
    price = openai_model_price(model)
    if price is None or min(input_tokens, cached_input_tokens, output_tokens) < 0:
        return None
    cached = min(cached_input_tokens, input_tokens)
    cost = (
        (input_tokens - cached) * price.input_usd
        + cached * price.cached_input_usd
        + output_tokens * price.output_usd
    ) / _MILLION
    return cost.quantize(_COST_QUANTUM)


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def openai_chat_call(requested_model: str, response: Any) -> ProviderCall:
    """Запись об успешном ответе chat.completions по его usage."""
    usage = getattr(response, "usage", None)
    input_tokens = _int(getattr(usage, "prompt_tokens", None))
    output_tokens = _int(getattr(usage, "completion_tokens", None))
    total_tokens = _int(getattr(usage, "total_tokens", None))
    details = getattr(usage, "prompt_tokens_details", None)
    cached = _int(getattr(details, "cached_tokens", None))
    response_model = getattr(response, "model", None)
    model = response_model if isinstance(response_model, str) and response_model else requested_model
    tier = getattr(response, "service_tier", None)
    tier = tier if isinstance(tier, str) else None

    cost: Decimal | None = None
    if (
        input_tokens is not None
        and output_tokens is not None
        and (tier is None or tier in _STANDARD_SERVICE_TIERS)
    ):
        cost = openai_cost_usd(
            model,
            input_tokens=input_tokens,
            cached_input_tokens=cached or 0,
            output_tokens=output_tokens,
        )
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    return ProviderCall(
        provider=OPENAI_PROVIDER,
        operation=OP_CHAT,
        model=model,
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cost_usd=cost,
    )


@dataclass
class HttpAttempts:
    """Считает HTTP-попытки одного вызова SDK (вместе с его внутренними повторами).

    Подключается к httpx-клиенту как event hooks: ``request`` — попытка отправлена,
    ``response`` — на неё пришёл HTTP-ответ.
    """

    sent: int = 0
    answered: int = 0

    async def on_request(self, request: Any) -> None:
        self.sent += 1

    async def on_response(self, response: Any) -> None:
        self.answered += 1

    @property
    def every_attempt_answered(self) -> bool:
        return self.sent > 0 and self.answered == self.sent


def openai_chat_failed_call(
    requested_model: str, error: BaseException | None = None, attempts: HttpAttempts | None = None
) -> ProviderCall:
    """Неуспешный вызов chat.completions.

    Решение владельца от 2026-12-11: если OpenAI отклонил вызов HTTP-статусом ошибки
    (4xx/5xx, включая 429) и ответ пришёл на каждую попытку SDK, вызов стоит измеренные
    $0. Если ответа не было хотя бы на одну попытку (таймаут, обрыв соединения), usage не
    получен и стоимость остаётся «не измерена» (None).
    """
    rejected = (
        isinstance(error, openai.APIStatusError)
        and 400 <= error.status_code < 600
        and attempts is not None
        and attempts.every_attempt_answered
    )
    if rejected:
        return ProviderCall(
            provider=OPENAI_PROVIDER,
            operation=OP_CHAT,
            model=requested_model,
            status="error",
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
            total_tokens=0,
            cost_usd=Decimal("0"),
        )
    return ProviderCall(
        provider=OPENAI_PROVIDER, operation=OP_CHAT, model=requested_model, status="error"
    )


def openai_moderation_call(*, ok: bool) -> ProviderCall:
    return ProviderCall(
        provider=OPENAI_PROVIDER,
        operation=OP_MODERATION,
        model="omni-moderation-latest",
        status="ok" if ok else "error",
        token_metered=False,
        cost_usd=OPENAI_MODERATION_COST_USD,
    )


@dataclass
class UsageRecorder:
    """Копит вызовы одного запроса и сохраняет их, не дожидаясь исхода запроса."""

    request_log_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    calls: list[ProviderCall] = field(default_factory=list)
    _cost: Decimal = Decimal("0")
    _unmeasured: bool = False

    @property
    def cost_usd(self) -> Decimal | None:
        return None if self._unmeasured else self._cost

    async def flush(self, db: AsyncSession) -> None:
        if not self.calls:
            return
        calls, self.calls = self.calls, []
        now = datetime.now(timezone.utc)
        for call in calls:
            if call.cost_usd is None:
                self._unmeasured = True
            else:
                self._cost += call.cost_usd
        try:
            db.add_all(
                ProviderUsage(
                    created_at=now,
                    usage_date=now.date(),
                    provider=call.provider,
                    operation=call.operation,
                    model=call.model,
                    status=call.status,
                    token_metered=call.token_metered,
                    input_tokens=call.input_tokens,
                    cached_input_tokens=call.cached_input_tokens,
                    output_tokens=call.output_tokens,
                    total_tokens=call.total_tokens,
                    cost_usd=call.cost_usd,
                    request_log_id=self.request_log_id,
                    user_id=self.user_id,
                )
                for call in calls
            )
            await db.commit()
        except Exception:
            await db.rollback()
            self._unmeasured = True
            logger.error("provider usage: failed to persist %s call(s)", len(calls), exc_info=True)


class CostPeriodError(ValueError):
    pass


def parse_cost_period(date_from: str | None, date_to: str | None) -> tuple[date, date]:
    if date_from is None or date_to is None:
        raise CostPeriodError("date_from and date_to are required")
    try:
        if len(date_from) != 10 or len(date_to) != 10:
            raise ValueError
        start, end = date.fromisoformat(date_from), date.fromisoformat(date_to)
    except ValueError as exc:
        raise CostPeriodError("date_from and date_to must be YYYY-MM-DD") from exc
    if start > end:
        raise CostPeriodError("date_from must not be after date_to")
    if (end - start).days + 1 > MAX_COST_PERIOD_DAYS:
        raise CostPeriodError(f"period must not exceed {MAX_COST_PERIOD_DAYS} days")
    return start, end


async def daily_costs(
    db: AsyncSession, *, date_from: date, date_to: date, limit: int, offset: int
) -> dict:
    """Строка на (UTC-день, провайдер). Частично измеренная сумма остаётся NULL."""
    calls = func.count()
    historic = func.sum(case((ProviderUsage.operation == OP_HISTORIC, 1), else_=0))
    metered = func.sum(case((ProviderUsage.token_metered.is_(True), 1), else_=0))
    grouped = (
        select(
            ProviderUsage.usage_date.label("day"),
            ProviderUsage.provider.label("provider"),
            calls.label("calls"),
            historic.label("historic"),
            func.count(ProviderUsage.cost_usd).label("costed"),
            func.sum(ProviderUsage.cost_usd).label("spend_usd"),
            metered.label("metered"),
            func.count(ProviderUsage.total_tokens).label("with_tokens"),
            func.sum(ProviderUsage.total_tokens).label("tokens"),
        )
        .where(ProviderUsage.usage_date >= date_from, ProviderUsage.usage_date <= date_to)
        .group_by(ProviderUsage.usage_date, ProviderUsage.provider)
    )
    total = int(await db.scalar(select(func.count()).select_from(grouped.subquery())) or 0)
    rows = (
        await db.execute(grouped.order_by("day", "provider").limit(limit).offset(offset))
    ).all()
    items = []
    for row in rows:
        day = row.day if isinstance(row.day, date) else date.fromisoformat(str(row.day))
        known = not row.historic
        items.append(
            {
                "date": day.isoformat(),
                "provider": row.provider,
                "spend_usd": float(row.spend_usd) if known and row.costed == row.calls else None,
                "requests": int(row.calls) if known else None,
                "tokens": float(row.tokens or 0) if known and row.with_tokens == row.metered else None,
            }
        )
    return {"total": total, "items": items}
