"""Separate DynamoDB Local and AWS clients. Neither mode falls back to the other."""
import os
import re

import boto3
from botocore.config import Config


def local_client():
    endpoint = os.environ.get("DYNAMODB_LOCAL_URL", "http://127.0.0.1:8100")
    if not re.fullmatch(r"http://(127\.0\.0\.1|localhost|dynamodb-local):\d{1,5}", endpoint):
        raise RuntimeError("DYNAMODB_LOCAL_URL must point to DynamoDB Local")
    return boto3.client(
        "dynamodb",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="local",
        aws_secret_access_key="local",
        config=Config(proxies={}, connect_timeout=2, read_timeout=5,
                      retries={"total_max_attempts": 2}),
    )


def aws_client():
    """Use the SDK credential chain (the task role on ECS) and regional endpoint."""
    region = os.getenv("AWS_REGION", "")
    if not re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-\d+", region):
        raise RuntimeError("AWS_REGION is required for DynamoDB")
    if os.getenv("DYNAMODB_LOCAL_URL"):
        raise RuntimeError("DYNAMODB_LOCAL_URL is incompatible with AWS mode")
    return boto3.client(
        "dynamodb",
        region_name=region,
        config=Config(ignore_configured_endpoint_urls=True, connect_timeout=2, read_timeout=5,
                      retries={"total_max_attempts": 2}),
    )
