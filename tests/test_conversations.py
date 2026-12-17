"""DynamoDB isolation tests with no network or account credentials."""
import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from moto import mock_aws

from app.conversations import (
    ConversationConflict,
    ConversationNotFound,
    ConversationStore,
    StoreUnavailable,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def store():
    with mock_aws():
        client = boto3.client(
            "dynamodb",
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
        history = ConversationStore(client, "test-conversations")
        await history.ensure_table()
        yield history
        client.close()


@pytest.mark.core
async def test_same_id_is_partitioned_by_owner(store):
    await store.commit_turn("user:alice", "c1", 0, "Hello", "Hi Alice", "r1")
    for other in ("user:bob", "machine:alice"):
        with pytest.raises(ConversationNotFound):
            await store.load(other, "c1")
        with pytest.raises(ConversationNotFound):
            await store.delete(other, "c1")
        with pytest.raises(ConversationConflict):
            await store.commit_turn(other, "c1", 1, "Wrong owner", "No", "r2")

    await store.commit_turn("user:bob", "c1", 0, "Bonjour", "Hi Bob", "r3")
    assert await store.load("user:alice", "c1") == (1, [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi Alice"},
    ])
    await store.delete("user:alice", "c1")
    with pytest.raises(ConversationNotFound):
        await store.load("user:alice", "c1")
    assert await store.load("user:bob", "c1") == (1, [
        {"role": "user", "content": "Bonjour"},
        {"role": "assistant", "content": "Hi Bob"},
    ])


@pytest.mark.core
async def test_one_winner_for_two_turns_based_on_same_history(store):
    await store.commit_turn("user:a", "x", 0, "one", "1", "a")
    version, _ = await store.load("user:a", "x")
    await store.commit_turn("user:a", "x", version, "two", "2", "b")
    for stale_version in (0, version):
        with pytest.raises(ConversationConflict):
            await store.commit_turn("user:a", "x", stale_version, "stale", "bad", "c")
    current, messages = await store.load("user:a", "x")
    assert current == 2
    assert [m["content"] for m in messages] == ["one", "1", "two", "2"]


async def test_reopening_and_paginating_history(store):
    # Query is limited to one MiB per page. Three complete items span two pages.
    for i in range(3):
        await store.commit_turn("user:a", "x", i, "a" * 360000, str(i), f"r{i}")
    reopened = ConversationStore(store.client, store.table_name)
    await reopened.ensure_table()
    version, messages = await reopened.load("user:a", "x")
    assert version == 3
    assert [m["content"] for m in messages[1::2]] == ["0", "1", "2"]


async def test_failed_cleanup_stays_hidden_until_retry(store, monkeypatch):
    await store.commit_turn("user:a", "x", 0, "one", "1", "a")

    def unavailable(**kwargs):
        raise EndpointConnectionError(endpoint_url="http://localhost")

    with monkeypatch.context() as patch:
        patch.setattr(store.client, "batch_write_item", unavailable)
        with pytest.raises(StoreUnavailable):
            await store.delete("user:a", "x")
    with pytest.raises(ConversationNotFound):
        await store.load("user:a", "x")
    with pytest.raises(ConversationConflict):
        await store.commit_turn("user:a", "x", 1, "two", "2", "b")
    await store.delete("user:a", "x")
    with pytest.raises(ConversationNotFound):
        await store.delete("user:a", "x")
    assert store.client.scan(TableName=store.table_name)["Count"] == 0
