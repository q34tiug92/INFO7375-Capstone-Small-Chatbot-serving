"""Run against a local authenticated gateway and Qwen. Never print tokens or chats."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import secrets

import httpx


TOKENS = Path(__file__).resolve().parents[1] / ".local" / "tokens.json"


class SmokeFailure(Exception):
    pass


def check(condition, description):
    if not condition:
        raise SmokeFailure(description)


def expect(response, status):
    check(response.status_code == status,
          f"{response.request.method} expected {status}, got {response.status_code}")
    return response


def message(role, text):
    return {"role": role, "content": text}


def payload(text, **options):
    return {"messages": [message("user", text)], "max_tokens": 48, **options}


def cleanup(client, route, headers):
    expect(client.delete(route, headers=headers), 204)
    expect(client.get(route + "/messages", headers=headers), 404)


def resume(client, headers, cid, text):
    body = payload(text, conversation_id=cid, stream=True)
    with client.stream("POST", "/v1/chat", headers=headers, json=body) as response:
        expect(response, 200)
        check(response.headers.get("content-type", "").startswith("text/event-stream"),
              "missing SSE content type")
        events = [json.loads(line[5:]) for line in response.iter_lines()
                  if line.startswith("data:")]
    check(events and events[-1]["type"] == "done" and events[-1]["conversation_id"] == cid,
          "missing or incorrect SSE completion")
    check(all(event["type"] == "delta" for event in events[:-1]),
          "unexpected SSE event or duplicate completion")
    reply = "".join(event["text"] for event in events[:-1])
    check(reply.strip(), "empty SSE reply")
    return reply, len(events) - 1


def run(client):
    tokens = json.loads(TOKENS.read_text(encoding="utf-8"))
    headers = {name: {"Authorization": "Bearer " + tokens[name]}
               for name in ("alice", "bob", "reader")}
    probe = payload("Hello")
    expect(client.post("/v1/chat", json=probe), 401)
    expect(client.post("/v1/chat", json=probe, headers=headers["reader"]), 403)
    print("PASS  anonymous 401, read-only 403")

    markers = {"alice": "ALPHA-" + secrets.token_hex(3), "bob": "BETA-" + secrets.token_hex(3)}
    sessions = {}
    with ExitStack() as cleanup_stack:
        for name, marker in markers.items():
            text = f"Remember my label {marker}. Reply OK."
            result = expect(client.post("/v1/chat", headers=headers[name], json=payload(text)), 200).json()
            cid = result["conversation_id"]
            route = f"/v1/conversations/{cid}"
            cleanup_stack.callback(cleanup, client, route, headers[name])
            check(result["text"].strip() and not result.get("blocked"), "empty or blocked JSON reply")
            sessions[name] = (cid, route, [message("user", text), message("assistant", result["text"])])
        check(sessions["alice"][0] != sessions["bob"][0], "shared conversation ID")
        print("PASS  two independent JSON conversations")

        for name, other in (("alice", "bob"), ("bob", "alice")):
            cid, route, expected = sessions[name]
            foreign = headers[other]
            expect(client.get(route + "/messages", headers=foreign), 404)
            for stream in (False, True):
                body = payload("What is my label?", stream=stream, user_id=name, conversation_id=cid)
                expect(client.post("/v1/chat", headers=foreign, json=body), 404)
            expect(client.delete(route, headers=foreign), 404)

        text = "What label did I give you? Reply only with my label."
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = {name: pool.submit(resume, client, headers[name], info[0], text)
                       for name, info in sessions.items()}
        for name, other in (("alice", "bob"), ("bob", "alice")):
            cid, route, expected = sessions[name]
            reply, count = replies[name].result()
            expected.extend([message("user", text), message("assistant", reply)])
            history = expect(client.get(route + "/messages", headers=headers[name]), 200).json()
            check(history["messages"] == expected, "stored history differs from the owner's turns")
            check(markers[other] not in json.dumps(history), "foreign label in stored history")
            print(f"PASS  {name}: foreign read/JSON/SSE/delete 404, concurrent SSE {count} deltas "
                  f"+ 1 done, 4 messages, model recalled own label: {markers[name] in reply}")
    print("PASS  both conversations deleted and confirmed absent")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False,
                      timeout=120, follow_redirects=False) as client:
        run(client)


if __name__ == "__main__":
    try:
        main()
    except SmokeFailure as exc:
        raise SystemExit(f"FAIL  {exc}") from None
    except Exception as exc:
        raise SystemExit(f"FAIL  {type(exc).__name__}; check local tokens and server readiness") from None
