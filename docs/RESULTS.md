# Результаты приёмки v0.1

Проверено 26 декабря 2026 года на рабочем дереве до первого коммита. Все данные синтетические. **Матрица ниже не проверялась на настоящем аккаунте Telegram и настоящем боте.** После приёмки владелец прошёл `init`, `bot init` и первую загрузку на своём аккаунте; она выявила FloodWait от серии запросов без пауз. Интервала в 1 с не хватило: история загрузилась полностью, но цикл снова закончился FloodWait. Интервал увеличен до 2 с, короткий FloodWait сборщик пережидает; на реальном аккаунте это ещё не проверено. Условия каждой строки описаны в [ACCEPTANCE.md](ACCEPTANCE.md), замеры — в [bench/results](../bench/results).

## Как проверялось

| Обозначение | Что запускалось | Команда |
|---|---|---|
| Процессы | Настоящий CLI в отдельных процессах и клиент из MCP SDK по stdio, Telegram и Bot API заменены локальными имитациями | `uv run pytest` |
| Модуль | Код модуля с имитацией источника и управляемыми часами | `uv run pytest` |
| Docker | Образы ролей и образ с имитацией, без сети у reader | `uv run pytest -m docker` |
| Клиенты | Установленные OMP, Claude Code и Codex с временными настройками и локальной заглушкой модели | `uv run pytest -m clients` |
| Большой файл | Скачивание 2 ГиБ + 1 байт | `uv run pytest -m large` |

Итог последнего прогона: 777 обычных тестов, 1 большой файл, 23 Docker, 21 с настоящими клиентами. Все прошли, ruff и mypy без замечаний. CPython 3.14.5 на macOS 27.3 arm64, в контейнерах 3.14.11. Обычный прогон пропускает 45 тестов трёх последних групп: они запускаются своими командами.

## Матрица

Имена тестов указаны без `tests/test_` и `.py`.

