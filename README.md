# tg-lead-parser

Парсер заявок «ищу мастера» (маникюр / педикюр / эпиляция / ресницы и брови)
в Telegram-чатах. Найденные сообщения алертом уходят в Bot API.

## Запуск

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # заполнить TG_API_ID, TG_API_HASH, ALERT_BOT_TOKEN, ALERT_TARGET_USER_ID
# первый запуск авторизует технический аккаунт (сессия: data/telethon_tech.session)
.venv/bin/python -m src.main   # один проход по чатам из config/chats.json
```

Постоянный запуск (cron/launchd) — следующим этапом.

## Добавление чатов ботом

Отдельный процесс, работает постоянно рядом с парсером:

```bash
.venv/bin/python -m src.chat_intake_bot
```

Перешлите боту ссылку на чат/канал/топик или приглашение `https://t.me/+...` —
он покажет данные на проверку, и запись в `config/chats.json` появится
только после кнопки «✅ Добавить». Команды: `/list`, `/pending`, `/cancel`.