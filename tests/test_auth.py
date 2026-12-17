"""Authentication, scope checks, local key rotation and failed-turn regression."""
import json
import time

import httpx
import pytest

import main
from app.auth import LocalVerifier
from app.conversations import ConversationConflict, StoreUnavailable
from app.local_db import local_client
from local_auth import new_key, sign, write_json

CHAT = {"messages": [{"role": "user", "content": "Hello"}]}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_local_configuration_fails_closed(monkeypatch):
    monkeypatch.delenv("LOCAL_JWKS_PATH", raising=False)
    with pytest.raises(RuntimeError):
        LocalVerifier.from_environment()
    monkeypatch.setenv("DYNAMODB_LOCAL_URL", "https://dynamodb.us-east-1.amazonaws.com")
    with pytest.raises(RuntimeError):
        local_client()


@pytest.mark.core
def test_no_auth_or_invalid_bearer(client, token, upstream):
    assert client.get("/health").status_code == 200
    assert client.get("/debug/slots").status_code == 404
    for headers in ({}, {"Authorization": "Basic test"}, bearer("not.a.jwt"),
                    [("Authorization", "Bearer " + token())] * 2):
        r = client.post("/v1/chat", json={**CHAT, "user_id": "alice"}, headers=headers)
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == "Bearer"
    assert not upstream


def test_openapi_marks_only_protected_routes(client):
    schema = client.get("/openapi.json").json()
    assert schema["components"]["securitySchemes"]["HTTPBearer"]["bearerFormat"] == "JWT"
    assert "security" not in schema["paths"]["/health"]["get"]
    for path, methods in schema["paths"].items():
        if path.startswith("/v1/"):
            for operation in methods.values():
                assert operation["security"] == [{"HTTPBearer": []}]


@pytest.mark.core
def test_signed_but_invalid_claims(client, token, upstream):
    for claims in (
        {"exp": int(time.time()) - 2}, {"exp": None}, {"iss": "https://untrusted.invalid"},
        {"token_use": "id"}, {"aud": "other"}, {"client_id": "untrusted"},
        {"sub": ""}, {"sub": "alice#CONV#id"}, {"scope": ["chat/send"]},
        {"client_id": "local-machine", "sub": "alice"},
    ):
        response = client.post("/v1/chat", json=CHAT, headers=bearer(token(**claims)))
        assert response.status_code == 401, claims
    assert not upstream


@pytest.mark.core
def test_scope_is_exact_and_checked_before_inference_and_history(client, token, upstream):
    for scope in ("", "chat/read", "chat/send-extra", "prefixchat/send"):
        for stream in (True, False):
            r = client.post("/v1/chat", json={**CHAT, "stream": stream}, headers=bearer(token(scope=scope)))
            assert r.status_code == 403
            assert r.headers["content-type"].startswith("application/json")
    headers = bearer(token(scope="chat/send"))
    assert client.get("/v1/conversations/missing/messages", headers=headers).status_code == 403
    assert client.delete("/v1/conversations/missing", headers=headers).status_code == 403
    assert client.get("/v1/conversations/missing/messages").status_code == 401
    assert not upstream


def test_single_owner_loses_missing_permissions_without_changing_identity(client, token):
    cid = client.post("/v1/chat", json=CHAT, headers=bearer(token())).json()["conversation_id"]
    route = f"/v1/conversations/{cid}"
    reader = bearer(token(scope="chat/read"))
    assert client.get(route + "/messages", headers=reader).status_code == 200
    assert client.delete(route, headers=reader).status_code == 403
    assert client.delete(route, headers=bearer(token(scope="chat/delete"))).status_code == 204


@pytest.mark.core
def test_key_rotation_and_invalid_signatures(client, token, keypair, jwks, upstream):
    other, pub = new_key()
    old = token()
    new = sign(other, pub["kid"], "alice")
    forged = sign(other, keypair[1]["kid"], "alice")
    for invalid in (new, forged):
        assert client.post("/v1/chat", json=CHAT, headers=bearer(invalid)).status_code == 401
    assert not upstream
    cid = client.post("/v1/chat", json=CHAT, headers=bearer(old)).json()["conversation_id"]
    url = f"/v1/conversations/{cid}/messages"
    write_json(jwks, {"keys": [pub]})
    assert client.get(url, headers=bearer(old)).status_code == 401
    assert client.get(url, headers=bearer(new)).status_code == 200
    write_json(jwks, {"keys": []})
    assert client.get(url, headers=bearer(new)).status_code == 503


@pytest.mark.parametrize("failure,status", [
    pytest.param("truncated", 502, marks=pytest.mark.core),
    ("conflict", 409),
    pytest.param("store", 503, marks=pytest.mark.core),
])
def test_failed_turn_is_not_committed_or_marked_done(client, token, monkeypatch, failure, status):
    headers = bearer(token())
    cid = client.post("/v1/chat", json=CHAT, headers=headers).json()["conversation_id"]
    route = f"/v1/conversations/{cid}/messages"
    before = client.get(route, headers=headers).json()

    if failure == "truncated":
        original = main.client._transport
        def interrupted(*args, **kwargs):
            if args[0].url.path != "/v1/chat/completions":
                return original.handle_async_request(*args, **kwargs)
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"partial"}}]}\n\n')
        monkeypatch.setattr(main.client, "_transport", httpx.MockTransport(interrupted))
    else:
        async def unavailable(*args):
            raise ConversationConflict if failure == "conflict" else StoreUnavailable
        monkeypatch.setattr(main.app.state.store, "commit_turn", unavailable)
    payload = {**CHAT, "conversation_id": cid}
    assert client.post("/v1/chat", json=payload, headers=headers).status_code == status
    r = client.post("/v1/chat", json={**payload, "stream": True}, headers=headers)
    events = [json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:")]
    assert events[-1]["type"] == "error" and events[-1]["status"] == status
    assert all(e["type"] == "delta" for e in events[:-1])
    assert client.get(route, headers=headers).json() == before
