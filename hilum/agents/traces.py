"""Private executor receipts; HTTP callers must authorize thread access before streaming."""
import asyncio
import os
from collections import ChainMap
from contextlib import asynccontextmanager
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from hilum.llm.jcs import sha256_jcs


@dataclass(frozen=True)
class TraceRecord:
    trace_id: str
    thread_id: str
    message_id: str | None
    in_reply_to: str | None
    role: str
    kid: str | None
    runtime: str
    model: str
    tool_name: str
    tool_result_sha256: str
    duration_ms: int
    cited_refs: list
    status: str
    created_at: datetime
    manifest_revision: int | None = None


def compute_tool_result_sha256(result: Any) -> str:
    return sha256_jcs(result)


def derive_trace_idempotency_key(trace_hashes: list[str], trigger_id: str) -> str:
    return f"tr:{sha256_jcs(trace_hashes)[:32]}:{trigger_id[:16]}"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_meta (
 key text PRIMARY KEY, value_json jsonb NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent_traces (
 trace_id text PRIMARY KEY, thread_id uuid NOT NULL, message_id uuid, in_reply_to uuid,
 role text NOT NULL, kid text, runtime text NOT NULL, model text, tool_name text NOT NULL,
 tool_result_sha256 text NOT NULL, duration_ms int NOT NULL, cited_refs jsonb NOT NULL DEFAULT '[]'::jsonb,
 status text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE agent_traces ADD COLUMN IF NOT EXISTS manifest_revision int;
CREATE INDEX IF NOT EXISTS traces_by_message ON agent_traces(thread_id,message_id,created_at,trace_id)
"""
_ENV = object()


class AgentTraceRecorder:
    def __init__(self, db_url=_ENV):
        self._db = os.getenv("HILUM_DB_URL") if db_url is _ENV else db_url
        self._rows = {}
        self._offline = self._ready = False
        self._init_lock = asyncio.Lock()
        self._binding_lock = asyncio.Lock()
        self._transaction = None

    @asynccontextmanager
    async def _connect(self):
        if self._transaction is not None:
            yield self._transaction
            return
        async with await psycopg.AsyncConnection.connect(self._db, row_factory=dict_row) as conn:
            if not self._ready:
                async with self._init_lock:
                    if not self._ready:
                        async with conn.transaction():
                            await conn.execute("SELECT pg_advisory_xact_lock(8100, 1)")
                            await conn.execute(_SCHEMA)
                        self._ready = True
            yield conn

    @asynccontextmanager
    async def signing_transaction(self, thread_id, trigger_id, role):
        """Commit UNLOCKED and all bindings together; roll back a failed signature."""
        view = copy(self)
        if self._db:
            async with self._connect() as conn:
                await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                                   (f"{thread_id}/{trigger_id}/{role}",))
                view._transaction = conn
                yield view
        else:
            async with self._binding_lock:
                view._rows = ChainMap({}, self._rows)
                yield view
                self._rows.update(view._rows.maps[0])

    async def record(self, *, thread_id, in_reply_to, role, runtime, model, tool_name,
                     result, duration_ms=0, cited_refs=(), status="OK", message_id=None, kid=None,
                     manifest_revision=None):
        row = TraceRecord(str(uuid4()), thread_id, message_id, in_reply_to, role, kid,
                          runtime, model, tool_name, compute_tool_result_sha256(result),
                          duration_ms, deepcopy(list(cited_refs)), status, datetime.now(UTC),
                          manifest_revision=manifest_revision)
        if self._db:
            params = asdict(row)
            params["cited_refs"] = Jsonb(row.cited_refs)
            async with self._connect() as conn:
                await conn.execute("""INSERT INTO agent_traces
                    (trace_id,thread_id,message_id,in_reply_to,role,kid,runtime,model,tool_name,
                     tool_result_sha256,duration_ms,cited_refs,status,created_at,manifest_revision)
                    VALUES (%(trace_id)s,%(thread_id)s,%(message_id)s,%(in_reply_to)s,%(role)s,
                     %(kid)s,%(runtime)s,%(model)s,%(tool_name)s,%(tool_result_sha256)s,
                     %(duration_ms)s,%(cited_refs)s,%(status)s,%(created_at)s,%(manifest_revision)s)""", params)
        else:
            self._rows[row.trace_id] = deepcopy(row)
        return row

    async def attach_message_id(self, trace_ids, message_id, kid):
        ids = list(trace_ids)
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate receipt")
        if self._db:
            async with self._connect() as conn:
                cursor = await conn.execute("""UPDATE agent_traces SET message_id=%s,kid=%s
                    WHERE trace_id=ANY(%s) AND (message_id IS NULL OR (message_id=%s AND kid=%s))""",
                    (message_id, kid, ids, message_id, kid))
                if cursor.rowcount != len(ids):
                    raise ValueError("missing or previously bound receipt")
        else:
            rows = [self._rows[i] for i in ids]
            if any(r.message_id and (r.message_id, r.kid) != (message_id, kid) for r in rows):
                raise ValueError("previously bound receipt")
            self._rows.update({r.trace_id: replace(r, message_id=message_id, kid=kid) for r in rows})

    async def list_for_thread(self, thread_id) -> list[TraceRecord]:
        if not self._db:
            rows = sorted(
                (r for r in self._rows.values() if r.thread_id == thread_id),
                key=lambda r: (r.created_at, r.trace_id),
            )
            return deepcopy(rows)
        async with self._connect() as conn:
            cursor = await conn.execute("""SELECT * FROM agent_traces WHERE thread_id=%s
                                         ORDER BY created_at,trace_id""", (thread_id,))
            records = []
            for row in await cursor.fetchall():
                for key in ("thread_id", "message_id", "in_reply_to"):
                    if row[key] is not None:
                        row[key] = str(row[key])
                records.append(TraceRecord(**row))
            return records

    async def subscribe(self, thread_id):
        """Yield existing receipts, new receipts, and subsequent message attachments."""
        seen = {}
        while True:
            for row in await self.list_for_thread(thread_id):
                if row.trace_id not in seen or seen[row.trace_id] != row.message_id:
                    seen[row.trace_id] = row.message_id
                    yield row
            await asyncio.sleep(0.2)

    async def is_chaos_offline(self):
        if os.getenv("LLM_CHAOS_OFFLINE") == "1":
            return True
        if not self._db:
            return self._offline
        async with self._connect() as conn:
            cur = await conn.execute("SELECT value_json FROM relay_meta WHERE key='llm_chaos_offline'")
            row = await cur.fetchone()
            return row is not None and row["value_json"] not in (False, 0, "0", "false")

    async def set_chaos_offline(self, enabled: bool):
        if not isinstance(enabled, bool):
            raise TypeError("chaos state must be boolean")
        if self._db:
            async with self._connect() as conn:
                await conn.execute("""INSERT INTO relay_meta(key,value_json) VALUES ('llm_chaos_offline',%s)
                    ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=now()""",
                    (Jsonb(enabled),))
        else:
            self._offline = enabled
