"""One exception type for every user-presentable cloud failure."""
from __future__ import annotations


class CloudError(Exception):
    """A failure the API reports as ``{"error", "detail", "code", ...extra}``.

    ``status`` is the HTTP status the route layer will use.  The message is
    written for the end user (what happened and what to do) and must never
    contain secrets: callers pass rclone output through ``redact`` first.
    """

    def __init__(self, message, *, status=400, code="bad_request", **extra):
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = extra

    def payload(self):
        titles = {400: "Bad request", 401: "unauthorized", 404: "not found",
                  409: "conflict", 422: "preflight failed", 501: "not available",
                  502: "provider or rclone failure", 503: "dependency missing",
                  504: "timeout"}
        body = {"error": titles.get(self.status, "error"),
                "detail": str(self), "code": self.code}
        body.update(self.extra)
        return body
