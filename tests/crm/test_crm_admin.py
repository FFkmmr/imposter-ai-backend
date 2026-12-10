"""
tests/crm — поведение CRM Admin API (/v1/admin, X-Admin-Key).

Covers:
  - auth: 401 без ключа/с чужим ключом, fail-closed при пустом ADMIN_API_KEY,
    легаси X-Admin-Api-Key не открывает контрактные ручки (и наоборот)
  - users: порядок, пагинация, фильтры; кошелёк; выдача подписки (идемпотентность)
  - продукты: создание → покупка начисляет его токены; правка → следующая покупка; удаление
  - тариф: изменение → следующее списание идёт по нему
  - настройки: модель, суточный лимит, грант неизвестного продукта — действуют сразу
  - креденшл openai.api_key: клиент OpenAI получает действующее значение
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from crm_fixtures import PRODUCT_WEEKLY, PRODUCT_YEARLY, crm_settings, fake_openai  # noqa: F401
from helpers import (
    ADMIN_KEY,
    adapty_event,
    admin_headers,
    api_headers,
    create_premium_user,
    create_user,
    crm_headers,
    get_user_tokens,
)

P = "/v1/admin"
H = crm_headers()
GET_PATHS = (
    "/users", "/stats", "/products", "/capabilities", "/pricing", "/settings", "/credentials",
    "/costs/daily?date_from=2026-01-01&date_to=2026-01-02",
)


async def _generate(client: AsyncClient, device_id: str, topic: str = "space") -> dict:
    resp = await client.post("/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": topic})
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestAuth:
    @pytest.mark.parametrize("path", GET_PATHS)
    async def test_missing_key_returns_401(self, client: AsyncClient, path: str):
        resp = await client.get(P + path)
        assert resp.status_code == 401
        assert resp.json() == {"detail": "Invalid admin key"}

    @pytest.mark.parametrize("path", GET_PATHS)
    async def test_wrong_key_returns_401(self, client: AsyncClient, path: str):
        assert (await client.get(P + path, headers={"X-Admin-Key": "wrong"})).status_code == 401

    @pytest.mark.parametrize("path", GET_PATHS)
    async def test_valid_key_returns_200(self, client: AsyncClient, path: str):
        assert (await client.get(P + path, headers=H)).status_code == 200

    async def test_writes_require_key(self, client: AsyncClient):
        user_id = uuid.uuid4()
        for method, path in (
            ("post", f"/users/{user_id}/tokens"),
            ("post", f"/users/{user_id}/subscription"),
            ("post", "/products"),
            ("patch", "/products/x"),
            ("delete", "/products/x"),
            ("patch", "/pricing/ai_theme"),
            ("patch", "/settings/openai_model"),
            ("patch", "/credentials/openai.api_key"),
        ):
            resp = await client.request(method, P + path, json={} if method != "delete" else None)
            assert resp.status_code == 401, (method, path)

    @pytest.mark.parametrize("key", ["", ADMIN_KEY, "anything"])
    async def test_empty_secret_fails_closed(self, client: AsyncClient, monkeypatch, key: str):
        monkeypatch.setattr(get_settings(), "admin_api_key", "")
        assert (await client.get(P + "/users", headers={"X-Admin-Key": key})).status_code == 401

    async def test_legacy_header_does_not_open_contract(self, client: AsyncClient):
        assert (await client.get(P + "/users", headers=admin_headers())).status_code == 401

    async def test_legacy_endpoint_keeps_working(self, client: AsyncClient):
        did = str(uuid.uuid4())
        await create_user(client, did)
        resp = await client.post(
            P + "/users/tokens", headers=admin_headers(), json={"device_id": did, "tokens_amount": 3}
        )
        assert resp.status_code == 200 and resp.json()["tokens"] == 3


class TestUsers:
    async def test_order_pagination_and_limit(self, client: AsyncClient, db_session: AsyncSession):
        from models import User

        base = datetime(2031, 1, 1, tzinfo=timezone.utc)
        users = [User(device_id=uuid.uuid4(), created_at=base + timedelta(days=i)) for i in range(3)]
        db_session.add_all(users)
        await db_session.flush()

        params = {"date_from": "2031-01-01", "date_to": "2031-01-03"}
        page = (await client.get(P + "/users", params={**params, "limit": 2}, headers=H)).json()
        assert page["total"] == 3
        assert [item["id"] for item in page["items"]] == [str(users[2].id), str(users[1].id)]
        rest = (await client.get(P + "/users", params={**params, "limit": 2, "offset": 2}, headers=H)).json()
        assert [item["id"] for item in rest["items"]] == [str(users[0].id)]
        # date_to без времени включает весь день.
        last_day = (await client.get(P + "/users", params={"date_from": "2031-01-03", "date_to": "2031-01-03"}, headers=H)).json()
        assert last_day["total"] == 1
        assert (await client.get(P + "/users", params={"limit": 101}, headers=H)).status_code == 422
        assert (await client.get(P + "/users", params={"date_from": "nope"}, headers=H)).status_code == 400

    async def test_search_and_is_paid(self, client: AsyncClient):
        paid_device, free_device = str(uuid.uuid4()), str(uuid.uuid4())
        paid = await create_user(client, paid_device)
        free = await create_user(client, free_device)
        await adapty_event(client, paid_device, product_id=PRODUCT_WEEKLY)

        by_id = (await client.get(P + "/users", params={"search": paid["id"]}, headers=H)).json()
        assert [item["id"] for item in by_id["items"]] == [paid["id"]]
        by_part = (await client.get(P + "/users", params={"search": free_device[:13].upper()}, headers=H)).json()
        assert [item["id"] for item in by_part["items"]] == [free["id"]]

        ids = {paid["id"], free["id"]}
        paid_only = (await client.get(P + "/users", params={"is_paid": "true", "limit": 100}, headers=H)).json()
        unpaid = (await client.get(P + "/users", params={"is_paid": "false", "limit": 100}, headers=H)).json()
        assert {i["id"] for i in paid_only["items"]} & ids == {paid["id"]}
        assert {i["id"] for i in unpaid["items"]} & ids == {free["id"]}

    async def test_cancelled_subscription_is_not_a_payment(self, client: AsyncClient):
        device_id = str(uuid.uuid4())
        user = await create_user(client, device_id)
        await adapty_event(client, device_id, product_id=PRODUCT_WEEKLY, price_usd=4.99)
        await adapty_event(client, device_id, event_type="subscription_cancelled")
        item = (await client.get(P + "/users", params={"search": user["id"]}, headers=H)).json()["items"][0]
        assert (item["payments_count"], item["renewals_count"], item["subscription_active"]) == (1, 0, False)
        payments = (await client.get(f"{P}/users/{user['id']}/payments", headers=H)).json()
        assert payments["total"] == 1 and payments["items"][0]["amount"] == 4.99
        assert payments["items"][0]["currency"] == "USD"

    async def test_unknown_user_returns_404(self, client: AsyncClient):
        missing = uuid.uuid4()
        for path in ("", "/payments", "/requests"):
            assert (await client.get(f"{P}/users/{missing}{path}", headers=H)).status_code == 404
        assert (await client.post(f"{P}/users/{missing}/tokens", json={"amount": 1}, headers=H)).status_code == 404

    async def test_requests_history_of_fallback_is_measured_zero(self, client: AsyncClient):
        device_id = str(uuid.uuid4())
        user = await create_user(client, device_id)
        assert (await _generate(client, device_id))["fallback_reason"] == "premium_required"
        item = (await client.get(f"{P}/users/{user['id']}/requests", headers=H)).json()["items"][0]
        assert (item["tokens_spent"], item["provider_cost_usd"], item["status"]) == (0, 0.0, "ok")

    async def test_history_before_accounting_is_unmeasured(self, client: AsyncClient, db_session: AsyncSession):
        from models import AITopicRequestLog

        device_id = str(uuid.uuid4())
        user = await create_user(client, device_id)
        db_session.add(
            AITopicRequestLog(device_id=uuid.UUID(device_id), locale="en", sanitized_prompt="old", mode="standard")
        )
        await db_session.flush()
        item = (await client.get(f"{P}/users/{user['id']}/requests", headers=H)).json()["items"][0]
        assert item["tokens_spent"] is None and item["provider_cost_usd"] is None and item["duration_sec"] is None
        assert (await client.get(f"{P}/users/{user['id']}", headers=H)).json()["revenue"] is None


class TestWallet:
    async def test_credit_and_debit(self, client: AsyncClient):
        user = await create_user(client)
        url = f"{P}/users/{user['id']}/tokens"
        assert (await client.post(url, json={"amount": 10}, headers=H)).json()["tokens"] == 10
        # Не идемпотентно: повтор начисляет ещё раз.
        assert (await client.post(url, json={"amount": 10}, headers=H)).json()["tokens"] == 20
        assert (await client.post(url, json={"amount": -5}, headers=H)).json()["tokens"] == 15

    async def test_debit_below_zero_returns_400(self, client: AsyncClient, db_session: AsyncSession):
        device_id = str(uuid.uuid4())
        user = await create_user(client, device_id)
        url = f"{P}/users/{user['id']}/tokens"
        await client.post(url, json={"amount": 3}, headers=H)
        resp = await client.post(url, json={"amount": -4}, headers=H)
        assert resp.status_code == 400 and "negative" in resp.json()["detail"]
        assert await get_user_tokens(db_session, device_id) == 3

    async def test_zero_amount_returns_400(self, client: AsyncClient):
        user = await create_user(client)
        assert (await client.post(f"{P}/users/{user['id']}/tokens", json={"amount": 0}, headers=H)).status_code == 400


class TestSubscriptionGrant:
    async def test_grant_is_idempotent_by_grant_id(self, client: AsyncClient):
        user = await create_user(client)
        body = {"product_id": PRODUCT_YEARLY, "expires_in_days": 30, "grant_id": "g-1"}
        first = (await client.post(f"{P}/users/{user['id']}/subscription", json=body, headers=H)).json()
        assert first["applied"] is True and first["tokens"] == 1500 and first["subscription_active"] is True
        repeat = (await client.post(f"{P}/users/{user['id']}/subscription", json=body, headers=H)).json()
        assert repeat["applied"] is False and repeat["tokens"] == 1500
        assert repeat["subscription_expires_at"] == first["subscription_expires_at"]

    async def test_active_subscription_is_extended(self, client: AsyncClient):
        user = await create_user(client)
        url = f"{P}/users/{user['id']}/subscription"
        first = (await client.post(url, json={"product_id": PRODUCT_WEEKLY, "expires_in_days": 10, "grant_id": "g-a"}, headers=H)).json()
        second = (await client.post(url, json={"product_id": PRODUCT_WEEKLY, "expires_in_days": 5, "grant_id": "g-b"}, headers=H)).json()
        delta = datetime.fromisoformat(second["subscription_expires_at"]) - datetime.fromisoformat(first["subscription_expires_at"])
        assert delta == timedelta(days=5) and second["tokens"] == 200
        listed = (await client.get(P + "/users", params={"search": user["id"]}, headers=H)).json()["items"][0]
        # Выдача из CRM — не оплата.
        assert (listed["plan_id"], listed["is_paid"], listed["payments_count"]) == (PRODUCT_WEEKLY, False, 0)

    async def test_reused_grant_id_with_other_parameters_returns_409(self, client: AsyncClient):
        user = await create_user(client)
        url = f"{P}/users/{user['id']}/subscription"
        await client.post(url, json={"product_id": PRODUCT_WEEKLY, "expires_in_days": 10, "grant_id": "g-x"}, headers=H)
        resp = await client.post(url, json={"product_id": PRODUCT_WEEKLY, "expires_in_days": 11, "grant_id": "g-x"}, headers=H)
        assert resp.status_code == 409

    async def test_unknown_product_returns_400(self, client: AsyncClient):
        user = await create_user(client)
        resp = await client.post(
            f"{P}/users/{user['id']}/subscription",
            json={"product_id": "nope", "expires_in_days": 10, "grant_id": "g-y"}, headers=H,
        )
        assert resp.status_code == 400


class TestProducts:
    async def test_created_product_grants_its_tokens_on_purchase(self, client: AsyncClient, db_session: AsyncSession):
        device_id = str(uuid.uuid4())
        await create_user(client, device_id)
        created = await client.post(
            P + "/products",
            json={"product_id": "com.imposter.monthly", "name": "Monthly", "purchase_kind": "subscription", "tokens": 400},
            headers=H,
        )
        assert created.status_code == 201, created.text

        result = await adapty_event(client, device_id, product_id="com.imposter.monthly")
        assert result["tokens_granted"] == 400
        assert await get_user_tokens(db_session, device_id) == 400

    async def test_patched_tokens_apply_to_next_purchase(self, client: AsyncClient):
        device_id = str(uuid.uuid4())
        await create_user(client, device_id)
        assert (await adapty_event(client, device_id, product_id=PRODUCT_WEEKLY))["tokens_granted"] == 100

        patched = await client.patch(f"{P}/products/{PRODUCT_WEEKLY}", json={"tokens": 250}, headers=H)
        assert patched.status_code == 200, patched.text
        assert (patched.json()["previous_tokens"], patched.json()["changed"]) == (100, True)
        renewed = await adapty_event(client, device_id, event_type="subscription_renewed", product_id=PRODUCT_WEEKLY)
        assert renewed["tokens_granted"] == 250

        listed = {i["product_id"]: i for i in (await client.get(P + "/products?scope=all", headers=H)).json()["items"]}
        assert listed[PRODUCT_WEEKLY]["tokens"] == 250 and listed[PRODUCT_YEARLY]["tokens"] == 1500
        again = await client.patch(f"{P}/products/{PRODUCT_WEEKLY}", json={"tokens": 250}, headers=H)
        assert again.json()["changed"] is False

    async def test_stale_version_returns_409(self, client: AsyncClient):
        await client.patch(f"{P}/products/{PRODUCT_WEEKLY}", json={"tokens": 5}, headers=H)
        resp = await client.patch(
            f"{P}/products/{PRODUCT_WEEKLY}",
            json={"tokens": 6, "if_updated_at": "2020-01-01T00:00:00Z"}, headers=H,
        )
        assert resp.status_code == 409

    async def test_rejected_writes(self, client: AsyncClient):
        body = {"product_id": "com.imposter.pack", "name": "Pack", "purchase_kind": "one_time", "tokens": 10}
        one_time = await client.post(P + "/products", json=body, headers=H)
        assert one_time.status_code == 400 and "subscription" in one_time.json()["detail"]
        duplicate = await client.post(
            P + "/products", json={**body, "product_id": PRODUCT_WEEKLY, "purchase_kind": "subscription"}, headers=H
        )
        assert duplicate.status_code == 400
        assert (await client.patch(f"{P}/products/{PRODUCT_WEEKLY}", json={"archived": True}, headers=H)).status_code == 400
        assert (await client.patch(f"{P}/products/{PRODUCT_WEEKLY}", json={"tokens": 10**9}, headers=H)).status_code == 400

    async def test_delete(self, client: AsyncClient):
        device_id = str(uuid.uuid4())
        await create_user(client, device_id)
        await client.post(
            P + "/products",
            json={"product_id": "com.imposter.tmp", "name": "Tmp", "purchase_kind": "subscription", "tokens": 7},
            headers=H,
        )
        assert (await client.delete(f"{P}/products/com.imposter.tmp", headers=H)).status_code == 204
        assert (await client.delete(f"{P}/products/com.imposter.tmp", headers=H)).status_code == 404
        # Продукт из .env удалить нельзя.
        assert (await client.delete(f"{P}/products/{PRODUCT_WEEKLY}", headers=H)).status_code == 400
        # Покупка удалённого продукта получает грант неизвестного продукта.
        assert (await adapty_event(client, device_id, product_id="com.imposter.tmp"))["tokens_granted"] == 50


class TestTariff:
    async def test_changed_tariff_is_charged_next(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        _, device_id = await create_premium_user(db_session, tokens=10)
        assert (await _generate(client, device_id, "one"))["tokens_remaining"] == 9

        patched = await client.patch(f"{P}/pricing/ai_theme", json={"tokens": 3}, headers=H)
        assert patched.status_code == 200 and patched.json()["previous_tokens"] == 1
        assert (await client.get(P + "/pricing", headers=H)).json()["items"][0]["tokens"] == 3
        assert (await _generate(client, device_id, "two"))["tokens_remaining"] == 6
        assert await get_user_tokens(db_session, device_id) == 6

        user_id = (await client.get(P + "/users", params={"search": device_id}, headers=H)).json()["items"][0]["id"]
        history = (await client.get(f"{P}/users/{user_id}/requests", headers=H)).json()["items"]
        assert sorted(item["tokens_spent"] for item in history) == [1, 3]

    async def test_tariff_above_balance_stops_charging(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        _, device_id = await create_premium_user(db_session, tokens=2)
        await client.patch(f"{P}/pricing/ai_theme", json={"tokens": 3}, headers=H)
        body = await _generate(client, device_id)
        assert body["fallback_reason"] == "insufficient_tokens" and fake_openai.models == []

    async def test_rejected_values(self, client: AsyncClient):
        assert (await client.patch(f"{P}/pricing/ai_theme", json={"tokens": 1.5}, headers=H)).status_code == 400
        assert (await client.patch(f"{P}/pricing/ai_theme", json={"tokens": -1}, headers=H)).status_code == 422
        stale = await client.patch(
            f"{P}/pricing/ai_theme", json={"tokens": 2, "if_updated_at": "2020-01-01T00:00:00Z"}, headers=H
        )
        assert stale.status_code == 409


class TestSettings:
    async def test_model_setting_reaches_openai(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        _, device_id = await create_premium_user(db_session, tokens=10)
        await _generate(client, device_id, "one")
        resp = await client.patch(f"{P}/settings/openai_model", json={"value": "gpt-4o-mini"}, headers=H)
        assert resp.status_code == 200, resp.text
        await _generate(client, device_id, "two")
        assert fake_openai.models == ["gpt-4.1-mini", "gpt-4o-mini"]
        assert (await client.get(P + "/pricing", headers=H)).json()["items"][0]["model"] == "gpt-4o-mini"

    async def test_daily_limit_is_enforced_and_published(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        _, device_id = await create_premium_user(db_session, tokens=10)
        resp = await client.patch(f"{P}/settings/ai_theme_premium_daily_limit", json={"value": "1"}, headers=H)
        assert resp.status_code == 200 and resp.json()["previous_value"] == "50"
        assert (await _generate(client, device_id, "one"))["fallback_used"] is False
        assert (await _generate(client, device_id, "two"))["fallback_reason"] == "rate_limit_exceeded"
        config = (await client.get("/v1/config", headers=api_headers())).json()
        assert config["features"]["ai_theme"]["premium_daily_limit"] == 1

    async def test_unknown_product_grant_setting(self, client: AsyncClient):
        device_id = str(uuid.uuid4())
        await create_user(client, device_id)
        await client.patch(f"{P}/settings/subscription_tokens_grant", json={"value": 77}, headers=H)
        assert (await adapty_event(client, device_id, product_id="not.in.catalog"))["tokens_granted"] == 77

    async def test_rejected_values(self, client: AsyncClient):
        for setting_id, value in (
            ("openai_model", "gpt-unknown"),
            ("ai_theme_premium_daily_limit", "0"),
            ("ai_theme_premium_daily_limit", "abc"),
            ("subscription_tokens_grant", True),
            ("no_such_setting", "1"),
        ):
            resp = await client.patch(f"{P}/settings/{setting_id}", json={"value": value}, headers=H)
            assert resp.status_code == 400, (setting_id, value)
        stale = await client.patch(
            f"{P}/settings/openai_model", json={"value": "gpt-4o", "if_updated_at": "2020-01-01T00:00:00Z"}, headers=H
        )
        assert stale.status_code == 409


class TestCredentials:
    async def test_openai_client_reads_effective_key(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        _, device_id = await create_premium_user(db_session, tokens=10)
        await _generate(client, device_id, "one")
        assert set(fake_openai.api_keys) == {"sk-test"}

        fake_openai.api_keys.clear()
        resp = await client.patch(f"{P}/credentials/openai.api_key", json={"value": "sk-from-crm"}, headers=H)
        assert resp.status_code == 200 and resp.json()["changed"] is True and "sk-from-crm" not in resp.text
        await _generate(client, device_id, "two")
        assert set(fake_openai.api_keys) == {"sk-from-crm"}

        # "" = выключено: апстрим не вызывается, значение .env не подставляется.
        fake_openai.api_keys.clear()
        await client.patch(f"{P}/credentials/openai.api_key", json={"value": ""}, headers=H)
        assert (await _generate(client, device_id, "three"))["fallback_reason"] == "ai_unavailable"
        assert fake_openai.api_keys == []

        await client.patch(f"{P}/credentials/openai.api_key", json={"value": None}, headers=H)
        await _generate(client, device_id, "four")
        assert set(fake_openai.api_keys) == {"sk-test"}

    async def test_value_is_stored_encrypted(self, client: AsyncClient, db_session: AsyncSession):
        from models import CrmCredential

        await client.patch(f"{P}/credentials/openai.api_key", json={"value": "sk-secret-value"}, headers=H)
        row = await db_session.get(CrmCredential, "openai.api_key")
        assert "sk-secret-value" not in row.value_enc and len(row.fingerprint) == 12

    async def test_lost_encryption_key_does_not_fall_back_to_env(
        self, client: AsyncClient, db_session: AsyncSession, fake_openai, monkeypatch
    ):
        from cryptography.fernet import Fernet

        _, device_id = await create_premium_user(db_session, tokens=10)
        await client.patch(f"{P}/credentials/openai.api_key", json={"value": "sk-from-crm"}, headers=H)
        monkeypatch.setattr(get_settings(), "credentials_encryption_key", Fernet.generate_key().decode())
        assert (await _generate(client, device_id))["fallback_reason"] == "ai_unavailable"
        assert fake_openai.api_keys == []

    async def test_without_encryption_key_is_read_only(self, client: AsyncClient, monkeypatch):
        monkeypatch.setattr(get_settings(), "credentials_encryption_key", "")
        features = (await client.get(P + "/capabilities", headers=H)).json()["features"]
        assert "credentials.read" in features and "credentials.write" not in features
        resp = await client.patch(f"{P}/credentials/openai.api_key", json={"value": "sk-x"}, headers=H)
        assert resp.status_code == 503
        assert (await client.get(P + "/credentials", headers=H)).json()["items"][0]["source"] == "env"

    async def test_rejected_values(self, client: AsyncClient):
        for value in ("has space", "x" * 4097):
            resp = await client.patch(f"{P}/credentials/openai.api_key", json={"value": value}, headers=H)
            assert resp.status_code == 400 and value not in resp.text
