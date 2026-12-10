"""Vendored snapshot of Broad CRM definitions — do not edit by hand.

Source: BroadApps-official/broad-crm @ 5d0cf97b
  backend/app/schemas/backend_economics.py

Definitions are copied verbatim; only those the CRM applies to a backend's responses (or sends to
it) are kept. When the contract moves, re-copy them from the new commit and update the pin here
and in ``docs/broad-crm-compatibility.md``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class BackendPromoCode(BaseModel):
    id: uuid.UUID
    name: str
    code_mask: str
    subscription_days: int
    credits: int
    redeem_until: datetime
    created_at: datetime
    revoked_at: datetime | None = None
    status: str
    activation_count: int


class BackendPromoCodesResponse(BaseModel):
    items: list[BackendPromoCode]
    total: int
    limit: int
    offset: int
    supported: bool = True
    default_credits: int = 0
    resource_label: str = "кредитов"
    custom_credits_supported: bool = False
    credits_max: int | None = None


class CreateBackendPromoCodeRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    subscription_days: int = Field(ge=1, le=3650)
    redeem_until: datetime
    credits: int | None = Field(default=None, ge=0, strict=True)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name is required")
        return value

    @field_validator("redeem_until")
    @classmethod
    def require_utc_datetime(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("redeem_until must include a timezone")
        return value.astimezone(UTC)


class BackendPromoCodeCreateResponse(BackendPromoCode):
    code: str | None = None
    idempotent_replay: bool = False


class BackendPromoCodeRevokeResponse(BackendPromoCode):
    revoked: bool


class BackendEconomicsLimits(BaseModel):
    """Границы клиентской валидации формы — ЗАМОРОЖЕН СОСТАВ КЛЮЧЕЙ (ADR-072 §7.2).

    ⚠️ Заморожены **только имена ключей и типы**; сами границы — **runtime-данные
    каждого бэка** (у разных бэков разные, меняются без изменения контракта). CRM их
    **не хардкодит**: отсутствующий ключ ⇒ `null` ⇒ клиентская проверка по нему не
    выполняется (полагаемся на 400 бэка). **Незнакомый ключ игнорируется** —
    forward-compatibility, это не contract mismatch и не 502.
    """

    model_config = ConfigDict(extra="ignore")

    product_tokens_max: int | None = None
    product_avatar_tokens_max: int | None = None
    tariff_tokens_max: float | None = None
    tariff_decimal_places: int | None = None
    promo_credits_max: int | None = Field(default=None, ge=0)


class BackendEconomicsCapabilities(BaseModel):
    """Ответ `GET {P}/capabilities` бэка (конверт списка, ADR-072 §7).

    `features` — единственный источник признака записи (`products.write_tokens` /
    `pricing.write_tokens`): наличие поля `tokens` признаком НЕ является, бэк вправе
    отдавать токены read-only. Список значений не сужается до `Literal` намеренно —
    незнакомая фича не должна ломать разбор ответа.

    ⛔ **Строгость схемы оправдана только там, где значение реально используется**
    (ADR-072 §7.2): поле `capabilities` без потребителя в CRM объявляется
    ОПЦИОНАЛЬНЫМ. `contract_version` и `cache_effective_after_seconds` CRM не
    показывает (задержку оператор видит из `effective_after_seconds` ответа `PATCH`),
    поэтому их обязательность превращала бы безобидное умолчание конформного бэка в
    `schema_mismatch` ⇒ `capabilities: null` ⇒ молча read-only страницу при любом
    праве. `limits` тоже nullable: «`limits` отсутствует целиком ⇒ клиентской
    валидации границ нет вовсе, форма остаётся работоспособной» (ADR-072 §7.2,
    04-api.md#backend-economics) — при обязательном поле это состояние было бы
    недостижимо и вырождалось бы в тот же молчаливый read-only.
    """

    contract_version: int | None = None
    features: list[str]
    limits: BackendEconomicsLimits | None = None
    cache_effective_after_seconds: int | None = None


class BackendEconomicsProduct(BaseModel):
    """Строка каталога продуктов. Поля v1.1 nullable — см. асимметрию в докстроке модуля.

    `tokens: null` = «бэк не отдал поле» ⇒ строка read-only (править нечего);
    `grantable: null` = «не отдано», а НЕ «не выдаётся»; `updated_at: null` = «ни разу
    не менялось» ⇒ `if_updated_at` в PATCH не отправляется.

    `archived` (contract v1.2, ADR-073 §1) — продукт скрыт с ВИТРИНЫ; на начисление и
    выдачу не влияет. `null`/отсутствует = **у бэка нет самого понятия архива** ⇒ все
    продукты считаются активными; это штатное состояние, а НЕ `schema_mismatch`.
    ⚠️ Здесь СОЗНАТЕЛЬНОЕ отличие от правила «`null` ≠ `false`» для `refunded`
    (ADR-072 §1.1): там неизвестность нельзя выдавать за отрицательное значение, потому
    что она видима оператору как факт о деньгах; здесь единственное осмысленное
    поведение витрины — показать всё.

    `price`/`period` остаются в схеме, хотя UI их колонки не рендерит (ADR-073 §2):
    контракт универсален, другой подключаемый бэк вправе их заполнять, а удаление поля
    было бы ломающим изменением ради нулевого выигрыша. Не удалять.
    """

    product_id: str
    name: str
    price: str | None = None
    period: str | None = None
    # `purchase_kind` (contract v1.4, ADR-109 §4): `subscription` | `one_time`. Поле
    # ОПЦИОНАЛЬНО — бэк уровня v1–v1.2 его не отдаёт (критерий обязательности в
    # докстроке модуля). Тип — `str`, а НЕ `Literal`: строгость на запросе и
    # толерантность на ответе здесь не непоследовательность, а правило (ADR-109 §4).
    # Незнакомое значение обязано дойти до клиента КАК ЕСТЬ: схлопнуть его в `null`
    # значит соврать о факте (`—` в этой таблице означает «бэк не отдал поле»), а
    # уронить список в 502 из-за подписи — отказать в функции ради косметики.
    purchase_kind: str | None = None
    tokens: int | None = None
    avatar_tokens: int | None = None
    grantable: bool | None = None
    archived: bool | None = None
    # `is_default` (contract v1.7, ADR-179): маркер «Покупка по умолчанию»; `null`/нет
    # поля — у бэка нет понятия признака (как у `archived`), а не `schema_mismatch`.
    is_default: bool | None = None
    updated_at: datetime | None = None


class BackendProductUpdateResponse(BackendEconomicsProduct):
    """Ответ PATCH продукта: элемент + дельта + окно применения у бэка.

    ⚠️ **Все три поля ОПЦИОНАЛЬНЫ** (ADR-073 §8) — схема, разбирающая ответ ПОСЛЕ
    необратимого side-effect, не должна быть строже модели данных (прецедент —
    ADR-057 §5: `200` без `smtp_message_id` перестал давать `502` после уже
    состоявшейся отправки). При archived-only правке контрагенту естественно опустить
    `previous_tokens` — токены не менялись; строгая схема превращала бы это в `502`
    поверх уже переключённого признака. У отсутствия каждого есть определённое
    безобидное поведение: нет `previous_tokens` ⇒ тост без дельты; нет `changed` ⇒
    трактуется как «изменилось» (сообщить о состоявшемся действии безопаснее, чем
    умолчать); нет `effective_after_seconds` ⇒ предложение о задержке опускается.

    ⚠️ Толерантность CRM **не снимает** обязанности контрагента присылать все три:
    это страховка от расхождения прочтений, а не разрешение опускать.
    """

    previous_tokens: int | None = None
    changed: bool | None = None
    effective_after_seconds: int | None = None


class BackendProductCreateResponse(BackendEconomicsProduct):
    """Ответ POST продукта (`201`): элемент каталога + окно применения у бэка.

    `effective_after_seconds` **опционально** — правило по ФОРМЕ ВЫЗОВА (ADR-109 §8):
    любой вызов, изменяющий состояние на стороне бэка, обязан иметь толерантную схему
    ответа. Для `POST` side-effect — **созданная строка каталога**, и 502 поверх неё
    означал бы «продукт создан, на экране красная ошибка, аудита нет», после чего
    оператор нажмёт «Добавить» второй раз (а `POST`, в отличие от `PATCH`, не
    идемпотентен).
    """

    effective_after_seconds: int | None = None


_TARIFF_TYPED_FIELDS: frozenset[str]


class BackendEconomicsTariff(BaseModel):
    """Строка тарифов списания. `tariff_id`/`kind`/`tokens` ОБЯЗАТЕЛЬНЫ (ADR-109 §1.1).

    `tariff_id` — **opaque для CRM**: только ключ пути PATCH, интерпретировать его CRM
    не вправе. `kind` даёт разбивку «чат/фото/видео» без знания внутренних имён типов
    конкретного бэка; ключом остаётся `tariff_id`, потому что типов может быть больше.

    ⚠️ **`kind` — `str`, а НЕ `Literal`** (ADR-109 §7.1, §9): перечень
    `chat|photo|video|other` **открыт вверх**. Незнакомое значение — не contract
    mismatch: строка обязана дойти до клиента (в блочном виде — в блок «Другое») с
    **сырым** значением. Молча потерять её или подменить словом «Другое» — оба дефекта,
    потому что это денежная величина на экране, которым ею и управляют. Обязательность
    поля («значение обязано быть») и закрытость перечня («значение обязано быть из
    списка») — разные требования, и второго в контракте нет.

    Четыре поля v1.4 (`provider`/`model`/`unit`/`options`) — **опциональны**, см.
    докстроку модуля: сделать их обязательными значило бы уронить 502 каждый
    работающий сегодня бэк уровня v1.1/v1.2.
    """

    tariff_id: str
    kind: str
    name: str | None = None
    # Провайдер и модель — типизированная ОПОРА (ADR-109 §5): по ним страница строит
    # колонки, о которых владелец говорит поимённо. В открытую карту они не
    # растворяются, иначе колонка «Модель» перестаёт существовать как понятие.
    provider: str | None = None
    model: str | None = None
    # `unit` — за что списываются `tokens` (`generation`/`second`/`message`/иное).
    # Перечень открыт вверх тем же правилом, что `kind` и `purchase_kind`: скрыть
    # единицу денежного списания хуже, чем показать незнакомое слово.
    unit: str | None = None
    # Открытая карта прочих измерений (`{"quality": "premium", "resolution": "1080p"}`).
    # Перечень измерений открыт ПО УСЛОВИЮ ЗАДАЧИ, поэтому фиксированный набор полей
    # заморозил бы сегодняшний список (ADR-109 §5).
    options: dict[str, Any] | None = None
    tokens: float
    updated_at: datetime | None = None

    @field_validator("options", mode="before")
    @classmethod
    def _normalize_options(cls, value: Any) -> Any:
        """Отбрасывает ключи, которые CRM обязана игнорировать (ADR-109 §5 пп. 1–2).

        Два правила, оба — про подпись, а не про деньги, поэтому оба **деградируют**, а
        не дают 502 (денежная величина здесь одна — `tokens`, и она осталась
        обязательной):

        1. **ключ, совпадающий с именем типизированного поля** элемента, игнорируется —
           у факта один дом;
        2. **не-скалярное значение** (объект/массив) ⇒ ключ игнорируется у этого
           элемента (ячейка `—`), список не падает.

        ⚠️ **Множество имён выводится ИЗ САМОЙ МОДЕЛИ, а не переписано списком.** ADR-109
        §5 п.1 формулирует правило **по форме** («имя типизированного поля элемента»), и
        восемь имён в скобках — иллюстрация состава на дату решения, а не граница
        правила. Скопированный в код перечень был бы ровно тем «правилом по перечню»,
        которое ADR отвергает: следующее типизированное поле элемента (девятое) в него
        не попало бы, и одноимённый ключ карты молча завёл бы факту второй дом.
        Побочное следствие вывода из модели — в множество входит и сам **`options`**:
        он типизированное поле элемента, то есть подпадает под форму правила буквально.

        ⚠️ **Порядок оставшихся ключей сохраняется как пришёл** — его задаёт СЕРВЕР, и
        CRM не пересортировывает (ADR-109 §5 п.3, прецедент `days` в ADR-088):
        значения измерений открыты, и любой порядок, придуманный CRM, был бы
        бессмысленным для половины бэков.

        `options` не-объектом (массив/скаляр вместо карты) нормализуется в `null` по
        основанию того же п.2 — «это подпись, а не денежная величина»: уронить весь
        список тарифов из-за формы необязательного поля значит отказать в функции
        ради косметики.
        """
        if value is None:
            return None
        if not isinstance(value, dict):
            return None
        return {
            key: item
            for key, item in value.items()
            if key not in _TARIFF_TYPED_FIELDS
            and (item is None or isinstance(item, str | int | float | bool))
        }


_TARIFF_TYPED_FIELDS = frozenset(BackendEconomicsTariff.model_fields)


class BackendTariffUpdateResponse(BackendEconomicsTariff):
    """Ответ PATCH тарифа: элемент + дельта + окно применения у бэка.

    Три поля опциональны СИММЕТРИЧНО ответу продукта (ADR-073 §8): расхождение схем
    двух PATCH'ей одного контракта было бы источником следующего сюрприза.
    """

    previous_tokens: float | None = None
    changed: bool | None = None
    effective_after_seconds: int | None = None


class BackendSettingOption(BaseModel):
    """Допустимое значение настройки типа `enum`/`multi_enum` (пара «значение · подпись»).

    Подпись даёт БЭК — своей у CRM нет и быть не может: перечень настроек различается
    между бэками и меняется без релиза CRM.
    """

    value: Any = Field(...)
    label: str


class BackendSettingConstraints(BaseModel):
    """Границы клиентской проверки — ЗАМОРОЖЕНЫ ИМЕНА КЛЮЧЕЙ И ТИПЫ, но НЕ значения.

    Правило обработки — **то же, что у `limits`** (ADR-072 §7.2), и здесь оно не
    дублируется по существу, а применяется: отсутствующий ключ ⇒ проверка по нему не
    выполняется; `constraints` нет целиком ⇒ клиентских проверок границ нет вовсе, и
    **форма остаётся работоспособной**; незнакомый ключ **игнорируется**
    (forward-compatibility, не contract mismatch и не 502).

    Сами числа — runtime-данные каждого бэка: CRM их не хардкодит, тесты не ассертят.
    """

    model_config = ConfigDict(extra="ignore")

    max_length: int | None = None
    min_items: int | None = None
    max_items: int | None = None


class BackendSetting(BaseModel):
    """Самоописываемый элемент `GET {P}/settings` (ADR-110 §2).

    **Обязательны** `setting_id`, `type`, `label`, `value` — их отсутствие есть contract
    mismatch ⇒ 502: у такого элемента нет ни имени, ни адреса записи, его нельзя ни
    показать, ни исправить.

    ⚠️ **Контраст, который обязан быть назван** (ADR-110 §3): **незнакомый `type`** —
    НЕ contract mismatch, а **деградация строки** (UI рисует её read-only с пометкой
    «тип не поддерживается этой версией CRM»). Элемент с незнакомым типом полностью
    пригоден для показа, поэтому ни скрывать его, ни ронять список в 502 нельзя:
    первое утаило бы от оператора существующую настройку инстанса, второе отказало бы
    в семнадцати работающих настройках из-за одной нерисуемой. Перепутать эти два
    случая в реализации — сделать либо страницу хрупкой, либо контракт бессмысленным.

    **`value` схема НЕ типизирует** (`Any`, но обязательное — может быть `null`):
    типизацию выполняет UI по полю `type`. Статическая типизация значения потребовала
    бы заморозить перечень типов, то есть отменить самоописываемость поверхности.

    `setting_id` — **opaque для CRM**: ключ пути `PATCH`, интерпретировать его CRM не
    вправе. Перечень настроек, их подписи, группы и допустимые значения — **данные
    бэка**: CRM их не знает и не хардкодит.
    """

    setting_id: str
    type: str
    label: str
    value: Any = Field(...)
    group: str | None = None
    description: str | None = None
    # `options` отсутствует ИЛИ пуст ⇒ строка read-only с пометкой «список значений не
    # объявлен» (ADR-110 §3). Различать «нет ключа» и «ключ с нулём элементов» нечем и
    # незачем — оператору в обоих случаях не из чего выбирать; выпадающий список из
    # пустого набора обещал бы операцию, которую невозможно выполнить.
    options: list[BackendSettingOption] | None = None
    constraints: BackendSettingConstraints | None = None
    # `true` ⇒ контрол правки не рендерится ни при каком праве.
    readonly: bool | None = None
    # `null` ⇒ «ни разу не менялось» ⇒ `if_updated_at` в PATCH не отправляется.
    updated_at: datetime | None = None


class BackendSettingUpdateResponse(BackendSetting):
    """Ответ PATCH настройки: элемент + прежнее значение + факт изменения + окно.

    Три поля **опциональны** — то же правило по форме вызова, что у обоих `PATCH`
    экономики и у `POST` продукта (ADR-110 §2 инвариант 9, ADR-109 §8): 2xx с неполным,
    не-JSON или не-объектным телом не даёт 502, а аудит пишется ДО интерпретации тела.

    **`previous_value` введён сразу — и это осознанное отличие от `avatar_tokens`**
    (ADR-110 §2): ADR-072 §8 отказался добавлять `previous_avatar_tokens` в уже
    ЗАМОРОЖЕННЫЙ контракт и заплатил за это долгом TD-080 (дельта из клиентского
    снимка — честная, но неавторитетная). Здесь контракт вводится с нуля, платить тем
    же долгом второй раз незачем.

    ⚠️ `previous_value` типизирован как `Any` с умолчанием `None`, поэтому «поле не
    пришло» и «прежним значением был `null`» по самому значению неразличимы. Различает
    их вызывающий — по `model_fields_set` (аудит: `n/a` против `null`).
    """

    previous_value: Any = None
    changed: bool | None = None
    effective_after_seconds: int | None = None


def _reject_explicit_null_is_default(fields_set: set[str], value: bool | None) -> None:
    """`is_default: null` в теле → 400 (ADR-179 §2); отсутствие поля — штатно."""
    if "is_default" in fields_set and value is None:
        raise ValueError("is_default не может быть null")


class CreateBackendProductRequest(BaseModel):
    """Тело POST продукта (contract v1.4, ADR-109 §2).

    ⚠️ **Строгость на ЗАПРОСЕ и толерантность на ОТВЕТЕ — правило, а не
    непоследовательность** (ADR-109 §4): `purchase_kind` здесь — `Literal` из ровно
    двух значений (запрос порождает сама CRM, и посылать в бэк непредусмотренное
    значение незачем), а в ответе то же поле типизировано как `str` и незнакомое
    значение печатается как есть.

    **`product_id` вводит ОПЕРАТОР, и это обязательное поле** (ADR-109 §2.1): он —
    ключ связи с платёжным провайдером (App Store Connect / Adapty / CloudPayments).
    Начисление происходит, когда вебхук приносит идентификатор купленного продукта;
    идентификатор, **придуманный** CRM или бэком, не совпадёт с заведённым в сторе, и
    продукт **никогда не получит ни одной покупки**.

    ⚠️ **CRM не проверяет и не может проверить, заведён ли `product_id` в сторе.**
    Собственная валидация ограничена «непустое, ≤ 128 символов, без пробельных
    символов»: формат идентификаторов у сторов разный (`com.x.y`,
    `100_Tokens_9.99`), и любая догадка сверх этого молча заблокировала бы легитимный
    ввод. Всё остальное решает бэк (`400`/`422` → `backend_admin_bad_request`).

    Верхних границ у токенов здесь НЕТ намеренно — они runtime-данные бэка (`limits`),
    и константа в коде CRM молча блокировала бы легитимную правку. `price`/`period`
    формой не собираются: достоверного прайса у сервиса нет (ADR-073 §2).
    """

    product_id: str = Field(..., min_length=1, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    purchase_kind: Literal["subscription", "one_time"]
    tokens: int = Field(..., ge=0)
    avatar_tokens: int | None = Field(default=None, ge=0)
    is_default: bool | None = None

    @model_validator(mode="after")
    def _reject_null_is_default(self) -> CreateBackendProductRequest:
        _reject_explicit_null_is_default(self.model_fields_set, self.is_default)
        return self

    @field_validator("product_id")
    @classmethod
    def _reject_whitespace(cls, value: str) -> str:
        """Идентификатор стора не содержит пробельных символов — это единственная
        проверка формата, которую CRM вправе делать (ADR-109 §2.1)."""
        if any(char.isspace() for char in value):
            raise ValueError("Идентификатор продукта не должен содержать пробелов")
        return value


class UpdateBackendProductRequest(BaseModel):
    """Тело PATCH продукта: хотя бы одно значимое поле, иначе 400 validation_error.

    Значимых полей ЧЕТЫРЕ: `tokens`, `avatar_tokens`, `archived` (contract v1.2,
    ADR-073 §1) и `is_default` (contract v1.7, ADR-179 §2). `if_updated_at` значимым
    не считается — это защита от «двух операторов», а не изменяемая величина.

    `archived`/`is_default` — булевы, поэтому `False` обязано доходить до бэка: отбор
    значимых полей идёт по `is not None`, а не по истинности.
    """

    tokens: int | None = Field(default=None, ge=0)
    avatar_tokens: int | None = Field(default=None, ge=0)
    archived: bool | None = None
    is_default: bool | None = None
    if_updated_at: datetime | None = None

    @model_validator(mode="after")
    def _require_meaningful_field(self) -> UpdateBackendProductRequest:
        _reject_explicit_null_is_default(self.model_fields_set, self.is_default)
        if (
            self.tokens is None
            and self.avatar_tokens is None
            and self.archived is None
            and self.is_default is None
        ):
            raise ValueError("Укажите tokens, avatar_tokens, archived и/или is_default")
        return self


class UpdateBackendTariffRequest(BaseModel):
    """Тело PATCH тарифа списания. `tokens` — number (не обязательно целое)."""

    tokens: float = Field(..., ge=0)
    if_updated_at: datetime | None = None


class UpdateBackendSettingRequest(BaseModel):
    """Тело PATCH настройки инстанса (contract v1.5, ADR-110 §5).

    **Значение валидирует БЭК** — это требование БЕЗОПАСНОСТИ, а не удобства: настройка,
    безопасная при одном провайдере, при другом ломает инстанс, и знает об этом только
    сам сервис (CRM не видит ни его конфигурации, ни состояния его ключей). Кнопка,
    применяющая значение мгновенно и без серверной проверки, делает такой инцидент
    **дешевле в исполнении**, а не реже.

    Поэтому `value` здесь — `Any` (обязательное, но допускающее `null`): типы задаёт
    самоописываемый ответ `GET {P}/settings`, и заморозить их в схеме запроса значило
    бы отменить самоописываемость. Клиентские проверки (соответствие объявленному
    `type`, границы `constraints`) выполняются там, где известен сам элемент, — в UI;
    отказ бэка приходит как `400`/`422` ⇒ `backend_admin_bad_request` с транзитом
    текста.
    """

    value: Any = Field(...)
    if_updated_at: datetime | None = None


class CredentialBindingRef(BaseModel):
    """ИИ-ключ CRM, стоящий в привязке (без значения)."""

    id: uuid.UUID
    name: str


class CredentialBindingOut(BaseModel):
    """Привязка креденшла в CRM (`backend_credential_bindings`)."""

    kind: Literal["ai_key", "disabled", "generated", "manual"]
    # ИИ-ключ; у `disabled` / `generated` / `manual` — `null`.
    ref: CredentialBindingRef | None
    status: Literal["pending", "applied", "failed"]
    error: str | None


class BackendCredentialItem(BaseModel):
    """Строка секции «Креденшлы»: восемь полей — транзитом из `GET {P}/credentials`.

    Значения креденшла нет ни в одном поле — только метаданные и отпечаток инстанса.
    """

    credential_id: str
    label: str
    group: str | None
    description: str | None
    configured: bool
    source: str
    fingerprint: str | None
    updated_at: datetime | None
    binding: CredentialBindingOut | None
    drift: bool
    # `false` — `credential_id` вне таблицы ADR-151 §9.2: строка без контрола.
    supported: bool
