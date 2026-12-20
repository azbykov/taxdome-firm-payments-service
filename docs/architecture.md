# Архитектура сервиса пакетных платежей

> Опирается на [`Spec.md`](Spec.md) (требования), [`clarification.md`](clarification.md) (решения и открытые вопросы) и [`test-cases.md`](test-cases.md). Отложенное — [`backlog.md`](backlog.md).
> Статус: синхронизировано 2026-12-19 после решений A‑1…A‑9 и R‑1…R‑3 ([`plan.md`](plan.md)). ✅ — подтверждено Alex. Открытых архитектурных вопросов нет.

---

## 1. Стек ✅

| Слой | Выбор | Зачем |
|---|---|---|
| Язык | Python 3 (актуальная стабильная версия, фиксируется в `pyproject.toml`) | Разрешён заданием (стр. 2) |
| HTTP‑фреймворк | FastAPI, **синхронные** обработчики (`def`) ✅ | Распространённый; FastAPI выполняет `def`‑обработчики в пуле потоков |
| ASGI‑сервер | Uvicorn | Стандартный сервер для FastAPI |
| Валидация | Pydantic v2 (идёт с FastAPI), `extra="forbid"`, строгие типы | Схема запроса; лишние поля и `amount` числом → 422 |
| Доступ к БД | **SQLAlchemy Core** ✅: `MetaData`, `Table`, выражения `select` / `insert` / `update`; **без ORM** | Явный SQL, явная транзакция, `with_for_update()` |
| Драйвер | **psycopg 3** ✅ (`postgresql+psycopg://`) | Основной драйвер PostgreSQL для SQLAlchemy 2; SQLSTATE в исключениях |
| Транзакция | **одна `engine.begin()` на пакет** ✅ | COMMIT при выходе из блока, ROLLBACK при исключении |
| СУБД | PostgreSQL ✅ | Задание: «PostgreSQL, MySQL or a similar relational database» (стр. 2) |
| Миграции | Alembic (поверх того же `MetaData`) | Схема и ограничения; сид из PDF (стр. 4) |
| Тесты | pytest, FastAPI `TestClient` / httpx | Юнит, интеграционные с реальной PostgreSQL, конкурентные |
| Окружение | ✅ Docker Compose — **предпосылка основного сценария**: postgres, migrate, app ×2, nginx (Q‑ENV‑2/3) | Показать «multiple load-balanced instances» (стр. 2) |

Точные версии библиотек фиксируются lock‑файлом на этапе реализации.

Почему синхронно: проще транзакции и обработка ошибок, код легко ревьюить. Масштабирование — инстансами; узкое место — блокировки строк в БД, а не пул потоков.

---

## 2. Схема развёртывания

```
             клиент / тесты
                   │  HTTP
                   ▼
            ┌─────────────┐
            │    nginx    │  round-robin
            └──────┬──────┘
          ┌────────┴────────┐
          ▼                 ▼
   ┌────────────┐    ┌────────────┐
   │  app #1    │    │  app #2    │   FastAPI + Uvicorn, без состояния
   │ pool 10+5  │    │ pool 10+5  │   Engine SQLAlchemy Core
   └─────┬──────┘    └─────┬──────┘
         └────────┬────────┘
                  ▼
           ┌─────────────┐
           │ PostgreSQL  │  единственный источник истины,
           └─────────────┘  блокировки строк firms
```

- Инстансы не хранят состояния и не координируются между собой: вся синхронизация — в PostgreSQL (NFR‑1).
- Сервис `migrate` (одноразовый контейнер) прогоняет `alembic upgrade head` и сид до старта приложений.
- ✅ (T23) Healthcheck `app1`/`app2` в compose — `GET /health/ready` (каждые 2 с, unhealthy после 3 неудач). Docker не перезапускает unhealthy‑контейнер; статус задаёт порядок старта nginx и `make up --wait`. Бесплатный nginx не умеет активные проверки и выбирает инстанс без учёта статуса: при недоступной БД оба инстанса unhealthy и отвечают на POST 503 `service_unavailable`. Подробности — §11.1.
- Лимит тела проверяет **приложение** (§5). В nginx `client_max_body_size` ставится с запасом (например, 2m), чтобы ответ 413 всегда приходил от приложения в едином формате.

