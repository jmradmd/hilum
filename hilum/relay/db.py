import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .crypto import public_jwk
from .errors import RelayError
from .jcs import subject_hash
from .validator import ROLES, validate


def connect():
    return psycopg.connect(os.environ["HILUM_DB_URL"], row_factory=dict_row, connect_timeout=3)


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def profile():
    return os.environ.get("APP_PROFILE", "prod")


def meta(c, key):
    return c.execute("SELECT value_json FROM relay_meta WHERE key=%s", (key,)).fetchone()["value_json"]


def set_meta(c, key, value):
    c.execute(
        """INSERT INTO relay_meta(key,value_json) VALUES (%s,%s) ON CONFLICT(key)
                 DO UPDATE SET value_json=excluded.value_json,updated_at=now()""",
        (key, Jsonb(value)),
    )


def ensure_schema():
    validate("roles", ROLES)
    with connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(8100, 1)")
        c.execute(Path(__file__).with_name("schema.sql").read_text())
        for role in ROLES["roles"]:
            c.execute(
                """INSERT INTO role_definitions(role, definition_json) VALUES (%s,%s)
                         ON CONFLICT DO NOTHING""",
                (role["role"], Jsonb(role)),
            )
        defaults = {
            "llm_chaos_offline": os.getenv("LLM_CHAOS_OFFLINE") == "1",
            "role_registry_hash": subject_hash(ROLES),
        }
        for name, value in defaults.items():
            c.execute(
                "INSERT INTO relay_meta(key,value_json) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                (name, Jsonb(value)),
            )
        seed = os.environ.get("RELAY_SIGNING_SEED_HEX")
        key_file = os.environ.get("RELAY_SIGNING_KEY_FILE")
        if key_file:
            key_path = Path(key_file)
            if not key_path.exists():
                raw_seed = seed or secrets.token_hex(32)
                key_path.write_text(raw_seed, encoding="utf-8")
                os.chmod(key_path, 0o600)
            stored = key_path.read_text(encoding="utf-8").strip()
            if seed and seed != stored:
                raise ValueError("Configured relay seed differs from persisted signing identity")
        else:
            # Retain the first identity. An accidental config change must not invalidate history.
            c.execute(
                "INSERT INTO relay_meta(key,value_json) VALUES ('relay_seed',%s) ON CONFLICT DO NOTHING",
                (Jsonb(seed or secrets.token_hex(32)),),
            )
            stored = meta(c, "relay_seed")
            if seed and seed != stored:
                raise ValueError("Configured relay seed differs from persisted signing identity")
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(stored))
        jwk = public_jwk(key, "hilum-relay")
    return key, jwk


def thread(c, tid, lock=False):
    sql = "SELECT * FROM threads WHERE thread_id=%s"
    row = c.execute(sql + (" FOR UPDATE" if lock else ""), (tid,)).fetchone()
    if not row:
        raise RelayError(404, "NOT_FOUND", "Unknown thread")
    return row


def role_definition(c, role):
    row = c.execute("SELECT definition_json FROM role_definitions WHERE role=%s", (role,)).fetchone()
    if not row:
        raise RelayError(403, "NOT_PERMITTED", "Unknown role")
    return row["definition_json"]
