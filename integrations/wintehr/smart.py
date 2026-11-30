"""SMART EHR launch: browser-bound, single-use state and public-client PKCE."""
import asyncio
import base64
import hashlib
import logging
import os
import re
import secrets
from dataclasses import asdict, dataclass
from time import monotonic
from urllib.parse import urlsplit

import httpx
import psycopg
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from psycopg.types.json import Jsonb

router = APIRouter()
LOG = logging.getLogger(__name__)
TTL = 300
LIMIT = 1024
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
PATIENT_ID = re.compile(r"[A-Za-z0-9.-]{1,64}")


def _error(status, detail):
    return HTTPException(status, detail, headers=NO_STORE)


def _hash(value):
    return hashlib.sha256(value.encode("ascii")).digest()


@dataclass(frozen=True)
class Launch:
    verifier: str
    token_url: str
    audience: str
    callback: str
    client: str


class LaunchStore:
    def __init__(self):
        self.dsn = os.getenv("ADAPTERS_SMART_STATE_DSN")
        self.pending = {}

    async def transfer(self, state, browser, launch=None):
        # A copied callback URL alone must not redeem another browser's launch.
        key = _hash(f"{state}:{browser}").hex()
        if not self.dsn:
            now = monotonic()
            self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
            if launch is None:
                entry = self.pending.pop(key, None)
                return entry[1] if entry else None
            if len(self.pending) >= LIMIT:
                raise _error(503, "Launch capacity reached")
            self.pending[key] = (now + TTL, launch)
            return None
        try:
            async with asyncio.timeout(3):
                async with await psycopg.AsyncConnection.connect(self.dsn) as conn:
                    # Serialize the count/insert and first-use DDL across workers.
                    await conn.execute("SELECT pg_advisory_xact_lock(8170, 1)")
                    await conn.execute("""CREATE TABLE IF NOT EXISTS adapters_smart_state
                        (key text PRIMARY KEY, expires_at timestamptz NOT NULL, launch jsonb NOT NULL)""")
                    await conn.execute("DELETE FROM adapters_smart_state WHERE expires_at <= now()")
                    if launch is None:
                        cursor = await conn.execute(
                            "DELETE FROM adapters_smart_state WHERE key=%s RETURNING launch", (key,))
                        row = await cursor.fetchone()
                        return Launch(**row[0]) if row else None
                    cursor = await conn.execute("""INSERT INTO adapters_smart_state
                        SELECT %s, now() + %s * interval '1 second', %s
                        WHERE (SELECT count(*) FROM adapters_smart_state) < %s""",
                        (key, TTL, Jsonb(asdict(launch)), LIMIT))
                    if not cursor.rowcount:
                        raise _error(503, "Launch capacity reached")
        except (psycopg.Error, TimeoutError) as exc:
            LOG.warning("SMART state store unavailable: %s", type(exc).__name__)
            raise _error(503, "Launch store unavailable") from exc


def _http(request):
    return httpx.AsyncClient(transport=getattr(request.app.state, "smart_transport", None),
                             timeout=4, follow_redirects=False, trust_env=False)


def _trusted(url, bases):
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme in ("https", "http") and bool(parts.hostname)
                and parts.username is None and not parts.fragment
                and not any(ord(c) < 33 or c == "\\" for c in url)
                and (parts.scheme, parts.netloc) in
                {(urlsplit(base).scheme, urlsplit(base).netloc) for base in bases})
    except ValueError:
        return False


async def _endpoints(request, issuer, api, trusted):
    async with _http(request) as http:
        try:
            response = await http.get(f"{issuer}/.well-known/smart-configuration")
        except httpx.RequestError as exc:
            LOG.warning("SMART discovery unavailable: %s", type(exc).__name__)
        else:
            if response.is_success:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise _error(502, "Invalid SMART discovery") from exc
                if not isinstance(data, dict):
                    raise _error(502, "Invalid SMART discovery")
                urls = data.get("authorization_endpoint"), data.get("token_endpoint")
                if not all(_trusted(url, trusted) for url in urls):
                    raise _error(502, "Untrusted SMART endpoint")
                methods = data.get("code_challenge_methods_supported")
                if methods is not None and (not isinstance(methods, list) or "S256" not in methods):
                    raise _error(502, "Issuer does not support S256")
                return urls
            LOG.info("SMART discovery returned HTTP %s", response.status_code)
    return f"{api}/oauth/authorize", f"{api}/oauth/token"


