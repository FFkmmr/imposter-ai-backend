"""Оплата картой (RU) через агрегатор BroadApps: ``/v1/billing/cloudpayments`` (контракт Chat Bot).

| эндпоинт | кто вызывает | якорь доверия |
|---|---|---|
| ``POST /webhook`` | кто угодно, он публичный | наш собственный проверочный запрос к агрегатору |
| ``POST /checkout`` | приложение | X-Api-Key + X-Device-Id (как остальные пользовательские ручки) |
| ``GET /payments/{paymentId}`` | приложение | X-Api-Key + X-Device-Id |
| ``POST /cancel`` | приложение | X-Api-Key + X-Device-Id |

Тело вебхука читается сырым: схема ответила бы 422 на кривой колбэк, и агрегатор повторял бы его
бесконечно.
"""
import time
import uuid
from collections import deque
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from auth import require_api_key
from cloudpayments import (
    PAYMENT_ID_MAX_LENGTH,
    CloudPaymentsError,
    CloudPaymentsService,
    VerificationUnavailableError,
    cancel_subscription,
    create_payment_link,
    effective_config,
    is_sellable,
    not_configured,
)
from config import get_settings
from database import get_db
from models import User

router = APIRouter(prefix="/billing/cloudpayments", tags=["Billing (CloudPayments)"])

_RATE_WINDOW_SECONDS = 60.0
_RATE_MAX_TRACKED_IPS = 10_000


class WebhookRateLimiter:
    """Скользящее окно на IP в пределах процесса; ограничивает наши исходящие проверочные вызовы."""

    def __init__(self) -> None:
        self.hits: dict[str, deque[float]] = {}

    def allow(self, ip: str, limit: int) -> bool:
        now = time.monotonic()
        if len(self.hits) > _RATE_MAX_TRACKED_IPS:
            self.hits.clear()
        window = self.hits.setdefault(ip, deque())
        while window and now - window[0] >= _RATE_WINDOW_SECONDS:
            window.popleft()
        if len(window) >= limit:
            return False
        window.append(now)
        return True


webhook_limiter = WebhookRateLimiter()


async def current_user_id(
    _api_key: str = Depends(require_api_key),
    x_device_id: str = Header(alias="X-Device-Id"),
    db: AsyncSession = Depends(get_db),
) -> uuid.UUID:
    """Пользователь по X-Device-Id; сначала проверяется X-Api-Key, чтобы не раскрывать наличие устройства."""
    try:
        device_id = uuid.UUID(x_device_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="X-Device-Id must be a valid UUID") from exc
    user_id = await db.scalar(select(User.id).where(User.device_id == device_id))
    if user_id is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user_id


class WebhookAck(BaseModel):
    code: int = Field(default=0, description="`0` — событие принято (платёж обработан или пропущен).")


class CheckoutRequest(BaseModel):
    """Тело создания ссылки на оплату. Пользователь берётся из заголовков, не из тела."""

    productId: str = Field(min_length=1, max_length=128, examples=["week_6.99_nottrial"])
    # Не EmailStr, как в Chat Bot: значение принадлежит форме оплаты агрегатора.
    customerEmail: str | None = Field(default=None, max_length=320, examples=["user@example.com"])


class CheckoutResponse(BaseModel):
    paymentId: str
    paymentUrl: str
    status: str
    expiresAt: str | None = None


class PaymentStatusResponse(BaseModel):
    paymentId: str
    status: Literal["pending", "credited", "paid_not_credited", "failed", "expired"]
    productId: str | None = None
    kind: Literal["tokens", "subscription"] | None = None
    creditsGranted: int | None = None


class CancelResponse(BaseModel):
    canceled: bool = Field(description="`false` — активной подписки у платёжного сервиса нет.")
    status: str | None = None
    canceledAt: str | None = None
    alreadyCanceled: bool | None = None
    willRenew: bool = Field(description="Автопродление RU-подписки после вызова.")


def error_response(code: str, message: str, status_code: int) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


def _error(exc: CloudPaymentsError) -> JSONResponse:
    return error_response(exc.code, exc.message, exc.status_code)


