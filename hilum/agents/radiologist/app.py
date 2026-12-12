"""Wave 1 radiologist agent, port 8110."""

import asyncio
import json
import os
import sqlite3
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Literal
from uuid import UUID, uuid4

import httpx
import yaml
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from jsonschema import ValidationError
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictBool

from hilum.agents.traces import AgentTraceRecorder
from hilum.agents.runner import DETERMINISTIC_FALLBACK
from hilum.llm import EgressDeniedError, LLMProviderError, LLMRouter, LLMTimeoutError, ReplayMissError
from hilum.llm.evidence import validator
from hilum.llm.spend import LiveBudgetExceeded

from . import consult
from .delivery import DeliveryTraces, VariantStore
from .hanging import Hanging
from .pacs_agent import PacsRequest, VariantRequest, pacs_events, run_pacs
from .report import communication_summary
from openpacs.hanging import make_viewer_command
from .relay import Relay, RoleWorker, persistent_key
from .skills import VettedSkillRegistry
from .sources import GUIDELINES, ROOT, Sources, finding_image, guideline, identifiers, patient_of, ref_of
from .sr_export import ExportError, MeasurementInput, diagnostic_report, dicom_sr, read_source_images, study_context
from .turns import Turns

Bearer = Annotated[str | None, Header(alias="Authorization")]
Text = Annotated[str, Field(min_length=1, max_length=8192)]
StudyUID = Annotated[str, Field(pattern=r"^[0-9]+(?:\.[0-9]+)+$", max_length=64)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StudyContext(Input):
    accession: str | None = None
    study_instance_uid: StudyUID | None = None
    patient_ref: str | None = None


class ChartQuestion(StudyContext):
    question: Text
    thread_id: UUID | None = None
    client_request_id: str | None = None
    scenario_variant: Literal["3A", "3B"] | None = None


class HangingRequest(Input):
    text: Text
    current_modality: str | None = Field(None, validation_alias=AliasChoices("current_modality", "modality"))
    accession: str | None = None
    study_instance_uid: StudyUID | None = None
    viewer_series: list[dict] | None = None
    last_command_id: str | None = None
    study_metadata: dict | None = None
    prior_studies: list[dict] = Field(default_factory=list)
    save_confirmed: StrictBool = False
    protocol: dict | None = None


class FindingRequest(StudyContext):
    category: Literal[1, 2, 3] | None = None
    guideline_id: str | None = None
    key_image: dict | None = None


class ReportRequest(Input):
    thread_id: str | None = None
    ack_id: str | None = None
    findings: str | list[str] = ""
    impression: str = ""
    accession: str | None = None
    include_dicom_sr: StrictBool = False
    include_communication_timeline: StrictBool = False
    measurements: list[MeasurementInput] = Field(default_factory=list)


class Chaos(Input):
    offline: StrictBool = Field(validation_alias=AliasChoices("offline", "llm_chaos_offline"))


class DocumentationCheck(Input):
    communication_documented: StrictBool = False


class ModelSelection(Input):
    provider: str
    model: str


class Skill(Input):
    kind: Literal["protocol", "preference"] = "protocol"
    name: str
    protocol: dict | None = None
    value: str | StrictBool | None = None
    human_confirmed: StrictBool = Field(
        False, validation_alias=AliasChoices("human_confirmed", "save_confirmed")
    )


def scenario_defaults():
    presets = {"SYN-ACC-D002": 2}
    for path in (ROOT / "config/scenarios").glob("*.yaml"):
        scenario = yaml.safe_load(path.read_text())
        for case in scenario.get("cases", [scenario]):
            if "category" in case:
                presets[case["accession"]] = case["category"]
    return presets


def create_app(
    *,
    profile=None,
    transport=None,
    router=None,
    traces=None,
    keypair=None,
    skills_path=None,
    listen=True,
    fhir_base=None,
    orthanc_url=None,
    thread_authorizer=None,
    variant_store=None,
):
    profile = profile or os.getenv("APP_PROFILE", "prod")
    demo = profile in {"demo", "test"}
    relay_url = os.getenv("RELAY_URL", "http://127.0.0.1:8100")
    recorder = traces
    if recorder is None:
        db_url = os.getenv("HILUM_DB_URL")
        recorder = DeliveryTraces(db_url) if db_url else AgentTraceRecorder(None)
    defaults = scenario_defaults()

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(transport=transport, timeout=3, trust_env=False) as http:
            models = router or LLMRouter(mode="replay" if os.getenv("AGENT_RUNTIME") == "replay" else None,
                                         chaos_check=recorder.is_chaos_offline, http_client=http, profile=profile)
            sources = Sources(
                http,
                fhir=os.getenv("WINTEHR_FHIR_BASE", "") if fhir_base is None else fhir_base,
                orthanc=os.getenv("ORTHANC_URL", "") if orthanc_url is None else orthanc_url,
                seed_allowed=demo,
            )
            relay = Relay(http, relay_url, profile, transport)
            pair = keypair or persistent_key(
                os.getenv("RAD_AGENT_KEY_PATH", "/tmp/radiologist-agent.jwk"),
                db_url=os.getenv("HILUM_DB_URL"),
                demo=demo,
            )
            turns = Turns(
                sources,
                recorder,
                models,
                pair,
                os.getenv("RAD_AGENT_ID", "radiologist-agent"),
                profile,
                relay=relay,
            )
            del pair
            skills = VettedSkillRegistry(
                skills_path or os.getenv("RAD_SKILLS_DB_PATH", "/tmp/radiologist-skills.sqlite3")
            )
            state = app.state
            state.models, state.sources, state.turns, state.relay = models, sources, turns, relay
            state.skills, state.hanging = skills, Hanging(skills, models, recorder, sources=sources)
            variant_db_url = os.getenv("HILUM_DB_URL") if traces is None else getattr(traces, "db_url", None)
            state.variants = variant_store or VariantStore(variant_db_url)
            state.worker = RoleWorker(turns, state.variants)
            listener = asyncio.create_task(relay.listen(state.worker)) if listen else None
            app.state.listener_tasks = [listener] if listener else []
            app.state.shutting_down = False
            try:
                yield
            finally:
                app.state.shutting_down = True
                if listener:
                    listener.cancel()
                    with suppress(asyncio.CancelledError):
                        await listener
                skills.close()

    app = FastAPI(title="Radiologist agent", version="1.1.0", lifespan=lifespan)
    state = app.state

    @app.exception_handler(PermissionError)
    async def denied(_request, _exc):
        return JSONResponse({"detail": "Access denied"}, 403)

    @app.exception_handler(ValueError)
    @app.exception_handler(ValidationError)
    async def invalid(_request, _exc):
        return JSONResponse({"detail": "Invalid parameters or unverifiable record"}, 422)

    @app.exception_handler(sqlite3.IntegrityError)
    async def conflict(_request, _exc):
        return JSONResponse({"detail": "A skill with that name already exists"}, 409)

    @app.exception_handler(httpx.HTTPError)
    async def upstream(_request, _exc):
        return JSONResponse({"detail": "Evidence source unavailable"}, 502)

    @app.exception_handler(LiveBudgetExceeded)
    @app.exception_handler(LLMProviderError)
    @app.exception_handler(EgressDeniedError)
    @app.exception_handler(LLMTimeoutError)
    @app.exception_handler(ReplayMissError)
    async def model_unavailable(_request, _exc):
        return JSONResponse({"detail": "Clinical model unavailable; no message issued"}, 503)

    @app.get("/healthz")
    async def health():
        mode = getattr(state.models, "mode", None)
        payload = {
            "ok": True,
            "service": "radiologist-agent",
            "contract_version": "1.1.0",
            "role": "radiologist",
            "demo_mode": "replay" if mode == "replay" else "live",
            "agent_runtime": "replay" if mode == "replay" else (os.getenv("AGENT_RUNTIME", "").strip() or "native"),
            "agent_id": state.turns.sender["participant_id"],
            "kid": state.turns.public["kid"],
        }
        if not getattr(app.state, "shutting_down", False) and any(
            t.done() for t in getattr(app.state, "listener_tasks", ())
        ):
            return JSONResponse({**payload, "ok": False}, status_code=503)
        return payload

    async def resolve_variant(tid, accession, requested):
        if requested and not demo:
            raise HTTPException(403, "Demo scenario unavailable")
        if not demo:
            return None
        stored_entry = await state.variants.get(tid, accession) if (tid or accession) else None
        stored = stored_entry[0] if stored_entry else None
        if requested is None:
            return stored
        if tid and stored == "3B" and requested == "3A":
            raise HTTPException(409, "Scenario variant conflicts with thread state")
        return requested

    @app.post("/r/v1/chart-qa")
    async def chart(req: ChartQuestion, bearer: Bearer = None):
        tid = str(req.thread_id or uuid4())
        req_tid = str(req.thread_id) if req.thread_id else None
        patient, accession = req.patient_ref, req.accession
        if req.thread_id:
            thread = await state.relay.thread(tid, bearer)
            if (patient and patient != thread["patient_ref"]) or (
                accession and accession != thread["accession"]
            ):
                raise ValueError("Chart context differs from thread")
            patient, accession = thread["patient_ref"], thread["accession"]
        elif not demo:
            await state.relay.human(bearer)
        if not (patient or accession or req.study_instance_uid):
            raise ValueError("Patient context required")
        study = None
        if accession or req.study_instance_uid:
            study = await state.sources.study(
                accession=accession, patient_ref=patient, study_instance_uid=req.study_instance_uid
            )
            patient = patient_of(study)
            accession = accession or identifiers(study)[1]
        if not patient:
            raise ValueError("Patient context required")
        variant = await resolve_variant(req_tid, accession, req.scenario_variant)
        result = await state.turns.chart(
            tid, patient, req.question, study, accession=accession, scenario_variant=variant
        )
        return {**result, "client_request_id": req.client_request_id}

    @app.post("/r/v1/hanging/interpret")
    async def hanging(req: HangingRequest, bearer: Bearer = None):
        if not demo and (req.study_instance_uid or req.accession or req.viewer_series):
            await state.relay.human(bearer)
        return await state.hanging.interpret(req)

    @app.post("/r/v1/demo/scenario-variant")
    async def scenario_variant(req: VariantRequest, bearer: Bearer = None):
        if not demo:
            raise HTTPException(404)
        tid = str(req.thread_id) if req.thread_id else None
        if tid:
            thread = await state.relay.thread(tid, bearer)
            if thread["accession"] != req.accession:
                raise ValueError("Variant accession differs from thread")
        else:
            await state.relay.human(bearer)
        if req.variant and req.accession != "SYN-ACC-D002":
            raise ValueError("Variant requires the current Case D study")
        await state.variants.set(tid, req.accession, req.variant, req.policy_preset)
        return req

    @app.post("/r/v1/pacs-agent/turn")
    async def pacs(req: PacsRequest, bearer: Bearer = None, stream: Annotated[int, Query(ge=0, le=1)] = 0):
        tid = str(req.thread_id) if req.thread_id else None
        patient = None
        if tid:
            thread = await state.relay.thread(tid, bearer)
            if req.accession not in (None, thread["accession"]):
                raise ValueError("Viewer and thread accession differ")
            req.accession = thread["accession"]
            patient = thread["patient_ref"]
        elif not demo:
            await state.relay.human(bearer)
        if (
            not tid
            and not req.scenario_variant
            and state.variants.has_threadless()
            and req.study_instance_uid
            and not req.accession
        ):
            req.accession = identifiers(
                await state.sources.study(study_instance_uid=req.study_instance_uid, strict=True)
            )[1]
        req.scenario_variant = await resolve_variant(tid, req.accession, req.scenario_variant)
        if stream:
            return StreamingResponse(pacs_events(state.turns, req, patient), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        return await run_pacs(state.turns, req, lambda _step: None, patient)

    async def proof(tid, bearer, study_uid=None, accession=None):
        thread = await state.relay.thread(tid, bearer)
        if accession and accession != thread["accession"]:
            raise ValueError("Conflicting export accession")
        study = await state.sources.study(accession=thread["accession"], patient_ref=thread["patient_ref"],
                                          study_instance_uid=study_uid, strict=True)
        async with state.relay.client(bearer.split()[1]) as client:
            rows = [r["envelope"] for r in (await client.list_messages(tid))["messages"]]
            await state.worker.verify_history(client, rows)
        if any(m["type"] == "finding" and (m["body"]["accession"] != thread["accession"] or
               m["body"].get("study_instance_uid", identifiers(study)[0]) != identifiers(study)[0]) for m in rows):
            raise ValueError("Finding does not match the study")
        result = communication_summary(thread, rows)
        result["command"] = make_viewer_command("openpacs.reportInsert", {
            "section": "communication", "text": result["communication_statement"],
            "source_refs": result["verification_refs"], "human_ack_ref": result["verification_ref"]})
        return result

    @app.post("/r/v1/threads/{thread_id}/communication-summary")
    async def summary(thread_id: UUID, bearer: Bearer = None):
        return await proof(str(thread_id), bearer)

    async def dispatch_check(tid, bearer, kind, *, documented=False):
        thread = await state.relay.thread(tid, bearer)
        if documented:
            return {"needed": False}
        if await recorder.is_chaos_offline():
            return {"ok": False, "badge": DETERMINISTIC_FALLBACK, "chaos_offline": True}
        token, authn = await state.relay.agent_session(state.turns.sender)
        async with state.relay.client(token) as client:
            rows = [r["envelope"] for r in (await client.list_messages(tid))["messages"]]
            if any(m["thread_id"] != tid for m in rows):
                raise ValueError("Mixed thread proof")
            await state.worker.verify_history(client, rows)
            finding = next((m for m in reversed(rows) if m["type"] == "finding" and
                            m["sender"]["role"] == "radiologist" and m["sender"]["actor_type"] == "human"
                            and m["body"]["accession"] == thread["accession"]), None)
            if not finding:
                raise HTTPException(409, "Required signed finding is missing")
            rows = rows[rows.index(finding):]
            msg = next((m for m in reversed(rows) if m["type"] == kind and
                        (kind != "status" or m["body"]["code"] == "report_signed") and
                        m["sender"]["role"] == "radiologist" and m["sender"]["actor_type"] == "human"), None)
            if kind == "status":
                variant, policy = await state.worker.scenario(tid, thread["accession"], rows)
                if not consult.needs_documentation(finding, variant, rows) or (
                        msg and msg["body"].get("note") == "communication_documented"):
                    return {"needed": False}
            if msg:
                result = await state.worker.handle(client, msg, authn)
            else:
                # Private pre-sign review, not a second wire reply to the finding.
                result = await consult.compose(state.turns, rows[-1], finding, 1, authn, thread["patient_ref"],
                    task=consult.documentation_task(rows), variant=variant, policy=policy, request_id=str(uuid4()),
                    history=[
                        {
                            "sender": consult.verified_sender(m),
                            "type": m["type"],
                            "verified_signed": True,
                            "body": m["body"],
                        }
                        for m in rows
                        if m["type"] in {"status", "safety_net"}
                    ][-8:])
            if result is None:
                if await recorder.is_chaos_offline():
                    return {"ok": False, "badge": DETERMINISTIC_FALLBACK, "chaos_offline": True}
                raise HTTPException(409, "No verified proposal or question is available for this trigger")
            return {"ok": True, "needed": True, "posted": msg is not None, "envelope": result,
                    "reply_text": result["body"].get("summary") or result["body"].get("text")}

    @app.post("/r/v1/threads/{thread_id}/proactive-check")
    async def proactive_check(thread_id: UUID, bearer: Bearer = None):
        return await dispatch_check(str(thread_id), bearer, "finding")

    @app.post("/r/v1/threads/{thread_id}/forgotten-doc-check")
    async def forgotten_doc_check(thread_id: UUID, req: DocumentationCheck | None = None, bearer: Bearer = None):
        return await dispatch_check(str(thread_id), bearer, "status", documented=req and req.communication_documented)

    @app.post("/r/v1/findings/draft")
    async def finding(req: FindingRequest, bearer: Bearer = None):
        if not demo:
            await state.relay.human(bearer)
        study = await state.sources.study(
            accession=req.accession, patient_ref=req.patient_ref, study_instance_uid=req.study_instance_uid
        )
        uid, accession = identifiers(study)
        summary = " ".join(n["text"] for n in study.get("note", [])) or study["description"]
        gid = req.guideline_id or (
            "acr-incidental-adrenal-2017" if "adrenal" in summary.lower() else GUIDELINES[0]
        )
        gid = guideline(gid)["guideline_refs"][0]
        rows = await state.sources.series(study)
        if req.key_image is not None:
            validator("key_image").validate(req.key_image)
        selected = finding_image(study, rows, summary, req.key_image)
        category = req.category or (defaults.get(accession) if demo else None)
        return {
            "draft_only": True,
            "human_send_required": True,
            "category": category,
            "summary": summary,
            "accession": accession,
            "study_instance_uid": uid,
            "key_image": selected[1] if selected else None,
            "fhir_refs": [ref_of(study)],
            "guideline_id": gid,
        }

    @app.exception_handler(RequestValidationError)
    async def report_value_error(request: Request, exc: RequestValidationError):
        if getattr(request.scope.get("route"), "name", None) == "report":
            for error in exc.errors():
                loc = error["loc"]
                if loc[:2] != ("body", "measurements"):
                    continue
                if loc[-1] in {"value", "accepted"}:
                    return JSONResponse({"detail": "Measurements require a finite numeric value and boolean acceptance"}, 400)
                if error["type"] == "value_error" or loc[-1] in {"unit", "unit_code", "frame_number"}:
                    return JSONResponse({"detail": error["msg"]}, 400)
        return await request_validation_exception_handler(request, exc)

    @app.post("/r/v1/reports/{study_uid}/export")
    async def report(study_uid: StudyUID, req: ReportRequest | None = None, bearer: Bearer = None):
        req = req or ReportRequest()
        statement = await state.relay.statement(study_uid, req, bearer, state.sources)
        timeline = None
        if req.include_communication_timeline:
            if not req.thread_id:
                raise ValueError("Timeline requires a thread")
            timeline = await proof(req.thread_id, bearer, study_uid, req.accession)
            statement = "\n".join(filter(None, (statement, timeline["communication_statement"])))
        study = await study_context(state.sources, study_uid, req.accession, statement)
        result = {
            "study_instance_uid": study_uid,
            "accession": req.accession,
            "preliminary": True,
            "signed": False,
            "findings": "\n".join(req.findings) if isinstance(req.findings, list) else req.findings,
            "impression": req.impression,
            "communication_statement": statement,
        }
        if req.include_dicom_sr:
            instance_uids = {m.referenced_sop_instance_uid for m in req.measurements
                             if m.referenced_sop_class_uid and m.referenced_sop_instance_uid}
            try:
                images = {}
                if instance_uids:
                    await state.relay.human(bearer)
                    images = await read_source_images(state.sources, study_uid, instance_uids)
                result["dicom_sr"] = dicom_sr(result, req.measurements, images)
            except ExportError as exc:
                raise HTTPException(400, str(exc)) from exc
        result["diagnostic_report"] = diagnostic_report(result, study)
        if timeline:
            result["communication_summary"] = timeline
        return result

    async def authorize_chaos(bearer: Bearer = None):
        if profile != "demo":
            raise HTTPException(404)
        await state.relay.human(bearer)

    @app.post("/r/v1/demo/llm-chaos", dependencies=[Depends(authorize_chaos)])
    async def chaos(req: Chaos):
        await recorder.set_chaos_offline(req.offline)
        return {"offline": req.offline, "llm_chaos_offline": req.offline}

    @app.get("/r/v1/models")
    async def models():
        mode = getattr(state.models, "mode", None)
        return {
            "models": state.models.list_models(),
            "mode": mode,
            "from_replay": mode == "replay",
            "agent_runtime": "replay" if mode == "replay" else (os.getenv("AGENT_RUNTIME", "").strip() or "native"),
        }

    @app.post("/r/v1/models/select")
    async def select(req: ModelSelection):
        try:
            return state.models.select_model(req.provider, req.model)
        except EgressDeniedError as exc:
            raise HTTPException(403, "Model egress denied") from exc

    @app.get("/r/v1/workspace/skills")
    async def skills():
        return {"skills": state.skills.list()}

    @app.post("/r/v1/workspace/skills")
    async def save(req: Skill):
        if not req.human_confirmed:
            return {"pending": True, "human_gate_required": True}
        if req.kind == "protocol" and req.protocol and req.value is None:
            state.skills.save_protocol(req.name, req.protocol, human_confirmed=True)
        elif req.kind == "preference" and req.protocol is None:
            state.skills.save_preference(req.name, req.value, human_confirmed=True)
        else:
            raise ValueError("Expected a protocol or preference")
        return {"saved": True, "name": req.name}

    @app.get("/r/v1/threads/{id}/traces")
    async def trace_feed(
        id: str, request: Request, bearer: Bearer = None, stream: Annotated[int, Query(ge=0, le=1)] = 0
    ):
        authorize = thread_authorizer or state.relay.thread
        if not bearer or not await authorize(id, bearer):
            raise PermissionError("Thread access denied")
        if not stream:
            return {"thread_id": id, "traces": await recorder.list_for_thread(id)}

        async def events():
            async for row in recorder.subscribe(id):
                try:
                    if await request.is_disconnected() or not await authorize(id, bearer):
                        return
                except PermissionError:
                    # A session can expire after the initial SSE headers have been sent.
                    return
                data = {**jsonable_encoder(row), "display": f"{row.tool_name}: {row.status}"}
                yield f"data: {json.dumps(data)}\n\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


app = create_app()
