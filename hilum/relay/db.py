import hashlib
import os
import secrets
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .crypto import public_jwk
from .errors import RelayError
from .jcs import subject_hash
from .validator import ROLES, ROLES_V12, VERSION, VERSION_V120, validate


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


def ensure_demo_journals(c):
    migration = Path(__file__).resolve().parents[2] / "deploy/postgres/demo-journals.sql"
    c.execute(migration.read_text(encoding="utf-8"))


def ensure_schema():
    validate("roles", ROLES)
    validate("roles", ROLES_V12, version=VERSION_V120)
    with connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(8100, 1)")
        c.execute(Path(__file__).with_name("schema.sql").read_text())
        ensure_demo_journals(c)
        for role in ROLES["roles"]:
            c.execute(
                """INSERT INTO role_definitions(role, definition_json) VALUES (%s,%s)
                         ON CONFLICT DO NOTHING""",
                (role["role"], Jsonb(role)),
            )
        for role in ROLES_V12["roles"]:
            c.execute(
                """INSERT INTO role_definitions_v1_2(role, definition_json) VALUES (%s,%s)
                         ON CONFLICT DO NOTHING""",
                (role["role"], Jsonb(role)),
            )
        defaults = {
            "llm_chaos_offline": os.getenv("LLM_CHAOS_OFFLINE") == "1",
            "role_registry_hash": subject_hash(ROLES),
            "role_registry_hash_v1_2": subject_hash(ROLES_V12),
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
        else:
            # Keep the private relay signing seed off shared relay_meta in PostgreSQL.
            tag = hashlib.sha256(os.environ["HILUM_DB_URL"].encode("utf-8")).hexdigest()[:16]
            key_path = Path(f"/tmp/hilum-relay-{tag}.jwk")
        key_path.parent.mkdir(parents=True, exist_ok=True)
        if not key_path.exists():
            raw_seed = seed or secrets.token_hex(32)
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=key_path.parent) as tmp:
                tmp.write(raw_seed)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.chmod(tmp.name, 0o600)
                with suppress(FileExistsError):
                    os.link(tmp.name, key_path)
        stored = key_path.read_text(encoding="utf-8").strip()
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


def role_definition(c, role, version=VERSION):
    if version == VERSION_V120:
        row = c.execute("SELECT definition_json FROM role_definitions_v1_2 WHERE role=%s", (role,)).fetchone()
        if row:
            return row["definition_json"]
    elif version != VERSION:
        raise RelayError(403, "NOT_PERMITTED", "Unsupported role registry")
    row = c.execute("SELECT definition_json FROM role_definitions WHERE role=%s", (role,)).fetchone()
    if not row:
        raise RelayError(403, "NOT_PERMITTED", "Unknown role")
    return row["definition_json"]
