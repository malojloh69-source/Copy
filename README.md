# Сборка · Telegram Mini App

Подтверди Telegram-аккаунт, проверь референс через свою сессию, опиши задачу и скачай ZIP с исходниками. FastAPI в `main.py` обслуживает страницы из `public/` и API приложения.

## Деплой на Bothost

1. Создай Telegram-бота в [@BotFather](https://t.me/BotFather) и открой создание нового бота на Bothost. Если репозиторий приватный, сначала [подключи доступ на чтение](https://bothost.ru/docs/git-repository-access).
2. В мастере Bothost укажи токен от BotFather в поле **Bot Token**, URL этого репозитория и ветку `main`. Включи **Использовать домен** и **Использовать собственный Dockerfile**. Укажи внутренний порт `3000`. Корневой `Dockerfile` установит зависимости на Python 3.12 и запустит `main.py`.
3. Запусти деплой. При запуске сервер слушает `0.0.0.0` на порту из `PORT` и устанавливает кнопку **Открыть** в меню Telegram-бота. Для проверки готовности сервера открой `/healthz` на назначенном HTTPS-домене.
4. Открой чат с ботом, нажми **Запустить**, затем **Открыть**. При первом входе нажми **Подтвердить аккаунт**, возьми одноразовый код привязки из логов Bothost и введи его в Mini App. Код действует 20 минут. Если срок истёк, перезапусти приложение для получения нового кода.

| Параметр | Откуда берётся |
| --- | --- |
| `BOT_TOKEN` | Bothost передаёт его из поля **Bot Token** |
| `PORT` | Bothost передаёт внутренний порт, по умолчанию используется `3000` |
| HTTPS-адрес | Из `DOMAIN` или стандартного адреса по `BOT_ID` |
| Telegram ID владельца | Из подписанных данных Telegram при первой привязке |
| API-ключ OpenAI | Вводится владельцем прямо в Mini App |

Привязка владельца сохраняется в `/app/data/owner.sqlite3` между запусками. При заданном `OWNER_TELEGRAM_ID` приложение сразу использует этот ID. `PUBLIC_URL` можно задать для явного переопределения адреса. Для проверки ботов от своего имени отдельно подключи личную сессию Telegram.

[Веб-приложения и домены](https://bothost.ru/docs/web-apps-domains) · [Порты](https://bothost.ru/docs/domains-and-ports) · [Переменные окружения](https://bothost.ru/docs/environment-variables) · [Постоянные данные](https://bothost.ru/docs/database-storage)

## Проверка через личную сессию Telegram

1. Получи `TELEGRAM_API_ID` и `TELEGRAM_API_HASH` в разделе **API development tools** на [my.telegram.org](https://my.telegram.org/). Задай эти значения в локальном `.env`.
2. Установи зависимости из `requirements.txt` и запусти `python main.py --create-telegram-session` в терминале на своём устройстве. Войди в тот Telegram-аккаунт, из которого открываешь Mini App.
3. В Bothost добавь `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` и полученную `SESSION_STRING` как переменные бота. Пересобери приложение. Строка сессии даёт доступ к аккаунту, держи её в настройках своего хостинга.
4. В Mini App открой **Проверить референс через мой Telegram**. Укажи `@username` или ссылку `t.me` в референсе или задаче и нажми **Найти бота или Mini App**.
5. Помощник покажет профиль, команды и ссылку на найденный Mini App. Кнопка **Отправить /start от моего аккаунта** отправит одну команду и покажет новые ответы и подписи кнопок. Для просмотра экранов нажми **Открыть Mini App** или открой меню в чате бота.

Данные проверки показываются владельцу в Mini App. OpenAI получает твою задачу, описание нужного поведения и ссылку из формы. Опиши сценарии, которые хочешь реализовать в новом боте.

[StringSession на Bothost](https://bothost.ru/docs/telegram-userbot-setup) · [Ссылки на Mini App](https://core.telegram.org/api/bots/webapps)

## Локальный запуск в Docker

Скопируй `.env.example` в `.env` и заполни `BOT_TOKEN` и `PUBLIC_URL`. Направь HTTPS-прокси или туннель на порт `3000`.

```bash
docker build -t telegram-miniapp .
docker run --rm --env-file .env telegram-miniapp python main.py --setup-menu
docker run --rm --env-file .env -e PORT=3000 -p 3000:3000 -v telegram-miniapp-data:/app/data telegram-miniapp
```

Файл `.env` передаётся при запуске. Привязка владельца сохраняется в томе `telegram-miniapp-data`.

## Локальный запуск

Нужны Python 3.11+ и публичный HTTPS-адрес для Telegram. Скопируй `.env.example` в `.env` и заполни `BOT_TOKEN` и `PUBLIC_URL`. Направь HTTPS-прокси или туннель на порт приложения.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python main.py --setup-menu
python main.py
```

В PowerShell команда активации — `.venv\Scripts\Activate.ps1`. При локальном запуске привязка владельца сохраняется в `data/owner.sqlite3`.

## OpenAI и генерация

1. Создай [API-ключ OpenAI](https://platform.openai.com/api-keys). Доступ к моделям и баланс определяются проектом в OpenAI Platform.
2. Введи ключ в Mini App и нажми **Загрузить модели**. Можно выбрать модель из списка или ввести её ID вручную, например `gpt-6.2-sol`.
3. Укажи уровень размышления. GPT-6.2 Sol поддерживает `low`, `medium`, `high`, `xhigh` и `max`. **По умолчанию** использует настройки выбранной модели. Если OpenAI отклонит уровень, приложение покажет ошибку.
4. Опиши задачу и при желании добавь `@username` или ссылку `t.me/имя_бота/имя_приложения`. Если важны ответы бота или экраны Mini App, добавь описание нужных функций в форму.
5. Скачай ZIP с кодом и инструкцией. В результатах указан идентификатор модели из ответа OpenAI.

Ключ OpenAI, активные сессии и ZIP хранятся в памяти одного процесса. Сессия действует до четырёх часов, ZIP доступен 30 минут. Запуск задачи может расходовать баланс OpenAI.

[Telegram Mini Apps](https://core.telegram.org/bots/webapps) · [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) · [Уровни размышления OpenAI](https://developers.openai.com/api/docs/guides/reasoning)
