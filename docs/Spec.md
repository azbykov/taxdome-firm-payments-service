# Спецификация и требования: сервис пакетных платежей (Firm Payments)

> Источник: [`task.md`](task.md) — перепись `TA Firm Payments.pdf`. В каждом требовании приведена цитата из документа (в скобках — страница PDF).
> Требования делятся на **явные** (прямо сказано в документе) и **выведенные** (следуют из текста, но сформулированы нами; помечены «Выведено»). Всё, что не решено документом, вынесено в [`clarification.md`](clarification.md), а там, где без решения нельзя описать поведение, указано **рабочее допущение** (РД) со ссылкой на вопрос.
> Решения, принятые 2026-12-19 (помечены ✅), см. раздел 0 и [`clarification.md`](clarification.md). Отложенное — в [`backlog.md`](backlog.md). Идемпотентность (BL‑1, решения 2026-12-20) — FR‑10, FR‑11 и [`idempotency.md`](idempotency.md).

---

## 0. Принятые решения

Все вопросы API‑контракта закрыты (2026-12-19). Полный текст — [`clarification.md`](clarification.md).

| Вопрос | Решение | Где отражено |
|---|---|---|
| Q‑ENV‑1 Стек | Python + FastAPI (sync) + PostgreSQL + SQLAlchemy **Core** (`Table` / `MetaData`) + psycopg 3 | NFR‑2, NFR‑5 |
| Q‑ENV‑2/3 Запуск | Docker Compose — предпосылка основного сценария: PostgreSQL, 2 инстанса приложения, Nginx | NFR‑1, NFR‑6 |
| Q‑DB‑1 Схема | Как в PDF + ограничения и индексы; `name`, `description` — `NOT NULL` (пустая `description` допустима); исключение — таблица `idempotency_keys` (Q‑IDEM‑8) | §6.1 |
| Q‑DB‑2 Переполнение | Проверка в коде → 422 `amount_out_of_range` | FR‑7, §5 D‑9, NFR‑4 |
| Q‑DB‑3 Транзакции | Одна транзакция на попытку; `ORDER BY id FOR UPDATE`; `lock_timeout` 2 с → 503 без повтора; `statement_timeout` 5 с; `40P01` → откат, соединение в пул, пауза 50–100 мс, новая транзакция, до 3 повторов (максимум 4 попытки), затем 503; неизвестный исход COMMIT → 500 `commit_outcome_unknown` без повтора | NFR‑1, §5 |
| Q‑API‑1 Маршрут, Content‑Type | `POST /bulk_payments`; `application/json` без charset или с `charset=utf-8`, иначе 415 | FR‑1 |
| Q‑API‑2 Ответ 201 | Пустое тело, только после COMMIT | FR‑5 |
| Q‑API‑3 Тело ошибки | `{"error":{"code","message"}}`, для полей — `details` с путями; балансы не раскрываются | FR‑4, §5 |
| Q‑API‑4 Идемпотентность | Необязательный `Idempotency-Key`; без него повтор проводится заново | FR‑10, FR‑11 |
| Q‑IDEM‑1…8 Ключ идемпотентности | Конфликт → 409; ключ уникален в паре (плательщик, ключ) — пересмотрено 2026‑12‑21; `[A-Za-z0-9._:~+/=-]{1,255}`, неверный → 400; порядок позиций значим, `"300"` = `"300.00"`; повтор → 201 + `Idempotent-Replayed: true`; ключ занят > 2 с → 503; хранение бессрочно; сохраняются только успешные пакеты | FR‑11, §3, §5, §6.1 |
| Q‑API‑6 `Retry-After` | Не добавляем | §5 |
| Q‑VAL‑2 `amount` | fullmatch, ASCII; формат → 422 `validation_error`; целая часть > 8 цифр → 422 `amount_out_of_range` до преобразования; ≤ 8 цифр — точное сравнение центов с 2 147 483 647 | FR‑7 |
| Q‑VAL‑3…6 Валидация | `amount` только строкой; 1…1000 платежей; лишние поля → 422; UUID с дефисами, нижний регистр; `description` обязательна, ≤ 1000, без NUL | FR‑6 |
| Q‑VAL‑4 Лимит тела | 1 МиБ по фактически прочитанным байтам, до разбора JSON → 413 | §3, §5 |
| Q‑BIZ‑1 Платёж себе | 422 `self_payment` | §5 D‑8 |
| Q‑API‑5 Аутентификация | Вне объёма | §9 |

