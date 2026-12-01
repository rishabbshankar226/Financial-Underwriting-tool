"""Observable account access: Supabase access tokens, verified before bodies, calculations or storage."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Never
from uuid import uuid4

import app.main as main
import jwt
import psycopg
import pytest
from accounts import ISSUER, JWKS, KEY_ID, PRIVATE_KEY, SUPABASE_URL, UNSET, USER_A, USER_B, mint, public_jwk
from app import analysis_routes, case_routes, json_transport, scenario_routes
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient
from httpx2 import Response

CASE_ID = "00000000-0000-4000-8000-000000000001"
COMPARISON_ID = "00000000-0000-4000-8000-000000000002"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
ALLOWED_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")
TOKEN = mint(USER_A)

_CASE = f"/cases/{CASE_ID}"
PROTECTED_ROUTES = (
    ("GET", "/me"),
    ("POST", "/commercial/assessment"),
    ("POST", "/commercial/assessment/"),
    ("POST", "/commercial/analysis"),
    ("POST", "/commercial/analysis/"),
    ("POST", "/commercial/decision"),
    ("POST", "/consumer/decision"),
    ("POST", "/sba/evaluate"),
    *((method, path + suffix) for method, path in (
        ("POST", "/cases"),
        ("GET", "/cases"),
        ("GET", _CASE),
        ("GET", _CASE + "/revisions"),
        ("POST", _CASE + "/revisions"),
        ("GET", _CASE + "/revisions/1"),
        ("POST", _CASE + "/revisions/1/replay"),
        ("POST", _CASE + "/revisions/1/analysis"),
        ("POST", _CASE + "/revisions/1/scenarios/preview"),
        ("POST", _CASE + "/revisions/1/scenario-comparisons"),
        ("GET", _CASE + "/scenario-comparisons"),
        ("GET", _CASE + "/scenario-comparisons/" + COMPARISON_ID),
    ) for suffix in ("", "/")),
    *((method, path) for path in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect")
      for method in ("GET", "HEAD")),
)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(main.app, raise_server_exceptions=False) as client:
        client.headers.pop("authorization", None)
        yield client


def auth(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


@pytest.fixture
def sensitive_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def storage(*args: object, **kwargs: object) -> Never:
        calls.append("storage")
        raise AssertionError("Rejected HTTP request reached storage")

    def calculation(*args: object, **kwargs: object) -> Never:
        calls.append("calculation")
        raise AssertionError("Rejected HTTP request reached a financial calculation")

    monkeypatch.setattr(case_routes, "CaseStore", storage)
    monkeypatch.setattr(scenario_routes, "CaseStore", storage)
    monkeypatch.setattr(case_routes, "configured_database", storage)
    monkeypatch.setattr(scenario_routes, "configured_database", storage)
    monkeypatch.setattr(analysis_routes, "analyze_commercial", calculation)
    monkeypatch.setattr(analysis_routes, "analyze_saved_revision", calculation)
    for name in ("assess_commercial", "decide_commercial", "decide_consumer", "evaluate_sba", "load_size_table"):
        monkeypatch.setattr(main, name, calculation)
    return calls


def _assert_no_secret(response: Response, *additional: str) -> None:
    public = response.text + repr(dict(response.headers))
    for value in (TOKEN, *additional):
        if value:
            assert value not in public


def _assert_unauthorized(response: Response, *tokens: str) -> None:
    assert response.status_code == 401, (response.status_code, response.text[:300])
    assert response.headers.get("www-authenticate", "").split(" ", 1)[0].lower() == "bearer"
    if response.request.method != "HEAD":
        assert response.json()["detail"]["code"] == "authentication_required"
    _assert_no_secret(response, *tokens)


def _dated_input() -> object:
    return json.loads((FIXTURES / "alpine_dated.json").read_text())


def _create(client: TestClient, token: str = TOKEN, *, key: str | None = None) -> Response:
    return client.post("/cases", headers={**auth(token), "Idempotency-Key": key or str(uuid4())},
                       json={"input": _dated_input(), "rationale": "Authenticated synthetic case"})


OTHER_EC_KEY = ec.generate_private_key(ec.SECP256R1())
RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _hs256_with_public_key() -> str:
    """Algorithm confusion: an HS256 token keyed with the published public JWK text (built by hand;
    PyJWT itself refuses to sign with an asymmetric-looking HMAC key)."""
    import hashlib
    import hmac

    encode = jwt.utils.base64url_encode
    header = encode(json.dumps({"alg": "HS256", "kid": KEY_ID}).encode())
    claims = json.loads(jwt.utils.base64url_decode(mint().split(".")[1]))
    body = encode(json.dumps(claims).encode())
    signature = hmac.new(json.dumps(public_jwk()).encode(), header + b"." + body, hashlib.sha256).digest()
    return (header + b"." + body + b"." + encode(signature)).decode()


def _alg_none() -> str:
    header = jwt.utils.base64url_encode(json.dumps({"alg": "none", "kid": KEY_ID}).encode()).decode()
    body = jwt.utils.base64url_encode(json.dumps({"sub": USER_A, "aud": "authenticated", "role": "authenticated",
                                                  "iss": ISSUER, "exp": 4102444800, "iat": 1}).encode()).decode()
    return f"{header}.{body}."


INVALID_TOKENS = {
    "expired": lambda: mint(lifetime=-120),
    "issued-in-future-window-only": lambda: mint(iat=4102444800, exp=4102448400),
    "wrong-audience": lambda: mint(aud="service_role"),
    "wrong-issuer": lambda: mint(iss="https://attacker.example/auth/v1"),
    "wrong-role": lambda: mint(role="service_role"),
    "anon-role": lambda: mint(role="anon"),
    "anonymous-user": lambda: mint(is_anonymous=True),
    "missing-sub": lambda: mint(sub=UNSET),
    "missing-exp": lambda: mint(exp=UNSET),
    "missing-iat": lambda: mint(iat=UNSET),
    "missing-aud": lambda: mint(aud=UNSET),
    "missing-role": lambda: mint(role=UNSET),
    "non-uuid-sub": lambda: mint("not-a-uuid"),
    "uppercase-sub": lambda: mint(USER_A.upper()),
    "unknown-kid": lambda: mint(kid="unknown-key"),
    "other-key-same-kid": lambda: mint(private_key=OTHER_EC_KEY),
    "rsa-key-claiming-ec-kid": lambda: jwt.encode({"sub": USER_A}, RSA_KEY, algorithm="RS256", headers={"kid": KEY_ID}),
    "hs256-public-key": _hs256_with_public_key,
    "alg-none": _alg_none,
    "tampered-payload": lambda: (lambda t: t.split(".")[0] + "." + mint(USER_B).split(".")[1] + "." + t.split(".")[2])(mint()),
}


@pytest.mark.parametrize("method,path", PROTECTED_ROUTES)
@pytest.mark.parametrize("credential", ("missing", "invalid", "duplicate"))
def test_every_financial_storage_and_documentation_route_requires_one_session(
    client: TestClient, sensitive_calls: list[str], method: str, path: str, credential: str
) -> None:
    headers = []
    if credential == "invalid":
        headers = [("Authorization", "Bearer " + mint(lifetime=-120))]
    elif credential == "duplicate":
        headers = [("Authorization", "Bearer " + TOKEN), ("authorization", "Bearer " + TOKEN)]
    response = client.request(method, path, headers=headers, json={} if method == "POST" else None)
    assert sensitive_calls == []
    _assert_unauthorized(response)


@pytest.mark.parametrize("kind", sorted(INVALID_TOKENS))
def test_invalid_access_tokens_are_rejected_before_storage(
    client: TestClient, sensitive_calls: list[str], kind: str
) -> None:
    token = INVALID_TOKENS[kind]()
    response = client.get("/cases", headers=auth(token))
    assert sensitive_calls == []
    _assert_unauthorized(response, token)


@pytest.mark.parametrize(
    "authorization",
    (
        b"",
        b"Bearer",
        b"Bearer ",
        b"Basic " + TOKEN.encode(),
        b"Bearer " + TOKEN.encode() + b" extra",
        b"Bearer " + TOKEN.encode() + b", Bearer " + TOKEN.encode(),
        b"Bearer " + b"x" * 8193,
        b"Bearer \xff",
        b"Bearer " + TOKEN.encode() + b"\x00",
        b"Bearer " + TOKEN.encode() + b"\r\n",
        b"Bearer not.a.jwt",
    ),
    ids=("empty", "scheme-only", "empty-token", "basic", "extra", "combined", "oversized", "non-ascii", "nul",
         "newline", "garbage"),
)
def test_malformed_bearer_headers_fail_before_storage(
    client: TestClient, sensitive_calls: list[str], authorization: bytes
) -> None:
    response = client.get("/cases", headers=[(b"authorization", authorization)])
    assert sensitive_calls == []
    _assert_unauthorized(response)


@pytest.mark.parametrize("first_valid", (False, True))
def test_duplicate_valid_and_invalid_headers_never_select_one_credential(
    client: TestClient, sensitive_calls: list[str], first_valid: bool
) -> None:
    bad = mint(lifetime=-120)
    values = (TOKEN, bad) if first_valid else (bad, TOKEN)
    response = client.get("/cases", headers=[("Authorization", "Bearer " + value) for value in values])
    assert sensitive_calls == []
    _assert_unauthorized(response)


@pytest.mark.parametrize("endpoint,fixture", (("/commercial/assessment", "alpine_dated.json"), ("/commercial/decision", "alpine.json")))
def test_unauthorized_valid_financial_inputs_never_reach_arithmetic(
    client: TestClient, sensitive_calls: list[str], endpoint: str, fixture: str
) -> None:
    response = client.post(endpoint, content=(FIXTURES / fixture).read_bytes(), headers={"Content-Type": "application/json"})
    assert sensitive_calls == []
    _assert_unauthorized(response)


def test_unauthorized_body_is_not_read_or_parsed(
    client: TestClient, sensitive_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    body_reads: list[str] = []

    def body() -> Iterator[bytes]:
        body_reads.append("read")
        yield b"{" + b" " * 1_000_001

    def parse(*args: object, **kwargs: object) -> Never:
        body_reads.append("parsed")
        raise AssertionError("Unauthenticated request JSON was parsed")

    monkeypatch.setattr(main, "parse_structured", parse)
    monkeypatch.setattr(json_transport, "parse_structured", parse)
    response = client.post("/commercial/assessment", content=body())
    assert body_reads == []
    assert sensitive_calls == []
    _assert_unauthorized(response)


@pytest.mark.parametrize(
    "value",
    ("", " ", "lggpedznhpogczgrognz.supabase.co", "http://project.supabase.co", "https://user:pw@project.supabase.co",
     "https://project.supabase.co/auth/v1", "https://project.supabase.co?x=1", "ftp://project.supabase.co"),
    ids=("unset", "blank", "no-scheme", "plain-http-remote", "credentials", "path", "query", "scheme"),
)
def test_unconfigured_or_invalid_project_url_fails_closed_with_named_error(
    client: TestClient, sensitive_calls: list[str], monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    if value:
        monkeypatch.setenv("SPREADLINE_SUPABASE_URL", value)
    else:
        monkeypatch.delenv("SPREADLINE_SUPABASE_URL")
    response = client.get("/cases", headers=auth())
    assert sensitive_calls == []
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "authentication_not_configured"
    assert "SPREADLINE_SUPABASE_URL" in response.text
    _assert_no_secret(response)


@pytest.mark.parametrize("jwks", ("not json", json.dumps({"keys": []}), json.dumps({"keys": [{"kty": "oct", "k": "AAAA"}]})))
def test_unusable_signing_keys_fail_closed(
    client: TestClient, sensitive_calls: list[str], monkeypatch: pytest.MonkeyPatch, jwks: str
) -> None:
    monkeypatch.setattr("app.authentication.JWKS_FIRST_LOAD_WAIT_SECONDS", 0.01)
    monkeypatch.setenv("SPREADLINE_AUTH_JWKS", jwks)
    response = client.get("/cases", headers=auth())
    assert sensitive_calls == []
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "authentication_unavailable"


def test_health_and_static_shell_are_public_even_when_authentication_is_unconfigured(
    client: TestClient, sensitive_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPREADLINE_SUPABASE_URL")
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert sensitive_calls == []


@pytest.mark.parametrize("path", ("/healthz", "/health/cases", "/health/../cases", "/me/"))
def test_public_health_exception_does_not_cover_other_paths(
    client: TestClient, sensitive_calls: list[str], path: str
) -> None:
    response = client.get(path)
    assert sensitive_calls == []
    _assert_unauthorized(response)


@pytest.mark.parametrize("scheme", ("Bearer", "bearer", "BEARER"))
def test_valid_session_unlocks_financial_routes_documentation_and_me(client: TestClient, scheme: str) -> None:
    headers = {"Authorization": scheme + " " + TOKEN}
    response = client.post("/commercial/assessment", headers=headers, json=_dated_input())
    assert response.status_code == 200, response.text
    assert response.json()["schema_version"] == "commercial-assessment-v2"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    for path in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
        documented = client.get(path, headers=headers)
        assert documented.status_code == 200, documented.text
        _assert_no_secret(documented)
    me = client.get("/me", headers=headers)
    assert me.status_code == 200 and me.json() == {"user_id": USER_A}
    _assert_no_secret(response)


def test_tokens_within_clock_leeway_and_rsa_keys_are_accepted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert client.get("/me", headers=auth(mint(lifetime=-10))).status_code == 200
    rsa_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(RSA_KEY.public_key()))
    rsa_jwk.update(kid="rsa-key", alg="RS256", use="sig")
    monkeypatch.setenv("SPREADLINE_AUTH_JWKS", json.dumps({"keys": [public_jwk(), rsa_jwk]}))
    token = mint(USER_B, private_key=RSA_KEY, kid="rsa-key", algorithm="RS256")
    me = client.get("/me", headers=auth(token))
    assert me.status_code == 200 and me.json() == {"user_id": USER_B}


def test_signing_key_rotation_accepts_new_key_and_drops_revoked_key(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    rotated = ec.generate_private_key(ec.SECP256R1())
    both = json.dumps({"keys": [public_jwk(), public_jwk(rotated, "rotated")]})
    monkeypatch.setenv("SPREADLINE_AUTH_JWKS", both)
    new_token = mint(private_key=rotated, kid="rotated")
    assert client.get("/me", headers=auth(new_token)).status_code == 200
    assert client.get("/me", headers=auth(TOKEN)).status_code == 200
    monkeypatch.setenv("SPREADLINE_AUTH_JWKS", json.dumps({"keys": [public_jwk(rotated, "rotated")]}))
    assert client.get("/me", headers=auth(new_token)).status_code == 200
    _assert_unauthorized(client.get("/me", headers=auth(TOKEN)))
    monkeypatch.setenv("SPREADLINE_AUTH_JWKS", JWKS)


@pytest.mark.parametrize("origin", ALLOWED_ORIGINS)
def test_allowed_preflight_is_public(
    client: TestClient, sensitive_calls: list[str], monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    monkeypatch.delenv("SPREADLINE_SUPABASE_URL")
    response = client.options("/cases", headers={
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type,idempotency-key,if-match",
    })
    assert response.status_code in (200, 204), response.text
    assert response.headers.get("access-control-allow-origin") == origin
    assert "authorization" in response.headers.get("access-control-allow-headers", "").lower()
    assert response.headers.get("access-control-allow-credentials") != "true"
    assert sensitive_calls == []


@pytest.mark.parametrize("origin", ("https://untrusted.example", "null", "http://localhost:5173.untrusted.example"))
def test_untrusted_preflight_has_no_cross_origin_permission(
    client: TestClient, sensitive_calls: list[str], origin: str
) -> None:
    response = client.options("/cases", headers={
        "Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization",
    })
    assert response.status_code in (400, 403)
    assert "access-control-allow-origin" not in response.headers
    assert sensitive_calls == []


@pytest.mark.parametrize("origin", (*ALLOWED_ORIGINS, "https://untrusted.example"))
def test_authentication_failures_keep_only_explicit_cors_permissions(
    client: TestClient, sensitive_calls: list[str], origin: str
) -> None:
    response = client.get("/cases", headers={"Origin": origin})
    assert sensitive_calls == []
    _assert_unauthorized(response)
    if origin in ALLOWED_ORIGINS:
        assert response.headers.get("access-control-allow-origin") == origin
        assert "origin" in response.headers.get("vary", "").lower()
    else:
        assert "access-control-allow-origin" not in response.headers
    assert response.headers.get("access-control-allow-credentials") != "true"


@pytest.mark.parametrize("spoofed_field", ("actor", "owner", "owner_id", "user_id", "operator_id", "database"))
def test_case_create_rejects_caller_supplied_authority(
    client: TestClient, database_url: str, owner_database_url: str, spoofed_field: str
) -> None:
    response = client.post("/cases", headers={**auth(), "Idempotency-Key": str(uuid4())}, json={
        "input": _dated_input(), "rationale": "Refused authority override", spoofed_field: USER_B,
    })
    assert response.status_code == 422, response.text
    with psycopg.connect(owner_database_url) as connection:
        assert connection.execute("SELECT count(*) FROM spreadline.events").fetchone()[0] == 0


def test_new_events_and_comparisons_record_the_account_and_never_store_the_token(
    client: TestClient, database_url: str, owner_database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    forged = {"X-Actor": "forged-actor", "X-Operator-ID": "forged-operator", "X-User-ID": USER_B}
    created = client.post("/cases", headers={**auth(), "Idempotency-Key": str(uuid4()), **forged},
                          json={"input": _dated_input(), "rationale": "Authenticated synthetic case"})
    assert created.status_code == 201, created.text
    first = created.json()
    assert first["event"]["actor"] == USER_A
    edited = client.post(f"/cases/{first['case_id']}/revisions", headers={**auth(), **forged,
        "Idempotency-Key": str(uuid4()), "If-Match": created.headers["etag"]},
        json={"field_path": "/proposed_loan/annual_rate", "new_value": "0.125", "rationale": "Authenticated rate review"})
    assert edited.status_code == 201, edited.text
    current = edited.json()
    assert current["event"]["actor"] == USER_A
    path = f"/cases/{first['case_id']}/revisions/2"
    command = {"schema_version": "commercial-scenario-preview-v2", "baseline_run_id": current["run_id"],
        "scenarios": [{"scenario_key": "zero", "name": "Zero shock", "rationale": "Authenticated review",
            "assumptions": {"revenue_change": "0", "cogs_change": "0", "operating_expense_change": "0", "proposed_rate_change_bps": "0"}}]}
    previewed = client.post(path + "/scenarios/preview", headers=auth(), json=command)
    assert previewed.status_code == 200, previewed.text
    retained = client.post(path + "/scenario-comparisons", headers={**auth(), **forged,
        "Idempotency-Key": str(uuid4())}, json={**command,
        "schema_version": "commercial-scenario-comparison-create-v2",
        "expected_preview_fingerprint": previewed.json()["fingerprint"]["value"]})
    assert retained.status_code == 201, retained.text
    assert retained.json()["actor"] == USER_A
    for response in (created, edited, previewed, retained):
        _assert_no_secret(response)
        for value in ("forged-actor", "forged-operator", USER_B):
            assert value not in response.text
    with psycopg.connect(owner_database_url) as connection:
        owners = {row[0] for row in connection.execute(
            "SELECT owner_id::text FROM spreadline.cases UNION SELECT owner_id::text FROM spreadline.scenario_comparisons")}
        assert owners == {USER_A}
        for table in ("cases", "revisions", "runs", "events", "successful_operations",
                      "scenario_comparisons", "scenario_comparison_operations"):
            dump = "\n".join(str(row) for row in connection.execute(f"SELECT * FROM spreadline.{table}"))
            for value in (TOKEN, "forged-actor", "forged-operator", USER_B):
                assert value not in dump, table
    assert TOKEN not in caplog.text


def test_new_session_for_the_same_account_replays_original_receipt_bytes(
    client: TestClient, database_url: str
) -> None:
    key = str(uuid4())
    created = _create(client, key=key)
    assert created.status_code == 201, created.text
    later_session = mint(USER_A)
    assert later_session != TOKEN
    recovered = _create(client, later_session, key=key)
    assert recovered.status_code == 201, recovered.text
    assert recovered.headers.get("idempotency-replayed") == "true"
    assert recovered.content == created.content
    assert recovered.headers["etag"] == created.headers["etag"]
    original = client.get(f"/cases/{created.json()['case_id']}/revisions/1", headers=auth(later_session))
    assert original.status_code == 200 and original.content == created.content


def test_sessions_of_other_accounts_cannot_see_or_replay_a_case(client: TestClient, database_url: str) -> None:
    key = str(uuid4())
    created = _create(client, key=key)
    assert created.status_code == 201, created.text
    case_id = created.json()["case_id"]
    other = mint(USER_B)
    absent = str(uuid4())
    for path in (f"/cases/{case_id}", f"/cases/{case_id}/revisions", f"/cases/{case_id}/revisions/1"):
        hidden = client.get(path, headers=auth(other))
        missing = client.get(path.replace(case_id, absent), headers=auth(other))
        assert hidden.status_code == 404, (path, hidden.text)
        # Another account's case is indistinguishable from one that does not exist.
        assert hidden.content == missing.content
    assert client.get("/cases", headers=auth(other)).json()["items"] == []
    own = _create(client, other, key=key)
    assert own.status_code == 201 and own.headers.get("idempotency-replayed") == "false"
    assert own.json()["case_id"] != case_id and own.json()["event"]["actor"] == USER_B


def test_storage_is_unavailable_until_configured(client: TestClient) -> None:
    response = client.get("/cases", headers=auth())
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "storage_not_configured"
    assert "SPREADLINE_DATABASE_URL" in response.text


def test_signing_keys_are_fetched_from_the_project_jwks_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an inline key set, keys load in the background from <project>/auth/v1/.well-known/jwks.json."""
    from app import authentication

    fetched: list[str] = []

    class Reply:
        def __enter__(self) -> "Reply":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, limit: int) -> bytes:
            return JWKS.encode()

    def urlopen(url: str, timeout: float) -> Reply:
        fetched.append(url)
        return Reply()

    monkeypatch.setattr(authentication.urllib.request, "urlopen", urlopen)
    monkeypatch.delenv("SPREADLINE_AUTH_JWKS")
    monkeypatch.setenv("SPREADLINE_SUPABASE_URL", SUPABASE_URL.replace("54321", "54399"))
    issuer = SUPABASE_URL.replace("54321", "54399") + "/auth/v1"
    with TestClient(main.app) as client:
        client.headers.pop("authorization", None)
        response = client.get("/me", headers=auth(mint(iss=issuer)))
    assert response.status_code == 200, response.text
    assert fetched and fetched[0] == issuer + "/.well-known/jwks.json"
    assert PRIVATE_KEY is not None
