"""Collect numeric telemetry for the named trial windows, including after destroy starts."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re

import boto3

from break_aws import TRIALS


def log_events(logs, group, prefix, start, stop):
    pages = logs.get_paginator("filter_log_events").paginate(
        logGroupName=group, logStreamNamePrefix=prefix,
        startTime=int(start * 1000), endTime=math.ceil(stop * 1000))
    for page in pages:
        for event in page["events"]:
            try:
                message = json.loads(event["message"])
            except ValueError:
                continue
            if isinstance(message, dict):
                yield event["timestamp"] / 1000, message


def numeric(row, fields):
    return {field: row[field] for field in fields
            if field in row and (row[field] is None or type(row[field]) in (int, float, bool))}


def window(events, start, stop):
    complete, slots = [], []
    for timestamp, entry in events:
        stamp = entry.get("ts", timestamp)
        if not isinstance(stamp, (float, int)) or not start <= stamp < stop:
            continue
        offset = round(stamp - start, 3)
        if entry.get("event") == "request_complete":
            row = numeric(entry, ("status", "input_tokens", "output_tokens", "thinking_tokens",
                                  "ttft_ms", "total_ms", "first_safe_delta_ms", "stream"))
            complete.append(dict(row, finished_s=offset))
        if "SlotsBusy" in entry and "RequestsQueued" in entry:
            slots.append(dict(numeric(entry, ("SlotsBusy", "RequestsQueued")), at_s=offset))
    return {"completions": complete, "statuses": dict(Counter(r["status"] for r in complete)),
            "slot_samples": slots,
            "busy_max": max((s["SlotsBusy"] for s in slots), default=None),
            "queued_max": max((s["RequestsQueued"] for s in slots), default=None)}


def metrics(cw, namespace, key, dims, stat, start, stop):
    # Keep the minute boundaries so overlap with a neighbouring trial is visible.
    date = lambda sec: datetime.fromtimestamp(sec, timezone.utc)
    result = cw.get_metric_statistics(
        Namespace=namespace, MetricName=key,
        Dimensions=[{"Name": k, "Value": v} for k, v in dims.items()],
        Period=60, StartTime=date(math.floor(start / 60) * 60),
        EndTime=date(math.ceil(stop / 60) * 60), Statistics=[stat])
    return [{"minute_s": round(p["Timestamp"].timestamp() - start, 2),
             "value": round(p[stat], 4),
             "overlap_s": round(max(0, min(p["Timestamp"].timestamp()+60, stop)
                                    - max(p["Timestamp"].timestamp(), start)), 2)}
            for p in sorted(result["Datapoints"], key=lambda p: p["Timestamp"])]


def collect(session, stack_id, run, folder):
    folder = Path(folder)
    reports = [json.loads((folder / (key + ".json")).read_text(encoding="utf-8"))
               for key in TRIALS if (folder / (key + ".json")).is_file()]
    if not reports:
        raise ValueError("No trial data yet")
    cf = session.client("cloudformation")
    st = cf.describe_stacks(StackName=stack_id)["Stacks"][0]
    tags = {t["Key"]: t["Value"] for t in st.get("Tags", [])}
    if (st["StackName"] != "LlmServingStack" or tags.get("Run") != run
            or not re.fullmatch(r"aws-break-[a-z0-9-]+", run)):
        raise ValueError("Wrong lab stack")
    pages = cf.get_paginator("list_stack_resources").paginate(StackName=st["StackId"])
    resources = [i for p in pages for i in p["StackResourceSummaries"]]

    def physical(kind, prefix):
        item, = [r["PhysicalResourceId"] for r in resources if r["ResourceType"] == "AWS::" + kind
                 and r["LogicalResourceId"].startswith(prefix)]
        return item

    logs = session.client("logs")
    cw = session.client("cloudwatch")
    group = physical("Logs::LogGroup", "GatewayLogs")
    fetcher = physical("Logs::LogGroup", "InferenceLogs")
    alb = physical("ElasticLoadBalancingV2::LoadBalancer", "GatewayAlb").split("loadbalancer/")[-1]
    ecs = {"ClusterName": physical("ECS::Cluster", "Cluster").split("/")[-1],
           "ServiceName": physical("ECS::Service", "InferenceService").split("/")[-1]}
    ordered = sorted(reports, key=lambda r: r["started"])
    events = list(log_events(logs, group, "gateway/",
                             ordered[0]["started"] + ordered[0]["aws_offset_s"] - 2,
                             ordered[-1]["ended"] + ordered[-1]["aws_offset_s"] + 2))
    data = {}
    for r in ordered:
        offset = r["aws_offset_s"]
        start, stop, key = r["started"] + offset, r["ended"] + offset, r["trial"]
        if not (st["CreationTime"].timestamp() < start < stop):
            raise ValueError("Unrelated trial window")
        # Trials have a warm-up gap or token issuance between them. Allow for timestamp rounding.
        item = window(events, start, stop + 0.6)
        if key == "E":
            item["fetches"] = [dict(numeric(row, ("bytes", "download_seconds")), finished_s=round(t-start, 3))
                               for t, row in log_events(logs, fetcher, "fetcher/", start, stop)
                               if row.get("event") == "download_complete"]
        if key in ("B", "B-cache", "C"):
            for metric in ("HTTPCode_ELB_504_Count", "HTTPCode_ELB_5XX_Count", "HTTPCode_Target_5XX_Count"):
                item[metric] = metrics(cw, "AWS/ApplicationELB", metric, {"LoadBalancer": alb},
                                       "Sum", start, stop)
        if key.startswith("A"):
            item["cpu_pct"] = metrics(cw, "AWS/ECS", "CPUUtilization", ecs, "Average", start, stop)
        data[key] = item
    return data


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--region", default="us-east-1")
    cli.add_argument("--run", required=True)
    cli.add_argument("--output-dir", type=Path, required=True)
    args = cli.parse_args()
    out = args.output_dir / "observations.json"
    if out.exists():
        cli.error("Telemetry already saved in this directory")
    results = collect(boto3.Session(region_name=args.region), "LlmServingStack",
                      args.run, args.output_dir)
    out.write_text(json.dumps(results, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print("Collected", len(results), "trial windows")

