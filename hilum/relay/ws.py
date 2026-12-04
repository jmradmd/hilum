"""Stream committed PostgreSQL rows. Durable cursors span reconnects and workers."""

import asyncio
import os
import re
from uuid import UUID

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool

from . import crypto, db, policy, views
from .errors import RelayError, require
from .validator import TB_THREAD_KIND

router = APIRouter()


def role_page(after, identity, board_ref_hash=None):
    with db.connect() as c:
        if board_ref_hash is not None:
            require(policy.board_assigned(c, board_ref_hash, identity), "Active board assignment required")
        if after is None:
            head = c.execute("SELECT coalesce(max(seq),0) AS seq FROM relay_audit").fetchone()
            return head["seq"], []
        rows = c.execute(
            """SELECT a.seq,a.event_type,a.details,t.* FROM relay_audit a JOIN threads t
          USING(thread_id) WHERE a.seq>%s ORDER BY a.seq LIMIT 256""",
            (after,),
        ).fetchall()
        events = []
        for row in rows:
            if not policy.allowed_thread(row, identity, role_feed=True):
                continue
            is_tb = row["thread_kind"] == TB_THREAD_KIND
            if board_ref_hash is not None and (not is_tb or row["subject_json"]["board_ref_hash"] != board_ref_hash):
                continue
            if not policy.board_access(c, row, identity):
                continue
            event = {
                "type": row["event_type"],
                "thread_id": str(row["thread_id"]),
            }
            if not is_tb:
                event["accession"] = row["accession"]
            if row["event_type"] == "thread_created":
                events.append(event)
            elif row["event_type"] in {"message_accepted", "message_emitted"}:
                msg = c.execute(
                    "SELECT * FROM thread_messages WHERE message_id=%s", (row["details"]["message_id"],)
                ).fetchone()
                if policy.can_read(msg["envelope_json"]["visibility"], identity):
                    events.append(
                        {
                            **event,
                            "relay_seq": msg["thread_relay_seq"],
                            "envelope": msg["envelope_json"],
                            "audit_hash": msg["audit_hash"],
                        }
                    )
        return (rows[-1]["seq"] if rows else after), events


def subscription(frame, identity):
    if frame.get("type") != "subscribe":
        raise ValueError("Expected subscription")
    with db.connect() as c:
        if frame.get("thread_id"):
            thread = db.thread(c, UUID(frame["thread_id"]))
            require(not frame.get("accession") or frame["accession"] == thread["accession"])
        else:
            rows = c.execute("SELECT * FROM threads WHERE accession=%s", (frame.get("accession"),)).fetchall()
            matches = [t for t in rows if policy.allowed_thread(t, identity)]
            require(len(matches) == 1, "Specify an authorized thread")
            thread = matches[0]
        views.authorize_read(c, thread, identity)
        cursor = frame.get("after", 0)
        if type(cursor) is not int or cursor < 0:
            raise ValueError("Invalid subscription cursor")
        return str(thread["thread_id"]), cursor


def thread_page(tid, after, identity):
    with db.connect() as c:
        views.authorize_read(c, db.thread(c, tid), identity)
        rows = views.backlog(c, tid, identity, after, limit=32)
        return (
            rows[-1]["relay_seq"] if rows else after,
            [{"type": "message", "thread_id": tid, **r} for r in rows],
        )


def event_authorized(tid, identity, by_role, board=None):
    with db.connect() as c:
        if by_role:
            if board is not None:
                require(policy.board_assigned(c, board, identity), "Active board assignment required")
            thread = c.execute("SELECT * FROM threads WHERE thread_id=%s", (tid,)).fetchone()
            return bool(thread and policy.allowed_thread(thread, identity, role_feed=True) and policy.board_access(c, thread, identity))
        views.authorize_read(c, db.thread(c, tid), identity)
        return True


async def stream(ws, by_role):
    await ws.accept()
    try:
        timeout = float(os.environ.get("WS_AUTH_TIMEOUT_SECONDS", "10.0"))
        frame = await asyncio.wait_for(ws.receive_json(), timeout)
        if not isinstance(frame, dict) or frame.get("type") != "auth":
            raise RelayError(401, "UNAUTHENTICATED", "Expected authentication")
        token = frame.get("token")
        jwk = ws.app.state.signing[1]
        identity = crypto.session_claims(token, jwk)
        if by_role:
            require(
                identity["side"] == "clinical"
                and identity["actor_type"] == "agent"
                and identity["participant_id"]
            )
            frame_board = frame.get("board_ref_hash")
            query_board = ws.query_params.get("board_ref_hash")
            require(frame_board is None or query_board is None or frame_board == query_board)
            board = frame_board if frame_board is not None else query_board
            require(board is None or (isinstance(board, str) and re.fullmatch(r"[0-9a-f]{64}", board)))
            after, _ = await run_in_threadpool(role_page, None, identity, board)
        await ws.send_json({"type": "authenticated"})
        if not by_role:
            sub_frame = await asyncio.wait_for(ws.receive_json(), timeout)
            tid, after = await run_in_threadpool(subscription, sub_frame, identity)
        # Listen for disconnects even when no new database rows arrive.
        disconnect = asyncio.create_task(ws.receive())
        try:
            while True:
                if disconnect.done():
                    frame_msg = disconnect.result()
                    if frame_msg.get("type") == "websocket.disconnect":
                        break
                    disconnect = asyncio.create_task(ws.receive())
                crypto.session_claims(token, jwk)
                if by_role:
                    after, events = await run_in_threadpool(role_page, after, identity, board)
                else:
                    after, events = await run_in_threadpool(thread_page, tid, after, identity)
                for event in events:
                    if not await run_in_threadpool(event_authorized, event["thread_id"], identity, by_role, board if by_role else None):
                        continue
                    await ws.send_json(event)
                await asyncio.wait([disconnect], timeout=0.1)
        finally:
            disconnect.cancel()
            await asyncio.gather(disconnect, return_exceptions=True)
    except WebSocketDisconnect:
        return
    except RelayError as exc:
        await ws.close(code=4401 if exc.status == 401 else 4403)
    except (TimeoutError, ValueError, TypeError, KeyError, AttributeError):
        await ws.close(code=4401 if "identity" not in locals() else 4400)


@router.websocket("/v1/ws")
async def thread_socket(ws: WebSocket):
    await stream(ws, False)


@router.websocket("/v1/ws/role")
async def role_socket(ws: WebSocket):
    await stream(ws, True)