---

## 3. Структура проекта

```
.
├── app/
│   ├── main.py            # создание FastAPI, роутеры, обработчики ошибок, лог запросов
│   ├── api.py             # эндпоинт POST /bulk_payments
│   ├── health.py          # GET /health/live, GET /health/ready (T23, §11.1)
│   ├── request_log.py     # одна JSON-строка на запрос (§12)
│   ├── body.py            # проверка Content-Type, чтение тела с лимитом 1 МиБ, json.loads
│   ├── idempotency.py     # разбор Idempotency-Key, отпечаток пакета (BL-1)
│   ├── schemas.py         # Pydantic-модель запроса
│   ├── money.py           # amount → центы (fullmatch, ASCII [0-9]), лимиты INTEGER
│   ├── service.py         # проведение пакета: явная транзакция, ключ идемпотентности, блокировки, повторы
│   ├── db.py              # Engine, пул, таймауты, классификация ошибок psycopg
│   ├── tables.py          # MetaData + Table("firms"), Table("payments"), Table("idempotency_keys")
│   ├── errors.py          # доменные исключения → HTTP-коды и коды причин
│   └── config.py          # настройки из переменных окружения
├── migrations/            # Alembic: схема + ограничения + индексы
├── scripts/               # seed.sql (три фирмы из PDF), reset.sql, apply_sql.py, init-test-db.sql
├── tests/
│   ├── unit/              # money, валидация, агрегация, классификация ошибок, настройки
│   ├── integration/       # эндпоинт + реальная PostgreSQL, инъекции сбоев, health
│   ├── concurrency/       # параллельные транзакции на двух движках («два инстанса»)
│   └── compose/           # через nginx на поднятой системе (make test-compose)
├── examples/sample_request.json + sample.sh
├── docker-compose.yml, Dockerfile, nginx.conf
├── Makefile               # up, down, clean, logs, seed, reset, sample, install, db-up, test, test-compose
├── .github/workflows/ci.yml
├── pyproject.toml
├── docs/
└── README.md
```

---

## 4. HTTP‑контракт ✅

| Ситуация | Ответ | Тело |
|---|---|---|
| Успех | **201** | **пустое** |
| Повтор: тот же `Idempotency-Key`, тот же пакет, первый зафиксирован | **201** + `Idempotent-Replayed: true` | **пустое** |
| Тот же `Idempotency-Key`, другой пакет | **409** | ошибка `idempotency_key_reused` |
| `Idempotency-Key` есть, но неверный | **400** | ошибка `invalid_idempotency_key` |
| Нет `Content-Type`, тип не `application/json` или charset не utf‑8 | **415** | ошибка `unsupported_media_type` |
| Прочитано больше 1 МиБ (по фактическим байтам, до разбора JSON) | **413** | ошибка `payload_too_large` |
| Тело не разбирается как JSON | **400** | ошибка `invalid_json` |
| Невалидный пакет (структура, лишние поля, типы, `amount`, пустой или > 1000 платежей, `description`, UUID, платёж себе, переполнение) | **422** | ошибка с кодом причины |
| Отклонённый пакет (неизвестная фирма, переполнение баланса получателя) | **422** | `unknown_firm` / `amount_out_of_range` |
| Отклонённый пакет (нехватка средств) | **422** | ошибка `insufficient_funds` |
| `lock_timeout` (в том числе ожидание ключа, занятого параллельным запросом); исчерпаны 4 попытки при deadlock; БД недоступна и пакет точно не зафиксирован; `statement_timeout`; нет свободного соединения пула за `DB_POOL_TIMEOUT_MS` | **503** | ошибка `service_unavailable` |
| Неизвестный исход COMMIT | **500** | ошибка `commit_outcome_unknown`; без автоматического повтора |
| Прочая ошибка до COMMIT | 500 | ошибка `internal_error` |

