import asyncio
import re
import unicodedata
from difflib import SequenceMatcher
import json
import logging
import os
import random
import shutil
import tempfile
from datetime import datetime, timedelta, timezone

import yt_dlp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand, CallbackQuery, FSInputFile,
    InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from groq import AsyncGroq

from config import BOT_TOKEN
from aiogram import BaseMiddleware
from database import (
    init_db, get_reputation, change_reputation, get_top,
    get_used_question_ids, mark_question_used, reset_used_questions,
    increment_prayer, get_prayer_top, get_prayer_total,
    get_user_by_username, register_user,
    save_message, get_messages_for_range, count_messages_for_range,
)
from profiles import PROFILES, USERS
from questions import QUESTIONS

logging.basicConfig(level=logging.INFO)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class IQState(StatesGroup):
    waiting_for_answer = State()


class UserTrackerMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user and not user.is_bot:
            register_user(user.id, user.username or "", user.full_name)
        return await handler(event, data)


class MessageSaverMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        text = getattr(event, "text", None)
        user = getattr(event, "from_user", None)
        chat = getattr(event, "chat", None)
        if text and user and not user.is_bot and chat and not text.startswith("/"):
            ts = int(event.date.timestamp()) if event.date else int(datetime.now(timezone.utc).timestamp())
            save_message(chat.id, user.id, user.full_name, text, ts)
        return await handler(event, data)




def _normalize_answer(value: str) -> str:
    """Нормализует ответ: регистр, ё/е, пунктуация и лишние пробелы."""
    value = unicodedata.normalize("NFKC", value).lower().replace("ё", "е")
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def _answer_matches(user_answer: str, accepted_answers: list[str]) -> bool:
    """Сверяет ответ с вариантами, допуская небольшие опечатки в словах."""
    candidate = _normalize_answer(user_answer)
    if not candidate:
        return False

    for answer in accepted_answers:
        expected = _normalize_answer(answer)
        if candidate == expected:
            return True
        # Учитываем пропущенные/перепутанные буквы, но не принимаем короткие
        # и числовые ответы по приблизительному совпадению.
        if candidate.isdigit() or expected.isdigit() or min(len(candidate), len(expected)) < 5:
            continue
        ratio = SequenceMatcher(None, candidate, expected).ratio()
        max_len = max(len(candidate), len(expected))
        if ratio >= (0.82 if max_len < 12 else 0.88):
            return True
    return False

_noflood_chats: set[int] = set()
_NOFLOOD_ALLOWED = frozenset({"/pray", "/prays", "/top", "/recommend", "/dota"})


class NoFloodMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        text = (getattr(event, "text", None) or "").strip()
        username = (getattr(getattr(event, "from_user", None), "username", None) or "").lower()
        chat_id = getattr(getattr(event, "chat", None), "id", None)

        if text == "!noflood" and username == "nokein":
            if chat_id in _noflood_chats:
                _noflood_chats.discard(chat_id)
                await event.reply("🔔 Noflood выключен.")
            else:
                _noflood_chats.add(chat_id)
                await event.reply(f"Комендантский час. {E_CAT}", parse_mode="HTML")
            return

        if chat_id in _noflood_chats and text.startswith("/"):
            cmd = text.split()[0].split("@")[0].lower()
            if cmd not in _NOFLOOD_ALLOWED:
                return

        return await handler(event, data)


# Последний выданный трек на ключ профиля — чтобы не повторялся подряд
_last_track: dict[str, str] = {}

# Кастомные эмодзи из пака pack7334
E_RIGHT = '<tg-emoji emoji-id="5251755537032323097">👉</tg-emoji>'
E_LEFT  = '<tg-emoji emoji-id="5251729067148878594">👈</tg-emoji>'
E_CAT   = '<tg-emoji emoji-id="5251512759710950300">🙀</tg-emoji>'

_IMMUNE = {"nokein"}  # username без @


def _rep_change(user_id: int, username: str, full_name: str, delta: int) -> tuple[int, bool]:
    """Изменяет репутацию. Если пользователь защищён — всегда +100. Возвращает (new_rep, was_immune)."""
    if username.lower() in _IMMUNE:
        return change_reputation(user_id=user_id, username=username, full_name=full_name, delta=100), True
    return change_reputation(user_id=user_id, username=username, full_name=full_name, delta=delta), False


# --------------- ымузыкальные хелперы ---------------

def _resolve_sender(message: Message) -> str | None:
    """Возвращает ключ профиля отправителя по username или числовому id."""
    user = message.from_user
    if user.username:
        uname = user.username.lower()
        for k, v in USERS.items():
            if isinstance(k, str) and k.lower() == uname:
                return v
    return USERS.get(user.id)


