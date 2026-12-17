"""Disposable Docker dependencies for the native Python gateway and its tests."""
from contextlib import contextmanager
import secrets
import shutil
import subprocess
import time

import httpx
from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry


def docker(*args):
    if not shutil.which("docker"):
        raise RuntimeError("Docker Desktop is required for the local data services")
    return subprocess.check_output(["docker", *args], text=True).strip()


@contextmanager
def _container(image, port, *args):
    """Publish a random loopback port. Only stop the container created here."""
    container = docker(
        "run", "--detach", "--rm", "--label", "info7375.local=chat",
        "--publish", f"127.0.0.1::{port}", image, *args,
    )
    try:
        binding = docker("port", container, f"{port}/tcp")
        host, mapped = binding.rsplit(":", 1)
        if host != "127.0.0.1":
            raise RuntimeError("Local dependencies must only listen on loopback")
        yield int(mapped)
    finally:
        docker("stop", "--timeout", "3", container)


@contextmanager
def local_redis():
    with _container("redis:8-alpine", 6379, "redis-server", "--save", "", "--appendonly", "no") as port:
        password = secrets.token_hex(24)
        with Redis(host="127.0.0.1", port=port, socket_timeout=0.5, socket_connect_timeout=0.3,
                   retry=Retry(NoBackoff(), 0)) as probe:
            for _ in range(80):
                try:
                    if probe.ping():
                        break
                except RedisError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError("Redis did not become ready")
            probe.config_set("requirepass", password)
        yield f"redis://:{password}@127.0.0.1:{port}/0"


@contextmanager
def local_dynamodb():
    with _container("amazon/dynamodb-local:latest", 8000, "-jar", "DynamoDBLocal.jar",
                    "-inMemory", "-sharedDb", "-disableTelemetry", "-cors", "http://127.0.0.1:8000") as port:
        url = f"http://127.0.0.1:{port}"
        with httpx.Client(trust_env=False, timeout=1) as client:
            for _ in range(120):
                try:
                    # The emulator answers an unsigned HTTP probe with 400.
                    if client.get(url).status_code < 500:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError("DynamoDB Local did not become ready")
        yield url
