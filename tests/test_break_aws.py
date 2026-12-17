"""Local checks for the AWS-only status, isolation and cleanup logic."""
import asyncio
from types import SimpleNamespace

import pytest

import break_aws as lab
from break_aws_metrics import metrics, window


def test_derive_live_settings_from_course():
    teacher = lab.course_module()
    assert lab.expected("A1-low", teacher)["GLOBAL_CONCURRENCY"] == "1"
    assert lab.expected("A4-high", teacher)["INFERENCE_SLOTS"] == "4"
    assert lab.expected("B-cache", teacher)["INFERENCE_CTX"] == "16384"
    assert lab.expected("F", teacher)["ENABLE_THINKING"] == "true"
    assert lab.expected("D", teacher)["SAFETY_MODE"] == "input_output"


@pytest.mark.core
def test_reject_other_stack_before_resource_change():
    runner = object.__new__(lab.Lab)
    runner.run = "aws-break-test"
    runner.stack = "LlmServingStack"
    stack = dict(StackId="current", StackStatus="CREATE_COMPLETE", Tags=[dict(Key="Run", Value="old")])
    runner.cf = SimpleNamespace(describe_stacks=lambda **kwargs: {"Stacks": [stack]})
    with pytest.raises(RuntimeError, match="Unexpected stack"):
        runner.set_idle("15")
    stack["Tags"][0]["Value"] = runner.run
    runner.stack_id = "previous"
    with pytest.raises(RuntimeError, match="Unexpected stack"):
        runner.scale(2)


def test_timeout_restored_if_course_c_raises(monkeypatch):
    runner = object.__new__(lab.Lab)
    runner.teacher = lab.course_module()
    runner.auth = ()
    runner.verify = lambda trial: {}
    runner.clock_offset = lambda: 0
    runner.idle = lambda: "60"
    changes = []
    runner.set_idle = changes.append
    monkeypatch.setattr(lab.measure_aws, "get_tokens", lambda: [])
    monkeypatch.setattr(lab, "time", SimpleNamespace(sleep=lambda _: None, time=lambda: 1234))

    async def failed(*args):
        raise TimeoutError()

    runner.traffic = failed
    with pytest.raises(TimeoutError):
        runner.execute("C")
    assert changes == ["15", "60"]


@pytest.mark.parametrize("exception", [False, True])
def test_rollback_second_task_even_on_health_failure(exception):
    runner = object.__new__(lab.Lab)
    changes = []
    runner.scale = changes.append

    def health(_):
        if exception:
            raise RuntimeError("unavailable")
        return {"initial", "additional"}

    runner.healthy = health
    experiment = runner.scale_trial("group", {"initial"}, lab.time.monotonic() - 31)
    if exception:
        with pytest.raises(RuntimeError, match="unavailable"):
            asyncio.run(experiment)
    else:
        result = asyncio.run(experiment)
        assert result["second_healthy_s"] is not None
        assert result["samples"][0]["healthy"] == 2
    assert changes == [2, 1]


def test_collect_numeric_only_and_exclude_neighbouring_request():
    events = [(7, {"event": "request_complete", "status": 200}),
              (12, {"SlotsBusy": 1, "RequestsQueued": 0}),
              (13, {"ts": 12.5, "event": "request_complete", "status": 502, "user_id": "private",
                    "text": "private", "thinking_tokens": None, "output_tokens": 200}),
              (18, {"event": "request_complete", "status": 200})]
    result = window(events, 10, 18)
    assert result["statuses"] == {502: 1}
    assert result["completions"][0]["thinking_tokens"] is None
    assert result["queued_max"] == 0 and result["busy_max"] == 1
    assert "private" not in str(result)
    assert window([], 1, 10)["queued_max"] is None


def test_report_partial_cpu_minutes_as_partial():
    def get_metric_statistics(**options):
        assert options["Period"] == 60
        return {"Datapoints": [{"Timestamp": options["StartTime"], "Average": 40}]}

    result = metrics(SimpleNamespace(get_metric_statistics=get_metric_statistics),
                     "AWS/ECS", "CPUUtilization", {}, "Average", 128, 220)
    assert result == [{"minute_s": -8.0, "value": 40, "overlap_s": 52.0}]

