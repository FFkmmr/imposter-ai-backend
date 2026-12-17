"""Оплата картой (RU) через платёжный агрегатор BroadApps (CloudPayments), как в Chat Bot.

Агрегатор владеет каталогом с ценами в RUB, страницей оплаты, рекуррентами и чеками 54-ФЗ.
Бэкенд сам CloudPayments не вызывает и подпись не проверяет:

- checkout просит у агрегатора ссылку на оплату для пользователя (``user_id`` = наш ``User.id``);
- публичный вебхук — только ТРИГГЕР: деньги подтверждает НАШ запрос
  ``GET {api_base}/users/{user_id}/payments`` НАШИМ токеном, поэтому поддельный колбэк ничего
  не начисляет;
- каждый подтверждённый платёж начисляется один раз: журнал — ``processed_webhook_events`` с
  ``event_id = cp-txn:{payment_id}`` (тот же ledger идемпотентности, что у Adapty); сумма и валюта
  платежа пишутся в ``price_local`` / ``currency``, ``price_usd`` остаётся пустым.

app id и токен управляются из CRM (настройка ``cloudpayments.app_id``, креденшл
``cloudpayments.api_token``) поверх ``CLOUDPAYMENTS_APP_ID`` / ``CLOUDPAYMENTS_API_TOKEN`` и читаются
из БД на каждом вызове. Пустое значение выключает канал.
"""
import datetime as dt
import decimal
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import catalog
import credentials
import runtime_settings
from config import get_settings
from models import CloudPaymentsCheckout, ProcessedWebhookEvent, User

logger = logging.getLogger(__name__)

LEDGER_PREFIX = "cp-txn:"
# event_type журнала; оба считаются оплатами в CRM.
EVENT_TOKENS = "cloudpayments_one_time"
EVENT_SUBSCRIPTION = "cloudpayments_subscription"
PAYMENT_EVENTS = frozenset({EVENT_TOKENS, EVENT_SUBSCRIPTION})
KIND_TOKENS = "tokens"
KIND_SUBSCRIPTION = "subscription"
_KIND_BY_EVENT = {EVENT_TOKENS: KIND_TOKENS, EVENT_SUBSCRIPTION: KIND_SUBSCRIPTION}
_EVENT_BY_KIND = {KIND_TOKENS: EVENT_TOKENS, KIND_SUBSCRIPTION: EVENT_SUBSCRIPTION}
FAILED_STATUSES = frozenset({"canceled", "cancelled", "failed"})
_TIMEOUT = httpx.Timeout(15.0)
_INTERVAL_DAYS = {"week": 7, "month": 30, "year": 365, "day": 1}
DEFAULT_SUBSCRIPTION_DAYS = 30
# Часы наши и агрегатора расходятся; платёж «чуть раньше» ссылки — тот же самый.
_CLOCK_SKEW = dt.timedelta(seconds=120)
_AMOUNT_LIMIT = decimal.Decimal("9999999999.99")
PAYMENT_ID_MAX_LENGTH = 128
_INT32_MAX = 2_147_483_647

PaymentStatus = Literal["pending", "credited", "paid_not_credited", "failed", "expired"]


class CloudPaymentsError(Exception):
    """Ожидаемый отказ канала, отдаётся как ``{"error": {"code", "message"}}``."""

    def __init__(self, code: str, message: str, status_code: int) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def not_configured() -> CloudPaymentsError:
    return CloudPaymentsError("cloudpayments_checkout_not_configured", "cloudpayments checkout not configured", 503)


def upstream_unavailable() -> CloudPaymentsError:
    return CloudPaymentsError("cloudpayments_upstream_unavailable", "payment provider unavailable", 502)


def payment_not_found() -> CloudPaymentsError:
    return CloudPaymentsError("payment_not_found", "payment not found", 404)


class VerificationUnavailableError(Exception):
    """Агрегатор не ответил; вебхук отвечает 500, чтобы он повторил колбэк."""


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def as_utc(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.timezone.utc) if value.tzinfo is None else value.astimezone(dt.timezone.utc)


# --- конфигурация ---


@dataclass(frozen=True)
class CloudPaymentsConfig:
    """Действующие значения одного запроса; пустой ``app_id``/``api_token`` выключает канал."""

    api_base: str
    app_id: str
    api_token: str

    def checkout_configured(self) -> bool:
        """checkout, статус и отмена требуют и app id, и токен."""
        return bool(self.app_id and self.api_token)

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_token}", "Accept": "application/json"}


