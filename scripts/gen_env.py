#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Create .env from .env.example if absent and populate blank secrets with random hex.
Never overwrites values that are already set. Standard library only."""

import os
import re
import secrets
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS = (
    "POSTGRES_PASSWORD",
    "ORTHANC_ADMIN_PASSWORD",
    "ORTHANC_DB_PASSWORD",
)


def main() -> int:
    env_path = ROOT / ".env"
    example_path = ROOT / ".env.example"
    created = not env_path.exists()
    if created:
        shutil.copy(example_path, env_path)

    text = env_path.read_text(encoding="utf-8")
    filled: list[str] = []
    for name in SECRETS:
        blank = re.compile(rf"^{name}=[ \t]*(#.*)?$", re.MULTILINE)
        if blank.search(text):
            text = blank.sub(f"{name}={secrets.token_hex(16)}", text, count=1)
            filled.append(name)
        elif not re.search(rf"^{name}=", text, re.MULTILINE):
            suffix = "" if text.endswith("\n") else "\n"
            text += f"{suffix}{name}={secrets.token_hex(16)}\n"
            filled.append(name)

    env_path.write_text(text, encoding="utf-8")
    os.chmod(env_path, 0o600)
    if created or filled:
        action = "created" if created else "updated"
        print(f".env {action}; generated: {', '.join(filled) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
