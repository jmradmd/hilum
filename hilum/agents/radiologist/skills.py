"""User-workspace storage. Only reusable viewer vocabulary can reach SQLite."""

import json
import re
from pathlib import Path

from openpacs.hanging import (
    CANONICAL_HANGING_PRESETS,
    CT_WINDOW_PRESETS,
    ProtocolStore,
    validate_hanging_protocol,
)

# ProtocolStore validates the wire shape, but schema-valid free text can still be PHI.
_WORDS = set(
    """
my saved custom default favorite favourite personal workspace reading layout protocol preset
view views current prior compare comparison with and plus linked unlinked sync window windows
cta ct mr mri us cr dx pet pt nm xa mg rf pe dvt chest pulmonary lung bone soft tissue
abdomen abdominal adrenal pelvis pelvic hepatic liver multiphasic contrast arterial portal venous
axial coronal sagittal oblique mip angio ctpa arterial delayed scout localizer t1 t2
compression duplex vascular ultrasound series scroll voi brain stroke mediastinum subdural
left right upper lower flow review routine trauma emergency two four panel by x fast standard
""".split()
)


def vetted_text(value):
    words = re.fullmatch(r"[a-zA-Z0-9]+(?:[ +_-]+[a-zA-Z0-9]+)*", value)
    if (
        len(value) > 80
        or not words
        or any(
            word not in _WORDS and word not in {"1", "2", "3", "4", "1x2", "2x2"}
            for word in re.findall(r"[a-z0-9]+", value.lower())
        )
    ):
        raise ValueError("Use viewer terms for names and matching rules")


def vet_protocol(name, protocol):
    vetted_text(name)
    validate_hanging_protocol(protocol)
    vetted_text(protocol["name"])
    study = protocol["study_match"]
    for value in [study["modality"], *study.get("description_any_of", [])]:
        vetted_text(value)
    for viewport in protocol["viewports"]:
        match = viewport["match"]
        for value in [match["modality"], *match.get("description_tokens", [])]:
            vetted_text(value)


class VettedSkillRegistry(ProtocolStore):
    def __init__(self, path: str | Path = "/tmp/radiologist-skills.sqlite3"):
        super().__init__(path)
        with self._db:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )

    def save_protocol(self, name, protocol, *, human_confirmed=False, overwrite=False):
        vet_protocol(name, protocol)
        super().save_protocol(name, protocol, human_confirmed=human_confirmed, overwrite=overwrite)

    def save_preference(self, name, value, *, human_confirmed=False):
        if human_confirmed is not True:
            raise PermissionError("HUMAN_GATE_REQUIRED")
        allowed = {
            "window_preset": (*CT_WINDOW_PRESETS, "default"),
            "hanging_preset": tuple(CANONICAL_HANGING_PRESETS),
        }
        if name in {"scroll_sync", "voi_sync"}:
            valid = type(value) is bool
        else:
            valid = name in allowed and value in allowed[name]
        if not valid:
            raise ValueError("Unknown preference or value")
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO preferences VALUES (?,?)", (name, json.dumps(value)))

    def list(self):
        names = self._db.execute("SELECT name FROM hanging_protocols WHERE scope='user' ORDER BY name")
        return [
            {"kind": "protocol", "name": name, "protocol": self.load_protocol(name)} for (name,) in names
        ] + [
            {"kind": "preference", "name": name, "value": json.loads(value)}
            for name, value in self._db.execute("SELECT name,value FROM preferences ORDER BY name")
        ]

    def resolve(self, text):
        name = re.sub(r"^(?:apply|use|hang|load)\s+", "", text.strip(), flags=re.I).strip('"')
        row = self._db.execute(
            "SELECT name FROM hanging_protocols WHERE scope='user' AND name=? COLLATE NOCASE", (name,)
        ).fetchone()
        return self.load_protocol(row[0]) if row else None