Маршрут `POST /bulk_payments`; служебные `GET /health/live` и `GET /health/ready` — §11.1. Тело ошибки: `{"error":{"code":"…","message":"…"}}`, для ошибок полей — `details` с путями (`payments[1].amount`); балансы не раскрываются. `Retry-After` в первой версии не отдаётся. Все пункты контракта закрыты ([`clarification.md`](clarification.md)). Заголовок `Idempotency-Key` необязательный; без него контракт прежний ([`idempotency.md`](idempotency.md), Q‑IDEM‑1…8).

---

## 5. Конвейер обработки запроса

Порядок стадий фиксирован: первая сработавшая определяет ответ.

| # | Стадия | Где | Ответ при ошибке |
|---|---|---|---|
| 1 | `Content-Type`: `application/json` без параметров или только с `charset=utf-8` (регистр не важен ✅, RFC 9110) | `body.py`, до чтения тела | 415 |
| 1a | `Idempotency-Key`, если есть: ровно один заголовок, `[A-Za-z0-9._:~+/=-]{1,255}` или то же в кавычках | `idempotency.py`, до чтения тела | 400 `invalid_idempotency_key` |
| 2 | Чтение тела из `request.stream()` с подсчётом **фактически прочитанных байт**; как только их больше 1 048 576 — чтение прерывается. `Content-Length` решения не определяет. JSON до этого не разбирается | `body.py` | 413 |
| 3 | Разбор JSON: `json.loads` | `body.py` | 400 |
| 4 | Структура и типы: ровно ожидаемые поля (`extra="forbid"`), `amount` — строка, 1…1000 платежей; `description` — строка ≤ 1000 без NUL; UUID — канонический с дефисами, нормализация в нижний регистр | Pydantic `Model.model_validate(data)` | 422 `validation_error` |
| 5 | `amount` (§5.1): синтаксис → длина целой части → точное сравнение центов | `money.py` | 422 `validation_error` / `amount_out_of_range` |
| 6 | Без БД: Σ ≤ INT_MAX, нет платежа себе | `service.py` | 422 `amount_out_of_range` / `self_payment` |
| 6a | С ключом: отпечаток пакета, SHA‑256 канонического JSON (правила R1–R11, [`idempotency.md`](idempotency.md) §2) | `idempotency.py` | — |
| 7 | Транзакция (§7, §7.3) | `service.py` | 201 + `Idempotent-Replayed`, 409, 422 `unknown_firm` / `insufficient_funds` / `amount_out_of_range`, 503, 500 |

FastAPI по умолчанию отвечает 422 на битый JSON, не проверяет `Content-Type` и не ограничивает тело. Поэтому эндпоинт принимает сырой `Request`, стадии 1–3 выполняются вручную, а `RequestValidationError` / `ValidationError` перехватываются собственным обработчиком.

### 5.1. Деньги

- `amount` проверяется **целиком**: `re.fullmatch`, а не `re.match` + `$` (в Python `$` совпадает перед завершающим `\n`, и `"100\n"` прошёл бы).
- Только **ASCII‑цифры `[0-9]`**: `\d` в Python по умолчанию совпадает с любыми юникод‑цифрами (`"１２"`, `"١٢"`), а `int()` их принимает.
- Перевод в центы целочисленно: целая часть × 100 + дробная, дополненная до 2 знаков. `float` не используется нигде.
- ✅ Порядок (Q‑VAL‑2):
  1. `re.fullmatch(r"(0|[1-9][0-9]*)(\.[0-9]{1,2})?", value)` — не подходит → 422 `validation_error`.
  2. Целая часть длиннее **8** ASCII‑цифр → 422 `amount_out_of_range` **до** преобразования в число (гигантские строки не превращаются в int; TC‑048).
  3. Иначе — точный перевод в центы и сравнение с `INT_MAX = 2_147_483_647` → больше — 422 `amount_out_of_range`.
  4. Ноль → 422 `validation_error`.
- Сумма пакета ≤ INT_MAX (стадия 6), новый баланс каждого получателя ≤ INT_MAX (под блокировкой, §7).

---

## 6. Ошибки → HTTP

Доменные исключения в `errors.py`; один обработчик превращает их в ответ.

