"""Sign-in for claude.ai custom connectors (OAuth 2.1 with PKCE), so a person can add Watchtower on the web
and Claude acts as them. The desktop app and terminal don't need this: they use the laptop's token.

Flow: claude.ai finds /.well-known/*, registers itself (/oauth/register), sends the person to /oauth/authorize
(they sign in to Watchtower and click Allow), then swaps the one-time code for tokens at /oauth/token.
Access tokens last 1 hour, refresh tokens 30 days (each refresh gives a new pair; the old one stops working).
"""
import base64
import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import auth, services as S
from app.db import utcnow
from app.models import ApiToken, OAuthClient, OAuthCode
from app.runner_api import get_db
from app.ui import base_url, page

router = APIRouter()
ACCESS_TTL, REFRESH_TTL, CODE_TTL = timedelta(hours=1), timedelta(days=30), timedelta(minutes=5)
MAX_CLIENTS = 200


def _err(error: str, desc: str = "", status: int = 400):
    return JSONResponse({"error": error, "error_description": desc}, status_code=status)


def ok_redirect_uri(uri: str) -> bool:
    u = urlparse(uri)
    if u.fragment or not u.netloc:
        return False
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1"))


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def resource_metadata(request: Request):
    base = base_url(request)
    return {"resource": f"{base}/mcp", "authorization_servers": [base], "bearer_methods_supported": ["header"]}


@router.get("/.well-known/oauth-authorization-server")
def server_metadata(request: Request):
    base = base_url(request)
    return {"issuer": base, "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token", "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"]}


@router.post("/oauth/register")
async def register(request: Request, db: Session = Depends(get_db)):
    try:
        body = await request.json()
    except Exception:
        return _err("invalid_client_metadata", "JSON body expected")
    uris = body.get("redirect_uris") if isinstance(body, dict) else None
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and ok_redirect_uri(u) for u in uris):
        return _err("invalid_redirect_uri", "redirect_uris must be https (or http on localhost)")
    if db.scalar(select(func.count()).select_from(OAuthClient)) >= MAX_CLIENTS:
        return _err("invalid_client_metadata", "too many registered clients")
    c = OAuthClient(client_id=secrets.token_urlsafe(16), name=str(body.get("client_name") or "Claude")[:200],
                    redirect_uris=uris[:10])
    db.add(c)
    db.commit()
    return JSONResponse({"client_id": c.client_id, "client_name": c.name, "redirect_uris": c.redirect_uris,
                         "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
                         "response_types": ["code"]}, status_code=201)


def _check_request(db, client_id, redirect_uri, response_type, code_challenge, code_challenge_method) -> OAuthClient:
    """Errors here are shown on the page, never redirected: the redirect address itself isn't trusted yet."""
    c = db.get(OAuthClient, client_id or "")
    if not c or redirect_uri not in c.redirect_uris:
        raise HTTPException(400, "Unknown app or redirect address")
    if response_type != "code" or code_challenge_method != "S256" or not (43 <= len(code_challenge or "") <= 128):
        raise HTTPException(400, "Sign-in request must use code + PKCE (S256)")
    return c


@router.get("/oauth/authorize", response_class=HTMLResponse)
def authorize_page(request: Request, client_id: str = "", redirect_uri: str = "", response_type: str = "",
                   code_challenge: str = "", code_challenge_method: str = "", state: str = "",
                   db: Session = Depends(get_db)):
    c = _check_request(db, client_id, redirect_uri, response_type, code_challenge, code_challenge_method)
    try:
        user = auth.current_user(request, db)
    except HTTPException:
        return RedirectResponse("/login?" + urlencode({"next": str(request.url.path) + "?" + str(request.url.query)}),
                                status_code=303)
    return page(request, "oauth_consent.html", user=user, client=c, host=urlparse(redirect_uri).hostname,
                f=dict(client_id=client_id, redirect_uri=redirect_uri, code_challenge=code_challenge, state=state))


@router.post("/oauth/authorize")
def authorize(request: Request, client_id: str = Form(""), redirect_uri: str = Form(""), code_challenge: str = Form(""),
              state: str = Form(""), decision: str = Form(""), db: Session = Depends(get_db)):
    user = auth.current_user(request, db)
    _check_request(db, client_id, redirect_uri, "code", code_challenge, "S256")
    sep = "&" if "?" in redirect_uri else "?"
    if decision != "allow":
        return RedirectResponse(redirect_uri + sep + urlencode({"error": "access_denied", "state": state}),
                                status_code=303)
    code = secrets.token_urlsafe(32)
    db.add(OAuthCode(code_hash=S.hash_secret(code), client_id=client_id, user_id=user.id, redirect_uri=redirect_uri,
                     code_challenge=code_challenge, expires_at=utcnow() + CODE_TTL))
    db.commit()
    return RedirectResponse(redirect_uri + sep + urlencode({"code": code, "state": state}), status_code=303)


def _issue(db: Session, user_id: int, client_id: str, name: str) -> dict:
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    db.add_all([ApiToken(user_id=user_id, token_hash=S.hash_secret(access), kind="access", name=name,
                         client_id=client_id, expires_at=utcnow() + ACCESS_TTL),
                ApiToken(user_id=user_id, token_hash=S.hash_secret(refresh), kind="refresh", name=name,
                         client_id=client_id, expires_at=utcnow() + REFRESH_TTL)])
    db.commit()
    return {"access_token": access, "token_type": "Bearer", "expires_in": int(ACCESS_TTL.total_seconds()),
            "refresh_token": refresh}


def pkce_ok(verifier: str, challenge: str) -> bool:
    digest = hashlib.sha256(verifier.encode()).digest()
    return secrets.compare_digest(base64.urlsafe_b64encode(digest).rstrip(b"=").decode(), challenge)


@router.post("/oauth/token")
async def token(request: Request, db: Session = Depends(get_db)):
    f = await request.form()
    grant, client_id = f.get("grant_type"), f.get("client_id", "")
    client = db.get(OAuthClient, client_id)
    if not client:
        return _err("invalid_client", "unknown client", 401)
    if grant == "authorization_code":
        code = db.get(OAuthCode, S.hash_secret(f.get("code", "")))
        if (not code or code.used_at or code.expires_at < utcnow() or code.client_id != client_id
                or code.redirect_uri != f.get("redirect_uri") or not pkce_ok(f.get("code_verifier", ""),
                                                                              code.code_challenge)):
            return _err("invalid_grant", "code is invalid, used, expired or does not match")
        code.used_at = utcnow()
        db.commit()
        user = db.get(auth.User, code.user_id)
        if not user or not user.active:
            return _err("invalid_grant", "user is turned off")
        return _issue(db, user.id, client_id, f"Claude on the web ({client.name})")
    if grant == "refresh_token":
        t = db.scalar(select(ApiToken).where(ApiToken.token_hash == S.hash_secret(f.get("refresh_token", "")),
                                             ApiToken.kind == "refresh"))
        if not t or t.revoked_at or t.expires_at < utcnow() or t.client_id != client_id:
            return _err("invalid_grant", "refresh token is invalid or expired")
        user = db.get(auth.User, t.user_id)
        if not user or not user.active:
            return _err("invalid_grant", "user is turned off")
        t.revoked_at = utcnow()  # rotation: each refresh token works once
        return _issue(db, t.user_id, client_id, t.name)
    return _err("unsupported_grant_type")
