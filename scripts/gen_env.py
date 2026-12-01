#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Fill missing local Compose settings without displaying credentials."""
import argparse
import fcntl
import os
import re
import secrets
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ("POSTGRES_PASSWORD", "ORTHANC_ADMIN_PASSWORD", "ORTHANC_DB_PASSWORD",
           "HILUM_DB_PASSWORD")
DEFAULTS = {
    "PATIENT_BIND": "127.0.0.1",
    "DEMO_MODE": "live",
    "APP_PROFILE": "demo",
    "DEMO_SAFE_DIAL": "1",
    "OPENPACS_PHI_EGRESS_ALLOW": "ollama,vllm,mlx",
    "LIVE_LLM_PROVIDER": "openai",
    "LIVE_LLM_MODEL": "gpt-6.2-sol",
    "LLM_REASONING_EFFORT": "low",
    "LLM_SERVICE_TIER": "priority",
    "AGENT_RUNTIME": "native",
}

# Consume a complete assignment, including quoted multi-line values. Never evaluate it.
ASSIGN = re.compile(
    r"""^[ \t]*(?:export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z_0-9]*)[ \t]*=[ \t]*"""
    r"""(?P<value>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\n]*)[^\n]*$""", re.M
)


def assignments(text):
    result = {}
    for match in ASSIGN.finditer(text):
        raw = match["value"].strip()
        if not raw.startswith(('"', "'")):
            raw = re.split(r"(?:^|\s)#", raw, maxsplit=1)[0].rstrip()
        content = raw[1:-1] if raw[:1] in ('"', "'") and raw[-1:] == raw[:1] else raw
        if content.strip():
            result[match["name"]] = raw
    return result


def generate(root, config_dir):
    env = root / ".env"
    template = root / ".env.example"
    if env.is_symlink():
        raise SystemExit("Refusing to write a symlinked .env")
    exists = env.exists()
    if exists:
        env.chmod(0o600)
    original = env.read_text() if exists else (template.read_text() if template.exists() else "")
    existing = assignments(original) if exists else {}
    values = dict(DEFAULTS)
    for name in SECRETS:
        if name not in existing:
            values[name] = secrets.token_hex(16)
    for filename in ("siim.env", "claude-api.env", "openai.env"):
        config = config_dir / filename
        if config.is_file():
            for name, value in assignments(config.read_text()).items():
                if (filename == "siim.env" and name.startswith("SIIM_")) or (
                    filename == "claude-api.env" and name == "ANTHROPIC_API_KEY"
                ) or (filename == "openai.env" and name == "OPENAI_API_KEY"):
                    values[name] = value
    has_openai = bool(existing.get("OPENAI_API_KEY") or values.get("OPENAI_API_KEY"))
    has_anthropic = bool(existing.get("ANTHROPIC_API_KEY") or values.get("ANTHROPIC_API_KEY"))
    if has_anthropic and not has_openai and "LIVE_LLM_PROVIDER" not in existing:
        values["LIVE_LLM_PROVIDER"] = "anthropic"
        if "LIVE_LLM_MODEL" not in existing:
            values["LIVE_LLM_MODEL"] = "claude-sonnet-4-6"
    elif existing.get("LIVE_LLM_PROVIDER", "").strip("\"'") == "anthropic" and "LIVE_LLM_MODEL" not in existing:
        values["LIVE_LLM_MODEL"] = "claude-sonnet-4-6"

    # A later blank duplicate must not mask a previously populated setting.
    seen = set()
    def fill(match):
        key = match["name"]
        seen.add(key)
        if key not in values and key not in existing:
            return match.group()
        if (exists or key not in values) and assignments(match.group()):
            return match.group()
        value = existing[key] if key in existing else values[key]
        return f"{key}={value}"

    text = ASSIGN.sub(fill, original)
    missing = [f"{k}={v}\n" for k, v in values.items() if k not in seen]
    if missing:
        text += ("" if not text or text.endswith("\n") else "\n") + "".join(missing)
    if exists and text == original:
        return
    with tempfile.NamedTemporaryFile("w", dir=root, prefix=".env.", delete=False) as tmp:
        try:
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, env)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    print(".env updated" if exists else ".env created")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--config-dir", type=Path, default=Path.home() / ".config/openpacs")
    args = parser.parse_args()
    # Serialize first boot and concurrent refreshes without leaving a lock file.
    fd = os.open(args.root, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        generate(args.root, args.config_dir)
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