| Исключение | HTTP | Код причины | Повтор транзакции |
|---|---|---|---|
| `UnsupportedMediaType` | 415 | `unsupported_media_type` | — |
| `PayloadTooLarge` | 413 | `payload_too_large` | — |
| `InvalidJson` | 400 | `invalid_json` | — |
| `InvalidIdempotencyKey` | 400 | `invalid_idempotency_key` | — |
| `IdempotencyKeyReused` | 409 | `idempotency_key_reused` | — (поднимается после выхода из транзакции) |
| `ValidationFailed` (включая Pydantic) | 422 | `validation_error` | — |
| `SelfPayment` | 422 | `self_payment` | — |
| `AmountOutOfRange` | 422 | `amount_out_of_range` | нет |
| `UnknownFirm` | 422 | `unknown_firm` | нет |
| `InsufficientFunds` | 422 | `insufficient_funds` | нет |
| `LockTimeout` (`55P03`) | 503 | `service_unavailable` | **нет** |
| `DeadlockRetriesExhausted` (`40P01` × 4) | 503 | `service_unavailable` | исчерпан |
| `CommitOutcomeUnknown` | 500 | `commit_outcome_unknown` | **нет** |
| `DatabaseUnavailable` (пакет точно не зафиксирован) | 503 | `service_unavailable` | нет |
| `PoolExhausted` (нет свободного соединения пула за `DB_POOL_TIMEOUT_MS`) | 503 | `service_unavailable` | нет (транзакция не начиналась) |
| `StatementTimeout` (`57014`) | 503 ✅ | `service_unavailable` | нет |
| прочее | 500 | `internal_error` | нет |

Ни один ответ не содержит `Retry-After` (Q‑API‑6). В теле 5xx нет стектрейса; стектрейс — в лог.

---

## 7. Транзакция и блокировки ✅

Пессимистичная блокировка строк `firms` в порядке `id`, READ COMMITTED, **одна транзакция на попытку**. Псевдокод ниже — путь без ключа, как он реализован в T10–T15 через `engine.begin()`. С BL‑1 транзакция управляется явно (`conn.begin()`, один `commit()`, явный `rollback()`), а путь с ключом добавляет шаг перед блокировкой фирм — §7.3.

```python
# псевдокод service.py — иллюстрация, не реализация
for attempt in range(1, MAX_ATTEMPTS + 1):          # MAX_ATTEMPTS = 4
    try:
        with engine.begin() as conn:                 # BEGIN … COMMIT / ROLLBACK
            conn.execute(text("SET LOCAL lock_timeout = '2s'"))
            conn.execute(text("SET LOCAL statement_timeout = '5s'"))
            rows = conn.execute(
                select(firms.c.id, firms.c.uuid, firms.c.balance_cents)
                .where(firms.c.uuid.in_(all_uuids))  # плательщик + уникальные получатели
                .order_by(firms.c.id)
                .with_for_update()
            ).all()
            check_all_found(rows)                    # → UnknownFirm
            check_payer_funds(rows, total)           # → InsufficientFunds
            check_payee_overflow(rows, credits)      # → AmountOutOfRange
            conn.execute(insert(payments), payment_rows)          # без RETURNING
            conn.execute(update(firms).where(firms.c.id == payer_id)
                         .values(balance_cents=firms.c.balance_cents - total))
            for payee_id in sorted(credits):         # по возрастанию id
                conn.execute(update(firms).where(firms.c.id == payee_id)
                             .values(balance_cents=firms.c.balance_cents + credits[payee_id]))
        return 201                                   # только после успешного COMMIT
    except Deadlock:                                 # SQLSTATE 40P01, подтверждённый
        # здесь блок engine.begin() уже вышел: ROLLBACK выполнен,
        # соединение возвращено в пул — пауза не держит соединение
        if attempt == MAX_ATTEMPTS: raise DeadlockRetriesExhausted   # → 503
        sleep(random.uniform(0.050, 0.100))          # 50–100 мс
    # LockTimeout (55P03) → 503 сразу; CommitOutcomeUnknown → 500 сразу
```

