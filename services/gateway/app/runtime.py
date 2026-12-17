"""Resolve the deployment boundary before any SDK or service connections."""
import os
from pathlib import Path
import re


def deployment(inference_url: str, safety_mode: str, debug: bool) -> tuple[str, str]:
    env = os.getenv("APP_ENV", "local")
    if env == "local":
        if os.getenv("ECS_CONTAINER_METADATA_URI_V4") or os.getenv("ECS_CONTAINER_METADATA_URI"):
            raise RuntimeError("ECS requires APP_ENV=aws")
        return env, "chat-local-conversations"
    if env != "aws":
        raise RuntimeError("APP_ENV must be local or aws")
    if any(os.getenv(k) for k in ("LOCAL_JWKS_PATH", "DYNAMODB_LOCAL_URL", "LOCAL_SAFETY_LAB")):
        raise RuntimeError("Remove local test settings in AWS mode")
    if debug or safety_mode != "input_output":
        raise RuntimeError("AWS requires EXPOSE_DEBUG=false and SAFETY_MODE=input_output")
    table = os.getenv("DYNAMODB_TABLE", "")
    if not re.fullmatch(r"[a-zA-Z0-9._-]{3,255}", table) or table == "chat-local-conversations":
        raise RuntimeError("DYNAMODB_TABLE must name a provisioned AWS table")
    # CDK supplies the private ALB DNS name. Never send credentials to an
    # arbitrary host, URL containing userinfo, or a local fallback address.
    region = os.getenv("AWS_REGION", "")
    if not re.fullmatch(r"https?://internal-[a-zA-Z0-9-]+\." + re.escape(region)
                        + r"\.elb\.amazonaws\.com(?:\.cn)?:8080", inference_url):
        raise RuntimeError("AWS INFERENCE_URL must address the regional internal ALB on port 8080")
    for name in ("INFERENCE_SLOTS", "INFERENCE_CTX"):
        if not os.getenv(name, "").isdecimal() or int(os.environ[name]) < 1:
            raise RuntimeError(f"AWS requires an explicit positive {name}")
    return env, table


def long_endpoint(environment: str, primary: str, slots: int) -> str | None:
    """Only the native local launcher supports a separate long-prompt worker."""
    url = os.getenv("LONG_INFERENCE_URL")
    if not slots and not url:
        return None
    if (not slots or environment != "local" or primary != "http://127.0.0.1:8080"
            or url != "http://127.0.0.1:8081"):
        raise RuntimeError("Dedicated slots require the two local loopback inference endpoints")
    return url


def inference_headers() -> dict[str, str]:
    key = os.getenv("LLAMA_API_KEY")
    path = os.getenv("LLAMA_API_KEY_FILE")
    if path:
        if key:
            raise RuntimeError("Choose one inference credential source")
        key = Path(path).read_text(encoding="ascii").strip()
        if not key:
            raise RuntimeError("Empty inference credential file")
    return {"Authorization": f"Bearer {key}"} if key else {}
