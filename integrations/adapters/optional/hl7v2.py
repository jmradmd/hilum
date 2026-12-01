"""HL7v2 normalization shared by the HTTP and MLLP transports."""

import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

router = APIRouter()
LOG = logging.getLogger(__name__)
SB, END = b"\x0b", b"\x1c\x0d"
MAX_MESSAGE = 1024 * 1024
MESSAGE_TYPES = {("ADT", "A04"), ("ORM", "O01"), ("OMI", "O23"), ("ORU", "R01")}
DTM = re.compile(r"(\d{8})(\d{2})?(\d{2})?(\d{2})?(?:\.(\d{1,4}))?([+-]\d{4})?")


class InvalidHL7(ValueError):
    """Malformed or unsupported HL7 message."""


@dataclass(frozen=True)
class Delimiters:
    field: str = "|"
    component: str = "^"
    repetition: str = "~"
    escape: str = "\\"
    subcomponent: str = "&"

    @classmethod
    def from_header(cls, header):
        if len(header) < 9 or not header.startswith("MSH"):
            raise InvalidHL7("Invalid MSH delimiters")
        field = header[3]
        encoding, separator, _ = header[4:].partition(field)
        chars = field + encoding
        if (not separator or len(encoding) not in (4, 5) or len(set(chars)) != len(chars)
                or any(not c.isascii() or not c.isprintable() or c.isalnum() or c.isspace() for c in chars)):
            raise InvalidHL7("Invalid MSH delimiters")
        return cls(*chars[:5])

    def text(self, value):
        substitutions = {"F": self.field, "S": self.component, "R": self.repetition,
                         "E": self.escape, "T": self.subcomponent, ".br": "\n"}
        pieces = value.split(self.escape)
        if len(pieces) % 2 == 0:
            raise InvalidHL7("Unterminated HL7 escape")
        for i in range(1, len(pieces), 2):
            token = pieces[i]
            if token in substitutions:
                pieces[i] = substitutions[token]
            elif token in {"H", "N"}:
                pieces[i] = ""
            elif re.fullmatch(r"X(?:[0-9A-Fa-f]{2})+", token):
                try:
                    pieces[i] = bytes.fromhex(token[1:]).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise InvalidHL7("Invalid HL7 text encoding") from exc
            else:
                raise InvalidHL7("Unsupported HL7 text escape")
        return "".join(pieces)

    def encode(self, value):
        substitutions = dict(zip(
            (self.field, self.component, self.repetition, self.escape, self.subcomponent), "FSRET"
        ))
        return "".join(self.escape + substitutions[c] + self.escape if c in substitutions else c for c in value)


@dataclass(frozen=True)
class Segment:
    name: str
    fields: list[str]

    def get(self, index):
        return self.fields[index] if index < len(self.fields) else ""


def decode_timestamp(value):
    match = DTM.fullmatch(value)
    if not match or (match[5] and not match[4]):
        raise InvalidHL7("Invalid MSH timestamp")
    try:
        day = datetime.strptime(match[1], "%Y%m%d")
        tz = None
        if match[6]:
            offset = match[6]
            hours, minutes = int(offset[1:3]), int(offset[3:5])
            if hours > 23 or minutes > 59:
                raise ValueError("Invalid UTC offset")
            delta = timedelta(hours=hours, minutes=minutes)
            tz = timezone(-delta if offset[0] == "-" else delta)
        return day.replace(
            hour=int(match[2] or 0), minute=int(match[3] or 0), second=int(match[4] or 0),
            microsecond=int((match[5] or "").ljust(6, "0")), tzinfo=tz,
        ).isoformat()
    except ValueError as exc:
        raise InvalidHL7("Invalid MSH timestamp") from exc


