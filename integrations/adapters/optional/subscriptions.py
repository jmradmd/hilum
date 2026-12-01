"""Verify and normalize signed FHIR Subscription notifications."""

import hashlib
import hmac
import json
import os
import re
from collections import OrderedDict

from fastapi import APIRouter, HTTPException, Request

from ._body import read_body

router = APIRouter()
FHIR_ID = re.compile(r"[A-Za-z0-9.-]{1,64}")
RESOURCE = re.compile(r"[A-Z][A-Za-z0-9]{0,63}")
MAX_RECEIPTS = 4096


def verify_signature(request, body):
    secret = os.getenv("FHIR_SUBSCRIPTION_HMAC_SECRET")
    if not secret:
        raise HTTPException(503, "FHIR subscription signing secret is not configured")
    signatures = request.headers.getlist("x-hilum-signature") + request.headers.getlist("x-hub-signature-256")
    if not signatures:
        raise HTTPException(401, "FHIR subscription signature is required")
    expected = hmac.digest(secret.encode(), body, "sha256")
    for signature in signatures:
        raw = signature.removeprefix("sha256=")
        if not re.fullmatch(r"[a-fA-F0-9]{64}", raw) or not hmac.compare_digest(bytes.fromhex(raw), expected):
            raise HTTPException(403, "Invalid FHIR subscription signature")


def normalize(bundle, subscription_id):
    if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle":
        raise ValueError("Expected a FHIR Bundle")
    kind, entries = bundle.get("type"), bundle.get("entry", [])
    if kind not in ("subscription-notification", "history") or not isinstance(entries, list):
        raise ValueError("Expected a subscription-notification or history Bundle")
    resources, focus = [], []
    notification_type = kind
    status_seen = False
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError("Invalid FHIR Bundle entry")
        resource = entry.get("resource")
        if resource is None and kind == "history":
            request = entry.get("request")
            url = request.get("url") if isinstance(request, dict) and request.get("method") == "DELETE" else None
            if isinstance(url, str) and re.fullmatch(r"[A-Z][A-Za-z0-9]{0,63}/[A-Za-z0-9.-]{1,64}", url):
                resources.append(url)
                continue
        if not isinstance(resource, dict):
            raise ValueError("Expected a Bundle entry resource")
        resource_type, resource_id = resource.get("resourceType"), resource.get("id")
        if not isinstance(resource_type, str) or not RESOURCE.fullmatch(resource_type):
            raise ValueError("Invalid Bundle resource type")
        if resource_type == "SubscriptionStatus":
            if index != 0:
                raise ValueError("SubscriptionStatus must be the first entry")
            status_seen = True
            subscription = resource.get("subscription")
            ref = subscription.get("reference") if isinstance(subscription, dict) else None
            if not isinstance(ref, str) or not (ref == f"Subscription/{subscription_id}" or ref.endswith(f"/Subscription/{subscription_id}")):
                raise ValueError("SubscriptionStatus does not match the endpoint subscription")
            notification_type = resource.get("type")
            if notification_type not in ("handshake", "heartbeat", "event-notification", "query-status", "query-event"):
                raise ValueError("Invalid SubscriptionStatus type")
            events = resource.get("notificationEvent", [])
            if not isinstance(events, list):
                raise ValueError("Invalid SubscriptionStatus notification events")
            for event in events:
                if not isinstance(event, dict):
                    raise ValueError("Invalid SubscriptionStatus event")
                event_focus = event.get("focus")
                if isinstance(event_focus, dict) and isinstance(event_focus.get("reference"), str):
                    focus.append(event_focus["reference"])
        elif isinstance(resource_id, str) and FHIR_ID.fullmatch(resource_id):
            resources.append(f"{resource_type}/{resource_id}")
        elif resource_id is not None:
            raise ValueError("Invalid Bundle resource ID")
    if kind == "subscription-notification" and not status_seen:
        raise ValueError("Expected a SubscriptionStatus entry")
    return {"type": notification_type, "resource_refs": resources, "focus": focus}


@router.post("/fhir/subscriptions/{subscription_id}/notify")
async def notify(subscription_id: str, request: Request):
    if not FHIR_ID.fullmatch(subscription_id):
        raise HTTPException(400, "Invalid FHIR subscription ID")
    body = await read_body(request)
    verify_signature(request, body)
    try:
        bundle = json.loads(body)
        event = normalize(bundle, subscription_id)
        canon = json.dumps(bundle, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "Invalid FHIR subscription notification") from exc
    digest = hashlib.sha256(canon).hexdigest()
    identifier = bundle.get("identifier")
    identifier = identifier.get("value") if isinstance(identifier, dict) else None
    notification_id = identifier or bundle.get("id") or digest
    if not isinstance(notification_id, str) or len(notification_id) > 256:
        raise HTTPException(400, "Invalid FHIR notification identifier")

    receipts = getattr(request.app.state, "fhir_subscription_receipts", None)
    if receipts is None:
        receipts = request.app.state.fhir_subscription_receipts = OrderedDict()
    key = subscription_id, notification_id
    previous = receipts.get(key)
    if previous is not None and previous != digest:
        raise HTTPException(409, "Notification identifier already used for a different bundle")
    receipts[key] = digest
    receipts.move_to_end(key)
    if len(receipts) > MAX_RECEIPTS:
        receipts.popitem(last=False)
    return {"subscription_id": subscription_id, "notification_id": notification_id,
            "duplicate": previous is not None, "event": event}
