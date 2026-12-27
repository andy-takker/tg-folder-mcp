# Разработка

## Подготовка

Нужны [uv](https://docs.astral.sh/uv/getting-started/installation/) и Git.

```sh
git clone https://github.com/andy-takker/tg-folder-mcp
cd tg-folder-mcp
make develop
make lint-ci test-ci
```

| Команда | Что делает |
|---|---|
| `make develop` | Создаёт `.venv` со всеми необязательными частями |
| `make lint-ci` | ruff, mypy в строгом режиме, направление импортов |
| `make ruff-format` | Исправляет стиль и форматирование |
| `make test-ci` | Тесты |
| `make test-docker` | Собирает и проверяет образы, нужен Docker |
| `make install` | Ставит `tg-folder` из рабочей копии для вашего пользователя |
| `make docs-serve` | Показывает этот сайт на <http://127.0.0.1:8000> |
| `make docs-build` | Собирает сайт, битая ссылка — ошибка |

**Тесты работают только на выдуманных данных.** К Telegram они не обращаются: вместо него и Bot API стоят локальные имитации. Не пишите тестов, которым нужен аккаунт.

Две группы тестов запускаются отдельно: `.venv/bin/pytest -m clients` управляет установленными OMP, Claude Code и Codex с заглушкой вместо модели, `.venv/bin/pytest -m large` пишет на диск несколько гигабайт.

## Структура

| Путь | Что внутри |
|---|---|
| `tg_folder/domains` | Правила и сценарии: кому что можно читать, поиск, обновление, скачивание, вопросы. Из двух других слоёв ничего не импортирует |
| `tg_folder/adapters` | Telegram, SQLite, файлы, сокеты, launchd |
| `tg_folder/presentors` | MCP-сервер и командная строка |
| `tg_folder/config.py` | Каталог экземпляра и `settings.toml` |
| `tests` | Та же структура и `e2e` с настоящими процессами |
| `docs/en`, `docs/ru` | Этот сайт |
| `examples` | Конфигурации клиентов и крошечный клиент |
| `bench` | [Замеры](https://github.com/andy-takker/tg-folder-mcp/blob/master/bench/README.md) |

Импорты направлены внутрь: adapters и presentors знают о domains, но не наоборот. Это проверяет import-linter.

## Что нельзя сломать

- Каждое сообщение проходит единственное правило доступа в `domains/services/policy.py` до записи и до выдачи.
- Секреты, тексты, названия чатов и имена никогда не попадают в логи, ошибки и тесты.
- `serve` пишет в stdout только протокол MCP.
- Если доступ не удалось подтвердить, ответом будет ошибка, а не старые данные.

## Документация

Каждая страница есть на английском и на русском под одним именем файла. Меняйте обе. Ссылки между страницами относительные и должны работать и на GitHub. Поэтому не используйте вкладки и блоки `!!!`: GitHub показывает их сырым текстом.

## Выпуск версии

1. Укажите новую версию командой `uv version X.Y.Z`, в `tg_folder/__init__.py` и дважды в `server.json`, а в `CHANGELOG.md` добавьте раздел `## X.Y.Z`.
2. Когда CI на master зелёный, отправьте тег: `git tag X.Y.Z && git push origin X.Y.Z`.

Workflow `release.yml` сверяет версии, запускает тесты и публикует пакет на PyPI, в GitHub Releases и в [MCP Registry](https://registry.modelcontextprotocol.io). Хранить секреты не нужно: PyPI доверяет этому workflow и окружению `pypi`. Заменить выпущенную версию на PyPI нельзя.

## Рабочие заметки

Внутренние заметки о проекте написаны по-русски:

- [План и решения](https://github.com/andy-takker/tg-folder-mcp/blob/master/design/PLAN.md)
- [Требования](https://github.com/andy-takker/tg-folder-mcp/blob/master/design/REQUIREMENTS.md)
- [Критерии приёмки](https://github.com/andy-takker/tg-folder-mcp/blob/master/design/ACCEPTANCE.md)
- [Результаты и замеры](https://github.com/andy-takker/tg-folder-mcp/blob/master/design/RESULTS.md)

## Как помочь

Прочитайте [CONTRIBUTING.md](https://github.com/andy-takker/tg-folder-mcp/blob/master/CONTRIBUTING.md) (на английском). Перед большой правкой откройте issue.