async def effective_config(db: AsyncSession) -> CloudPaymentsConfig:
    """Оверлей CRM (иначе .env), прочитанный из БД сейчас."""
    settings = get_settings()
    app_id = await runtime_settings.setting_value(db, runtime_settings.CLOUDPAYMENTS_APP_ID, settings)
    try:
        token = await credentials.resolve(db, credentials.CLOUDPAYMENTS_API_TOKEN)
    except credentials.CredentialUnavailableError:
        logger.error("cloudpayments_api_token_unreadable")
        token = ""
    return CloudPaymentsConfig(
        api_base=settings.cloudpayments_api_base.strip().rstrip("/"),
        app_id=str(app_id or "").strip(),
        api_token=token.strip(),
    )


# --- API агрегатора ---


async def send(
    method: str, url: str, *, headers: dict[str, str], form: dict[str, str] | None = None
) -> tuple[int, Any]:
    """Один вызов агрегатора: статус и JSON-тело (``None``, если не JSON).

    ``form`` уходит как ``multipart/form-data``. Сетевой сбой — ``httpx.HTTPError``. Ни наш токен,
    ни тело ответа не логируются.
    """
    files = {name: (None, value) for name, value in form.items()} if form is not None else None
    async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False, follow_redirects=False) as client:
        response = await client.request(method, url, headers=headers, files=files)
    try:
        body = response.json()
    except ValueError:
        body = None
    return response.status_code, body


@dataclass(frozen=True)
class PaymentLink:
    payment_id: str
    payment_url: str
    status: str
    expires_at: str | None


async def create_payment_link(
    config: CloudPaymentsConfig, *, user_id: uuid.UUID, product_id: str, customer_email: str
) -> PaymentLink:
    """``POST /payments/link`` для нашего user id; ``customer_email`` передаётся, но не логируется."""
    form = {"app_id": config.app_id, "product_id": product_id, "user_id": str(user_id), "customer_email": customer_email}
    try:
        status, body = await send("POST", f"{config.api_base}/payments/link", headers=config.headers(), form=form)
    except httpx.HTTPError as exc:
        logger.warning("cloudpayments_checkout_outcome result=error reason=%s", type(exc).__name__)
        raise upstream_unavailable() from exc
    url = body.get("payment_url") if isinstance(body, dict) else None
    if not 200 <= status < 300 or not isinstance(url, str) or not url or not isinstance(body, dict):
        logger.warning("cloudpayments_checkout_outcome result=error reason=status_%s", status)
        raise upstream_unavailable()
    expires_at = body.get("expires_at")
    link = PaymentLink(
        payment_id=str(body.get("payment_id") or ""),
        payment_url=url,
        status=str(body.get("status") or "pending"),
        expires_at=expires_at if isinstance(expires_at, str) else None,
    )
    logger.info(
        "cloudpayments_checkout_outcome result=applied user_id=%s product_id=%s payment_id=%s",
        user_id, product_id, link.payment_id,
    )
    return link


@dataclass(frozen=True)
class CancelResult:
    """Ответ агрегатора; ``found=False`` — активной подписки пользователя у него нет."""

    found: bool
    status: str | None = None
    canceled_at: str | None = None
    already_canceled: bool | None = None


