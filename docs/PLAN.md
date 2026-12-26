# План реализации v0.1

Источник требований — [REQUIREMENTS.md](../REQUIREMENTS.md), критерии — [ACCEPTANCE.md](ACCEPTANCE.md). Здесь записано только то, чего нет в спецификации: разбиение на модули, внутренние контракты и решения.

## Процессы и модули

```mermaid
flowchart LR
  subgraph owner[Владелец сессии: live serve или sync]
    SRC[telethon_source] --> POL[policy.admit]
    TM[transfer.TransferManager]
  end
  subgraph reader[MCP-процесс]
    SRV[server] --> SVC[service]
  end
  SVC -->|live| SRC
  SVC -->|indexed, mode=ro| DB[(SQLite)]
  POL --> DB
  SRV -->|files.sock| TM
  SRV -->|bot.sock| BR[bot.broker]
  SRV2[другие MCP-процессы: OMP, Claude Code, Codex] -->|bot.sock| BR
  BR --> API[Bot API]
```

| Модуль | Ответственность |
|---|---|
| `model`, `errors` | Записи и коды ошибок. Без зависимостей. |
| `policy` | Единственное правило доступа: `compute_scope`, `admit`, `classify_topic`. |
| `source` | Протокол Telegram-источника, бюджет вызова, пауза FloodWait. |
| `telethon_source`, `setup` | Реализация источника и интерактивный `init`. Единственные импорты Telethon. |
| `textquery` | Токены FTS, проверка границ, фрагменты. |
| `backend` | Протокол чтения, который реализуют `live` и `index`. |
| `index`, `sync`, `demo` | Схема SQLite, чтение, запись, цикл синхронизации, синтетика. |
| `live` | Чтение Telegram по запросу. |
| `service` | Общая семантика четырёх инструментов: группы, курсоры, бюджет ответа. |
| `transfer`, `ipc` | Вложения у владельца сессии и локальный сокет. |
| `bot/` | Bot API, журнал, брокер, `bot init`, `bot run`. |
| `server`, `cli`, `doctor` | Сборка MCP, команды, диагностика. |

Синтетический источник находится только в `tests/support`, поэтому выпускной пакет не содержит переключателя на подделку.

## Решения

1. **Низкоуровневый `Server` из MCP SDK 2.4.1.** Схемы и размер ответа под полным контролем, данные не дублируются в `structuredContent`. Аргументы проверяет pydantic, ошибка не повторяет ввод.
2. **`rowid = date << 24 | n`** в таблице сообщений. FTS5 отдаёт строки по убыванию даты без сортировки и умеет ограничивать диапазон времени.
3. **Удаление подтверждается только явным ответом** `getMessages`. Отсутствие в странице лишь назначает проверку.
4. **Пробелы истории** хранятся как интервалы ID. Прогресс фиксируется в одной транзакции со страницей.
5. **Сессия Telethon — `StringSession` в файле 0600**, без локальной базы сущностей с телефонами.
6. **`cryptg`** входит в extra `telegram`: без него расшифровка больших файлов идёт на чистом Python.
7. **Маршрут ответа — `request_id`, а не сессия.** Клиенты передают серверу MCP только имя и аргументы, а OMP обслуживает одним процессом несколько сессий. Поэтому ответ находит вопрос по `reply_to_message`, а агент находит ответ по случайному 128-битному `request_id`. Расширение OMP не делаем: к моменту смены требований его не было.
8. **Ожидание живёт в процессе бота.** `tg_wait` держит одно соединение с брокером и ждёт событие `asyncio`. Состояние в SQLite, поэтому перезапуск MCP или бота не теряет вопрос.
9. **HTTP-клиент бота — `httpx2`**: он уже установлен как зависимость MCP SDK.
10. **Слово от четырёх букв ищется по началу**, ключи вида `API-314`, `!42`, `retry_policy` — строго по границам. Правило одинаково для обоих режимов.
11. **Потеря доступа закрывает индекс сразу, кто бы её ни обнаружил.** Загрузчик файлов сообщает о ней через `AccessIndex`. Счётчик ревизий не даёт ответу, запрошенному до отзыва, вернуть отозванный чат. Если записать отзыв не удалось, файл-метка `suspended` закрывает чтение до следующей успешной проверки.
12. **Отозванный чат сначала скрывается короткой транзакцией, затем стирается порциями.** После стирания выполняется `VACUUM`: `secure_delete` оставлял следы строк в свободной части страниц.
13. **Бот и файлы работают от имени профиля, прочитанного из индекса.** Запасного идентификатора по пути нет: в контейнерах путь у всех одинаков.
14. **Ответ владельца засчитывается по времени Telegram**, а не по времени обработки. Вопрос истекает только после того, как прочитаны накопившиеся обновления.
15. **Каждое значение JSON начинается с новой строки**, а `answer` стоит перед `question`: OMP по умолчанию обрезает строки вывода длиннее 768 байт.

