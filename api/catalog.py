"""Каталог продуктов-подписок: SKU из .env + продукты и переопределения из CRM.

Один источник и для ответа CRM, и для гранта токенов в Adapty-вебхуке.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models import Product
from runtime_settings import BadRequestError, ConflictError, as_utc, same_version

PRODUCT_TOKENS_MAX = 1_000_000


class NotFoundError(ValueError):
    pass


@dataclass(frozen=True)
class CatalogProduct:
    product_id: str
    name: str
    period: str | None
    tokens: int
    from_env: bool
    updated_at: datetime | None

    def item(self) -> dict:
        return {
            "product_id": self.product_id,
            "name": self.name,
            "price": None,
            "period": self.period,
            "purchase_kind": "subscription",
            "tokens": self.tokens,
            "grantable": True,
            "updated_at": as_utc(self.updated_at),
        }


def _env_products(settings: Any) -> dict[str, tuple[str, str, int]]:
    env: dict[str, tuple[str, str, int]] = {}
    if settings.subscription_product_weekly:
        env[settings.subscription_product_weekly] = (
            "Weekly subscription", "week", settings.subscription_tokens_weekly,
        )
    if settings.subscription_product_yearly:
        env.setdefault(
            settings.subscription_product_yearly,
            ("Yearly subscription", "year", settings.subscription_tokens_yearly),
        )
    return env


async def load(db: AsyncSession, settings: Any) -> dict[str, CatalogProduct]:
    rows = {row.product_id: row for row in (await db.execute(select(Product))).scalars()}
    catalog: dict[str, CatalogProduct] = {}
    for product_id, (name, period, tokens) in _env_products(settings).items():
        row = rows.pop(product_id, None)
        catalog[product_id] = CatalogProduct(
            product_id, name, period,
            row.tokens if row is not None else tokens,
            True,
            row.updated_at if row is not None else None,
        )
    for product_id in sorted(rows):
        row = rows[product_id]
        catalog[product_id] = CatalogProduct(product_id, row.name, None, row.tokens, False, row.updated_at)
    return catalog


def _check_tokens(tokens: int) -> None:
    if not 0 <= tokens <= PRODUCT_TOKENS_MAX:
        raise BadRequestError(f"tokens must be between 0 and {PRODUCT_TOKENS_MAX}")


async def create(
    db: AsyncSession, settings: Any, *, product_id: str, name: str, purchase_kind: str, tokens: int
) -> dict:
    if purchase_kind != "subscription":
        raise BadRequestError(
            "only subscription products are supported: tokens are granted on Adapty subscription events"
        )
    _check_tokens(tokens)
    if product_id in await load(db, settings):
        raise BadRequestError("product_id already exists")
    now = datetime.now(timezone.utc)
    db.add(Product(product_id=product_id, name=name, tokens=tokens, created_at=now, updated_at=now))
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise BadRequestError("product_id already exists") from exc
    return {**(await load(db, settings))[product_id].item(), "effective_after_seconds": 0}


async def patch(
    db: AsyncSession, settings: Any, product_id: str, tokens: int, if_updated_at: datetime | None
) -> dict:
    _check_tokens(tokens)
    current = (await load(db, settings)).get(product_id)
    if current is None:
        raise BadRequestError("unknown product_id")
    row = (
        await db.execute(select(Product).where(Product.product_id == product_id).with_for_update())
    ).scalar_one_or_none()
    if if_updated_at is not None and not same_version(row.updated_at if row else None, if_updated_at):
        raise ConflictError("product was changed by another operator")
    previous = row.tokens if row is not None else current.tokens
    changed = tokens != previous
    if changed:
        now = datetime.now(timezone.utc)
        if row is None:
            db.add(Product(product_id=product_id, name=current.name, tokens=tokens, created_at=now, updated_at=now))
        else:
            row.tokens = tokens
            row.updated_at = now
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError("product was changed by another operator") from exc
    return {
        **(await load(db, settings))[product_id].item(),
        "previous_tokens": previous,
        "changed": changed,
        "effective_after_seconds": 0,
    }


async def delete(db: AsyncSession, settings: Any, product_id: str) -> None:
    current = (await load(db, settings)).get(product_id)
    if current is None:
        raise NotFoundError("unknown product_id")
    if current.from_env:
        raise BadRequestError("product is defined in the instance environment and cannot be deleted")
    row = await db.get(Product, product_id)
    await db.delete(row)
    await db.commit()
