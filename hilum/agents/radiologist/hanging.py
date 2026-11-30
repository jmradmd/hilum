import json
from collections import OrderedDict

from jsonschema import ValidationError
from openpacs.hanging import (
    CT_WINDOW_PRESETS,
    ViewerCommandError,
    compile_hanging_protocol,
    get_canonical_preset,
    interpret_utterance,
    make_command_failure,
    make_viewer_command,
    preview_hanging_protocol,
    validate_hanging_protocol,
    validate_viewer_command,
)

from hilum.llm import (
    ChaosOfflineError,
    EgressDeniedError,
    LLMProviderError,
    LLMRequest,
    LLMTimeoutError,
    Message,
    ReplayMissError,
)


class Hanging:
    def __init__(self, skills, router, traces):
        self.skills, self.router, self.traces = skills, router, traces
        self.recent = OrderedDict()

    async def interpret(self, req):
        metadata_modality = (req.study_metadata or {}).get("modality")
        if metadata_modality is not None and not isinstance(metadata_modality, str):
            raise ValueError("Invalid study modality")
        if (
            metadata_modality
            and req.current_modality
            and metadata_modality.upper() != req.current_modality.upper()
        ):
            raise ValueError("Conflicting modalities")
        modality = req.current_modality or metadata_modality
        protocol = self.skills.resolve(req.text)
        if protocol:
            command = make_viewer_command("openpacs.applyHangingProtocol", {"protocol": protocol})
        else:
            command = interpret_utterance(req.text, modality, req.last_command_id)
        if not command:
            try:
                protocol = get_canonical_preset(req.text.strip().lower())
                command = make_viewer_command("openpacs.applyHangingProtocol", {"protocol": protocol})
            except KeyError:
                command = await self.model_command(req.text, modality)
        if not command or command.get("ok") is False:
            return command or make_command_failure(
                "openpacs.applyHangingProtocol", code="INVALID_PARAMS", message="No matching viewer command"
            )
        name, params = command["command"], command["params"]
        if name == "saveHangingProtocol":
            if not req.save_confirmed:
                return {"pending": True, "human_gate_required": True, "command": name, "params": params}
            definition = req.protocol or self.recent.get(req.last_command_id)
            if definition is None:
                raise ValueError("Supply the protocol or its apply command ID to confirm this save")
            self.skills.save_protocol(
                params["name"], definition, human_confirmed=True, overwrite=params["overwrite"]
            )
        if name in {"openpacs.applyHangingProtocol", "previewHangingProtocol"}:
            if (modality or "").upper() == "US" and any(
                viewport["voi"] in CT_WINDOW_PRESETS for viewport in params["protocol"]["viewports"]
            ):
                return make_command_failure(
                    name, code="INVALID_PARAMS", message="CT windows are unavailable on ultrasound"
                )
            if req.study_metadata and "series" in req.study_metadata:
                resolve = (
                    compile_hanging_protocol
                    if name == "openpacs.applyHangingProtocol"
                    else preview_hanging_protocol
                )
                try:
                    plan = resolve(params["protocol"], req.study_metadata, req.prior_studies)
                except ViewerCommandError as exc:
                    return make_command_failure(name, code=exc.code, message=exc.message)
                if name == "openpacs.applyHangingProtocol" and not plan["ready"]:
                    return make_command_failure(
                        name, code="INVALID_PARAMS", message="Study metadata does not match the layout"
                    )
            self.recent[command["id"]] = params["protocol"]
            if len(self.recent) > 128:
                self.recent.popitem(last=False)
        return command

    async def model_command(self, text, modality):
        if await self.traces.is_chaos_offline():
            return None
        try:
            reply = await self.router.complete(
                LLMRequest(
                    [
                        Message(
                            "system",
                            "Return JSON only. Translate to a data-only HangingProtocolV2 definition or a viewer "
                            "request with command and params. Allowed commands: setLayout, setWindowPreset, "
                            "openpacs.applyHangingProtocol, previewHangingProtocol. Return null if uncertain.",
                        ),
                        Message("user", json.dumps({"text": text, "modality": modality})),
                    ],
                    cassette_name="radiologist.hanging",
                )
            )
            value = json.loads(reply.text)
            if not isinstance(value, dict):
                return None
            if value.get("version") == 2:
                validate_hanging_protocol(value)
                return make_viewer_command("openpacs.applyHangingProtocol", {"protocol": value})
            if value.get("command") not in {
                "setLayout",
                "setWindowPreset",
                "openpacs.applyHangingProtocol",
                "previewHangingProtocol",
            }:
                return None
            if set(value) == {"command", "params"}:
                return make_viewer_command(value["command"], value["params"], modality=modality)
            validate_viewer_command(value, modality=modality)
            return value if "params" in value else None
        except ViewerCommandError as exc:
            return make_command_failure("setWindowPreset", code=exc.code, message=exc.message)
        except (
            ValidationError,
            ValueError,
            KeyError,
            TypeError,
            EgressDeniedError,
            LLMProviderError,
            LLMTimeoutError,
            ChaosOfflineError,
            ReplayMissError,
        ):
            return None
