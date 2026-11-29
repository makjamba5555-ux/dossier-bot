"""Движок игры «Досье»: главы, шаги, очки, досье.

Весь сюжет берётся из cases/<game>.<lang>.json. Здесь только правила.
"""

from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

log = logging.getLogger("dossier-bot.game")

LANGUAGES = {"ru": "Русский", "en": "English"}
STEP_TYPES = {"message", "explore", "choice", "lock", "classify", "exam", "debrief"}


# ---------- состояние игрока ----------

@dataclass
class Player:
    phase: str = "lang"  # lang → name → play / menu → done
    lang: str = "ru"
    name: str = ""
    score: int = 100
    completed: dict[str, str] = field(default_factory=dict)  # id главы → когда пройдена (UTC, ISO)
    chapter: int | None = None  # индекс открытой главы
    step: int = 0
    sub: dict = field(default_factory=dict)  # состояние текущего шага
    hinted: list[str] = field(default_factory=list)  # шаги, где подсказка уже оплачена
    replay: bool = False  # повтор пройденной главы: без очков и без досье
    met: list[str] = field(default_factory=list)  # с кем из коллег уже познакомились (/team)
    traps: dict[str, str] = field(default_factory=dict)  # id главы → ловушка, на которую попался
    trap_now: bool = False  # попался ли на ловушку в текущем прохождении главы

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Player":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


# ---------- загрузка и проверка сюжета ----------

def load_game(cases_dir: Path, game_id: str) -> dict[str, dict]:
    games = {}
    for lang in LANGUAGES:
        with (cases_dir / f"{game_id}.{lang}.json").open(encoding="utf-8") as f:
            games[lang] = json.load(f)
        validate(games[lang], f"{game_id}.{lang}.json")
    counts = {lang: len(g["chapters"]) for lang, g in games.items()}
    if len(set(counts.values())) != 1:
        raise ValueError(f"Разное число глав в языковых версиях: {counts}")
    return games


def validate(game: dict, src: str) -> None:
    def fail(msg: str) -> None:
        raise ValueError(f"{src}: {msg}")

    release = game.get("release", "instant")
    if release not in ("instant", "daily"):
        fail(f"release должен быть instant или daily, а не {release!r}")
    if release == "daily":
        log.warning("%s: release=daily пока не реализован, главы открываются сразу (instant)", src)
    for key in ("ui", "scoring", "chapters", "people", "styles"):
        if key not in game:
            fail(f"нет раздела {key!r}")
    for ci, ch in enumerate(game["chapters"]):
        where = f"глава {ci + 1}"
        for key in ("id", "title", "day", "focus", "steps", "facts"):
            if key not in ch:
                fail(f"{where}: нет поля {key!r}")
        if ch["focus"] not in game["ui"]["focus"]:
            fail(f"{where}: неизвестный focus {ch['focus']!r}")
        has_trap = chapter_trap(ch) is not None
        for si, st in enumerate(ch["steps"]):
            w = f"{where}, шаг {si + 1}"
            t = st.get("type")
            if t not in STEP_TYPES:
                fail(f"{w}: неизвестный тип шага {t!r}")
            for pid in st.get("people", []) + st.get("meet", []):
                if pid not in game["people"]:
                    fail(f"{w}: нет персонажа {pid!r} в разделе people")
            if t == "choice":
                ids = [o["id"] for o in st["options"]]
                if st["correct"] not in ids:
                    fail(f"{w}: correct={st['correct']!r} нет среди вариантов")
            elif t == "explore":
                ids = explore_ids(st)
                for r in st.get("required", []):
                    if r not in ids:
                        fail(f"{w}: required {r!r} нет среди предметов")
            elif t == "lock":
                if not st.get("passwords"):
                    fail(f"{w}: нет списка passwords")
            elif t == "classify":
                labels = {lb["id"] for lb in st["labels"]}
                for obj in st["objects"]:
                    if obj["correct"] not in labels:
                        fail(f"{w}: метки {obj['correct']!r} нет в labels")
            elif t == "debrief":
                for key in ("caught", "avoided", "explain", "rule"):
                    if key not in st:
                        fail(f"{w}: в разборе нет поля {key!r}")
                if not has_trap:
                    fail(f"{w}: разбор есть, а ловушки (trap) в главе нет")
            elif t == "exam":
                for qi, q in enumerate(st["questions"]):
                    if q["correct"] not in [o["id"] for o in q["options"]]:
                        fail(f"{w}, вопрос {qi + 1}: правильного варианта нет среди вариантов")


