"""Local schema resources for the relay's additive contract."""

import json
from importlib.resources import files


def load_v12(name):
    if "/" in name or "\\" in name:
        raise ValueError("Expected a v1.2 resource name")
    return json.loads(files("hilum.protocol").joinpath("v1_2", name + ".json").read_text(encoding="utf-8"))
