"""Bound request bodies before parsing or authenticating optional adapter messages."""

from fastapi import HTTPException, Request

MAX_BODY = 1024 * 1024


async def read_body(request: Request) -> bytearray:
    lengths = request.headers.getlist("content-length")
    if lengths:
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            raise HTTPException(400, "Invalid Content-Length")
        # Ignore leading zeroes; an arbitrarily large declaration need not fit in an int.
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > len(str(MAX_BODY)) or int(digits) > MAX_BODY:
            raise HTTPException(413, "Request body exceeds 1 MiB")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "Request body exceeds 1 MiB")
        body.extend(chunk)
    return body
