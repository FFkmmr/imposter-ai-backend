"""Каждый ответ для CRM, проверенный так, как его проверяет Broad CRM.

Модели в crm_schemas — дословный снимок CRM (коммит 5d0cf97b). Помимо model_validate
каждая проверка фиксирует разницу полей в обе стороны: что бэк шлёт сверх схемы (extra)
и каких полей CRM бэк не шлёт (absent) — иначе переименованное поле спряталось бы за
значением по умолчанию.
"""
import uuid
from datetime import datetime, timezone
from typing import Any

from httpx import AsyncClient
from pydantic import BaseModel

from crm_fixtures import PRODUCT_WEEKLY, crm_settings, fake_openai  # noqa: F401
from crm_schemas import backend_costs as costs
from crm_schemas import backend_economics as economics
from crm_schemas import backend_user as users
from crm_schemas import credentials as crm_credentials
from helpers import adapty_event, api_headers, create_user, crm_headers

P = "/v1/admin"
H = crm_headers()
BACKEND = {"backend_id", "backend_code", "backend_name"}
BACKEND_VALUES = {"backend_id": uuid.UUID(int=0), "backend_code": "", "backend_name": ""}
# Имена фич, которые читает закреплённая версия CRM.
CRM_FEATURES = {
    "products.read", "products.write_tokens", "products.write_archived", "products.write_default",
    "products.create", "products.delete", "pricing.read", "pricing.write_tokens", "settings.write",
    "requests.costs", "promo_codes.read", "promo_codes.write", "promo_codes.custom_credits",
    "credentials.read", "credentials.write", "docs.basic_auth", "route_aliases", "legal_documents",
}


def check(schema: type[BaseModel], raw: dict[str, Any], *, extra=frozenset(), absent=frozenset(), add=None) -> Any:
    fields = {field.alias or name for name, field in schema.model_fields.items()}
    assert set(raw) - fields == set(extra), f"{schema.__name__}: fields the CRM does not know"
    assert fields - set(raw) == set(absent), f"{schema.__name__}: CRM fields not sent"
    return schema.model_validate({**raw, **(add or {})})


async def get(client: AsyncClient, path: str, **params: Any) -> dict[str, Any]:
    response = await client.get(P + path, params=params, headers=H)
    assert response.status_code == 200, response.text
    return response.json()


async def seed(client: AsyncClient, fake_openai) -> tuple[str, str]:
    """Пользователь с оплатой известной и неизвестной суммы и одной AI-генерацией."""
    device_id = str(uuid.uuid4())
    user = await create_user(client, device_id)
    await adapty_event(client, device_id, product_id=PRODUCT_WEEKLY, price_usd=4.99, price_local=4.59, currency="eur")
    await adapty_event(client, device_id, event_type="subscription_renewed", product_id=PRODUCT_WEEKLY)
    response = await client.post(
        "/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": "space", "locale": "en"}
    )
    assert response.status_code == 200 and response.json()["fallback_used"] is False, response.text
    return user["id"], device_id


async def test_capabilities(client: AsyncClient):
    raw = await get(client, "/capabilities")
    parsed = check(economics.BackendEconomicsCapabilities, raw)
    assert set(parsed.features) <= CRM_FEATURES
    assert len(parsed.features) == len(set(parsed.features))
    assert crm_credentials.features_of(raw) == frozenset(parsed.features)
    check(
        economics.BackendEconomicsLimits, raw["limits"],
        absent={"product_avatar_tokens_max", "promo_credits_max"},
    )


async def test_users(client: AsyncClient, fake_openai):
    user_id, device_id = await seed(client, fake_openai)

    page = await get(client, "/users", search=device_id)
    assert set(page) == {"total", "items"} and page["total"] == 1
    item = check(users.BackendUserItem, page["items"][0], absent=BACKEND, add=BACKEND_VALUES)
    assert (item.id, item.external_id) == (user_id, device_id)
    assert (item.is_paid, item.payments_count, item.renewals_count) == (True, 2, 1)
    assert item.subscription_active is True and item.plan_id == PRODUCT_WEEKLY
    assert item.tokens == 199  # 100 + 100 за две покупки, минус одна генерация

    detail = await get(client, f"/users/{user_id}")
    card = check(users.BackendUserDetailResponse, detail, absent=BACKEND, add=BACKEND_VALUES)
    check(users.BackendUserBalance, detail["balance"])
    check(users.BackendUserSubscription, detail["subscription"])
    assert card.balance.credited_total is None and card.media_stats is None
    assert card.subscription.plan_id == PRODUCT_WEEKLY and card.subscription.last_payment_method == "adapty"
    # Одна из оплат без суммы — экономика не измерена целиком, значит null, а не заниженная сумма.
    assert card.revenue is None

    payments = await get(client, f"/users/{user_id}/payments")
    parsed = users.BackendUserPaymentsResponse.model_validate(payments)
    assert parsed.total == 2
    for raw in payments["items"]:
        check(users.BackendUserPayment, raw)
    assert {(p.amount, p.currency) for p in parsed.items} == {(4.59, "EUR"), (None, None)}

    requests = await get(client, f"/users/{user_id}/requests")
    assert requests["total"] == 1
    request = check(users.BackendUserRequest, requests["items"][0], absent={"provider_cost_estimated"})
    assert (request.status, request.tokens_spent, request.refunded) == ("ok", 1, False)
    assert request.provider_cost_usd == 0.000114 and request.duration_sec is not None

    stats = await get(client, "/stats")
    parsed_stats = check(
        users.BackendUsersStats, stats, extra={"payments_sum_usd_complete"}, absent={"cr_percent"}
    )
    assert parsed_stats.paid_users >= 1 and stats["payments_sum_usd_complete"] is False


