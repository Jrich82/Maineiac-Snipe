"""
api/security.py — Request gate for the local API

Three checks, applied to every request before any route runs:

  1. Host allow-list. Defeats DNS rebinding: a page at attacker.example whose
     A record flips to 127.0.0.1 arrives with Host: attacker.example:8000 and
     is refused with 421.
  2. JSON-only mutations. POST/PUT/PATCH must carry Content-Type
     application/json. A plain HTML <form> post (which browsers send
     cross-origin without a CORS preflight) is refused with 415 before the
     handler executes.
  3. Bearer token on every mutating request (POST/PUT/PATCH/DELETE). GETs stay
     open on loopback so the dashboard's polling works; the Vite dev proxy
     injects the token for mutations (see dashboard/vite.config.js).

The token comes from API_TOKEN in .env, or is generated once into
data/api_token (mode 0600). It is never logged.
"""

from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bot import config as cfg
from bot.database import DB_DIR

TOKEN_FILE = Path(DB_DIR) / "api_token"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
NEEDS_JSON = {"POST", "PUT", "PATCH"}


def resolve_api_token() -> tuple[str, str]:
    """Return (token, source). source is 'env', 'file', or 'generated'."""
    if cfg.API_TOKEN:
        return cfg.API_TOKEN, "env"
    try:
        existing = TOKEN_FILE.read_text().strip()
        if existing:
            return existing, "file"
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(32)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token + "\n")
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    return token, "generated"


def host_name(host_header: str) -> str:
    """Strip the port from a Host header, handling bracketed IPv6."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end > 0 else h
    if h.count(":") == 1:
        return h.rsplit(":", 1)[0]
    return h


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() != "bearer ":
        return ""
    return auth[7:].strip()


def install_security(app: FastAPI, token: str | None = None) -> str:
    """Attach the gate middleware. Returns the token in use (for the caller to
    report *where* it came from, never its value)."""
    if token is None:
        token, source = resolve_api_token()
    else:
        source = "explicit"
    app.state.api_token = token
    app.state.api_token_source = source
    app.state.allowed_hosts = set(cfg.API_ALLOWED_HOSTS)

    @app.middleware("http")
    async def security_gate(request: Request, call_next):
        if host_name(request.headers.get("host", "")) not in request.app.state.allowed_hosts:
            return JSONResponse({"detail": "misdirected request: Host not allowed"}, status_code=421)

        method = request.method.upper()
        if method == "OPTIONS":  # CORS preflight; CORSMiddleware answers it
            return await call_next(request)

        if method in NEEDS_JSON:
            ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return JSONResponse(
                    {"detail": "mutating requests must be application/json"}, status_code=415
                )

        if method in MUTATING:
            supplied = _bearer(request)
            expected = request.app.state.api_token
            if not supplied or not hmac.compare_digest(supplied, expected):
                return JSONResponse(
                    {"detail": "missing or invalid API token (Authorization: Bearer ...)"},
                    status_code=401,
                )

        return await call_next(request)

    return token