| ID | Статус | Чем подтверждено |
|---|---|---|
| A01 | Пройдено, процессы | `e2e_read::test_read_scenario`, `core::test_initial_scope_and_admission` |
| A02 | Пройдено, процессы | `e2e_read::test_unproven_folder_closes_access`, `e2e_files::test_loss_found_by_a_file_request_closes_the_index`, `sync::test_empty_folder_is_a_success` |
| A03 | Пройдено, модуль | `telethon_source::test_dynamic_rules_are_named`, `telethon_source::test_chatlist_is_supported_and_unknown_formats_are_not` |
| A04 | Пройдено, процессы | `e2e_read::test_folder_changes` в обоих режимах |
| A05 | Пройдено, процессы | `e2e_read::test_read_scenario` в обоих режимах |
| A06 | Пройдено, процессы | `e2e_read::test_read_scenario`, `sync::test_files_contain_no_excluded_or_attachment_data` |
| A07 | Пройдено, модуль и процессы | `live::test_tampered_chat_is_dropped`, `service::test_forged_cursors_are_rejected`, `e2e_read::test_read_scenario` |
| A08 | Пройдено, модуль | `core::test_topic_classification`, `telethon_source::test_forum_topics`, `index::test_context_stays_in_the_topic` |
| B01 | Пройдено, процессы | `e2e_read::test_read_scenario` в обоих режимах |
| B02 | Пройдено, процессы | `e2e_read::test_read_scenario`, `core::test_query_boundaries` |
| B03 | Пройдено, модуль | `service::test_window_is_half_open_and_ties_are_ordered`, `live::test_window_includes_only_the_lower_bound`, `index::test_window_and_order_with_equal_timestamps` |
| B04 | Пройдено, процессы | `e2e_read::test_25_chats_are_walked_by_groups` в обоих режимах |
| B05 | Пройдено, модуль | `server::test_long_messages_stay_under_the_byte_limit`, `core::test_excerpt_keeps_match_and_whole_emoji` |
| B06 | Пройдено для сервера | `e2e_read::test_read_scenario`: текст с инструкцией возвращается как данные, действий нет. Поведение модели сервер не контролирует |
| C01 | Пройдено, процессы | `e2e_read::test_index_expires_without_verification` |
| C02 | Пройдено, модуль | `sync::test_interrupted_backfill_resumes`, `sync::test_long_pause_opens_a_gap_in_the_middle` |
| C03 | Пройдено, модуль | `sync::test_edits_and_new_restrictions`, `sync::test_deletion_needs_an_explicit_answer`, `index::test_unverified_messages_are_hidden` |
| C04 | Пройдено, процессы | `e2e_read::test_one_owner_many_readers`, `sync::test_readers_during_sync` |
| C05 | Пройдено, процессы и модуль | `e2e_read::test_flood_wait_is_visible_and_not_retried`, `live::test_cancellation_stops_all_requests` |
| C06 | Пройдено, модуль | `setup::test_complete_dialogue`, `cli::test_unexpected_failures_hide_details`. Настоящий вход не выполнялся |
| C07 | Пройдено, процессы и Docker | `e2e_read::test_serve_stops_cleanly`, `docker::test_reader_container_ends_when_its_input_closes` |
| C08 | Пройдено, процессы | `packaging::test_installed_readers_in_two_worktrees_stay_apart`: wheel без Telethon в чистом окружении, временный Git-репозиторий с двумя worktree, два профиля с одинаковыми ID сообщений, три одновременных reader, отказ в перепривязке чужого индекса, в worktree не появилось файлов. Также `e2e_read::test_two_profiles_stay_apart`, `index::test_foreign_index_is_refused` |
| C09 | Пройдено локально на arm64 | Все тесты `docker` и `packaging`. Сборка amd64 и сам CI на GitHub не запускались |
| C10 | Пройдено с имитацией Telegram | Раздел «Замеры» ниже, все 20 целей выполнены |
| D01 | Пройдено, процессы | `e2e_read::test_index_holds_text_only` |
| D02 | Пройдено, процессы | `e2e_files::test_photo_without_text_and_original_document` в обоих режимах |
| D03 | Пройдено, процессы | тот же тест, `transfer::test_missing_thumbnail_never_falls_back` |
| D04 | Пройдено, процессы и большой файл | `e2e_files::test_reads_continue_and_revocation_wins`, `transfer::test_2_gib_for_real` |
| D05 | Пройдено, модуль и процессы | `e2e_files::test_collector_outlives_reader_and_resumes_after_restart`, `transfer::test_connection_drops_continue_from_the_offset`, `transfer::test_expired_reference_is_refreshed`, `transfer::test_media_replaced_while_paused` |
| D06 | Пройдено, модуль и процессы | `transfer::test_revocation_right_before_publication`, `transfer::test_loss_recorded_by_the_collector_beats_the_last_check`, `e2e_files::test_reads_continue_and_revocation_wins` |
| D07 | Пройдено, модуль и процессы | `transfer::test_server_names_never_reach_the_path`, `transfer::test_existing_destination_is_never_replaced`, `transfer::test_quota_is_checked_while_writing`, `transfer::test_write_errors`, `e2e_files::test_cancel_removes_only_the_partial_file` |
| D08 | Пройдено, процессы | `e2e_files::test_socket_of_another_profile_is_refused`, `transfer_ipc::test_stopped_collector`, `transfer_ipc::test_process_of_another_user`, `transfer_ipc::test_only_three_operations` |
| D09 | Пройдено, Docker | `docker::test_reader_downloads_through_the_collector_socket`, `e2e_files::test_message_outside_retention_has_no_files` |
| E01 | Пройдено, процессы | `e2e_read::test_tool_sets`: 4, 7, 7 и 10 инструментов |
| E02 | Пройдено с имитацией Bot API | `bot_command::test_only_the_sender_of_the_code_is_paired`, `bot_command::test_init_in_a_real_terminal_hides_the_token`, `bot_command::test_nothing_changes_without_confirmation` |
| E03, E04 | Пройдено, процессы и клиенты | `e2e_bot::test_two_clients_answered_in_reverse_order`, пары Claude Code + Codex, OMP + Claude Code, OMP + OMP |
| E05 | Пройдено, процессы и клиенты | `e2e_bot::test_early_late_and_after_restart` |
| E06 | Пройдено, процессы | тот же тест, `e2e_bot::test_bot_outage_during_wait` |
| E07 | Пройдено, модуль и процессы | `bot_broker::test_expiry_wakes_waiters_and_removes_content`, `bot_broker::test_answers_are_kept_for_a_day_and_then_erased`, `bot_broker::test_new_owner_closes_old_questions` |
| E08 | Пройдено, процессы | `e2e_bot::test_long_wait_blocks_nothing_and_can_be_cancelled` |
| E09 | Пройдено с имитацией Bot API | `bot_broker::test_lost_send_response_is_never_repeated`, `bot_broker::test_flood_limit_leaves_no_open_question`, `bot_command::test_a_foreign_webhook_stops_the_start_and_stays` |
| E10 | Пройдено, процессы | `e2e_bot::test_bot_outage_during_wait` |
| E11 | Пройдено, процессы | `e2e_bot::test_profiles_do_not_share_questions` |
| E12 | Пройдено, процессы | `e2e_bot::test_only_the_owner_reply_counts` |
| E13 | Пройдено, клиенты | `clients::test_search_ask_wait_notify`, `clients::test_slow_codex_wait_beyond_its_documented_default`. Предел клиентов без настройки измерен отдельно, см. ниже |

