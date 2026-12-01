"""Wire payloads from CockpitSidebar, Report, and the stage case controls."""

import pytest
from pydantic import ValidationError

from hilum.agents.provider.app import ConsultRequest, VariantRequest as ProviderVariant
from hilum.agents.radiologist.app import DocumentationCheck
from hilum.agents.radiologist.pacs_agent import PacsRequest, VariantRequest as RadVariant


THREAD = "68cdc304-431e-4e1b-afe1-30baf90997ef"


def test_typed_pacs_turn():
    series = "2.25.123"
    state = {"active_series_uid": series, "sop_instance_uid": "2.25.124", "frame1": 8,
             "layout": {"rows": 1, "columns": 1}, "window": {"width": 256, "center": 128}}
    body = {
        "text": "open the right great saphenous vein", "origin": "typed",
        "study_instance_uid": "2.25.122", "accession": "SYN-ACC-A001", "thread_id": THREAD,
        "current_modality": "US", "scenario_variant": None, "viewer_state": state,
        "viewer_series": [{"series_number": 2, "series_instance_uid": series, "modality": "US",
                           "description": "R great saphenous junction", "num_instances": 1, "num_frames": 100}],
    }
    assert PacsRequest.model_validate(body).model_dump(mode="json", exclude_unset=True) == body
    with pytest.raises(ValidationError, match="slice_count"):
        PacsRequest.model_validate({**body, "viewer_state": {**state, "slice_count": 100}})


@pytest.mark.parametrize(("model", "payload", "obsolete"), [
    (DocumentationCheck, {"communication_documented": False}, {"report_has_communication": False}),
    (RadVariant, {"thread_id": THREAD, "accession": "SYN-ACC-D002", "variant": "3A", "policy_preset": "ACR"},
     {"thread_id": THREAD, "variant": "3A"}),
    (ProviderVariant, {"thread_id": THREAD, "scenario_variant": "3B"}, {"thread_id": THREAD, "variant": "3B"}),
    # The current UI posts the human answer only. Explicit consult clients use topic, not a request ID.
    (ConsultRequest, {"topic": "adrenal"}, {"client_request_id": THREAD}),
])
def test_clinical_controls(model, payload, obsolete):
    assert model.model_validate(payload).model_dump(mode="json") == payload
    with pytest.raises(ValidationError):
        model.model_validate(obsolete)
