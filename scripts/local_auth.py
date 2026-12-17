"""Issue disposable local JWTs. No private key or token is printed."""
import json
import os
import secrets
import sys
import time
from pathlib import Path
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "gateway"))
from app.auth import ISSUER, MACHINE_CLIENTS, WEB_CLIENT

FULL_ACCESS = "chat/send chat/read chat/delete"


def new_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    public.update(kid=uuid4().hex, use="sig", alg="RS256")
    return key, public


def sign(key, kid, subject, scope=FULL_ACCESS, **overrides):
    now = int(time.time())
    claims = {
        "iss": ISSUER, "iat": now, "exp": now + 3600, "token_use": "access",
        "client_id": WEB_CLIENT, "sub": subject, "scope": scope,
    }
    claims.update(overrides)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def write_json(path, data):
    tmp = path.with_name(f".{uuid4().hex}.tmp")
    with open(tmp, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        json.dump(data, f)
    os.replace(tmp, path)


def main():
    if os.getenv("ECS_CONTAINER_METADATA_URI_V4"):
        raise SystemExit("Local testing only")
    key, public = new_key()
    tokens = {name: sign(key, public["kid"], name) for name in ("alice", "bob")}
    tokens["reader"] = sign(key, public["kid"], "reader", "chat/read")
    for i, machine in enumerate(sorted(MACHINE_CLIENTS), 1):
        label = "bot" if i == 1 else f"bot{i}"
        tokens[label] = sign(key, public["kid"], machine, "chat/send", client_id=machine)

    data = ROOT / ".local"
    data.mkdir(exist_ok=True, mode=0o700)
    (data / "public").mkdir(exist_ok=True)
    # Compose mounts this one private file in both services. JWT rotation during
    # a running session must not invalidate the gateway-to-model credential.
    model_key = data / "inference.key"
    if not model_key.exists():
        with open(model_key, "x", encoding="ascii", newline="\n",
                  opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            f.write(secrets.token_urlsafe(32) + "\n")
    write_json(data / "public" / "jwks.json", {"keys": [public]})
    write_json(data / "tokens.json", tokens)
    print("Rotated local public key and issued 1-hour credentials in .local/tokens.json")
    print("Local test identities:", ", ".join(tokens))


if __name__ == "__main__":
    main()