async def cancel_subscription(config: CloudPaymentsConfig, *, user_id: uuid.UUID) -> CancelResult:
    """``GET /users/{id}/subscriptions``, затем ``POST /subscriptions/{id}/cancel`` для активной."""
    try:
        status, listing = await send("GET", f"{config.api_base}/users/{user_id}/subscriptions", headers=config.headers())
        if status == 404:
            logger.info("cloudpayments_cancel_outcome result=no_active_subscription user_id=%s", user_id)
            return CancelResult(found=False)
        if not 200 <= status < 300:
            raise upstream_unavailable()
        items = listing.get("data") if isinstance(listing, dict) else None
        subscription_id = next(
            (
                item["subscription_id"]
                for item in (items if isinstance(items, list) else [])
                if isinstance(item, dict)
                and item.get("status") == "active"
                and isinstance(item.get("subscription_id"), str)
                and item["subscription_id"]
            ),
            None,
        )
        if subscription_id is None:
            logger.info("cloudpayments_cancel_outcome result=no_active_subscription user_id=%s", user_id)
            return CancelResult(found=False)
        status, body = await send(
            "POST", f"{config.api_base}/subscriptions/{subscription_id}/cancel", headers=config.headers()
        )
        if not 200 <= status < 300:
            raise upstream_unavailable()
    except httpx.HTTPError as exc:
        logger.warning("cloudpayments_cancel_outcome result=error reason=%s user_id=%s", type(exc).__name__, user_id)
        raise upstream_unavailable() from exc
    data = body if isinstance(body, dict) else {}
    logger.info("cloudpayments_cancel_outcome result=canceled user_id=%s", user_id)
    return CancelResult(
        found=True,
        status=data["status"] if isinstance(data.get("status"), str) else None,
        canceled_at=data["canceled_at"] if isinstance(data.get("canceled_at"), str) else None,
        already_canceled=data["already_canceled"] if isinstance(data.get("already_canceled"), bool) else None,
    )


async def list_payments(config: CloudPaymentsConfig, account_id: str) -> list[dict[str, Any]]:
    """``GET /users/{id}/payments``; ``404`` — платежей нет. ``account_id`` обязан быть UUID."""
    try:
        status, body = await send("GET", f"{config.api_base}/users/{account_id}/payments", headers=config.headers())
    except httpx.HTTPError as exc:
        logger.warning("cloudpayments_verify_outcome verify=api_error reason=%s", type(exc).__name__)
        raise VerificationUnavailableError from exc
    if status == 404:
        return []
    data = body.get("data") if isinstance(body, dict) else None
    if not 200 <= status < 300 or not isinstance(data, list):
        logger.warning("cloudpayments_verify_outcome verify=api_error reason=status_%s", status)
        raise VerificationUnavailableError
    return [item for item in data if isinstance(item, dict)]


# --- разбор колбэка и подтверждённых платежей ---