- `INSERT` выполняется **без `RETURNING id`** (201 с пустым телом) — пакетной вставкой (executemany).
- Каждая попытка начинает транзакцию заново и заново читает балансы под `FOR UPDATE` (TC‑153).

Почему так:
- **Двойная трата** (TC‑140/141): второй запрос того же плательщика ждёт на `FOR UPDATE`, после COMMIT первого читает уже уменьшенный баланс.
- **Потерянное обновление** получателя (TC‑142): строка получателя тоже заблокирована, UPDATE относительный.
- **Deadlock** на встречных и циклических пакетах (TC‑143…145): все транзакции берут блокировки в одном глобальном порядке — по возрастанию `id`; при `ORDER BY … FOR UPDATE` PostgreSQL блокирует строки в порядке сортировки. Поэтому повторов при встречных пакетах быть не должно — это проверяется (TC‑143). Повтор при `40P01` — страховка.
- **Атомарность** (FR‑3, TC‑120…128): любое исключение внутри `engine.begin()` → ROLLBACK, включая сбой зачисления после списания (TC‑127).
- Последний рубеж: `CHECK (balance_cents >= 0)`, `CHECK (amount_cents > 0)`; ошибка `integer out of range` перехватывается как `amount_out_of_range`.

### 7.1. Повторы и таймауты ✅

| Ситуация | Как распознаём | Действие |
|---|---|---|
| Подтверждённый deadlock | `psycopg.errors.DeadlockDetected`, SQLSTATE `40P01` | Откат, соединение возвращается в пул, пауза **50–100 мс**, весь пакет в **новой** транзакции; до 3 повторов после первой попытки (**максимум 4**); после 4‑й неудачи → 503 |
| `lock_timeout` (2 с) | `psycopg.errors.LockNotAvailable`, `55P03` | **Без повтора** → 503 |
| Неизвестный исход COMMIT | Ошибка соединения (`OperationalError` / `InterfaceError`) во время COMMIT, т.е. при выходе из `engine.begin()` после успешного тела транзакции | **Без автоматического повтора** → 500 `commit_outcome_unknown` |
| БД недоступна, пакет точно не зафиксирован | ошибка соединения до начала транзакции или на этапе её тела (до маркера `body_done`) | Без повтора → 503 ✅ |
| `statement_timeout` (5 с ✅ на SQL‑команду) | `psycopg.errors.QueryCanceled`, `57014` | Без повтора → 503 ✅ (откат, пакет точно не зафиксирован) |
| Прочие ошибки | — | Без повтора → 500 / соответствующий 422 |

Чтобы отличить сбой COMMIT от сбоя до него, `service.py` отмечает момент, когда тело транзакции выполнено и начинается COMMIT. Неизвестный исход сервер сам не повторяет: пакет мог быть проведён, и повтор списал бы деньги дважды. Клиент без ключа должен сначала проверить состояние; клиент с `Idempotency-Key` повторяет тот же запрос с тем же ключом и получает либо повтор (201 + `Idempotent-Replayed`), либо первое проведение (§7.3).

**Наблюдаемость попыток:** номер попытки и итоговое число попыток пишутся в лог запроса и доступны тестам (счётчик / хук), чтобы проверять «повторов не было» (TC‑143), «ровно 4 попытки» (TC‑151/152), «1 попытка» (TC‑127, TC‑128, TC‑148).

### 7.2. Пул соединений ✅

На инстанс — `create_engine(..., pool_size=10, max_overflow=5, pool_timeout=DB_POOL_TIMEOUT_MS (2 с), pool_pre_ping=True, hide_parameters=True)`. Не дождавшись свободного соединения за `pool_timeout`, запрос получает 503 `PoolExhausted`; транзакция при этом не начиналась. `/health/ready` пул не использует и его заполненность не проверяет (§11.1). Суммарно по инстансам должно оставаться ниже `max_connections` PostgreSQL. Транзакция держит соединение только на время проведения пакета.

### 7.3. Ключ идемпотентности ✅ (BL‑1)

Полная схема, разбор сбоев и тесты — [`idempotency.md`](idempotency.md) §3–§5. Кратко:

