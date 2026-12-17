"""CDK context switches and deployment inputs. No account or DNS lookups."""
import ipaddress
import re

from aws_cdk import CfnParameter, Stack

DEFAULTS = {
    "inference_cpu": "4096", "inference_memory": "8192", "inference_count": "1",
    "inference_slots": "4", "inference_ctx": "8192", "inference_threads": "4",
    "gateway_cpu": "512", "gateway_memory": "1024", "gateway_count": "1",
    "inference_read_timeout_s": "60", "alb_idle_timeout_s": "60", "health_grace_s": "240",
    "user_rpm": "30", "user_input_tpm": "12000", "user_output_tpm": "2000",
    "user_concurrency": "1", "max_output_tokens": "512", "lease_ms": "15000",
    "safety_mode": "input_output", "enable_thinking": "false", "retain_data": "true",
    "redis_node_type": "cache.t4g.micro", "allowed_cidr": "0.0.0.0/0",
    "callback_url": "http://localhost:8765/callback", "logout_url": "http://localhost:8765/",
    "model_key": "models/Qwen3.5-2B-Q4_K_M.gguf",
}

BUCKET = r"(?=.{3,63}$)(?!.*\.\.)(?!\d+\.\d+\.\d+\.\d+$)[a-z0-9][a-z0-9.-]*[a-z0-9]"


def deployment_input(scope: Stack, key: str, name: str, pattern: str, description: str) -> str:
    """Keep synth usable offline. Real external identifiers are required at deployment."""
    direct = scope.node.try_get_context(key)
    if direct is not None:
        if not re.fullmatch(pattern, str(direct)):
            raise ValueError(f"Invalid {key}. {description}")
        return str(direct)
    return CfnParameter(scope, name, type="String", allowed_pattern=pattern,
                        description=description).value_as_string


def settings(stack: Stack) -> dict[str, str]:
    for name in ("public_hostname", "hosted_zone_id", "certificate_arn"):
        if stack.node.try_get_context(name) is not None:
            raise ValueError(f"Remove {name}. Use the CloudFront URL from ChatBaseUrl.")
    values = DEFAULTS.copy()
    for name in values:
        override = stack.node.try_get_context(name)
        if override is not None:
            values[name] = str(override)
    # Preserve the teacher's -c alb_idle_timeout_s=15 switch. A separate
    # inner timeout isolates slow prefills from the client-facing timeout.
    for name, default in {
        "internal_idle_timeout_s": "120",
        "global_concurrency": values["inference_slots"],
        "machine_count": str(max(4, int(values["inference_slots"]))),
    }.items():
        override = stack.node.try_get_context(name)
        values[name] = str(override) if override is not None else default

    for name in list(DEFAULTS) + ["internal_idle_timeout_s", "global_concurrency", "machine_count"]:
        if DEFAULTS.get(name, "1").isdigit() and not re.fullmatch(r"[1-9][0-9]*", values[name]):
            raise ValueError(f"{name} must be a positive integer")
    for name in ("enable_thinking", "retain_data"):
        values[name] = values[name].lower()
        if values[name] not in {"true", "false"}:
            raise ValueError(f"{name} must be true or false")
    if values["safety_mode"] != "input_output":
        raise ValueError("The AWS gateway requires safety_mode=input_output")
    if str(stack.node.try_get_context("expose_debug") or "false").lower() != "false":
        raise ValueError("Public debug routes are disabled in AWS")
    slots, context = int(values["inference_slots"]), int(values["inference_ctx"])
    if context % slots or context // slots <= int(values["max_output_tokens"]):
        raise ValueError("inference_ctx must divide evenly and leave room for input per slot")
    if int(values["global_concurrency"]) > slots:
        raise ValueError("global_concurrency cannot exceed the per-task slot limit")
    if int(values["lease_ms"]) < 1000:
        raise ValueError("lease_ms must allow at least one second for renewal")
    for name in ("alb_idle_timeout_s", "internal_idle_timeout_s"):
        if int(values[name]) > 4000:
            raise ValueError(f"{name} must be at most 4000")
    if not re.fullmatch(r"cache\.[a-z0-9]+\.[a-z0-9]+", values["redis_node_type"]):
        raise ValueError("Invalid redis_node_type")
    ipaddress.IPv4Network(values["allowed_cidr"], strict=True)
    # This is also the resource path of the sole s3:GetObject permission.
    if not re.fullmatch(r"[A-Za-z0-9._/-]+\.gguf", values["model_key"]) or values["model_key"].startswith("/"):
        raise ValueError("model_key must be an explicit relative GGUF object key")
    return values