@router.post(
    "/webhook",
    response_model=WebhookAck,
    summary="Вебхук платёжного агрегатора (RU)",
    description=(
        "Публичный колбэк агрегатора BroadApps (CloudPayments) — только триггер: начисление идёт после "
        'того, как сервер сам подтвердит платёж запросом к агрегатору своим ключом. `200 {"code": 0}` — '
        "событие обработано; `429` — частые вызовы с одного IP; `500` — оплата не настроена, агрегатор "
        "недоступен или сбой БД (агрегатор повторит колбэк)."
    ),
)
async def cloudpayments_webhook(request: Request, db: AsyncSession = Depends(get_db)) -> JSONResponse:
    ip = request.client.host if request.client is not None else "unknown"
    if not webhook_limiter.allow(ip, get_settings().cloudpayments_webhook_rate_limit_per_ip):
        return error_response("rate_limited", "rate limit exceeded", 429)
    try:
        service = CloudPaymentsService(db, await effective_config(db))
        await service.handle_webhook(await request.body())
    except CloudPaymentsError as exc:
        return _error(exc)
    except VerificationUnavailableError:
        return error_response("cloudpayments_verification_unavailable", "payment verification unavailable", 500)
    except SQLAlchemyError:
        await db.rollback()
        return error_response("internal_error", "payment was not recorded", 500)
    return JSONResponse({"code": 0})


@router.post(
    "/checkout",
    response_model=CheckoutResponse,
    summary="Создать ссылку на оплату картой (RU)",
    description=(
        "Создаёт ссылку на оплату продукта в агрегаторе BroadApps для пользователя из X-Device-Id. "
        "`422 unknown_product` — продукт не продаётся; `502` — агрегатор недоступен; "
        "`503 cloudpayments_checkout_not_configured` — оплата картой не настроена."
    ),
)
async def cloudpayments_checkout(
    body: CheckoutRequest,
    user_id: uuid.UUID = Depends(current_user_id),
    db: AsyncSession = Depends(get_db),
):
    try:
        config = await effective_config(db)
        if not config.checkout_configured():
            raise not_configured()
        product_id = body.productId.strip()
        if not product_id or not await is_sellable(db, product_id):
            raise CloudPaymentsError("unknown_product", "unknown_product", 422)
        await db.commit()
        link = await create_payment_link(
            config, user_id=user_id, product_id=product_id, customer_email=(body.customerEmail or "").strip()
        )
        await CloudPaymentsService(db, config).remember_checkout(link=link, user_id=user_id, product_id=product_id)
    except CloudPaymentsError as exc:
        return _error(exc)
    return CheckoutResponse(
        paymentId=link.payment_id, paymentUrl=link.payment_url, status=link.status, expiresAt=link.expires_at
    )


@router.get(
    "/payments/{paymentId}",
    response_model=PaymentStatusResponse,
    summary="Статус оплаты картой (RU)",
    description=(
        "Статус платежа по `paymentId` из ответа создания ссылки; виден только платёж этого пользователя. "
        "Опрашивайте после закрытия страницы оплаты, пока `status` = `pending`. Оплаченный, но не "
        "начисленный платёж начисляется этим вызовом. `404` — платёж не найден, `502` — агрегатор "
        "недоступен, `503` — оплата картой не настроена."
    ),
)
async def cloudpayments_payment_status(
    paymentId: str = Path(description="`paymentId` из ответа создания ссылки."),
    user_id: uuid.UUID = Depends(current_user_id),
    db: AsyncSession = Depends(get_db),
):
    payment_id = paymentId.strip()
    try:
        config = await effective_config(db)
        if not config.checkout_configured():
            raise not_configured()
        if not payment_id or len(payment_id) > PAYMENT_ID_MAX_LENGTH:
            raise CloudPaymentsError("validation_error", "invalid paymentId", 422)
        result = await CloudPaymentsService(db, config).check_payment(user_id=user_id, payment_id=payment_id)
    except CloudPaymentsError as exc:
        return _error(exc)
    return PaymentStatusResponse(
        paymentId=result.payment_id,
        status=result.status,
        productId=result.product_id,
        kind=result.kind if result.kind in ("tokens", "subscription") else None,
        creditsGranted=result.credits_granted,
    )


@router.post(
    "/cancel",
    response_model=CancelResponse,
    summary="Отменить RU-подписку",
    description=(
        "Выключает автопродление активной подписки у агрегатора BroadApps; premium сохраняется до конца "
        "оплаченного периода. Подписку из App Store не затрагивает. Нет активной подписки у агрегатора — "
        "`canceled=false`. `502` — агрегатор недоступен; `503` — оплата картой не настроена."
    ),
)
async def cloudpayments_cancel(
    user_id: uuid.UUID = Depends(current_user_id),
    db: AsyncSession = Depends(get_db),
):
    try:
        config = await effective_config(db)
        if not config.checkout_configured():
            raise not_configured()
        await db.commit()
        result = await cancel_subscription(config, user_id=user_id)
    except CloudPaymentsError as exc:
        return _error(exc)
    # Своего флага автопродления у бэкенда нет: после отмены агрегатор ничего не продлевает,
    # а premium_expires_at истекает сам.
    return CancelResponse(
        canceled=result.found,
        status=result.status,
        canceledAt=result.canceled_at,
        alreadyCanceled=result.already_canceled,
        willRenew=False,
    )