```sql
BEGIN; SET LOCAL lock_timeout …; SET LOCAL statement_timeout …;
-- ① первая команда, до любых блокировок фирм; ключ — пара (плательщик, ключ)
INSERT INTO idempotency_keys (payer_firm_id, key, request_hash)
SELECT (SELECT id FROM firms WHERE uuid = :payer), :key, :hash
WHERE (SELECT id FROM firms WHERE uuid = :payer) IS NOT NULL
ON CONFLICT (payer_firm_id, key) DO NOTHING RETURNING key;
-- 0 строк → ветка А: SELECT request_hash … WHERE payer_firm_id = (…) AND key = :key; ROLLBACK;
--           строки нет и плательщика нет → 422 unknown_firm
--           совпал → 201 + Idempotent-Replayed, нет → 409
-- 1 строка → ветка Б: SELECT … FOR UPDATE, проверки, INSERT payments, UPDATE firms;
--           COMMIT фиксирует строку ключа вместе с платежами и балансами
```

- **Исход первого запроса** второй экземпляр узнаёт от PostgreSQL: вставка в уникальный индекс ждёт окончания транзакции, которая вставила тот же ключ. После её COMMIT `DO NOTHING` вернёт 0 строк и новый снимок (READ COMMITTED) увидит строку; после ROLLBACK вставка пройдёт. Статуса «в обработке» нет, ключ не «зависает».
- **Только READ COMMITTED.** На REPEATABLE READ шаг ① после параллельного COMMIT дал бы `40001`.
- **Область ключа — плательщик** (решение Alex 2026-12-21, пересмотр Q‑IDEM‑2). Первичный ключ `(payer_firm_id, key)`: разные плательщики могут использовать одно и то же значение ключа независимо, и запрос одного плательщика никогда не ждёт ключ другого.
- **Порядок блокировок:** ключ берётся первым, а ожидающая его транзакция не держит ничего, поэтому цикл ожиданий невозможен; §7 (одна блокировка фирм по возрастанию `id`) не меняется. Id плательщика для строки ключа берётся обычным подзапросом к `firms`, он не блокирует строку.
- **Без внешнего ключа на `firms`** у `idempotency_keys.payer_firm_id`, намеренно. Проверка FK при вставке ключа взяла бы `FOR KEY SHARE` на строку плательщика **до** `SELECT … FOR UPDATE`. Два пакета одного плательщика с разными ключами держали бы по `KEY SHARE` и ждали бы друг друга на `FOR UPDATE`: deadlock. Тест `test_one_payer_many_keys_in_parallel_no_deadlock` это ловит (с FK он получает 503 после исчерпания повторов). Целостность обеспечивает сервис: id берётся из только что прочитанной строки, а фирмы не удаляются.
- **Ветка А без COMMIT:** явный `trans.rollback()`; `commit()` в `_attempt` один, после записей. Сбой соединения в ветке А → 503, а не `commit_outcome_unknown`.
- **Отказы не запоминаются:** любой откат удаляет и строку ключа.
- **Повтор при deadlock** перезапускает транзакцию вместе с шагом ①; если за паузу другой запрос с тем же ключом зафиксировался, вторая попытка вернёт повтор.
- **Без ключа** шаг ① не выполняется, команды те же, что раньше.

---

## 8. Модель данных ✅ (Q‑DB‑1)

Таблицы, колонки и типы как в PDF; добавлены только ограничения, индексы и автоинкремент. В коде — `Table` в `tables.py` на общем `MetaData`; DDL ниже — то, что создаёт миграция.

```sql
CREATE TABLE firms (
    id            INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    name          TEXT    NOT NULL,
    balance_cents INTEGER NOT NULL CHECK (balance_cents >= 0),
    uuid          TEXT    NOT NULL UNIQUE
);

CREATE TABLE payments (
    id            INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    payer_firm_id INTEGER NOT NULL REFERENCES firms(id),
    payee_firm_id INTEGER NOT NULL REFERENCES firms(id),
    amount_cents  INTEGER NOT NULL CHECK (amount_cents > 0),
    description   TEXT    NOT NULL,                              -- пустая строка допустима
    CONSTRAINT payments_payer_payee_check CHECK (payer_firm_id <> payee_firm_id)  -- миграция 0003
);

CREATE INDEX payments_payer_firm_id_idx ON payments (payer_firm_id);
CREATE INDEX payments_payee_firm_id_idx ON payments (payee_firm_id);
```

