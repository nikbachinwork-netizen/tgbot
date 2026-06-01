# tgbot — репутация + музыкальный рекомендатель

## Запуск

```bash
pip install -r requirements.txt
python bot.py
```

Токен берётся из `config.py` (переменная `BOT_TOKEN`).  
Опционально: создай `.env` с `BOT_TOKEN=...` и обнови `config.py` на `python-dotenv`.

## Добавить человека

1. В `profiles.py` → `PROFILES` добавь новый ключ с `name`, `vibe`, `tracks`.
2. В `profiles.py` → `USERS` добавь `"tg_username": "ключ"` или `числовой_id: "ключ"`.

## Команды

| Команда | Описание |
|---|---|
| `/recommend` | Случайный трек для тебя |
| `/recommend <имя>` | Трек для конкретного человека |
| `/profile [имя]` | Профиль вкуса |
| `/whoami` | Под каким профилем замаплен |
| `/people` | Список всех людей |
| `/rep` | Репутация |
| `/top` | Топ репутации |
