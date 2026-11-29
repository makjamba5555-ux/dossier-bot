"""Telegram-бот «Досье»: онбординг новичка в формате детективной игры.

Весь сюжет лежит в cases/<case>.<lang>.json — код только читает эти файлы.
"""

import asyncio
import hashlib
import html
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("dossier-bot")

CASE_ID = os.getenv("CASE_ID", "delo_1")
CASES_DIR = Path(__file__).parent / "cases"
WEBHOOK_PATH = "/webhook"

LANGUAGES = {"ru": "Русский", "en": "English"}
LANGUAGE_PROMPT = "Выбери язык / Choose your language:"

# Порядок находок на столе: «под кружкой» открывается кнопкой из находки «кружка».
DESK_FINDINGS = ("mug", "under_mug", "notebook", "box")


def load_cases() -> dict[str, dict]:
    cases = {}
    for lang in LANGUAGES:
        path = CASES_DIR / f"{CASE_ID}.{lang}.json"
        with path.open(encoding="utf-8") as f:
            cases[lang] = json.load(f)
    return cases


CASES = load_cases()


@dataclass
class Player:
    lang: str = "ru"
    name: str = ""
    step: str = "lang"  # lang → name → intro → desk → team → portal → accuse → done
    found: list[str] = field(default_factory=list)
    portal_open: bool = False
    desk_msg_id: int | None = None


# Прогресс хранится в памяти: после перезапуска сервиса игра начинается заново.
players: dict[int, Player] = {}

router = Router()


# ---------- helpers ----------

def case(p: Player) -> dict:
    return CASES[p.lang]


def fmt(text: str, p: Player) -> str:
    return text.replace("{name}", html.escape(p.name))


def normalize_password(text: str) -> str:
    return re.sub(r"[\s\-‐‑‒–—_]+", "", text).upper().replace("Ё", "Е")


def kb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
        ]
    )


def lang_kb() -> InlineKeyboardMarkup:
    return kb([(title, f"lang:{code}") for code, title in LANGUAGES.items()])


def desk_kb(p: Player) -> InlineKeyboardMarkup:
    desk = case(p)["desk"]
    row = []
    for item in desk["items"]:
        label = item["button"]
        if item["id"] in p.found:
            label = f'{desk["found_mark"]} {label}'
        row.append((label, f'desk:{item["id"]}'))
    return kb(row)


def suspects_kb(p: Player, prefix: str) -> InlineKeyboardMarkup:
    return kb([(s["button"], f'{prefix}:{s["id"]}') for s in case(p)["suspects"]])


async def ask_language(message: Message) -> None:
    await message.answer(LANGUAGE_PROMPT, reply_markup=lang_kb())


async def send_portal_prompt(message: Message, p: Player) -> None:
    p.step = "portal"
    await message.answer(case(p)["portal"]["prompt"])


async def send_accuse(message: Message, p: Player, text: str | None = None) -> None:
    accuse = case(p)["accuse"]
    await message.answer(text or accuse["question"], reply_markup=suspects_kb(p, "accuse"))


# ---------- commands ----------

@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    players[message.from_user.id] = Player()
    await ask_language(message)


@router.message(Command("hint"))
async def cmd_hint(message: Message) -> None:
    p = players.get(message.from_user.id)
    if not p or p.step == "lang":
        await message.answer("Набери /start / Type /start")
        return
    await message.answer("💡 " + case(p)["hints"].get(p.step, ""))


@router.message(Command("dossier"))
async def cmd_dossier(message: Message) -> None:
    p = players.get(message.from_user.id)
    if not p or p.step == "lang":
        await message.answer("Набери /start / Type /start")
        return
    c = case(p)
    if p.step == "done":
        await message.answer(fmt(c["final"]["dossier"], p))
        return
    dp = c["dossier_progress"]
    lines = [dp["title"], ""]
    if p.name:
        lines.append(fmt(dp["name_line"], p))
    clues = [c["desk"]["findings"][f]["dossier"] for f in DESK_FINDINGS if f in p.found]
    if p.portal_open:
        clues.append(c["portal"]["dossier"])
    if clues:
        lines.extend(f"• {clue}" for clue in clues)
    else:
        lines.append(dp["empty"])
    await message.answer("\n".join(lines))


# ---------- callbacks ----------

@router.callback_query(F.data.startswith("lang:"))
async def on_lang(cb: CallbackQuery) -> None:
    lang = cb.data.split(":", 1)[1]
    if lang not in LANGUAGES:
        await cb.answer()
        return
    p = players.setdefault(cb.from_user.id, Player())
    if p.step != "lang":
        await cb.answer()
        return
    p.lang, p.step = lang, "name"
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.message.answer(case(p)["welcome"]["ask_name"])
    await cb.answer()


@router.callback_query(F.data == "restart")
async def on_restart(cb: CallbackQuery) -> None:
    players[cb.from_user.id] = Player()
    await cb.message.edit_reply_markup(reply_markup=None)
    await ask_language(cb.message)
    await cb.answer()


