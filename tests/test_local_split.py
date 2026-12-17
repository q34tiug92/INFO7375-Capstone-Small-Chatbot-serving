"""Native pool planning and lifecycle tests, with no real ports or containers."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import run_local as local


@pytest.mark.parametrize("overrides", [
    {"INFERENCE_SLOTS": "0"},
    {"INFERENCE_CTX": "8193"},
    {"INFERENCE_CTX": "0"},
    {"DEDICATED_LONG_SLOTS": "-1"},
    {"DEDICATED_LONG_SLOTS": "4"},
    {"INFERENCE_URL": "https://external.invalid"},
    {"LONG_INFERENCE_URL": "http://127.0.0.1:8081"},
    {"DEDICATED_LONG_SLOTS": "1", "LONG_INFERENCE_URL": "http://127.0.0.1:8080"},
    {"DEDICATED_LONG_SLOTS": "1", "LONG_INFERENCE_URL": "http://other.invalid:8081"},
])
def test_invalid_pool_configuration(overrides):
    env = dict(INFERENCE_SLOTS="4", INFERENCE_CTX="8192", INFERENCE_URL="http://127.0.0.1:8080")
    with pytest.raises(ValueError):
        local._inference_pools({**env, **overrides})


@pytest.fixture
def runner(tmp_path, monkeypatch):
    (tmp_path / ".local").mkdir()
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "Qwen3.5-2B-Q4_K_M.gguf").touch()
    local_socket = Mock()
    probe = Mock()
    unauthorized = SimpleNamespace(status_code=401)
    warmup = Mock()
    warmup.json.return_value = {"choices": [{"message": {"content": "OK"}}],
                                "usage": {"prompt_tokens": 2830, "completion_tokens": 2}}
    probe.post.side_effect = [unauthorized, unauthorized, warmup]
    monkeypatch.delenv("LONG_POOL_WARMUP", raising=False)
    children = []

    def spawn(cmd, *, env, **kwargs):
        child = SimpleNamespace(cmd=cmd, env=env.copy(), stopped=False)
        children.append(child)
        return child

    monkeypatch.delenv("LONG_INFERENCE_URL", raising=False)
    monkeypatch.delenv("DEDICATED_LONG_SLOTS", raising=False)
    monkeypatch.setattr(local, "ROOT", tmp_path)
    monkeypatch.setattr(local, "local_auth", SimpleNamespace(main=Mock()))
    monkeypatch.setattr(local, "shutil", SimpleNamespace(which=lambda _: True))
    monkeypatch.setattr(local, "socket", SimpleNamespace(socket=lambda: nullcontext(local_socket)))
    monkeypatch.setattr(local, "httpx", SimpleNamespace(Client=lambda **kw: nullcontext(probe)))
    monkeypatch.setattr(local, "subprocess", SimpleNamespace(Popen=spawn, DEVNULL=None, STDOUT=None))
    monkeypatch.setattr(local, "local_dynamodb", lambda: nullcontext("local-db"))
    monkeypatch.setattr(local, "local_redis", lambda: nullcontext("local-redis"))
    monkeypatch.setattr(local, "wait_ready", lambda process, port: None)
    monkeypatch.setattr(local, "stop", lambda process: setattr(process, "stopped", True))
    return children, local_socket, probe


@pytest.mark.parametrize("settings, pools", [
    ({}, [(8080, 4, 8192)]),
    ({"DEDICATED_LONG_SLOTS": "1", "INFERENCE_CTX": "16384"}, [(8080, 3, 12288), (8081, 1, 4096)]),
])
def test_gateway_and_models_agree_on_capacity(runner, settings, pools):
    children, sock, probe = runner
    models = []
    with local.stack(settings=settings, on_model_ready=models.append) as gateway:
        assert children == [*models, gateway]
        assert len(models) == len(pools)
        assert gateway.env["INFERENCE_SLOTS"] == "4"
        assert gateway.env["INFERENCE_CTX"] == str(sum(c for _, _, c in pools))
        expected_url = "http://127.0.0.1:8081" if len(pools) == 2 else None
        assert gateway.env.get("LONG_INFERENCE_URL") == expected_url
        assert gateway.env["LLAMA_API_KEY"]
        assert sock.bind.call_args_list[0].args[0] == ("127.0.0.1", 8000)
        for i, (port, slots, context) in enumerate(pools):
            child = models[i]
            assert child.env["LLAMA_API_KEY"] == gateway.env["LLAMA_API_KEY"]
            assert child.env["LLAMA_API_KEY"] not in child.cmd
            for key, value in (("--parallel", slots), ("--ctx-size", context),
                               ("--port", port), ("--host", "127.0.0.1")):
                assert child.cmd[child.cmd.index(key) + 1] == str(value)
            assert sock.bind.call_args_list[i + 1].args[0] == ("127.0.0.1", port)
            assert probe.post.call_args_list[i].args == (f"http://127.0.0.1:{port}/v1/chat/completions",)
    assert all(child.stopped for child in children)


def test_unsafe_long_pool_stops_all_started_servers(runner):
    children, _, probe = runner
    probe.post.side_effect = [SimpleNamespace(status_code=401), SimpleNamespace(status_code=200)]
    with pytest.raises(SystemExit, match="8081"):
        with local.stack(settings={"DEDICATED_LONG_SLOTS": "1"}):
            pytest.fail("Gateway started without an authenticated long pool")
    assert len(children) == 2 and all(child.stopped for child in children)


def test_busy_long_port_aborts_before_auth_and_before_spawn(runner):
    children, sock, _ = runner
    sock.bind.side_effect = [None, None, OSError("busy")]
    with pytest.raises(SystemExit, match="8081"):
        with local.stack(settings={"DEDICATED_LONG_SLOTS": "1"}):
            pytest.fail("Started while the long port was busy")
    assert not children
    local.local_auth.main.assert_not_called()


@pytest.mark.core
def test_long_warmup_precedes_gateway_and_reports_only_counts(runner):
    children, _, probe = runner
    metrics = []

    def ready(row):
        assert len(children) == 2
        metrics.append(row)

    with local.stack(settings={"INFERENCE_CTX": "16384", "DEDICATED_LONG_SLOTS": "1"},
                     on_long_warmup=ready) as gateway:
        assert len(metrics) == 1 and metrics[0]["elapsed_s"] >= 0
        assert metrics[0] == dict(input_tokens=2830, output_tokens=2, elapsed_s=metrics[0]["elapsed_s"])
        args = probe.post.call_args
        assert args.args == ("http://127.0.0.1:8081/v1/chat/completions",)
        assert args.kwargs["headers"] == {"Authorization": "Bearer " + gateway.env["LLAMA_API_KEY"]}
        assert args.kwargs["timeout"] == 120
        body = args.kwargs["json"]
        assert body["messages"][0]["content"].count("word ") == 2800
        assert body["max_tokens"] == 8 and body["chat_template_kwargs"] == {"enable_thinking": False}


@pytest.mark.parametrize("settings, calls", [
    ({}, 1),
    ({"DEDICATED_LONG_SLOTS": "1", "LONG_POOL_WARMUP": "false"}, 2),
    ({"DEDICATED_LONG_SLOTS": "1", "INFERENCE_CTX": "3072"}, 2),
])
def test_skip_warmup(runner, settings, calls):
    _, _, probe = runner
    ready = Mock()
    with local.stack(settings=settings, on_long_warmup=ready):
        ready.assert_not_called()
        assert probe.post.call_count == calls


def test_missing_warmup_content_stops_models(runner):
    children, _, probe = runner
    empty = Mock()
    empty.json.return_value = {"choices": [{"message": {"content": ""}}],
                               "usage": {"prompt_tokens": 1800, "completion_tokens": 8}}
    probe.post.side_effect = [SimpleNamespace(status_code=401)] * 2 + [empty]
    with pytest.raises(SystemExit, match="warmup"):
        with local.stack(settings={"DEDICATED_LONG_SLOTS": "1"}):
            pytest.fail("Gateway started with a failed warmup")
    assert len(children) == 2 and all(child.stopped for child in children)
    assert probe.post.call_args.kwargs["json"]["messages"][0]["content"].count("word ") == 2048 - 128


@pytest.mark.parametrize("flags,settings", [
    ([], {}),
    (["--thinking"], {"ENABLE_THINKING": "true"}),
    (["--split-long"], {"INFERENCE_CTX": "16384", "DEDICATED_LONG_SLOTS": "1"}),
    (["--split-long", "--thinking"],
     {"INFERENCE_CTX": "16384", "DEDICATED_LONG_SLOTS": "1", "ENABLE_THINKING": "true"}),
    (["--split-long", "--short-gpu", "Vulkan0"],
     {"INFERENCE_CTX": "16384", "DEDICATED_LONG_SLOTS": "1", "SHORT_POOL_GPU": "Vulkan0"}),
])
def test_native_cli(monkeypatch, flags, settings):
    launch = Mock(return_value=nullcontext(SimpleNamespace(wait=lambda: 0)))
    monkeypatch.setattr(local, "stack", launch)
    monkeypatch.setattr(local.sys, "argv", ["run_local.py", *flags])
    assert local.main() == 0
    launch.assert_called_once_with(settings=settings)


def test_hybrid_keeps_long_prefill_off_short_device(runner):
    children, _, _ = runner
    with local.stack(settings={"DEDICATED_LONG_SLOTS": "1", "SHORT_POOL_GPU": "Vulkan0"}):
        short, long, gateway = children
        for process, device, layers in ((short, "Vulkan0", "all"), (long, "none", "0")):
            assert process.cmd[process.cmd.index("--device") + 1] == device
            assert process.cmd[process.cmd.index("--gpu-layers") + 1] == layers
        assert gateway.env["INFERENCE_SLOTS"] == "4"


@pytest.mark.parametrize("name", ["--help", "Vulkan0,Vulkan1", "none", "Vulkan0 --temp 0"])
def test_only_one_accelerator_name(name):
    with pytest.raises(ValueError, match="SHORT_POOL_GPU"):
        local._inference_pools({"INFERENCE_SLOTS": "4", "INFERENCE_CTX": "16384",
                                "INFERENCE_URL": "http://127.0.0.1:8080",
                                "DEDICATED_LONG_SLOTS": "1", "SHORT_POOL_GPU": name})
