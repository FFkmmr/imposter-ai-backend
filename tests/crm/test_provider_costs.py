"""
tests/crm — учёт расходов на OpenAI и GET /v1/admin/costs/daily.

Covers:
  - цена вызова по usage (обычные/кешированные входные, выходные токены), снапшот → алиас
  - неизвестная модель, нестандартный service_tier, вызов без ответа → «не измерено» (null)
  - вызов, отклонённый HTTP-ошибкой (4xx/5xx) на каждой попытке SDK → измеренный 0
  - каждый вызов апстрима сохраняется: chat + модерация, в т.ч. при провале генерации
  - дневной агрегат: null не схлопывается в 0, исторический маркер, порядок, период
"""
import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import openai
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from crm_fixtures import crm_settings, fake_openai  # noqa: F401
from helpers import admin_headers, api_headers, create_premium_user, crm_headers
from models import ProviderUsage
from provider_costs import (
    OPENAI_PRICES_PER_MILLION_TOKENS,
    HttpAttempts,
    openai_chat_call,
    openai_chat_failed_call,
    openai_cost_usd,
)

P = "/v1/admin"
H = crm_headers()
TODAY = datetime.now(timezone.utc).date()


def _response(model: str, *, prompt=100, completion=50, cached=20, tier="default"):
    return SimpleNamespace(
        model=model,
        service_tier=tier,
        usage=SimpleNamespace(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
        ),
    )


