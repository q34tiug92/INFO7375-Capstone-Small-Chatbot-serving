"""Offline Cognito access tokens signed by ephemeral test keys. No AWS account required."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import time

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import auth
from local_auth import new_key, sign

ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Example"


@pytest.fixture
def pool(monkeypatch, keypair):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "us-east-1_Example")
    monkeypatch.setenv("COGNITO_WEB_CLIENT_IDS", "web1, web2")
    monkeypatch.setenv("COGNITO_MACHINE_CLIENT_IDS", "bot1,bot2")
    state = {"now": 1000, "calls": 0, "status": 200, "document": {"keys": [keypair[1]]}}

    def fetch(url, **kwargs):
        assert url == ISSUER + "/.well-known/jwks.json"
        assert kwargs == {"trust_env": False, "follow_redirects": False, "timeout": 3}
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()  # No blocking HTTP on the FastAPI event loop.
        state["calls"] += 1
        return httpx.Response(state["status"], json=state["document"], request=httpx.Request("GET", url))

    monkeypatch.setattr(auth, "monotonic", lambda: state["now"])
    monkeypatch.setattr(auth.httpx, "get", fetch)
    return state


def issue(pair, subject="alice", **claims):
    return sign(pair[0], pair[1]["kid"], subject, **{"iss": ISSUER, "client_id": "web1", **claims})


def denied(verifier, token, status=401):
    with pytest.raises(HTTPException) as exc:
        verifier.verify(token)
    assert exc.value.status_code == status


def test_configuration_fails_closed(pool, monkeypatch, jwks):
    assert isinstance(auth.configured_verifier("local"), auth.LocalVerifier)
    with pytest.raises(RuntimeError):
        auth.configured_verifier("unknown")
    for name, value in (
        ("AWS_REGION", ""), ("AWS_REGION", "us-east-1.example.invalid"),
        ("COGNITO_USER_POOL_ID", "us-east-2_Example"), ("COGNITO_USER_POOL_ID", "us-east-1_../"),
        ("COGNITO_WEB_CLIENT_IDS", ""), ("COGNITO_MACHINE_CLIENT_IDS", "web2"),
        ("COGNITO_MACHINE_CLIENT_IDS", "bot1,"),
    ):
        with monkeypatch.context() as env:
            env.setenv(name, value)
            with pytest.raises(RuntimeError):
                auth.configured_verifier("aws")
    assert pool["calls"] == 0


@pytest.mark.core
def test_access_tokens_are_bound_to_pool_and_client_type(pool, keypair, token):
    verifier = auth.configured_verifier("aws")
    assert pool["calls"] == 0
    assert verifier.verify(issue(keypair, client_id="web2")).owner == "user:alice"
    assert verifier.verify(issue(keypair, "bob")).owner == "user:bob"
    machine = verifier.verify(issue(keypair, "bot2", client_id="bot2"))
    assert machine.owner == "machine:bot2" and machine.scopes == {"chat/send"}
    denied(verifier, token())  # Same RSA key but local issuer.
    for claims in ({"client_id": "other"}, {"client_id": "bot1"}, {"token_use": "id"},
                   {"exp": int(time.time()) - 3}, {"iss": ISSUER + "Other"}, {"scope": ["chat/send"]}):
        denied(verifier, issue(keypair, **claims))
    denied(verifier, issue((new_key()[0], keypair[1])))
    assert pool["calls"] == 1


def test_route_scope_and_machine_restrictions(pool, keypair):
    app = FastAPI()
    app.state.verifier = auth.configured_verifier("aws")

    @app.get("/read")
    async def read(principal=Depends(auth.require_scope("chat/read"))):
        return principal.owner

    with TestClient(app) as client:
        def get(token):
            return client.get("/read", headers={"Authorization": f"Bearer {token}"})

        assert get(issue(keypair, scope="chat/read")).json() == "user:alice"
        assert get(issue(keypair, scope="chat/read-extra")).status_code == 403
        assert get(issue(keypair, "bot1", client_id="bot1")).status_code == 403
        assert get(issue(keypair, token_use="id")).status_code == 401


@pytest.mark.core
def test_key_rotation_is_coalesced_and_rate_limited(pool, keypair):
    verifier = auth.configured_verifier("aws")
    old = issue(keypair)
    with ThreadPoolExecutor(max_workers=6) as executor:
        assert all(p.owner == "user:alice" for p in executor.map(verifier.verify, [old] * 12))
    new = new_key()
    rotated = issue(new)
    pool["document"] = {"keys": [new[1]]}
    denied(verifier, rotated)
    assert pool["calls"] == 1
    pool["now"] += verifier.RETRY_SECONDS
    assert verifier.verify(rotated).owner == "user:alice"
    denied(verifier, old)
    assert pool["calls"] == 2


def test_outage_does_not_extend_expired_keys(pool, keypair):
    verifier = auth.configured_verifier("aws")
    original = issue(keypair)
    verifier.verify(original)
    pool["now"] += verifier.RETRY_SECONDS
    pool["status"] = 503
    denied(verifier, issue(new_key()), 503)
    assert verifier.verify(original).owner == "user:alice"
    pool["now"] += verifier.CACHE_SECONDS
    denied(verifier, original, 503)
    denied(verifier, original, 503)
    assert pool["calls"] == 3
    pool["now"] += verifier.RETRY_SECONDS
    pool["status"] = 200
    assert verifier.verify(original).owner == "user:alice"


def test_reject_malformed_key_sets(pool, keypair):
    verifier = auth.configured_verifier("aws")
    public = keypair[1]
    for keys in ([], [public, public], [{**public, "use": "enc"}], [{**public, "d": "invalid"}]):
        pool["document"] = {"keys": keys}
        denied(verifier, issue(keypair), 503)
        pool["now"] += verifier.RETRY_SECONDS