**HTTP‑контракт:** 415 → 400 (`invalid_idempotency_key`, только при наличии заголовка) → 413 → 400 → 422 → 409 (только с ключом) → 201 (пустое тело; при повторе с `Idempotent-Replayed: true`); 503 — `lock_timeout`, `statement_timeout`, исчерпаны попытки, нет свободного соединения пула, БД недоступна и пакет точно не зафиксирован; 500 — неизвестный исход COMMIT (`commit_outcome_unknown`) или прочая ошибка (`internal_error`). `Retry-After` не отдаётся.

Коды причины: `unsupported_media_type` (415), `payload_too_large` (413), `invalid_json`, `invalid_idempotency_key` (400), `idempotency_key_reused` (409), `validation_error`, `unknown_firm`, `self_payment`, `amount_out_of_range`, `insufficient_funds` (422), `service_unavailable` (503), `commit_outcome_unknown`, `internal_error` (500).

---

## 1. Назначение

Веб‑сервис, принимающий от одной фирмы‑плательщика пакет платежей другим фирмам. Сервис проверяет, что баланса плательщика хватает на **всю** сумму пакета, и либо проводит пакет целиком, либо отклоняет целиком.

> «Write a web service that receives bulk payment requests from a single firm and verifies that the request is valid: the paying firm must have enough funds on its balance for all the payments in the request. If it doesn't, the entire request is denied.» (стр. 2)

Контекст предметной области:

> «Each firm has a balance with us, and the money its clients pay on invoices lands there.» (стр. 2)
> «…the same firm pays some firms and gets paid by others. Paying everyone one by one would be slow and painful, so we let a firm pay everyone it owes in bulk.» (стр. 2)

Следствие для дизайна: фирма одновременно бывает и плательщиком, и получателем, поэтому встречные пакеты (A→B и B→A) в одно и то же время — нормальный сценарий, а не экзотика.

---

## 2. Функциональные требования

### FR‑1. Приём пакетного платежа по HTTP
> «Write a web service that receives bulk payment requests from a single firm» (стр. 1–2)
> «A bulk payment request is a JSON document.» (стр. 3)

- Один HTTP‑эндпоинт принимает JSON‑документ с пакетом.
- Один запрос = один плательщик.
- ✅ (Q‑API‑1) `POST /bulk_payments` (в документе путь не задан).
- ✅ Принимается `Content-Type: application/json` без charset или с `charset=utf-8` (регистр не важен). Заголовок отсутствует, другой тип или другой charset → 415 `unsupported_media_type`, тело не читается. Дальше: больше 1 МиБ → 413, некорректный JSON → 400, невалидный или отклонённый пакет → 422.

### FR‑2. Проверка достаточности средств по всему пакету
> «the paying firm must have enough funds on its balance for all the payments in the request» (стр. 2)

- Сравнивается **сумма всех** `amount` пакета с текущим `balance_cents` плательщика.
- Условие успеха: `balance_cents(payer) >= Σ amount_cents`. Равенство — успех («enough funds»). Итоговый баланс может стать ровно 0.
- Проверка выполняется по балансу **на момент проведения** (внутри транзакции под блокировкой), а не по ранее прочитанному значению (см. NFR‑1).

### FR‑3. Принцип «всё или ничего»
> «If it doesn't, the entire request is denied.» (стр. 2)

- Если средств не хватает, не проводится ни один платёж пакета, ни один баланс не меняется, в `payments` не появляется ни одной строки.
- Выведено: атомарность распространяется и на любой другой сбой во время проведения (ошибка БД, падение инстанса) — частичного проведения быть не должно.

### FR‑4. Ответ 422 при отказе
> «422 DENIED — If the request is denied, return a 422 HTTP response.» (стр. 2)

