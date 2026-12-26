![Sunstrike — Создавай продукт, а не инфраструктуру.](docs/sunstrike.svg)

[**Установка**](#установка-для-команды) · [ИИ-агенты](#ии-агенты) · [FastAPI](docs/fastapi.md) · [React + Vite](docs/quickstart-ru.md) · [Studio](dashboard/) · [Команды брокера](docs/commands.md) · [**English**](README.md)

# Sunstrike для FastAPI

**Одна команда запускает API, общий кэш, брокер задач и панель мониторинга.**
Если в проекте есть Vite, Sunstrike запустит и его, а запросы к `/api` направит
в FastAPI. Отдельно настраивать Redis, Docker и прокси не нужно.

```sh
sunstrike dev
```

| Задача | Решение |
| --- | --- |
| Кэшировать публичный ответ между воркерами Uvicorn | [`@sun.cache("5m")`](docs/fastapi.md#cache-public-responses) |
| Вынести долгую операцию в фон | [`await sun.enqueue("render", job)` и отдельный воркер](README.md#run-a-worker) |
| Найти медленные маршруты и проверить кэш | [Sunstrike Studio](dashboard/) |
| Показать готовый фронтенд без Node.js | [`sunstrike serve`](docs/quickstart-ru.md) |

В основе — брокер на C++20 с TTL, очередями и Pub/Sub. С ним можно работать
напрямую из [Python](sdk/python/), [TypeScript](sdk/typescript/) и [C++](README.md#integrate).

## Установка для команды

Это закрытая тестовая сборка. **Не устанавливай `sunstrike` по имени из PyPI**:
мы там проект не публиковали. Нужен 64-битный Python 3.10+ (рекомендуем 3.12).

1. На GitHub открой **Actions → Team wheels** и выбери запуск для нужного коммита.
2. В разделе **Artifacts** скачай ZIP для своей системы после успешной проверки.
3. Распакуй один `.whl` в папку `wheel` в корне своего проекта.

| Система | Что искать в имени артефакта |
| --- | --- |
| Linux x86-64, glibc 2.28+ | `manylinux_x86_64` |
| macOS 13+, Apple Silicon | `macosx_arm64` |
| macOS 13+, Intel | `macosx_x86_64` |
| Windows x64 (экспериментально) | `win_amd64` |

Компилятор не нужен. В пакет входят брокер, CLI, Python SDK и Studio.
Для загрузки зависимостей Python понадобится интернет или локальное зеркало.

**macOS / Linux**

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install ./wheel/sunstrike-*.whl
```

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install (Get-Item .\wheel\sunstrike-*.whl).FullName
```

Если PowerShell блокирует активацию, вызывай `.\.venv\Scripts\python.exe`
и `.\.venv\Scripts\sunstrike.exe` напрямую. Менять политику системы не нужно.

## ИИ-агенты

В пакет входит [справочник на английском](llms.txt). После установки агент
может читать его без интернета, доступа к GitHub и запущенного брокера.

```sh
sunstrike docs                 # список тем
sunstrike docs queues          # очереди и воркеры
sunstrike docs api --json      # сигнатуры и признак async
sunstrike docs --path          # расположение файлов
sunstrike docs --all           # весь справочник
```

Если агент не умеет выполнять команды, приложи [llms-full.txt](llms-full.txt).
Чтобы добавить подсказки в свой проект, из его корня сначала посмотри
план изменений, затем при необходимости примени его:

```sh
sunstrike init --ai --dry-run
sunstrike init --ai
```

Команда обновляет только свой блок в `AGENTS.md`, `CLAUDE.md` и
`.github/copilot-instructions.md`. Правило Cursor и [Skill](skills/sunstrike/SKILL.md)
создаются, только если их ещё нет. Проверь изменения в Git. Поддержка этих
файлов зависит от агента. Сама установка wheel проект не меняет.

Пример запроса: *Прочитай `sunstrike docs start` и `sunstrike docs queues`.
Добавь кэш для публичного GET и отдельный JSON-воркер. Проверь MISS, HIT
и результат обработки задания. Не добавляй внешние сервисы.*

## Первый запуск

Создай `main.py` или подключи `Sunstrike(app)` до регистрации маршрутов:

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app)

@app.get("/api/products")
@sun.cache("5m")
async def products():
    return ["poster", "sticker"]
```

```sh
sunstrike dev
```

Открой [Swagger](http://127.0.0.1:8000/docs) и дважды вызови `GET /api/products`.
В заголовках ответа ищи `X-Sunstrike-Cache: MISS`, затем `HIT`.
[Studio](http://127.0.0.1:8080) показывает запросы, задержки и ошибки за минуту.
Для остановки нажми `Ctrl+C`.

Кэшируй только публичные GET-запросы без персональных данных. Кэш не заменяет
проверку прав. При недоступности брокера обработчик продолжает выполняться,
но прямые операции с хранилищем и очередями могут вернуть ошибку.
Если запись кэша не читается, Sunstrike проверяет, не заменил ли её другой
воркер, и пытается заполнить кэш заново. Для `@sun.memoize` важен порядок
именованных аргументов. Кортежи и словари с нестроковыми ключами не кэшируются.

## Восстановление после сбоя

```sh
sunstrike dev --data-dir ./sunstrike-data --workers 2
# Во втором терминале:
sunstrike doctor
```

После успешного запуска `dev` и `serve` перезапускают упавший брокер,
Uvicorn, Studio или Vite на прежнем порту, не останавливая остальные сервисы.
По умолчанию каждому сервису даётся пять попыток через 1, 2, 4, 8 и 16 секунд.
Через минуту стабильной работы счётчик сбрасывается. `--restart-limit 0`
отключает перезапуск. Без `--data-dir` новый брокер стартует пустым.

Если приложение реализует `GET /health`, команда
`sunstrike doctor --health-path /health --json` проверит ответ 2xx.
Без этого параметра проверяется только доступность HTTP. Для нестандартных
портов передай фактические значения из лога запуска. Подробнее:
`sunstrike docs cli`. Это восстановление процессов на одной машине, а не
переключение на резервный сервер. Отдельным воркерам очередей нужен свой
контроль перезапуска, а повторное выполнение задачи должно быть безопасным.

## Работа в команде

| Команда | Действие |
| --- | --- |
| `sunstrike dev --reload` | Перезапуск Python при изменениях, один воркер |
| `sunstrike dev --workers 2` | Два HTTP-воркера, один брокер |
| `sunstrike dev --no-frontend` | Только API, брокер и Studio |
| `sunstrike dev app.main:app --app-dir backend --frontend web` | Явные пути вместо автоопределения |
| `sunstrike serve` | Готовая сборка `dist` и API на порту 8000 |
| `sunstrike dev --data-dir ./sunstrike-data` | Сохранение данных между запусками |
| `sunstrike-cli PING` | Проверка связи с брокером из второго терминала |

Для Vite установи зависимости фронтенда в `frontend`, `web` или `client`.
В режиме разработки открой [порт 5173](http://127.0.0.1:5173). Запросы
`fetch("/api/products")` идут через прокси в FastAPI. Для показа сначала
собери фронтенд, например `npm --prefix frontend run build`, затем запусти
`sunstrike serve`. В этом режиме Node.js не нужен, а правила Vite не применяются.
В `dev` существующие правила `/api/` и `^/api/` используют порт запущенного
FastAPI и сохраняют `rewrite`. Более узкие правила ставь перед общим.

Без `--data-dir` данные исчезают после остановки. Воркеры очередей запускаются
отдельно. На Windows используется локальный TCP вместо Unix-сокета. Брокер
и Studio не имеют авторизации и TLS: не открывай их в интернет.

[Пример из репозитория](docs/quickstart-ru.md) · [Сборки и обратная связь](docs/team-builds.md)