def is_uuid(value: str) -> bool:
    """Защита от SSRF: в исходящий путь попадает только канонический UUID."""
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def parse_callback_account(raw: bytes) -> tuple[str | None, str | None]:
    """``(account_id, причина_игнора)`` колбэка; задано ровно одно из двух.

    Триггер — только ``Status=Completed`` и ``OperationType=Payment``. Пользователь — ``AccountId``,
    иначе ``Data.user_id`` (``Data`` обычно JSON-строка). Карточные поля не читаются.
    """
    try:
        body = json.loads(raw) if raw else None
    except (ValueError, UnicodeDecodeError):
        return None, "invalid_json"
    if not isinstance(body, dict):
        return None, "not_an_object"
    status = str(body.get("Status") or "").strip().lower()
    operation = str(body.get("OperationType") or "").strip().lower()
    if status != "completed" or operation != "payment":
        return None, "not_a_completed_payment"
    data: Any = body.get("Data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            data = None
    candidates = (body.get("AccountId"), data.get("user_id") if isinstance(data, dict) else None)
    account_id = next(
        (str(item).strip() for item in candidates if isinstance(item, (str, int)) and not isinstance(item, bool) and str(item).strip()),
        None,
    )
    if account_id is None or not is_uuid(account_id):
        return None, "invalid_account_id"
    return account_id, None


def parse_instant(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    return as_utc(parsed)


def _product(item: dict[str, Any]) -> dict[str, Any]:
    product = item.get("product")
    return product if isinstance(product, dict) else {}


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def payment_amount(item: dict[str, Any]) -> decimal.Decimal | None:
    """Списанная с плательщика сумма: собственное ``amount`` платежа, иначе ``product.price_amount``."""
    for raw in (item.get("amount"), _product(item).get("price_amount")):
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            continue
        try:
            value = decimal.Decimal(str(raw).strip())
        except decimal.InvalidOperation:
            continue
        if value.is_finite() and 0 <= value <= _AMOUNT_LIMIT:
            return value.quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP)
    return None


def payment_currency(item: dict[str, Any]) -> str | None:
    """Код ISO 4217: собственное ``currency`` платежа, иначе ``product.price_currency``."""
    for raw in (item.get("currency"), _product(item).get("price_currency")):
        code = raw.strip().upper() if isinstance(raw, str) else ""
        if len(code) == 3 and code.isalpha():
            return code
    return None


@dataclass(frozen=True)
class VerifiedPayment:
    """Платёж, подтверждённый агрегатором; ``payment_id`` — ключ дедупа."""

    payment_id: str
    product_code: str
    payment_type: str
    paid_at: dt.datetime
    amount: decimal.Decimal | None
    currency: str | None


def rejection(item: dict[str, Any], now: dt.datetime) -> str | None:
    """Почему оплаченный платёж нельзя начислить: нет ``paid_at``, слишком старый или неполный."""
    paid_at = parse_instant(item.get("paid_at"))
    if paid_at is None:
        return "paid_at_missing"
    if paid_at < now - dt.timedelta(hours=get_settings().cloudpayments_payment_freshness_hours):
        return "outside_window"
    product = _product(item)
    payment_id = _text(item.get("payment_id"))
    if not (payment_id and _text(product.get("code")) and _text(product.get("payment_type"))):
        return "incomplete_payment"
    if len(payment_id) > PAYMENT_ID_MAX_LENGTH or len(str(_text(product.get("code")))) > 255:
        return "incomplete_payment"
    return None


def creditable_payments(items: list[dict[str, Any]], now: dt.datetime) -> list[VerifiedPayment]:
    """Оплаченные, свежие (72 ч по умолчанию) и полные платежи, без повторов."""
    paid = get_settings().cloudpayments_paid_status_set()
    result: dict[str, VerifiedPayment] = {}
    for item in items:
        if str(item.get("status") or "").strip().lower() not in paid or rejection(item, now) is not None:
            continue
        payment_id = str(_text(item.get("payment_id")))
        product = _product(item)
        result.setdefault(
            payment_id,
            VerifiedPayment(
                payment_id=payment_id,
                product_code=str(_text(product.get("code"))),
                payment_type=str(_text(product.get("payment_type"))).lower(),
                paid_at=parse_instant(item.get("paid_at")) or now,
                amount=payment_amount(item),
                currency=payment_currency(item),
            ),
        )
    return list(result.values())


def subscription_expiry(now: dt.datetime, product_code: str) -> dt.datetime:
    """``now`` плюс интервал из кода (day, week, month, year), иначе 30 дней.

    Приблизительно намеренно: агрегатор списывает каждое продление, и этот платёж продлевает доступ.
    """
    lowered = product_code.lower()
    unit = next((keyword for keyword in _INTERVAL_DAYS if keyword in lowered), None)
    return now + dt.timedelta(days=_INTERVAL_DAYS[unit] if unit else DEFAULT_SUBSCRIPTION_DAYS)


def looks_like_subscription(product_code: str) -> bool:
    """Правило Chat Bot для кодов вне каталога: ключевое слово интервала или суффикс триала."""
    lowered = product_code.lower()
    if lowered.split("_", 1)[0].isdigit():
        return False
    return any(keyword in lowered for keyword in _INTERVAL_DAYS) or lowered.endswith(("_nottrial", "_trial"))


# --- начисление ---


@dataclass(frozen=True)
class CreditPlan:
    kind: str
    tokens: int
    reclassified: bool = False


async def _catalog_tokens(db: AsyncSession, product_code: str) -> int | None:
    """Токены продукта каталога (все продукты каталога — подписки), как их правит CRM."""
    product = (await catalog.load(db, get_settings())).get(product_code)
    return None if product is None else product.tokens


async def is_sellable(db: AsyncSession, product_code: str) -> bool:
    """Allowlist checkout, симметричный вебхуку: только коды, оплату которых можно начислить."""
    if await _catalog_tokens(db, product_code) is not None:
        return True
    return product_code.lower() in get_settings().cloudpayments_product_token_map() or looks_like_subscription(product_code)


async def credit_plan(db: AsyncSession, product_code: str, payment_type: str) -> CreditPlan | None:
    """Грант одного подтверждённого платежа или ``None``, если его нельзя начислить.

    Токены — только из серверной конфигурации: каталог (продукты CRM поверх SKU .env), затем
    ``CLOUDPAYMENTS_PRODUCT_TOKENS``, затем для подписки ``CLOUDPAYMENTS_SUBSCRIPTION_TOKENS_GRANT``.
    Сумма агрегатора на грант не влияет.
    """
    settings = get_settings()
    kind = {"one_time": KIND_TOKENS, "subscription": KIND_SUBSCRIPTION}.get(payment_type)
    if kind is None:
        return None
    in_catalog = await _catalog_tokens(db, product_code)
    mapped = settings.cloudpayments_product_token_map().get(product_code.lower())
    reclassified = False
    if kind == KIND_TOKENS:
        if in_catalog is None and mapped:
            return CreditPlan(KIND_TOKENS, mapped)
        # Агрегатор замечен отдающим подписку как one_time: классифицируем по тому же правилу,
        # по которому checkout выдал ссылку, вместо потери оплаченного платежа.
        if in_catalog is None and not looks_like_subscription(product_code):
            return None
        reclassified = True
    if in_catalog is not None:
        return CreditPlan(KIND_SUBSCRIPTION, in_catalog, reclassified)
    if mapped:
        return CreditPlan(KIND_SUBSCRIPTION, mapped, reclassified)
    return CreditPlan(KIND_SUBSCRIPTION, settings.cloudpayments_subscription_tokens_grant, reclassified)


def extend_subscription(user: User, now: dt.datetime, product_code: str) -> None:
    """Включить premium до ``now + интервал``; более длинное активное право не сокращается,
    бессрочный premium остаётся бессрочным."""
    current = as_utc(user.premium_expires_at) if user.premium_expires_at is not None else None
    active = bool(user.is_premium and (current is None or current > now))
    target = subscription_expiry(now, product_code)
    if not (active and current is None):
        user.premium_expires_at = max(current, target) if active and current is not None else target
    user.is_premium = True


# --- сервис ---


@dataclass(frozen=True)
class PaymentStatusResult:
    payment_id: str
    status: PaymentStatus
    product_id: str | None = None
    kind: str | None = None
    credits_granted: int | None = None


class CloudPaymentsService:
    """Вебхук, опрос статуса и начисление; один экземпляр на запрос."""

    def __init__(self, db: AsyncSession, config: CloudPaymentsConfig) -> None:
        self.db = db
        self.config = config

    async def handle_webhook(self, raw: bytes) -> str:
        """Обработать колбэк и вернуть исход для лога.

        ``CloudPaymentsError`` (500) без токена и ``VerificationUnavailableError``, когда агрегатор
        недоступен; сбой БД пробрасывается. Все три заставляют агрегатор повторить колбэк.
        """
        if not self.config.api_token:
            logger.error("cloudpayments_webhook_outcome result=error reason=not_configured")
            raise CloudPaymentsError("cloudpayments_webhook_misconfigured", "cloudpayments api token not configured", 500)
        account_id, reason = parse_callback_account(raw)
        if account_id is None:
            return self._outcome("ignored", reason)
        user_id = await self.resolve_user(account_id)
        if user_id is None:
            # Неизвестный пользователь — никаких исходящих вызовов: эндпоинт публичный.
            return self._outcome("ignored", "user_not_found")
        # Закрыть читающую транзакцию перед сетевым вызовом до 15 с.
        await self.db.commit()
        items = await list_payments(self.config, str(user_id))
        if uuid.UUID(account_id) != user_id:
            # Старый клиент мог передать агрегатору device id.
            items += await list_payments(self.config, account_id.lower())
        payments = creditable_payments(items, utcnow())
        if not payments:
            return self._outcome("ignored", "no_creditable_payment", user_id)
        results = [await self.apply_payment(payment, user_id, account_id) for payment in payments]
        if "credited" in results:
            return self._outcome("applied", None, user_id)
        if "skipped" in results:
            # Оплаченный платёж, который не удалось ни классифицировать, ни оценить: инцидент.
            return self._outcome("ignored", "payment_skipped", user_id)
        return self._outcome("duplicate", None, user_id)

    async def resolve_user(self, account_id: str) -> uuid.UUID | None:
        """Наш user id, иначе device id, который мог передать агрегатору старый клиент."""
        value = uuid.UUID(account_id)
        return await self.db.scalar(select(User.id).where((User.id == value) | (User.device_id == value)).limit(1))

    async def apply_payment(self, payment: VerifiedPayment, user_id: uuid.UUID, account_id: str) -> str:
        """Начислить один подтверждённый платёж своей транзакцией: ``credited``, ``duplicate`` или ``skipped``.

        Строка журнала ``cp-txn:{payment_id}``, токены и (для подписки) срок premium коммитятся вместе.
        """
        event_id = f"{LEDGER_PREFIX}{payment.payment_id}"
        try:
            if await self.db.get(ProcessedWebhookEvent, event_id) is not None:
                return "duplicate"
            plan = await credit_plan(self.db, payment.product_code, payment.payment_type)
            if plan is None or (plan.kind == KIND_TOKENS and plan.tokens <= 0):
                logger.warning(
                    "cloudpayments_payment_skipped payment_id=%s product_id=%s payment_type=%s user_id=%s",
                    payment.payment_id, payment.product_code, payment.payment_type, user_id,
                )
                return "skipped"
            if plan.reclassified:
                logger.warning(
                    "cloudpayments_payment_type_mismatch payment_id=%s product_id=%s credited_as=%s",
                    payment.payment_id, payment.product_code, plan.kind,
                )
            user = await self.db.scalar(select(User).where(User.id == user_id).with_for_update())
            if user is None:
                return "duplicate"
            if user.tokens + plan.tokens > _INT32_MAX:
                logger.warning("cloudpayments_payment_skipped payment_id=%s reason=balance_limit", payment.payment_id)
                return "skipped"
            user.tokens += plan.tokens
            if plan.kind == KIND_SUBSCRIPTION:
                extend_subscription(user, utcnow(), payment.product_code)
            # Не USD-покупка стора: price_usd пуст, USD-выручка не меняется; RUB — в price_local.
            self.db.add(
                ProcessedWebhookEvent(
                    event_id=event_id,
                    event_type=_EVENT_BY_KIND[plan.kind],
                    customer_user_id=account_id[:64],
                    tokens_granted=plan.tokens,
                    user_id=user_id,
                    vendor_product_id=payment.product_code[:255],
                    price_usd=None,
                    price_local=payment.amount,
                    currency=payment.currency,
                )
            )
            await self.db.commit()
        except IntegrityError:
            # Тот же платёж начислен параллельно: решает ключ журнала.
            await self.db.rollback()
            return "duplicate"
        except Exception:
            await self.db.rollback()
            raise
        logger.info(
            "cloudpayments_payment_credited payment_id=%s product_id=%s kind=%s tokens=%s amount=%s %s user_id=%s",
            payment.payment_id, payment.product_code, plan.kind, plan.tokens, payment.amount, payment.currency, user_id,
        )
        return "credited"

    # --- опрос статуса ---

    async def remember_checkout(self, *, link: PaymentLink, user_id: uuid.UUID, product_id: str) -> None:
        """Запомнить выданную ссылку, чтобы опрос статуса мог связать её с платежом."""
        if (
            not link.payment_id
            or len(link.payment_id) > PAYMENT_ID_MAX_LENGTH
            or await self.db.get(CloudPaymentsCheckout, link.payment_id) is not None
        ):
            return
        self.db.add(
            CloudPaymentsCheckout(
                payment_id=link.payment_id,
                user_id=user_id,
                product_id=product_id[:128],
                expires_at=parse_instant(link.expires_at),
            )
        )
        try:
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()

    async def check_payment(self, *, user_id: uuid.UUID, payment_id: str) -> PaymentStatusResult:
        """Статус одного платежа пользователя: сначала журнал, затем агрегатор.

        Оплаченный, но не начисленный платёж начисляется сейчас. Чужой платёж неотличим от
        отсутствующего (404).
        """
        journal = await self._journal(user_id, payment_id)
        if journal is not None:
            return self._credited(payment_id, journal)
        checkout = await self.db.get(CloudPaymentsCheckout, payment_id)
        if checkout is not None and checkout.user_id != user_id:
            raise payment_not_found()
        link = None if checkout is None else (checkout.product_id, as_utc(checkout.created_at), checkout.expires_at)
        provider_id = checkout.provider_payment_id if checkout is not None and checkout.provider_payment_id else None
        if provider_id is not None:
            journal = await self._journal(user_id, provider_id)
            if journal is not None:
                return self._credited(payment_id, journal)
        await self.db.commit()

        try:
            items = await list_payments(self.config, str(user_id))
        except VerificationUnavailableError as exc:
            raise upstream_unavailable() from exc
        wanted = provider_id or payment_id
        item = next((entry for entry in items if str(entry.get("payment_id") or "").strip() == wanted), None)
        if item is None and link is not None and provider_id is None:
            item = await self._bind(payment_id, link[0], link[1], items)
            if item is not None:
                wanted = str(item["payment_id"]).strip()
        if item is None:
            if link is None:
                raise payment_not_found()
            # Наша ссылка без оплаты (агрегатор перечисляет только оплаченные платежи).
            expired = link[2] is not None and utcnow() > as_utc(link[2])
            return PaymentStatusResult(payment_id, "expired" if expired else "pending", link[0])

        product_id = _text(_product(item).get("code")) or (link[0] if link else None)
        status = str(item.get("status") or "").strip().lower()
        if status in FAILED_STATUSES:
            return PaymentStatusResult(payment_id, "failed", product_id)
        if status == "expired":
            return PaymentStatusResult(payment_id, "expired", product_id)
        if status not in get_settings().cloudpayments_paid_status_set():
            return PaymentStatusResult(payment_id, "pending", product_id)
        now = utcnow()
        payments = creditable_payments([item], now)
        if not payments:
            # Агрегатор может выставить статус раньше paid_at: начислит следующий опрос.
            pending = rejection(item, now) == "paid_at_missing"
            return PaymentStatusResult(payment_id, "pending" if pending else "paid_not_credited", product_id)
        if await self.apply_payment(payments[0], user_id, str(user_id)) == "skipped":
            return PaymentStatusResult(payment_id, "paid_not_credited", product_id)
        # Начислен сейчас или вебхуком мгновением раньше: владельца решает журнал.
        journal = await self._journal(user_id, wanted)
        if journal is None:
            raise payment_not_found()
        return self._credited(payment_id, journal)

    async def _bind(
        self, link_id: str, product_id: str, created_at: dt.datetime, items: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Связать ссылку с самым ранним оплаченным платежом её продукта, сделанным после выдачи."""
        candidates = sorted(
            (
                (paid_at, item)
                for item in items
                if (paid_at := parse_instant(item.get("paid_at"))) is not None
                and paid_at >= created_at - _CLOCK_SKEW
                and _text(_product(item).get("code")) == product_id
                and _text(item.get("payment_id"))
                and len(str(_text(item.get("payment_id")))) <= PAYMENT_ID_MAX_LENGTH
            ),
            key=lambda pair: pair[0],
        )
        for _, item in candidates:
            provider_id = str(_text(item.get("payment_id")))
            try:
                await self.db.execute(
                    update(CloudPaymentsCheckout)
                    .where(
                        CloudPaymentsCheckout.payment_id == link_id,
                        CloudPaymentsCheckout.provider_payment_id.is_(None),
                    )
                    .values(provider_payment_id=provider_id)
                )
                await self.db.commit()
            except IntegrityError:
                # Этот платёж уже связан с другой ссылкой.
                await self.db.rollback()
                continue
            bound = await self.db.scalar(
                select(CloudPaymentsCheckout.provider_payment_id).where(CloudPaymentsCheckout.payment_id == link_id)
            )
            return item if bound == provider_id else None
        return None

    async def _journal(self, user_id: uuid.UUID, payment_id: str) -> ProcessedWebhookEvent | None:
        row = await self.db.get(ProcessedWebhookEvent, f"{LEDGER_PREFIX}{payment_id}")
        if row is None or row.event_type not in PAYMENT_EVENTS:
            return None
        if row.user_id != user_id:
            raise payment_not_found()
        return row

    @staticmethod
    def _credited(payment_id: str, row: ProcessedWebhookEvent) -> PaymentStatusResult:
        return PaymentStatusResult(
            payment_id, "credited", row.vendor_product_id, _KIND_BY_EVENT.get(row.event_type), row.tokens_granted
        )

    @staticmethod
    def _outcome(result: str, reason: str | None, user_id: uuid.UUID | None = None) -> str:
        """Одна запись на колбэк; карточные данные, ``Data`` и токен в лог не попадают."""
        level = logging.WARNING if reason in {"user_not_found", "no_creditable_payment", "payment_skipped"} else logging.INFO
        logger.log(level, "cloudpayments_webhook_outcome result=%s reason=%s user_id=%s", result, reason, user_id)
        return result