## Клиенты

| Клиент | Версия | Проверено |
|---|---|---|
| OMP | 19.8.14 | Поиск, сводка, вопрос, ответ во время ожидания, `pending` и повторное ожидание, две сессии на одном процессе MCP и на разных |
| Claude Code | 2.1.358 | То же для одной сессии и в паре с другим клиентом. Разовый прогон ожидания 200 с |
| Codex | 0.180.0 | То же. Ожидание 65 с в наборе тестов, 310 с разово |
| Клиент MCP SDK | 2.4.1 | Все остальные строки матрицы |

Найдено при проверке клиентов:

- Codex 0.180.0 без настройки прерывает вызов через 300 секунд, хотя документация называет 60.
- OMP по умолчанию обрезает строки результата длиннее 768 байт и прерывает вызов через 300 секунд независимо от `timeout` в `mcp.json`. Решения описаны в [WORKFLOW.md](../examples/omp/WORKFLOW.md).
- Claude Code и Codex в неинтерактивном запуске отклоняют `tg_ask` без явного разрешения.

Скачивание файлов в настоящих клиентах не запускалось.

## Независимое ревью

Код проверяли пять ревьюеров, которые его не писали: Python, архитектура, безопасность, производительность, QA. После исправлений две повторные проверки сверили каждую находку. Утечек сообщений или файлов вне папки не найдено. Главные исправленные дефекты:

- потеря папки или аккаунта, замеченная при скачивании, не закрывала индекс до следующего цикла;
- ответ, запрошенный до отзыва чата, мог вернуть чат или опубликовать файл;
- `sync` в контейнере без `/tmp` переставал сохранять сообщения;
- при 50 активных чатах загрузка истории не продвигалась;
- ошибочно спешащие часы приводили к незаметной потере истории;
- своевременный ответ владельца пропадал, если бот был выключен в момент истечения вопроса.

## Замеры

Linux arm64 в контейнере Docker Desktop, ограниченном 2 CPU и 4 ГиБ RAM; хост — Mac с 14 ядрами и 36 ГиБ. CPython 3.14.11, SQLite 3.46.1. 100 000 синтетических сообщений в 25 чатах за 14 дней, seed 20261226. Исходные числа: [полный прогон с пятиминутным простоем](../bench/results/full-linux-aarch64.md) и [повтор после ускорения очистки](../bench/results/after-cleanup-fix-linux-aarch64.md). Команда: `.venv/bin/python bench/run.py --no-docker`.

