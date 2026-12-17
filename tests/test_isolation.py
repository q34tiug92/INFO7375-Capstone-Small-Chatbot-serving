"""Exercise the gateway with signed local identities and a recording inference stub."""

import json

import pytest


def bearer(jwt):
    return {"Authorization": f"Bearer {jwt}"}


def user(text):
    return {"role": "user", "content": text}


REPLY = {"role": "assistant", "content": "local reply"}


def chat(client, headers, text, *, stream=False, **fields):
    response = client.post(
        "/v1/chat",
        headers=headers,
        json={"messages": [user(text)], "stream": stream, **fields},
    )
    assert response.status_code == 200, response.text
    if stream:
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [
            json.loads(line[5:])
            for line in response.text.splitlines()
            if line.startswith("data:")
        ]
        assert events[-1]["type"] == "done"
        assert all(event["type"] == "delta" for event in events[:-1])
        assert "".join(event["text"] for event in events[:-1]) == REPLY["content"]
        result = events[-1]
    else:
        result = response.json()
        assert result["text"] == REPLY["content"]
    assert result["conversation_id"] and result["request_id"]
    return result


def history(client, headers, conversation_id):
    response = client.get(
        f"/v1/conversations/{conversation_id}/messages", headers=headers
    )
    assert response.status_code == 200
    assert response.json()["conversation_id"] == conversation_id
    return response.json()["messages"]


@pytest.mark.core
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_foreign_conversation_cannot_be_read_extended_or_deleted(
    client, token, upstream, stream
):
    alice, bob = bearer(token("alice")), bearer(token("bob"))
    # The caller-supplied name must never decide who owns a newly created turn.
    first = chat(client, alice, "Alice private note", stream=stream, user_id="bob")
    cid = first["conversation_id"]
    route = f"/v1/conversations/{cid}"
    count = len(upstream)
    denied = [
        client.get(f"{route}/messages", headers=bob),
        client.post(
            "/v1/chat",
            headers=bob,
            json={
                "user_id": "alice",
                "conversation_id": cid,
                "messages": [user("Bob intrusion")],
                "stream": stream,
            },
        ),
        client.delete(route, headers=bob),
    ]
    for response in denied:
        assert response.status_code == 404
        assert "text/event-stream" not in response.headers.get("content-type", "")
        assert "Alice private note" not in response.text
    assert len(upstream) == count
    assert history(client, alice, cid) == [user("Alice private note"), REPLY]

    assert client.delete(route, headers=alice).status_code == 204
    assert client.get(f"{route}/messages", headers=alice).status_code == 404
    resume = {"conversation_id": cid, "messages": [user("after deletion")]}
    assert client.post("/v1/chat", headers=alice, json=resume).status_code == 404
    assert len(upstream) == count


@pytest.mark.core
def test_interleaved_users_and_new_sessions_keep_separate_prompts(client, token, upstream):
    alice, bob = bearer(token("alice")), bearer(token("bob"))
    first = chat(client, alice, "Alice one")
    cid = first["conversation_id"]
    other = chat(client, bob, "Bob one", stream=True, user_id="alice")
    assert upstream[-1]["messages"][1:] == [user("Bob one")]

    separate = chat(client, alice, "Alice separate")
    assert upstream[-1]["messages"][1:] == [user("Alice separate")]
    assert len({cid, other["conversation_id"], separate["conversation_id"]}) == 3

    resumed = chat(client, alice, "Alice two", stream=True, conversation_id=cid)
    assert resumed["conversation_id"] == cid
    assert resumed["request_id"] != first["request_id"]
    expected = [user("Alice one"), REPLY, user("Alice two")]
    assert upstream[-1]["messages"][1:] == expected
    assert history(client, alice, cid) == expected + [REPLY]
    assert history(client, alice, separate["conversation_id"]) == [user("Alice separate"), REPLY]

    bob_id = other["conversation_id"]
    assert chat(client, bob, "Bob two", conversation_id=bob_id)["conversation_id"] == bob_id
    expected = [user("Bob one"), REPLY, user("Bob two")]
    assert upstream[-1]["messages"][1:] == expected
    assert history(client, bob, bob_id) == expected + [REPLY]


def test_machine_and_human_with_same_identifier_are_distinct(client, token, upstream):
    human = bearer(token("local-machine"))
    machine = bearer(token("local-machine", client_id="local-machine", scope="chat/send"))
    cid = chat(client, machine, "machine turn")["conversation_id"]
    route = f"/v1/conversations/{cid}/messages"
    assert client.get(route, headers=human).status_code == 404
    assert client.get(route, headers=machine).status_code == 403
    assert len(upstream) == 1


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "assistant", "content": "untrusted reply"}],
        pytest.param([user("old"), REPLY, user("new")], marks=pytest.mark.core),
        [user("first"), user("second")],
    ],
)
def test_history_must_come_from_server(client, token, upstream, messages):
    response = client.post(
        "/v1/chat", headers=bearer(token("alice")), json={"messages": messages}
    )
    assert response.status_code == 422
    assert not upstream
