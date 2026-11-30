"""Data-only canonical hanging protocols and window presets."""

from copy import deepcopy
from typing import Any

CT_WINDOW_PRESETS: dict[str, tuple[int, int]] = {
    "liver": (150, 60),
    "lung": (1500, -600),
    "bone": (2000, 500),
    "soft_tissue": (400, 40),
    "pe": (700, 100),
    "abdomen": (400, 50),
    "mediastinum": (350, 50),
    "angio": (700, 200),
    "brain": (80, 40),
    "stroke": (40, 40),
    "subdural": (200, 80),
}
SERIES_DEFAULT_PRESETS = frozenset({"default", "series_default"})


def _viewport(study: str, modality: str, plane: str, tokens: list[str], voi: str) -> dict:
    return {
        "study": study,
        "match": {"modality": modality, "plane": plane, "description_tokens": tokens},
        "voi": voi,
    }


CANONICAL_HANGING_PRESETS: dict[str, dict[str, Any]] = {
    "cta-pe": {
        "version": 2,
        "name": "CTA PE",
        "study_match": {
            "modality": "CT",
            "description_any_of": ["cta", "pe", "pulmonary", "angio", "ctpa", "chest"],
        },
        "prior": {"selector": "none"},
        "sync": {"scroll": False, "voi": False},
        "layout": {"rows": 1, "columns": 2},
        "viewports": [
            _viewport("current", "CT", "axial", ["angio", "ctpa", "pe"], "pe"),
            _viewport("current", "CT", "coronal", ["mip"], "pe"),
        ],
    },
    "abdomen-ct-prior": {
        "version": 2,
        "name": "Abdominal CT with Prior",
        "study_match": {
            "modality": "CT",
            "description_any_of": ["abdomen", "abdominal", "pelvis", "portal"],
        },
        "prior": {"selector": "most_recent_matching"},
        "sync": {"scroll": True, "voi": False},
        "layout": {"rows": 1, "columns": 2},
        "viewports": [
            _viewport(study, "CT", "axial", ["abdomen", "portal", "venous", "soft", "axial"], "abdomen")
            for study in ("current", "prior")
        ],
    },
    "liver-mri-multiphasic-prior": {
        "version": 2,
        "name": "Liver MRI Multiphasic + Prior",
        "study_match": {
            "modality": "MR",
            "description_any_of": ["liver", "hepatic", "abdomen", "mri"],
        },
        "prior": {"selector": "most_recent_matching"},
        "sync": {"scroll": True, "voi": False},
        "layout": {"rows": 2, "columns": 2},
        "viewports": [
            _viewport(study, "MR", "axial", tokens, "series_default")
            for study in ("current", "prior")
            for tokens in (["arterial"], ["portal", "venous"])
        ],
    },
}


def get_canonical_preset(preset_id: str, linked: bool = False) -> dict[str, Any]:
    """Return an independent protocol definition."""
    protocol = deepcopy(CANONICAL_HANGING_PRESETS[preset_id])
    protocol["sync"]["voi"] = bool(linked) and protocol["sync"]["scroll"]
    return protocol
