"""The one error type case storage raises; routes turn it into `{detail: {code, message}}`."""

from __future__ import annotations

from .contract_errors import FieldErrors


class CaseStoreError(Exception):
    def __init__(self, status: int, code: str, message: str, *, errors: FieldErrors | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.errors = status, code, errors