- Недостаточно средств → `422 Unprocessable Entity`.
- ✅ Тело: `{"error":{"code":"insufficient_funds","message":"…"}}` (Q‑API‑3); балансы не раскрываются.
- ✅ (Q‑VAL‑1) 422 возвращается для **всех** отказов по содержимому пакета (до этого отсекаются 415 — Content‑Type, 413 — размер тела, 400 — синтаксически невалидный JSON): ошибки структуры и формата, неизвестные фирмы, платёж себе, переполнение, нехватка средств. Причина различается кодом в теле. 404 не используется.

### FR‑5. Проведение пакета и ответ 201
> «201 CREATED — Otherwise, add the payments to the database, debit the paying firm's balance, credit each receiving firm's balance, and return a 201 HTTP response.» (стр. 2)

При успехе в одной транзакции:
1. Вставить по одной строке в `payments` на каждый элемент `payments[]`.
2. Списать с плательщика `Σ amount_cents`.
3. Начислить каждому получателю сумму его платежей (если получатель встречается несколько раз — сумму всех его строк).
4. Вернуть `201 Created`.

- ✅ (Q‑API‑2) Тело ответа 201 **пустое**. Внутренние `id` платежей не возвращаются, поэтому `INSERT` выполняется без `RETURNING id`.

### FR‑6. Формат запроса
> «A bulk payment request is a JSON document.» (стр. 3)

| Поле | Тип | Обязательность | Цитата / правило |
|---|---|---|---|
| `payer_firm_uuid` | string (UUID) | да (выведено) | «Identifies the firm that pays.» (стр. 3) ✅ Канонический UUID с дефисами, регистр любой, нормализуется в нижний; ищется по `firms.uuid`. |
| `payments` | array of object | да (выведено) | «Each entry is one payment to one firm.» (стр. 3) ✅ 1…1000 элементов; пустой → 422. |
| `payments[].amount` | string | да (выведено) | «Amount of the payment in US dollars, as a string, with at most 2 optional decimal places. Always positive.» (стр. 3) |
| `payments[].payee_firm_uuid` | string (UUID) | да (выведено) | «Identifies the firm that receives the payment.» (стр. 3) ✅ Те же правила, что у `payer_firm_uuid`. |
| `payments[].description` | string | ✅ да | «Description of the payment.» (стр. 3) ✅ Может быть пустой, до 1000 символов, без NUL (Q‑VAL‑5). |

> «real requests carry no comments» (стр. 3) — в запросе строгий JSON, без комментариев.

- ✅ (Q‑VAL‑6) Лишние поля в корне и в элементах `payments` → 422 `validation_error`.

### FR‑7. Правила для `amount`
> «Amount of the payment in US dollars, as a string, with at most 2 optional decimal places. Always positive.» (стр. 3)

- ✅ Тип JSON — **строка**. Число (`1200.75`, `100`) → 422 `validation_error` (Q‑VAL‑3).
- Целая часть + необязательная дробная из 1–2 цифр.
- ✅ Проверяется **вся строка целиком** (полное совпадение, а не префикс; в Python — `re.fullmatch`, т.к. `$` пропускает завершающий `\n`). Цифры — **только ASCII `[0-9]`** (`\d` в Python совпадает и с не‑ASCII цифрами).
- ✅ Грамматика: `(0|[1-9][0-9]*)(\.[0-9]{1,2})?` (Q‑VAL‑2). Порядок: (1) синтаксис всей строки → иначе 422 `validation_error`; (2) целая часть длиннее 8 ASCII‑цифр → 422 `amount_out_of_range` **до** преобразования в число; (3) иначе точная сумма в центах сравнивается с 2 147 483 647 → больше — 422 `amount_out_of_range`; (4) ноль → 422 `validation_error`.
  - Допустимо: `"300"`, `"5800.5"`, `"1200.75"`, `"0.01"`, `"0.5"`, `"1.50"`.
  - Недопустимо: `"100\n"`, `"１２"` (полноширинные), `"1.234"`, `"-5"`, `"+5"`, `"1e3"`, `" 10"`, `"10,50"`, `""`, `"abc"`, `".5"`, `"5."`, `"007"`.
