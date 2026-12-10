"""Vendored snapshot of Broad CRM definitions — do not edit by hand.

Source: BroadApps-official/broad-crm @ 5d0cf97b
  backend/app/schemas/backend_costs.py

Definitions are copied verbatim; only those the CRM applies to a backend's responses (or sends to
it) are kept. When the contract moves, re-copy them from the new commit and update the pin here
and in ``docs/broad-crm-compatibility.md``.
"""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, ConfigDict, Field


class BackendDailyCostItem(BaseModel):
    """Элемент `GET {P}/costs/daily` (modules/backend-costs § Дельта контракта v1.3).

    Поле контракта называется `date`; в схеме оно живёт под именем `cost_date` через
    `alias` — имя `date` затенило бы одноимённый тип в аннотациях, а `cost_date` ещё и
    совпадает с именем колонки хранилища.

    `spend_usd`/`requests`/`tokens` — `null` ⇒ бэк эту величину НЕ измеряет; отсутствие
    строки за `(день, провайдер)` — это измеренный НОЛЬ, а не «не измерено».
    """

    model_config = ConfigDict(populate_by_name=True)

    cost_date: dt.date = Field(alias="date")
    # СЫРОЙ ключ бэка: нормализация выполняется CRM при агрегации, а не при записи.
    provider: str = Field(min_length=1)
    spend_usd: float | None = None
    requests: int | None = None
    tokens: float | None = None


class BackendDailyCostsPage(BaseModel):
    """Страница ответа `GET {P}/costs/daily`: `{total, items}`."""

    total: int = 0
    items: list[BackendDailyCostItem] = Field(default_factory=list)
