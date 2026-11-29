"""Telegram-бот «Досье»: онбординг новичка в формате детективной игры.

Сюжет лежит в cases/<GAME_ID>.<lang>.json, правила игры — в game.py.
"""

import asyncio
import hashlib
import logging
import os
from collections import defaultdict
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message, TelegramObject
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from game import LANGUAGES, Engine, Player, kb, load_game
from storage import make_store

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("dossier-bot")

GAME_ID = os.getenv("GAME_ID", "atlas_week")
CASES_DIR = Path(__file__).parent / "cases"
WEBHOOK_PATH = "/webhook"
LANGUAGE_PROMPT = "Выбери язык / Choose your language:"
START_FIRST = "Набери /start / Type /start"
NAME_MAX = 40

engine = Engine(load_game(CASES_DIR, GAME_ID))
store = make_store(os.getenv("DATABASE_URL"))
router = Router()


# ---------- загрузка и сохранение игрока вокруг каждого обработчика ----------

class Session:
    def __init__(self, player: Player | None):
        self.p = player


class PlayerMiddleware(BaseMiddleware):
    """Достаёт состояние игрока до обработчика и сохраняет после.

    Замок на пользователя не даёт двум быстрым нажатиям испортить состояние.
    """

    def __init__(self) -> None:
        self.locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)
        async with self.locks[user.id]:
            raw = await store.load(user.id)
            session = Session(Player.from_dict(raw) if raw else None)
            data["session"] = session
            try:
                return await handler(event, data)
            finally:
                if session.p is not None:
                    await store.save(user.id, session.p.to_dict())


mw = PlayerMiddleware()
router.message.middleware(mw)
router.callback_query.middleware(mw)


def has_progress(p: Player | None) -> bool:
    return bool(p and p.name and (p.completed or p.phase in ("play", "menu", "done")))


async def ask_language(bot: Bot, chat: int) -> None:
    await bot.send_message(chat, LANGUAGE_PROMPT, reply_markup=kb([[(t, f"lang:{c}") for c, t in LANGUAGES.items()]]))


async def resume(bot: Bot, chat: int, p: Player) -> None:
    if p.phase == "lang":
        await ask_language(bot, chat)
    elif p.phase == "name":
        await bot.send_message(chat, engine.ui(p, "ask_name"))
    elif p.phase == "play":
        await engine.start_step(bot, chat, p, p.step)
    else:
        await engine.show_menu(bot, chat, p)


# ---------- команды ----------

@router.message(CommandStart())
async def cmd_start(message: Message, session: Session) -> None:
    p = session.p
    if has_progress(p):
        await message.answer(
            engine.ui(p, "start_existing"),
            reply_markup=kb([[(engine.ui(p, "continue_button"), "cont")], [(engine.ui(p, "reset_button"), "reset")]]),
        )
        return
    session.p = Player()
    await ask_language(message.bot, message.chat.id)


@router.message(Command("chapters"))
async def cmd_chapters(message: Message, session: Session) -> None:
    p = session.p
    if not p:
        await message.answer(START_FIRST)
    elif p.phase in ("lang", "name"):
        await resume(message.bot, message.chat.id, p)
    else:
        await engine.show_menu(message.bot, message.chat.id, p)


@router.message(Command("hint"))
async def cmd_hint(message: Message, session: Session) -> None:
    p = session.p
    if not p or p.phase in ("lang", "name"):
        await message.answer(START_FIRST)
        return
    await message.answer(engine.hint(p))


@router.message(Command("dossier"))
async def cmd_dossier(message: Message, session: Session) -> None:
    p = session.p
    if not p or p.phase in ("lang", "name"):
        await message.answer(START_FIRST)
        return
    await message.answer(engine.dossier_text(p, final=p.phase == "done"))


@router.message(Command("team"))
async def cmd_team(message: Message, session: Session) -> None:
    p = session.p
    if not p or p.phase in ("lang", "name"):
        await message.answer(START_FIRST)
        return
    await message.answer(engine.team_text(p))


# ---------- кнопки ----------

