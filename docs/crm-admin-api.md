# CRM Admin API (Broad CRM)

Контракт Broad CRM (сверен с коммитом CRM `5d0cf97b`; снимок схем — `tests/contract/crm_schemas`). Префикс `/v1/admin`, заголовок `X-Admin-Key` = `ADMIN_API_KEY` (constant-time; пустой секрет → 401 на всё). Ошибки — `{"detail": ...}`. Ручки скрыты из OpenAPI.

Легаси `POST /v1/admin/users/tokens` (`X-Admin-Api-Key`, тело `device_id` + `tokens_amount`) и `POST /v1/ai/generate-words` не изменены; `X-Admin-Api-Key` контрактные ручки не открывает.

## Домен

| Понятие контракта | В сервисе |
|---|---|
| пользователь | `users`: `id` (UUID), `external_id` = `device_id`, регистрация = `created_at` |
| кошелёк | `users.tokens` (целое). Ledger начислений/списаний нет → `credited_total`/`spent_total` = `null` |
| подписка | `is_premium` + `premium_expires_at` (`null` = бессрочно) |
| оплаты | события Adapty `subscription_started` / `subscription_renewed` из `processed_webhook_events` (вебхук `POST /v1/billing/adapty/webhook`, Bearer `ADAPTY_WEBHOOK_SECRET`). Сумма — `event_properties.price_local`+`currency`, иначе `price_usd`; у событий до миграции `0003` — `null`. Плюс платежи CloudPayments (`event_type` `cloudpayments_subscription` / `cloudpayments_one_time`, `event_id` `cp-txn:{payment_id}`): сумма и валюта самого платежа (RUB) в `price_local`/`currency`, `price_usd` пуст |
| запросы | `ai_topic_request_logs` (`POST /v1/ai/generate-theme`) |
| платный апстрим | только OpenAI: `chat.completions` и `moderations` |
| фото/видео | нет → `media_stats: null` |

## Ручки

| Путь | Поведение |
|---|---|
| `GET /users` | `registered_at DESC, id DESC`; `limit` ≤ 100, `offset`; `search` по `id`/`device_id` (UUID целиком или подстрока), `date_from`/`date_to` по регистрации (дата без времени в `date_to` включает день), `is_paid` |
| `GET /users/{id}` | `balance`, `subscription`, `revenue` (только когда все оплаты и все запросы пользователя измерены, иначе `null`), `media_stats: null` |
| `GET /users/{id}/payments` | оплаты Adapty и CloudPayments, `occurred_at DESC`; у CloudPayments `title` — код продукта, сумма в валюте платежа. Выдачи из CRM оплатами не считаются. Оплаты CloudPayments входят в `is_paid`/`payments_count`/`last_payment_at` (`last_payment_method: cloudpayments`), но не в USD-выручку и не в её полноту |
| `GET /users/{id}/requests` | `tokens_spent`, `provider_cost_usd` (у строк до `0003` — `null`), `refunded: false` (возвратов нет: токен списывается только при выдаче слова). HTTP-статус ручки всегда 200; `status: error` — fallback `ai_unavailable` |
| `GET /stats` | `users_total`, `paid_users`, `payments_sum_usd` (сумма известных `price_usd`) + `payments_sum_usd_complete` |
| `POST /users/{id}/tokens` | `{amount}`, не идемпотентно; уход в минус и `amount: 0` → 400 |
| `POST /users/{id}/subscription` | `{product_id, expires_in_days, grant_id}`: premium + дни (активная продлевается, бессрочная остаётся бессрочной) + токены продукта. Повтор `grant_id` → `applied: false`; тот же `grant_id` с другими параметрами → 409 |
| `GET /capabilities` | `products.read`, `products.write_tokens`, `products.create`, `products.delete`, `pricing.read`, `pricing.write_tokens`, `settings.write`, `requests.costs`, `credentials.read`; `credentials.write` — при заданном `CREDENTIALS_ENCRYPTION_KEY` |
| `GET /products` | SKU из `.env` (`SUBSCRIPTION_PRODUCT_WEEKLY`/`_YEARLY`) + продукты из CRM; `scope` состав не меняет |
| `POST /products` | только `purchase_kind: subscription` (`one_time` → 400: токены начисляются лишь на событиях подписки); дубликат → 400 |
| `PATCH /products/{id}` | только `tokens` (0…1 000 000); `archived`/`avatar_tokens`/`is_default` → 400; устаревший `if_updated_at` → 409 |
| `DELETE /products/{id}` | только созданный в CRM; SKU из `.env` → 400; неизвестный → 404 |
| `GET`/`PATCH /pricing` | один тариф `ai_theme`: целые токены за выдачу AI-слова |
| `GET`/`PATCH /settings` | `openai_model`, `ai_theme_premium_daily_limit` (он же публикуется в `/v1/config`), `subscription_tokens_grant`, `cloudpayments.app_id` («UUID CloudPayments», `string` ≤ 128, пустая строка = выключено) поверх `CLOUDPAYMENTS_APP_ID` |
| `GET /costs/daily` | `date_from`/`date_to` обязательны, UTC, включительно, ≤ 92 дней; `date ASC, provider ASC` |
| `GET`/`PATCH /credentials` | `openai.api_key`, `cloudpayments.api_token` («API KEY CloudPayments», поверх `CLOUDPAYMENTS_API_TOKEN`): `{value}` — строка (пустая = выключено), `null` — вернуться к `.env`. Без ключа шифрования запись → 503 |

