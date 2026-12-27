# tg-folder-mcp

[![CI](https://github.com/andy-takker/tg-folder-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/andy-takker/tg-folder-mcp/actions/workflows/ci.yml)
[![Документация](https://github.com/andy-takker/tg-folder-mcp/actions/workflows/docs.yml/badge.svg)](https://andy-takker.github.io/tg-folder-mcp/ru/)
[![Лицензия: MIT](https://img.shields.io/badge/license-MIT-00796b)](LICENSE)
[![Python 3.14](https://img.shields.io/badge/python-3.14-00796b)](pyproject.toml)

[English](README.md) · **Русский** · [Документация](https://andy-takker.github.io/tg-folder-mcp/ru/)

Локальный MCP-сервер, через который агент читает текст **одной выбранной вами папки Telegram**, находит, о чём договорились по задаче, и ссылается на сообщение. А если захотите, агент сможет задать вам вопрос через вашего бота и дождаться ответа.

> **Вы:** Что решили по API-314?
>
> **Агент** (вызывает `tg_search`, затем `tg_context`): Повторять только идемпотентные запросы. Источник: чат «Разработка», сообщение 11, ссылка.

```mermaid
flowchart TD
  TG["Ваша папка Telegram"] -->|только чтение| SY["Сборщик"]
  SY --> DB[("Локальный индекс")]
  DB --> SRV["MCP-сервер"]
  SRV <--> AG["Агент в вашем клиенте"]
  SRV <--> BOT["Ваш бот (по желанию)"]
  BOT <--> YOU["Вы в Telegram"]
```

- Только чтение. Сервер не пишет от вашего имени, не помечает сообщения прочитанными и не видит чаты вне папки.
- Находит формы русских и английских слов, нерегулярные может пропустить. Ключи задач ищет точно.
- Скачивает файл, только когда его об этом просят.
- Работает с Claude Code, Codex и OMP на macOS и Linux. Без телеметрии и внешних сервисов.

Проект независимый: он не связан с Telegram и не одобрен им.

## Перед подключением настоящего аккаунта

- [Условия Telegram API](https://core.telegram.org/api/terms) запрещают использовать данные Telegram для AI, исключения узкие (пункт 1.5). Локальный запуск и участие в чате — не разрешение. Проверить каждый чат должны вы.
- Нужен собственный API ID (пункт 2.1). Telegram наблюдает за аккаунтами, которые работают через неофициальные клиенты, и может их заблокировать.
- **Каждый чат, который вы добавите в папку, открывается агенту автоматически.**
- Фрагменты сообщений уходят в ваш MCP-клиент и к провайдеру модели.

Подробнее на странице [«До начала работы»](docs/ru/before-you-start.md). Если не уверены, оставайтесь на демо.

## Демо без аккаунта

Нужны [Git](https://git-scm.com/downloads) и [uv](https://docs.astral.sh/uv/getting-started/installation/).

```sh
git clone https://github.com/andy-takker/tg-folder-mcp
cd tg-folder-mcp
uv sync --locked --no-dev
BIN="$PWD/.venv/bin/tg-folder"
DEMO="$(mktemp -d)"
"$BIN" demo --index "$DEMO"
uv run --no-sync python examples/ask.py "$BIN" "$DEMO" API-314
```

Последняя команда задаёт серверу вопрос через крошечный MCP-клиент. [Что вы увидите и как подключить демо к своему агенту](docs/ru/demo.md).

## Подключение своей папки

1. Создайте API ID на <https://my.telegram.org>, папку Telegram, в которую чаты добавлены по одному, и, если нужны вопросы, бота в @BotFather. [Пошагово](docs/ru/setup.md).
2. В обычном терминале, не через агента (Git и uv должны быть установлены):

    ```sh
    uv tool install --python 3.14 "tg-folder-mcp[telegram,bot] @ git+https://github.com/andy-takker/tg-folder-mcp"
    tg-folder setup work
    tg-folder start work
    ```

    `work` — имя, которое вы придумываете сами. Оставьте `start` работать, а на macOS запуск можно поручить системе: `tg-folder autostart on work`.

3. Добавьте в клиент запись, которую напечатал `setup`, например в `.mcp.json` для Claude Code:

    ```json
    {
      "mcpServers": {
        "tg-work": {
          "type": "stdio",
          "command": "/path/to/tg-folder",
          "args": ["serve", "work"],
          "timeout": 1860000
        }
      }
    }
    ```

    [Claude Code, Codex, OMP и другие](docs/ru/clients.md): файлы, предел долгих вызовов, разрешения.

## Инструменты

| Инструмент | Что делает |
|---|---|
| `tg_chats` | Показывает чаты папки |
| `tg_recent` | Показывает последние сообщения, по умолчанию за сутки |
| `tg_search` | Ищет по тексту, по умолчанию за 14 дней |
| `tg_context` | Показывает сообщение и его соседей в той же теме |
| `tg_attachments`, `tg_download`, `tg_transfer` | Работают с файлами, если вы их не отключили |
| `tg_notify`, `tg_ask`, `tg_wait` | Присылают вам сводки и вопросы, если есть бот |

Четыре верхних инструмента, которые читают сообщения, указывают, насколько ответ свежий и полный. Пустой ответ с `partial: true` не доказывает, что тему не обсуждали.

## Документация

| Страница | О чём |
|---|---|
| [Повседневная работа](docs/ru/everyday-use.md) | Примеры запросов, правила поиска, неполные ответы |
| [Файлы](docs/ru/files.md) и [вопросы через бота](docs/ru/questions.md) | Как это происходит и какие есть ограничения |
| [Запуск и обслуживание](docs/ru/running.md) | Автозапуск, логи, `doctor`, обновление, удаление |
| [Настройки](docs/ru/settings.md), [команды](docs/ru/commands.md), [инструменты](docs/ru/tools.md) | Справочник |
| [Решение проблем](docs/ru/troubleshooting.md) и [частые вопросы](docs/ru/faq.md) | Все коды ошибок и короткие ответы |
| [Как это устроено](docs/ru/how-it-works.md) и [SECURITY.md](SECURITY.md) | Процессы, что хранится и что не защищено |
| [Docker](docs/ru/docker.md) | Необязателен |
| [Разработка](docs/ru/development.md) и [CONTRIBUTING.md](CONTRIBUTING.md) | Работа над кодом |

**Не проверено:** настоящий аккаунт на Linux (автотесты с имитацией Telegram там проходят) и MCP-клиенты, кроме трёх названных выше.

## Лицензия

[MIT](LICENSE)
