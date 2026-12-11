"""Фикстуры CRM Admin API: секрет вебхука, ключ шифрования, поддельный клиент OpenAI."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import openai
import pytest
from cryptography.fernet import Fernet

from config import get_settings
from helpers import WEBHOOK_SECRET

PRODUCT_WEEKLY = "com.imposter.weekly"
PRODUCT_YEARLY = "com.imposter.yearly"
WORDS = [{"civilian_word": f"Word{i}", "impostor_word": None, "difficulty": "easy"} for i in range(5)]


@pytest.fixture(autouse=True)
def crm_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "adapty_webhook_secret", WEBHOOK_SECRET)
    monkeypatch.setattr(settings, "subscription_product_weekly", PRODUCT_WEEKLY)
    monkeypatch.setattr(settings, "subscription_product_yearly", PRODUCT_YEARLY)
    monkeypatch.setattr(settings, "credentials_encryption_key", Fernet.generate_key().decode())
    # Значения не должны зависеть от локального .env разработчика.
    monkeypatch.setattr(settings, "subscription_tokens_weekly", 100)
    monkeypatch.setattr(settings, "subscription_tokens_yearly", 1500)
    monkeypatch.setattr(settings, "subscription_tokens_grant", 50)
    monkeypatch.setattr(settings, "ai_theme_token_cost", 1)
    monkeypatch.setattr(settings, "openai_model", "gpt-4.1-mini")
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    return settings


@pytest.fixture
def fake_openai():
    """Подменяет AsyncOpenAI: запоминает ключ и модель, отдаёт ответ с usage."""
    seen = SimpleNamespace(api_keys=[], models=[], fail_chat=None, moderations=0)

    class FakeOpenAI:
        def __init__(self, *, api_key, http_client=None):
            seen.api_keys.append(api_key)
            self.hooks = getattr(http_client, "event_hooks", {"request": [], "response": []})
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat))
            self.moderations = SimpleNamespace(create=self._moderate)

        async def _chat(self, *, model, **kwargs):
            seen.models.append(model)
            # Как настоящий httpx: попытка отправлена; HTTP-ответ есть только у APIStatusError.
            for hook in self.hooks["request"]:
                await hook(None)
            if seen.fail_chat is None or isinstance(seen.fail_chat, openai.APIStatusError):
                for hook in self.hooks["response"]:
                    await hook(None)
            if seen.fail_chat is not None:
                raise seen.fail_chat
            return SimpleNamespace(
                model=f"{model}-2025-04-14",
                service_tier="default",
                usage=SimpleNamespace(
                    prompt_tokens=100,
                    completion_tokens=50,
                    total_tokens=150,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=20),
                ),
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(WORDS)))],
            )

        async def _moderate(self, *, input):
            seen.moderations += 1
            return SimpleNamespace(results=[SimpleNamespace(flagged=False)])

    with patch("routers.ai.AsyncOpenAI", FakeOpenAI):
        yield seen
