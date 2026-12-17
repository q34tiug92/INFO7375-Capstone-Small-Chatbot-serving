"""Verify access tokens against one configured issuer and its trusted signing keys."""
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic

import httpx
import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool

ISSUER = "https://auth.localhost/info7375"
WEB_CLIENT = "local-web"
MACHINE_CLIENTS = frozenset({"local-machine", "local-machine-2", "local-machine-3", "local-machine-4"})
SUBJECT = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
bearer = HTTPBearer(bearerFormat="JWT", auto_error=False)


@dataclass(frozen=True)
class Principal:
    owner: str
    client_id: str
    scopes: frozenset[str]


def unauthorized():
    return HTTPException(401, "Invalid or missing access token", headers={"WWW-Authenticate": "Bearer"})


def _public_keys(document):
    keys = {}
    entries = document["keys"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("Expected a nonempty JWKS")
    for jwk in entries:
        kid = jwk["kid"]
        if (not isinstance(kid, str) or not kid or kid in keys or jwk["kty"] != "RSA"
                or jwk.get("use") != "sig" or jwk.get("alg") != "RS256" or "d" in jwk):
            raise ValueError("Expected unique public RS256 signing keys")
        key = jwt.PyJWK.from_dict(jwk).key
        if key.key_size < 2048:
            raise ValueError("RSA public key too small")
        keys[kid] = key
    return keys


class _AccessVerifier:
    def __init__(self, issuer, web_clients, machine_clients):
        self.issuer = issuer
        self.web_clients = web_clients
        self.machine_clients = machine_clients
        self._lock = Lock()

    def _key(self, kid):
        raise NotImplementedError

    def verify(self, token: str) -> Principal:
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not 1 <= len(kid) <= 256:
                raise unauthorized()
        except (jwt.PyJWTError, ValueError, TypeError, RecursionError):
            raise unauthorized() from None

        # Only the configured issuer determines where to look up signing keys.
        try:
            key = self._key(kid)
        except (OSError, httpx.HTTPError, KeyError, TypeError, ValueError, OverflowError,
                jwt.PyJWTError, RecursionError):
            raise HTTPException(503, "Signing keys unavailable") from None
        if key is None:
            raise unauthorized()
        try:
            claims = jwt.decode(
                token, key, algorithms=["RS256"], issuer=self.issuer,
                options={"require": ["iss", "exp", "sub", "token_use", "client_id"]},
            )
        except (jwt.PyJWTError, TypeError, KeyError, ValueError, OverflowError, RecursionError):
            raise unauthorized() from None

        client_id, subject = claims["client_id"], claims["sub"]
        scope = claims.get("scope", "")
        if (claims["token_use"] != "access" or type(claims["exp"]) is not int
                or not isinstance(client_id, str) or not isinstance(scope, str)
                or not isinstance(subject, str) or not SUBJECT.fullmatch(subject)):
            raise unauthorized()
        scopes = frozenset(scope.split())
        if client_id in self.web_clients:
            return Principal(f"user:{subject}", client_id, scopes)
        if client_id in self.machine_clients and subject == client_id:
            return Principal(f"machine:{client_id}", client_id, scopes & {"chat/send"})
        raise unauthorized()


class LocalVerifier(_AccessVerifier):
    """Cache the trusted JWKS. Rotation replaces the file atomically."""

    def __init__(self, path: Path):
        super().__init__(ISSUER, {WEB_CLIENT}, MACHINE_CLIENTS)
        self.path = path
        self._revision = None
        self._refresh()

    @classmethod
    def from_environment(cls):
        path = os.environ.get("LOCAL_JWKS_PATH")
        if not path or os.environ.get("ECS_CONTAINER_METADATA_URI_V4"):
            raise RuntimeError("Local gateway requires LOCAL_JWKS_PATH and must not run on ECS")
        return cls(Path(path))

    def _refresh(self):
        stat = self.path.stat()
        revision = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        if self._revision != revision:
            self._keys = _public_keys(json.loads(self.path.read_text(encoding="utf-8")))
            self._revision = revision

    def _key(self, kid):
        with self._lock:
            self._refresh()
            return self._keys.get(kid)


def _client_ids(name):
    ids = frozenset(value.strip() for value in os.getenv(name, "").split(","))
    if not all(SUBJECT.fullmatch(value) for value in ids):
        raise RuntimeError(f"Expected a comma-separated list of client IDs in {name}")
    return ids


class CognitoVerifier(_AccessVerifier):
    """One key cache per user pool. No user token is sent to Cognito."""

    CACHE_SECONDS = 300
    RETRY_SECONDS = 10

    def __init__(self):
        region = os.getenv("AWS_REGION", "")
        pool = os.getenv("COGNITO_USER_POOL_ID", "")
        if (not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]+", region)
                or not re.fullmatch(re.escape(region) + r"_[a-zA-Z0-9]+", pool)):
            raise RuntimeError("Expected AWS_REGION and matching COGNITO_USER_POOL_ID")
        web = _client_ids("COGNITO_WEB_CLIENT_IDS")
        machines = _client_ids("COGNITO_MACHINE_CLIENT_IDS")
        if web & machines:
            raise RuntimeError("Cognito web and machine client IDs must be disjoint")
        suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
        super().__init__(f"https://cognito-idp.{region}.{suffix}/{pool}", web, machines)
        self._expires = self._next_refresh = 0.0
        self._keys = {}
        self._unavailable = False

    def _key(self, kid):
        # Coalesce concurrent refreshes. Unknown kids cannot force an unbounded
        # stream of network requests. Never serve an expired set during an outage.
        with self._lock:
            now = monotonic()
            if now < self._expires and kid in self._keys:
                return self._keys[kid]
            if now < self._next_refresh:
                if self._unavailable or now >= self._expires:
                    raise HTTPException(503, "Signing keys unavailable")
                return None
            self._unavailable = True
            try:
                response = httpx.get(self.issuer + "/.well-known/jwks.json", timeout=3,
                                     follow_redirects=False, trust_env=False)
                response.raise_for_status()
                self._keys = _public_keys(response.json())
                self._expires = monotonic() + self.CACHE_SECONDS
                self._unavailable = False
                return self._keys.get(kid)
            finally:
                self._next_refresh = monotonic() + self.RETRY_SECONDS


def configured_verifier(environment: str) -> _AccessVerifier:
    if environment == "local":
        return LocalVerifier.from_environment()
    if environment == "aws":
        return CognitoVerifier()
    raise RuntimeError("APP_ENV must be local or aws")


def require_scope(required: str):
    async def authenticate(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> Principal:
        if credentials is None or len(request.headers.getlist("authorization")) != 1:
            raise unauthorized()
        token = credentials.credentials
        if len(token) > 8192 or not token.isascii():
            raise unauthorized()
        principal = await run_in_threadpool(request.app.state.verifier.verify, token)
        if required not in principal.scopes:
            raise HTTPException(403, "Insufficient scope")
        return principal
    return authenticate
