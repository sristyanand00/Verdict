"""Request body limits, applied before the body is read and before the login check.

FastAPI reads a request's body (JSON, or a multipart upload spooled to disk)
before it runs the route's dependencies, the login check included. Without a
limit here, anyone, logged in or not, could make the server read gigabytes.

    BodyLimitMiddleware(app, state)

  * A declared Content-Length over the limit is refused at once (413), before
    a single byte is read.
  * A body without Content-Length (chunked) is counted as it arrives and
    refused as soon as it passes the limit.
  * The upload route gets the upload limit (ingest.MAX_BYTES plus room for the
    multipart wrapping), the document upload route its own (VERDICT_DOC_MAX_MB,
    verdict/engine/documents.py); every other route gets MAX_JSON_BODY_BYTES.
  * When uploads are off, the upload route is refused (403) before reading.

The reverse proxy should also cap bodies (docs/DEPLOYMENT.md); this layer
holds when the API is reached directly.
"""

from __future__ import annotations

import json

from starlette.exceptions import HTTPException

from verdict.engine.ingest import MAX_BYTES

UPLOAD_PATH = "/api/databases/upload"
DOCUMENT_UPLOAD_PATH = "/api/knowledge/documents"
#: Largest JSON body. The biggest real ones (a review fix with its SQL, a
#: saved question) are a few kilobytes.
MAX_JSON_BODY_BYTES = 1024 * 1024
#: The upload limit plus the multipart headers and boundaries around the file.
MAX_UPLOAD_BODY_BYTES = MAX_BYTES + 1024 * 1024


class _BodyTooLarge(HTTPException):
    """Raised from receive(). FastAPI passes HTTPException through its body
    parsing unchanged, so it becomes a 413 response."""

    def __init__(self, limit: int) -> None:
        super().__init__(status_code=413, detail=f"Request body is larger than {limit // (1024 * 1024)} MB.")


async def _reply(send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    await send({
        "type": "http.response.start", "status": status,
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
    })
    await send({"type": "http.response.body", "body": body})


class BodyLimitMiddleware:
    def __init__(self, app, state) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        is_upload = scope.get("path") == UPLOAD_PATH
        if is_upload and not self.state.uploads_enabled:
            await _reply(send, 403, "Uploads are turned off on this server. Use one of the provided databases.")
            return
        limit = MAX_UPLOAD_BODY_BYTES if is_upload else MAX_JSON_BODY_BYTES
        if scope.get("path") == DOCUMENT_UPLOAD_PATH and scope.get("method") == "POST":
            from verdict.engine.documents import upload_body_limit

            limit = upload_body_limit()

        declared = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    await _reply(send, 400, "Bad Content-Length header.")
                    return
        if declared is not None and declared > limit:
            await _reply(send, 413, _BodyTooLarge(limit).detail)
            return

        received = 0
        started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge(limit)
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge as e:
            if started:
                raise
            await _reply(send, 413, e.detail)