- «Always positive» → `amount > 0`; `"0"`, `"0.00"` недопустимы.
- Перевод в центы без плавающей точки: `"5800.5"` → `580050`, `"1200.75"` → `120075`, `"6250"` → `625000`. Работать только с целыми центами или decimal.
- ✅ (Q‑DB‑2) Верхний предел: `amount_cents` ≤ 2 147 483 647 (максимум INTEGER, $21 474 836.47), иначе 422 `amount_out_of_range`.

### FR‑8. Идентификация фирм по публичному UUID
> «uuid — Public identifier of the firm, used in requests.» (стр. 3)
> «id — Unique internal identifier of the firm.» (стр. 3)

- Наружу (в запросе и ответе) используются только `uuid`; внутренние `id` в API не раскрываются (выведено).
- В `payments` пишутся внутренние `id` (`payer_firm_id`, `payee_firm_id`).
- ✅ Входные uuid нормализуются в нижний регистр до поиска и до сравнения «платёж себе».
- ✅ Плательщик или получатель с несуществующим uuid → отказ всего пакета, 422 `unknown_firm` (Q‑VAL‑1).

### FR‑9. Повторный получатель в одном пакете разрешён
Явно следует из примера: два платежа Nair в одном пакете.

> `"amount": "6250", "payee_firm_uuid": "e5f18b3c-…"` и `"amount": "5800.5", "payee_firm_uuid": "e5f18b3c-…"` (стр. 4)
> «Afterwards … Nair has $14,050.50.» (стр. 4)

- Каждый элемент — отдельная строка в `payments`; Nair получает 625000 + 580050 = 1 205 050 центов.

### FR‑10. Повтор без ключа не дедуплицируется
Выведено: документ не упоминает повторы; в схеме нет поля для ключа идемпотентности.
- ✅ (Q‑API‑4) **Без заголовка `Idempotency-Key`** сервис не распознаёт повторы: тот же запрос, отправленный дважды, проводится дважды (если хватает средств). Пример со стр. 4 работает без заголовка. Поведение фиксируется в README (TC‑163).

### FR‑11. Необязательный `Idempotency-Key`
Выведено (BL‑1, решения Q‑IDEM‑1…8 от 2026-12-20). Полная спецификация — [`idempotency.md`](idempotency.md).
- Заголовок необязательный. Формат `[A-Za-z0-9._:~+/=-]{1,255}`, регистр значим, форма в кавычках (`"abc"`) принимается; неверный ключ → 400 `invalid_idempotency_key`.
- ✅ (2026‑12‑21, пересмотр Q‑IDEM‑2) Ключ уникален **в паре (плательщик, ключ)**: разные плательщики могут независимо использовать одно значение ключа, и чужой ключ не даёт ни 409, ни ожидания. Ключ закрепляется за пакетом **только после успешного COMMIT**: строка ключа пишется в той же транзакции, что платежи и балансы.
- Повтор с тем же ключом и тем же пакетом → `201`, пустое тело, `Idempotent-Replayed: true`; ни одной новой записи, балансы не меняются, баланс плательщика не проверяется заново.
- Тот же ключ с другим пакетом → 409 `idempotency_key_reused`. Пакеты сравниваются после валидации: плательщик и позиции в порядке запроса (получатель, центы, `description`); `"300"` = `"300.00"`, регистр UUID и форматирование JSON не важны.
- Отказ (4xx, 503, 500 до COMMIT) ключ не сохраняет: повтор с тем же ключом проверяется заново.
- Параллельный запрос того же плательщика с тем же ключом ждёт окончания первого; дольше `lock_timeout` → 503.
- После 500 `commit_outcome_unknown`, 502/504 или тайм‑аута клиент может безопасно повторить тот же запрос с тем же ключом.
- Ключи хранятся бессрочно.

---

## 3. Входные параметры (сводно)

```json
{
  "payer_firm_uuid": "<uuid существующей фирмы>",
  "payments": [
    { "amount": "<строка, >0, ≤2 знаков после точки>",
      "payee_firm_uuid": "<uuid существующей фирмы>",
      "description": "<строка>" }
  ]
}
```