async def _daily(client: AsyncClient, start: date = TODAY, end: date = TODAY, **params) -> dict:
    resp = await client.get(
        P + "/costs/daily", params={"date_from": start.isoformat(), "date_to": end.isoformat(), **params}, headers=H
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _usage(db: AsyncSession) -> list[ProviderUsage]:
    return list((await db.execute(select(ProviderUsage))).scalars())


class TestPrices:
    def test_price_table_is_the_published_one(self):
        # https://developers.openai.com/api/docs/pricing, Standard, USD за 1M токенов.
        assert {
            model: (str(p.input_usd), str(p.cached_input_usd), str(p.output_usd))
            for model, p in OPENAI_PRICES_PER_MILLION_TOKENS.items()
        } == {
            "gpt-4.1": ("2.00", "0.50", "8.00"),
            "gpt-4.1-mini": ("0.40", "0.10", "1.60"),
            "gpt-4o": ("2.50", "1.25", "10.00"),
            "gpt-4o-mini": ("0.15", "0.075", "0.60"),
        }

    def test_cost_splits_cached_input(self):
        cost = openai_cost_usd("gpt-4.1-mini", input_tokens=100, cached_input_tokens=20, output_tokens=50)
        assert cost == Decimal("0.00011400")  # (80*0.40 + 20*0.10 + 50*1.60) / 1e6

    def test_snapshot_resolves_to_alias(self):
        call = openai_chat_call("gpt-4o-mini", _response("gpt-4o-mini-2024-07-18", cached=0))
        assert call.cost_usd == Decimal("0.00004500") and call.total_tokens == 150

    def test_unknown_model_is_unmeasured(self):
        call = openai_chat_call("gpt-future", _response("gpt-future"))
        assert call.cost_usd is None and call.total_tokens == 150

    def test_non_standard_tier_is_unmeasured(self):
        assert openai_chat_call("gpt-4o", _response("gpt-4o", tier="flex")).cost_usd is None

    def test_response_without_usage_is_unmeasured(self):
        call = openai_chat_call("gpt-4o", SimpleNamespace(model="gpt-4o", usage=None))
        assert call.cost_usd is None and call.total_tokens is None


CHAT_URL = "https://api.openai.com/v1/chat/completions"


def _status_error(status: int) -> openai.APIStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", CHAT_URL))
    return openai.APIStatusError("rejected", response=response, body=None)


async def _sdk_chat_failure(max_retries: int) -> tuple[BaseException, HttpAttempts]:
    """Настоящий AsyncOpenAI с теми же hooks, что в routers.ai; ответы — из httpx_mock."""
    attempts = HttpAttempts()
    client = openai.AsyncOpenAI(
        api_key="sk-test",
        max_retries=max_retries,
        http_client=openai.DefaultAsyncHttpxClient(
            event_hooks={"request": [attempts.on_request], "response": [attempts.on_response]}
        ),
    )
    with pytest.raises(Exception) as failure:
        await client.chat.completions.create(model="gpt-4.1-mini", messages=[{"role": "user", "content": "x"}])
    return failure.value, attempts


class TestRejectedCalls:
    @pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
    async def test_http_error_response_is_a_measured_zero(self, httpx_mock, status):
        httpx_mock.add_response(url=CHAT_URL, status_code=status, json={"error": {"message": "no"}})
        error, attempts = await _sdk_chat_failure(max_retries=0)
        assert isinstance(error, openai.APIStatusError) and (attempts.sent, attempts.answered) == (1, 1)
        call = openai_chat_failed_call("gpt-4.1-mini", error, attempts)
        assert call.cost_usd == Decimal("0") and call.cost_usd is not None
        assert (call.status, call.total_tokens) == ("error", 0)

    async def test_rejected_on_every_sdk_retry_is_a_measured_zero(self, httpx_mock):
        for _ in range(3):
            httpx_mock.add_response(url=CHAT_URL, status_code=429, headers={"retry-after-ms": "1"}, json={})
        error, attempts = await _sdk_chat_failure(max_retries=2)
        assert (attempts.sent, attempts.answered) == (3, 3)
        assert openai_chat_failed_call("gpt-4.1-mini", error, attempts).cost_usd == 0

    async def test_timeout_is_unmeasured(self, httpx_mock):
        httpx_mock.add_exception(httpx.ReadTimeout("slow"), url=CHAT_URL)
        error, attempts = await _sdk_chat_failure(max_retries=0)
        assert isinstance(error, openai.APITimeoutError)
        call = openai_chat_failed_call("gpt-4.1-mini", error, attempts)
        assert call.cost_usd is None and call.total_tokens is None

    async def test_rejection_after_an_unanswered_retry_is_unmeasured(self, httpx_mock):
        httpx_mock.add_exception(httpx.ReadTimeout("slow"), url=CHAT_URL)
        httpx_mock.add_response(url=CHAT_URL, status_code=500, headers={"retry-after-ms": "1"}, json={})
        error, attempts = await _sdk_chat_failure(max_retries=1)
        assert isinstance(error, openai.APIStatusError) and (attempts.sent, attempts.answered) == (2, 1)
        assert openai_chat_failed_call("gpt-4.1-mini", error, attempts).cost_usd is None

    def test_without_attempt_counts_or_a_status_error_stays_unmeasured(self):
        assert openai_chat_failed_call("gpt-4.1-mini", _status_error(429)).cost_usd is None
        assert openai_chat_failed_call("gpt-4.1-mini", asyncio.TimeoutError(), HttpAttempts(1, 0)).cost_usd is None
        assert openai_chat_failed_call("gpt-4.1-mini").cost_usd is None

    async def test_day_of_only_rejected_calls_stays_measured(
        self, client: AsyncClient, db_session: AsyncSession, fake_openai
    ):
        _, device_id = await create_premium_user(db_session, tokens=5)
        for topic, status in (("one", 429), ("two", 500)):
            fake_openai.fail_chat = _status_error(status)
            resp = await client.post("/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": topic})
            assert resp.json()["fallback_reason"] == "ai_unavailable"

        rows = await _usage(db_session)
        assert rows and all(row.status == "error" and row.cost_usd == 0 for row in rows)
        day = (await _daily(client))["items"][0]
        assert (day["spend_usd"], day["requests"], day["tokens"]) == (0.0, len(rows), 0.0)

        user_id = (await client.get(P + "/users", params={"search": device_id}, headers=H)).json()["items"][0]["id"]
        history = (await client.get(f"{P}/users/{user_id}/requests", headers=H)).json()["items"]
        assert {(item["status"], item["provider_cost_usd"]) for item in history} == {("error", 0.0)}

    async def test_timeout_next_to_a_rejected_call_leaves_the_day_unmeasured(
        self, client: AsyncClient, db_session: AsyncSession, fake_openai
    ):
        _, device_id = await create_premium_user(db_session, tokens=5)
        fake_openai.fail_chat = _status_error(429)
        await client.post("/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": "one"})
        fake_openai.fail_chat = asyncio.TimeoutError()
        await client.post("/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": "two"})
        assert sorted(row.cost_usd is None for row in await _usage(db_session)) == [False, True]
        assert (await _daily(client))["items"][0]["spend_usd"] is None


