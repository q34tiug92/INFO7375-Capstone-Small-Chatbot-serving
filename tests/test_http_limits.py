"""Exercise the Redis limits through JWT-protected JSON and streaming routes."""
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError


@pytest.fixture
def limits(client, monkeypatch):
    admission = client.app.state.admission

    def configure(**settings):
        monkeypatch.setattr(admission, "limits", replace(admission.limits, **settings))
        return admission

    return configure


def send(client, jwt, text="hello", **options):
    headers = {"Authorization": f"Bearer {jwt}"} if jwt else {}
    body = {"messages": [{"role": "user", "content": text}], **options}
    return client.post("/v1/chat", headers=headers, json=body)


def assert_rejected(response, reason, bucket=None):
    assert response.status_code == 429
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["error"] == reason
    assert body.get("bucket") == bucket
    assert body["retry_after"] == int(response.headers["Retry-After"]) >= 1


@pytest.mark.core
def test_only_authenticated_authorized_attempts_spend_rpm(client, token, limits, upstream):
    limits(rpm=1)
    assert send(client, None, user_id="alice").status_code == 401
    assert send(client, token(scope="chat/read")).status_code == 403
    assert send(client, token()).status_code == 200
    # Changing the signed token or claiming a different name cannot reset the bucket.
    retry = send(client, token(jti="new"), user_id="bob", stream=True)
    assert_rejected(retry, "quota", "rpm")
    assert send(client, token("bob")).status_code == 200
    assert len(upstream) == 2


@pytest.mark.core
@pytest.mark.parametrize("bucket", ["input", "output"])
def test_token_depletion_is_per_owner_across_new_sessions(client, token, limits, upstream, bucket):
    text = "word " * 60 if bucket == "input" else "hello"
    admission = limits(input_tpm=100) if bucket == "input" else limits(output_tpm=1)
    response = send(client, token(), text)
    assert response.status_code == 200
    assert response.json()["output_tokens"] == 2
    assert_rejected(send(client, token(), text, stream=True), "quota", bucket)
    assert client.portal.call(admission.active, "user:alice") == (0, 0)
    assert send(client, token("bob"), text).status_code == 200
    assert len(upstream) == 2


@pytest.mark.core
def test_prompt_larger_than_full_bucket_is_not_retryable(client, token, limits, upstream):
    limits(input_tpm=2)
    response = send(client, token(), "one two three", stream=True)
    assert response.status_code == 422
    assert response.json()["error"] == "input_exceeds_bucket"
    assert "Retry-After" not in response.headers
    assert not upstream


@pytest.mark.core
def test_user_and_global_rejections_precede_sse_headers(client, token, limits, upstream):
    admission = limits(user_limit=1, global_limit=2)
    call = client.portal.call
    call(admission.try_acquire, "user:alice", "first", 5)
    assert_rejected(send(client, token(), stream=True, user_id="bob"), "user_busy")
    assert send(client, token("bob")).status_code == 200
    call(admission.try_acquire, "user:bob", "second", 5)
    assert_rejected(send(client, token("carol"), stream=True), "capacity")
    assert call(admission.active, "user:carol") == (0, 2)
    assert len(upstream) == 1
    call(admission.release, "user:alice", "first", 5, 2)
    assert send(client, token("carol")).status_code == 200
    assert call(admission.active, "user:bob") == (1, 1)
    call(admission.release, "user:bob", "second", 5, 2)


@pytest.mark.parametrize("operation", ["check_rpm", pytest.param("try_acquire", marks=pytest.mark.core)])
def test_redis_failure_refuses_generation(client, token, upstream, monkeypatch, operation):
    failure = AsyncMock(side_effect=RedisConnectionError("offline"))
    monkeypatch.setattr(client.app.state.admission, operation, failure)
    response = send(client, token(), stream=True)
    assert response.status_code == 503
    assert response.json()["error"] == "admission_unavailable"
    assert not upstream
