"""Exercise the deployment switch without connecting to any remote endpoint."""
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws
from redis.exceptions import ConnectionError as RedisUnavailable

import main
from app import auth, traffic
from app.conversations import ConversationStore
from app.runtime import deployment, inference_headers
from local_auth import sign

ALB = "http://internal-chat-123.us-east-1.elb.amazonaws.com:8080"
TABLE = "test-aws-conversations"


@pytest.fixture
def aws(monkeypatch):
    for name in ("DYNAMODB_LOCAL_URL", "LOCAL_SAFETY_LAB", "LOCAL_JWKS_PATH", "LLAMA_API_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    config = {
        "APP_ENV": "aws", "AWS_REGION": "us-east-1", "DYNAMODB_TABLE": TABLE,
        "COGNITO_USER_POOL_ID": "us-east-1_Test", "COGNITO_WEB_CLIENT_IDS": "web",
        "COGNITO_MACHINE_CLIENT_IDS": "bot", "INFERENCE_CTX": "8192", "INFERENCE_SLOTS": "4",
        "REDIS_URL": "rediss://primary.cache.example:6379/0", "REDIS_PASSWORD": "placeholder",
        "LLAMA_API_KEY": "model-only", "AWS_EC2_METADATA_DISABLED": "true",
        "ECS_CONTAINER_METADATA_URI_V4": "simulated",
    }
    for key, value in config.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(main, "INFERENCE_URL", ALB)
    monkeypatch.setattr(main, "EXPOSE_DEBUG", False)
    monkeypatch.setattr(main, "SAFETY_MODE", "input_output")
    monkeypatch.setattr(main, "local_client", Mock(side_effect=AssertionError("local fallback")))
    return monkeypatch


@pytest.mark.parametrize("key,value", [
    ("APP_ENV", "test"), ("APP_ENV", "local"), ("DYNAMODB_TABLE", ""),
    ("DYNAMODB_TABLE", "chat-local-conversations"), ("DYNAMODB_LOCAL_URL", "http://localhost:8100"),
    ("LOCAL_JWKS_PATH", "local.json"), ("INFERENCE_CTX", ""), ("INFERENCE_SLOTS", ""),
    ("LOCAL_SAFETY_LAB", "1"),
])
def test_refuse_invalid_or_mixed_mode(aws, key, value):
    aws.setenv(key, value)
    with pytest.raises(RuntimeError):
        deployment(ALB, "input_output", False)


@pytest.mark.core
def test_aws_requires_private_model_and_safe_defaults(aws):
    assert deployment(ALB, "input_output", False) == ("aws", TABLE)
    for args in [(ALB, "off", False), (ALB, "input_output", True),
                 ("http://localhost:8080", "input_output", False),
                 (ALB + "@untrusted.invalid", "input_output", False)]:
        with pytest.raises(RuntimeError):
            deployment(*args)


def test_compose_secret_validation(tmp_path, monkeypatch):
    path = tmp_path / "inference.key"
    monkeypatch.setenv("LLAMA_API_KEY_FILE", str(path))
    monkeypatch.delenv("LLAMA_API_KEY", raising=False)
    path.write_text("\n")
    with pytest.raises(RuntimeError):
        inference_headers()
    path.write_text("demo\n")
    assert inference_headers() == {"Authorization": "Bearer demo"}
    monkeypatch.setenv("LLAMA_API_KEY", "other")
    with pytest.raises(RuntimeError):
        inference_headers()


def test_aws_startup_failure_releases_clients(aws):
    # register_script() is synchronous even on the async Redis client.
    redis = Mock(ping=AsyncMock(side_effect=RedisUnavailable("unreachable")), aclose=AsyncMock())
    db = Mock()
    aws.setattr(traffic, "Redis", Mock(return_value=redis))
    aws.setattr(main, "aws_client", Mock(return_value=db))
    with pytest.raises(RedisUnavailable), TestClient(main.app):
        pass
    redis.aclose.assert_awaited_once()
    db.close.assert_called_once()
    db.create_table.assert_not_called()


@pytest.mark.core
def test_aws_lifecycle_chat_and_isolation(aws, keypair, token, redis_url):
    # Exercise the normal auth, quota and storage paths with a local Redis
    # transport, simulated pool and moto DynamoDB. No real AWS access.
    local = traffic.Redis.from_url(redis_url, decode_responses=True)
    redis_factory = Mock(return_value=local)
    aws.setattr(traffic, "Redis", redis_factory)
    jwks_path = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Test"
    def keys(url, **kwargs):
        assert url == jwks_path + "/.well-known/jwks.json"
        return httpx.Response(200, json={"keys": [keypair[1]]}, request=httpx.Request("GET", url))

    def access(name):
        jwt = sign(keypair[0], keypair[1]["kid"], name, iss=jwks_path, client_id="web")
        return {"Authorization": f"Bearer {jwt}"}

    def model(request):
        assert str(request.url).startswith(ALB + "/")
        assert request.headers["authorization"] == "Bearer model-only"
        if request.url.path == "/apply-template":
            return httpx.Response(200, json={"prompt": "sample"})
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"tokens": [1, 2]})
        assert request.url.path == "/v1/chat/completions"
        data = {"choices": [{"delta": {"content": "OK"}}]}
        return httpx.Response(200, text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n")

    aws.setattr(auth.httpx, "get", keys)
    original = httpx.AsyncClient
    aws.setattr(main.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(model), **kw))
    with mock_aws():
        db = main.aws_client()
        ConversationStore(db, TABLE)._ensure_table()  # Provisioned outside the application.
        aws.setattr(db, "create_table", Mock(side_effect=AssertionError("no table creation")))
        aws.setattr(main, "aws_client", lambda: db)
        with TestClient(main.app) as app:
            assert redis_factory.call_args.kwargs["ssl"]
            assert app.app.state.store.table_name == TABLE
            assert app.get("/debug/config").status_code == 404
            body = {"messages": [{"role": "user", "content": "Hello"}]}
            resp = app.post("/v1/chat", headers={"Authorization": f"Bearer {token()}"}, json=body)
            assert resp.status_code == 401
            data = app.post("/v1/chat", headers=access("alice"), json=body).json()
            assert data["text"] == "OK"
            cid = data["conversation_id"]
            route = f"/v1/conversations/{cid}/messages"
            assert app.get(route, headers=access("bob")).status_code == 404
            resp = app.post("/v1/chat", headers=access("alice"),
                            json={**body, "conversation_id": cid, "stream": True})
            events = [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:")]
            assert [e["type"] for e in events] == ["delta", "done"]
            assert len(app.get(route, headers=access("alice")).json()["messages"]) == 4
            db.create_table.assert_not_called()