def _find_profile(query: str) -> str | None:
    """Ищет ключ профиля по ключу или отображаемому имени (без учёта регистра)."""
    q = query.lower()
    for key in PROFILES:
        if key.lower() == q:
            return key
    for key, data in PROFILES.items():
        if data["name"].lower() == q:
            return key
    return None


_QUESTION_CATEGORIES = {
    0: None,  # определяется по id ниже
}
_ANIME_IDS   = set(range(69, 89))
_GENERAL_IDS = set(range(89, 139))
_MOVIE_IDS   = set(range(139, 159))
_ART_IDS     = set(range(159, 179))
_RAP_IDS     = set(range(179, 199))
_GAMES_IDS   = set(range(199, 223)) | set(range(289, 319))
_MUSIC_IDS   = set(range(223, 249))
_IT_IDS      = set(range(249, 289))
_MEME_IDS    = set(range(319, 339))
_SONGS_IDS   = set(range(339, 359))


def _question_category(q: dict) -> str:
    qid = q["id"]
    if qid in _ANIME_IDS:   return "Аниме"
    if qid in _GENERAL_IDS: return "Эрудиция"
    if qid in _MOVIE_IDS:   return "Кино"
    if qid in _ART_IDS:     return "Искусство"
    if qid in _RAP_IDS:     return "Рэп и хип-хоп"
    if qid in _GAMES_IDS:   return "Игры"
    if qid in _MUSIC_IDS:   return "Музыка"
    if qid in _IT_IDS:      return "IT"
    if qid in _MEME_IDS:    return "Мемы"
    if qid in _SONGS_IDS:   return "Угадай песню"
    return f"{q['grade']} класс"


def _pick_track(profile_key: str) -> str:
    """Случайный трек, не совпадающий с предыдущим."""
    tracks = PROFILES[profile_key]["tracks"]
    if len(tracks) == 1:
        return tracks[0]
    prev = _last_track.get(profile_key)
    choices = [t for t in tracks if t != prev]
    track = random.choice(choices)
    _last_track[profile_key] = track
    return track


