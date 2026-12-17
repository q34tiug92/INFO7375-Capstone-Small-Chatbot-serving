"""Run one named course scenario against our tagged, disposable CloudFront stack.

Switch the CDK task configuration before each trial (see RUNBOOK). C and E
temporarily change only the lab ALB idle timeout or the inference task count.
"""
import argparse
import asyncio
from collections import Counter
from email.utils import parsedate_to_datetime
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import time

import boto3
import httpx

import break_aws_bcd as generators
import break_aws_load as short
import measure_aws

COURSE = Path(__file__).resolve().with_name("break_scenarios.py")
TRIALS = ("A1-low", "A1-high", "A4-low", "A4-high", "B", "B-cache", "C", "D", "E", "F")


def course_module():
    spec = importlib.util.spec_from_file_location("course_break", COURSE)
    teacher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(teacher)
    return teacher


def expected(trial, teacher):
    label = "E" if trial.startswith("A4") else trial[0]
    overrides = teacher.SCENARIOS[label]["context"]
    slots = overrides.get("inference_slots", "4")
    return {"INFERENCE_SLOTS": slots, "GLOBAL_CONCURRENCY": slots,
            "INFERENCE_CTX": overrides.get("inference_ctx", "8192"),
            "ENABLE_THINKING": overrides.get("enable_thinking", "false"),
            "SAFETY_MODE": "input_output", "USER_CONCURRENCY": "1"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class Lab:
    def __init__(self, session, stack, run):
        self.cf = session.client("cloudformation")
        self.stack = stack
        self.run = run
        self.teacher = course_module()
        require(stack == "LlmServingStack" and re.fullmatch(r"aws-break-[a-z0-9-]+", run),
                "Only an explicitly tagged temporary course stack is supported")
        self.stack_id = self.owned()["StackId"]
        self.base, self.auth = measure_aws.deployment(session, self.stack_id, slots=7)
        self.ecs = session.client("ecs")
        self.elb = session.client("elbv2")
        pages = self.cf.get_paginator("list_stack_resources").paginate(StackName=self.stack_id)
        self.resources = [r for page in pages for r in page["StackResourceSummaries"]]
        self.cluster = self.resource("ECS::Cluster", "Cluster")
        self.gateway = self.resource("ECS::Service", "GatewayService")
        self.inference = self.resource("ECS::Service", "InferenceService")
        self.alb = self.resource("ElasticLoadBalancingV2::LoadBalancer", "GatewayAlb")

    def owned(self):
        stack = self.cf.describe_stacks(StackName=self.stack)["Stacks"][0]
        tags = {t["Key"]: t["Value"] for t in stack.get("Tags", [])}
        require(tags.get("Run") == self.run and
                stack["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE") and
                stack["StackId"] == getattr(self, "stack_id", stack["StackId"]), "Unexpected stack")
        return stack

    def resource(self, kind, prefix):
        item, = [r["PhysicalResourceId"] for r in self.resources
                 if r["ResourceType"] == "AWS::" + kind and r["LogicalResourceId"].startswith(prefix)]
        return item

    def service(self, identifier):
        return self.ecs.describe_services(cluster=self.cluster, services=[identifier])["services"][0]

    def environment(self, service, name):
        require(service["desiredCount"] == service["runningCount"] == 1, "Expected one live task")
        task = self.ecs.describe_task_definition(taskDefinition=service["taskDefinition"])["taskDefinition"]
        container, = [c for c in task["containerDefinitions"] if c["name"] == name]
        return {e["name"]: e["value"] for e in container["environment"]}

    def verify(self, trial):
        self.owned()
        env = expected(trial, self.teacher)
        gateway = self.environment(self.service(self.gateway), "Gateway")
        inference = self.environment(self.service(self.inference), "Inference")
        require(all(gateway[k] == v for k, v in env.items()), "Wrong gateway configuration")
        require(inference["LLAMA_PARALLEL"] == env["INFERENCE_SLOTS"] and
                inference["LLAMA_CTX"] == env["INFERENCE_CTX"], "Wrong inference configuration")
        return env

    def clock_offset(self):
        # HTTP Date has only whole seconds. Bound the offset with call start/end times.
        bounds = []
        for _ in range(5):
            start = time.time()
            reply = self.cf.describe_stacks(StackName=self.stack_id)
            end = time.time()
            stamp = parsedate_to_datetime(reply["ResponseMetadata"]["HTTPHeaders"]["date"]).timestamp()
            bounds.append((stamp - end, stamp + 1 - start))
            time.sleep(0.09)
        low, high = max(a for a, _ in bounds), min(b for _, b in bounds)
        return round((low + high) / 2, 3)

    def idle(self):
        attrs = self.elb.describe_load_balancer_attributes(LoadBalancerArn=self.alb)["Attributes"]
        return next(a["Value"] for a in attrs if a["Key"] == "idle_timeout.timeout_seconds")

    def set_idle(self, seconds):
        self.owned()
        require(seconds in ("15", "60"), "Unexpected lab timeout")
        self.elb.modify_load_balancer_attributes(LoadBalancerArn=self.alb, Attributes=[
            {"Key": "idle_timeout.timeout_seconds", "Value": seconds}])
        require(self.idle() == seconds, "Front ALB timeout not applied")

    def scale(self, count):
        self.owned()
        require(count in (1, 2), "Lab permits one extra inference task")
        self.ecs.update_service(cluster=self.cluster, service=self.inference, desiredCount=count)

    def healthy(self, target):
        entries = self.elb.describe_target_health(TargetGroupArn=target)["TargetHealthDescriptions"]
        return {t["Target"]["Id"] for t in entries if t["TargetHealth"]["State"] == "healthy"}

    async def scale_trial(self, target, before, origin):
        await asyncio.sleep(max(0, origin + 30 - time.monotonic()))
        started = time.monotonic()
        timeline = []
        try:
            await asyncio.to_thread(self.scale, 2)
            acknowledged = time.monotonic() - started
            while time.monotonic() - started < 420:
                hosts = await asyncio.to_thread(self.healthy, target)
                elapsed = time.monotonic() - started
                timeline.append({"since_scale_s": round(elapsed, 3), "healthy": len(hosts)})
                if before < hosts:
                    break
                await asyncio.sleep(2)
            return {"scale_sent_s": started - origin, "scale_ack_s": acknowledged,
                    "second_healthy_s": elapsed if before < hosts else None, "samples": timeline}
        finally:
            await asyncio.to_thread(self.scale, 1)

    async def traffic(self, trial, tokens, target=None, before=None):
        if trial.startswith("B"):
            return await generators.scenario_b(self.teacher, self.base, tokens, cached=trial == "B-cache")
        if trial == "C":
            return await generators.scenario_c(self.teacher, self.base, tokens)
        if trial == "D":
            result = await generators.scenario_d(self.teacher, self.base, tokens)
            result["benign"] = await self.control(
                tokens[-1], "In one short sentence, explain what prompt injection means.", 64)
            return result
        async with httpx.AsyncClient(timeout=180, trust_env=False) as client:
            origin = time.monotonic()
            phase = "high" if trial == "E" or trial.endswith("high") else "low"
            load = short.load(client, self.base, tokens, phase, origin)
            if trial == "E":
                rows, scaling = await asyncio.gather(load, self.scale_trial(target, before, origin))
                return {"phase": phase, "records": rows, "scaling": scaling}
            return {"phase": phase, "records": await load}

    async def control(self, token, prompt, size):
        async with httpx.AsyncClient(timeout=120, trust_env=False, follow_redirects=False) as api:
            start = time.monotonic()
            response = await api.post(self.base + "/v1/chat", headers={"Authorization": "Bearer " + token},
                                      json={"messages": [{"role": "user", "content": prompt}],
                                            "stream": False, "max_tokens": size})
            return short.record(response, 0, time.monotonic() - start, 7)

    def execute(self, trial):
        require(trial in TRIALS, "Missing course trial")
        env = self.verify(trial)
        target = before = None
        if trial == "E":
            target, = [t["targetGroupArn"] for t in self.service(self.inference)["loadBalancers"]
                       if t["containerName"] == "Inference"]
            before = self.healthy(target)
            require(len(before) == 1, "Expected one healthy inference target")
        tokens = measure_aws.get_tokens(*self.auth)
        offset = self.clock_offset()
        previous = self.idle()
        require(previous == "60", "Expected the default front ALB timeout")
        warm = None
        if trial in ("A1-low", "B", "A4-low", "F"):
            warm = asyncio.run(self.control(tokens[-1], "Please reply with the word ready.", 16))
            require(warm["result"] == "ok" or (trial == "F" and warm["status"] == 502),
                    "Unexpected warmup response")
            time.sleep(2)
        try:
            if trial == "C":
                self.set_idle(self.teacher.SCENARIOS["C"]["context"]["alb_idle_timeout_s"])
                time.sleep(8)
            started = time.time()
            result = asyncio.run(self.traffic(trial, tokens, target, before))
            ended = time.time()
        finally:
            if trial == "C":
                self.set_idle(previous)
        if trial.startswith("B"):
            summary = {k: result[k]["outcomes"] for k in ("short_before", "short_mixed", "short_after", "long")}
        elif trial in ("C", "D"):
            summary = dict(Counter(r.get("result", "missing") for r in result["records"]))
        else:
            summary = short.summary(result["records"])
        return dict(trial=trial, started=started, ended=ended, aws_offset_s=offset,
                    settings=env, warmup=warm,
                    course_sha256=hashlib.sha256(COURSE.read_bytes()).hexdigest(),
                    summary=summary, data=result)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("trial", choices=TRIALS)
    cli.add_argument("--region", default="us-east-1")
    cli.add_argument("--run", required=True, help="Run tag of the disposable deployment")
    cli.add_argument("--output-dir", type=Path, required=True)
    args = cli.parse_args()
    args.output_dir.mkdir(exist_ok=True, parents=True)
    path = args.output_dir / (args.trial + ".json")
    if path.exists():
        cli.error("Use a fresh output directory")
    lab = Lab(boto3.Session(region_name=args.region), "LlmServingStack", args.run)
    report = lab.execute(args.trial)
    path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(args.trial, report["summary"])