16. **`sync` делает не больше одного запроса сообщений в две секунды и пережидает FloodWait.** На настоящем аккаунте серия без пауз получила FloodWait на 10 секунд, с интервалом в секунду — на 6 секунд примерно на девятом запросе. За цикл сборщик ждёт по просьбе Telegram до 120 секунд, затем завершает его с `rate_limited`. Сколько ждал, видно в `flood_wait_s`. На live и скачивание интервал не действует.

## Протокол сокетов

Одна строка JSON на запрос: `{"v":1,"op":…,"args":{…},"profile":…}`. Ответ: `{"v":1,"ok":true,"result":{…}}` или `{"v":1,"ok":false,"error":{"code","hint","retry_after_s"?}}`. Предел строки 24 КиБ, один запрос на соединение, закрытие соединения отменяет запрос.

**Файлы** (`profile` обязателен): `attachments`, `download`, `transfer` с аргументами одноимённых инструментов.

**Бот** (`profile` обязателен, это ID профиля MCP; он изолирует вопросы разных профилей на одном боте):

| Операция | Аргументы → результат |
|---|---|
| `notify` | `{op_id, label, text}` → `{status: sent\|delivery_unknown, id}` |
| `ask` | `{op_id, label, question, options}` → `{status: pending\|delivery_unknown, request_id, expires_at}` |
| `wait` | `{request_id, wait_s}` → `{status, request_id, …}`. `pending` добавляет `expires_at`; `answered` — `question`, `options`, `answer`, `answered_at`, `repeated`; прочие статусы `expired`, `delivery_unknown`, `closed` |

`answer` — `{"kind":"option","index":1,"text":"…"}` или `{"kind":"text","text":"…"}`. `op_id` — 32 шестнадцатеричных символа, его создаёт процесс MCP на каждый вызов.

## Направления и зависимости

```mermaid
flowchart TD
  C[Ядро и контракты] --> T[Telegram Client: telethon_source, setup, live]
  C --> S[Storage & Sync: index, sync, demo]
  C --> M[MCP Server: service, server, cli, doctor]
  C --> D[Media: transfer]
  C --> B[Bot: bot/*]
  C --> I[Infrastructure: Docker, CI, bench, примеры]
  T --> J[Интеграция и сквозные тесты A–E]
  S --> J
  M --> J
  D --> J
  B --> J
  I --> J
  J --> R[Пять независимых ревью] --> F[Исправления, замеры, документация, матрица]
```

Каждый файл принадлежит одному направлению. Изменения в `model`, `policy`, `source`, `backend`, `ipc`, `arguments`, `errors`, `runtime`, `tests/support` вносит только владелец интеграции.

Точки входа, которые направления предоставляют друг другу:

```python
# setup.py
async def run_init(directory: Path, *, force: bool) -> int
# live.py
class LiveBackend:  # Backend
    def __init__(self, source: Source, profile: Profile, *, include_media: bool, clock, monotonic=time.monotonic)
# index.py
class IndexBackend:  # Backend, открывает файл только на чтение
    def __init__(self, directory: Path, *, clock)
class IndexWriter: ...
def read_profile_id(directory: Path) -> str | None
def diagnose(directory: Path, now: float) -> dict[str, object]   # без имён, текстов и ID
def purge(directory: Path) -> None
# sync.py
async def run_sync(profile_dir: Path, index_dir: Path, *, watch: int | None, retention_days: int,
                   downloads: Path | None, transfer_socket: Path | None, limits: Limits, runtime: Runtime) -> int
# demo.py
def create_demo(directory: Path, now: float) -> None
# transfer.py
class TransferManager:
    def __init__(self, source: Source, profile: Profile, downloads: Path, *, limits: Limits = Limits(),
                 retention_days: int | None = None, index: AccessIndex | None = None,
                 clock=time.time, monotonic=time.monotonic)
    async def handle(self, op: str, args: dict[str, Any]) -> dict[str, Any]   # op: attachments|download|transfer
    async def serve(self, socket: Path) -> ipc.Server   # запущенный сервер с проверкой profile_id
    async def close(self) -> None
# server.py
type Port = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
def build_server(backend: Backend, *, transfer: Port | None, bot: Port | None, clock) -> mcp Server
async def run_serve(...) -> int
# bot/command.py
def add_parser(subparsers) -> None      # регистрирует `bot init`, `bot run`, `bot status`
def run(args: argparse.Namespace) -> int
```

## Этапы и готовность

| Этап | Готово, когда |
|---|---|
| 1. Вертикальный срез | MCP-клиент по stdio находит `API-314` и получает контекст 10–12; одинаковый ID в двух чатах не смешивается |
| 2. Оба режима | Один набор тестов проходит для live и indexed |
| 3. Перебои | A01–A08, B01–B06, C01–C08 |
| 4. Вложения, замеры | D01–D09, C10 с исходными числами в `bench/` |
| 5. Бот | E01–E13 с несколькими процессами MCP и заглушкой Bot API; проверка в установленных клиентах, где это возможно без аккаунта и модели |
| 6. Публикация | wheel, sdist, образы `reader` и `telegram`, CI, README, SECURITY |
