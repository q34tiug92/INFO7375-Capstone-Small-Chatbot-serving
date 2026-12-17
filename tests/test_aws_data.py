"""Offline adapter checks. No network requests, metadata lookup or cloud credentials."""
from contextlib import closing
import os
import ssl
from unittest.mock import Mock

import boto3
import pytest

from app.local_db import aws_client
from app.traffic import configured_admission


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.delenv("DYNAMODB_LOCAL_URL", raising=False)
    monkeypatch.setenv("REDIS_URL", "rediss://primary.cache.example:6379/0")
    monkeypatch.setenv("REDIS_PASSWORD", "test-password:/?#")
    monkeypatch.delenv("REDIS_USERNAME", raising=False)
    monkeypatch.delenv("REDIS_PREFIX", raising=False)
    return monkeypatch


def test_regional_dynamodb_endpoint_and_sdk_credentials(cloud):
    # Give only this offline SDK session placeholder credentials. The adapter
    # must not inject local-emulator keys or resolve endpoint overrides.
    cloud.setenv("AWS_EC2_METADATA_DISABLED", "true")
    cloud.setenv("AWS_CONFIG_FILE", os.devnull)
    cloud.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    cloud.delenv("AWS_PROFILE", raising=False)
    cloud.delenv("AWS_DEFAULT_PROFILE", raising=False)
    cloud.setenv("AWS_ENDPOINT_URL_DYNAMODB", "http://localhost:8100")
    sdk = boto3.Session(aws_access_key_id="test", aws_secret_access_key="test")
    factory = Mock(wraps=sdk.client)
    cloud.setattr(boto3, "client", factory)
    with closing(aws_client()) as db:
        assert db.meta.region_name == "us-east-1"
        assert db.meta.endpoint_url == "https://dynamodb.us-east-1.amazonaws.com"
    assert set(factory.call_args.kwargs) == {"region_name", "config"}


@pytest.mark.parametrize("key,value", [
    ("AWS_REGION", ""), ("AWS_REGION", "bad region"),
    ("DYNAMODB_LOCAL_URL", "http://localhost:8100"),
])
def test_dynamodb_rejects_mixed_config_before_sdk_initialization(cloud, key, value):
    factory = Mock()
    cloud.setattr(boto3, "client", factory)
    cloud.setenv(key, value)
    with pytest.raises(RuntimeError, match=key):
        aws_client()
    factory.assert_not_called()


@pytest.mark.parametrize("username", [None, "gateway"])
def test_redis_requires_verified_tls_without_retry_or_embedded_password(cloud, username):
    if username:
        cloud.setenv("REDIS_USERNAME", username)
        cloud.setenv("REDIS_PREFIX", "chat:stage")
    cloud.setenv("INFERENCE_SLOTS", "2")
    cloud.setenv("GLOBAL_CONCURRENCY", "4")
    admission = configured_admission("aws")
    assert admission.prefix == ("chat:stage" if username else "info7375:aws")
    assert admission.limits.global_limit == 2
    # Construct a connection without opening a socket or resolving a name.
    conn = admission.redis.connection_pool.make_connection()
    assert (conn.host, conn.port, conn.db) == ("primary.cache.example", 6379, 0)
    assert conn.username == username and conn.password == "test-password:/?#"
    assert conn.ssl_context.cert_reqs == ssl.CERT_REQUIRED
    assert conn.ssl_context.check_hostname
    assert conn.retry.get_retries() == 0


@pytest.mark.parametrize("url", [
    "", "redis://primary.cache.example:6379/0", "rediss://localhost:6379/0",
    "rediss://127.0.0.1:6379/0", "rediss://user:secret@primary.cache.example:6379/0",
    "rediss://primary.cache.example:6379/0?ssl_cert_reqs=none",
])
def test_redis_rejects_untrusted_urls_without_echoing_url(cloud, url):
    cloud.setenv("REDIS_URL", url)
    with pytest.raises(RuntimeError, match="REDIS_URL") as error:
        configured_admission("aws")
    assert "secret" not in str(error.value)


def test_redis_no_fallback_between_modes(cloud):
    cloud.delenv("REDIS_PASSWORD")
    with pytest.raises(RuntimeError, match="REDIS_PASSWORD"):
        configured_admission("aws")
    with pytest.raises(RuntimeError, match="local Redis"):
        configured_admission()
    with pytest.raises(RuntimeError, match="environment"):
        configured_admission("stage")
