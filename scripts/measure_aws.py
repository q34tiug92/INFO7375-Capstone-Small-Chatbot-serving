"""Run the course benchmark using the deployed stack's four Cognito clients.

The stack must already exist. No stack or identity is created by this script.
Only the per-request measurements and redacted course output go to disk.
"""
import argparse
import asyncio
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import statistics
import time

import boto3
import httpx

import measure_throughput as course

SLOTS = 4
MAX_TOKENS = 200


def deployment(session, stack, slots=SLOTS):
    data = session.client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]
    outputs = {item["OutputKey"]: item["OutputValue"] for item in data["Outputs"]}
    base = outputs["ChatBaseUrl"]
    if not re.fullmatch(r"https://d[a-z0-9]+\.cloudfront\.net", base) or base != "https://" + outputs["CloudFrontDomain"]:
        raise ValueError("Unexpected CloudFront endpoint")
    ids = outputs["MachineClientIds"].split(",")[:slots]
    if len(set(ids)) != slots or not all(ids):
        raise ValueError(f"{slots} distinct machine clients are required")
    idp = session.client("cognito-idp")
    pool = outputs["UserPoolId"]
    domain = idp.describe_user_pool(UserPoolId=pool)["UserPool"]["Domain"]
    endpoint = f"https://{domain}.auth.{session.region_name}.amazoncognito.com/oauth2/token"
    if not re.fullmatch("[a-z0-9-]+", domain) or endpoint != outputs["CognitoTokenUrl"]:
        raise ValueError("User pool and token endpoint do not match")
    return base, (idp, pool, endpoint, ids)


def get_tokens(idp, pool, endpoint, ids):
    tokens = []
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        for ident in ids:
            app = idp.describe_user_pool_client(UserPoolId=pool, ClientId=ident)["UserPoolClient"]
            if app["AllowedOAuthFlows"] != ["client_credentials"] or app["AllowedOAuthScopes"] != ["chat/send"]:
                raise ValueError("Expected a chat/send machine client")
            response = client.post(endpoint, auth=(ident, app["ClientSecret"]),
                                   data={"grant_type": "client_credentials", "scope": "chat/send"})
            response.raise_for_status()
            tokens.append(response.json()["access_token"])
    return tokens


async def paced(base, tokens, rate, count):
    """Issue equally spaced arrivals without waiting for prior replies."""
    async with httpx.AsyncClient(timeout=130, trust_env=False) as client:
        start = time.monotonic()

        async def arrival(index):
            due = index / rate
            await asyncio.sleep(max(0, start + due - time.monotonic()))
            sent = time.monotonic() - start
            sample = await course.one_request(client, base, MAX_TOKENS, tokens[index % SLOTS])
            return dict(sample, sent=sent, slot=index % SLOTS + 1)

        rows = await asyncio.gather(*(arrival(i) for i in range(count)))
        return {"rate": rate, "elapsed": time.monotonic() - start, "rows": rows}


async def benchmark(base, auth, folder, rounds, validation_count):
    folder.mkdir(parents=True, exist_ok=False)
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        for _ in range(18):
            try:
                response = await client.get(base + "/health")
                if response.status_code == 200 and response.json().get("status") == "ok":
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(5)
        else:
            raise RuntimeError("CloudFront endpoint unavailable")

    def save(name, data):
        (folder / name).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    tokens = get_tokens(*auth)
    issued = time.monotonic()
    estimates = []
    for n in range(rounds):
        if time.monotonic() - issued > 540:
            tokens = get_tokens(*auth)
            issued = time.monotonic()
        offset = n % SLOTS
        rotated = tokens[offset:] + tokens[:offset]
        print(f"Course round {n+1}/{rounds} starting", flush=True)
        text = StringIO()
        try:
            with redirect_stdout(text):
                result = await course.main(["--url", base, "--slots", str(SLOTS), "--max-tokens",
                                            str(MAX_TOKENS), "--repeats", "3"], access_tokens=rotated)
        finally:
            output = text.getvalue().replace(base, "https://<cloudfront-domain>")
            (folder / f"measure-{n+1}.txt").write_text(output, encoding="utf-8")
            print(output, flush=True)
        save(f"samples-{n+1}.json", result)
        if not result["warmup"]["ok"]:
            raise RuntimeError("Warmup failed")
        estimates.append(SLOTS / result["elapsed"])

    if validation_count:
        # Use the whole-batch elapsed time so slower responses count too.
        reference = statistics.median(estimates)
        for label, factor in [("low", 0.8), ("high", 1.2)]:
            if time.monotonic() - issued > 540:
                tokens = get_tokens(*auth)
                issued = time.monotonic()
            rate = round(reference * factor, 3)
            print(f"Fixed arrivals {label}: {rate:.3f} req/s, {validation_count} requests", flush=True)
            result = await paced(base, tokens, rate, validation_count)
            save(f"paced-{label}.json", result)
            print("Successful responses:", sum(row["ok"] for row in result["rows"]), flush=True)
    save("complete.json", {"completed": time.time(), "rounds": rounds, "max_tokens": MAX_TOKENS,
                           "slots": SLOTS, "validation_count": validation_count})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stack", default="LlmServingStack")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3), default=3)
    parser.add_argument("--validation-count", type=int, choices=(0, 12), default=0)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    session = boto3.Session(region_name=args.region)
    base, auth = deployment(session, args.stack)
    asyncio.run(benchmark(base, auth, args.output_dir, args.rounds, args.validation_count))


if __name__ == "__main__":
    main()
