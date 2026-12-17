import json
from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    api_key: str
    admin_api_key: str

    openai_api_key: str
    openai_model: str = "gpt-4.1-mini"

    postgres_host: str = "db"
    postgres_port: int = 5432
    postgres_db: str = "imposter_ai"
    postgres_user: str = "imposter"
    postgres_password: str = "changeme"

    jwt_private_key_path: str = "./keys/private.pem"
    jwt_public_key_path: str = "./keys/public.pem"
    jwt_algorithm: str = "RS256"
    jwt_expire_days: int = 365

    redis_host: str = "redis"
    redis_port: int = 6379

    adapty_webhook_secret: str = ""

    # === Subscription tiers (Adapty webhook token economy, ADR-002) ===
    # SKU маппинг vendor_product_id → грант токенов. product_id по умолчанию пустые
    # (должны быть заданы в проде), гранты имеют разумные дефолты.
    subscription_product_weekly: str = ""
    subscription_product_yearly: str = ""
    subscription_tokens_weekly: int = 100
    subscription_tokens_yearly: int = 1500
    subscription_tokens_grant: int = 50

    # === AI token spend (ADR-003) ===
    # Стоимость одной фактической выдачи AI-слова в POST /ai/generate-theme.
    ai_theme_token_cost: int = 1

    # Ключ(и) Fernet для секретов, записанных из CRM (/v1/admin/credentials).
    # Пусто → запись секретов из CRM недоступна, читается значение .env.
    credentials_encryption_key: str = ""

    # === CloudPayments через агрегатор BroadApps (как в Chat Bot) ===
    # app id и токен — значения .env под настройкой CRM `cloudpayments.app_id` и креденшлом
    # `cloudpayments.api_token`; пустое любое из двух выключает оплату картой.
    cloudpayments_api_base: str = "https://pay.broadapps.dev/api/v1"
    cloudpayments_app_id: str = ""
    cloudpayments_api_token: str = ""
    # Статусы платежа агрегатора, означающие «оплачено» (через запятую).
    cloudpayments_paid_statuses: str = "succeeded"
    # Подтверждённый платёж старше окна не начисляется (без архива при первом колбэке).
    cloudpayments_payment_freshness_hours: int = 72
    cloudpayments_webhook_rate_limit_per_ip: int = 120
    # JSON: код продукта агрегатора → токены, для кодов вне каталога продуктов.
    cloudpayments_product_tokens: str = "{}"
    # Токены подписки, чей код нет ни в каталоге, ни в карте выше.
    cloudpayments_subscription_tokens_grant: int = 100

    debug: bool = False
    log_level: str = "INFO"

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def sync_database_url(self) -> str:
        return (
            f"postgresql+psycopg2://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    def cloudpayments_paid_status_set(self) -> frozenset[str]:
        """Статусы «оплачено»; пусто → ``succeeded``."""
        statuses = {item.strip().lower() for item in self.cloudpayments_paid_statuses.split(",") if item.strip()}
        return frozenset(statuses or {"succeeded"})

    def cloudpayments_product_token_map(self) -> dict[str, int]:
        """Валидные записи ``CLOUDPAYMENTS_PRODUCT_TOKENS`` (ключи в нижнем регистре); битый JSON — пусто."""
        try:
            parsed = json.loads(self.cloudpayments_product_tokens or "{}")
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {
            code.strip().lower(): tokens
            for code, tokens in parsed.items()
            if isinstance(code, str) and code.strip() and type(tokens) is int and tokens > 0
        }

    class Config:
        env_file = ".env"


@lru_cache
def get_settings() -> Settings:
    return Settings()