async def test_user_revenue_when_fully_measured(client: AsyncClient, fake_openai):
    device_id = str(uuid.uuid4())
    user = await create_user(client, device_id)
    await adapty_event(client, device_id, product_id=PRODUCT_WEEKLY, price_usd=4.99)
    await client.post("/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": "sea"})
    detail = await get(client, f"/users/{user['id']}")
    revenue = check(users.BackendUserRevenue, detail["revenue"])
    assert (revenue.income_usd, revenue.api_cost_usd) == (4.99, 0.000114)
    assert revenue.providers == {"openai": 0.000114}


async def test_user_writes(client: AsyncClient):
    user = await create_user(client)
    tokens = await client.post(f"{P}/users/{user['id']}/tokens", json={"amount": 7}, headers=H)
    assert tokens.status_code == 200, tokens.text
    assert check(users.BackendUserTokensResponse, tokens.json()).tokens == 7

    request = users.GrantBackendUserSubscriptionRequest(
        product_id=PRODUCT_WEEKLY, expires_in_days=30, grant_id=str(uuid.uuid4())
    )
    for applied in (True, False):
        granted = await client.post(
            f"{P}/users/{user['id']}/subscription", json=request.model_dump(), headers=H
        )
        assert granted.status_code == 200, granted.text
        parsed = check(users.BackendUserGrantResponse, granted.json())
        assert parsed.applied is applied and parsed.subscription_active is True and parsed.tokens == 107


async def test_products(client: AsyncClient):
    grantable = await get(client, "/products")
    assert set(grantable) == {"items"} and len(grantable["items"]) == 2
    for item in grantable["items"]:
        users.BackendProduct.model_validate(item)
    for item in (await get(client, "/products", scope="all"))["items"]:
        check(economics.BackendEconomicsProduct, item, absent={"avatar_tokens", "archived", "is_default"})

    request = economics.CreateBackendProductRequest(
        product_id="com.imposter.monthly", name="com.imposter.monthly", purchase_kind="subscription", tokens=400
    )
    created = await client.post(
        P + "/products", json=request.model_dump(mode="json", exclude_none=True), headers=H
    )
    assert created.status_code == 201, created.text
    product = check(
        economics.BackendProductCreateResponse, created.json(),
        absent={"avatar_tokens", "archived", "is_default"},
    )
    assert product.tokens == 400 and product.updated_at is not None

    patch = economics.UpdateBackendProductRequest(tokens=450, if_updated_at=product.updated_at)
    updated = await client.patch(
        f"{P}/products/{product.product_id}", json=patch.model_dump(mode="json", exclude_none=True), headers=H
    )
    assert updated.status_code == 200, updated.text
    parsed = check(
        economics.BackendProductUpdateResponse, updated.json(),
        absent={"avatar_tokens", "archived", "is_default"},
    )
    assert (parsed.previous_tokens, parsed.tokens, parsed.changed) == (400, 450, True)

    deleted = await client.delete(f"{P}/products/{product.product_id}", headers=H)
    assert deleted.status_code == 204 and deleted.content == b""


async def test_pricing(client: AsyncClient):
    raw = await get(client, "/pricing")
    assert set(raw) == {"items"} and len(raw["items"]) == 1
    tariff = check(economics.BackendEconomicsTariff, raw["items"][0])
    assert (tariff.kind, tariff.unit, tariff.provider) == ("chat", "generation", "openai")

    patch = economics.UpdateBackendTariffRequest(tokens=2)
    updated = await client.patch(
        f"{P}/pricing/{tariff.tariff_id}", json=patch.model_dump(mode="json", exclude_none=True), headers=H
    )
    assert updated.status_code == 200, updated.text
    parsed = check(economics.BackendTariffUpdateResponse, updated.json())
    assert (parsed.previous_tokens, parsed.tokens, parsed.changed) == (1, 2, True)
    assert parsed.effective_after_seconds == 0 and parsed.updated_at is not None