async def _send_track(message: Message, profile_key: str) -> None:
    p = PROFILES[profile_key]
    track = _pick_track(profile_key)

    parts = track.split(" — ", 1)
    performer = parts[0].strip() if len(parts) == 2 else ""
    title = parts[1].strip() if len(parts) == 2 else track

    wait = await message.reply(f"{E_CAT} Загружаю трек, подожди...", parse_mode="HTML")

    tmpdir = tempfile.mkdtemp()
    try:
        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(tmpdir, "track.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }

        loop = asyncio.get_event_loop()

        def _download():
            errors = []
            for source in (f"scsearch1:{track}", f"ytsearch1:{track}"):
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        ydl.download([source])
                    files = [name for name in os.listdir(tmpdir) if not name.endswith(('.part', '.ytdl'))]
                    if files:
                        return files[0]
                except Exception as error:
                    errors.append(f"{source}: {error}")
                    logging.warning("Не удалось скачать '%s' через %s: %s", track, source, error)
            raise FileNotFoundError("Не удалось скачать трек ни через SoundCloud, ни через YouTube")

        filename = await loop.run_in_executor(None, _download)
        filepath = os.path.join(tmpdir, filename)
        if not os.path.isfile(filepath):
            raise FileNotFoundError("yt-dlp не создал аудиофайл")

        audio = FSInputFile(filepath, filename=f"{track}.{filename.rsplit('.', 1)[-1]}")
        await message.reply_audio(
            audio=audio,
            performer=performer,
            title=title,
            caption=f"🎧 {p['name']} — {p['vibe']}",
        )
    except Exception as e:
        logging.error("Ошибка загрузки трека '%s': %s", track, e, exc_info=True)
        from urllib.parse import quote_plus
        url = f"https://www.youtube.com/results?search_query={quote_plus(track)}"
        await message.reply(
            f"{E_CAT} Не удалось скачать трек, вот ссылка:\n<b>{track}</b>\n🔎 {url}",
            parse_mode="HTML",
        )
    finally:
        await wait.delete()
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------- музыкальные команды ---------------

@dp.message(Command("start"))
async def cmd_start(message: Message):
    await message.reply(
       "че зыришь.)\n\n"
        "Команды:\n"
        "/recommend — случайный трек для тебя\n"
        "/recommend &lt;имя&gt; — трек для конкретного человека\n"
        "/profile [имя] — профиль вкуса\n"
        "/whoami — под каким профилем ты замаплен\n"
        "/people — список всех людей\n"
        "/rep — репутация\n"
        "/top — топ репутации",
        parse_mode="HTML",
    )


@dp.message(Command("recommend"))
async def cmd_recommend(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) > 1:
        profile_key = _find_profile(args[1].strip())
        if not profile_key:
            await message.reply(f"Не знаю такого человека: «{args[1].strip()}». Посмотри /people.")
            return
    else:
        profile_key = _resolve_sender(message)
        if not profile_key:
            await message.reply(
                "Тебя нет в списке. Попробуй /recommend <имя> или посмотри /people."
            )
            return
    await _send_track(message, profile_key)


@dp.message(Command("profile"))
async def cmd_profile(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) > 1:
        profile_key = _find_profile(args[1].strip())
        if not profile_key:
            await message.reply(f"Не знаю такого человека: «{args[1].strip()}». Посмотри /people.")
            return
    else:
        profile_key = _resolve_sender(message)
        if not profile_key:
            await message.reply("Тебя нет в списке. Укажи имя: /profile <имя>.")
            return
    p = PROFILES[profile_key]
    await message.reply(f"🎵 {p['name']}: {p['vibe']}")


@dp.message(Command("whoami"))
async def cmd_whoami(message: Message):
    profile_key = _resolve_sender(message)
    if not profile_key:
        await message.reply("Тебя нет в списке. Попроси добавить свой username в USERS.")
        return
    p = PROFILES[profile_key]
    await message.reply(f"Ты замаплен как: {p['name']} — {p['vibe']}")


@dp.message(Command("people"))
async def cmd_people(message: Message):
    lines = ["👥 Все люди:\n"]
    for key, data in PROFILES.items():
        lines.append(f"• {key} — {data['name']}")
    await message.reply("\n".join(lines))


# --------------- репутация ---------------

async def is_admin(chat_id: int, user_id: int) -> bool:
    member = await bot.get_chat_member(chat_id, user_id)
    return member.status in ("administrator", "creator")


@dp.message(F.text.in_({"+", "-"}))
async def handle_reputation(message: Message):
    # Должен быть ответом на чьё-то сообщение
    if not message.reply_to_message:
        return

    # Только админы могут менять репутацию
    if not await is_admin(message.chat.id, message.from_user.id):
        return

    target = message.reply_to_message.from_user

    # Нельзя менять репутацию самому себе
    if target.id == message.from_user.id:
        await message.reply("Нельзя менять свою репутацию.")
        return

    # Нельзя менять репутацию ботам
    if target.is_bot:
        return

    delta = 5 if message.text == "+" else -5
    new_rep, immune = _rep_change(
        user_id=target.id,
        username=target.username or "",
        full_name=target.full_name,
        delta=delta,
    )

    sign = "+" if delta > 0 else ""
    if immune:
        await message.reply(
            f"🛡 <b>{target.full_name}</b> неприкосновенен. Попытка отклонена. Репутация +100 → <b>{new_rep}</b>",
            parse_mode="HTML",
        )
    else:
        await message.reply(
            f"{'⬆️' if delta > 0 else '⬇️'} <b>{target.full_name}</b>: репутация {sign}{delta} → <b>{new_rep}</b>",
            parse_mode="HTML",
        )

    notify_text = (
        f"{'⬆️' if delta > 0 else '⬇️'} Ваш рейтинг был {'увеличен' if delta > 0 else 'уменьшен'} {sign}{delta}. "
        f"Текущий рейтинг: <b>{new_rep}</b>"
    )
    try:
        await bot.send_message(target.id, notify_text, parse_mode="HTML")
    except Exception:
        pass


@dp.message(Command("rep"))
async def cmd_rep(message: Message):
    # /rep — своя репутация; /rep в ответ на сообщение — репутация другого пользователя
    if message.reply_to_message:
        target = message.reply_to_message.from_user
    else:
        target = message.from_user

    rep = get_reputation(target.id)
    await message.reply(
        f"⭐ Репутация <b>{target.full_name}</b>: <b>{rep}</b>",
        parse_mode="HTML",
    )


@dp.message(Command("top"))
async def cmd_top(message: Message):
    rows = get_top(10)
    if not rows:
        await message.reply("Пока нет данных о репутации.")
        return

    lines = ["🏆 <b>Топ репутации:</b>\n"]
    medals = ["🥇", "🥈", "🥉"]
    for i, (full_name, username, rep) in enumerate(rows, start=1):
        prefix = medals[i - 1] if i <= 3 else f"{i}."
        name = full_name or username
        lines.append(f"{prefix} {name} — <b>{rep}</b>")

    await message.reply("\n".join(lines), parse_mode="HTML")


@dp.message(Command("obosat"))
async def cmd_obosat(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.reply("Укажи пользователя: /obosat @username")
        return
    username = args[1].strip()
    await message.reply(
        f"Пользователь {E_RIGHT}{username}{E_LEFT} obosson.)",
        parse_mode="HTML",
    )


@dp.message(Command("iq"), StateFilter(IQState.waiting_for_answer))
async def cmd_iq_blocked(message: Message):
    await message.reply("Сначала ответь на текущий вопрос.")


@dp.message(Command("iq"))
async def cmd_iq(message: Message, state: FSMContext):
    used = get_used_question_ids()
    available = [q for q in QUESTIONS if q["id"] not in used]
    if not available:
        reset_used_questions()
        available = QUESTIONS[:]

    question = random.choice(available)
    mark_question_used(question["id"])

    await state.set_state(IQState.waiting_for_answer)
    await state.update_data(answers=question["a"], grade=question["grade"], correct_answer=question["a"][0])

    await message.reply(
        f"📚 Вопрос ({_question_category(question)}):\n\n{question['q']}",
    )


@dp.message(IQState.waiting_for_answer)
async def handle_iq_answer(message: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()

    user_answer = message.text.lower().strip()
    correct = _answer_matches(user_answer, data["answers"])
    uname = (message.from_user.username or "").lower()

    if not correct and uname in _IMMUNE:
        new_rep = change_reputation(
            user_id=message.from_user.id,
            username=message.from_user.username or "",
            full_name=message.from_user.full_name,
            delta=10,
        )
        await message.reply(
            f"Ну он забыл малеха. Ему можно. +10 очков пацану. Правильный ответ: <b>{data['correct_answer']}</b> (репутация: <b>{new_rep}</b>)",
            parse_mode="HTML",
        )
        return

    new_rep, _ = _rep_change(
        user_id=message.from_user.id,
        username=message.from_user.username or "",
        full_name=message.from_user.full_name,
        delta=5 if correct else -5,
    )

    if correct:
        await message.reply(
            f"Вы ответили правильно. Не забудьте помолиться за беседу. "
            f"Партия довольна вами. Но я буду следить за тобой. "
            f"(репутация: <b>{new_rep}</b>)",
            parse_mode="HTML",
        )
    else:
        username = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
        await message.reply(
            f"Пользователь {E_RIGHT}{username}{E_LEFT} obosson.) "
            f"Правильный ответ: <b>{data['correct_answer']}</b> "
            f"(репутация: <b>{new_rep}</b>)",
            parse_mode="HTML",
        )


# (chat_id, user_id) -> {answers, username, full_name, task}
_challenges: dict[tuple[int, int], dict] = {}


async def _challenge_timeout(chat_id: int, user_id: int, username: str, full_name: str) -> None:
    await asyncio.sleep(30)
    challenge = _challenges.pop((chat_id, user_id), None)
    if challenge is None:
        return
    name = f"@{username}" if username else full_name
    new_rep, immune = _rep_change(user_id=user_id, username=username, full_name=full_name, delta=-10)
    correct_answer = challenge.get("correct_answer", "?")
    if immune:
        text = f"⏰ Время вышло! 🛡 {name} неприкосновенен. Репутация +100 → <b>{new_rep}</b>"
    else:
        text = (
            f"⏰ Время вышло! Пользователь {E_RIGHT}{name}{E_LEFT} obosson.) "
            f"Правильный ответ: <b>{correct_answer}</b> (репутация: <b>{new_rep}</b>)"
        )
    await bot.send_message(chat_id, text, parse_mode="HTML")


@dp.message(Command("challenge"))
async def cmd_challenge(message: Message):
    # Определяем цель: ответ на сообщение или @username в аргументах
    if message.reply_to_message:
        target = message.reply_to_message.from_user
        if target.is_bot or target.id == message.from_user.id:
            await message.reply("Нельзя вызвать самого себя или бота.")
            return
        target_id, target_username, target_full_name = target.id, target.username or "", target.full_name
    else:
        args = message.text.split(maxsplit=1)
        if len(args) < 2:
            await message.reply("Укажи пользователя: /challenge @username или ответь на его сообщение.")
            return
        row = get_user_by_username(args[1].strip())
        if not row:
            await message.reply("Не знаю такого пользователя — он должен хоть раз написать в чате.")
            return
        target_id, target_username, target_full_name = row

    key = (message.chat.id, target_id)
    if key in _challenges:
        await message.reply("У этого пользователя уже есть активный вызов!")
        return

    # Выбираем вопрос
    used = get_used_question_ids()
    available = [q for q in QUESTIONS if q["id"] not in used]
    if not available:
        reset_used_questions()
        available = QUESTIONS[:]
    question = random.choice(available)
    mark_question_used(question["id"])

    task = asyncio.create_task(
        _challenge_timeout(message.chat.id, target_id, target_username, target_full_name)
    )
    _challenges[key] = {
        "answers": question["a"],
        "correct_answer": question["a"][0],
        "username": target_username,
        "full_name": target_full_name,
        "task": task,
    }

    challenger = message.from_user.full_name
    name = f"@{target_username}" if target_username else target_full_name
    await message.reply(
        f"⚔️ <b>{challenger}</b> вызывает {name} на поединок!\n\n"
        f"📚 Вопрос ({_question_category(question)}):\n\n{question['q']}\n\n"
        f"⏰ У тебя <b>30 секунд!</b>",
        parse_mode="HTML",
    )


@dp.message(F.text, ~F.text.startswith("/"), lambda m: (m.chat.id, m.from_user.id) in _challenges)
async def handle_challenge_answer(message: Message):
    key = (message.chat.id, message.from_user.id)
    challenge = _challenges.pop(key)
    challenge["task"].cancel()

    user_answer = message.text.lower().strip()
    correct = _answer_matches(user_answer, challenge["answers"])
    uname = (message.from_user.username or "").lower()
    name = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name

    if not correct and uname in _IMMUNE:
        new_rep = change_reputation(
            user_id=message.from_user.id,
            username=message.from_user.username or "",
            full_name=message.from_user.full_name,
            delta=10,
        )
        await message.reply(
            f"Ну он забыл малеха. Ему можно. +10 очков пацану. Правильный ответ: <b>{challenge['correct_answer']}</b> (репутация: <b>{new_rep}</b>)",
            parse_mode="HTML",
        )
        return

    delta = 10 if correct else -10
    new_rep, _ = _rep_change(
        user_id=message.from_user.id,
        username=message.from_user.username or "",
        full_name=message.from_user.full_name,
        delta=delta,
    )

    if correct:
        await message.reply(
            f"✅ {name} ответил правильно! Партия довольна. "
            f"(репутация: <b>{new_rep}</b>)",
            parse_mode="HTML",
        )
    else:
        await message.reply(
            f"Пользователь {E_RIGHT}{name}{E_LEFT} obosson.) "
            f"Правильный ответ: <b>{challenge['correct_answer']}</b> "
            f"(репутация: <b>{new_rep}</b>)",
            parse_mode="HTML",
        )


# --------------- PvP ---------------

# ожидающие принятия: (chat_id, challenger_id) -> данные
_pvp_pending: dict[tuple[int, int], dict] = {}

# активные бои: chat_id -> данные
_pvp_active: dict[int, dict] = {}


async def _pvp_accept_timeout(chat_id: int, challenger_id: int) -> None:
    await asyncio.sleep(60)
    data = _pvp_pending.pop((chat_id, challenger_id), None)
    if data is None:
        return
    target_name = f"@{data['target_username']}" if data["target_username"] else data["target_full_name"]
    await bot.send_message(chat_id, f"⏰ {target_name} не принял вызов. PvP отменён.")


async def _pvp_game_timeout(chat_id: int) -> None:
    await asyncio.sleep(30)
    data = _pvp_active.pop(chat_id, None)
    if data is None:
        return
    for uid, uname, fname in [
        (data["challenger_id"], data["challenger_username"], data["challenger_full_name"]),
        (data["target_id"],     data["target_username"],     data["target_full_name"]),
    ]:
        _rep_change(user_id=uid, username=uname, full_name=fname, delta=-10)
    await bot.send_message(
        chat_id,
        f"⏰ Никто не ответил вовремя! Оба проиграли по -10 репутации.\n"
        f"Правильный ответ: <b>{data['correct_answer']}</b>",
        parse_mode="HTML",
    )


@dp.message(Command("pvp"))
async def cmd_pvp(message: Message):
    if message.chat.id in _pvp_active:
        await message.reply("В этом чате уже идёт PvP!")
        return

    if message.reply_to_message:
        target = message.reply_to_message.from_user
        if target.is_bot or target.id == message.from_user.id:
            await message.reply("Нельзя вызвать себя или бота.")
            return
        target_id       = target.id
        target_username = target.username or ""
        target_full_name = target.full_name
    else:
        args = message.text.split(maxsplit=1)
        if len(args) < 2:
            await message.reply("Укажи пользователя: /pvp @username или ответь на его сообщение.")
            return
        row = get_user_by_username(args[1].strip())
        if not row:
            await message.reply("Не знаю такого пользователя — он должен хоть раз написать в чате.")
            return
        target_id, target_username, target_full_name = row

    key = (message.chat.id, message.from_user.id)
    if key in _pvp_pending:
        await message.reply("У тебя уже есть активный вызов!")
        return

    target_name    = f"@{target_username}" if target_username else target_full_name
    challenger_name = message.from_user.full_name

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Принять",  callback_data=f"pvp_accept:{message.from_user.id}:{target_id}"),
        InlineKeyboardButton(text="❌ Отказать", callback_data=f"pvp_decline:{message.from_user.id}:{target_id}"),
    ]])

    task = asyncio.create_task(_pvp_accept_timeout(message.chat.id, message.from_user.id))
    _pvp_pending[key] = {
        "target_id":           target_id,
        "target_username":     target_username,
        "target_full_name":    target_full_name,
        "challenger_username": message.from_user.username or "",
        "challenger_full_name": message.from_user.full_name,
        "task": task,
    }

    await message.reply(
        f"⚔️ <b>{challenger_name}</b> вызывает {target_name} на PvP!\n"
        f"{target_name}, принимаешь вызов?",
        reply_markup=keyboard,
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("pvp_"))
async def handle_pvp_callback(callback: CallbackQuery):
    parts        = callback.data.split(":")
    action       = parts[0]
    challenger_id = int(parts[1])
    target_id    = int(parts[2])

    if callback.from_user.id != target_id:
        await callback.answer("Это не твой вызов!", show_alert=True)
        return

    key  = (callback.message.chat.id, challenger_id)
    data = _pvp_pending.pop(key, None)
    if data is None:
        await callback.answer("Вызов устарел.", show_alert=True)
        return

    data["task"].cancel()
    target_name    = f"@{data['target_username']}" if data["target_username"] else data["target_full_name"]
    challenger_name = data["challenger_full_name"]

    if action == "pvp_decline":
        await callback.message.edit_text(
            f"❌ {target_name} отказался от PvP.",
            parse_mode="HTML",
        )
        await callback.answer()
        return

    if callback.message.chat.id in _pvp_active:
        await callback.answer("В чате уже идёт другой PvP!", show_alert=True)
        return

    used = get_used_question_ids()
    available = [q for q in QUESTIONS if q["id"] not in used]
    if not available:
        reset_used_questions()
        available = QUESTIONS[:]
    question = random.choice(available)
    mark_question_used(question["id"])

    game_task = asyncio.create_task(_pvp_game_timeout(callback.message.chat.id))
    _pvp_active[callback.message.chat.id] = {
        "challenger_id":       challenger_id,
        "challenger_username": data["challenger_username"],
        "challenger_full_name": data["challenger_full_name"],
        "target_id":           target_id,
        "target_username":     data["target_username"],
        "target_full_name":    data["target_full_name"],
        "answers":             question["a"],
        "correct_answer":      question["a"][0],
        "task":                game_task,
    }

    await callback.message.edit_text(
        f"⚔️ PvP: <b>{challenger_name}</b> vs <b>{target_name}</b>\n\n"
        f"📚 Вопрос ({_question_category(question)}):\n\n<b>{question['q']}</b>\n\n"
        f"⏰ <b>30 секунд!</b> Кто первый ответит правильно — победит!",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(
    F.text, ~F.text.startswith("/"),
    lambda m: m.chat.id in _pvp_active
    and m.from_user.id in (
        _pvp_active[m.chat.id]["challenger_id"],
        _pvp_active[m.chat.id]["target_id"],
    ),
)
async def handle_pvp_answer(message: Message):
    chat_id = message.chat.id
    pvp = _pvp_active[chat_id]

    if not _answer_matches(message.text, pvp["answers"]):
        return

    pvp = _pvp_active.pop(chat_id)
    pvp["task"].cancel()

    winner_id       = message.from_user.id
    winner_username = message.from_user.username or ""
    winner_full_name = message.from_user.full_name
    winner_name     = f"@{winner_username}" if winner_username else winner_full_name

    if winner_id == pvp["challenger_id"]:
        loser_id, loser_username, loser_full_name = (
            pvp["target_id"], pvp["target_username"], pvp["target_full_name"]
        )
    else:
        loser_id, loser_username, loser_full_name = (
            pvp["challenger_id"], pvp["challenger_username"], pvp["challenger_full_name"]
        )
    loser_name = f"@{loser_username}" if loser_username else loser_full_name

    winner_rep, _ = _rep_change(user_id=winner_id, username=winner_username, full_name=winner_full_name, delta=15)
    loser_rep,  _ = _rep_change(user_id=loser_id,  username=loser_username,  full_name=loser_full_name,  delta=-15)

    await message.reply(
        f"🏆 <b>{winner_name}</b> победил в PvP! +15 → <b>{winner_rep}</b>\n"
        f"😔 <b>{loser_name}</b> проиграл. -15 → <b>{loser_rep}</b>",
        parse_mode="HTML",
    )


@dp.message(Command("pray"))
async def cmd_pray(message: Message):
    increment_prayer(
        user_id=message.from_user.id,
        username=message.from_user.username or "",
        full_name=message.from_user.full_name,
    )
    await message.answer(
        f"Спасибо за молитву, беседа не забудет тебя {E_CAT}",
        parse_mode="HTML",
    )


@dp.message(Command("prays"))
async def cmd_prays(message: Message):
    total = get_prayer_total()
    rows = get_prayer_top(10)

    lines = [f"🙏 <b>Счётчик молитв</b> — всего: <b>{total}</b>\n"]
    medals = ["🥇", "🥈", "🥉"]
    for i, (full_name, username, count) in enumerate(rows, start=1):
        prefix = medals[i - 1] if i <= 3 else f"{i}."
        name = full_name or username
        lines.append(f"{prefix} {name} — <b>{count}</b>")

    await message.reply("\n".join(lines), parse_mode="HTML")


_DOTA_HEROES = [
    "Anti-Mage", "Axe", "Bane", "Bloodseeker", "Crystal Maiden",
    "Drow Ranger", "Earthshaker", "Juggernaut", "Mirana", "Morphling",
    "Shadow Fiend", "Phantom Lancer", "Puck", "Pudge", "Razor",
    "Sand King", "Storm Spirit", "Sven", "Tiny", "Windranger",
    "Zeus", "Kunkka", "Lina", "Lion", "Tidehunter", "Witch Doctor",
    "Lich", "Riki", "Enigma", "Tinker", "Sniper", "Necrophos",
    "Warlock", "Bristleback", "Centaur Warrunner", "Chaos Knight",
    "Clinkz", "Death Prophet", "Disruptor", "Doom", "Dragon Knight",
    "Ember Spirit", "Faceless Void", "Gyrocopter", "Huskar", "Invoker",
    "Keeper of the Light", "Leshrac", "Luna", "Lycan", "Magnus",
    "Medusa", "Meepo", "Nature's Prophet", "Night Stalker", "Nyx Assassin",
    "Ogre Magi", "Phantom Assassin", "Phoenix", "Silencer", "Slark",
    "Spectre", "Spirit Breaker", "Techies", "Templar Assassin", "Terrorblade",
    "Timbersaw", "Troll Warlord", "Tusk", "Underlord", "Ursa",
    "Viper", "Void Spirit", "Weaver", "Winter Wyvern", "Wraith King",
]

_DOTA_ITEMS = [
    "Blink Dagger", "Black King Bar", "Butterfly", "Desolator",
    "Eye of Skadi", "Heart of Tarrasque", "Monkey King Bar", "Manta Style",
    "Radiance", "Refresher Orb", "Satanic", "Scythe of Vyse",
    "Shadow Blade", "Skull Basher", "Bloodthorn", "Crystalys",
    "Daedalus", "Diffusal Blade", "Divine Rapier", "Eul's Scepter",
    "Force Staff", "Heaven's Halberd", "Hurricane Pike", "Linken's Sphere",
    "Lotus Orb", "Mask of Madness", "Meteor Hammer", "Mjöllnir",
    "Nullifier", "Orchid Malevolence", "Phase Boots", "Power Treads",
    "Pipe of Insight", "Rod of Atos", "Shiva's Guard", "Solar Crest",
    "Spirit Vessel", "Battle Fury", "Aghanim's Scepter", "Aghanim's Shard",
    "Abyssal Blade", "Assault Cuirass", "Bloodstone", "Boots of Travel",
    "Crimson Guard", "Gleipnir", "Kaya and Sange", "Sange and Yasha",
    "Wind Waker", "Vladmir's Offering", "Ghost Scepter", "Eternal Shroud",
]


@dp.message(Command("dota"))
async def cmd_dota(message: Message):
    hero = random.choice(_DOTA_HEROES)
    item = random.choice(_DOTA_ITEMS)
    await message.reply(f"Я думаю тебе стоит сыграть на {hero} и взять на него {item}")



@dp.message(Command("digest"))
async def cmd_digest(message: Message):
    if not groq_client:
        await message.reply("GROQ_API_KEY не настроен.")
        return

    args = message.text.split(maxsplit=1)
    now = datetime.now(timezone.utc)

    if len(args) > 1 and args[1].strip().lower() == "today":
        target = now.date()
        label = f"сегодня {target.strftime('%d.%m.%Y')}"
    else:
        target = (now - timedelta(days=1)).date()
        label = f"вчера {target.strftime('%d.%m.%Y')}"

    ts_from = int(datetime(target.year, target.month, target.day, tzinfo=timezone.utc).timestamp())
    ts_to   = ts_from + 86400

    total = count_messages_for_range(message.chat.id, ts_from, ts_to)
    if total == 0:
        await message.reply(f"За {label} сообщений не найдено.")
        return

    rows = get_messages_for_range(message.chat.id, ts_from, ts_to)
    # Ограничиваем до 600 сообщений, чтобы не переполнить контекст
    sample = rows if len(rows) <= 600 else random.sample(rows, 600)
    chat_text = "\n".join(f"{name}: {text}" for name, text in sample)

    wait = await message.reply("⏳ Анализирую переписку...")

    prompt = (
        "Ты анализируешь переписку в Telegram-чате. "
        "Сгруппируй её по темам. Для каждой темы придумай короткое название (3–6 слов), "
        "подбери подходящее эмодзи и укажи примерное количество сообщений. "
        "Верни ТОЛЬКО валидный JSON-массив, без пояснений, в виде:\n"
        '[{"emoji":"📱","topic":"Название темы","count":15}, ...]\n'
        "Выдели 3–7 самых обсуждаемых тем. Мелкие разговоры объединяй.\n\n"
        f"Переписка:\n{chat_text}"
    )

    try:
        resp = await groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
            max_tokens=512,
        )
        raw = resp.choices[0].message.content.strip()
        # Вырезаем JSON даже если модель добавила текст вокруг
        start, end = raw.find("["), raw.rfind("]")
        topics = json.loads(raw[start:end + 1]) if start != -1 else []
    except Exception as e:
        logging.error("Groq error: %s", e)
        await wait.delete()
        await message.reply(f"Не удалось получить ответ от AI: <code>{e}</code>", parse_mode="HTML")
        return

    await wait.delete()

    lines = [f"📆 <b>Что обсуждалось {label}</b>", f"Всего написано <b>{total}</b> сообщений\n"]
    for t in topics:
        lines.append(f"{t.get('emoji','•')} {t.get('topic','')} ({t.get('count','?')} сообщений)")

    await message.reply("\n".join(lines), parse_mode="HTML")