- `GENERATED BY DEFAULT` позволяет сиду вставить `id` 1–3 из PDF; после сида последовательность сдвигается (`setval`).
- ✅ `name`, `description` — `NOT NULL` (Q‑DB‑1); пустая `description` допустима.
- `uuid` хранится в нижнем регистре; входные uuid нормализуются (Q‑VAL‑6).

- `payments_payer_payee_check` (миграция `0003`) — страховка за проверкой `self_payment` в сервисе; в обычной работе не срабатывает, потому что сервис отклоняет такой пакет до транзакции.

**Исключение из Q‑DB‑1 (Q‑IDEM‑8, BL‑1)** — миграции `0002_idempotency_keys` и `0003_payer_scoped_keys`:

```sql
CREATE TABLE idempotency_keys (
    payer_firm_id INTEGER     NOT NULL,           -- без FK на firms, см. §7.3
    key           TEXT        NOT NULL CHECK (char_length(key) BETWEEN 1 AND 255),
    request_hash  BYTEA       NOT NULL CHECK (octet_length(request_hash) = 32),  -- SHA-256 отпечатка
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT idempotency_keys_pkey PRIMARY KEY (payer_firm_id, key)
);
```

- `0003` удаляет строки, записанные до неё: плательщика для них восстановить нельзя (хранится только хэш). В базе были только тестовые данные; фирмы и платежи миграция не трогает.

- Строка существует только для успешно зафиксированного пакета, поэтому статус и тело ответа не хранятся: ответ всегда «201, пустое тело».
- Хранение бессрочное (Q‑IDEM‑7); `created_at` оставлен для будущей очистки.

---

## 9. Конфигурация

Переменные окружения (читает `app/config.py`; неверное значение останавливает запуск):

| Переменная | По умолчанию |
|---|---|
| `DATABASE_URL` | `postgresql+psycopg://app:app@db:5432/payments` |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | 10 / 5 ✅ |
| `DB_LOCK_TIMEOUT_MS` | 2000 ✅ |
| `DB_STATEMENT_TIMEOUT_MS` | 5000 ✅ |
| `DB_MAX_ATTEMPTS` | 4 ✅ (1 + 3 повтора, только при deadlock; допустимо 1–4) |
| `DB_POOL_TIMEOUT_MS` | 2000 ✅ (ожидание свободного соединения пула, затем 503) |
| `HEALTH_TIMEOUT_MS` | 2000 ✅ (весь `/health/ready`: подключение + `SELECT 1`; меньше 3 с тайм‑аута healthcheck compose) |

Константы в коде (переменными окружения не настраиваются):

| Константа | Значение |
|---|---|
| пауза перед повтором при deadlock (`service.py`) | 50–100 мс ✅ (случайно в диапазоне) |
| позиций в пакете (`schemas.py`) | 1–1000 ✅ |
| `MAX_BODY_BYTES` (`body.py`) | 1 048 576 (1 МиБ) ✅ |
| `MAX_DESCRIPTION_LENGTH` (`schemas.py`) | 1000 ✅ |

---

## 10. Тестирование

| Уровень | Инструмент | Кейсы |
|---|---|---|
| Юнит | pytest | TC‑180…184, раздел 3 (`amount`, в т.ч. TC‑047, 051, 052) |
| Интеграционный | pytest + `TestClient` + PostgreSQL в Docker; каждый тест в чистой БД с сидом | разделы 1, 2, 4, 5, 6 |
| Инъекция сбоев | обёртка над соединением / хук в `service.py`, бросающая ошибку на заданном шаге (UPDATE второго получателя, COMMIT, `40P01`) | TC‑120, 127, 128, 151…153 |
| Конкурентный | pytest + пул потоков с httpx; для TC‑148 тест держит `FOR UPDATE` в параллельной сессии | раздел 7 |
| Через балансировщик | `docker compose up` (2 инстанса + nginx), параллельные запросы на nginx | TC‑141, TC‑205, TC‑210…212 |
| Приёмка | `make sample` — пример со стр. 4 | TC‑200…203 |

