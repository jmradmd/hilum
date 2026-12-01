"""Serialize provider operations in one worker or across workers sharing PostgreSQL."""
import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager

import psycopg
from psycopg.types.json import Jsonb

_SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_order_activations (
    thread_id uuid NOT NULL, approval_id uuid NOT NULL, target_id text NOT NULL,
    subject_hash text NOT NULL, hapi_order_version_ref text NOT NULL,
    PRIMARY KEY(thread_id,approval_id,subject_hash));
CREATE INDEX IF NOT EXISTS provider_activation_subject
    ON provider_order_activations(thread_id,target_id,subject_hash);
CREATE TABLE IF NOT EXISTS provider_ask_responses (
    thread_id uuid NOT NULL, client_request_id text NOT NULL, response jsonb NOT NULL,
    PRIMARY KEY(thread_id,client_request_id));
CREATE TABLE IF NOT EXISTS provider_scenario_variants (
    thread_id uuid PRIMARY KEY, variant text NOT NULL CHECK (variant IN ('3A', '3B')));
CREATE TABLE IF NOT EXISTS provider_policy_presets (
    thread_id uuid PRIMARY KEY, preset text NOT NULL CHECK (preset IN ('ACR', 'NY', 'TX')))
"""


class Store:
    def __init__(self, db_url):
        self.db_url = db_url
        self.locks = defaultdict(asyncio.Lock)
        self.responses = {}
        self.variants = {}
        self.presets = {}
        self.ready = False

    @asynccontextmanager
    async def locked(self, thread, operation):
        async with self.locks[thread, operation]:
            if not self.db_url:
                yield None
                return
            async with await psycopg.AsyncConnection.connect(self.db_url) as conn:
                if not self.ready:
                    async with conn.transaction():
                        await conn.execute("SELECT pg_advisory_xact_lock(8120, 1)")
                        await conn.execute(_SCHEMA)
                    self.ready = True
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,8120))",
                                   (f"{thread}/{operation}",))
                yield conn

    async def variant(self, thread, select=None):
        async with self.locked(thread, "variant") as conn:
            if conn is None:
                if select:
                    self.variants[thread] = select
                return self.variants.get(thread)
            if select:
                await conn.execute("""INSERT INTO provider_scenario_variants VALUES (%s,%s)
                    ON CONFLICT (thread_id) DO UPDATE SET variant=EXCLUDED.variant""", (thread, select))
                return select
            cursor = await conn.execute("SELECT variant FROM provider_scenario_variants WHERE thread_id=%s", (thread,))
            row = await cursor.fetchone()
            return row[0] if row else None

    async def policy_preset(self, thread, select=None):
        async with self.locked(thread, "policy_preset") as conn:
            if conn is None:
                if select:
                    self.presets[thread] = select
                return self.presets.get(thread)
            if select:
                await conn.execute("""INSERT INTO provider_policy_presets VALUES (%s,%s)
                    ON CONFLICT (thread_id) DO UPDATE SET preset=EXCLUDED.preset""", (thread, select))
                return select
            cursor = await conn.execute("SELECT preset FROM provider_policy_presets WHERE thread_id=%s", (thread,))
            row = await cursor.fetchone()
            return row[0] if row else None

    async def ask(self, thread, request_id, run):
        key = thread, request_id
        async with self.locked(thread, "ask:" + request_id) as conn:
            if conn is None:
                if key not in self.responses:
                    self.responses[key] = await run()
                return self.responses[key]
            cursor = await conn.execute("""SELECT response FROM provider_ask_responses
                WHERE thread_id=%s AND client_request_id=%s""", key)
            if row := await cursor.fetchone():
                return row[0]
            result = await run()
            await conn.execute("INSERT INTO provider_ask_responses VALUES (%s,%s,%s)", (*key, Jsonb(result)))
            return result
