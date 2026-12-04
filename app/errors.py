"""业务异常：统一成 {error:{code,message,details}} 的结构化响应。"""

from __future__ import annotations


class SaiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: list | dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict:
        body: dict = {"code": self.code, "message": self.message}
        if self.details is not None:
            body["details"] = self.details
        return {"error": body}


class ValidationError(SaiError):
    def __init__(self, message: str, details: list | dict | None = None):
        super().__init__(422, "validation_failed", message, details)


class NotFound(SaiError):
    def __init__(self, message: str):
        super().__init__(404, "not_found", message)


class Conflict(SaiError):
    def __init__(self, message: str, details: list | dict | None = None):
        super().__init__(409, "conflict", message, details)


class OrgMismatch(SaiError):
    def __init__(self, message: str, details: list | dict | None = None):
        super().__init__(403, "org_mismatch", message, details)


class UpstreamFailed(SaiError):
    def __init__(self, message: str, details: list | dict | None = None):
        super().__init__(502, "upstream_failed", message, details)
