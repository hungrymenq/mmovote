# Архитектурный индекс MMOVote

Карта отражает файлы текущей рабочей копии. Для быстрого старта используйте [PROJECT_INDEX.md](PROJECT_INDEX.md), для правил работы с проектом — [AGENTS.md](AGENTS.md).

## 1. ГЛОБАЛЬНЫЕ ТОЧКИ ВХОДА

| Файл | Роль |
| --- | --- |
| [run_local.bat](run_local.bat) | Обычный запуск на Windows с живыми логами в консоли. Передаёт управление `run.bat`. |
| [run.bat](run.bat) | Подготавливает окружение и вызывает `watchdog.py`. Для штатной остановки используйте `Ctrl+C` в этом окне. |
| [watchdog.py](watchdog.py) | `main()` создаёт контролирующий процесс. `Supervisor.run()` запускает бот, отслеживает живость и перезапускает его при сбое. `HeartbeatMonitor.inspect()` проверяет таймауты. |
| [main.py](main.py) | `main()` получает блокировку процесса. `start_bot_async()` инициализирует SQLite, восстанавливает очередь, запускает Telegram и планировщик МСК. `scheduled_vote()`, `verify_votes()` и `run_promo_activation_scheduled()` — входы фоновых задач. |
| [vote_now.py](vote_now.py) | `main()` — отдельный ручной запуск голосования из терминала. Это рабочая команда с обращениями к сайту. |
| [config.py](config.py) | Общие настройки. `_env_bool()` и `_env_int()` читают типизированные значения, файл `.env.example` служит образцом. |

## 2. КАРТА МОДУЛЕЙ

### Telegram · `bot/`

| Файл | Роль и ключевые функции |
| --- | --- |
| [handlers.py](bot/handlers.py) | Создание клиента, регистрация команд и меню. `create_app()`, `setup_handlers()`, `start_voting()`, `_sync_check_vote_history()`, `run_promo_activation_task()`. |
| [vote_reports.py](bot/vote_reports.py) | Дневной список по аккаунтам и его обновление. `report_rows()`, `render_report()`, `refresh_report()`, `publish_vote_updates()`. |
| [manual_vote_status.py](bot/manual_vote_status.py) | Исходное сообщение ручного запуска, завершение и восстановление статуса. `remember_start()`, `finish_status()`, `restore_statuses()`. |
| [operations.py](bot/operations.py) | Экран состояния сервиса, подписки и ручной разбор отправок. `operations_callback()`, `handle_payment_amount()`. |

### Браузер · `engine/`

| Файл | Роль и ключевые функции |
| --- | --- |
| [voter.py](engine/voter.py) | `VoteEngine` управляет браузером и сессиями MMOTOP. Внешние входы — `login()`, `vote()`, `run_account()`, `run_all_active()` и `close()`. |
| [promo_voter.py](engine/promo_voter.py) | `PromoVoterEngine` проверяет и заполняет формы Rebirth. `inspect_promo_form()`, `submit_promo()`, `create_engine()`. `MultiPromoVoterEngine` управляет несколькими браузерами для промокодов. |

### Сервисы · `services/`

| Файл | Роль и ключевые функции |
| --- | --- |
| [batch_voting.py](services/batch_voting.py) | `run_batch()` обрабатывает пачку аккаунтов с ограничением параллельности и публикует прогресс. |
| [voting.py](services/voting.py) | `run_vote()` проверяет состояние аккаунта, получает задачу из SQLite и сохраняет результат работы движка. |
| [proxy_pool.py](services/proxy_pool.py) | `prepare_proxy_pool()` подготавливает подключения, `safe_group_count()` считает группы, доступные по правилам проекта. |
| [vote_timing.py](services/vote_timing.py) | `history_check_time()`, `next_history_slot()` и `next_vote_slot()` вычисляют время проверок и запусков. |
| [login_guard.py](services/login_guard.py) | `login_page_error()` классифицирует страницы ошибок входа. Константы описывают причины остановки на форме. |
| [health.py](services/health.py) | `verification_health()` собирает показатели сверки и подготовки подключений для админки. |

### Хранение · `db/`

| Файл | Роль и ключевые функции |
| --- | --- |
| [models.py](db/models.py) | Схема и запросы SQLite, аккаунты, пользователи, голоса, прокси, промокоды и настройки. `init_db()`, `get_db()`, `get_active_accounts()`, `save_vote_result()`, `confirm_vote()`, `defer_vote_check()`. |
| [runtime.py](db/runtime.py) | Миграции и очередь задач. `migrate_runtime()`, `claim_task()`, `begin_send()`, `finish_task()`, `recover_tasks()`. |

### Общие инструменты · `utils/`