def parse_message(message, delimiters):
    rows = message.replace("\r\n", "\r").replace("\n", "\r").rstrip("\r").split("\r")
    segments = []
    for row in rows:
        fields = row.split(delimiters.field)
        if len(fields) < 2 or not re.fullmatch(r"[A-Z][A-Z0-9]{2}", fields[0]):
            raise InvalidHL7("Invalid HL7 segment")
        if any(ord(c) < 32 or ord(c) == 127 for c in row):
            raise InvalidHL7("Invalid control character in HL7 segment")
        if fields[0] == "MSH":
            if segments:
                raise InvalidHL7("A single MSH header is required")
            fields.insert(1, delimiters.field)
        segments.append(Segment(fields[0], fields))
    msh = segments[0]
    message_type = tuple(msh.get(9).split(delimiters.component)[:2])
    if message_type not in MESSAGE_TYPES:
        raise InvalidHL7("Unsupported HL7 message type")
    if not msh.get(10) or not msh.get(11) or not re.fullmatch(r"2\.\d+(?:\.\d+)?", msh.get(12)):
        raise InvalidHL7("Required MSH fields are missing or invalid")
    timestamp = decode_timestamp(msh.get(7))

    def components(value):
        return [delimiters.text(v) for v in value.split(delimiters.component)]

    def first(value):
        return components(value.split(delimiters.repetition, 1)[0])[0]

    pids = (segment for segment in segments if segment.name == "PID")
    pid = next(pids, None)
    if next(pids, None) is not None:
        raise InvalidHL7("Multiple PID segments are not supported")
    patient_ids = [components(v) for v in pid.get(3).split(delimiters.repetition)] if pid else []
    mrn = next((v[0] for v in patient_ids if v[0] and len(v) > 4 and v[4] == "MR"),
               next((v[0] for v in patient_ids if v[0]), None))
    pv1 = next((segment for segment in segments if segment.name == "PV1"), None)
    visit = first(pv1.get(19)) if pv1 else ""
    event = {"message_type": "^".join(message_type), "control_id": msh.get(10),
             "timestamp": timestamp, "patient_mrn": mrn}
    if visit:
        event["visit_number"] = visit

    groups = []
    orc = None
    group = None
    notes = []
    for segment in segments:
        if segment.name == "ORC":
            orc, group, notes = segment, None, []
        elif segment.name == "OBR":
            group = {"orc": orc, "obr": segment, "obx": [], "notes": notes}
            groups.append(group)
            orc, notes = None, []
        elif segment.name == "OBX" and group is not None:
            group["obx"].append((segment, []))
        elif segment.name == "NTE":
            comments = [delimiters.text(v) for v in segment.get(3).split(delimiters.repetition) if v]
            if group is not None and group["obx"]:
                group["obx"][-1][1].extend(comments)
            elif group is not None:
                group["notes"].extend(comments)
            elif orc is not None:
                notes.extend(comments)

    def accession(obr, order):
        return first(obr.get(3) or (order.get(3) if order else "") or obr.get(2) or (order.get(2) if order else ""))

    if message_type == ("ADT", "A04"):
        if not mrn:
            raise InvalidHL7("PID-3 patient identifier is required")
        acc = accession(groups[0]["obr"], groups[0]["orc"]) if groups else ""
        # A04 has no native accession field; the synthetic interface uses PV1-19 as its correlation key.
        return msh, event | {"type": "status", "code": "arrived", "status": "arrived", "accession": acc or visit or None}
    if not groups:
        raise InvalidHL7("An OBR segment is required")

    orders = []
    for group in groups:
        obr, order = group["obr"], group["orc"]
        acc = accession(obr, order)
        if not acc:
            raise InvalidHL7("An order accession is required")
        if message_type[0] in {"ORM", "OMI"}:
            control = first(order.get(1)) if order else ""
            procedure = first(obr.get(4))
            if not control or not procedure:
                raise InvalidHL7("ORC-1 order control and OBR-4 procedure code are required")
            reason = components(obr.get(31).split(delimiters.repetition, 1)[0])
            indication = delimiters.text(obr.get(13)) or (reason[1] if len(reason) > 1 else reason[0])
            orders.append({
                "accession": acc, "order_control": control, "procedure_code": procedure,
                "clinical_indication": "\n".join(filter(None, [indication, *group["notes"]])),
            })
        else:
            observations, findings, impression = [], [], []
            for obx, comments in group["obx"]:
                code = components(obx.get(3))
                if not code[0] or not (obx.get(11) or obr.get(25)):
                    raise InvalidHL7("An observation identifier and result status are required")
                values = [delimiters.text(v) for v in obx.get(5).split(delimiters.repetition)]
                observations.append({
                    "code": code[0], "label": code[1] if len(code) > 1 else "", "value": "\n".join(values),
                    "value_type": obx.get(2), "status": obx.get(11) or None, "notes": comments,
                })
                if obx.get(2) in {"TX", "FT", "ST"}:
                    section = impression if code[0] == "19005-8" or "impression" in " ".join(code[:2]).lower() else findings
                    section.extend(filter(None, [*values, *comments]))
            if not observations:
                raise InvalidHL7("An OBX segment is required")
            orders.append({
                "accession": acc, "observation_status": obr.get(25) or observations[0]["status"],
                "observations": observations, "findings": "\n".join([*findings, *group["notes"]]),
                "impression": "\n".join(impression),
            })
    kind, collection = ("order", "orders") if message_type[0] in {"ORM", "OMI"} else ("result", "results")
    return msh, event | {"type": kind, **orders[0], collection: orders}