async def test_settings(client: AsyncClient):
    raw = await get(client, "/settings")
    assert set(raw) == {"items"} and raw["items"]
    for item in raw["items"]:
        missing = {"readonly"} | ({"constraints"} if item["type"] == "enum" else {"options"})
        setting = check(economics.BackendSetting, item, absent=missing)
        assert setting.type in ("enum", "string")
        if setting.type == "enum":
            assert setting.options and setting.value in {option.value for option in setting.options}

    patch = economics.UpdateBackendSettingRequest(value="gpt-4o-mini")
    updated = await client.patch(
        f"{P}/settings/openai_model", json=patch.model_dump(mode="json", exclude_none=True), headers=H
    )
    assert updated.status_code == 200, updated.text
    parsed = check(economics.BackendSettingUpdateResponse, updated.json(), absent={"readonly", "constraints"})
    assert (parsed.previous_value, parsed.value, parsed.changed) == ("gpt-4.1-mini", "gpt-4o-mini", True)


async def test_daily_costs(client: AsyncClient, fake_openai):
    await seed(client, fake_openai)
    today = datetime.now(timezone.utc).date().isoformat()
    raw = await get(client, "/costs/daily", date_from=today, date_to=today)
    page = costs.BackendDailyCostsPage.model_validate(raw)
    assert set(raw) == {"total", "items"} and page.total == len(page.items) == 1
    row = check(costs.BackendDailyCostItem, raw["items"][0])
    assert (row.provider, row.spend_usd, row.requests, row.tokens) == ("openai", 0.000114, 6, 150)


def crm_credential_item(item: dict[str, Any]) -> economics.BackendCredentialItem:
    """BackendCredentialsService._item из CRM для креденшла без привязки."""
    return economics.BackendCredentialItem(
        credential_id=str(item["credential_id"]),
        label=crm_credentials._opt_str(item.get("label")) or item["credential_id"],
        group=crm_credentials._opt_str(item.get("group")),
        description=crm_credentials._opt_str(item.get("description")),
        configured=item.get("configured") is True,
        source=crm_credentials._opt_str(item.get("source")) or "unset",
        fingerprint=crm_credentials._opt_str(item.get("fingerprint")),
        updated_at=crm_credentials._parse_time(item.get("updated_at")),
        binding=None,
        drift=False,
        supported=True,
    )


async def test_credentials(client: AsyncClient):
    transit = {"credential_id", "label", "group", "description", "configured", "source", "fingerprint", "updated_at"}
    raw = await get(client, "/credentials")
    assert set(raw) == {"items"}
    items = crm_credentials.credential_items(raw)
    assert [item["credential_id"] for item in items] == ["openai.api_key", "cloudpayments.api_token"]
    assert all(set(item) == transit | {"constraints"} for item in items)
    assert items[0]["source"] == "env" and items[0]["configured"] is True
    # CloudPayments без CLOUDPAYMENTS_API_TOKEN — объявлен, но не задан.
    assert items[1]["source"] == "unset" and items[1]["configured"] is False
    for item in items:
        crm_credential_item(item)

    # CRM пишет значение и подтверждает его только по отпечатку.
    value = "sk-contract-" + uuid.uuid4().hex
    written = await client.patch(f"{P}/credentials/openai.api_key", json={"value": value}, headers=H)
    assert written.status_code == 200, written.text
    assert value not in written.text
    assert crm_credentials.verify_window(written.json()) == 0
    after = crm_credentials.find_item(await get(client, "/credentials"), "openai.api_key")
    assert after is not None and crm_credentials.instance_matches(after, value)
    assert crm_credential_item(after).updated_at is not None

    await client.patch(f"{P}/credentials/openai.api_key", json={"value": ""}, headers=H)
    after = crm_credentials.find_item(await get(client, "/credentials"), "openai.api_key")
    assert after is not None and crm_credentials.instance_matches(after, "")

    reset = await client.patch(f"{P}/credentials/openai.api_key", json={"value": None}, headers=H)
    assert reset.status_code == 200 and reset.json()["source"] == "env"
    assert not crm_credentials.instance_matches(reset.json(), value)


async def test_errors_carry_a_string_detail(client: AsyncClient):
    """CRM передаёт оператору detail ответов 400/404/409 дословно."""
    for response in (
        await client.patch(P + "/products/unknown", json={"tokens": 1}, headers=H),
        await client.delete(P + "/products/unknown", headers=H),
        await client.patch(P + "/pricing/unknown", json={"tokens": 1}, headers=H),
        await client.patch(P + "/settings/unknown", json={"value": 1}, headers=H),
        await client.patch(P + "/credentials/unknown", json={"value": "x"}, headers=H),
        await client.get(f"{P}/users/{uuid.uuid4()}", headers=H),
        await client.get(P + "/costs/daily?date_from=bad&date_to=bad", headers=H),
    ):
        assert response.status_code in (400, 404), response.text
        assert isinstance(response.json()["detail"], str) and response.json()["detail"]