Порядок проверок ✅ (первая сработавшая стадия определяет ответ):
1. `Content-Type`: `application/json` без charset или с `charset=utf-8` → иначе 415 `unsupported_media_type`; тело не читается.
1a. `Idempotency-Key`, если заголовок есть (FR‑11) → неверный формат или несколько заголовков → 400 `invalid_idempotency_key`; тело не читается.
2. Чтение тела с лимитом **1 МиБ по фактически прочитанным байтам**, до разбора JSON → при превышении чтение прерывается, 413 `payload_too_large`.
3. Разбор JSON → иначе 400 `invalid_json`.
4. Структура: корень — объект; ровно поля `payer_firm_uuid`, `payments` (лишние → 422); `payments` — массив из 1…1000 объектов с ровно полями `amount`, `payee_firm_uuid`, `description`; типы → иначе 422 `validation_error`.
5. Формат: UUID с дефисами (нормализация в нижний регистр); `description` ≤ 1000 символов, без NUL; `amount` по FR‑7 (синтаксис → `validation_error`; > 8 цифр или > INT_MAX → `amount_out_of_range`).
6. Без БД: сумма пакета ≤ INT_MAX → иначе 422 `amount_out_of_range`; получатель ≠ плательщик → иначе 422 `self_payment`.
7. В БД под блокировкой (NFR‑1): все фирмы существуют → иначе 422 `unknown_firm`; достаточно средств → иначе 422 `insufficient_funds`; новый баланс каждого получателя ≤ INT_MAX → иначе 422 `amount_out_of_range`.
7a. С ключом — **до** шага 7, первой командой транзакции: ключ уже зафиксирован → тот же пакет: 201 + `Idempotent-Replayed: true`, другой: 409 `idempotency_key_reused`; шаг 7 не выполняется.
8. Проведение в одной транзакции (вместе со строкой ключа, если он есть), COMMIT, 201 с пустым телом.

---

## 4. Условия успеха платежа (201)

Все условия одновременно:
1. Запрос структурно и форматно корректен (FR‑6, FR‑7).
2. Фирма‑плательщик существует.
3. Все фирмы‑получатели существуют.
4. `payments` содержит от 1 до 1000 элементов, лишних полей нет (✅ Q‑VAL‑4, Q‑VAL‑6).
5. `balance_cents(payer) >= Σ amount_cents` на момент проведения под блокировкой.
6. Ни один баланс получателя не выходит за допустимый диапазон типа (NFR‑4).
7. Транзакция зафиксирована (COMMIT) успешно.

Только после COMMIT возвращается 201.

## 5. Условия отказа

| # | Причина | Код / причина в теле | Основание |
|---|---|---|---|
| D‑1 | Недостаточно средств на весь пакет | **422** `insufficient_funds` | Явно: «If the request is denied, return a 422» (стр. 2) |
| D‑2 | Тело не разбирается как JSON (в т.ч. пустое, с комментариями) | ✅ **400** `invalid_json` | Q‑VAL‑1 |
| D‑2a | Нет заголовка Content‑Type, тип не `application/json` или charset ≠ utf‑8 | ✅ **415** `unsupported_media_type` | Q‑API‑1 |
| D‑2b | Прочитано больше 1 МиБ (по фактическим байтам, до разбора JSON) | ✅ **413** `payload_too_large` | Q‑VAL‑4 |
| D‑2c | Заголовок `Idempotency-Key` есть, но неверный | ✅ **400** `invalid_idempotency_key` | Q‑IDEM‑3 |
| D‑3 | Корень не объект, нет обязательного поля, **лишнее поле**, неверный тип, UUID не канонический, `description` > 1000 или с NUL | ✅ 422 `validation_error` | Q‑VAL‑1, Q‑VAL‑5, Q‑VAL‑6 |
| D‑4 | `amount` не по формату, число вместо строки, ноль, > 2 знаков | ✅ 422 `validation_error` | «at most 2 optional decimal places. Always positive.» (стр. 3) |
| D‑5 | Пустой `payments` | ✅ 422 `validation_error` | Q‑VAL‑4 |
| D‑5a | Больше 1000 платежей | ✅ 422 `validation_error` | Q‑VAL‑4 |
| D‑6 | Неизвестный `payer_firm_uuid` | ✅ 422 `unknown_firm` | Q‑VAL‑1 |
| D‑7 | Неизвестный `payee_firm_uuid` | ✅ 422 `unknown_firm` | Q‑VAL‑1 |
| D‑8 | Плательщик платит сам себе | ✅ 422 `self_payment` | Q‑BIZ‑1 |
| D‑9 | Целая часть `amount` > 8 цифр, amount / сумма пакета / новый баланс получателя > 2 147 483 647 | ✅ 422 `amount_out_of_range` | NFR‑4, Q‑DB‑2 |
| D‑10 | `lock_timeout` (без повтора) или deadlock после 4 попыток | ✅ **503** `service_unavailable` | Q‑DB‑3; не «отказ», а ошибка сервера, состояние БД не меняется |
| D‑10a | БД недоступна, и известно, что пакет не зафиксирован (до COMMIT) | ✅ 503 `service_unavailable` | Q‑DB‑3 (A‑3); состояние не меняется |
| D‑10b | Сработал `statement_timeout` (5 с) | ✅ 503 `service_unavailable` | Q‑DB‑3; транзакция откатывается, пакет точно не зафиксирован |
| D‑10c | Нет свободного соединения пула за `DB_POOL_TIMEOUT_MS` (2 с) | ✅ 503 `service_unavailable` | транзакция не начиналась, состояние не меняется |
| D‑11 | Прочая непредвиденная ошибка до COMMIT | 500 `internal_error` | Выведено; транзакция откатывается |
| D‑12 | Обрыв соединения во время COMMIT — исход неизвестен | ✅ **500** `commit_outcome_unknown`, без автоматического повтора | Q‑DB‑3; пакет мог быть проведён. Без ключа клиент должен проверить состояние, а не слепо повторять; с ключом — повторить тот же запрос с тем же ключом (FR‑11) |
| D‑13 | Тот же `Idempotency-Key`, другой пакет | ✅ **409** `idempotency_key_reused` | Q‑IDEM‑1; ничего не меняется |

