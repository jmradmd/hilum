import json
import re
from uuid import uuid4

import pytest
import yaml

from tests.conftest import json_response


def test_ed_instruction_and_contrast_caution(core_library):
    instruction = core_library["items"]["instr.go_to_ed_now"]
    assert "If you called 911, follow paramedics." in instruction["instruction"]
    assert {"nearest_er_name", "nearest_er_address"} == set(re.findall(r"{(\w+)}", instruction["instruction"]))
    assert instruction["discloses_result"] is False
    cautions = core_library["order_cautions"]
    assert "iv emergency" in cautions["contrast_premedication"].lower()
    assert "V/Q" in cautions["contrast_premedication"]
    assert not re.search(r"\b8640\b|prednisone|13[\s-]*(?:hours?|hr?s?)\b", " ".join(cautions.values()), re.I)


@pytest.mark.parametrize("case", "abcd")
def test_fhir_bundles(repo_root, case):
    bundle = json.loads((repo_root / f"data/seed/case-{case}-fhir.json").read_text())
    assert bundle["resourceType"] == "Bundle" and bundle["type"] == "transaction"
    ids = []
    for entry in bundle["entry"]:
        resource = entry["resource"]
        ref = f"{resource['resourceType']}/{resource['id']}"
        assert entry["request"] == {"method": "PUT", "url": ref}
        ids.append(ref)
    assert len(ids) == len(set(ids)) and f"Patient/syn-patient-case{case}" in ids
    if case == "c":
        scenario = yaml.safe_load((repo_root / "config/scenarios/followup.incidental.yaml").read_text())
        finding, = [row["finding"] for row in scenario["cases"] if row["case"] == "C"]
        assert finding == "indeterminate right adrenal nodule"
        text = json.dumps(bundle).lower()
        assert finding in text
        assert not re.search(r"\b(?:benign|routine)\b", text)


@pytest.mark.live
def test_hapi_chart(client, service):
    base = service("fhir")
    metadata = json_response(client.get(base + "/metadata"))
    assert metadata["resourceType"] == "CapabilityStatement"
    assert metadata["fhirVersion"].startswith("4.")
    for reference in ("Patient/syn-patient-casea", "MedicationRequest/syn-medreq-enoxaparin"):
        resource = json_response(client.get(f"{base}/{reference}"))
        assert f"{resource['resourceType']}/{resource['id']}" == reference
        if resource["resourceType"] == "MedicationRequest":
            assert resource["status"] == "stopped"
            assert resource["subject"]["reference"] == "Patient/syn-patient-casea"


@pytest.mark.live
def test_order_approval_readback(client, sent_finding, service, auth, action, messages):
    thread = sent_finding["thread_id"]
    generated = client.post(f"{service('provider')}/pr/v1/threads/{thread}/draft-orders",
                            json={"orderset": "pe"}, headers=auth("provider"))
    assert generated.status_code in (200, 201, 202)
    draft, = [m for m in messages(thread) if m["type"] == "order_draft" and m["body"]["order_key"] == "cta_pe"]
    state = json_response(client.get(f"{service('relay')}/v1/threads/{thread}", headers=auth("provider")))
    gate, = [g for g in state["open_gates"] if g["gate_type"] == "order_draft"
             and g["target_id"] == draft["body"]["order_key"]]
    subject = gate["subject_hash"]
    assert re.fullmatch(r"[a-f0-9]{64}", subject)
    request = dict(gate_type="order_draft", target_id=gate["target_id"], subject_hash=subject,
                   idempotency_key=str(uuid4()), body={"fhir_version_ref": draft["body"]["fhir_draft_ref"]})
    changed = ("0" if subject[0] != "0" else "1") + subject[1:]
    stale_request = {**request, "subject_hash": changed, "idempotency_key": str(uuid4())}
    stale = action(thread, "provider", "approve", **stale_request)
    assert stale.status_code == 409 and '"SUBJECT_CHANGED"' in stale.text
    first = json_response(action(thread, "provider", "approve", **request), 202)
    second = json_response(action(thread, "provider", "approve", **request), 202)
    version_ref = first["fhir_version_ref"]
    assert second["fhir_version_ref"] == version_ref
    match = re.fullmatch(r"(ServiceRequest/([\w.-]+))/_history/([\w.-]+)", version_ref)
    assert match
    order = json_response(client.get(f"{service('fhir')}/{match[1]}"))
    assert order["id"] == match[2] and order["meta"]["versionId"] == match[3]
    assert order["intent"] == "order" and order["subject"]["reference"] == "Patient/syn-patient-casea"
    assert order["resourceType"] == "ServiceRequest" and order["status"] == "active"
    draft_ref = draft["body"]["fhir_draft_ref"]
    accepted_refs = {draft_ref, draft_ref.split("/_history/")[0]}
    assert any(ref["reference"] in accepted_refs for ref in order["basedOn"])
    assert json_response(client.get(f"{service('fhir')}/{match[1]}")) == order


@pytest.mark.live
def test_level0_accession(expect_clinician_text, hero, core_library):
    expect_clinician_text(f"accession={hero['accession']}", [hero["accession"], core_library["synthetic_badge"]])