def chapter_trap(ch: dict) -> str | None:
    """Название искажения-ловушки главы: первый вариант с пометкой trap."""
    for st in ch["steps"]:
        for o in st.get("options", []):
            if o.get("trap"):
                return o["trap"]
    return None


def explore_ids(st: dict) -> list[str]:
    ids = []
    for it in st["items"]:
        ids.append(it["id"])
        if "reveal" in it:
            ids.append(it["reveal"]["id"])
    return ids


# ---------- утилиты ----------

def as_list(value) -> list[str]:
    return value if isinstance(value, list) else [value]


def normalize_answer(text: str) -> str:
    return re.sub(r"[\s\-‐‑‒–—_.]+", "", text).upper().replace("Ё", "Е")


def kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


def plural(n: int, forms: list[str], lang: str) -> str:
    if lang == "ru":
        n10, n100 = n % 10, n % 100
        if n10 == 1 and n100 != 11:
            return forms[0]
        if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
            return forms[1]
        return forms[2]
    return forms[0] if n == 1 else forms[-1]


# ---------- движок ----------

class Engine:
    def __init__(self, games: dict[str, dict]):
        self.games = games

    # --- доступ к сюжету ---

    def g(self, p: Player) -> dict:
        return self.games[p.lang]

    def chapters(self, p: Player) -> list[dict]:
        return self.g(p)["chapters"]

    def chapter(self, p: Player) -> dict:
        return self.chapters(p)[p.chapter]

    def step_def(self, p: Player) -> dict:
        return self.chapter(p)["steps"][p.step]

    def scoring(self, p: Player) -> dict:
        return self.g(p)["scoring"]

    def fmt(self, text: str, p: Player, **kw) -> str:
        sc = self.scoring(p)
        values = {
            "name": html.escape(p.name),
            "score": str(p.score),
            "rank": self.rank(p),
            "hint_cost": self.points(sc["hint"], p),
            "wrong_cost": self.points(sc["wrong"], p),
            "exam_cost": self.points(sc["exam_wrong"], p),
            **{k: str(v) for k, v in kw.items()},
        }
        return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), text)

    def ui(self, p: Player, key: str, **kw) -> str:
        return self.fmt(self.g(p)["ui"][key], p, **kw)

    def points(self, n: int, p: Player) -> str:
        return f"{n} {plural(n, self.g(p)['ui']['points_forms'], p.lang)}"

    def rank(self, p: Player) -> str:
        for r in self.scoring(p)["ranks"]:
            if p.score >= r["min"]:
                return r["title"]
        return self.scoring(p)["ranks"][-1]["title"]

    def new_player(self, lang: str = "ru") -> Player:
        return Player(lang=lang, score=self.games[lang]["scoring"]["start"])

    def available(self, p: Player, ci: int) -> bool:
        # release="instant": глава открыта, как только пройдена предыдущая.
        # Для "daily" в p.completed уже хранится время прохождения каждой главы.
        return ci == 0 or self.chapters(p)[ci - 1]["id"] in p.completed

    def penalize(self, p: Player, kind: str) -> str:
        """Снимает очки и возвращает строку-пометку (или пустую при повторе главы)."""
        if p.replay:
            return ""
        n = self.scoring(p)[kind]
        p.score = max(0, p.score - n)
        return "\n\n" + self.ui(p, "penalty", n=n, points=plural(n, self.g(p)["ui"]["points_forms"], p.lang))

    def cb(self, p: Player, kind: str, arg: str = "") -> str:
        return f"s:{p.chapter}:{p.step}:{kind}:{arg}"

    async def send(self, bot: Bot, chat: int, text: str, p: Player, markup=None) -> Message:
        return await bot.send_message(chat, self.fmt(text, p), reply_markup=markup)

    async def drop_kb(self, msg: Message | None) -> None:
        if msg is None:
            return
        try:
            await msg.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    # --- меню и главы ---

    async def show_menu(self, bot: Bot, chat: int, p: Player) -> None:
        lines = [self.ui(p, "menu_title"), ""]
        rows = []
        for ci, ch in enumerate(self.chapters(p)):
            if ch["id"] in p.completed:
                icon = "✅"
            elif self.available(p, ci):
                icon = "▶️"
            else:
                icon = "🔒"
            focus = self.g(p)["ui"]["focus"][ch["focus"]]
            lines.append(self.ui(p, "menu_line", icon=icon, title=ch["title"], day=ch["day"], focus=focus))
            rows.append([(f"{icon} {ch['title']}", f"ch:{ci}")])
        await bot.send_message(chat, "\n".join(lines), reply_markup=kb(rows))

    async def open_chapter(self, bot: Bot, chat: int, p: Player, ci: int) -> str | None:
        """Открывает главу из меню. Возвращает текст ошибки, если глава закрыта."""
        if not 0 <= ci < len(self.chapters(p)):
            return None
        if not self.available(p, ci):
            return self.ui(p, "locked")
        if p.phase == "play" and p.chapter == ci:
            await self.start_step(bot, chat, p, p.step)  # продолжить текущую главу
            return None
        await self.start_chapter(bot, chat, p, ci)
        return None

    async def start_chapter(self, bot: Bot, chat: int, p: Player, ci: int) -> None:
        p.phase, p.chapter, p.trap_now = "play", ci, False
        p.replay = self.chapters(p)[ci]["id"] in p.completed
        ch = self.chapter(p)
        header = self.ui(p, "chapter_header", title=ch["title"], day=ch["day"])
        if p.replay:
            header += "\n\n" + self.ui(p, "replay_note")
        await bot.send_message(chat, header)
        await self.start_step(bot, chat, p, 0)

    async def start_step(self, bot: Bot, chat: int, p: Player, si: int) -> None:
        ch = self.chapter(p)
        if si >= len(ch["steps"]):
            await self.finish_chapter(bot, chat, p)
            return
        p.step, p.sub = si, {}
        st = ch["steps"][si]
        t = st["type"]

        if t in ("message", "debrief"):
            texts = as_list(st["text"]) if t == "message" else [self.debrief_text(p, st)]
            texts += [self.person_card(p, pid) for pid in st.get("people", [])]
            new = [pid for pid in st.get("people", []) + st.get("meet", []) if pid not in p.met]
            p.met += new
            met_note = [pid for pid in st.get("meet", []) if pid in new]
            if met_note:
                names = ", ".join(self.g(p)["people"][pid]["name"] for pid in met_note)
                texts.append(self.ui(p, "team_added", names=names))
            if st.get("auto"):
                for text in texts:
                    await self.send(bot, chat, text, p)
                await self.start_step(bot, chat, p, si + 1)
                return
            for text in texts[:-1]:
                await self.send(bot, chat, text, p)
            await self.send(bot, chat, texts[-1], p, self.next_kb(p, st))

        elif t == "explore":
            p.sub["found"] = []
            m = await self.send(bot, chat, st["text"], p, self.explore_kb(p, st))
            p.sub["msg"] = m.message_id

        elif t == "choice":
            await self.send_choice(bot, chat, p, st)

        elif t == "lock":
            for text in as_list(st["prompt"]):
                await self.send(bot, chat, text, p)

        elif t == "classify":
            p.sub["done"] = []
            m = await self.send(bot, chat, st["text"], p, self.classify_kb(p, st))
            p.sub["msg"] = m.message_id

        elif t == "exam":
            p.sub.update(q=0, right=0)
            if st.get("intro"):
                await self.send(bot, chat, st["intro"], p)
            await self.send_exam_question(bot, chat, p, st)

    def next_kb(self, p: Player, st: dict) -> InlineKeyboardMarkup:
        return kb([[(st.get("button") or self.ui(p, "next"), self.cb(p, "next"))]])

    async def finish_chapter(self, bot: Bot, chat: int, p: Player) -> None:
        ch, ci = self.chapter(p), p.chapter
        if not p.replay:
            p.completed[ch["id"]] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        facts = "\n".join(f"• {f}" for f in ch["facts"])
        await bot.send_message(chat, f"{self.ui(p, 'facts_title')}\n{self.fmt(facts, p)}")
        if ch.get("postcard"):
            await self.send(bot, chat, ch["postcard"], p)

        if ci == len(self.chapters(p)) - 1:
            await self.finale(bot, chat, p)
            return

        p.phase, p.chapter, p.replay, p.sub = "menu", None, False, {}
        nxt = self.chapters(p)[ci + 1]
        await bot.send_message(
            chat,
            self.ui(p, "chapter_done"),
            reply_markup=kb([
                [(self.ui(p, "next_chapter_button", title=nxt["title"]), f"ch:{ci + 1}")],
                [(self.ui(p, "menu_button"), "menu")],
            ]),
        )

    async def finale(self, bot: Bot, chat: int, p: Player) -> None:
        p.phase, p.chapter, p.replay, p.sub = "done", None, False, {}
        await bot.send_message(chat, self.dossier_text(p, final=True))
        await bot.send_message(chat, self.traps_text(p))
        await bot.send_message(
            chat,
            self.ui(p, "certificate"),
            reply_markup=kb([[(self.ui(p, "restart_button"), "restart")], [(self.ui(p, "menu_button"), "menu")]]),
        )

    # --- досье ---

    def dossier_text(self, p: Player, final: bool = False) -> str:
        lines = [self.ui(p, "final_title" if final else "dossier_title"), ""]
        if p.name:
            lines.append(self.ui(p, "dossier_name"))
        lines.append(self.ui(p, "final_score") if final else self.ui(p, "dossier_score"))
        if final:
            lines += ["", self.ui(p, "style_line", style=self.style(p)), self.ui(p, "style_note")]
        done = [ch for ch in self.chapters(p) if ch["id"] in p.completed]
        if not done:
            lines += ["", self.ui(p, "dossier_empty")]
        for ch in done:
            lines += ["", f"<b>{ch['title']}</b>"] + [f"• {self.fmt(f, p)}" for f in ch["facts"]]
        asks = [ch["ghost_ask"] for ch in done if ch.get("ghost_ask")]
        if asks and not final:
            lines += ["", self.ui(p, "postcards_title")] + [f"{i}. {a}" for i, a in enumerate(asks, 1)]
        return "\n".join(lines)

    def style(self, p: Player) -> str:
        caught = len(p.traps)
        for s in self.g(p)["styles"]:
            if caught <= s["max_traps"]:
                return s["title"]
        return self.g(p)["styles"][-1]["title"]

    def traps_text(self, p: Player) -> str:
        lines = [self.ui(p, "traps_title"), ""]
        for ch in self.chapters(p):
            trap = chapter_trap(ch)
            if trap:
                key = "trap_caught" if ch["id"] in p.traps else "trap_avoided"
                lines.append(self.ui(p, key, trap=trap))
        return "\n".join(lines)

    # --- коллеги ---

    def person_card(self, p: Player, pid: str) -> str:
        person = self.g(p)["people"][pid]
        return self.ui(
            p, "person_card",
            emoji=person.get("emoji", "👤"), name=person["name"], role=person["role"],
            about=person["about"], traits=", ".join(person["traits"]),
        )

    def team_text(self, p: Player) -> str:
        if not p.met:
            return self.ui(p, "team_empty")
        people = self.g(p)["people"]
        cards = [self.person_card(p, pid) for pid in people if pid in p.met]
        return self.ui(p, "team_title") + "\n\n" + "\n\n".join(cards)

    # --- разбор ---

    def debrief_text(self, p: Player, st: dict) -> str:
        verdict = st["caught"] if p.trap_now else st["avoided"]
        return self.ui(p, "debrief", verdict=self.fmt(verdict, p), explain=self.fmt(st["explain"], p), rule=self.fmt(st["rule"], p))

    # --- подсказки ---

    def hint(self, p: Player) -> str:
        if p.phase != "play":
            return self.ui(p, "hint_none")
        st = self.step_def(p)
        if not st.get("hint"):
            return self.ui(p, "hint_missing")
        key = f"{self.chapter(p)['id']}:{p.step}"
        note = ""
        if key not in p.hinted and not p.replay:
            p.hinted.append(key)
            note = self.penalize(p, "hint")
        return "💡 " + self.fmt(st["hint"], p) + note

    # --- шаги: обработка нажатий ---

    async def on_step_callback(self, bot: Bot, msg: Message, p: Player, ci: int, si: int, kind: str, arg: str) -> None:
        if p.phase != "play" or p.chapter != ci or p.step != si:
            return  # кнопка от старого сообщения
        chat = msg.chat.id
        st = self.step_def(p)
        t = st["type"]

        if kind == "next":
            ready = (
                t in ("message", "debrief")
                or (t == "lock" and p.sub.get("solved"))
                or (t == "explore" and self.explore_complete(p, st))
                or (t == "classify" and len(p.sub.get("done", [])) == len(st["objects"]))
            )
            if ready:
                await self.drop_kb(msg)
                await self.start_step(bot, chat, p, si + 1)
        elif kind == "item" and t == "explore":
            await self.on_explore(bot, msg, p, st, arg)
        elif kind == "opt" and t == "choice":
            await self.on_choice(bot, msg, p, st, arg)
        elif kind == "cls" and t == "classify":
            await self.on_classify(bot, msg, p, st, arg)
        elif kind == "ex" and t == "exam":
            await self.on_exam(bot, msg, p, st, arg)

    # explore

    def explore_required(self, st: dict) -> list[str]:
        return st.get("required") or explore_ids(st)

    def explore_complete(self, p: Player, st: dict) -> bool:
        return all(i in p.sub.get("found", []) for i in self.explore_required(st))

    def explore_kb(self, p: Player, st: dict) -> InlineKeyboardMarkup:
        found = p.sub.get("found", [])
        buttons = []
        for it in st["items"]:
            done = it["id"] in found and ("reveal" not in it or it["reveal"]["id"] in found)
            label = f"✅ {it['button']}" if done else it["button"]
            buttons.append((label, self.cb(p, "item", it["id"])))
        per_row = 3 if len(buttons) == 3 else 2
        return kb([buttons[i:i + per_row] for i in range(0, len(buttons), per_row)])

    async def on_explore(self, bot: Bot, msg: Message, p: Player, st: dict, arg: str) -> None:
        chat = msg.chat.id
        found = p.sub.setdefault("found", [])
        items = {it["id"]: it for it in st["items"]}
        reveals = {it["reveal"]["id"]: it for it in st["items"] if "reveal" in it}
        complete_before = self.explore_complete(p, st)

        if arg in items:
            it = items[arg]
            if arg not in found:
                found.append(arg)
            markup = None
            if "reveal" in it and it["reveal"]["id"] not in found:
                markup = kb([[(it["reveal"]["button"], self.cb(p, "item", it["reveal"]["id"]))]])
            await self.send(bot, chat, it["text"], p, markup)
        elif arg in reveals:
            parent = reveals[arg]
            if parent["id"] not in found or arg in found:
                return
            found.append(arg)
            rv = parent["reveal"]
            await self.drop_kb(msg)
            parts = [rv["text"]] if rv.get("text") else []
            parts.append(f"<tg-spoiler>{rv['secret']}</tg-spoiler>")
            await self.send(bot, chat, "\n".join(parts), p)
            if rv.get("followup"):
                await self.send(bot, chat, rv["followup"], p)
        else:
            return

        if p.sub.get("msg"):
            try:
                await bot.edit_message_reply_markup(chat_id=chat, message_id=p.sub["msg"], reply_markup=self.explore_kb(p, st))
            except Exception:
                pass  # разметка не изменилась или сообщение устарело
        if not complete_before and self.explore_complete(p, st):
            await self.send(bot, chat, st["done"], p, self.next_kb(p, st))

    # choice

    async def send_choice(self, bot: Bot, chat: int, p: Player, st: dict, prefix: str = "") -> None:
        opts = [(o["label"], self.cb(p, "opt", o["id"])) for o in st["options"]]
        short = len(opts) <= 3 and all(len(o[0]) <= 12 for o in opts)
        rows = [opts] if short else [[o] for o in opts]
        text = (prefix + "\n\n" if prefix else "") + st["question"]
        await self.send(bot, chat, text, p, kb(rows))

    async def on_choice(self, bot: Bot, msg: Message, p: Player, st: dict, arg: str) -> None:
        options = {o["id"]: o for o in st["options"]}
        if arg not in options:
            return
        chat = msg.chat.id
        await self.drop_kb(msg)
        first_try = not p.sub.get("tried")
        p.sub["tried"] = True
        trap = options[arg].get("trap")
        if first_try and trap:
            p.trap_now = True  # попался на ловушку-искажение с первой попытки
            if not p.replay:
                p.traps[self.chapter(p)["id"]] = trap
        if arg == st["correct"]:
            if st.get("right"):
                await self.send(bot, chat, st["right"], p)
            await self.start_step(bot, chat, p, p.step + 1)
            return
        why = options[arg].get("wrong") or st.get("wrong") or self.ui(p, "wrong_default")
        note = self.penalize(p, "wrong")
        await self.send(bot, chat, why + note, p)
        await self.send_choice(bot, chat, p, st)

    # lock

    async def on_text(self, bot: Bot, chat: int, p: Player, text: str) -> bool:
        """Пароль для шага lock. Возвращает False, если сейчас пароль не ждём."""
        if p.phase != "play":
            return False
        st = self.step_def(p)
        if st["type"] != "lock" or p.sub.get("solved"):
            return False
        accepted = {normalize_answer(pw) for pw in st["passwords"]}
        if normalize_answer(text) in accepted:
            p.sub["solved"] = True
            await self.send(bot, chat, st["success"], p, self.next_kb(p, st))
        else:
            await self.send(bot, chat, st["wrong"] + self.penalize(p, "wrong"), p)
        return True

    # classify

    def classify_kb(self, p: Player, st: dict) -> InlineKeyboardMarkup:
        done = p.sub.get("done", [])
        labels = {lb["id"]: lb["label"] for lb in st["labels"]}
        rows = []
        for i, obj in enumerate(st["objects"]):
            if i in done:
                rows.append([(f"{obj['short']} · ✅ {labels[obj['correct']]}", self.cb(p, "noop"))])
            else:
                rows.append([(f"{obj['short']} · {lb['label']}", self.cb(p, "cls", f"{i}.{lb['id']}")) for lb in st["labels"]])
        return kb(rows)

    async def on_classify(self, bot: Bot, msg: Message, p: Player, st: dict, arg: str) -> None:
        idx, _, label = arg.partition(".")
        if not idx.isdigit() or int(idx) >= len(st["objects"]):
            return
        i = int(idx)
        done = p.sub.setdefault("done", [])
        if i in done:
            return
        chat = msg.chat.id
        obj = st["objects"][i]
        if label == obj["correct"]:
            done.append(i)
            try:
                await msg.edit_reply_markup(reply_markup=self.classify_kb(p, st))
            except Exception:
                pass
            if len(done) == len(st["objects"]):
                await self.send(bot, chat, st["done"], p, self.next_kb(p, st))
        else:
            await self.send(bot, chat, f"{obj['short']}: {obj['wrong']}" + self.penalize(p, "wrong"), p)

    # exam

    async def send_exam_question(self, bot: Bot, chat: int, p: Player, st: dict) -> None:
        qi = p.sub["q"]
        q = st["questions"][qi]
        counter = self.ui(p, "exam_counter", n=qi + 1, total=len(st["questions"]))
        rows = [[(o["label"], self.cb(p, "ex", f"{qi}.{o['id']}"))] for o in q["options"]]
        await self.send(bot, chat, f"{counter}\n\n{q['question']}", p, kb(rows))

    async def on_exam(self, bot: Bot, msg: Message, p: Player, st: dict, arg: str) -> None:
        qi, _, opt = arg.partition(".")
        if not qi.isdigit() or int(qi) != p.sub.get("q"):
            return
        chat = msg.chat.id
        q = st["questions"][int(qi)]
        await self.drop_kb(msg)
        if opt == q["correct"]:
            p.sub["right"] += 1
            await bot.send_message(chat, self.ui(p, "exam_right"))
        else:
            answer = next(o["label"] for o in q["options"] if o["id"] == q["correct"])
            await bot.send_message(chat, self.ui(p, "exam_wrong", answer=html.escape(answer)) + self.penalize(p, "exam_wrong"))
        p.sub["q"] += 1
        if p.sub["q"] < len(st["questions"]):
            await self.send_exam_question(bot, chat, p, st)
        else:
            await bot.send_message(chat, self.ui(p, "exam_result", right=p.sub["right"], total=len(st["questions"])))
            await self.start_step(bot, chat, p, p.step + 1)