@router.callback_query(F.data.startswith("lang:"))
async def on_lang(cb: CallbackQuery, session: Session) -> None:
    lang = cb.data.split(":", 1)[1]
    p = session.p
    if lang in LANGUAGES and (p is None or p.phase == "lang"):
        session.p = p = engine.new_player(lang)
        p.phase = "name"
        await engine.drop_kb(cb.message)
        await cb.message.answer(engine.ui(p, "ask_name"))
    await cb.answer()


@router.callback_query(F.data.in_({"restart", "reset"}))
async def on_restart(cb: CallbackQuery, session: Session) -> None:
    session.p = Player()
    await engine.drop_kb(cb.message)
    await ask_language(cb.bot, cb.message.chat.id)
    await cb.answer()


@router.callback_query(F.data == "cont")
async def on_continue(cb: CallbackQuery, session: Session) -> None:
    await engine.drop_kb(cb.message)
    if session.p:
        await resume(cb.bot, cb.message.chat.id, session.p)
    await cb.answer()


@router.callback_query(F.data == "menu")
async def on_menu(cb: CallbackQuery, session: Session) -> None:
    p = session.p
    if p and p.phase not in ("lang", "name"):
        await engine.show_menu(cb.bot, cb.message.chat.id, p)
    await cb.answer()


@router.callback_query(F.data.startswith("ch:"))
async def on_chapter(cb: CallbackQuery, session: Session) -> None:
    p = session.p
    arg = cb.data.split(":", 1)[1]
    if not p or p.phase in ("lang", "name") or not arg.isdigit():
        await cb.answer()
        return
    error = await engine.open_chapter(cb.bot, cb.message.chat.id, p, int(arg))
    if error is None:
        await engine.drop_kb(cb.message)
    await cb.answer(error or "", show_alert=bool(error))


@router.callback_query(F.data.startswith("s:"))
async def on_step(cb: CallbackQuery, session: Session) -> None:
    p = session.p
    parts = cb.data.split(":", 4)
    if p and len(parts) == 5 and parts[1].isdigit() and parts[2].isdigit():
        _, ci, si, kind, arg = parts
        await engine.on_step_callback(cb.bot, cb.message, p, int(ci), int(si), kind, arg)
    await cb.answer()


@router.callback_query()
async def on_unknown(cb: CallbackQuery) -> None:
    await cb.answer()


# ---------- текст ----------

@router.message(F.text)
async def on_text(message: Message, session: Session) -> None:
    p = session.p
    chat = message.chat.id
    if not p:
        await message.answer(START_FIRST)
        return
    if p.phase == "lang":
        await ask_language(message.bot, chat)
        return

    text = message.text.strip()
    if p.phase == "name":
        if not text or text.startswith("/") or len(text) > NAME_MAX:
            await message.answer(engine.ui(p, "name_invalid"))
            return
        p.name = text
        await message.answer(engine.ui(p, "game_intro"))
        await engine.start_chapter(message.bot, chat, p, 0)
        return

    if not await engine.on_text(message.bot, chat, p, text):
        await message.answer(engine.ui(p, "use_buttons"))


# ---------- запуск ----------

def build() -> tuple[Bot, Dispatcher]:
    token = (os.getenv("BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("Не задана переменная окружения BOT_TOKEN")
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    async def on_startup() -> None:
        await store.start()

    async def on_shutdown() -> None:
        await store.close()

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    return bot, dp


def run_webhook(bot: Bot, dp: Dispatcher, base_url: str) -> None:
    # Секрет для webhook выводим из токена: Telegram присылает его в заголовке,
    # и чужие запросы на /webhook отбрасываются.
    secret = hashlib.sha256(bot.token.encode()).hexdigest()
    webhook_url = base_url.rstrip("/") + WEBHOOK_PATH

    async def set_webhook(bot: Bot) -> None:
        await bot.set_webhook(webhook_url, secret_token=secret, drop_pending_updates=True)
        log.info("Webhook установлен: %s", webhook_url)

    dp.startup.register(set_webhook)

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