Для всех отказов, кроме D‑12: **ни одной** записи в `payments`, **ни один** баланс не изменился. При D‑12 состояние либо полностью проведено, либо полностью не изменено (частичного не бывает).

---

## 6. Изменения в БД

### 6.1. Схема (дано в документе, стр. 3)

```
firms(id INTEGER PK, name TEXT, balance_cents INTEGER, uuid TEXT)
payments(id INTEGER PK, payer_firm_id INTEGER, payee_firm_id INTEGER,
         amount_cents INTEGER, description TEXT)
```

✅ Решение Q‑DB‑1: таблицы, колонки и типы **не меняем**; добавляем только:
- `firms.uuid` — `UNIQUE NOT NULL` (по нему ищем).
- `payments.payer_firm_id`, `payee_firm_id` — `FOREIGN KEY → firms(id)`.
- `CHECK (amount_cents > 0)`; `CHECK (balance_cents >= 0)` — страховка на уровне БД от ухода в минус.
- ✅ (2026‑12‑21) `CONSTRAINT payments_payer_payee_check CHECK (payer_firm_id <> payee_firm_id)` — страховка за 422 `self_payment` (миграция `0003`).
- Индексы на `payments(payer_firm_id)`, `payments(payee_firm_id)`.
- Автоинкремент `id` в обеих таблицах.
- ✅ `name`, `description`, а также все остальные колонки — `NOT NULL`; пустая строка в `description` допустима.

Не делаем (→ [`backlog.md`](backlog.md)): `created_at`, `bulk_id` / `bulk_payments` (BL‑3), `BIGINT` (BL‑2), тип `UUID` (BL‑4).

✅ Исключение из Q‑DB‑1 (Q‑IDEM‑8): таблица ключей идемпотентности.

```
idempotency_keys(payer_firm_id INTEGER NOT NULL,   -- без FK, см. architecture §7.3
                 key TEXT NOT NULL CHECK (char_length(key) BETWEEN 1 AND 255),
                 request_hash BYTEA NOT NULL CHECK (octet_length(request_hash) = 32),
                 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                 PRIMARY KEY (payer_firm_id, key))
```

### 6.2. При успехе (одна транзакция)

