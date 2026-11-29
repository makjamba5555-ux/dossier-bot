"""Telegram-бот «Досье»: игры-онбординги на одном движке.

Сюжеты лежат в cases/*.json, правила игры — в game.py, хранение — в storage.py.
"""

import asyncio
import contextlib
import hashlib
import html
import logging
import os
from collections import defaultdict
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message, TelegramObject
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from game import LANGUAGES, Engine, Player, Progress, company_key, kb, load_games
from storage import make_store

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("dossier-bot")

CASES_DIR = Path(__file__).parent / "cases"
WEBHOOK_PATH = "/webhook"
LANGUAGE_PROMPT = "Выбери язык / Choose your language:"
NAME_MAX = 40
KEEPER_TIMEOUT = 3 * 60 * 60  # через 3 часа без подтверждения встреча засчитывается сама
TIMER_PERIOD = 5 * 60  # как часто проверяем таймеры
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}

store = make_store(os.getenv("DATABASE_URL"))
engine = Engine(load_games(CASES_DIR), store)
router = Router()


# ---------- состояние игрока вокруг каждого обработчика ----------

locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


class Session:
    def __init__(self, player: Player | None):
        self.p = player


class PlayerMiddleware(BaseMiddleware):
    """Достаёт состояние игрока до обработчика и сохраняет после.

    Замок на пользователя не даёт двум быстрым нажатиям испортить состояние.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)
        async with locks[user.id]:
            raw = await store.load(user.id)
            session = Session(Player.from_dict(raw) if raw else None)
            data["session"] = session
            try:
                return await handler(event, data)
            finally:
                if session.p is not None:
                    await store.save(user.id, session.p.to_dict())


router.message.middleware(PlayerMiddleware())
router.callback_query.middleware(PlayerMiddleware())


@contextlib.asynccontextmanager
async def other_player(uid: int):
    """Изменить состояние другого игрока (новичка) из чужого обработчика или таймера."""
    async with locks[uid]:
        raw = await store.load(uid)
        p = Player.from_dict(raw) if raw else None
        yield p
        if p is not None:
            await store.save(uid, p.to_dict())


# ---------- общие шаги ----------

def cui(p: Player | None, key: str, **kw) -> str:
    return engine.common_ui(p.lang if p else "ru", key, **kw)


async def ask_language(bot: Bot, chat: int, p: Player) -> None:
    p.phase = "lang"
    await bot.send_message(chat, LANGUAGE_PROMPT, reply_markup=kb([[(t, f"lang|{c}") for c, t in LANGUAGES.items()]]))


async def show_pick(bot: Bot, chat: int, p: Player) -> None:
    p.phase = "pick"
    rows = [[(engine.game_def(gid, p.lang)["menu_button"], f"game|{gid}")] for gid in engine.games]
    for key, g in p.games.items():
        if g.company:
            company = await store.get_company(g.company)
            if company:
                rows.append([(f"🏢 {company['name']}", f"game|{key}")])
    await bot.send_message(chat, cui(p, "pick_title") + "\n\n" + cui(p, "demo_note"), reply_markup=kb(rows))


async def enter_game(bot: Bot, chat: int, p: Player) -> None:
    """Входит в текущую игру: спрашивает имя, если его ещё нет, и продолжает с того же места."""
    r = await engine.make_run(chat, p)
    if r is None:
        await show_pick(bot, chat, p)
        return
    if not p.name:
        p.phase = "name"
        await bot.send_message(chat, engine.ui(r, "ask_name"))
        return
    p.phase = "game"
    await engine.resume(r)


async def current_run(message: Message, p: Player | None):
    """Run текущей игры или подсказка, как начать."""
    if p is None:
        await message.answer(cui(None, "start_first"))
        return None
    if p.phase != "game":
        await message.answer(cui(p, "start_first"))
        return None
    return await engine.make_run(message.chat.id, p)


# ---------- /start и deep links ----------

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, session: Session) -> None:
    p = session.p
    chat = message.chat.id
    arg = (command.args or "").strip()
    if arg:
        await deep_link(message, session, arg)
        return
    if p and p.current and p.current in p.games and p.name:
        await message.answer(
            cui(p, "start_existing", name=html.escape(p.name)),
            reply_markup=kb([[(cui(p, "continue_button"), "cont")], [(cui(p, "pick_button"), "pick")]]),
        )
        return
    session.p = p = p or Player()
    p.pending = None
    await ask_language(message.bot, chat, p)


async def deep_link(message: Message, session: Session, arg: str) -> None:
    chat = message.chat.id
    p = session.p
    kind, _, rest = arg.partition("_")
    if kind not in ("hr", "keep", "new"):
        session.p = p = p or Player()
        await ask_language(message.bot, chat, p)
        return
    if not store.supports_company:
        await message.answer(cui(p, "company_need_db"))
        return
    company_id, _, role = rest.partition("_")
    company = await store.get_company(company_id)
    if not company:
        await message.answer(cui(p, "company_not_found"))
        return
    tpl = engine.game_def(company["template"], company["lang"])

    if kind == "hr":
        company["hr_chat"] = chat
        await store.save_company(company_id, company)
        await message.answer(engine.sub(tpl["ui"]["hr_welcome"], {"company": html.escape(company["name"])}))
        return

    if kind == "keep":
        if role not in company["keepers"]:
            await message.answer(cui(p, "company_not_found"))
            return
        company["keepers"][role]["chat"] = chat
        await store.save_company(company_id, company)
        await message.answer(engine.sub(tpl["ui"]["keeper_welcome"], {"company": html.escape(company["name"])}))
        return

    # kind == "new": новичок компании
    session.p = p = p or Player()
    key = company_key(company_id)
    if key not in p.games:
        p.games[key] = Progress(game=company["template"], company=company_id)
    p.pending = key
    await ask_language(message.bot, chat, p)


# ---------- команды игрока ----------

@router.message(Command("demo"))
async def cmd_demo(message: Message, session: Session) -> None:
    p = session.p
    if p is None or p.phase == "lang":
        session.p = p = p or Player()
        await ask_language(message.bot, message.chat.id, p)
        return
    await show_pick(message.bot, message.chat.id, p)


@router.message(Command("chapters"))
async def cmd_chapters(message: Message, session: Session) -> None:
    r = await current_run(message, session.p)
    if r:
        await engine.show_menu(r)


@router.message(Command("hint"))
async def cmd_hint(message: Message, session: Session) -> None:
    r = await current_run(message, session.p)
    if r:
        await message.answer(engine.hint(r))


@router.message(Command("dossier"))
async def cmd_dossier(message: Message, session: Session) -> None:
    r = await current_run(message, session.p)
    if r:
        await message.answer(engine.dossier_text(r, final=r.g.phase == "done"))


@router.message(Command("team"))
async def cmd_team(message: Message, session: Session) -> None:
    r = await current_run(message, session.p)
    if r:
        await message.answer(engine.team_text(r))


# ---------- /newcompany: мастер создания компании ----------

@router.message(Command("newcompany"))
async def cmd_newcompany(message: Message, session: Session) -> None:
    session.p = p = session.p or Player()
    if message.from_user.id not in ADMIN_IDS:
        await message.answer(cui(p, "nc_not_admin"))
        return
    if not store.supports_company:
        await message.answer(cui(p, "company_need_db"))
        return
    p.wizard = {"back": p.phase if p.phase != "wizard" else "pick", "step": "template"}
    p.phase = "wizard"
    rows = [[(engine.game_def(gid, p.lang)["menu_button"], f"nc|{gid}")] for gid in engine.games]
    await message.answer(cui(p, "nc_template"), reply_markup=kb(rows))


async def wizard_text(message: Message, p: Player, text: str) -> None:
    w = p.wizard
    if w.get("step") == "name":
        w["name"] = text
        w["step"] = "keepers"
        w["keepers"] = {}
    elif w.get("step") == "keepers":
        roles = list(engine.game_def(w["game"], p.lang)["roles"])
        w["keepers"][roles[len(w["keepers"])]] = text
    else:
        await message.answer(cui(p, "nc_template"))
        return

    roles = engine.game_def(w["game"], p.lang)["roles"]
    left = [role for role in roles if role not in w["keepers"]]
    if left:
        await message.answer(cui(p, "nc_keeper", role=html.escape(roles[left[0]]["title"])))
        return

    company = {
        "template": w["game"],
        "name": w["name"],
        "lang": p.lang,
        "keepers": {role: {"name": name, "chat": None} for role, name in w["keepers"].items()},
        "hr_chat": None,
        "created_by": message.from_user.id,
    }
    company_id = await store.create_company(company)
    p.phase, p.wizard = w.get("back", "pick"), {}
    await send_company_links(message.bot, message.chat.id, p, company_id, company)


async def send_company_links(bot: Bot, chat: int, p: Player, company_id: str, company: dict) -> None:
    me = await bot.get_me()
    base = f"https://t.me/{me.username}?start="
    name = html.escape(company["name"])
    roles = engine.game_def(company["template"], p.lang)["roles"]
    links = [cui(p, "nc_link_hr", link=f"{base}hr_{company_id}")]
    for role, keeper in company["keepers"].items():
        links.append(cui(p, "nc_link_keeper", name=html.escape(keeper["name"]), role=html.escape(roles[role]["title"]), link=f"{base}keep_{company_id}_{role}"))
    links.append(cui(p, "nc_link_new", link=f"{base}new_{company_id}"))
    await bot.send_message(chat, cui(p, "nc_done", company=name) + "\n\n" + "\n\n".join(links), disable_web_page_preview=True)
    # Готовые тексты: каждый — отдельным сообщением, чтобы удобно переслать.
    await bot.send_message(chat, cui(p, "nc_forward_hr", company=name, link=f"{base}hr_{company_id}"), disable_web_page_preview=True)
    for role, keeper in company["keepers"].items():
        await bot.send_message(
            chat,
            cui(p, "nc_forward_keeper", name=html.escape(keeper["name"]), company=name, link=f"{base}keep_{company_id}_{role}"),
            disable_web_page_preview=True,
        )
    await bot.send_message(chat, cui(p, "nc_forward_new", company=name, link=f"{base}new_{company_id}"), disable_web_page_preview=True)


@router.callback_query(F.data.startswith("nc|"))
async def on_nc_template(cb: CallbackQuery, session: Session) -> None:
    p = session.p
    gid = cb.data.split("|", 1)[1]
    if p and p.phase == "wizard" and p.wizard.get("step") == "template" and gid in engine.games:
        p.wizard.update(game=gid, step="name")
        await engine.drop_kb(cb.message)
        await cb.message.answer(cui(p, "nc_name"))
    await cb.answer()


# ---------- кнопки игрока ----------

@router.callback_query(F.data.startswith("lang|"))
async def on_lang(cb: CallbackQuery, session: Session) -> None:
    lang = cb.data.split("|", 1)[1]
    session.p = p = session.p or Player()
    if lang in LANGUAGES and p.phase == "lang":
        p.lang = lang
        await engine.drop_kb(cb.message)
        if p.pending:
            p.current, p.pending = p.pending, None
            await enter_game(cb.bot, cb.message.chat.id, p)
        else:
            await show_pick(cb.bot, cb.message.chat.id, p)
    await cb.answer()


@router.callback_query(F.data.startswith("game|"))
async def on_game(cb: CallbackQuery, session: Session) -> None:
    p = session.p
    key = cb.data.split("|", 1)[1]
    if p is None:
        await cb.answer()
        return
    if key in engine.games and key not in p.games:
        p.games[key] = Progress(game=key)
    if key in p.games:
        p.current = key
        await engine.drop_kb(cb.message)
        await enter_game(cb.bot, cb.message.chat.id, p)
    await cb.answer()


@router.callback_query(F.data == "cont")
async def on_continue(cb: CallbackQuery, session: Session) -> None:
    await engine.drop_kb(cb.message)
    if session.p:
        await enter_game(cb.bot, cb.message.chat.id, session.p)
    await cb.answer()


@router.callback_query(F.data.in_({"pick", "demo"}))
async def on_pick(cb: CallbackQuery, session: Session) -> None:
    session.p = p = session.p or Player()
    await engine.drop_kb(cb.message)
    if cb.data == "pick":  # «Сменить язык или игру» после /start
        await ask_language(cb.bot, cb.message.chat.id, p)
    else:
        await show_pick(cb.bot, cb.message.chat.id, p)
    await cb.answer()


async def run_for_key(cb: CallbackQuery, p: Player | None, key: str):
    """Run для кнопки игры key; кнопка из другой игры переключает на неё."""
    if p is None or key not in p.games or p.phase in ("lang", "name", "wizard"):
        return None
    p.current, p.phase = key, "game"
    return await engine.make_run(cb.message.chat.id, p, key)


@router.callback_query(F.data.startswith("again|"))
async def on_again(cb: CallbackQuery, session: Session) -> None:
    p = session.p
    key = cb.data.split("|", 1)[1]
    if p and key in p.games:
        old = p.games[key]
        p.games[key] = Progress(game=old.game, company=old.company, hr_notified=old.hr_notified)
        p.current = key
        await engine.drop_kb(cb.message)
        await enter_game(cb.bot, cb.message.chat.id, p)
    await cb.answer()


@router.callback_query(F.data.startswith("menu|"))
async def on_menu(cb: CallbackQuery, session: Session) -> None:
    r = await run_for_key(cb, session.p, cb.data.split("|", 1)[1])
    if r:
        await engine.show_menu(r)
    await cb.answer()


@router.callback_query(F.data.startswith("ch|"))
async def on_chapter(cb: CallbackQuery, session: Session) -> None:
    _, key, ci = (cb.data.split("|") + ["", ""])[:3]
    r = await run_for_key(cb, session.p, key)
    if not r or not ci.isdigit():
        await cb.answer()
        return
    error = await engine.open_chapter(r, int(ci))
    if error is None:
        await engine.drop_kb(cb.message)
    await cb.answer(error or "", show_alert=bool(error))


@router.callback_query(F.data.startswith("s|"))
async def on_step(cb: CallbackQuery, session: Session) -> None:
    parts = cb.data.split("|", 5)
    p = session.p
    if len(parts) == 6 and p and parts[1] == p.current and p.phase == "game" and parts[2].isdigit() and parts[3].isdigit():
        _, key, ci, si, kind, arg = parts
        r = await engine.make_run(cb.message.chat.id, p, key)
        if r:
            await engine.on_step_callback(r, cb.message, int(ci), int(si), kind, arg)
    await cb.answer()


# ---------- хранитель подтверждает встречу ----------

@router.callback_query(F.data.startswith("kc|"))
async def on_keeper_confirm(cb: CallbackQuery, session: Session) -> None:
    mid = cb.data.split("|", 1)[1]
    meeting = await store.get_meeting(int(mid)) if mid.isdigit() and store.supports_company else None
    await engine.drop_kb(cb.message)
    if not meeting or meeting["done"]:
        await cb.message.answer(cui(session.p, "keeper_already"))
        await cb.answer()
        return
    await store.close_meeting(meeting["id"])
    if meeting["newbie_id"] == cb.from_user.id:  # проверка «сам себе хранитель»
        await credit_meeting(session.p, meeting, "confirmed")
    else:
        async with other_player(meeting["newbie_id"]) as newbie:
            await credit_meeting(newbie, meeting, "confirmed")
    await cb.message.answer(cui(session.p, "keeper_thanks"))
    await cb.answer()


async def credit_meeting(p: Player | None, meeting: dict, how: str) -> None:
    if p is None:
        return
    r = await engine.make_run(meeting["newbie_id"], p, meeting["game_key"])
    if r and r.g.phase == "play" and r.g.chapter == meeting["chapter"] and r.g.step == meeting["step"]:
        await engine.field_credit(r, meeting["role"], how)


async def timers_loop() -> None:
    """Раз в 5 минут: встречи, которые хранитель не подтвердил за 3 часа, засчитываются сами."""
    while True:
        await asyncio.sleep(TIMER_PERIOD)
        try:
            for meeting in await store.due_meetings(KEEPER_TIMEOUT):
                await store.close_meeting(meeting["id"])
                async with other_player(meeting["newbie_id"]) as newbie:
                    await credit_meeting(newbie, meeting, "busy")
        except Exception:
            log.exception("Ошибка при проверке таймеров")


@router.callback_query()
async def on_unknown(cb: CallbackQuery) -> None:
    await cb.answer()


# ---------- текст ----------

@router.message(F.text)
async def on_text(message: Message, session: Session) -> None:
    p = session.p
    chat = message.chat.id
    if p is None:
        await message.answer(cui(None, "start_first"))
        return
    text = message.text.strip()
    if p.phase == "lang":
        await ask_language(message.bot, chat, p)
    elif p.phase == "pick":
        await show_pick(message.bot, chat, p)
    elif p.phase == "wizard":
        if text and not text.startswith("/"):
            await wizard_text(message, p, text[:80])
    elif p.phase == "name":
        r = await engine.make_run(chat, p)
        if not text or text.startswith("/") or len(text) > NAME_MAX:
            await message.answer(engine.ui(r, "name_invalid") if r else cui(p, "start_first"))
            return
        p.name = text
        await enter_game(message.bot, chat, p)
    else:
        r = await engine.make_run(chat, p)
        if r is None:
            await show_pick(message.bot, chat, p)
        elif not await engine.on_text(r, text):
            await message.answer(engine.ui(r, "use_buttons"))


# ---------- запуск ----------

def build() -> tuple[Bot, Dispatcher]:
    token = (os.getenv("BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("Не задана переменная окружения BOT_TOKEN")
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    engine.bot = bot
    dp = Dispatcher()
    dp.include_router(router)
    tasks: list[asyncio.Task] = []

    async def on_startup() -> None:
        await store.start()
        if store.supports_company:
            tasks.append(asyncio.create_task(timers_loop()))

    async def on_shutdown() -> None:
        for t in tasks:
            t.cancel()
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
        # Пинг cron-job.org будит Render, а SELECT 1 не даёт уснуть базе (Supabase).
        try:
            await store.ping()
        except Exception:
            log.exception("База не ответила на пинг")
            return web.Response(text="db error", status=503)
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
