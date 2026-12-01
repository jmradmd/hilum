"""Frozen clinical content and the synthetic scenario manifest."""
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
SENDER = dict(participant_id="provider-agent", role="ordering_provider", actor_type="agent")
literal = (ROOT / "apps/shared/clinical-strings.ts").read_text().split("export const CLINICAL_STRINGS = ", 1)[1]
COPY, _ = json.JSONDecoder().raw_decode(literal)
INSTITUTION = yaml.safe_load((ROOT / "config/institution.yaml").read_bytes())
ER = next(row for row in INSTITUTION["locations"] if row["id"] == "er_lakeside_main")
ORDERSETS = {path.stem: yaml.safe_load(path.read_bytes()) for path in (ROOT / "config/ordersets").glob("*.yaml")}
SCENARIOS = {}
for path in (ROOT / "config/scenarios").glob("*.yaml"):
    scenario = yaml.safe_load(path.read_bytes())
    for case in scenario.get("cases", [scenario]):
        if "orderset" in case or "red_flag" in case:
            SCENARIOS[case["accession"]] = (scenario["id"], case.get("orderset") or case["red_flag"]["orderset"])
RX = json.loads((ROOT / "hilum/protocol/v1/rxnorm-anticoagulants.json").read_bytes())
SEED = {entry["request"]["url"]: entry["resource"]
        for path in (ROOT / "data/seed").glob("case-*-fhir.json")
        for entry in json.loads(path.read_bytes())["entry"]}

OUTSIDE_REPORT = ROOT / "data/seed/variants/d-outside-report.fhir.json"
OUTSIDE_REFS = {"DiagnosticReport/syn-dr-d-outside-onc", "DocumentReference/syn-doc-d-outside-onc"}


def outside_resources():
    return {entry["request"]["url"]: entry["resource"]
            for entry in json.loads(OUTSIDE_REPORT.read_bytes())["entry"]}


class ProviderError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


def forbidden():
    return ProviderError(403, "NOT_PERMITTED", "Clinical thread access required")
