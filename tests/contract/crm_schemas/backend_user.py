"""Vendored snapshot of Broad CRM definitions — do not edit by hand.

Source: BroadApps-official/broad-crm @ 5d0cf97b
  backend/app/schemas/backend_user.py

Definitions are copied verbatim; only those the CRM applies to a backend's responses (or sends to
it) are kept. When the contract moves, re-copy them from the new commit and update the pin here
and in ``docs/broad-crm-compatibility.md``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class BackendUserItem(BaseModel):
    """Строка таблицы пользователей. `backend_*` добавляет CRM при агрегации."""

    backend_id: uuid.UUID
    backend_code: str
    backend_name: str
    id: str
    external_id: str | None = None
    is_paid: bool = False
    payments_count: int = 0
    renewals_count: int = 0
    tokens: float = 0
    subscription_active: bool = False
    subscription_expires_at: datetime | None = None
    plan_id: str | None = None
    registered_at: datetime


class BackendUsersStats(BaseModel):
    """Сводка шапки списка. `cr_percent` считает CRM (paid/total)."""

    users_total: int = 0
    paid_users: int = 0
    payments_sum_usd: float = 0
    cr_percent: float = 0


class BackendUserBalance(BaseModel):
    tokens: float = 0
    credited_total: float | None = None
    spent_total: float | None = None


class BackendUserSubscription(BaseModel):
    plan_id: str | None = None
    plan_name: str | None = None
    price: str | None = None
    active: bool = False
    expires_at: datetime | None = None
    last_payment_at: datetime | None = None
    last_payment_method: str | None = None


class BackendUserRevenue(BaseModel):
    """Экономика пользователя; блок опционален по контракту (§4.5)."""

    income_usd: float = 0
    api_cost_usd: float = 0
    providers: dict[str, float] = Field(default_factory=dict)


class BackendUserMediaCounters(BaseModel):
    total: int = 0
    success: int = 0
    failed: int = 0


class BackendUserAvgGeneration(BaseModel):
    photo: float | None = None
    video: float | None = None
    overall: float | None = None


class BackendUserMediaStats(BaseModel):
    """Статистика генераций; блок опционален по контракту (§4.5)."""

    photos: BackendUserMediaCounters = Field(default_factory=BackendUserMediaCounters)
    videos: BackendUserMediaCounters = Field(default_factory=BackendUserMediaCounters)
    avg_generation_sec: BackendUserAvgGeneration = Field(default_factory=BackendUserAvgGeneration)


class BackendUserDetailResponse(BaseModel):
    """Ответ GET /api/backend-users/{backend_id}/users/{user_id}."""

    backend_id: uuid.UUID
    backend_code: str
    backend_name: str
    id: str
    external_id: str | None = None
    registered_at: datetime
    balance: BackendUserBalance = Field(default_factory=BackendUserBalance)
    subscription: BackendUserSubscription = Field(default_factory=BackendUserSubscription)
    revenue: BackendUserRevenue | None = None
    media_stats: BackendUserMediaStats | None = None


class BackendUserPayment(BaseModel):
    title: str
    description: str | None = None
    amount: float | None = None
    currency: str | None = None
    status: Literal["success", "failed"]
    occurred_at: datetime


class BackendUserPaymentsResponse(BaseModel):
    total: int
    items: list[BackendUserPayment]


class BackendUserRequest(BaseModel):
    """Строка истории запросов. Поля экономики (v1.1) — ОПЦИОНАЛЬНЫ (ADR-072 §1.1).

    Бэк уровня v1 их не отдаёт, и это не ошибка: отсутствующее поле нормализуется в
    `null`, 502 из-за него не возникает. `null` у `tokens_spent`/`provider_cost_usd`
    означает «НЕ ИЗМЕРЕНО», а не ноль (ADR-072 §5): схлопывание в 0 на уровне строки
    запрещено. `refunded: true` — списание возвращено, при этом `tokens_spent`
    остаётся заполненным (возврат не обнуляет стоимость).
    """

    endpoint: str
    prompt_preview: str | None = None
    status_code: int
    status: Literal["ok", "slow", "error"]
    duration_sec: float | None = None
    sent_at: datetime
    tokens_spent: float | None = None
    provider_cost_usd: float | None = None
    # `true` — себестоимость выведена из тарифной пачки (оценка сверху); `false` — точное
    # значение; `null` — поле не отдано или себестоимости нет. Бэк уровня v1 поле не знает —
    # отсутствующее нормализуется в `null`, 502 из-за него не возникает.
    provider_cost_estimated: bool | None = None
    refunded: bool | None = None


class BackendUserRequestsResponse(BaseModel):
    total: int
    items: list[BackendUserRequest]


class BackendProduct(BaseModel):
    """Тариф бэка для формы «Установить план».

    `archived` (contract v1.2, ADR-073 §5) транслируется, потому что форма архивные
    продукты **НЕ фильтрует** (выдать архивный план — законная операция; `archived` и
    `grantable` ортогональны), но обязана их **помечать**. `scope=grantable` МОЖЕТ
    вернуть архивные: сервер по `archived` не отбирает никогда — это поле, а не фильтр.
    Без трансляции признака пометить было бы нечем. Бэк без поддержки архива поля не
    отдаёт ⇒ `null` ⇒ помечать нечего, форма работает как прежде.
    """

    product_id: str
    name: str
    price: str | None = None
    period: str | None = None
    archived: bool | None = None


class BackendProductsResponse(BaseModel):
    items: list[BackendProduct]


class AddBackendUserTokensRequest(BaseModel):
    """Тело POST .../tokens. Отрицательное значение — списание (контракт §3.1); 0 запрещён."""

    amount: int = Field(..., ge=-1_000_000_000, le=1_000_000_000)


class GrantBackendUserSubscriptionRequest(BaseModel):
    """Тело POST .../subscription. `grant_id` — ключ идемпотентности, генерирует UI."""

    product_id: str = Field(..., min_length=1, max_length=255)
    expires_in_days: int = Field(..., gt=0, le=3660)
    grant_id: str = Field(..., min_length=1, max_length=255)


class BackendUserTokensResponse(BaseModel):
    """Ответ бэка на начисление токенов (транзит)."""

    id: str
    tokens: float


class BackendUserGrantResponse(BaseModel):
    """Ответ бэка на выдачу подписки (транзит). `applied=false` — повтор grant_id.

    `tokens` — **`None` = «НЕ ИЗМЕРЕНО», а не ноль** (нормативный принцип ADR-072 §5).
    Выдача плана баланс не меняет, поэтому бэк вправе поле не отдавать; дефолт `0`
    (прежняя редакция) превращал «поле отсутствует» в «на счету ноль», и best-effort
    touch снимка (ADR-080 §4) затирал реальный баланс нулём до следующего цикла воркера.
    У `BackendUserTokensResponse.tokens` поле обязательное — там начисление баланс
    меняет и ответ обязан его нести.
    """

    id: str
    tokens: float | None = None
    subscription_active: bool = False
    subscription_expires_at: datetime | None = None
    applied: bool = True