@router.callback_query()
async def on_game_callback(cb: CallbackQuery) -> None:
    p = players.get(cb.from_user.id)
    if not p or p.step == "lang":
        await cb.answer()
        await cb.message.answer("Набери /start / Type /start")
        return

    action, _, arg = (cb.data or "").partition(":")
    c = case(p)

    if action == "intro" and p.step == "intro":
        p.step = "desk"
        await cb.message.edit_reply_markup(reply_markup=None)
        desk_msg = await cb.message.answer(c["desk"]["text"], reply_markup=desk_kb(p))
        p.desk_msg_id = desk_msg.message_id

    elif action == "desk" and p.step == "desk" and arg in c["desk"]["findings"]:
        await open_finding(cb, p, arg)

    elif action == "team" and p.step == "desk" and len(p.found) == len(DESK_FINDINGS):
        p.step = "team"
        await cb.message.edit_reply_markup(reply_markup=None)
        team = c["team"]
        await cb.message.answer(team["intro"])
        for card in team["cards"]:
            await cb.message.answer(card["text"])
        await cb.message.answer(team["quiz"]["question"], reply_markup=suspects_kb(p, "quiz"))

    elif action == "quiz" and p.step == "team":
        quiz = c["team"]["quiz"]
        await cb.message.edit_reply_markup(reply_markup=None)
        if arg == quiz["correct"]:
            await cb.message.answer(quiz["right"])
            await send_portal_prompt(cb.message, p)
        else:
            await cb.message.answer(quiz["wrong"])
            await cb.message.answer(quiz["question"], reply_markup=suspects_kb(p, "quiz"))

    elif action == "accuse" and p.step == "portal" and p.portal_open:
        p.step = "accuse"
        await cb.message.edit_reply_markup(reply_markup=None)
        await send_accuse(cb.message, p)

    elif action == "accuse" and p.step == "accuse":
        accuse = c["accuse"]
        await cb.message.edit_reply_markup(reply_markup=None)
        if arg == accuse["correct"]:
            p.step = "done"
            await cb.message.answer(fmt(c["final"]["text"], p))
            await cb.message.answer(
                fmt(c["final"]["dossier"], p),
                reply_markup=kb([(c["final"]["restart_button"], "restart")]),
            )
        else:
            await send_accuse(cb.message, p, accuse["wrong"].get(arg, accuse["question"]))

    await cb.answer()


async def open_finding(cb: CallbackQuery, p: Player, item: str) -> None:
    c = case(p)
    desk = c["desk"]
    finding = desk["findings"][item]
    if item == "under_mug" and "mug" not in p.found:
        return
    is_new = item not in p.found
    if is_new:
        p.found.append(item)

    markup = None
    if item == "mug" and "under_mug" not in p.found:
        markup = kb([(finding["button"], "desk:under_mug")])
    elif item == "under_mug":
        # Кнопка «Поднять кружку» больше не нужна.
        await cb.message.edit_reply_markup(reply_markup=None)

    await cb.message.answer(finding["text"], reply_markup=markup)

    if is_new and p.desk_msg_id:
        try:
            await cb.bot.edit_message_reply_markup(
                chat_id=cb.message.chat.id, message_id=p.desk_msg_id, reply_markup=desk_kb(p)
            )
        except Exception:  # сообщение могло устареть — не критично
            pass

    if is_new and len(p.found) == len(DESK_FINDINGS):
        await cb.message.answer(desk["all_found"], reply_markup=kb([(desk["next_button"], "team")]))


# ---------- text messages ----------

@router.message(F.text)
async def on_text(message: Message) -> None:
    p = players.get(message.from_user.id)
    if not p:
        await message.answer("Набери /start / Type /start")
        return
    if p.step == "lang":
        await ask_language(message)
        return

    c = case(p)
    text = message.text.strip()

    if p.step == "name":
        if not text or len(text) > 40:
            await message.answer(c["welcome"]["name_too_long"])
            return
        p.name = text
        p.step = "intro"
        await message.answer(fmt(c["intro"]["text"], p), reply_markup=kb([(c["intro"]["button"], "intro")]))

    elif p.step == "portal" and not p.portal_open:
        portal = c["portal"]
        accepted = {normalize_password(pw) for pw in portal["passwords"]}
        if normalize_password(text) in accepted:
            p.portal_open = True
            await message.answer(fmt(portal["page"], p), reply_markup=kb([(portal["button"], "accuse")]))
        else:
            await message.answer(portal["wrong"])

    else:
        await message.answer(c["misc"]["use_buttons"])


# ---------- startup ----------

def build() -> tuple[Bot, Dispatcher]:
    token = (os.getenv("BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("Не задана переменная окружения BOT_TOKEN")
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    return bot, dp


def run_webhook(bot: Bot, dp: Dispatcher, base_url: str) -> None:
    # Секрет для webhook выводим из токена: Telegram присылает его в заголовке,
    # и чужие запросы на /webhook отбрасываются.
    secret = hashlib.sha256(bot.token.encode()).hexdigest()
    webhook_url = base_url.rstrip("/") + WEBHOOK_PATH

    async def on_startup(bot: Bot) -> None:
        await bot.set_webhook(webhook_url, secret_token=secret, drop_pending_updates=True)
        log.info("Webhook установлен: %s", webhook_url)

    dp.startup.register(on_startup)

    async def health(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", health)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=secret).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)
    web.run_app(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))


async def run_polling(bot: Bot, dp: Dispatcher) -> None:
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


def main() -> None:
    bot, dp = build()
    base_url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("WEBHOOK_BASE_URL")
    if base_url:
        run_webhook(bot, dp, base_url)
    else:
        log.info("RENDER_EXTERNAL_URL не задан — запуск в режиме polling (для локальной проверки)")
        asyncio.run(run_polling(bot, dp))


if __name__ == "__main__":
    main()