class TestRecording:
    async def test_generation_persists_every_call(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        user, device_id = await create_premium_user(db_session, tokens=5)
        resp = await client.post("/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": "space"})
        assert resp.json()["fallback_used"] is False

        rows = await _usage(db_session)
        chat = [row for row in rows if row.operation == "chat.completions"]
        moderation = [row for row in rows if row.operation == "moderations"]
        assert len(chat) == 1 and len(moderation) == 5 == fake_openai.moderations
        assert (chat[0].provider, chat[0].model, chat[0].status) == ("openai", "gpt-4.1-mini-2025-04-14", "ok")
        assert (chat[0].input_tokens, chat[0].cached_input_tokens, chat[0].output_tokens) == (100, 20, 50)
        assert chat[0].cost_usd == Decimal("0.00011400") and chat[0].user_id == user.id
        assert all(row.cost_usd == 0 and row.total_tokens is None and not row.token_metered for row in moderation)
        assert len({row.request_log_id for row in rows}) == 1

        day = (await _daily(client))["items"]
        assert day == [{"date": TODAY.isoformat(), "provider": "openai", "spend_usd": 0.000114, "requests": 6, "tokens": 150.0}]

    async def test_pool_cache_hit_costs_nothing(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        for _ in range(2):
            _, device_id = await create_premium_user(db_session, tokens=5)
            resp = await client.post("/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": "space"})
            assert resp.json()["fallback_used"] is False
        assert fake_openai.models == ["gpt-4.1-mini"]
        assert (await _daily(client))["items"][0]["requests"] == 6

    async def test_failed_generation_leaves_day_unmeasured(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        _, device_id = await create_premium_user(db_session, tokens=5)
        await client.post("/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": "one"})
        fake_openai.fail_chat = asyncio.TimeoutError()
        resp = await client.post("/v1/ai/generate-theme", headers=api_headers(device_id), json={"topic": "two"})
        assert resp.json()["fallback_reason"] == "ai_unavailable"

        failed = [row for row in await _usage(db_session) if row.status == "error"]
        assert len(failed) == 1 and failed[0].cost_usd is None and failed[0].total_tokens is None
        # Сумма дня измерена частично → null, а не заниженное число; счётчик вызовов точен.
        day = (await _daily(client))["items"][0]
        assert (day["spend_usd"], day["requests"], day["tokens"]) == (None, 7, None)

        user_id = (await client.get(P + "/users", params={"search": device_id}, headers=H)).json()["items"][0]["id"]
        history = (await client.get(f"{P}/users/{user_id}/requests", headers=H)).json()["items"]
        assert {(item["status"], item["provider_cost_usd"], item["tokens_spent"]) for item in history} == {
            ("ok", 0.000114, 1), ("error", None, 0),
        }

    async def test_admin_generate_words_is_costed(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        resp = await client.post(
            "/v1/ai/generate-words", headers=admin_headers(), json={"topic": "space", "count": 10}
        )
        assert resp.status_code == 200, resp.text
        rows = await _usage(db_session)
        # 5 слов < 10 → вторая генерация: оба вызова chat учтены.
        assert sum(row.operation == "chat.completions" for row in rows) == 2
        assert all(row.user_id is None for row in rows)
        assert (await _daily(client))["items"][0]["spend_usd"] == 0.000228

    async def test_admin_generate_words_failure_is_recorded(self, client: AsyncClient, db_session: AsyncSession, fake_openai):
        fake_openai.fail_chat = RuntimeError("down")
        resp = await client.post(
            "/v1/ai/generate-words", headers=admin_headers(), json={"topic": "space", "count": 10}
        )
        assert resp.status_code == 503
        rows = await _usage(db_session)
        assert [(row.status, row.cost_usd) for row in rows] == [("error", None)]


class TestDailyCosts:
    async def _add(self, db: AsyncSession, day: date, **fields) -> None:
        defaults = dict(provider="openai", operation="chat.completions", total_tokens=10, cost_usd=Decimal("0.5"))
        db.add(ProviderUsage(id=uuid.uuid4(), usage_date=day, **{**defaults, **fields}))
        await db.flush()

    async def test_no_rows_is_measured_zero(self, client: AsyncClient):
        assert await _daily(client, date(2030, 1, 1), date(2030, 1, 5)) == {"total": 0, "items": []}

    async def test_order_inclusive_period_and_pagination(self, client: AsyncClient, db_session: AsyncSession):
        first, last = date(2030, 2, 1), date(2030, 2, 3)
        await self._add(db_session, last)
        await self._add(db_session, first, provider="zeta")
        await self._add(db_session, first)
        await self._add(db_session, first)
        await self._add(db_session, date(2030, 2, 4))
        await self._add(db_session, date(2030, 1, 31))

        page = await _daily(client, first, last)
        assert page["total"] == 3
        assert [(i["date"], i["provider"]) for i in page["items"]] == [
            ("2030-02-01", "openai"), ("2030-02-01", "zeta"), ("2030-02-03", "openai"),
        ]
        assert page["items"][0] == {
            "date": "2030-02-01", "provider": "openai", "spend_usd": 1.0, "requests": 2, "tokens": 20.0,
        }
        tail = await _daily(client, first, last, limit=1, offset=2)
        assert tail["total"] == 3 and [i["date"] for i in tail["items"]] == ["2030-02-03"]

    async def test_historic_marker_makes_day_unmeasured(self, client: AsyncClient, db_session: AsyncSession):
        day = date(2030, 3, 1)
        await self._add(db_session, day)
        await self._add(db_session, day, operation="historic", status="unknown", total_tokens=None, cost_usd=None)
        item = (await _daily(client, day, day))["items"][0]
        assert (item["spend_usd"], item["requests"], item["tokens"]) == (None, None, None)

    async def test_measured_zero_stays_zero(self, client: AsyncClient, db_session: AsyncSession):
        day = date(2030, 4, 1)
        await self._add(
            db_session, day, operation="moderations", token_metered=False, total_tokens=None, cost_usd=Decimal("0")
        )
        item = (await _daily(client, day, day))["items"][0]
        assert (item["spend_usd"], item["requests"], item["tokens"]) == (0.0, 1, 0.0)

    async def test_period_validation(self, client: AsyncClient):
        for params in (
            {},
            {"date_from": "2030-01-01"},
            {"date_from": "2030-01-02", "date_to": "2030-01-01"},
            {"date_from": "2030-01-01T00:00:00", "date_to": "2030-01-02"},
            {"date_from": "2030-01-01", "date_to": (date(2030, 1, 1) + timedelta(days=92)).isoformat()},
        ):
            resp = await client.get(P + "/costs/daily", params=params, headers=H)
            assert resp.status_code == 400 and isinstance(resp.json()["detail"], str), params
        ok = await client.get(
            P + "/costs/daily",
            params={"date_from": "2030-01-01", "date_to": (date(2030, 1, 1) + timedelta(days=91)).isoformat()},
            headers=H,
        )
        assert ok.status_code == 200