| Таблица | Операция |
|---|---|
| `payments` | `INSERT` N строк (N = длина `payments[]`) без `RETURNING`, `payer_firm_id` = id плательщика, `payee_firm_id` = id получателя, `amount_cents`, `description` |
| `firms` (плательщик) | `UPDATE balance_cents = balance_cents − Σ amount_cents` |
| `firms` (каждый уникальный получатель) | `UPDATE balance_cents = balance_cents + Σ amount_cents по этому получателю` |
| `idempotency_keys` (только с ключом) | `INSERT (payer_firm_id, key, request_hash)` — **первой** командой транзакции, до блокировки фирм |

Инвариант: сумма `balance_cents` по всем фирмам до и после операции **одинакова** (деньги не создаются и не исчезают).

Проверка на примере (стр. 4):

| Фирма | До, центы | Изменение | После, центы |
|---|---|---|---|
| Pinecrest (id 1) | 5 000 000 | −1 325 125 | 3 674 875 |
| Lopez (id 2) | 50 000 | +120 075 | 170 075 |
| Nair (id 3) | 200 000 | +1 205 050 | 1 405 050 |
| **Итого** | 5 250 000 | 0 | 5 250 000 |

В `payments` появляются 3 строки: (1→3, 625000), (1→3, 580050), (1→2, 120075).

### 6.3. При отказе
Никаких изменений: транзакция не открывается или откатывается (ROLLBACK). Строка ключа, если она была вставлена, откатывается вместе со всем. Повтор с ключом (201 + `Idempotent-Replayed`) и конфликт (409) тоже ничего не меняют: их транзакция завершается ROLLBACK.

---

## 7. Нефункциональные требования и ограничения

### NFR‑1. Корректность при нескольких инстансах
> «Assume the server runs as multiple load-balanced instances.» (стр. 2)

- Блокировки в памяти процесса (mutex и т.п.) не годятся: параллельные запросы одного плательщика могут прийти на разные инстансы.
- ✅ (Q‑DB‑3) Согласованность обеспечивается базой: **одна транзакция на попытку** (`engine.begin()`), READ COMMITTED; `SELECT … FROM firms WHERE uuid = ANY(…) ORDER BY id FOR UPDATE` — плательщик и все получатели блокируются в порядке возрастания `id`; под блокировкой проверяются баланс плательщика и переполнение балансов получателей, затем INSERT (без `RETURNING`) и UPDATE, COMMIT. `lock_timeout` 2 с → 503 без повтора; `statement_timeout` 5 с. Подтверждённый deadlock (`40P01`) → откат, соединение возвращается в пул, пауза 50–100 мс, весь пакет в новой транзакции; до 3 повторов (максимум 4 попытки), затем 503. Неизвестный исход COMMIT → 500 `commit_outcome_unknown` без автоматического повтора. Детали — [`architecture.md`](architecture.md) §7.
- Обязательно исключить:
  - **двойное списание / уход в минус** (два пакета одного плательщика проходят проверку по одному и тому же старому балансу);
  - **потерянное обновление** баланса получателя, которому одновременно платят несколько фирм;
  - **deadlock** на встречных пакетах (A→B и B→A): строки блокируются в **стабильном порядке** по `id`, поэтому повторы на встречных пакетах не должны происходить вообще (проверяется TC‑143).
- Сервис без состояния (stateless): любой инстанс обрабатывает любой запрос.

### NFR‑2. Реляционная БД
> «Pretend you are using PostgreSQL, MySQL or a similar relational database.» (стр. 2)

- ✅ PostgreSQL (Q‑ENV‑1, Q‑ENV‑2).
- Не использовать SQLite как основную БД: на нём не проверить конкурентное поведение нескольких инстансов (допустимо только как обсуждаемое упрощение).

### NFR‑3. Деньги — только целые центы
> «balance_cents INTEGER — Current balance of the firm, in US cents.» / «amount_cents INTEGER» (стр. 3)

- Никаких `float` в расчётах. Парсинг строки → центы целочисленно или через `Decimal`.

### NFR‑4. Границы типа INTEGER
- В PostgreSQL/MySQL `INTEGER` — 32 бита: максимум 2 147 483 647 центов ≈ $21 474 836.47. Сумма пакета или баланс получателя после начисления могут выйти за предел → ошибка БД или переполнение в коде.
- ✅ (Q‑DB‑2) Проверка в коде: каждый `amount_cents`, сумма пакета и новый баланс каждого получателя ≤ 2 147 483 647, иначе 422 `amount_out_of_range`. Ошибку БД `integer out of range` дополнительно перехватываем как страховку. `BIGINT` — BL‑2.

