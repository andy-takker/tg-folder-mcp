# Docker

Docker не обязателен. Он пригодится, если вы хотите держать сессию Telegram подальше от агента или и так запускаете всё в контейнерах. Каждый образ запускает ту же команду `tg-folder`, что и обычная установка.

В контейнерах вместо `setup` и `start` используются [отдельные части](commands.md#отдельные-части), и все пути вы указываете сами.

> Образы проверены на arm64 и amd64 с имитацией Telegram, на настоящем аккаунте не проверялись.

## Соберите образы

Готовых образов нет. Склонируйте репозиторий и соберите их:

```sh
git clone https://github.com/andy-takker/tg-folder-mcp
cd tg-folder-mcp
docker build --target reader -t tg-folder:reader .
docker build --target telegram -t tg-folder:telegram .
docker build --target bot -t tg-folder:bot .
```

| Образ | Что внутри | Для чего |
|---|---|---|
| `reader` | базовый пакет | `serve --mode indexed` |
| `telegram` | базовый пакет и Telethon | `init`, `sync`, `serve --mode live` |
| `bot` | базовый пакет и HTTP-клиент | `bot init`, `bot run` |

Все команды ниже запускаются с одинаковой защитой: файловая система только для чтения, без привилегий, с вашим ID пользователя.

```sh
SAFE="--rm --read-only --cap-drop=ALL --security-opt=no-new-privileges --user $(id -u):$(id -g)"
P="$HOME/.local/share/tg-folder-docker/work"
```

В zsh (это стандартный shell в macOS) вместо `$SAFE` пишите `${=SAFE}`.

## Вход

Этой команде нужен терминал. Об аккаунте и папке она спрашивает так же, как [`setup`](setup.md#5-пройдите-диалог-setup), но бота не подключает.

Последний вопрос — числовой ID вашего бота. Введите его, чтобы агент не читал чат с ботом. ID — это число до двоеточия в токене бота. Вводите только число, не весь токен. Если бота нет, нажмите Enter.

```sh
mkdir -p -m 700 "$P/private"
docker run -it $SAFE -v "$P/private:/private" tg-folder:telegram init --profile /private
```

## Сборщик и читатель

```sh
mkdir -p -m 700 "$P/index"
docker run $SAFE -v "$P/private:/private" -v "$P/index:/index" \
  tg-folder:telegram sync --profile /private --index /index --watch 300
```

Читатель получает индекс только для чтения и работает без сети. Эту команду запускает MCP-клиент:

```sh
docker run -i $SAFE --network none -v "$P/index:/index:ro" \
  tg-folder:reader serve --mode indexed --index /index
```

Не добавляйте `-t`: терминал ломает протокол. Порты наружу не открываются.

В конфигурации клиента нет shell, поэтому все аргументы нужно расписать: команда `docker`, а дальше `run`, `-i`, `--rm` и остальные — отдельными элементами `args`. Вместо `$P` укажите полный путь, вместо `$(id -u)` — число.

## Скачивание файлов и бот

Для того и другого нужен Unix-сокет в общем **именованном томе**. Примонтировать обычный каталог в Docker Desktop для macOS не получится: сокет не проходит с Mac внутрь виртуальной машины Linux. Поэтому запускайте либо обе стороны в контейнерах, либо обе без них.

Новый том принадлежит не вашему пользователю. Подготовьте его один раз. Не убирайте `:nocopy` ни здесь, ни в командах ниже: без него Docker вернёт пустому тому прежнего владельца, и сокет будет отклонён.

```sh
docker volume create tg-folder-run
docker run --rm --user 0:0 --entrypoint /bin/sh -v tg-folder-run:/run/tg-folder:nocopy tg-folder:reader \
  -c "chown $(id -u):$(id -g) /run/tg-folder && chmod 700 /run/tg-folder"
```

Сборщик с доступом к файлам:

```sh
mkdir -p -m 700 "$P/downloads"
docker run $SAFE -v "$P/private:/private" -v "$P/index:/index" -v "$P/downloads:/downloads" \
  -v tg-folder-run:/run/tg-folder:nocopy tg-folder:telegram sync --profile /private --index /index \
  --watch 300 --downloads /downloads --transfer-socket /run/tg-folder/files.sock
```

Читатель:

```sh
docker run -i $SAFE --network none -v "$P/index:/index:ro" -v tg-folder-run:/run/tg-folder:nocopy \
  tg-folder:reader serve --mode indexed --index /index --transfer-socket /run/tg-folder/files.sock
```

`tg_transfer` возвращает путь относительно `/downloads`, на вашей машине это `$P/downloads`. Контейнер читателя самих файлов не видит.

Боту нужен выход в сеть. Если сборщик не должен иметь доступа к сокету бота, подготовьте для него отдельный том так же. `bot init` подключает бота, но не скрывает чат с ним: для этого и нужен вопрос в `init`.

```sh
mkdir -p -m 700 "$P/bot"
docker run -it $SAFE -v "$P/bot:/state" tg-folder:bot bot init --state /state
docker run $SAFE -v "$P/bot:/state" -v tg-folder-run:/run/tg-folder:nocopy \
  tg-folder:bot bot run --state /state --socket /run/tg-folder/bot.sock
```

Читателю добавьте `--bot-socket /run/tg-folder/bot.sock --bot-label my-project`.

## Важные мелочи

- `-e TG_FOLDER_LOG=json` переводит лог `sync` и `bot run` в JSON. Поля описаны в разделе [«Логи»](running.md#логи).
- Блокировка сессии действует между контейнерами, только если они монтируют один и тот же каталог `private` на одной машине. Никогда не копируйте сессию на другой хост.
- Монтируйте только каталоги, показанные здесь. Не монтируйте домашний каталог, исходники и сокет Docker.
- Любой, кто может запускать контейнеры, может прочитать эти каталоги. Агент с доступом к Docker — тоже.
