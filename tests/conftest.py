"""Local JWT, isolated DynamoDB and recording llama-server transport."""
import json
import sys
from uuid import uuid4
from pathlib import Path

import boto3
import httpx
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "services" / "gateway"), str(ROOT / "scripts")]

import main
from local_auth import FULL_ACCESS, new_key, sign, write_json
from local_services import local_redis


def pytest_addoption(parser):
    parser.addoption("--full", action="store_true", help="Run core and optional regressions")


def pytest_collection_modifyitems(config, items):
    """Only narrow broad suite runs. Respect explicit file, node and filter selections."""
    if (config.getoption("full") or config.getoption("markexpr") or config.getoption("keyword")
            or config.getoption("lf", default=False)
            or any(arg.endswith(".py") or "::" in arg for arg in config.args)):
        return
    selected, optional = [], []
    for item in items:
        if item.path.is_relative_to(ROOT / "tests") and item.get_closest_marker("core") is None:
            optional.append(item)
        else:
            selected.append(item)
    if optional:
        config.hook.pytest_deselected(items=optional)
        items[:] = selected


@pytest.fixture(scope="session")
def redis_url():
    with local_redis() as url:
        yield url


@pytest.fixture(scope="session")
def keypair():
    return new_key()


@pytest.fixture
def token(keypair):
    private, public = keypair

    def issue(subject="alice", scope=FULL_ACCESS, **claims):
        return sign(private, public["kid"], subject, scope, **claims)

    return issue


@pytest.fixture
def upstream():
    return []


@pytest.fixture
def jwks(tmp_path, keypair, monkeypatch):
    path = tmp_path / "jwks.json"
    write_json(path, {"keys": [keypair[1]]})
    monkeypatch.setenv("LOCAL_JWKS_PATH", str(path))
    return path


@pytest.fixture
def client(jwks, upstream, monkeypatch, redis_url):
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("REDIS_PREFIX", f"test:{uuid4().hex}")
    monkeypatch.delenv("LLAMA_API_KEY", raising=False)
    monkeypatch.setattr(main, "EXPOSE_DEBUG", False)

    def fake_inference(request):
        if request.url.path == "/apply-template":
            return httpx.Response(200, json={"prompt": json.dumps(json.loads(request.content)["messages"])})
        if request.url.path == "/tokenize":
            count = len(json.loads(request.content)["content"].split())
            return httpx.Response(200, json={"tokens": list(range(count))})
        assert request.url.path == "/v1/chat/completions"
        assert "authorization" not in request.headers
        upstream.append(json.loads(request.content))
        parts = [{"choices": [{"delta": {"content": text}}]} for text in ("local ", "reply")]
        data = "".join(f"data: {json.dumps(part)}\n\n" for part in parts) + "data: [DONE]\n\n"
        return httpx.Response(200, text=data)

    with mock_aws():
        db = boto3.client("dynamodb", region_name="us-east-1",
                          aws_access_key_id="test", aws_secret_access_key="test")
        monkeypatch.setattr(main, "local_client", lambda: db)
        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            main.httpx, "AsyncClient",
            lambda **kw: async_client(transport=httpx.MockTransport(fake_inference), **kw),
        )
        with TestClient(main.app) as api:
            yield api
