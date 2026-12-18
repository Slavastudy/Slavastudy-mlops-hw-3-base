import os
from pathlib import Path

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

ROOT = Path(__file__).resolve().parents[1]


class Database:
    def __init__(self):
        self.pool = AsyncConnectionPool(
            os.getenv("DATABASE_URL", "postgresql://nimbus@localhost:5432/nimbus"),
            min_size=1,
            max_size=12,
            timeout=10,
            open=False,
            kwargs={"row_factory": dict_row, "connect_timeout": 5, "options": "-c statement_timeout=10000"},
        )

    async def open(self):
        await self.pool.open()
        await self.pool.wait()
        async with self.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(731400)")
            await conn.execute((ROOT / "infra/schema.sql").read_text(encoding="utf-8"))

    async def close(self):
        await self.pool.close()

    async def one(self, sql, args=()):
        async with self.pool.connection() as conn:
            result = await conn.execute(sql, args)
            return await result.fetchone()

    async def all(self, sql, args=()):
        async with self.pool.connection() as conn:
            result = await conn.execute(sql, args)
            return await result.fetchall()

    async def execute(self, sql, args=()):
        async with self.pool.connection() as conn:
            result = await conn.execute(sql, args)
            return result.rowcount


def j(value):
    return Jsonb(value)