| Метрика | Цель | Факт |
|---|---|---|
| Старт до `tools/list`, p95 | 1500 мс | 341 мс |
| Пиковая память reader | 120 МиБ | 82 МиБ |
| Пиковая память live вместе с имитацией Telegram | 160 МиБ | 88 МиБ |
| `tg_recent`, p95 | 100 мс | 1,8 мс |
| `tg_context`, p95 | 100 мс | 2,5 мс |
| `tg_search`, частый / редкий / пустой, p95 | 200 мс | 2,6 / 2,3 / 1,6 мс |
| `tg_search`, худший случай на текстах по 4 КБ, p95 | 200 мс | 65 мс |
| `tools/list`, 4 / 10 инструментов | 12 288 байт | 3 501 / 6 720 байт |
| Текст обычной сводки | 8 192 байта | 5 352 байта |

| Процесс | CPU за 5 минут простоя | Память |
|---|---|---|
| reader | 0,00 с | 81 МиБ |
| `sync --watch 300`, включая около 114 МиБ имитации Telegram | 0,09 с | 159 МиБ |
| `bot run` | 0,05 с | 47 МиБ |
| `bot run`, 32 одновременных ожидания в течение минуты | 0,03 с | 48 МиБ |

- **Рост памяти reader** за 1000 вызовов: 0,3 МиБ. Больше всего занимает сам MCP SDK: после импорта процесс уже держит 81 МиБ.
- **Сеть:** reader не открывает IP-соединений, live не обращается к Telegram до первого чтения. Вызов `tg_recent` или `tg_search` в live — 10 запросов, цикл `sync` на 25 чатов — 38.
- **Удаление чата** с 50 000 сообщений: для чтения он исчезает за 0,04–0,45 с, полное стирание занимает 2,6 с.
- **Сокращение срока хранения с 14 до 1 суток:** 58,4 → 3,7 МБ. Первый прогон показал 54 с без уменьшения файла; после исправления 6,4 с.
- **Возврат после 48 часов без сети:** все 100 000 сообщений перепроверяются за 20 циклов, около 1,7 часа при `--watch 300`. До перепроверки они скрыты.
- **Размеры:** wheel 110 КБ; чистая установка 30 МБ, с Telegram 38 МБ, почти половина базовой — `cryptography`, зависимость MCP SDK. Образы reader и bot 299 МБ, telegram 320 МБ. Запуск reader в Docker: p95 474 мс по пяти запускам на Mac.

Это имитация Telegram без сетевых задержек, поэтому числа live показывают только собственные затраты сервера.


## Не проверено

- Настоящий Telegram: длительная работа, частота FloodWait, скорость скачивания. С 25 чатами цикл `sync` делает около 38 запросов, с 200 чатами около 213; допускает ли это Telegram, без аккаунта сказать нельзя.
- Настоящий Bot API: доставка вопросов и ответов, поведение после суток без связи.
- Ожидание полные 1800 секунд.
- Linux вне контейнера, архитектура amd64, запуск CI на GitHub.
- Доступ из-под другого пользователя ОС проверен подменой UID, а не вторым аккаунтом.

## Известные ограничения

- В одном чате больше 20 совпадений в одну и ту же секунду нельзя просмотреть полностью: 20 — максимальный `limit`.
- Если потерю доступа обнаружил только `sync`, идущее скачивание остановится при своей следующей проверке, не позже чем через минуту и всегда до публикации файла.
- Один профиль может держать до 32 одновременных `tg_wait`, все профили вместе — до 96. Сверх этого бот сразу отвечает `rate_limited`.
- После перезапуска сборщика статус завершённой загрузки доступен только после нового `tg_download`; готовый файл повторно не скачивается.
- При смешанной группе из восьми личных чатов в live последний может попасть в пропуски `budget`: проверка защиты каждого личного чата стоит отдельного запроса, а предел — 16 на вызов.
