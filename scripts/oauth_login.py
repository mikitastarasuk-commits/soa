#!/usr/bin/env python3
"""Sign in to Keycloak with the OAuth 2.0 Authorization Code grant and PKCE, headless.

The script plays the browser of the public client ``calorietrack-web``:

1. builds ``code_verifier``/``code_challenge`` (S256), ``state`` and ``nonce``;
2. opens the authorization endpoint and submits the Keycloak login form; with
   ``--idp partner-sso`` Keycloak first redirects to the external identity
   provider (realm ``partner``) and brokers its login;
3. catches the redirect to ``redirect_uri`` with ``code`` and checks ``state``;
4. exchanges the code and the verifier for tokens at the token endpoint.

Usage::

    uv run python scripts/oauth_login.py alice alice
    uv run python scripts/oauth_login.py alice alice --scope "openid diary:write goals:write"
    uv run python scripts/oauth_login.py bob bob --idp partner-sso --show claims
"""

import argparse
import base64
import hashlib
import html
import json
import re
import secrets
import sys
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import httpx

KEYCLOAK = "http://localhost:8180"
REALM = "calorietrack"
CLIENT_ID = "calorietrack-web"
REDIRECT_URI = "http://localhost:8088/callback"
LOGIN_FORM = re.compile(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', re.IGNORECASE)
ANY_FORM = re.compile(r'<form[^>]*action="([^"]+)"', re.IGNORECASE)
ERROR = re.compile(r'id="input-error[^"]*"[^>]*>\s*([^<]+)', re.IGNORECASE)
MAX_HOPS = 20


class CookieJar:
    """Keycloak sets ``Secure`` cookies; browsers send them to http://localhost, the
    standard library jar does not, so the script keeps them itself, scoped by path."""

    def __init__(self) -> None:
        self._cookies: dict[tuple[str, str], str] = {}

    def store(self, response: httpx.Response) -> None:
        for header in response.headers.get_list("set-cookie"):
            pair, *attrs = header.split(";")
            name, _, value = pair.strip().partition("=")
            path = next(
                (a.split("=", 1)[1] for a in attrs if a.strip().lower().startswith("path=")), "/"
            )
            expired = any(a.strip().lower() in {"max-age=0", "max-age=-1"} for a in attrs)
            if expired:
                self._cookies.pop((path.strip(), name), None)
            else:
                self._cookies[path.strip(), name] = value

    def header(self, url: str) -> dict[str, str]:
        path = urlparse(url).path
        pairs = [f"{n}={v}" for (p, n), v in self._cookies.items() if path.startswith(p)]
        return {"Cookie": "; ".join(pairs)} if pairs else {}


class Browser:
    def __init__(self, http: httpx.Client) -> None:
        self._http = http
        self._jar = CookieJar()

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        self._http.cookies.clear()
        response = self._http.request(method, url, headers=self._jar.header(url), **kwargs)
        self._jar.store(response)
        return response


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def decode_part(part: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def authorize_url(scope: str, challenge: str, state: str, nonce: str, idp: str | None) -> str:
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": scope,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if idp:
        params["kc_idp_hint"] = idp
    return f"{KEYCLOAK}/realms/{REALM}/protocol/openid-connect/auth?{urlencode(params)}"


def obtain_code(http: Browser, url: str, username: str, password: str, log: list[str]) -> str:
    response = http.request("GET", url)
    for _ in range(MAX_HOPS):
        location = response.headers.get("location")
        if response.is_redirect and location:
            target = urljoin(str(response.url), location)
            log.append(f"302 -> {target.split('?')[0]}")
            if target.startswith(REDIRECT_URI):
                return target
            response = http.request("GET", target)
            continue
        page = response.text
        form = LOGIN_FORM.search(page) or ANY_FORM.search(page)
        if form is None:
            error = ERROR.search(page)
            reason = error.group(1).strip() if error else f"HTTP {response.status_code}"
            raise SystemExit(f"login failed at {response.url}: {reason}")
        action = html.unescape(form.group(1))
        log.append(f"form on {urlparse(str(response.url)).path} -> POST credentials")
        response = http.request("POST", action, data={"username": username, "password": password})
    raise SystemExit("too many redirects")


def main() -> None:
    parser = argparse.ArgumentParser(description="OAuth 2.0 Authorization Code + PKCE login")
    parser.add_argument("username")
    parser.add_argument("password")
    parser.add_argument("--scope", default="openid")
    parser.add_argument("--idp", help="Keycloak identity provider alias, e.g. partner-sso")
    parser.add_argument("--show", choices=["token", "claims", "flow"], default="token")
    args = parser.parse_args()

    verifier = b64url(secrets.token_bytes(32))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    state, nonce = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
    log: list[str] = [f"GET /auth (code_challenge={challenge[:12]}..., S256)"]

    with httpx.Client(timeout=10) as http:
        url = authorize_url(args.scope, challenge, state, nonce, args.idp)
        callback = obtain_code(Browser(http), url, args.username, args.password, log)
        query = parse_qs(urlparse(callback).query)
        if query.get("state") != [state]:
            raise SystemExit("state mismatch: possible CSRF on the redirect")
        if "error" in query:
            raise SystemExit(f"authorization error: {query['error']}")
        code = query["code"][0]
        log.append(f"code={code[:12]}... state ok")
        resp = http.post(
            f"{KEYCLOAK}/realms/{REALM}/protocol/openid-connect/token",
            data={
                "grant_type": "authorization_code",
                "client_id": CLIENT_ID,
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
            },
        )
    if resp.status_code != httpx.codes.OK:
        raise SystemExit(f"token exchange failed: {resp.text}")
    tokens = resp.json()
    log.append(f"POST /token (code + code_verifier) -> {tokens['token_type']} token")

    if args.show == "token":
        sys.stdout.write(tokens["access_token"] + "\n")
        return
    claims = decode_part(tokens["access_token"].split(".")[1])
    if args.show == "flow":
        sys.stdout.write("\n".join(log) + "\n")
    keep = ("iss", "aud", "sub", "azp", "preferred_username", "scope", "realm_access", "exp")
    shown = {key: claims[key] for key in keep if key in claims}
    if "identity_provider" in claims:
        shown["identity_provider"] = claims["identity_provider"]
    sys.stdout.write(json.dumps(shown, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
