"""Account access: Supabase access tokens are verified locally before bodies, calculations or storage."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import anyio
import jwt
from jwt import PyJWK, PyJWKSet
from jwt.exceptions import PyJWKError, PyJWKSetError, PyJWTError
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .static_ui import is_public_ui_request

SUPABASE_URL_ENV = "SPREADLINE_SUPABASE_URL"
INLINE_JWKS_ENV = "SPREADLINE_AUTH_JWKS"
MAX_TOKEN_LENGTH = 8192
AUDIENCE = "authenticated"
ALGORITHMS = ("ES256", "RS256")
LEEWAY_SECONDS = 30
JWKS_REFRESH_SECONDS = 600
JWKS_RETRY_SECONDS = 15
JWKS_FIRST_LOAD_WAIT_SECONDS = 3.0
DEMONSTRATION_ACTOR = "prototype-demo-unverified"
JWT_PATTERN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
OPERATOR_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}")
_user: ContextVar[str | None] = ContextVar("spreadline_user", default=None)


def authenticated_user() -> str:
    """The signed-in account (JWT `sub`, a canonical UUID) for the current request."""
    user = _user.get()
    if user is None:
        raise RuntimeError("Authenticated user identity is unavailable")
    return user


def valid_actor(actor: str) -> str:
    if OPERATOR_PATTERN.fullmatch(actor) is None:
        raise ValueError("Actor must be a bounded ASCII identifier")
    return actor


@dataclass(frozen=True)
class AuthConfig:
    issuer: str
    jwks_url: str | None
    inline_jwks: str | None


def _configuration() -> AuthConfig:
    raw = os.environ.get(SUPABASE_URL_ENV, "").strip().rstrip("/")
    parts = urlsplit(raw)
    loopback = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if (
        not raw
        or parts.username
        or parts.password
        or parts.path
        or parts.query
        or parts.fragment
        or not parts.hostname
        or not (parts.scheme == "https" or (parts.scheme == "http" and loopback))
    ):
        raise ValueError(
            f"Authentication requires {SUPABASE_URL_ENV} to be the project's https origin "
            "(http only on loopback), for example https://<project-ref>.supabase.co"
        )
    issuer = f"{raw}/auth/v1"
    inline = os.environ.get(INLINE_JWKS_ENV, "").strip() or None
    return AuthConfig(issuer, None if inline else f"{issuer}/.well-known/jwks.json", inline)


@dataclass
class KeySet:
    """In-memory verification keys. Requests only read; a background thread fetches."""

    config: AuthConfig
    keys: dict[str, PyJWK] = field(default_factory=dict)
    loaded: threading.Event = field(default_factory=threading.Event)
    wake: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    started: bool = False

    def install(self, document: Any) -> None:
        try:
            found = PyJWKSet.from_dict(document)
        except (PyJWKSetError, PyJWKError, TypeError, ValueError, KeyError) as exc:
            raise ValueError("JWKS document has no usable keys") from exc
        keys = {
            key.key_id: key
            for key in found.keys
            if isinstance(key.key_id, str) and key.algorithm_name in ALGORITHMS
        }
        if not keys:
            raise ValueError("JWKS document has no ES256 or RS256 signing keys")
        with self.lock:
            self.keys = keys
        self.loaded.set()

    def get(self, kid: str) -> PyJWK | None:
        with self.lock:
            return self.keys.get(kid)

    def start(self) -> None:
        with self.lock:
            if self.started:
                return
            self.started = True
        if self.config.inline_jwks is not None:
            try:
                self.install(json.loads(self.config.inline_jwks))
            except ValueError:
                pass  # Stays unloaded: requests get 503 until the configuration is fixed.
            return
        threading.Thread(target=self._refresh_forever, name="spreadline-jwks", daemon=True).start()

    def request_refresh(self) -> None:
        self.wake.set()

    def _refresh_forever(self) -> None:
        url = self.config.jwks_url
        assert url is not None
        while True:
            try:
                with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 - https/loopback only
                    self.install(json.loads(response.read(1_000_000)))
                delay = JWKS_REFRESH_SECONDS
            except (OSError, ValueError):
                delay = JWKS_RETRY_SECONDS
            self.wake.wait(delay)
            if self.wake.is_set():
                self.wake.clear()
                time.sleep(1)  # Bounds refreshes that unknown key IDs can trigger.


_key_sets: dict[AuthConfig, KeySet] = {}
_key_sets_lock = threading.Lock()


def key_set(config: AuthConfig) -> KeySet:
    with _key_sets_lock:
        found = _key_sets.get(config)
        if found is None:
            found = _key_sets[config] = KeySet(config)
    found.start()
    return found


class Rejected(Exception):
    pass


def verify_access_token(token: str, config: AuthConfig, keys: KeySet) -> str:
    """Return the account UUID of a valid Supabase user access token, or raise Rejected."""
    if not JWT_PATTERN.fullmatch(token):
        raise Rejected()
    try:
        header = jwt.get_unverified_header(token)
    except PyJWTError as exc:
        raise Rejected() from exc
    algorithm, kid = header.get("alg"), header.get("kid")
    if algorithm not in ALGORITHMS or not isinstance(kid, str):
        raise Rejected()
    key = keys.get(kid)
    if key is None:
        keys.request_refresh()
        raise Rejected()
    if key.algorithm_name != algorithm:
        raise Rejected()
    try:
        claims = jwt.decode(
            token,
            key.key,
            algorithms=[algorithm],
            audience=AUDIENCE,
            issuer=config.issuer,
            leeway=LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "sub", "aud", "iss", "role"]},
        )
    except PyJWTError as exc:
        raise Rejected() from exc
    subject = claims.get("sub")
    if claims.get("role") != AUDIENCE or claims.get("is_anonymous") is True or not isinstance(subject, str):
        raise Rejected()
    try:
        user = str(UUID(subject))
    except ValueError as exc:
        raise Rejected() from exc
    if user != subject:
        raise Rejected()
    return user


def _problem(status: int, code: str, message: str, scope: Scope) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse({"detail": {"code": code, "message": message}}, status_code=status, headers=headers)


class AccountAuthenticationMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await self.app(scope, receive, send)
            return
        if scope["path"] == "/health" and scope["method"] in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return
        if is_public_ui_request(scope):
            await self.app(scope, receive, send)
            return
        try:
            config = _configuration()
        except ValueError as exc:
            await _problem(503, "authentication_not_configured", str(exc), scope)(scope, receive, send)
            return
        keys = key_set(config)
        if not keys.loaded.is_set():
            await anyio.to_thread.run_sync(keys.loaded.wait, JWKS_FIRST_LOAD_WAIT_SECONDS)
            if not keys.loaded.is_set():
                await _problem(
                    503,
                    "authentication_unavailable",
                    "Sign-in keys are not available yet; retry shortly",
                    scope,
                )(scope, receive, send)
                return
        headers = [value for name, value in scope.get("headers", []) if name.lower() == b"authorization"]
        user = None
        if len(headers) == 1 and len(headers[0]) <= MAX_TOKEN_LENGTH + 7:
            scheme, separator, value = headers[0].partition(b" ")
            if separator and scheme.lower() == b"bearer":
                try:
                    user = verify_access_token(value.decode("ascii"), config, keys)
                except (UnicodeDecodeError, Rejected):
                    user = None
        if user is None:
            await _problem(
                401, "authentication_required", "Sign in again: one valid account session is required", scope
            )(scope, receive, send)
            return

        async def private_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = dict(message)
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"cache-control"
                ]
                message["headers"] = [
                    *headers,
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                ]
            await send(message)

        context = _user.set(user)
        try:
            await self.app(scope, receive, private_send)
        finally:
            _user.reset(context)
