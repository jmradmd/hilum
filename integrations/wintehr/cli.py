"""Run with python -m integrations.wintehr.cli --help on the staging integration host."""
import argparse
import asyncio
import json
import os
from pathlib import Path
from uuid import UUID

import httpx
import psycopg

from integrations.wintehr.client import (
    RESET_SQL, VERIFY_SQL, VerificationError, check_registration, check_reset, publish_plans, registration_sql,
    verify, write_evidence,
)


async def run(args):
    if args.command == "sql":
        print("-- Preview-only. Use register or reset for verified changes.",
              "BEGIN;", registration_sql(), RESET_SQL, VERIFY_SQL, "ROLLBACK;", sep="\n")
        return 0
    if args.command == "verify":
        async with httpx.AsyncClient(timeout=5, trust_env=False) as http:
            report = await verify(http, args.fhir, args.gateway, expected_thread_id=args.expected_thread_id)
        if args.evidence:
            write_evidence(report, args.evidence)
        print(json.dumps(report, indent=2))
        return int(not report["ok"])
    dsn = os.getenv("WINTEHR_REGISTRY_DSN")
    if not dsn:
        raise ValueError("Set WINTEHR_REGISTRY_DSN for the WintEHR emr_db database")
    async with await psycopg.AsyncConnection.connect(dsn, connect_timeout=5) as conn:
        if args.command == "register":
            await conn.execute(registration_sql())
        cursor = await conn.execute(RESET_SQL)
        check_reset(await cursor.fetchall())
        cursor = await conn.execute(VERIFY_SQL)
        receipt = check_registration(await cursor.fetchall())
    if args.command == "register":
        async with httpx.AsyncClient(timeout=5, trust_env=False) as http:
            try:
                plans = await publish_plans(http, args.fhir)
            except (VerificationError, httpx.HTTPError) as exc:
                error = str(exc) if isinstance(exc, VerificationError) else type(exc).__name__
                print(json.dumps({"registry": receipt, "plans": {"ok": False, "error": error}}, indent=2))
                return 1
        print(json.dumps({"registry": receipt, "plans": {"ok": True, "readbacks": plans}}, indent=2))
        return 0
    print(json.dumps(receipt, indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sql", help="print preview-only registry SQL ending in ROLLBACK")
    commands.add_parser("reset", help="reset and verify all four registry columns")
    register = commands.add_parser("register", help="upsert and verify both services, then publish their HAPI plans")
    verifier = commands.add_parser("verify", help="write/read a synthetic draft and exercise CDS discovery and both hooks")
    for sub in (register, verifier):
        sub.add_argument("--fhir", default=os.getenv("WINTEHR_FHIR_BASE", "http://localhost:8888/fhir"))
    verifier.add_argument("--gateway", default="http://localhost:8170")
    verifier.add_argument("--expected-thread-id", type=UUID,
                          help="require both direct hooks to link this already-open synthetic Cat 1 thread")
    verifier.add_argument("--evidence", type=Path)
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
