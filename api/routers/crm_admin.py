"""Broad CRM Admin API (contract v1 + economics, daily costs, settings, credentials).

Префикс /v1/admin, заголовок X-Admin-Key (секрет — ADMIN_API_KEY). Легаси-ручка
POST /v1/admin/users/tokens (X-Admin-Api-Key) живёт в routers/admin.py без изменений.
"""
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, String, case, cast, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import catalog
import cloudpayments
import credentials
import provider_costs
import runtime_settings
from auth import require_crm_admin_key
from config import get_settings
from database import get_db
from models import AdminGrant, AITopicRequestLog, ProcessedWebhookEvent, User
from routers.webhooks import PREMIUM_ACTIVATION_EVENTS
from runtime_settings import BadRequestError, ConflictError, as_utc

router = APIRouter(
    prefix="/admin",
    tags=["CRM Admin"],
    dependencies=[Depends(require_crm_admin_key)],
    include_in_schema=False,
)

TOKENS_ADJUST_MAX = 1_000_000_000
INT32_MAX = 2_147_483_647
# Оплаты пользователя: покупки Adapty и подтверждённые платежи CloudPayments (RUB, без USD-цены).
PAYMENT_EVENTS = frozenset(PREMIUM_ACTIVATION_EVENTS | cloudpayments.PAYMENT_EVENTS)
# Продукт, задающий план: подписки, но не пакеты токенов.
_PLAN_EVENTS = frozenset(PREMIUM_ACTIVATION_EVENTS | {cloudpayments.EVENT_SUBSCRIPTION})
_PAYMENT_TITLES = {
    "subscription_started": "Subscription started",
    "subscription_renewed": "Subscription renewed",
}
Limit = Query(default=50, ge=1, le=100)
Offset = Query(default=0, ge=0)
Actor = Header(default=None, alias="X-Admin-Actor", max_length=255)


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def _conflict(exc: Exception) -> HTTPException:
    return HTTPException(status_code=409, detail=str(exc))


def _parse_bound(value: str | None, *, end: bool) -> tuple[datetime | None, bool]:
    """ISO-дата/время → (UTC-граница, исключающая ли она). Дата без времени в
    date_to включает весь день."""
    if value is None or not value.strip():
        return None, False
    text = value.strip()
    try:
        if len(text) == 10:
            day = datetime.combine(date.fromisoformat(text), datetime.min.time(), tzinfo=timezone.utc)
            return (day + timedelta(days=1), True) if end else (day, False)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid date") from exc
    return as_utc(parsed), False


def _period(column, date_from: str | None, date_to: str | None) -> list:
    conditions = []
    start, _ = _parse_bound(date_from, end=False)
    stop, exclusive = _parse_bound(date_to, end=True)
    if start is not None:
        conditions.append(column >= start)
    if stop is not None:
        conditions.append(column < stop if exclusive else column <= stop)
    return conditions


def _subscription_active(user: User) -> bool:
    expires_at = as_utc(user.premium_expires_at)
    return bool(user.is_premium and (expires_at is None or expires_at > datetime.now(timezone.utc)))


def _payments_subquery():
    events = ProcessedWebhookEvent
    return (
        select(
            events.user_id.label("user_id"),
            func.count().label("payments"),
            func.sum(case((events.event_type == "subscription_renewed", 1), else_=0)).label("renewals"),
        )
        .where(events.event_type.in_(PAYMENT_EVENTS), events.user_id.is_not(None))
        .group_by(events.user_id)
        .subquery()
    )


