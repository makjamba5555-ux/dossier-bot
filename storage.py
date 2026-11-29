"""Хранение: Postgres, если задан DATABASE_URL, иначе память.

Режим для компаний (компании, хранители, встречи) работает только с базой.
"""

import json
import logging
import secrets

log = logging.getLogger("dossier-bot.storage")


class MemoryStore:
    """Прогресс живёт, пока работает процесс: после перезапуска игра начинается заново."""

    supports_company = False

    def __init__(self) -> None:
        self._data: dict[int, str] = {}

    async def start(self) -> None:
        log.info("Прогресс хранится в памяти (DATABASE_URL не задан)")

    async def close(self) -> None:
        pass

    async def ping(self) -> None:
        pass

    async def load(self, user_id: int) -> dict | None:
        raw = self._data.get(user_id)
        return json.loads(raw) if raw else None

    async def save(self, user_id: int, state: dict) -> None:
        self._data[user_id] = json.dumps(state, ensure_ascii=False)

    async def get_company(self, company_id: str) -> dict | None:
        return None


class PostgresStore:
    supports_company = True

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.pool = None

    async def start(self) -> None:
        import asyncpg

        # statement_cache_size=0 — чтобы работал пулер соединений Supabase.
        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=5, statement_cache_size=0)
        await self.pool.execute(
            """
            CREATE TABLE IF NOT EXISTS players (
                user_id    BIGINT PRIMARY KEY,
                state      JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE IF NOT EXISTS companies (
                id         TEXT PRIMARY KEY,
                data       JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE IF NOT EXISTS meetings (
                id          BIGSERIAL PRIMARY KEY,
                newbie_id   BIGINT NOT NULL,
                game_key    TEXT NOT NULL,
                chapter     INT NOT NULL,
                step        INT NOT NULL,
                role        TEXT NOT NULL,
                keeper_chat BIGINT NOT NULL,
                done        BOOLEAN NOT NULL DEFAULT false,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
        )
        log.info("Прогресс хранится в Postgres")

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()

    async def ping(self) -> None:
        await self.pool.fetchval("SELECT 1")

    # игроки

    async def load(self, user_id: int) -> dict | None:
        raw = await self.pool.fetchval("SELECT state FROM players WHERE user_id = $1", user_id)
        return json.loads(raw) if raw else None

    async def save(self, user_id: int, state: dict) -> None:
        await self.pool.execute(
            """
            INSERT INTO players (user_id, state, updated_at) VALUES ($1, $2::jsonb, now())
            ON CONFLICT (user_id) DO UPDATE SET state = EXCLUDED.state, updated_at = now()
            """,
            user_id,
            json.dumps(state, ensure_ascii=False),
        )

    # компании

    async def create_company(self, data: dict) -> str:
        company_id = secrets.token_hex(4)
        await self.pool.execute(
            "INSERT INTO companies (id, data) VALUES ($1, $2::jsonb)", company_id, json.dumps(data, ensure_ascii=False)
        )
        return company_id

    async def get_company(self, company_id: str) -> dict | None:
        raw = await self.pool.fetchval("SELECT data FROM companies WHERE id = $1", company_id)
        return json.loads(raw) if raw else None

    async def save_company(self, company_id: str, data: dict) -> None:
        await self.pool.execute(
            "UPDATE companies SET data = $2::jsonb WHERE id = $1", company_id, json.dumps(data, ensure_ascii=False)
        )

    # встречи новичка с хранителями

    async def add_meeting(self, newbie_id: int, game_key: str, chapter: int, step: int, role: str, keeper_chat: int) -> int:
        return await self.pool.fetchval(
            """
            INSERT INTO meetings (newbie_id, game_key, chapter, step, role, keeper_chat)
            VALUES ($1, $2, $3, $4, $5, $6) RETURNING id
            """,
            newbie_id, game_key, chapter, step, role, keeper_chat,
        )

    async def get_meeting(self, meeting_id: int) -> dict | None:
        row = await self.pool.fetchrow("SELECT * FROM meetings WHERE id = $1", meeting_id)
        return dict(row) if row else None

    async def close_meeting(self, meeting_id: int) -> None:
        await self.pool.execute("UPDATE meetings SET done = true WHERE id = $1", meeting_id)

    async def close_meetings(self, newbie_id: int, game_key: str, chapter: int, step: int, role: str) -> None:
        await self.pool.execute(
            """
            UPDATE meetings SET done = true
            WHERE newbie_id = $1 AND game_key = $2 AND chapter = $3 AND step = $4 AND role = $5
            """,
            newbie_id, game_key, chapter, step, role,
        )

    async def due_meetings(self, older_than_seconds: int) -> list[dict]:
        rows = await self.pool.fetch(
            "SELECT * FROM meetings WHERE NOT done AND created_at < now() - make_interval(secs => $1)",
            float(older_than_seconds),
        )
        return [dict(r) for r in rows]


def make_store(database_url: str | None):
    return PostgresStore(database_url) if database_url else MemoryStore()