@dp.message(F.text.startswith("/"))
async def unknown_command(message: Message):
    await message.reply(
        "Не знаю такой команды. Доступные:\n"
        "/recommend, /profile, /whoami, /people, /rep, /top"
    )


async def main():
    init_db()
    dp.message.outer_middleware(NoFloodMiddleware())
    dp.message.middleware(UserTrackerMiddleware())
    dp.message.outer_middleware(MessageSaverMiddleware())
    await bot.set_my_commands([
        BotCommand(command="recommend", description="Случайный трек для тебя (или /recommend <имя>)"),
        BotCommand(command="profile",   description="Музыкальный профиль (или /profile <имя>)"),
        BotCommand(command="whoami",    description="Под каким профилем ты замаплен"),
        BotCommand(command="people",    description="Список всех людей"),
        BotCommand(command="rep",       description="Репутация (или ответь на сообщение)"),
        BotCommand(command="top",       description="Топ репутации"),
        BotCommand(command="obosat",    description="Обосать пользователя: /obosat @username"),
        BotCommand(command="iq",        description="Ответь на вопрос из школьной программы"),
        BotCommand(command="challenge", description="Вызов на вопрос: /challenge @username"),
        BotCommand(command="pray",      description="Помолиться беседе"),
        BotCommand(command="prays",     description="Счётчик молитв"),
        BotCommand(command="dota",      description="Случайный герой и предмет для игры"),
        BotCommand(command="pvp",       description="Вызов на дуэль вопросов: /pvp @username"),
        BotCommand(command="digest",    description="Что обсуждалось вчера (/digest today — сегодня)"),
    ])
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
