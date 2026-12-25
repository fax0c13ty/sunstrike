# Team builds / Сборки для команды

## English

Keep the GitHub repository private. **Team wheels** runs on pushes to `main`
and manually from Actions. The job skips public repositories. It has read-only
repository permissions and does not publish to PyPI or GitHub Releases.
Grant testers read access to the private repository, or transfer the approved
wheel privately if they should not have source access.

Each runner uses `cibuildwheel` with Python 3.12 to build one platform wheel.
The executables do not link to the Python ABI, so the tag is `py3-none`.
The package metadata requires Python 3.10+. The installed-wheel test starts a
temporary project outside the checkout and checks `dev`, `serve`, Studio,
cache hits, CLI, checkpoint recovery and ambiguous app detection. Only a
passing job uploads its ZIP. Artifacts expire in 14 days. Check the separate
CMake CI results before distributing any build.

Use the [installation guide](../README.md#quick-start). For each test report,
include the commit SHA, OS, CPU architecture, `python --version`, command,
expected result and observed result. Omit credentials, `.env`, customer data,
snapshots and journals. When testing another commit with the same version,
use a fresh virtual environment or `python -m pip install --force-reinstall`
with the exact new wheel path.

## Русский

Репозиторий должен оставаться приватным. **Team wheels** запускается после
отправки в `main` или вручную через Actions. В публичном репозитории сборка
пропускается. Публикации в PyPI и GitHub Releases нет. Доступ на чтение к
репозиторию открывает и исходный код. Если он не нужен, передай тестировщику
только проверенный `.whl` по закрытому каналу.

Каждая платформа собирает пакет на Python 3.12. Бинарники не зависят от ABI
Python, поэтому метка `py3-none` подходит для поддерживаемых версий Python.
Перед загрузкой артефакта проверяются запуск обоих режимов, Studio, кэш, CLI,
восстановление после `SAVE` и работа с несколькими найденными приложениями.
Срок хранения ZIP — 14 дней. Перед раздачей проверь также результат CMake CI.

[Установка](../README.ru.md). В отчёте укажи SHA коммита, ОС, архитектуру,
версию Python, команду, ожидаемый и фактический результат. Не прикладывай
секреты, `.env`, данные пользователей, снимки или журналы. Для другого
коммита с тем же номером версии используй новое окружение или переустанови
конкретный файл с `--force-reinstall`.