Инварианты INV‑1…4 проверяются общими хелперами после каждого теста.

---

## 11. Запуск

```
make up            # docker compose up: db, migrate (+seed), app×2, nginx; ждёт healthy
make reset         # демо-данные в состояние из PDF
make sample        # пример со стр. 4 → 201 (пустое тело), балансы из PDF
make install       # зависимости для тестов (uv)
make db-up         # только PostgreSQL для тестов
make test          # unit, integration, concurrency против PostgreSQL из compose
make test-compose  # тесты через nginx на поднятой системе (сбрасывают демо-данные)
make down / clean  # остановить; clean удаляет и том с данными
```

✅ Docker Compose — предпосылка основного сценария (указывается в README в разделе требований).

### 11.1. Проверки здоровья ✅ (T23)

| Путь | Ответ | Смысл |
|---|---|---|
| `GET /health/live` | 200 `{"status":"ok"}` | процесс отвечает по HTTP; БД не трогается |
| `GET /health/ready` | 200 `{"status":"ok","checks":{"database":"ok"}}` / 503 `{"status":"unavailable","checks":{"database":"unavailable"}}` | БД доступна |

- **Что подтверждает ready.** Каждая проверка открывает **своё** короткое соединение (psycopg, вне пула запросов, `application_name = payments-health`) и выполняет `SELECT 1`. 200 значит: новое соединение с PostgreSQL открывается и запрос получает ответ. Проверка **не подтверждает свободные места в основном пуле**: под нагрузкой POST может отвечать 503 `PoolExhausted`, а ready — 200. Версия схемы не проверяется (решение Alex).
- **Ограничение по времени** — `HEALTH_TIMEOUT_MS`, на всю проверку:
  - клиентский дедлайн (asyncio) на подключение и запрос — единственный, который прерывает ожидание, когда сервер или сеть молчат (TCP принят, но рукопожатия нет; ответ на запрос не приходит);
  - `connect_timeout` libpq;
  - `statement_timeout` на сервере, чтобы брошенная проверка не оставляла работу в PostgreSQL.
  При срабатывании дедлайна во время запроса соединение сначала **закрывается**, и только потом отменяется задача запроса. Обратный порядок заставил бы psycopg послать cancel request и ждать его до 5 + 5 с, то есть зависнуть именно при молчащей сети (это ловит тест с замораживающим прокси).
- **`async def`.** Обе проверки работают в event loop, а не в пуле потоков, где выполняется блокирующий POST; занятые потоки их не задерживают.
- **Лог.** Успешные запросы к `/health/*` в request log не пишутся (иначе строка каждые 2 с от каждого инстанса). Неуспешная проверка пишет строку запроса (503, `database_unavailable`) и строку логгера `app.health` с причиной: `timeout` или имя класса исключения. Текст исключения не пишется: в нём хост, порт, пользователь и база.

---

## 12. Наблюдаемость

- Структурированный лог на каждый запрос: HTTP‑код, код причины, uuid плательщика, число платежей, сумма, длительность транзакции, **число попыток**. Тело и `description` целиком не логируются.
- Поле `idempotency` (BL‑1): `none` — без ключа; `new` — ключ не был зафиксирован раньше, запрос обработан как новый (чем кончился, видно по коду причины); `replayed` — повтор (201 + `Idempotent-Replayed`); `conflict` — 409; `null` — запрос отклонён до разбора тела (415, 400, 413). Сам ключ не логируется.
- Успешные запросы к `/health/*` не логируются; неуспешная проверка — строка запроса (503, `database_unavailable`) и строка логгера `app.health` с причиной, без параметров подключения (§11.1).
- Метрики и трассировка — вне объёма.

---

## 13. Открытые вопросы архитектуры

Нет. Решения A‑1…A‑9 приняты; ответ 503 на `statement_timeout` и нечувствительность `Content-Type` к регистру подтверждены 2026-12-19.
