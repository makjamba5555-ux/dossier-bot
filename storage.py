"""Хранение прогресса игроков: Postgres, если задан DATABASE_URL, иначе память."""

import json
import logging

log = logging.getLogger("dossier-bot.storage")


class MemoryStore:
    """Прогресс живёт, пока работает процесс: после перезапуска игра начинается заново."""

    def __init__(self) -> None:
        self._data: dict[int, str] = {}

    async def start(self) -> None:
        log.info("Прогресс хранится в памяти (DATABASE_URL не задан)")

    async def close(self) -> None:
        pass

    async def load(self, user_id: int) -> dict | None:
        raw = self._data.get(user_id)
        return json.loads(raw) if raw else None

    async def save(self, user_id: int, state: dict) -> None:
        self._data[user_id] = json.dumps(state, ensure_ascii=False)


class PostgresStore:
    """Одна таблица: user_id и JSON состояния."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.pool = None

    async def start(self) -> None:
        import asyncpg

        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=5)
        await self.pool.execute(
            """
            CREATE TABLE IF NOT EXISTS players (
                user_id    BIGINT PRIMARY KEY,
                state      JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        log.info("Прогресс хранится в Postgres")

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()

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


def make_store(database_url: str | None):
    return PostgresStore(database_url) if database_url else MemoryStore()
