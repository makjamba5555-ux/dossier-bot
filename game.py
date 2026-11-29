"""Движок игр «Досье»: главы, шаги, значки, досье, полевые задания.

Сюжет каждой игры берётся из cases/<игра>.<lang>.json, общие тексты — из
cases/common.<lang>.json. Здесь только правила, никакого сюжета.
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
COMMON = "common"
STEP_TYPES = {"message", "explore", "choice", "lock", "classify", "field", "debrief", "exam"}
FOCUSES = {"connection", "compliance", "clarification", "culture"}


# ---------- состояние ----------

@dataclass
class Progress:
    """Прогресс в одной игре (демо или игра компании)."""

    game: str
    company: str | None = None
    phase: str = "new"  # new → play / menu → done
    completed: dict[str, str] = field(default_factory=dict)  # id главы → когда пройдена (UTC)
    chapter: int | None = None
    step: int = 0
    sub: dict = field(default_factory=dict)  # состояние текущего шага
    run: dict = field(default_factory=dict)  # отметки текущего прохождения главы
    replay: bool = False  # повтор пройденной главы: значки и досье не меняются
    met: list[str] = field(default_factory=list)  # с кем из коллег познакомился (/team)
    traps: dict[str, str] = field(default_factory=dict)  # id главы → ловушка, на которую попался
    badges: list[list[str]] = field(default_factory=list)  # [id значка, id главы]
    hr_notified: bool = False


@dataclass
class Player:
    lang: str = "ru"
    name: str = ""
    phase: str = "lang"  # lang → pick → name → game; wizard — мастер /newcompany
    current: str | None = None  # ключ текущей игры: "atlas" или "c-<id компании>"
    pending: str | None = None  # игра, которую начнём после выбора языка и имени
    games: dict[str, Progress] = field(default_factory=dict)
    hints: int = 0
    wizard: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Player":
        known = {f.name for f in fields(cls)}
        pknown = {f.name for f in fields(Progress)}
        p = cls(**{k: v for k, v in data.items() if k in known and k != "games"})
        p.games = {k: Progress(**{a: b for a, b in v.items() if a in pknown}) for k, v in data.get("games", {}).items()}
        return p


@dataclass
class Run:
    """Всё, что нужно для хода: игрок, его прогресс, сюжет и компания."""

    uid: int
    p: Player
    key: str
    g: Progress
    game: dict
    company: dict | None = None


def company_key(company_id: str) -> str:
    return f"c-{company_id}"


# ---------- загрузка и проверка сюжетов ----------

def load_games(cases_dir: Path) -> dict[str, dict[str, dict]]:
    """Возвращает {id игры: {язык: сюжет}}; общие тексты уже подмешаны."""
    common = {lang: read_json(cases_dir / f"{COMMON}.{lang}.json") for lang in LANGUAGES}
    ids = sorted({p.name.split(".")[0] for p in cases_dir.glob("*.json")} - {COMMON})
    games: dict[str, dict[str, dict]] = {}
    for gid in ids:
        games[gid] = {}
        for lang in LANGUAGES:
            src = f"{gid}.{lang}.json"
            game = read_json(cases_dir / src)
            base = common[lang]
            game["id"] = gid
            game["ui"] = {**base["ui"], **game.get("ui", {})}
            game["badges"] = {**base["badges"], **game.get("special_badges", {})}
            game.setdefault("styles", base["styles"])
            validate(game, src)
            games[gid][lang] = game
        counts = {lang: len(g["chapters"]) for lang, g in games[gid].items()}
        if len(set(counts.values())) != 1:
            raise ValueError(f"{gid}: разное число глав в языковых версиях: {counts}")
    if not games:
        raise ValueError("В папке cases нет ни одной игры")
    return dict(sorted(games.items(), key=lambda kv: kv[1]["ru"].get("order", 99)))


def read_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def validate(game: dict, src: str) -> None:
    def fail(msg: str) -> None:
        raise ValueError(f"{src}: {msg}")

    for key in ("title", "menu_button", "format", "roles", "ranks", "people", "chapters"):
        if key not in game:
            fail(f"нет раздела {key!r}")
    if game["format"] not in ("week", "shifts"):
        fail("format должен быть week или shifts")
    release = game.get("release", "instant")
    if release not in ("instant", "daily"):
        fail(f"release должен быть instant или daily, а не {release!r}")
    if release == "daily":
        log.warning("%s: release=daily пока не реализован, главы открываются сразу", src)
    for role, info in game["roles"].items():
        if info.get("person") not in game["people"]:
            fail(f"роль {role!r}: нет персонажа {info.get('person')!r}")

    for ci, ch in enumerate(game["chapters"]):
        where = f"глава {ci + 1}"
        for key in ("id", "title", "day", "focus", "steps", "facts"):
            if key not in ch:
                fail(f"{where}: нет поля {key!r}")
        if ch["focus"] not in FOCUSES:
            fail(f"{where}: неизвестный focus {ch['focus']!r}")
        has_trap = chapter_trap(ch) is not None
        for si, st in enumerate(ch["steps"]):
            w = f"{where}, шаг {si + 1}"
            t = st.get("type")
            if t not in STEP_TYPES:
                fail(f"{w}: неизвестный тип шага {t!r}")
            for pid in st.get("people", []) + st.get("meet", []):
                if pid not in game["people"]:
                    fail(f"{w}: нет персонажа {pid!r}")
            badge = st.get("badge")
            if badge and badge not in game["badges"]:
                fail(f"{w}: неизвестный значок {badge!r}")
            if t == "choice":
                if st["correct"] not in [o["id"] for o in st["options"]]:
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
            elif t == "field":
                if not st.get("keepers") or not st.get("codes"):
                    fail(f"{w}: у полевого задания нужны keepers и codes")
                for kp in st["keepers"]:
                    if kp["role"] not in game["roles"]:
                        fail(f"{w}: неизвестная роль {kp['role']!r}")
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
    return re.sub(r"[\s\-‐‑‒–—_.,!«»\"']+", "", text).upper().replace("Ё", "Е")


def code_matches(text: str, codes: list[str], any_order: bool) -> bool:
    if any_order:
        words = sorted(normalize_answer(w) for w in text.split() if normalize_answer(w))
        return any(words == sorted(normalize_answer(w) for w in c.split()) for c in codes)
    return normalize_answer(text) in {normalize_answer(c) for c in codes}


def kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


# ---------- движок ----------

class Engine:
    def __init__(self, games: dict[str, dict[str, dict]], store):
        self.games = games
        self.store = store
        self.bot: Bot | None = None

    # --- доступ к сюжету и тексты ---

    def game_def(self, gid: str, lang: str) -> dict:
        return self.games[gid][lang]

    def common_ui(self, lang: str, key: str, **kw) -> str:
        """Текст из общего словаря (первой по порядку игры — у всех он одинаковый)."""
        any_game = next(iter(self.games.values()))[lang]
        return self.sub(any_game["ui"][key], kw)

    @staticmethod
    def sub(text: str, values: dict) -> str:
        return re.sub(r"\{([\w:]+)\}", lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), text)

    def keeper_name(self, r: Run, role: str) -> str:
        if r.company:
            return r.company["keepers"].get(role, {}).get("name") or role
        return r.game["people"][r.game["roles"][role]["person"]]["name"]

    def fmt(self, r: Run, text: str, **kw) -> str:
        values = {"name": html.escape(r.p.name), "currency": r.game.get("currency", "")}
        for role in r.game["roles"]:
            values[f"keeper:{role}"] = html.escape(self.keeper_name(r, role))
        values.update({k: str(v) for k, v in kw.items()})
        return self.sub(text, values)

    def ui(self, r: Run, key: str, **kw) -> str:
        return self.fmt(r, r.game["ui"][key], **kw)

    def chapters(self, r: Run) -> list[dict]:
        return r.game["chapters"]

    def chapter(self, r: Run) -> dict:
        return self.chapters(r)[r.g.chapter]

    def step_def(self, r: Run) -> dict:
        return self.chapter(r)["steps"][r.g.step]

    async def make_run(self, uid: int, p: Player, key: str | None = None) -> Run | None:
        key = key or p.current
        g = p.games.get(key) if key else None
        if g is None:
            return None
        company = await self.store.get_company(g.company) if g.company else None
        return Run(uid=uid, p=p, key=key, g=g, game=self.game_def(g.game, p.lang), company=company)

    async def send(self, r: Run, text: str, markup=None) -> Message:
        return await self.bot.send_message(r.uid, self.fmt(r, text), reply_markup=markup)

    async def drop_kb(self, msg: Message | None) -> None:
        if msg is None:
            return
        try:
            await msg.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    def cb(self, r: Run, kind: str, arg: str = "") -> str:
        return f"s|{r.key}|{r.g.chapter}|{r.g.step}|{kind}|{arg}"

    def next_kb(self, r: Run, st: dict) -> InlineKeyboardMarkup:
        return kb([[(st.get("button") or self.ui(r, "next"), self.cb(r, "next"))]])

    # --- значки, звания, стиль ---

    def badge_line(self, r: Run, badges: list[str]) -> str:
        """Значки одной строкой: 🔎×3 🧠×2 🎯 (6)."""
        if not badges:
            return "—"
        parts = []
        for bid, info in r.game["badges"].items():
            n = badges.count(bid)
            if n:
                parts.append(info["icon"] + (f"×{n}" if n > 1 else ""))
        return " ".join(parts) + f" ({len(badges)})"

    def badge_list(self, r: Run, badges: list[str]) -> list[str]:
        lines = []
        for bid, info in r.game["badges"].items():
            n = badges.count(bid)
            if n:
                lines.append(f"{info['icon']} {info['title']}" + (f" ×{n}" if n > 1 else ""))
        return lines

    def rank(self, r: Run) -> str:
        n = len(r.g.badges)
        title = r.game["ranks"][0]["title"]
        for rk in sorted(r.game["ranks"], key=lambda x: x["min"]):
            if n >= rk["min"]:
                title = rk["title"]
        return title

    def style(self, r: Run) -> str:
        total = sum(1 for ch in self.chapters(r) if chapter_trap(ch))
        share = len(r.g.traps) / total if total else 0
        for s in r.game["styles"]:
            if share <= s["max_share"]:
                return s["title"]
        return r.game["styles"][-1]["title"]

    # --- меню и главы ---

    def available(self, r: Run, ci: int) -> bool:
        # release="instant": глава открыта, как только пройдена предыдущая.
        # Для "daily" в g.completed уже хранится время прохождения каждой главы.
        return ci == 0 or self.chapters(r)[ci - 1]["id"] in r.g.completed

    async def show_menu(self, r: Run) -> None:
        lines = [self.ui(r, "menu_title", title=r.game["title"]), ""]
        rows = []
        for ci, ch in enumerate(self.chapters(r)):
            if ch["id"] in r.g.completed:
                icon = "✅"
            elif self.available(r, ci):
                icon = "▶️"
            else:
                icon = "🔒"
            focus = r.game["ui"]["focus"][ch["focus"]]
            lines.append(self.ui(r, "menu_line", icon=icon, title=ch["title"], day=ch["day"], focus=focus))
            rows.append([(f"{icon} {ch['title']}", f"ch|{r.key}|{ci}")])
        await self.bot.send_message(r.uid, "\n".join(lines), reply_markup=kb(rows))

    async def open_chapter(self, r: Run, ci: int) -> str | None:
        """Открывает главу из меню. Возвращает текст ошибки, если глава закрыта."""
        if not 0 <= ci < len(self.chapters(r)):
            return None
        if not self.available(r, ci):
            return self.ui(r, "locked")
        if r.g.phase == "play" and r.g.chapter == ci:
            await self.resume_step(r)
            return None
        await self.start_chapter(r, ci)
        return None

    async def begin(self, r: Run) -> None:
        """Первый вход в игру: приветствие и первая глава."""
        await self.send(r, r.game["ui"]["game_intro"])
        await self.start_chapter(r, 0)

    async def resume(self, r: Run) -> None:
        if r.g.phase == "new":
            await self.begin(r)
        elif r.g.phase == "play":
            await self.resume_step(r)
        else:
            await self.show_menu(r)

    async def start_chapter(self, r: Run, ci: int) -> None:
        r.g.phase, r.g.chapter = "play", ci
        r.g.replay = self.chapters(r)[ci]["id"] in r.g.completed
        r.g.run = {"note": False, "trap": False, "first_try": None, "meetings": 0, "special": []}
        ch = self.chapter(r)
        header = self.ui(r, "chapter_header", title=ch["title"], day=ch["day"])
        if r.g.replay:
            header += "\n\n" + self.ui(r, "replay_note")
        await self.bot.send_message(r.uid, header)
        await self.start_step(r, 0)

    async def resume_step(self, r: Run) -> None:
        st = self.step_def(r)
        if st["type"] == "field" and r.g.sub.get("credited") is not None:
            await self.field_show(r, st)  # не создаём встречи заново
        else:
            await self.start_step(r, r.g.step)

    async def start_step(self, r: Run, si: int) -> None:
        ch = self.chapter(r)
        if si >= len(ch["steps"]):
            await self.finish_chapter(r)
            return
        r.g.step, r.g.sub = si, {}
        st = ch["steps"][si]
        t = st["type"]

        if t in ("message", "debrief"):
            texts = as_list(st["text"]) if t == "message" else [self.debrief_text(r, st)]
            texts += [self.person_card(r, pid) for pid in st.get("people", [])]
            note = self.meet(r, st.get("people", []), announce=False) + self.meet(r, st.get("meet", []))
            if note:
                texts.append(note)
            if st.get("auto"):
                for text in texts:
                    await self.send(r, text)
                await self.start_step(r, si + 1)
                return
            for text in texts[:-1]:
                await self.send(r, text)
            await self.send(r, texts[-1], self.next_kb(r, st))

        elif t == "explore":
            r.g.sub["found"] = []
            m = await self.send(r, st["text"], self.explore_kb(r, st))
            r.g.sub["msg"] = m.message_id

        elif t == "choice":
            await self.send_choice(r, st)

        elif t == "lock":
            for text in as_list(st["prompt"]):
                await self.send(r, text)

        elif t == "classify":
            r.g.sub["done"] = []
            m = await self.send(r, st["text"], self.classify_kb(r, st))
            r.g.sub["msg"] = m.message_id

        elif t == "field":
            await self.field_start(r, st)

        elif t == "exam":
            r.g.sub.update(q=0, right=0)
            if st.get("intro"):
                await self.send(r, st["intro"])
            await self.send_exam_question(r, st)

    def meet(self, r: Run, pids: list[str], announce: bool = True) -> str:
        """Добавляет коллег в /team. Возвращает строку-уведомление (или пустую)."""
        new = [pid for pid in pids if pid not in r.g.met]
        r.g.met += new
        if not new or not announce:
            return ""
        names = ", ".join(r.game["people"][pid]["name"] for pid in new)
        return self.ui(r, "team_added", names=names)

    async def finish_chapter(self, r: Run) -> None:
        ch, ci = self.chapter(r), r.g.chapter
        text = f"{self.ui(r, 'facts_title')}\n" + "\n".join(f"• {self.fmt(r, f)}" for f in ch["facts"])
        if not r.g.replay:
            r.g.completed[ch["id"]] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            new = self.chapter_badges(r, ch)
            r.g.badges += [[b, ch["id"]] for b in new]
            if new:
                text += "\n\n" + self.ui(r, "new_badges") + "\n" + "\n".join(self.badge_list(r, new))
        await self.bot.send_message(r.uid, text)
        if ch.get("postcard"):
            await self.send(r, ch["postcard"])

        if ci == len(self.chapters(r)) - 1:
            await self.finale(r)
            return

        r.g.phase, r.g.chapter, r.g.replay, r.g.sub = "menu", None, False, {}
        nxt = self.chapters(r)[ci + 1]
        await self.bot.send_message(
            r.uid,
            self.ui(r, "chapter_done"),
            reply_markup=kb([
                [(self.ui(r, "next_chapter_button", title=nxt["title"]), f"ch|{r.key}|{ci + 1}")],
                [(self.ui(r, "menu_button"), f"menu|{r.key}")],
            ]),
        )

    def chapter_badges(self, r: Run, ch: dict) -> list[str]:
        run = r.g.run
        new = []
        if run.get("note"):
            new.append("note")
        if chapter_trap(ch) and not run.get("trap"):
            new.append("no_trap")
        if run.get("first_try"):
            new.append("first_try")
        new += ["meeting"] * run.get("meetings", 0)
        new += run.get("special", [])
        return new

    async def finale(self, r: Run) -> None:
        first_time = r.g.phase != "done" and not r.g.hr_notified
        r.g.phase, r.g.chapter, r.g.replay, r.g.sub = "done", None, False, {}
        await self.bot.send_message(r.uid, self.dossier_text(r, final=True))
        await self.bot.send_message(r.uid, self.traps_text(r))
        await self.bot.send_message(
            r.uid,
            self.ui(r, "certificate", rank=self.rank(r), badges=self.badge_line(r, [b for b, _ in r.g.badges])),
            reply_markup=kb([
                [(self.ui(r, "restart_button"), f"again|{r.key}")],
                [(self.common_ui(r.p.lang, "demo_button"), "demo")],
            ]),
        )
        # HR узнаёт только одно: новичок прошёл игру. Значки, ошибки и стиль — только у игрока.
        if first_time and r.company and r.company.get("hr_chat"):
            r.g.hr_notified = True
            try:
                await self.bot.send_message(r.company["hr_chat"], self.ui(r, "hr_done"))
            except Exception:
                log.exception("Не удалось написать HR компании %s", r.g.company)

    # --- досье, команда, ловушки ---

    def dossier_text(self, r: Run, final: bool = False) -> str:
        lines = [self.ui(r, "final_title" if final else "dossier_title"), ""]
        if r.p.name:
            lines.append(self.ui(r, "dossier_name"))
        badges = [b for b, _ in r.g.badges]
        lines.append(self.ui(r, "dossier_badges", badges=self.badge_line(r, badges)))
        if final:
            lines.append(self.ui(r, "rank_line", rank=self.rank(r)))
            lines += ["", self.ui(r, "style_line", style=self.style(r)), self.ui(r, "style_note")]
            lines += [""] + self.badge_list(r, badges)
        done = [ch for ch in self.chapters(r) if ch["id"] in r.g.completed]
        if not done:
            lines += ["", self.ui(r, "dossier_empty")]
        for ch in done:
            lines += ["", f"<b>{ch['title']}</b>"] + [f"• {self.fmt(r, f)}" for f in ch["facts"]]
        asks = [ch["ghost_ask"] for ch in done if ch.get("ghost_ask")]
        if asks and not final:
            lines += ["", self.ui(r, "postcards_title")] + [f"{i}. {a}" for i, a in enumerate(asks, 1)]
        return "\n".join(lines)

    def traps_text(self, r: Run) -> str:
        lines = [self.ui(r, "traps_title"), ""]
        for ch in self.chapters(r):
            trap = chapter_trap(ch)
            if trap:
                key = "trap_caught" if ch["id"] in r.g.traps else "trap_avoided"
                lines.append(self.ui(r, key, trap=trap))
        return "\n".join(lines)

    def person_card(self, r: Run, pid: str) -> str:
        person = r.game["people"][pid]
        return self.ui(
            r, "person_card",
            emoji=person.get("emoji", "👤"), name=person["name"], role=person["role"],
            about=person["about"], traits=", ".join(person["traits"]),
        )

    def team_text(self, r: Run) -> str:
        if not r.g.met:
            return self.ui(r, "team_empty")
        cards = [self.person_card(r, pid) for pid in r.game["people"] if pid in r.g.met]
        return self.ui(r, "team_title") + "\n\n" + "\n\n".join(cards)

    def debrief_text(self, r: Run, st: dict) -> str:
        verdict = st["caught"] if r.g.run.get("trap") else st["avoided"]
        return self.ui(r, "debrief", verdict=self.fmt(r, verdict), explain=self.fmt(r, st["explain"]), rule=self.fmt(r, st["rule"]))

    def hint(self, r: Run) -> str:
        """Подсказки бесплатные. Иногда напоминаем, что спрашивать — нормально."""
        if r.g.phase != "play":
            return self.ui(r, "hint_none")
        st = self.step_def(r)
        if not st.get("hint"):
            return self.ui(r, "hint_missing")
        r.p.hints += 1
        text = "💡 " + self.fmt(r, st["hint"])
        if r.p.hints % 3 == 1:
            text += "\n\n" + self.ui(r, "hint_note")
        return text

    # --- обработка нажатий внутри шага ---

    async def on_step_callback(self, r: Run, msg: Message, ci: int, si: int, kind: str, arg: str) -> None:
        if r.g.phase != "play" or r.g.chapter != ci or r.g.step != si:
            return  # кнопка от старого сообщения
        st = self.step_def(r)
        t = st["type"]

        if kind == "next":
            ready = (
                t in ("message", "debrief")
                or (t == "lock" and r.g.sub.get("solved"))
                or (t == "explore" and self.explore_complete(r, st))
                or (t == "classify" and len(r.g.sub.get("done", [])) == len(st["objects"]))
                or (t == "field" and r.g.sub.get("complete"))
            )
            if ready:
                await self.drop_kb(msg)
                await self.start_step(r, si + 1)
        elif kind == "item" and t == "explore":
            await self.on_explore(r, msg, st, arg)
        elif kind == "opt" and t == "choice":
            await self.on_choice(r, msg, st, arg)
        elif kind == "cls" and t == "classify":
            await self.on_classify(r, msg, st, arg)
        elif kind == "ex" and t == "exam":
            await self.on_exam(r, msg, st, arg)
        elif kind == "go" and t == "field":
            await self.field_go(r, msg, st, arg)
        elif kind == "unavail" and t == "field":
            await self.drop_kb(msg)
            for kp in st["keepers"]:
                await self.field_credit(r, kp["role"], "busy")

    # explore

    def explore_required(self, st: dict) -> list[str]:
        return st.get("required") or explore_ids(st)

    def explore_complete(self, r: Run, st: dict) -> bool:
        return all(i in r.g.sub.get("found", []) for i in self.explore_required(st))

    def explore_kb(self, r: Run, st: dict) -> InlineKeyboardMarkup:
        found = r.g.sub.get("found", [])
        buttons = []
        for it in st["items"]:
            done = it["id"] in found and ("reveal" not in it or it["reveal"]["id"] in found)
            label = f"✅ {it['button']}" if done else it["button"]
            buttons.append((label, self.cb(r, "item", it["id"])))
        per_row = 3 if len(buttons) == 3 else 2
        return kb([buttons[i:i + per_row] for i in range(0, len(buttons), per_row)])

    async def on_explore(self, r: Run, msg: Message, st: dict, arg: str) -> None:
        found = r.g.sub.setdefault("found", [])
        items = {it["id"]: it for it in st["items"]}
        reveals = {it["reveal"]["id"]: it for it in st["items"] if "reveal" in it}
        complete_before = self.explore_complete(r, st)

        if arg in items:
            it = items[arg]
            if arg not in found:
                found.append(arg)
            markup = None
            if "reveal" in it and it["reveal"]["id"] not in found:
                markup = kb([[(it["reveal"]["button"], self.cb(r, "item", it["reveal"]["id"]))]])
            await self.send(r, it["text"], markup)
        elif arg in reveals:
            parent = reveals[arg]
            if parent["id"] not in found or arg in found:
                return
            found.append(arg)
            r.g.run["note"] = True  # нашёл спрятанную записку
            rv = parent["reveal"]
            await self.drop_kb(msg)
            parts = [rv["text"]] if rv.get("text") else []
            parts.append(f"<tg-spoiler>{rv['secret']}</tg-spoiler>")
            await self.send(r, "\n".join(parts))
            if rv.get("followup"):
                await self.send(r, rv["followup"])
        else:
            return

        if r.g.sub.get("msg"):
            try:
                await self.bot.edit_message_reply_markup(chat_id=r.uid, message_id=r.g.sub["msg"], reply_markup=self.explore_kb(r, st))
            except Exception:
                pass  # разметка не изменилась или сообщение устарело
        if not complete_before and self.explore_complete(r, st):
            await self.send(r, st["done"], self.next_kb(r, st))

    # choice

    async def send_choice(self, r: Run, st: dict) -> None:
        opts = [(o["label"], self.cb(r, "opt", o["id"])) for o in st["options"]]
        short = len(opts) <= 3 and all(len(o[0]) <= 12 for o in opts)
        rows = [opts] if short else [[o] for o in opts]
        await self.send(r, st["question"], kb(rows))

    async def on_choice(self, r: Run, msg: Message, st: dict, arg: str) -> None:
        options = {o["id"]: o for o in st["options"]}
        if arg not in options:
            return
        await self.drop_kb(msg)
        first_try = not r.g.sub.get("tried")
        r.g.sub["tried"] = True
        correct = arg == st["correct"]
        trap = options[arg].get("trap")
        if first_try and trap:
            r.g.run["trap"] = True  # попался на ловушку-искажение с первой попытки
            if not r.g.replay:
                r.g.traps[self.chapter(r)["id"]] = trap
        if first_try and st.get("main"):
            r.g.run["first_try"] = correct
        if correct:
            badge = st.get("badge")
            if badge and (first_try or not st.get("badge_first_try")):
                r.g.run.setdefault("special", []).append(badge)
            if st.get("right"):
                await self.send(r, st["right"])
            await self.start_step(r, r.g.step + 1)
            return
        why = options[arg].get("wrong") or st.get("wrong") or self.ui(r, "wrong_default")
        await self.send(r, why)
        await self.send_choice(r, st)

    # lock и полевые коды — ввод текстом

    async def on_text(self, r: Run, text: str) -> bool:
        """Возвращает False, если сейчас текст не ждём."""
        if r.g.phase != "play":
            return False
        st = self.step_def(r)
        if st["type"] == "lock" and not r.g.sub.get("solved"):
            accepted = {normalize_answer(pw) for pw in st["passwords"]}
            if normalize_answer(text) in accepted:
                r.g.sub["solved"] = True
                if st.get("badge"):
                    r.g.run.setdefault("special", []).append(st["badge"])
                await self.send(r, st["success"], self.next_kb(r, st))
            else:
                await self.send(r, st["wrong"])
            return True
        if st["type"] == "field" and not r.g.sub.get("complete"):
            if not r.company and not r.g.sub.get("await_code"):
                return False
            if code_matches(text, st["codes"], st.get("any_order", False)):
                for kp in st["keepers"]:
                    await self.field_credit(r, kp["role"], "code")
            else:
                await self.send(r, self.ui(r, "field_wrong_code"))
            return True
        return False

    # classify

    def classify_kb(self, r: Run, st: dict) -> InlineKeyboardMarkup:
        done = r.g.sub.get("done", [])
        labels = {lb["id"]: lb["label"] for lb in st["labels"]}
        rows = []
        for i, obj in enumerate(st["objects"]):
            if i in done:
                rows.append([(f"{obj['short']} · ✅ {labels[obj['correct']]}", self.cb(r, "noop"))])
            else:
                rows.append([(f"{obj['short']} · {lb['label']}", self.cb(r, "cls", f"{i}.{lb['id']}")) for lb in st["labels"]])
        return kb(rows)

    async def on_classify(self, r: Run, msg: Message, st: dict, arg: str) -> None:
        idx, _, label = arg.partition(".")
        if not idx.isdigit() or int(idx) >= len(st["objects"]):
            return
        i = int(idx)
        done = r.g.sub.setdefault("done", [])
        if i in done:
            return
        obj = st["objects"][i]
        if label == obj["correct"]:
            done.append(i)
            try:
                await msg.edit_reply_markup(reply_markup=self.classify_kb(r, st))
            except Exception:
                pass
            if len(done) == len(st["objects"]):
                if st.get("badge") and not r.g.sub.get("errors"):
                    r.g.run.setdefault("special", []).append(st["badge"])
                await self.send(r, st["done"], self.next_kb(r, st))
        else:
            r.g.sub["errors"] = True
            await self.send(r, f"{obj['short']}: {obj['wrong']}")

    # field — полевое задание: живое знакомство с коллегой

    async def field_start(self, r: Run, st: dict) -> None:
        r.g.sub.update(credited=[], visited=0, await_code=False, complete=False)
        await self.send(r, st["text"])
        if not r.company:
            await self.field_show(r, st, intro=False)
            return
        waiting = []
        for kp in st["keepers"]:
            role = kp["role"]
            keeper = r.company["keepers"].get(role, {})
            if keeper.get("chat"):
                mid = await self.store.add_meeting(r.uid, r.key, r.g.chapter, r.g.step, role, keeper["chat"])
                try:
                    await self.bot.send_message(
                        keeper["chat"],
                        self.ui(r, "keeper_ping", newbie=html.escape(r.p.name)),
                        reply_markup=kb([[(self.ui(r, "keeper_confirm_button"), f"kc|{mid}")]]),
                    )
                    waiting.append(role)
                    continue
                except Exception:
                    log.warning("Хранитель %s недоступен в Telegram", role)
                    await self.store.close_meeting(mid)
            await self.field_credit(r, role, "busy")  # хранитель не открыл ссылку — не ждём
        if waiting:
            await self.field_show(r, st, intro=False)

    async def field_show(self, r: Run, st: dict, intro: bool = True) -> None:
        """Показывает, чего ждёт полевое задание (и при возврате в игру)."""
        if intro:
            await self.send(r, st["text"])
        if r.g.sub.get("complete"):
            await self.send(r, st["done"], self.next_kb(r, st))
            return
        if r.company:
            left = [kp["role"] for kp in st["keepers"] if kp["role"] not in r.g.sub["credited"]]
            for i, role in enumerate(left):
                markup = None
                if i == len(left) - 1:
                    markup = kb([[(self.ui(r, "keeper_unavailable_button"), self.cb(r, "unavail"))]])
                await self.send(r, self.ui(r, "field_find", keeper=html.escape(self.keeper_name(r, role))), markup)
            return
        # демо: подходим к персонажам по очереди, потом вводим код
        visited = r.g.sub["visited"]
        if visited < len(st["keepers"]):
            kp = st["keepers"][visited]
            person = r.game["people"][r.game["roles"][kp["role"]]["person"]]
            text = self.ui(r, "field_demo_note" if visited == 0 else "field_next_person")
            await self.send(r, text, kb([[(self.ui(r, "field_go", person=person["name_dat"]), self.cb(r, "go", str(visited)))]]))
        else:
            r.g.sub["await_code"] = True
            await self.send(r, self.ui(r, "field_enter_code"))

    async def field_go(self, r: Run, msg: Message, st: dict, arg: str) -> None:
        if not arg.isdigit() or int(arg) != r.g.sub.get("visited"):
            return
        i = int(arg)
        kp = st["keepers"][i]
        person = r.game["people"][r.game["roles"][kp["role"]]["person"]]
        await self.drop_kb(msg)
        await self.send(r, self.ui(r, "field_dialog", person=person["name"], line=self.fmt(r, kp["demo"])))
        self.meet(r, [r.game["roles"][kp["role"]]["person"]], announce=False)
        r.g.sub["visited"] = i + 1
        await self.field_show(r, st, intro=False)

    async def field_credit(self, r: Run, role: str, how: str) -> None:
        """Засчитывает знакомство с хранителем роли: how = confirmed | busy | code."""
        st = self.step_def(r)
        sub = r.g.sub
        if st["type"] != "field" or role in sub.get("credited", []) or sub.get("complete"):
            return
        sub["credited"].append(role)
        r.g.run["meetings"] = r.g.run.get("meetings", 0) + 1
        if r.company:
            await self.store.close_meetings(r.uid, r.key, r.g.chapter, r.g.step, role)
        keeper = html.escape(self.keeper_name(r, role))
        if how == "confirmed":
            await self.send(r, self.ui(r, "field_confirmed", keeper=keeper))
        elif how == "busy":
            await self.send(r, self.ui(r, "field_busy", keeper=keeper))
        if all(kp["role"] in sub["credited"] for kp in st["keepers"]):
            sub["complete"] = True
            self.meet(r, st.get("meet", []), announce=False)
            await self.send(r, st["done"], self.next_kb(r, st))

    # exam — без штрафов: при ошибке показываем правильный ответ и объяснение

    async def send_exam_question(self, r: Run, st: dict) -> None:
        qi = r.g.sub["q"]
        q = st["questions"][qi]
        counter = self.ui(r, "exam_counter", n=qi + 1, total=len(st["questions"]))
        rows = [[(o["label"], self.cb(r, "ex", f"{qi}.{o['id']}"))] for o in q["options"]]
        await self.send(r, f"{counter}\n\n{q['question']}", kb(rows))

    async def on_exam(self, r: Run, msg: Message, st: dict, arg: str) -> None:
        qi, _, opt = arg.partition(".")
        if not qi.isdigit() or int(qi) != r.g.sub.get("q"):
            return
        q = st["questions"][int(qi)]
        await self.drop_kb(msg)
        if opt == q["correct"]:
            r.g.sub["right"] += 1
            await self.send(r, self.ui(r, "exam_right"))
        else:
            answer = next(o["label"] for o in q["options"] if o["id"] == q["correct"])
            await self.send(r, self.ui(r, "exam_wrong", answer=html.escape(answer), explain=q.get("explain", "")))
        r.g.sub["q"] += 1
        if r.g.sub["q"] < len(st["questions"]):
            await self.send_exam_question(r, st)
        else:
            await self.send(r, self.ui(r, "exam_result", right=r.g.sub["right"], total=len(st["questions"])))
            await self.start_step(r, r.g.step + 1)
