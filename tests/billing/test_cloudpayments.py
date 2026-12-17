"""CloudPayments через агрегатор BroadApps: checkout, вебхук, статус, отмена, CRM.

Агрегатор подменяется pytest-httpx; ASGI-клиент тестов (http://test) не перехватывается.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from crm_fixtures import crm_settings  # noqa: F401
from helpers import adapty_event, api_headers, create_user, crm_headers
from models import CloudPaymentsCheckout, ProcessedWebhookEvent, User

BASE = "https://pay.test/api/v1"
APP_ID = "0b6f1c2e-app"
TOKEN = "cp-token"
SUB_CODE = "week_499_nottrial"
PACK_CODE = "100_tokens_pack"
WEBHOOK = "/v1/billing/cloudpayments/webhook"
CHECKOUT = "/v1/billing/cloudpayments/checkout"


@pytest.fixture(autouse=True)
def cp_settings(crm_settings, monkeypatch):  # noqa: F811
    from routers.cloudpayments import webhook_limiter

    webhook_limiter.hits.clear()
    monkeypatch.setattr(crm_settings, "cloudpayments_api_base", BASE + "/")
    monkeypatch.setattr(crm_settings, "cloudpayments_app_id", APP_ID)
    monkeypatch.setattr(crm_settings, "cloudpayments_api_token", TOKEN)
    monkeypatch.setattr(crm_settings, "cloudpayments_paid_statuses", "succeeded")
    monkeypatch.setattr(crm_settings, "cloudpayments_payment_freshness_hours", 72)
    monkeypatch.setattr(crm_settings, "cloudpayments_webhook_rate_limit_per_ip", 120)
    monkeypatch.setattr(crm_settings, "cloudpayments_product_tokens", json.dumps({PACK_CODE: 100}))
    monkeypatch.setattr(crm_settings, "cloudpayments_subscription_tokens_grant", 100)
    return crm_settings


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def payment(
    payment_id: str = "pay-1",
    *,
    code: str = SUB_CODE,
    payment_type: str = "subscription",
    status: str = "succeeded",
    paid_at: datetime | None = None,
    amount: object = "499.00",
    currency: str | None = "RUB",
) -> dict:
    item: dict = {
        "payment_id": payment_id,
        "status": status,
        "paid_at": _iso(paid_at or datetime.now(timezone.utc) - timedelta(minutes=1)),
        "product": {"code": code, "payment_type": payment_type, "price_amount": "999.00", "price_currency": "USD"},
    }
    if amount is not None:
        item["amount"] = amount
    if currency is not None:
        item["currency"] = currency
    return item


def callback(account_id: str, *, status: str = "Completed", operation: str = "Payment", **extra) -> dict:
    return {"TransactionId": 123, "Status": status, "OperationType": operation, "AccountId": account_id, **extra}


def mock_payments(httpx_mock, user_id: str, items: list[dict], **kwargs) -> None:
    httpx_mock.add_response(method="GET", url=f"{BASE}/users/{user_id}/payments", json={"data": items}, **kwargs)


async def user_row(db_session, user_id: str) -> User:
    db_session.expire_all()
    return (await db_session.execute(select(User).where(User.id == uuid.UUID(user_id)))).scalar_one()


# --- checkout ---


async def test_checkout_creates_link_with_multipart_fields(client, db_session, httpx_mock):
    user = await create_user(client)
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE}/payments/link",
        json={"payment_id": "link-1", "payment_url": "https://pay.test/p/link-1", "status": "pending",
              "expires_at": "2030-01-01T00:00:00Z"},
    )
    resp = await client.post(
        CHECKOUT, headers=api_headers(user["device_id"]),
        json={"productId": SUB_CODE, "customerEmail": "u@example.com"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "paymentId": "link-1", "paymentUrl": "https://pay.test/p/link-1", "status": "pending",
        "expiresAt": "2030-01-01T00:00:00Z",
    }
    request = httpx_mock.get_request()
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["Content-Type"].startswith("multipart/form-data")
    body = request.content.decode()
    for name, value in (("app_id", APP_ID), ("product_id", SUB_CODE), ("user_id", user["id"]),
                        ("customer_email", "u@example.com")):
        assert f'name="{name}"\r\n\r\n{value}\r\n' in body
    row = await db_session.get(CloudPaymentsCheckout, "link-1")
    assert row is not None and str(row.user_id) == user["id"] and row.product_id == SUB_CODE


@pytest.mark.parametrize("field", ["cloudpayments_app_id", "cloudpayments_api_token"])
async def test_checkout_not_configured_is_503(client, cp_settings, monkeypatch, field):
    monkeypatch.setattr(cp_settings, field, "")
    user = await create_user(client)
    resp = await client.post(CHECKOUT, headers=api_headers(user["device_id"]), json={"productId": SUB_CODE})
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "cloudpayments_checkout_not_configured"


async def test_checkout_unknown_product_is_422(client):
    user = await create_user(client)
    resp = await client.post(CHECKOUT, headers=api_headers(user["device_id"]), json={"productId": "999_gems"})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "unknown_product"


async def test_checkout_accepts_catalog_and_mapped_products(client, httpx_mock):
    user = await create_user(client)
    httpx_mock.add_response(
        method="POST", url=f"{BASE}/payments/link",
        json={"payment_id": "x", "payment_url": "https://pay.test/p/x"}, is_reusable=True,
    )
    for code in ("com.imposter.weekly", PACK_CODE):
        resp = await client.post(CHECKOUT, headers=api_headers(user["device_id"]), json={"productId": code})
        assert resp.status_code == 200, resp.text


async def test_checkout_upstream_failure_is_502(client, httpx_mock):
    user = await create_user(client)
    httpx_mock.add_response(method="POST", url=f"{BASE}/payments/link", status_code=500)
    resp = await client.post(CHECKOUT, headers=api_headers(user["device_id"]), json={"productId": SUB_CODE})
    assert resp.status_code == 502


async def test_checkout_requires_api_key_and_known_user(client):
    resp = await client.post(CHECKOUT, headers={"X-Device-Id": str(uuid.uuid4())}, json={"productId": SUB_CODE})
    assert resp.status_code in (401, 422)
    resp = await client.post(CHECKOUT, headers=api_headers(str(uuid.uuid4())), json={"productId": SUB_CODE})
    assert resp.status_code == 404


# --- webhook ---


async def test_webhook_subscription_applied_then_duplicate(client, db_session, httpx_mock):
    user = await create_user(client)
    mock_payments(httpx_mock, user["id"], [payment()], is_reusable=True)
    before = datetime.now(timezone.utc)

    resp = await client.post(WEBHOOK, json=callback(user["id"]))
    assert resp.status_code == 200 and resp.json() == {"code": 0}
    row = await user_row(db_session, user["id"])
    assert row.tokens == 100 and row.is_premium is True
    expires = row.premium_expires_at.replace(tzinfo=timezone.utc) if row.premium_expires_at.tzinfo is None else row.premium_expires_at
    assert before + timedelta(days=7) - timedelta(minutes=1) <= expires <= datetime.now(timezone.utc) + timedelta(days=7)
    journal = await db_session.get(ProcessedWebhookEvent, "cp-txn:pay-1")
    assert journal.event_type == "cloudpayments_subscription" and journal.tokens_granted == 100
    # Собственные поля платежа важнее product.price_*.
    assert (float(journal.price_local), journal.currency, journal.price_usd) == (499.0, "RUB", None)
    assert httpx_mock.get_request().headers["Authorization"] == f"Bearer {TOKEN}"

    again = await client.post(WEBHOOK, json=callback(user["id"]))
    assert again.status_code == 200 and again.json() == {"code": 0}
    assert (await user_row(db_session, user["id"])).tokens == 100


async def test_webhook_one_time_pack_and_product_price_fallback(client, db_session, httpx_mock):
    user = await create_user(client)
    mock_payments(
        httpx_mock, user["id"],
        [payment("pay-pack", code=PACK_CODE, payment_type="one_time", amount=None, currency=None)],
    )
    resp = await client.post(WEBHOOK, json=callback(user["id"]))
    assert resp.json() == {"code": 0}
    row = await user_row(db_session, user["id"])
    assert row.tokens == 100 and row.is_premium is False
    journal = await db_session.get(ProcessedWebhookEvent, "cp-txn:pay-pack")
    assert journal.event_type == "cloudpayments_one_time"
    assert (float(journal.price_local), journal.currency) == (999.0, "USD")


async def test_webhook_catalog_product_uses_catalog_tokens(client, db_session, httpx_mock):
    user = await create_user(client)
    mock_payments(httpx_mock, user["id"], [payment("pay-y", code="com.imposter.yearly")])
    await client.post(WEBHOOK, json=callback(user["id"]))
    row = await user_row(db_session, user["id"])
    assert row.tokens == 1500 and row.is_premium is True


@pytest.mark.parametrize(
    "body",
    [
        {"Status": "Declined", "OperationType": "Payment"},
        {"Status": "Completed", "OperationType": "Refund"},
        {"Status": "Completed", "OperationType": "Payment", "AccountId": "not-a-uuid"},
    ],
)
async def test_webhook_ignored_without_outgoing_call(client, httpx_mock, body):
    user = await create_user(client)
    body.setdefault("AccountId", user["id"])
    resp = await client.post(WEBHOOK, json=body)
    assert resp.status_code == 200 and resp.json() == {"code": 0}
    assert httpx_mock.get_requests() == []


async def test_webhook_malformed_body_is_acknowledged(client, httpx_mock):
    resp = await client.post(WEBHOOK, content=b"not json", headers={"Content-Type": "application/json"})
    assert resp.status_code == 200 and resp.json() == {"code": 0}


async def test_webhook_unknown_user_is_200_without_call(client, httpx_mock):
    resp = await client.post(WEBHOOK, json=callback(str(uuid.uuid4())))
    assert resp.status_code == 200 and resp.json() == {"code": 0}
    assert httpx_mock.get_requests() == []


async def test_webhook_account_from_data_and_device_id(client, db_session, httpx_mock):
    user = await create_user(client)
    mock_payments(httpx_mock, user["id"], [])
    mock_payments(httpx_mock, user["device_id"], [payment("pay-dev")])
    body = {"Status": "Completed", "OperationType": "Payment", "Data": json.dumps({"user_id": user["device_id"]})}
    resp = await client.post(WEBHOOK, json=body)
    assert resp.json() == {"code": 0}
    assert (await user_row(db_session, user["id"])).tokens == 100


async def test_webhook_provider_down_is_500(client, db_session, httpx_mock):
    user = await create_user(client)
    httpx_mock.add_response(method="GET", url=f"{BASE}/users/{user['id']}/payments", status_code=503)
    resp = await client.post(WEBHOOK, json=callback(user["id"]))
    assert resp.status_code == 500
    httpx_mock.add_exception(httpx.ConnectError("down"), method="GET", url=f"{BASE}/users/{user['id']}/payments")
    resp = await client.post(WEBHOOK, json=callback(user["id"]))
    assert resp.status_code == 500
    assert (await user_row(db_session, user["id"])).tokens == 0


async def test_webhook_not_configured_is_500(client, cp_settings, monkeypatch, httpx_mock):
    monkeypatch.setattr(cp_settings, "cloudpayments_api_token", "")
    user = await create_user(client)
    resp = await client.post(WEBHOOK, json=callback(user["id"]))
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "cloudpayments_webhook_misconfigured"


async def test_webhook_skips_stale_unpaid_and_incomplete(client, db_session, httpx_mock):
    user = await create_user(client)
    old = datetime.now(timezone.utc) - timedelta(hours=73)
    incomplete = payment("pay-inc")
    del incomplete["product"]["payment_type"]
    mock_payments(
        httpx_mock, user["id"],
        [payment("pay-old", paid_at=old), payment("pay-pending", status="pending"), incomplete],
    )
    resp = await client.post(WEBHOOK, json=callback(user["id"]))
    assert resp.json() == {"code": 0}
    assert (await user_row(db_session, user["id"])).tokens == 0
    assert (await db_session.execute(select(ProcessedWebhookEvent))).scalars().all() == []


async def test_webhook_rate_limited_per_ip(client, cp_settings, monkeypatch):
    monkeypatch.setattr(cp_settings, "cloudpayments_webhook_rate_limit_per_ip", 2)
    for expected in (200, 200, 429):
        resp = await client.post(WEBHOOK, json={"Status": "Declined"})
        assert resp.status_code == expected


async def test_subscription_never_shortens_longer_entitlement(client, db_session, httpx_mock):
    user = await create_user(client)
    row = await user_row(db_session, user["id"])
    far = datetime.now(timezone.utc) + timedelta(days=300)
    row.is_premium, row.premium_expires_at = True, far
    await db_session.flush()
    mock_payments(httpx_mock, user["id"], [payment()])
    await client.post(WEBHOOK, json=callback(user["id"]))
    row = await user_row(db_session, user["id"])
    expires = row.premium_expires_at.replace(tzinfo=timezone.utc) if row.premium_expires_at.tzinfo is None else row.premium_expires_at
    assert abs((expires - far).total_seconds()) < 1 and row.tokens == 100


async def test_subscription_expired_entitlement_restarts_from_now(client, db_session, httpx_mock):
    user = await create_user(client)
    row = await user_row(db_session, user["id"])
    row.is_premium, row.premium_expires_at = True, datetime.now(timezone.utc) - timedelta(days=3)
    await db_session.flush()
    mock_payments(httpx_mock, user["id"], [payment(code="month_299")])
    await client.post(WEBHOOK, json=callback(user["id"]))
    row = await user_row(db_session, user["id"])
    expires = row.premium_expires_at.replace(tzinfo=timezone.utc) if row.premium_expires_at.tzinfo is None else row.premium_expires_at
    assert timedelta(days=29) < expires - datetime.now(timezone.utc) <= timedelta(days=30)


# --- status ---


async def test_status_pending_then_credited_on_poll(client, db_session, httpx_mock):
    user = await create_user(client)
    headers = api_headers(user["device_id"])
    httpx_mock.add_response(
        method="POST", url=f"{BASE}/payments/link",
        json={"payment_id": "link-9", "payment_url": "https://pay.test/p/link-9"},
    )
    assert (await client.post(CHECKOUT, headers=headers, json={"productId": SUB_CODE})).status_code == 200

    mock_payments(httpx_mock, user["id"], [])
    resp = await client.get("/v1/billing/cloudpayments/payments/link-9", headers=headers)
    assert resp.json() == {"paymentId": "link-9", "status": "pending", "productId": SUB_CODE,
                           "kind": None, "creditsGranted": None}

    # Агрегатор отдаёт платёж под своим id: опрос связывает ссылку с ним и начисляет.
    mock_payments(httpx_mock, user["id"], [payment("prov-9")])
    resp = await client.get("/v1/billing/cloudpayments/payments/link-9", headers=headers)
    assert resp.json() == {"paymentId": "link-9", "status": "credited", "productId": SUB_CODE,
                           "kind": "subscription", "creditsGranted": 100}
    assert (await user_row(db_session, user["id"])).tokens == 100
    assert (await db_session.get(CloudPaymentsCheckout, "link-9")).provider_payment_id == "prov-9"

    # Третий опрос — из журнала, без агрегатора.
    calls = len(httpx_mock.get_requests())
    resp = await client.get("/v1/billing/cloudpayments/payments/link-9", headers=headers)
    assert resp.json()["status"] == "credited" and len(httpx_mock.get_requests()) == calls


async def test_status_of_webhook_credited_payment_and_foreign_payment(client, httpx_mock):
    owner, other = await create_user(client), await create_user(client)
    mock_payments(httpx_mock, owner["id"], [payment("pay-5", code=PACK_CODE, payment_type="one_time")])
    await client.post(WEBHOOK, json=callback(owner["id"]))
    resp = await client.get("/v1/billing/cloudpayments/payments/pay-5", headers=api_headers(owner["device_id"]))
    assert resp.json() == {"paymentId": "pay-5", "status": "credited", "productId": PACK_CODE,
                           "kind": "tokens", "creditsGranted": 100}
    resp = await client.get("/v1/billing/cloudpayments/payments/pay-5", headers=api_headers(other["device_id"]))
    assert resp.status_code == 404


async def test_status_unknown_payment_and_failed(client, httpx_mock):
    user = await create_user(client)
    headers = api_headers(user["device_id"])
    mock_payments(httpx_mock, user["id"], [payment("pay-f", status="failed")], is_reusable=True)
    assert (await client.get("/v1/billing/cloudpayments/payments/nope", headers=headers)).status_code == 404
    resp = await client.get("/v1/billing/cloudpayments/payments/pay-f", headers=headers)
    assert resp.json()["status"] == "failed"


# --- cancel ---


async def test_cancel_active_subscription(client, httpx_mock):
    user = await create_user(client)
    httpx_mock.add_response(
        method="GET", url=f"{BASE}/users/{user['id']}/subscriptions",
        json={"data": [{"subscription_id": "s-old", "status": "canceled"},
                       {"subscription_id": "s-1", "status": "active"}]},
    )
    httpx_mock.add_response(
        method="POST", url=f"{BASE}/subscriptions/s-1/cancel",
        json={"status": "canceled", "canceled_at": "2026-12-17T10:00:00Z", "already_canceled": False},
    )
    resp = await client.post("/v1/billing/cloudpayments/cancel", headers=api_headers(user["device_id"]))
    assert resp.status_code == 200
    assert resp.json() == {"canceled": True, "status": "canceled", "canceledAt": "2026-12-17T10:00:00Z",
                           "alreadyCanceled": False, "willRenew": False}


async def test_cancel_without_active_subscription(client, httpx_mock):
    user = await create_user(client)
    httpx_mock.add_response(method="GET", url=f"{BASE}/users/{user['id']}/subscriptions", json={"data": []})
    resp = await client.post("/v1/billing/cloudpayments/cancel", headers=api_headers(user["device_id"]))
    assert resp.json()["canceled"] is False and resp.json()["willRenew"] is False


# --- CRM ---


async def test_crm_setting_and_credential_overlay_drive_checkout(client, cp_settings, monkeypatch, httpx_mock):
    monkeypatch.setattr(cp_settings, "cloudpayments_app_id", "")
    monkeypatch.setattr(cp_settings, "cloudpayments_api_token", "")
    user = await create_user(client)
    headers = api_headers(user["device_id"])
    assert (await client.post(CHECKOUT, headers=headers, json={"productId": SUB_CODE})).status_code == 503

    settings = (await client.get("/v1/admin/settings", headers=crm_headers())).json()["items"]
    app_id = next(item for item in settings if item["setting_id"] == "cloudpayments.app_id")
    assert (app_id["type"], app_id["label"], app_id["group"], app_id["value"]) == (
        "string", "UUID CloudPayments", "CloudPayments", "",
    )
    assert app_id["constraints"] == {"max_length": 128}
    creds = (await client.get("/v1/admin/credentials", headers=crm_headers())).json()["items"]
    token = next(item for item in creds if item["credential_id"] == "cloudpayments.api_token")
    assert (token["label"], token["group"], token["configured"]) == ("API KEY CloudPayments", "CloudPayments", False)

    resp = await client.patch("/v1/admin/settings/cloudpayments.app_id", headers=crm_headers(), json={"value": "crm-app"})
    assert resp.status_code == 200 and resp.json()["value"] == "crm-app"
    too_long = await client.patch("/v1/admin/settings/cloudpayments.app_id", headers=crm_headers(), json={"value": "x" * 129})
    assert too_long.status_code == 400
    resp = await client.patch("/v1/admin/credentials/cloudpayments.api_token", headers=crm_headers(), json={"value": "crm-token"})
    assert resp.status_code == 200 and resp.json()["source"] == "overlay" and "crm-token" not in resp.text

    httpx_mock.add_response(method="POST", url=f"{BASE}/payments/link", json={"payment_id": "l", "payment_url": "https://p"})
    assert (await client.post(CHECKOUT, headers=headers, json={"productId": SUB_CODE})).status_code == 200
    request = httpx_mock.get_request()
    assert request.headers["Authorization"] == "Bearer crm-token"
    assert 'name="app_id"\r\n\r\ncrm-app\r\n' in request.content.decode()

    # Пустой оверлей выключает канал поверх .env.
    monkeypatch.setattr(cp_settings, "cloudpayments_api_token", TOKEN)
    await client.patch("/v1/admin/credentials/cloudpayments.api_token", headers=crm_headers(), json={"value": ""})
    assert (await client.post(CHECKOUT, headers=headers, json={"productId": SUB_CODE})).status_code == 503

    caps = (await client.get("/v1/admin/capabilities", headers=crm_headers())).json()["features"]
    assert {"credentials.read", "credentials.write", "settings.write"} <= set(caps)


async def test_crm_lists_card_payments_with_rub(client, httpx_mock):
    user = await create_user(client)
    mock_payments(httpx_mock, user["id"], [payment("pay-crm", amount=1490, currency="rub")])
    await client.post(WEBHOOK, json=callback(user["id"]))

    page = (await client.get(f"/v1/admin/users/{user['id']}/payments", headers=crm_headers())).json()
    assert page["total"] == 1
    item = page["items"][0]
    assert (item["title"], item["amount"], item["currency"], item["status"]) == (SUB_CODE, 1490.0, "RUB", "success")
    assert "CloudPayments" in item["description"] and item["occurred_at"]

    listed = (await client.get("/v1/admin/users", headers=crm_headers(), params={"is_paid": "true"})).json()
    row = next(entry for entry in listed["items"] if entry["id"] == user["id"])
    assert (row["is_paid"], row["payments_count"], row["subscription_active"], row["plan_id"]) == (True, 1, True, SUB_CODE)

    detail = (await client.get(f"/v1/admin/users/{user['id']}", headers=crm_headers())).json()
    assert detail["subscription"]["last_payment_method"] == "cloudpayments"
    assert detail["subscription"]["last_payment_at"] is not None
    # RUB в USD-выручку не входит и не делает её «неизмеренной».
    assert detail["revenue"] is not None and detail["revenue"]["income_usd"] == 0

    stats = (await client.get("/v1/admin/stats", headers=crm_headers())).json()
    assert stats["paid_users"] >= 1 and stats["payments_sum_usd_complete"] is True


async def test_crm_mixed_adapty_and_card_payments(client, httpx_mock):
    user = await create_user(client)
    await adapty_event(client, user["device_id"], product_id="com.imposter.weekly", price_usd=4.99)
    mock_payments(httpx_mock, user["id"], [payment("pay-mix", code=PACK_CODE, payment_type="one_time")])
    await client.post(WEBHOOK, json=callback(user["id"]))

    detail = (await client.get(f"/v1/admin/users/{user['id']}", headers=crm_headers())).json()
    assert detail["revenue"]["income_usd"] == pytest.approx(4.99)
    # План — подписка Adapty, а не пакет токенов.
    assert detail["subscription"]["plan_id"] == "com.imposter.weekly"
    page = (await client.get(f"/v1/admin/users/{user['id']}/payments", headers=crm_headers())).json()
    assert page["total"] == 2
    assert {(item["currency"], item["amount"]) for item in page["items"]} == {("USD", 4.99), ("RUB", 499.0)}
