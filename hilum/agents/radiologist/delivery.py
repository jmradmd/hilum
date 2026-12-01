"""Coordinate role workers and retain a gate-signed answer until the relay accepts it."""

import asyncio
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

from psycopg.types.json import Jsonb

from hilum.agents.traces import AgentTraceRecorder


class DeliveryTraces(AgentTraceRecorder):
    """Store the pending envelope in the same PostgreSQL transaction as its trace binding."""

    def __init__(self, db_url):
        super().__init__(db_url)
        self._outbox_ready = False

    @asynccontextmanager
    async def signing_transaction(self, thread_id, trigger_id, role):
        if self._transaction is not None:
            # A refused gate must roll back its UNLOCKED row and all message attachments
            # even though the surrounding delivery transaction also records the refusal.
            async with self._transaction.transaction():
                async with super().signing_transaction(thread_id, trigger_id, role) as view:
                    yield view
        else:
            async with super().signing_transaction(thread_id, trigger_id, role) as view:
                yield view

    async def initialize_outbox(self):
        if self._outbox_ready:
            return
        async with self._connect() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(8110, 1)")
            await conn.execute("""CREATE TABLE IF NOT EXISTS radiologist_pending_answers (
                thread_id uuid NOT NULL, participant_id text NOT NULL, envelope jsonb NOT NULL,
                PRIMARY KEY (thread_id, participant_id))""")
        self._outbox_ready = True

    @asynccontextmanager
    async def delivery_lock(self, tid, participant):
        await self.initialize_outbox()
        # One sequence writer across processes. The connection releases its lock on exit or crash.
        async with self._connect() as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,8110))", (f"{participant}/{tid}",)
            )
            yield

    async def enqueue(self, answer):
        async with self._connect() as conn:
            await conn.execute(
                "INSERT INTO radiologist_pending_answers VALUES (%s,%s,%s)",
                (answer["thread_id"], answer["sender"]["participant_id"], Jsonb(answer)),
            )

    async def pending(self, tid, participant):
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT envelope FROM radiologist_pending_answers WHERE thread_id=%s AND participant_id=%s",
                (tid, participant),
            )
            row = await cur.fetchone()
            return row["envelope"] if row else None

    async def delivered(self, tid, participant):
        async with self._connect() as conn:
            await conn.execute(
                "DELETE FROM radiologist_pending_answers WHERE thread_id=%s AND participant_id=%s",
                (tid, participant),
            )


class Delivery:
    def __init__(self, turns):
        self.turns = turns
        self.store = turns.traces if isinstance(turns.traces, DeliveryTraces) else None
        self.participant = turns.sender["participant_id"]
        self.locks = WeakValueDictionary()
        self.memory = {}

    @asynccontextmanager
    async def lock(self, tid):
        async with self.locks.setdefault((tid, "clinical_only"), asyncio.Lock()):
            if self.store:
                async with self.store.delivery_lock(tid, self.participant):
                    yield
            else:
                yield

    async def prepare(self, question, finding, sequence, authn, patient, *, compose=None, **context):
        tid = question["thread_id"]
        async def make(turns):
            args = (question, finding, sequence, authn, patient)
            return await compose(turns, *args, **context) if compose else await turns.clinical_answer(*args)

        if self.store:
            async with self.store.signing_transaction(tid, question["message_id"], "radiologist") as tx:
                bound = self.turns.with_traces(tx)
                answer = await make(bound)
                if answer:
                    await tx.enqueue(answer)
        else:
            answer = await make(self.turns)
            if answer:
                self.memory[tid] = answer
        return answer

    async def pending(self, tid):
        if self.store:
            return await self.store.pending(tid, self.participant)
        return self.memory.get(tid)

    async def delivered(self, tid):
        if self.store:
            await self.store.delivered(tid, self.participant)
        else:
            self.memory.pop(tid, None)
