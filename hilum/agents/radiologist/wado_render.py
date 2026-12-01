"""Binary WADO-RS frames. DICOM frame numbers are always one-based."""

import base64
import math
import os
import re
import struct
from pathlib import Path

import yaml

CT_WINDOWS = yaml.safe_load((Path(__file__).resolve().parents[3] / "config/institution.yaml").read_text())[
    "viewer"
]["ct_windows"]
SEED_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNoAAAAggCBd81ytgAAAABJRU5ErkJggg=="
)


def window_tuple(preset, modality):
    if preset in (None, "default", "series_default"):
        return None
    if modality != "CT" or preset not in CT_WINDOWS:
        raise ValueError("INVALID_PARAMS: CT window requires a CT series and a known preset")
    width, center = CT_WINDOWS[preset]
    return f"{center},{width},linear"


def ordered_instances(rows, modality):
    def values(row, key):
        return row.get(key, {}).get("Value", [])

    def instance_key(row):
        return int(next(iter(values(row, "00200013")), 0)), values(row, "00080018")

    if (
        modality not in {"CT", "MR"}
        or not rows
        or not all(values(r, "00200032") and values(r, "00200037") for r in rows)
    ):
        return sorted(rows, key=instance_key)
    # Use one series coordinate system; do not project each slice on a different axis.
    x, y, z, a, b, c = map(float, values(rows[0], "00200037"))
    normal = (y * c - z * b, z * a - x * c, x * b - y * a)
    if not all(map(math.isfinite, normal)) or not any(normal):
        raise ValueError("Invalid DICOM orientation")

    def spatial_key(row):
        position = sum(v * float(p) for v, p in zip(normal, values(row, "00200032"), strict=True))
        if not math.isfinite(position):
            raise ValueError("Invalid slice position")
        return position, instance_key(row)

    return sorted(rows, key=spatial_key)


class WadoRender:
    def __init__(self, http, orthanc_url, *, seed_allowed=False):
        self.http, self.url, self.seed_allowed = http, orthanc_url.rstrip("/"), seed_allowed

    async def frame(self, study_uid, series_uid, sop_uid, frame1, max_frames, modality, preset=None):
        if not all(
            len(u) <= 64 and re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", u) for u in (study_uid, series_uid, sop_uid)
        ):
            raise ValueError("INVALID_PARAMS: invalid DICOM UID")
        if type(frame1) is not int or not 1 <= frame1 <= max_frames:
            raise ValueError("INVALID_PARAMS: frame outside instance")
        params = {"viewport": "512,512"}
        if window := window_tuple(preset, modality):
            params["window"] = window
        if not self.url:
            if not self.seed_allowed:
                raise ValueError("No pixel source configured")
            return SEED_PNG
        password = os.getenv("ORTHANC_PASSWORD") or os.getenv("ORTHANC_ADMIN_PASSWORD")
        auth = (os.getenv("ORTHANC_USERNAME", "admin"), password) if password else None
        response = await self.http.get(
            f"{self.url}/dicom-web/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}"
            f"/frames/{frame1}/rendered",
            params=params,
            headers={"Accept": "image/png"},
            auth=auth,
            timeout=6.0,
        )
        response.raise_for_status()
        data = response.content
        if response.headers.get("content-type", "").split(";")[0] != "image/png":
            raise ValueError("Pixel source did not return PNG")
        png_dimensions(data)
        return data


def png_dimensions(data):
    if len(data) < 33 or not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        raise ValueError("Invalid PNG frame")
    return struct.unpack(">II", data[16:24])