def ack(delimiters, msh, error=None):
    f, c = delimiters.field, delimiters.component
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S+0000")
    trigger = msh.get(9).split(c)[1:2]
    ack_type = c.join(("ACK", trigger[0], "ACK")) if trigger and re.fullmatch(r"[A-Z0-9]{2,3}", trigger[0]) else "ACK"
    version = msh.get(12) if re.fullmatch(r"2\.\d+(?:\.\d+)?", msh.get(12)) else "2.5.1"
    header = f.join(("MSH", c + delimiters.repetition + delimiters.escape + delimiters.subcomponent,
                     msh.get(5) or "HILUM", msh.get(6), msh.get(3), msh.get(4), stamp, "", ack_type,
                     uuid4().hex, msh.get(11) or "P", version))
    fields = ["MSA", "AE" if error else "AA", msh.get(10) or "UNKNOWN"]
    if error:
        fields.append(delimiters.encode(error))
    return header + "\r" + f.join(fields) + "\r"


def process(message):
    delimiters = Delimiters()
    msh = Segment("MSH", [])
    try:
        header = re.split(r"[\r\n]", message, maxsplit=1)[0]
        delimiters = Delimiters.from_header(header)
        if header.isprintable():
            msh = Segment("MSH", ["MSH", delimiters.field, *header.split(delimiters.field)[1:]])
        msh, event = parse_message(message, delimiters)
    except InvalidHL7 as exc:
        return {"ack": ack(delimiters, msh, str(exc)), "error": str(exc)}
    return {"ack": ack(delimiters, msh), "event": event}


@router.post("/hl7v2/ingest")
async def ingest(request: Request):
    raw = await request.body()
    if len(raw) > MAX_MESSAGE:
        return JSONResponse({"detail": "HL7 message too large"}, 413)
    try:
        message = raw.decode("utf-8")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json":
            obj = json.loads(message)
            if not isinstance(obj, dict) or set(obj) != {"message"} or not isinstance(obj["message"], str):
                raise ValueError("Expected a message string")
            message = obj["message"]
        result = process(message)
    except (ValueError, RecursionError):
        error = "Expected UTF-8 HL7 text or a JSON message string"
        result = {"ack": ack(Delimiters(), Segment("MSH", []), error), "error": error}
    return JSONResponse(result, 400 if "error" in result else 200)


async def mllp_connection(reader, writer):
    header = Segment("MSH", [])
    try:
        while True:
            try:
                async with asyncio.timeout(30):
                    frame = await reader.readuntil(END)
            except TimeoutError:
                LOG.debug("MLLP frame read timed out")
                return
            except asyncio.IncompleteReadError as exc:
                if exc.partial:
                    writer.write(SB + ack(Delimiters(), header, "Incomplete MLLP frame").encode() + END)
                    await writer.drain()
                return
            except asyncio.LimitOverrunError:
                writer.write(SB + ack(Delimiters(), header, "MLLP frame too large").encode() + END)
                await writer.drain()
                return
            if not frame.startswith(SB) or SB in frame[1:] or b"\x1c" in frame[:-2]:
                reply = ack(Delimiters(), header, "Invalid MLLP framing")
            else:
                try:
                    reply = process(frame[1:-2].decode("utf-8"))["ack"]
                except UnicodeDecodeError:
                    reply = ack(Delimiters(), header, "Invalid HL7 text encoding")
            writer.write(SB + reply.encode("utf-8") + END)
            await writer.drain()
    except ConnectionError:
        LOG.debug("MLLP peer disconnected")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except ConnectionError:
            LOG.debug("MLLP peer reset during close")


@asynccontextmanager
async def mllp_lifespan(app: FastAPI):
    app.state.mllp_server = app.state.mllp_port = None
    if os.getenv("MLLP_DISABLED") == "1":
        yield
        return
    tasks = set()

    def connect(reader, writer):
        task = asyncio.create_task(mllp_connection(reader, writer))
        tasks.add(task)

        def finish(done):
            tasks.discard(done)
            if not done.cancelled() and (error := done.exception()) is not None:
                LOG.error("MLLP connection failed", exc_info=error)

        task.add_done_callback(finish)

    host = os.getenv("MLLP_HOST", "0.0.0.0")
    server = await asyncio.start_server(connect, host, int(os.getenv("MLLP_PORT", "2575")), limit=MAX_MESSAGE)
    app.state.mllp_server = server
    app.state.mllp_port = server.sockets[0].getsockname()[1]
    try:
        yield
    finally:
        server.close()
        active = tuple(tasks)
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        await server.wait_closed()
        app.state.mllp_server = app.state.mllp_port = None