| Файл | Роль и ключевые функции |
| --- | --- |
| [proxy.py](utils/proxy.py) | Разбор формата адресов и сетевые проверки. `parse_proxy()`, `check_proxy()`, `resolve_and_verify_proxy()`. |
| [proxy_budget.py](utils/proxy_budget.py) | Общие пределы времени и числа проверок. `ProxyBudget`, `proxy_budget_scope()`. |
| [mmotop_history.py](utils/mmotop_history.py) | Чтение таблицы истории и сопоставление с отправками. `parse_vote_history_rows()`, `match_votes_to_history()`. |
| [account_errors.py](utils/account_errors.py) | `account_error_status()` определяет, меняет ли ошибка состояние аккаунта. |
| [discord_parser.py](utils/discord_parser.py) | Сбор пар «код и ссылка» и подготовка активации Rebirth. `check_discord_promos()`, `get_ready_promo_forms()`, `maybe_start_promo_activation()`. |
| [gemini_ocr.py](utils/gemini_ocr.py) | `extract_promo_from_image()` распознаёт промокод на изображении. |
| [logging_setup.py](utils/logging_setup.py) | `setup_logging()` настраивает журналы и вывод в консоль. `NonBlockingConsoleHandler` ставит строки в очередь, чтобы ожидание вывода не задерживало работу бота. |
| [runtime_health.py](utils/runtime_health.py) | `HeartbeatWriter` и `run_with_heartbeat()` обновляют отметку живости процесса. |
| [process_lock.py](utils/process_lock.py) | `BotProcessLock`, `vote_lock_owner_is_alive()` и `task_owner_is_alive()` проверяют владельцев блокировок и задач. |
| [maintenance.py](utils/maintenance.py) | `backup_database()`, `restore_backup()` и `daily_maintenance()` обслуживают SQLite и резервные копии. |
| [key_backup.py](utils/key_backup.py) | `backup_key()` отдельно сохраняет резервную копию ключа шифрования. |

Файлы `__init__.py` обозначают пакеты Python.

## 3. КРИТИЧЕСКИЕ ЗОНЫ

- **Прокси.** Начинайте с [proxy.py](utils/proxy.py), [proxy_budget.py](utils/proxy_budget.py) и [proxy_pool.py](services/proxy_pool.py). Хранение статусов и резервов находится в [db/models.py](db/models.py).
- **Selenium.** Создание и закрытие браузеров сосредоточены в [engine/voter.py](engine/voter.py) и [engine/promo_voter.py](engine/promo_voter.py). Изменения затрагивают голосование, сверку истории и промокоды.
- **Блокировки.** В [bot/handlers.py](bot/handlers.py) находятся `voting_lock`, `voting_in_progress`, `voting_cancel_requested` и `promo_activation_in_progress`. `mmovote_voting.lock` координирует расписание, Telegram и терминал между процессами. Проверка владельца описана в [utils/process_lock.py](utils/process_lock.py).
- **Повторы и подтверждения.** Очередь `task_queue` хранит состояние операции, `votes` — попытки и результаты отправки, `vote_confirmations` — подтверждения по истории. При потере ответа после отправки запись должна сохраниться для сверки. Проверьте этот сценарий перед изменением очереди.

## 4. СЛОЖНЫЕ ЗАВИСИМОСТИ

1. Telegram и APScheduler работают в одном цикле `asyncio`. Плановый и ручной запуск сходятся в `run_batch()`. Функция ограничивает параллельность и вызывает синхронный `run_vote()` через `asyncio.to_thread()`. Selenium и длительные сетевые вызовы должны оставаться вне цикла Telegram.
2. Фоновая сверка в `verify_votes()` тоже переносит чтение сайта в поток. Разбор истории и запись подтверждения идут до обновления отчёта через Telegram. Сбой Telegram следует рассматривать отдельно от результата отправки в SQLite.
3. `get_db()` выдаёт подключение SQLite для текущего потока. Выполнение в другом потоке должно получать своё подключение. Очередь переживает перезапуск благодаря сохранённым состояниям и проверке владельца.
4. Сбор промокодов связывает Discord, браузер, SQLite и Telegram. Планировщик координирует этапы, а операции браузера выполняются в рабочих потоках.

## 5. ИНСТРУКЦИЯ ДЛЯ БУДУЩИХ АГЕНТОВ

- Перед изменением **очереди, миграций или повторной отправки** прогоните [test_runtime.py](tests/test_runtime.py), [test_history_safety.py](tests/test_history_safety.py) и [test_account_lifecycle.py](tests/test_account_lifecycle.py). Проверяйте сценарии с временной SQLite и восстановлением задачи.
- Перед изменением **расписания, блокировок, прокси или отмены** прогоните [test_vote_timing.py](tests/test_vote_timing.py), [test_login_pause.py](tests/test_login_pause.py), [test_proxy_recovery.py](tests/test_proxy_recovery.py) и [test_proxy_admin_limits.py](tests/test_proxy_admin_limits.py).
- Перед изменением **запускателя, консоли, обновления или интерфейса ручного запуска** прогоните [test_watchdog.py](tests/test_watchdog.py), [test_console_logging.py](tests/test_console_logging.py), [test_safe_update.py](tests/test_safe_update.py) и [test_manual_vote_status.py](tests/test_manual_vote_status.py).
- После связанных изменений запустите весь локальный набор. В PowerShell из корня проекта используется `.\venv\Scripts\python.exe -B -m unittest discover -s tests -v`. Для проверки используйте тестовые данные и подставные клиенты.
- Перед коммитом сверяйте `git status` и список файлов в индексе Git. Рабочая SQLite, сессии Telegram, `.env`, профили Chromium, журналы и резервные копии хранятся локально. Шаблон настроек находится в [.env.example](.env.example).