@router.get("/smart/launch")
async def smart_launch(request: Request, iss: str, launch: str, aud: str | None = None,
                       scope: str = "launch patient/Patient.r", format: str = "redirect"):
    fhir = os.getenv("WINTEHR_FHIR_BASE", "http://localhost:8888/fhir").rstrip("/")
    api = os.getenv("WINTEHR_API_BASE", "http://localhost:8000").rstrip("/")
    issuers = {fhir, api} | {s.strip().rstrip("/") for s in
                             os.getenv("SMART_ALLOWED_ISSUERS", "").split(",") if s.strip()}
    issuer = iss.rstrip("/")
    audience = (aud or issuer).rstrip("/")
    if (issuer not in issuers or not _trusted(issuer, issuers)
            or audience not in ({issuer, fhir} if issuer == api else {issuer})):
        raise _error(400, "Invalid SMART issuer or audience")
    if not launch.strip() or len(launch) > 4096 or format not in ("json", "redirect"):
        raise _error(400, "Invalid launch request")
    fallback = api if issuer in (api, fhir) else issuer
    trusted = {issuer, fallback} | set(os.getenv("SMART_OAUTH_ORIGINS", "").split(","))
    authorize, token = await _endpoints(request, issuer, fallback, trusted)
    state, verifier, browser = (secrets.token_urlsafe(32) for _ in range(3))
    callback = os.getenv("SMART_REDIRECT_URI", "http://localhost:8170/smart/callback")
    client = os.getenv("SMART_CLIENT_ID", "hilum")
    await request.app.state.launches.transfer(state, browser, Launch(verifier, token, audience, callback, client))
    url = str(httpx.URL(authorize).copy_merge_params({
        "response_type": "code", "client_id": client, "redirect_uri": callback, "state": state,
        "launch": launch, "aud": audience, "scope": scope, "code_challenge_method": "S256",
        "code_challenge": base64.urlsafe_b64encode(_hash(verifier)).rstrip(b"=").decode("ascii"),
    }))
    response = (JSONResponse({"authorization_url": url}, headers=NO_STORE) if format == "json"
                else RedirectResponse(url, status_code=302, headers=NO_STORE))
    response.set_cookie(f"smart_{state}", browser, max_age=TTL, httponly=True,
                        secure=callback.startswith("https:"), samesite="lax", path="/smart/callback")
    return response


@router.get("/smart/callback")
async def smart_callback(request: Request, code: str = "", state: str = ""):
    if not code.strip() or len(code) > 4096 or not re.fullmatch(r"[\w-]{43}", state, re.ASCII):
        raise _error(400, "Missing or invalid authorization code or state")
    cookie = f"smart_{state}"
    browser = request.cookies.get(cookie, "")
    if not re.fullmatch(r"[\w-]{43}", browser, re.ASCII):
        raise _error(400, "Invalid launch state")
    entry = await request.app.state.launches.transfer(state, browser)
    if not entry:
        raise _error(400, "Unknown or expired launch state")
    async with _http(request) as http:
        try:
            result = await http.post(entry.token_url, data={
                "grant_type": "authorization_code", "code": code, "code_verifier": entry.verifier,
                "client_id": entry.client, "redirect_uri": entry.callback})
            result.raise_for_status()
            data = result.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid token response")
            token, patient = data.get("access_token"), data.get("patient")
            if (not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/\-]+=*", token)
                    or str(data.get("token_type")).lower() != "bearer"
                    or not isinstance(patient, str) or not PATIENT_ID.fullmatch(patient)
                    or patient in (".", "..")):
                raise ValueError("Invalid patient launch")
            resource = await http.get(f"{entry.audience}/Patient/{patient}",
                                      headers={"Authorization": f"Bearer {token}"})
            resource.raise_for_status()
            body = resource.json()
            if not isinstance(body, dict) or (body.get("resourceType"), body.get("id")) != ("Patient", patient):
                raise ValueError("Patient context mismatch")
        except (httpx.HTTPError, ValueError) as exc:
            LOG.warning("SMART exchange rejected: %s", type(exc).__name__)
            raise _error(502, "Unable to verify authorized patient context") from exc
    response = JSONResponse({"patient": patient, "aud": entry.audience, "scope": data.get("scope", ""),
                             "authenticated": True}, headers=NO_STORE)
    response.delete_cookie(cookie, path="/smart/callback")
    return response
