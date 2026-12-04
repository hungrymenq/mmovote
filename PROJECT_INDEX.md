# MMOVote — карта проекта

MMOVote — Telegram-бот для работы с голосами MMOTOP и промокодами Rebirth. При новой задаче начните с нужного потока ниже, затем проверьте правила проекта в [AGENTS.md](AGENTS.md). Настройка и обслуживание описаны в [README.md](README.md).

## Стек и запуск

- **Python 3.10+**. Версии зависимостей зафиксированы для окружения Python 3.11 в [requirements.txt](requirements.txt) и [requirements.lock.txt](requirements.lock.txt).
- **Pyrogram и TgCrypto** обслуживают Telegram. **asyncio и APScheduler** запускают фоновые задачи по московскому времени.
- **Selenium и Chrome/Chromium** работают с веб-страницами. **Requests** используется для сетевых запросов, **Pillow** — для изображений. **psutil** помогает контролировать процессы.
- **SQLite** хранит аккаунты, очередь и результаты. **cryptography** используется для шифрования паролей. [config.py](config.py) загружает настройки из `.env`. Образец настроек находится в [.env.example](.env.example).

Перед первым запуском скопируйте [.env.example](.env.example) в `.env` и заполните настройки Telegram. На Windows запуск проходит по цепочке [run_local.bat](run_local.bat) → [run.bat](run.bat) → [watchdog.py](watchdog.py) → [main.py](main.py). Запускатель подготавливает виртуальное окружение, `watchdog.py` следит за процессом бота, а `run_local.bat` выводит живой журнал в консоль. Для остановки нажмите `Ctrl+C`. На Linux из подготовленного окружения можно запустить `python -B watchdog.py`.

Локальные проверки запускаются из корня проекта в PowerShell.

```powershell
.\venv\Scripts\python.exe -B -m unittest discover -s tests -v
.\venv\Scripts\python.exe -m pip check
```

Тесты в `tests/` используют временную SQLite и подставные клиенты. Проверки запускателя также запускают тестовые процессы. [vote_now.py](vote_now.py) — отдельная команда рабочего запуска голосования.

## Важные папки

```text
bot/       Меню, команды, отчёты и статусы в Telegram
engine/    Работа с браузером для MMOTOP и форм Rebirth
db/        Схема SQLite, запросы, очередь и восстановление задач
services/  Запуск операций, подготовка подключений и состояние сервиса
utils/     Сеть, разбор истории, сбор промокодов, журнал и обслуживание
tests/     Локальные проверки логики и регрессий
```

Рабочие данные находятся в `mmovote.db`, а резервные копии — в `backups/`. Основной журнал — `logs/mmovote.log`. Для диагностики запуска смотрите `logs/watchdog.log` и `logs/worker_*.log`.

## Основные потоки данных

| Задача | Куда смотреть |
| --- | --- |
| Запуск и расписание | [main.py](main.py) поднимает SQLite и Telegram, восстанавливает задачи и регистрирует расписание. [watchdog.py](watchdog.py) контролирует живость процесса, [utils/runtime_health.py](utils/runtime_health.py) обновляет отметку живости, [utils/logging_setup.py](utils/logging_setup.py) настраивает журнал. |
| Голосование и статусы | Плановый запуск из [main.py](main.py) и ручной из [bot/handlers.py](bot/handlers.py) сходятся в [services/batch_voting.py](services/batch_voting.py). [services/voting.py](services/voting.py) ведёт операцию аккаунта, [engine/voter.py](engine/voter.py) работает со страницей, [db/models.py](db/models.py) сохраняет результат. [db/runtime.py](db/runtime.py) ведёт очередь и защищает от повторной отправки. |
| Сверка и отчёт | Фоновая сверка начинается в [main.py](main.py), ручная — в [bot/handlers.py](bot/handlers.py). [utils/mmotop_history.py](utils/mmotop_history.py) сопоставляет историю MMOTOP с записями SQLite. [bot/vote_reports.py](bot/vote_reports.py) обновляет дневной список, [bot/manual_vote_status.py](bot/manual_vote_status.py) — сообщение ручного запуска. |
| Подключения | [services/proxy_pool.py](services/proxy_pool.py) отвечает за подготовку пула. [utils/proxy.py](utils/proxy.py) выполняет сетевые проверки, [utils/proxy_budget.py](utils/proxy_budget.py) ограничивает их длительность и количество. |
| Промокоды Rebirth | [utils/discord_parser.py](utils/discord_parser.py) собирает коды и ссылки из Discord. [engine/promo_voter.py](engine/promo_voter.py) проверяет и заполняет формы. Результаты сохраняются в SQLite, а [bot/handlers.py](bot/handlers.py) показывает ход активации. |
| Администрирование | [bot/operations.py](bot/operations.py) показывает состояние сервиса и ручной разбор отправок. [utils/maintenance.py](utils/maintenance.py) обслуживает резервные копии и архив технических событий. |

В БД `task_queue` хранит состояние операций, `votes` — попытки и результаты отправок, `vote_confirmations` — подтверждения. При изменениях в отчётах проверяйте, из какой таблицы берётся показатель. Для сроков сверки смотрите [services/vote_timing.py](services/vote_timing.py), для распознавания ошибок страницы — [services/login_guard.py](services/login_guard.py).
