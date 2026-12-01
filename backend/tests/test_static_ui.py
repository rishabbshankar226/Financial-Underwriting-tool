"""Same-origin static UI serving preserves API Bearer authentication boundaries."""

from __future__ import annotations

from pathlib import Path

import app.main as main
import pytest
from fastapi.testclient import TestClient

TOKEN = "synthetic-static-ui-secret-" + "a" * 48
OPERATOR = "static-ui-operator"


def test_unconfigured_static_dir_does_not_expose_root_publicly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SPREADLINE_STATIC_DIR", raising=False)
    monkeypatch.setenv("SPREADLINE_API_TOKEN", TOKEN)
    monkeypatch.setenv("SPREADLINE_OPERATOR_ID", OPERATOR)
    with TestClient(main.app, raise_server_exceptions=False) as client:
        response = client.get("/")
        assert response.status_code == 401


def test_configured_static_dir_serves_shell_and_assets_without_weakening_api_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>Spreadline</title>", encoding="utf-8")
    (assets / "index-abc123.js").write_text("console.log('spreadline');", encoding="utf-8")
    (assets / "index-abc123.css").write_text("body { margin: 0; }", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("must-not-escape", encoding="utf-8")

    monkeypatch.setenv("SPREADLINE_STATIC_DIR", str(dist))
    monkeypatch.setenv("SPREADLINE_API_TOKEN", TOKEN)
    monkeypatch.setenv("SPREADLINE_OPERATOR_ID", OPERATOR)

    with TestClient(main.app, raise_server_exceptions=False) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "Spreadline" in index.text
        assert index.headers.get("cache-control") == "no-store"
        assert index.headers.get("x-content-type-options") == "nosniff"

        head_index = client.head("/")
        assert head_index.status_code == 200

        js = client.get("/assets/index-abc123.js")
        assert js.status_code == 200
        assert "application/javascript" in js.headers.get("content-type", "")
        assert js.headers.get("x-content-type-options") == "nosniff"

        css = client.get("/assets/index-abc123.css")
        assert css.status_code == 200
        assert "text/css" in css.headers.get("content-type", "")

        # Traversal, missing assets, and API routes remain protected.
        for blocked in (
            "/assets/../index.html",
            "/assets/../../secret.txt",
            "/assets/%2e%2e/index.html",
            "/assets/../cases",
            "/assets/missing.js",
            "/cases",
            "/openapi.json",
            "/docs",
        ):
            res = client.get(blocked)
            assert res.status_code == 401, (blocked, res.status_code, res.text)
            assert "must-not-escape" not in res.text

        # Static shell does not allow POST.
        assert client.post("/").status_code == 401


def test_cors_origins_env_accepts_only_explicit_https_or_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "SPREADLINE_CORS_ORIGINS",
        "https://spreadline-beta.onrender.com/, http://insecure.example, https://user:pw@bad.example, *, http://127.0.0.1:4173",
    )
    assert main._cors_origins() == [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://spreadline-beta.onrender.com",
        "http://127.0.0.1:4173",
    ]