async def _plan_ids(db: AsyncSession, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Последний известный продукт пользователя: покупка через Adapty или CloudPayments, выдача из CRM."""
    if not user_ids:
        return {}
    latest: dict[uuid.UUID, tuple[datetime, str]] = {}
    events = await db.execute(
        select(
            ProcessedWebhookEvent.user_id,
            ProcessedWebhookEvent.created_at,
            ProcessedWebhookEvent.vendor_product_id,
        ).where(
            ProcessedWebhookEvent.user_id.in_(user_ids),
            ProcessedWebhookEvent.event_type.in_(_PLAN_EVENTS),
            ProcessedWebhookEvent.vendor_product_id.is_not(None),
        )
    )
    grants = await db.execute(
        select(AdminGrant.user_id, AdminGrant.created_at, AdminGrant.product_id).where(
            AdminGrant.user_id.in_(user_ids)
        )
    )
    for user_id, created_at, product_id in (*events.all(), *grants.all()):
        stamp = as_utc(created_at)
        if user_id not in latest or stamp > latest[user_id][0]:
            latest[user_id] = (stamp, product_id)
    return {user_id: product_id for user_id, (_, product_id) in latest.items()}


async def _user_or_404(db: AsyncSession, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


# --- users v1 ---


@router.get("/users")
async def list_users(
    limit: int = Limit,
    offset: int = Offset,
    search: str | None = Query(default=None, max_length=255),
    date_from: str | None = Query(default=None, max_length=40),
    date_to: str | None = Query(default=None, max_length=40),
    is_paid: bool | None = None,
    db: AsyncSession = Depends(get_db),
):
    pay = _payments_subquery()
    conditions = _period(User.created_at, date_from, date_to)
    if search and search.strip():
        text = search.strip()
        try:
            exact = uuid.UUID(text)
            conditions.append(or_(User.id == exact, User.device_id == exact))
        except ValueError:
            needle = f"%{text.replace('-', '').lower()}%"
            conditions.append(
                or_(
                    func.lower(func.replace(cast(User.id, String), "-", "")).like(needle),
                    func.lower(func.replace(cast(User.device_id, String), "-", "")).like(needle),
                )
            )
    if is_paid is True:
        conditions.append(pay.c.payments > 0)
    elif is_paid is False:
        conditions.append(pay.c.payments.is_(None))

    base = select(User, pay.c.payments, pay.c.renewals).outerjoin(pay, pay.c.user_id == User.id).where(*conditions)
    total = int(await db.scalar(select(func.count()).select_from(base.subquery())) or 0)
    rows = (
        await db.execute(base.order_by(User.created_at.desc(), User.id.desc()).limit(limit).offset(offset))
    ).all()
    plans = await _plan_ids(db, [user.id for user, _, _ in rows])
    return {
        "total": total,
        "items": [
            {
                "id": str(user.id),
                "external_id": str(user.device_id),
                "is_paid": bool(payments),
                "payments_count": int(payments or 0),
                "renewals_count": int(renewals or 0),
                "tokens": user.tokens,
                "subscription_active": _subscription_active(user),
                "subscription_expires_at": as_utc(user.premium_expires_at),
                "plan_id": plans.get(user.id),
                "registered_at": as_utc(user.created_at),
            }
            for user, payments, renewals in rows
        ],
    }


@router.get("/users/{user_id}")
async def get_user(user_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    user = await _user_or_404(db, user_id)
    events = ProcessedWebhookEvent
    paid = (events.user_id == user.id, events.event_type.in_(PAYMENT_EVENTS))
    adapty = events.event_type.in_(PREMIUM_ACTIVATION_EVENTS)
    payments, store_payments, priced, income, last_payment_at = (
        await db.execute(
            select(
                func.count(),
                func.sum(case((adapty, 1), else_=0)),
                func.count(events.price_usd),
                func.sum(events.price_usd),
                func.max(events.created_at),
            ).where(*paid)
        )
    ).one()
    last_event_type = (
        await db.scalar(
            select(events.event_type).where(*paid)
            .order_by(events.created_at.desc(), events.event_id.desc()).limit(1)
        )
        if payments
        else None
    )
    logs = AITopicRequestLog
    requests, costed, api_cost = (
        await db.execute(
            select(func.count(), func.count(logs.provider_cost_usd), func.sum(logs.provider_cost_usd))
            .where(logs.device_id == user.device_id)
        )
    ).one()

    # Экономика отдаётся только когда измерена целиком; иначе null, а не заниженная сумма.
    # Платежи CloudPayments в RUB в USD-выручку не входят и её полноту не портят.
    revenue = None
    if int(store_payments or 0) == priced and requests == costed:
        api_cost_usd = float(api_cost or 0)
        revenue = {
            "income_usd": float(income or 0),
            "api_cost_usd": api_cost_usd,
            "providers": {provider_costs.OPENAI_PROVIDER: api_cost_usd} if requests else {},
        }

    plan_id = (await _plan_ids(db, [user.id])).get(user.id)
    product = (await catalog.load(db, get_settings())).get(plan_id) if plan_id else None
    return {
        "id": str(user.id),
        "external_id": str(user.device_id),
        "registered_at": as_utc(user.created_at),
        "balance": {"tokens": user.tokens, "credited_total": None, "spent_total": None},
        "subscription": {
            "plan_id": plan_id,
            "plan_name": product.name if product else None,
            "price": None,
            "active": _subscription_active(user),
            "expires_at": as_utc(user.premium_expires_at),
            "last_payment_at": as_utc(last_payment_at),
            "last_payment_method": (
                None if last_event_type is None
                else "cloudpayments" if last_event_type in cloudpayments.PAYMENT_EVENTS
                else "adapty"
            ),
        },
        "revenue": revenue,
        "media_stats": None,
    }


@router.get("/users/{user_id}/payments")
async def list_user_payments(
    user_id: uuid.UUID, limit: int = Limit, offset: int = Offset, db: AsyncSession = Depends(get_db)
):
    user = await _user_or_404(db, user_id)
    events = ProcessedWebhookEvent
    conditions = (events.user_id == user.id, events.event_type.in_(PAYMENT_EVENTS))
    total = int(await db.scalar(select(func.count()).select_from(events).where(*conditions)) or 0)
    rows = (
        await db.execute(
            select(events).where(*conditions)
            .order_by(events.created_at.desc(), events.event_id.desc()).limit(limit).offset(offset)
        )
    ).scalars()
    items = []
    for event in rows:
        if event.price_local is not None and event.currency:
            amount, currency = float(event.price_local), event.currency
        elif event.price_usd is not None:
            amount, currency = float(event.price_usd), "USD"
        else:
            amount, currency = None, None
        product = event.vendor_product_id or "unknown product"
        card = event.event_type in cloudpayments.PAYMENT_EVENTS
        items.append(
            {
                "title": product if card else _PAYMENT_TITLES.get(event.event_type, event.event_type),
                "description": (
                    f"CloudPayments · +{event.tokens_granted} tokens"
                    if card
                    else f"Adapty · {product} · +{event.tokens_granted} tokens"
                ),
                "amount": amount,
                "currency": currency,
                "status": "success",
                "occurred_at": as_utc(event.created_at),
            }
        )
    return {"total": total, "items": items}


@router.get("/users/{user_id}/requests")
async def list_user_requests(
    user_id: uuid.UUID, limit: int = Limit, offset: int = Offset, db: AsyncSession = Depends(get_db)
):
    user = await _user_or_404(db, user_id)
    logs = AITopicRequestLog
    condition = logs.device_id == user.device_id
    total = int(await db.scalar(select(func.count()).select_from(logs).where(condition)) or 0)
    rows = (
        await db.execute(
            select(logs).where(condition).order_by(logs.created_at.desc(), logs.id.desc())
            .limit(limit).offset(offset)
        )
    ).scalars()
    return {
        "total": total,
        "items": [
            {
                "endpoint": "/v1/ai/generate-theme",
                "prompt_preview": log.sanitized_prompt,
                "status_code": 200,
                "status": "error" if log.fallback_reason == "ai_unavailable" else "ok",
                "duration_sec": None if log.duration_ms is None else log.duration_ms / 1000,
                "sent_at": as_utc(log.created_at),
                "tokens_spent": log.tokens_spent,
                "provider_cost_usd": None if log.provider_cost_usd is None else float(log.provider_cost_usd),
                "refunded": False,
            }
            for log in rows
        ],
    }


@router.get("/stats")
async def get_stats(
    date_from: str | None = Query(default=None, max_length=40),
    date_to: str | None = Query(default=None, max_length=40),
    db: AsyncSession = Depends(get_db),
):
    pay = _payments_subquery()
    registered = _period(User.created_at, date_from, date_to)
    users_total = int(await db.scalar(select(func.count()).select_from(User).where(*registered)) or 0)
    paid_users = int(
        await db.scalar(
            select(func.count()).select_from(User).join(pay, pay.c.user_id == User.id).where(*registered)
        )
        or 0
    )
    events = ProcessedWebhookEvent
    payments, priced, total_usd = (
        await db.execute(
            # Только покупки стора: RUB-платежи CloudPayments в USD-сумму не входят.
            select(func.count(), func.count(events.price_usd), func.sum(events.price_usd)).where(
                events.event_type.in_(PREMIUM_ACTIVATION_EVENTS),
                *_period(events.created_at, date_from, date_to),
            )
        )
    ).one()
    return {
        "users_total": users_total,
        "paid_users": paid_users,
        # Только платежи с известной USD-суммой; полнота — в соседнем признаке.
        "payments_sum_usd": float(total_usd or 0),
        "payments_sum_usd_complete": payments == priced,
    }


class TokensAdjustRequest(BaseModel):
    amount: int = Field(ge=-TOKENS_ADJUST_MAX, le=TOKENS_ADJUST_MAX)


@router.post("/users/{user_id}/tokens")
async def adjust_tokens(user_id: uuid.UUID, body: TokensAdjustRequest, db: AsyncSession = Depends(get_db)):
    if body.amount == 0:
        raise HTTPException(status_code=400, detail="amount must not be zero")
    user = await _user_or_404(db, user_id)
    balance = cast(User.tokens, BigInteger) + body.amount
    result = await db.execute(
        update(User)
        .where(User.id == user.id, balance >= 0, balance <= INT32_MAX)
        .values(tokens=User.tokens + body.amount)
    )
    if result.rowcount == 0:
        detail = "insufficient tokens: balance cannot go negative" if body.amount < 0 else "balance limit exceeded"
        raise HTTPException(status_code=400, detail=detail)
    await db.commit()
    await db.refresh(user)
    return {"id": str(user.id), "tokens": user.tokens}


class SubscriptionGrantRequest(BaseModel):
    product_id: str = Field(min_length=1, max_length=255)
    expires_in_days: int = Field(gt=0, le=3660)
    grant_id: str = Field(min_length=1, max_length=255)


def _grant_response(user: User, applied: bool) -> dict:
    return {
        "id": str(user.id),
        "tokens": user.tokens,
        "subscription_active": _subscription_active(user),
        "subscription_expires_at": as_utc(user.premium_expires_at),
        "applied": applied,
    }


@router.post("/users/{user_id}/subscription")
async def grant_subscription(
    user_id: uuid.UUID, body: SubscriptionGrantRequest, db: AsyncSession = Depends(get_db)
):
    user = (
        await db.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    existing = await db.get(AdminGrant, body.grant_id)
    if existing is not None:
        if (existing.user_id, existing.product_id, existing.expires_in_days) != (
            user.id, body.product_id, body.expires_in_days,
        ):
            raise HTTPException(status_code=409, detail="grant_id was already used with different parameters")
        return _grant_response(user, applied=False)

    product = (await catalog.load(db, get_settings())).get(body.product_id)
    if product is None:
        raise HTTPException(status_code=400, detail="unknown product_id")
    if user.tokens + product.tokens > INT32_MAX:
        raise HTTPException(status_code=400, detail="balance limit exceeded")

    now = datetime.now(timezone.utc)
    active = _subscription_active(user)
    # Активная подписка продлевается от своей даты; бессрочный premium остаётся бессрочным.
    if not (active and user.premium_expires_at is None):
        start = as_utc(user.premium_expires_at) if active else now
        user.premium_expires_at = start + timedelta(days=body.expires_in_days)
    user.is_premium = True
    user.tokens += product.tokens
    db.add(
        AdminGrant(
            grant_id=body.grant_id,
            user_id=user.id,
            product_id=body.product_id,
            expires_in_days=body.expires_in_days,
            tokens_granted=product.tokens,
            created_at=now,
        )
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        await db.refresh(user)
        return _grant_response(user, applied=False)
    return _grant_response(user, applied=True)


# --- economics ---


@router.get("/capabilities")
async def get_capabilities():
    features = [
        "products.read",
        "products.write_tokens",
        "products.create",
        "products.delete",
        "pricing.read",
        "pricing.write_tokens",
        "settings.write",
        "requests.costs",
        "credentials.read",
    ]
    if credentials.encryption_configured():
        features.append("credentials.write")
    return {
        "contract_version": 1,
        "features": features,
        "limits": {
            "product_tokens_max": catalog.PRODUCT_TOKENS_MAX,
            "tariff_tokens_max": runtime_settings.TARIFF_TOKENS_MAX,
            "tariff_decimal_places": 0,
        },
        "cache_effective_after_seconds": 0,
    }


@router.get("/products")
async def list_products(
    scope: Literal["grantable", "all"] = "grantable", db: AsyncSession = Depends(get_db)
):
    # Все продукты — подписки, каждую можно выдать вручную: scope состав не меняет.
    return {"items": [product.item() for product in (await catalog.load(db, get_settings())).values()]}


class ProductCreateRequest(BaseModel):
    product_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=255)
    purchase_kind: str = Field(min_length=1, max_length=32)
    tokens: int = Field(ge=0)
    avatar_tokens: int | None = None
    is_default: bool | None = None


@router.post("/products", status_code=201)
async def create_product(body: ProductCreateRequest, db: AsyncSession = Depends(get_db)):
    if any(char.isspace() for char in body.product_id):
        raise HTTPException(status_code=400, detail="product_id must not contain whitespace")
    if body.avatar_tokens is not None or body.is_default is not None:
        raise HTTPException(status_code=400, detail="avatar_tokens and is_default are not supported")
    try:
        return await catalog.create(
            db, get_settings(),
            product_id=body.product_id, name=body.name.strip() or body.product_id,
            purchase_kind=body.purchase_kind, tokens=body.tokens,
        )
    except BadRequestError as exc:
        raise _bad_request(exc) from exc


class ProductPatchRequest(BaseModel):
    tokens: int | None = Field(default=None, ge=0)
    avatar_tokens: int | None = None
    archived: bool | None = None
    is_default: bool | None = None
    if_updated_at: datetime | None = None


@router.patch("/products/{product_id}")
async def patch_product(product_id: str, body: ProductPatchRequest, db: AsyncSession = Depends(get_db)):
    if body.avatar_tokens is not None or body.archived is not None or body.is_default is not None:
        raise HTTPException(
            status_code=400, detail="only tokens can be changed: archive, avatar tokens and default are not supported"
        )
    if body.tokens is None:
        raise HTTPException(status_code=400, detail="tokens is required")
    try:
        return await catalog.patch(db, get_settings(), product_id, body.tokens, body.if_updated_at)
    except ConflictError as exc:
        raise _conflict(exc) from exc
    except BadRequestError as exc:
        raise _bad_request(exc) from exc


@router.delete("/products/{product_id}", status_code=204)
async def delete_product(product_id: str, db: AsyncSession = Depends(get_db)):
    try:
        await catalog.delete(db, get_settings(), product_id)
    except catalog.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BadRequestError as exc:
        raise _bad_request(exc) from exc
    return Response(status_code=204)


@router.get("/pricing")
async def list_pricing(db: AsyncSession = Depends(get_db)):
    return {"items": await runtime_settings.list_pricing(db, get_settings())}


class TariffPatchRequest(BaseModel):
    tokens: float = Field(ge=0)
    if_updated_at: datetime | None = None


@router.patch("/pricing/{tariff_id}")
async def patch_pricing(
    tariff_id: str, body: TariffPatchRequest, actor: str | None = Actor, db: AsyncSession = Depends(get_db)
):
    try:
        return await runtime_settings.patch_tariff(
            db, get_settings(), tariff_id, body.tokens, body.if_updated_at, actor
        )
    except ConflictError as exc:
        raise _conflict(exc) from exc
    except BadRequestError as exc:
        raise _bad_request(exc) from exc


@router.get("/settings")
async def list_settings(db: AsyncSession = Depends(get_db)):
    return {"items": await runtime_settings.list_settings(db, get_settings())}


class SettingPatchRequest(BaseModel):
    value: Any = Field(...)
    if_updated_at: datetime | None = None


@router.patch("/settings/{setting_id}")
async def patch_setting(
    setting_id: str, body: SettingPatchRequest, actor: str | None = Actor, db: AsyncSession = Depends(get_db)
):
    try:
        return await runtime_settings.patch_setting(
            db, get_settings(), setting_id, body.value, body.if_updated_at, actor
        )
    except ConflictError as exc:
        raise _conflict(exc) from exc
    except BadRequestError as exc:
        raise _bad_request(exc) from exc


# --- costs v1.3 ---


@router.get("/costs/daily")
async def list_daily_costs(
    date_from: str | None = Query(default=None, max_length=32),
    date_to: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=1000, ge=1, le=1000),
    offset: int = Offset,
    db: AsyncSession = Depends(get_db),
):
    try:
        start, end = provider_costs.parse_cost_period(date_from, date_to)
    except provider_costs.CostPeriodError as exc:
        raise _bad_request(exc) from exc
    return await provider_costs.daily_costs(db, date_from=start, date_to=end, limit=limit, offset=offset)


# --- credentials v1.6 ---


@router.get("/credentials")
async def list_credentials(db: AsyncSession = Depends(get_db)):
    return {"items": await credentials.describe(db)}


class CredentialPatchRequest(BaseModel):
    value: str | None = Field(...)


@router.patch("/credentials/{credential_id}")
async def patch_credential(
    credential_id: str, body: CredentialPatchRequest, db: AsyncSession = Depends(get_db)
):
    try:
        return await credentials.update(db, credential_id, body.value)
    except BadRequestError as exc:
        raise _bad_request(exc) from exc
    except credentials.CredentialUnavailableError as exc:
        raise HTTPException(status_code=503, detail="Credential storage is not configured") from exc
