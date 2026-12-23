# MVP Bonds — портфель облигаций и акций

Веб-приложение для учёта инвестиционного портфеля на Московской бирже. Данные берутся из MOEX ISS API, хранятся в SQLite, UI — одностраничный дашборд.

## Базовая версия для разработки

Для работы над текущей версией создавайте ветки от `release/v176`.
[Снимок v176](https://github.com/Nelson053-n/mvp-bonds/tree/bcd5b0e98b83a13b0078ae55bc346fbd34786188)
содержит шесть коммитов сверх `cee695c88cb1f06d20177705f92aef907dfb9c77` в `v3`.
Включена проверка полноты данных Т-Банка перед закрытием позиции.
Устаревший PR №2 закрыт и не должен заменять эту реализацию.

```sh
git fetch origin release/v176
git switch -c feature/my-change origin/release/v176
python ops/verify_release.py --revision HEAD --root .
python -m pytest --no-cov
```

Перед сменой основной ветки сохраните точную ревизию v176 и проверьте цели PR.
Скрипт [автообновления](ops/auto-deploy.sh) следит за `v3`. Сначала проверьте
активные таймеры и настроенные на серверах ветки. Перенос изменений в `v3`
и переключение таймеров выполняйте только в согласованное окно выпуска.

## Возможности

- **Акции и облигации** — добавление по тикеру, автоматическое определение типа инструмента
- **Рыночные данные** — текущая цена, НКД, доходность к погашению, даты купонов, кредитный рейтинг (smart-lab + MOEX)
- **Мультипортфели** — несколько портфелей на аккаунт, переключение между ними
- **Шаринг** — публичная ссылка на портфель с опциональной защитой паролем
- **AI-комментарий** — короткий комментарий к каждой строке от LLM (stub или OpenAI-совместимый)
- **Аутентификация** — JWT + bcrypt, первый запуск создаёт admin-пользователя

## Быстрый старт

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

MVP_JWT_SECRET=your_secret_key uvicorn app.main:app --reload
```

Дашборд: http://localhost:8000

При первом запуске в логах будет выведен пароль admin-пользователя.

## Переменные окружения

Префикс `MVP_`:

| Переменная | Обязательная | По умолчанию |
|---|---|---|
| `MVP_JWT_SECRET` | Да | — |
| `MVP_SQLITE_DB_PATH` | Нет | `data/portfolio.db` |
| `MVP_LLM_MODE` | Нет | `stub` |
| `MVP_OPENAI_API_KEY` | При `llm_mode=openai` | — |
| `MVP_OPENAI_BASE_URL` | Нет | `https://api.openai.com/v1` |
| `MVP_OPENAI_MODEL` | Нет | `gpt-4o-mini` |
| `MVP_LOG_FORMAT` | Нет | `text` |

SMTP-переменные (`MVP_SMTP_*`) — опционально для email-уведомлений.

## Тесты

Тестовые инструменты устанавливаются только в окружение разработки или CI:

```bash
python -m pip install --only-binary=:all: --no-deps --require-hashes -r ops/locks/build-pip.txt
python -m pip install -r requirements-test.txt
pytest                              # все тесты с покрытием
pytest tests/test_api.py           # один файл
pytest tests/test_api.py::test_health  # один тест
```

### Рабочий Docker-образ

Установщик `pip`, встроенный `ensurepip` и тестовые инструменты не нужны сервису после сборки. Для отделения runtime от существующего проверенного релиза используется `ops/runtime/build.py` (аргументы описаны в начале скрипта). Для приёмки передайте `ops/runtime/verify.py` на stdin интерпретатора конечного образа: `docker run --rm -i --network=none --entrypoint python "$IMAGE" -I - < ops/runtime/verify.py`. Не устанавливайте пакеты в запущенный сервис. При изменении зависимостей собирайте их в отдельной сборочной стадии с `ops/locks/build-pip.txt` и переносите только проверенные runtime-пакеты, сохраняя код текущего релиза.

## Архитектура

```
app/
├── main.py                  # FastAPI, роутеры, lifespan (запуск кэша)
├── config.py                # Pydantic Settings (env vars)
├── models.py                # Pydantic-модели запросов и ответов
├── api/                     # Тонкий API-слой (auth, portfolios, bonds, settings, admin)
├── services/
│   ├── portfolio_service.py # Оркестратор (MOEX + storage + cache + LLM)
│   ├── moex_service.py      # MOEX ISS API (акции и облигации)
│   ├── storage_service.py   # SQLite (пользователи, портфели, инструменты)
│   ├── cache_service.py     # Фоновое обновление метрик в памяти
│   ├── auth_service.py      # JWT + bcrypt
│   └── llm_service.py       # AI-комментарии (stub / OpenAI)
└── ui/
    └── dashboard.html       # Весь фронтенд в одном файле (vanilla JS)
```

LLM определяет тип инструмента и формирует короткий комментарий. Все расчёты делает backend на основе данных MOEX.