Архива, аватар-токенов, продукта по умолчанию, промокодов и разовых покупок в сервисе нет — соответствующие фичи не объявляются.

## Применение правок

Продукты (`crm_products`), тариф и настройки (`crm_overrides`), секреты (`crm_credentials`, Fernet) читаются из БД на каждом запросе: правка действует на всех воркерах со следующего запроса, `effective_after_seconds: 0`. Грант токенов в вебхуке и ответ CRM берутся из одного каталога (`api/catalog.py`); покупка продукта вне каталога получает `subscription_tokens_grant`.

## Учёт расходов

Каждый вызов OpenAI пишется в `provider_usage` (провайдер, операция, модель, токены, USD) сразу после вызова, независимо от исхода запроса. Цены — одна таблица `OPENAI_PRICES_PER_MILLION_TOKENS` в `api/provider_costs.py`.

| Случай | Стоимость |
|---|---|
| `chat.completions`, ответ получен | по `usage` ответа (вход, кешированный вход, выход), тариф Standard |
| модель вне таблицы цен, не-Standard `service_tier`, ответ без `usage` | `null` |
| `chat.completions`, OpenAI отклонил вызов HTTP-ошибкой (4xx/5xx, включая 429) и ответ пришёл на каждую попытку SDK | `0`, токены `0` (решение владельца от 2026-12-11) |
| `chat.completions` без ответа (таймаут, обрыв соединения — хотя бы на одной попытке SDK, иная ошибка) | `null`: usage не получен |
| `moderations` | `0` (Moderation API бесплатен), в `tokens` не участвует |
| дни с вызовами до миграции `0003` | маркер `operation = historic` → `spend_usd`, `requests`, `tokens` = `null` |

Если хотя бы один вызов дня не измерен, `spend_usd` дня — `null` (неполная сумма не выдаётся за полную). День только с отклонёнными HTTP-ошибкой вызовами остаётся измеренным: `spend_usd = 0`. Нет строки за день — расхода не было.

## Переменные окружения

| Переменная | Назначение | Если не задана |
|---|---|---|
| `ADMIN_API_KEY` | секрет `X-Admin-Key` и легаси `X-Admin-Api-Key` | обязательна (как и раньше) |
| `CREDENTIALS_ENCRYPTION_KEY` | ключ Fernet для секретов из CRM; ротация — `новый,старый` | `credentials.write` не объявляется, запись → 503, действует `OPENAI_API_KEY` из `.env` |