### NFR‑5. Язык и библиотеки
> «LANGUAGE — Use one of: Ruby, Python, Go» (стр. 2)
> «LIBRARIES — Prefer commonly used libraries whenever possible.» (стр. 2)

- ✅ (Q‑ENV‑1) Python + FastAPI (синхронные обработчики) + PostgreSQL + SQLAlchemy Core (`Table` / `MetaData`, без ORM) + psycopg 3, см. [`architecture.md`](architecture.md). Требование документа: только Ruby, Python или Go; библиотеки распространённые.

### NFR‑6. Запускаемость
> «We should be able to clone it, install it, run it, and send the sample requests to it.» (стр. 5)

- ✅ **Docker Compose — предпосылка** основного сценария запуска (Q‑ENV‑2/3): одной командой поднимаются PostgreSQL, миграция и сид из примера (стр. 4), два инстанса приложения и Nginx.
- В репозитории есть готовый пример запроса (curl/скрипт) из стр. 4.

### NFR‑7. Проверяемость
> «How you choose to verify the service is part of the design. What level of testing it needs is your call.» (стр. 5)

- Уровень тестов выбираем сами, но выбор — часть оценки. РД: юнит‑тесты парсинга/валидации, интеграционные тесты с реальной БД, тест конкурентности (параллельные запросы, в т.ч. через Nginx и 2 инстанса). См. [`test-cases.md`](test-cases.md).

---

## 8. Требования к сдаче

### DLV‑1. Исходный код в репозитории
> «A repository (GitHub, GitLab or similar, either public or shared with us) containing your service.» (стр. 5)

### DLV‑2. История коммитов
> «Include your commit history.» (стр. 5)

- Осмысленные атомарные коммиты по ходу работы, без сквоша в один коммит.

### DLV‑3. Логи работы с AI — сырые, без правок
> «You can use any AI tools — in this case please include unedited logs of your conversations with the LLM. Don't clean them up or summarize; the raw back-and-forth is exactly what we'd like to see.» (стр. 2)
> «If you used AI tools, show us how you used them: exported chats, transcripts or prompt-and-response pairs from your sessions. Name the tools (Copilot, Cursor, Claude Code, aider or others) and say where each one fit into your workflow.» (стр. 5)

- Логи **этой** переписки (включая подготовку спецификации) тоже нужно сохранить и приложить без редактирования.
- В README перечислить инструменты и где каждый применялся.

### DLV‑4. README в стиле описания PR
> «Write it as if you were opening a pull request for your teammates to review. Cover: your solution and the approach you took, the issues you ran into, the assumptions you made, possible improvements, and how to run and verify it.» (стр. 5)

Обязательные разделы: решение и подход; возникшие проблемы; допущения; возможные улучшения; как запустить и проверить.

### DLV‑5. Два вопроса в конце README
> «How much time did you spend on this task? — Less than 3h / 3h to 6h / More than 6h (how long?)»
> «How proud are you of your work? — Very proud / Fairly proud / Good enough / Somewhat disappointed» (стр. 5)

### DLV‑6. Отправить ссылку на репозиторий
> «When you're done, send us the link to the repository.» (стр. 5)

### DLV‑7. Неполное решение допустимо
> «No "perfect" solution expected … we'll consider every submission, even an incomplete one. If you'd like to take extra time to improve or "finish" your solution, let us know beforehand and we'll review the final version.» (стр. 5)

- Если планируем дорабатывать после сдачи — предупредить заранее.

---

## 9. Вне рамок (явно не требуется документом)

Аутентификация/авторизация плательщика (✅ вне объёма, Q‑API‑5), валюты кроме USD, отмена/возврат платежей, эндпоинты чтения (GET баланса/истории), уведомления, UI. Каждый пункт можно упомянуть в README как «возможные улучшения». Нужно ли что‑то из этого — [Q‑SCOPE‑1](clarification.md#q-scope-1).
