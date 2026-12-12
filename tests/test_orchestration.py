"""
Tests for serve -> ready -> pipeline_after_ready -> stop orchestration,
readiness probes, and pipeline_sweep expansion/collision handling.

Config-level tests are pure loads; runtime tests spawn real (CPU-only)
processes: `sleep` stands in for the serve process, marker files for
readiness, and small shell scripts for bench tasks.
"""
import os
import signal
import time
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest
import yaml

from pmo.service import ServiceManager


def write_config(tmp_path, config, name="pmo.yml"):
    config_path = tmp_path / name
    config_path.write_text(yaml.safe_dump(config, sort_keys=False))
    return str(config_path)


def write_script(tmp_path, name, body):
    path = tmp_path / name
    path.write_text("#!/usr/bin/env bash\n" + body + "\n")
    return str(path)


def wait_for(cond, timeout=20, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


def wait_exit(pid, timeout=30):
    """Wait for a (child) process to exit and return its exit code."""
    return psutil.Process(pid).wait(timeout=timeout)


def make_serve_scripts(tmp_path, marker, delay=0.3, prefix=""):
    """A fake serve: becomes ready (touches marker) after `delay`, then sleeps."""
    serve = write_script(tmp_path, f"serve{prefix}.sh", f"sleep {delay}\ntouch {marker}\nexec sleep 300")
    ready = write_script(tmp_path, f"ready{prefix}.sh", f"test -f {marker}")
    return serve, ready


class TestOrchestrationConfig:
    """Config expansion: wrapper cmd + `_...__service` sub-task."""

    def test_group_expansion(self, tmp_path):
        config_path = write_config(tmp_path, {
            "bench": {"cmd": "echo bench"},
            "group": {
                "cmd": "exec bash serve.sh",
                "env": {"exp_name": "tp1", "TP": 1},
                "ready": "bash check_ready.sh",
                "ready_timeout": 1200,
                "pipeline_after_ready": ["bench"],
                "stop_after_pipeline": True,
                "pipeline_sleep": 0,
                "pipeline_poll_interval": 1,
                "merge_logs": True,
            },
        })
        m = ServiceManager(config_path=config_path)
        g = m.services["group"]
        assert "orchestrate group" in g["cmd"]
        # orchestration fields stay on the public task for the wrapper
        assert g["ready"] == "bash check_ready.sh"
        assert g["pipeline_after_ready"] == ["bench"]
        sub = m.services["_group__service"]
        assert sub["cmd"] == "exec bash serve.sh"
        assert sub["env"] == {"exp_name": "tp1", "TP": 1}
        assert sub["merge_logs"] is True
        for key in ("ready", "ready_timeout", "pipeline_after_ready",
                    "stop_after_pipeline", "pipeline_sleep", "pipeline_poll_interval"):
            assert key not in sub

    def test_ready_only_group_wrapped(self, tmp_path):
        config_path = write_config(tmp_path, {
            "serve": {"cmd": "exec bash serve.sh", "ready": "bash check_ready.sh"},
        })
        m = ServiceManager(config_path=config_path)
        assert "orchestrate serve" in m.services["serve"]["cmd"]
        assert m.services["_serve__service"]["cmd"] == "exec bash serve.sh"

    def test_ready_url_only_group_wrapped(self, tmp_path):
        config_path = write_config(tmp_path, {
            "serve": {"cmd": "exec bash serve.sh",
                      "ready_url": "http://127.0.0.1:8000/health"},
        })
        m = ServiceManager(config_path=config_path)
        assert "orchestrate serve" in m.services["serve"]["cmd"]

    def test_plain_service_unchanged(self, tmp_path):
        config_path = write_config(tmp_path, {"plain": "echo hello"})
        m = ServiceManager(config_path=config_path)
        assert m.services["plain"]["cmd"] == "echo hello"
        assert "_plain__service" not in m.services

    def test_pipeline_wins_over_orchestration(self, tmp_path):
        config_path = write_config(tmp_path, {
            "a": "echo a",
            "p": {"pipeline": ["a"], "ready": "true"},
        })
        m = ServiceManager(config_path=config_path)
        assert "pipeline" in m.services["p"]["cmd"]
        assert "_p__service" not in m.services

    def test_sweep_collision_extends(self, tmp_path):
        """Two sweeps sharing an extends target must not overwrite sub-tasks."""
        config_path = write_config(tmp_path, {
            "bench": {
                "cmd": "bash bench.sh",
                "env": {"exp_name": "tp1"},
                "pipeline_sweep": {"c": [1, 32], "o": [128, 512]},
            },
            "bench_tp2": {"extends": "bench", "env": {"exp_name": "tp2"}},
        })
        m = ServiceManager(config_path=config_path)
        b1 = m.services["bench"]["pipeline"]
        b2 = m.services["bench_tp2"]["pipeline"]
        assert len(b1) == 4 and len(b2) == 4
        assert not set(b1) & set(b2)
        # cartesian order preserved: (1,128) (1,512) (32,128) (32,512)
        assert b1[0].endswith("c_1_o_128") and b1[-1].endswith("c_32_o_512")
        for s in b1:
            assert m.services[s]["env"]["exp_name"].startswith("tp1_")
        for s in b2:
            assert m.services[s]["env"]["exp_name"].startswith("tp2_")
        assert m.services[b1[0]]["env"]["c"] == "1"
        assert m.services[b1[0]]["env"]["o"] == "128"

    def test_orchestration_members(self, tmp_path):
        config_path = write_config(tmp_path, {
            "bench": {"cmd": "echo b", "pipeline_sweep": {"c": [1, 2]}},
            "group": {
                "cmd": "bash serve.sh",
                "ready": "true",
                "pipeline_after_ready": ["bench"],
            },
            "outer": {"pipeline": ["group"]},
        })
        m = ServiceManager(config_path=config_path)
        assert m._orchestration_members("group") == ["_group__service", "bench"]
        assert m._orchestration_members("bench") == m.services["bench"]["pipeline"]
        assert m._orchestration_members("outer") == ["group"]
        assert m._orchestration_members("_group__service") == []

    def test_dry_run_shows_plan(self, tmp_path):
        config_path = write_config(tmp_path, {
            "bench": {"cmd": "echo bench"},
            "group": {
                "cmd": "exec bash serve.sh",
                "ready": "bash check_ready.sh",
                "ready_timeout": 1200,
                "pipeline_after_ready": ["bench"],
                "stop_after_pipeline": True,
            },
        })
        m = ServiceManager(config_path=config_path)
        with patch("pmo.logs.console.print") as mock_print:
            assert m.start("group", dry_run=True) is True
        printed = " ".join(str(c[0][0]) for c in mock_print.call_args_list if c[0])
        assert "orchestrate group" in printed
        assert "_group__service" in printed
        assert "exec bash serve.sh" in printed
        assert "bash check_ready.sh" in printed
        assert "pipeline_after_ready: bench" in printed
        assert "stop_after_pipeline: True" in printed


class TestOrchestrationRuntime:
    """Real-process orchestration: serve -> ready -> bench -> stop."""

    def _group_config(self, tmp_path, stop_after=True, bench_cmd=None,
                      ready_delay=0.3, extra=None):
        marker = tmp_path / "ready_marker"
        serve, ready = make_serve_scripts(tmp_path, marker, delay=ready_delay)
        results = tmp_path / "results.txt"
        if bench_cmd is None:
            bench = write_script(tmp_path, "bench.sh", f'echo "done" >> {results}')
            bench_cmd = f"bash {bench}"
        config = {
            "bench": {"cmd": bench_cmd, "merge_logs": True},
            "group": {
                "cmd": f"bash {serve}",
                "ready": f"bash {ready}",
                "ready_timeout": 15,
                "ready_poll_interval": 0.1,
                "pipeline_after_ready": ["bench"],
                "stop_after_pipeline": stop_after,
                "pipeline_sleep": 0,
                "pipeline_poll_interval": 0.2,
                "merge_logs": True,
            },
        }
        if extra:
            config.update(extra)
        config_path = write_config(tmp_path, config)
        return ServiceManager(config_path=config_path), marker, results

    def test_serve_ready_bench_stop(self, tmp_path):
        m, marker, results = self._group_config(tmp_path, stop_after=True)
        try:
            assert m.start("group")
            pid = m.get_service_pid("group")
            assert pid is not None
            code = wait_exit(pid, timeout=30)
            assert code == 0
            assert marker.exists()
            assert results.exists() and "done" in results.read_text()
            # service stopped after pipeline; wrapper gone
            assert not m.is_alive("_group__service")
            assert not m.is_running("group")
            # orchestration log + real service log both exist
            assert (m.log_dir / "group.log").exists()
            assert (m.log_dir / "_group__service.log").exists()
            orch_log = (m.log_dir / "group.log").read_text()
            assert "ready after" in orch_log
            assert "pipeline done, service stopped" in orch_log
        finally:
            m.stop("group")

    def test_keep_service_after_pipeline(self, tmp_path):
        m, marker, results = self._group_config(tmp_path, stop_after=False)
        try:
            assert m.start("group")
            pid = m.get_service_pid("group")
            # bench completes but the service (and wrapper) stay alive
            assert wait_for(lambda: results.exists(), timeout=20)
            time.sleep(0.5)
            assert m.is_alive("_group__service")
            assert m.is_running("group")
            assert "Keeping" in (m.log_dir / "group.log").read_text()
            # manual stop of the public name stops the whole group
            assert m.stop("group")
            assert wait_for(lambda: not m.is_alive("_group__service"), timeout=15)
            assert wait_exit(pid, timeout=15) in (130, -15, 0, None)
        finally:
            m.stop("group")

    def test_ready_timeout_stops_service(self, tmp_path):
        marker = tmp_path / "never"
        serve = write_script(tmp_path, "serve.sh", "exec sleep 300")
        config_path = write_config(tmp_path, {
            "group": {
                "cmd": f"bash {serve}",
                "ready": "false",
                "ready_timeout": 1,
                "ready_poll_interval": 0.1,
                "merge_logs": True,
            },
        })
        m = ServiceManager(config_path=config_path)
        try:
            assert m.start("group")
            pid = m.get_service_pid("group")
            code = wait_exit(pid, timeout=20)
            assert code != 0
            assert not m.is_alive("_group__service")
            assert "not ready within" in (m.log_dir / "group.log").read_text()
        finally:
            m.stop("group")

    def test_service_dies_before_ready(self, tmp_path):
        serve = write_script(tmp_path, "serve.sh", "sleep 0.3")
        config_path = write_config(tmp_path, {
            "group": {
                "cmd": f"bash {serve}",
                "ready": "false",
                "ready_timeout": 60,
                "ready_poll_interval": 0.1,
                "merge_logs": True,
            },
        })
        m = ServiceManager(config_path=config_path)
        try:
            assert m.start("group")
            pid = m.get_service_pid("group")
            start = time.time()
            code = wait_exit(pid, timeout=20)
            # detected the death instead of waiting the full 60s timeout
            assert code != 0
            assert time.time() - start < 15
            assert "exited before becoming ready" in (m.log_dir / "group.log").read_text()
        finally:
            m.stop("group")

    def test_sweep_matrix_sequential(self, tmp_path):
        marker = tmp_path / "ready_marker"
        serve, ready = make_serve_scripts(tmp_path, marker)
        results = tmp_path / "results.txt"
        bench = write_script(
            tmp_path, "bench.sh",
            f'echo "${{bench_concurrency}} ${{bench_outlen}}" >> {results}\nsleep 0.2',
        )
        config_path = write_config(tmp_path, {
            "bench": {
                "cmd": f"bash {bench}",
                "env": {"exp_name": "tp1"},
                "pipeline_sweep": {"bench_concurrency": [1, 32], "bench_outlen": [128, 512]},
                "pipeline_sleep": 0,
                "pipeline_poll_interval": 0.2,
                "merge_logs": True,
            },
            "group": {
                "cmd": f"bash {serve}",
                "ready": f"bash {ready}",
                "ready_timeout": 15,
                "ready_poll_interval": 0.1,
                "pipeline_after_ready": ["bench"],
                "stop_after_pipeline": True,
                "pipeline_sleep": 0,
                "pipeline_poll_interval": 0.2,
                "merge_logs": True,
            },
        })
        m = ServiceManager(config_path=config_path)
        try:
            assert m.start("group")
            pid = m.get_service_pid("group")
            code = wait_exit(pid, timeout=60)
            assert code == 0
            lines = results.read_text().splitlines()
            assert lines == ["1 128", "1 512", "32 128", "32 512"]
            # one log per setting, plus the service log
            for sub in m.services["bench"]["pipeline"]:
                assert (m.log_dir / f"{sub}.log").exists(), sub
            assert not m.is_alive("_group__service")
        finally:
            m.stop("group")

    def test_failed_bench_aborts_and_stops(self, tmp_path):
        marker = tmp_path / "ready_marker"
        serve, ready = make_serve_scripts(tmp_path, marker)
        after_marker = tmp_path / "after_ran"
        config_path = write_config(tmp_path, {
            "fail_bench": {"cmd": "exit 3"},
            "after_bench": {"cmd": f"touch {after_marker}"},
            "group": {
                "cmd": f"bash {serve}",
                "ready": f"bash {ready}",
                "ready_timeout": 15,
                "ready_poll_interval": 0.1,
                "pipeline_after_ready": ["fail_bench", "after_bench"],
                "stop_after_pipeline": True,
                "pipeline_sleep": 0,
                "pipeline_poll_interval": 0.2,
                "merge_logs": True,
            },
        })
        m = ServiceManager(config_path=config_path)
        try:
            assert m.start("group")
            pid = m.get_service_pid("group")
            code = wait_exit(pid, timeout=30)
            assert code != 0
            assert not after_marker.exists(), "sequence must abort after failure"
            assert not m.is_alive("_group__service")
            assert "exited with code 3" in (m.log_dir / "group.log").read_text()
        finally:
            m.stop("group")

    def test_pipeline_nonzero_abort(self, tmp_path):
        """Plain pipeline: a non-zero task aborts the remaining sequence."""
        after_marker = tmp_path / "after_ran"
        config_path = write_config(tmp_path, {
            "fail": {"cmd": "exit 3"},
            "after": {"cmd": f"touch {after_marker}"},
            "seq": {"pipeline": ["fail", "after"],
                    "pipeline_sleep": 0, "pipeline_poll_interval": 0.2,
                    "merge_logs": True},
        })
        m = ServiceManager(config_path=config_path)
        try:
            assert m.start("seq")
            pid = m.get_service_pid("seq")
            code = wait_exit(pid, timeout=20)
            assert code != 0
            assert not after_marker.exists()
        finally:
            m.stop("seq")

    def test_outer_pipeline_aborts_on_manual_stop(self, tmp_path):
        """Stopping one group aborts the outer experiments pipeline."""
        marker_a = tmp_path / "ready_a"
        marker_b = tmp_path / "ready_b"
        serve_a, ready_a = make_serve_scripts(tmp_path, marker_a, prefix="_a")
        serve_b, ready_b = make_serve_scripts(tmp_path, marker_b, prefix="_b")
        long_bench = write_script(tmp_path, "long_bench.sh", "exec sleep 300")
        config_path = write_config(tmp_path, {
            "bench_long": {"cmd": f"bash {long_bench}"},
            "group_a": {
                "cmd": f"bash {serve_a}",
                "ready": f"bash {ready_a}",
                "ready_timeout": 15,
                "ready_poll_interval": 0.1,
                "pipeline_after_ready": ["bench_long"],
                "stop_after_pipeline": True,
                "pipeline_sleep": 0,
                "pipeline_poll_interval": 0.2,
                "merge_logs": True,
            },
            "group_b": {
                "cmd": f"bash {serve_b}",
                "ready": f"bash {ready_b}",
                "ready_timeout": 15,
                "ready_poll_interval": 0.1,
                "pipeline_after_ready": ["bench_long"],
                "stop_after_pipeline": True,
                "pipeline_sleep": 0,
                "pipeline_poll_interval": 0.2,
                "merge_logs": True,
            },
            "experiments": {
                "pipeline": ["group_a", "group_b"],
                "pipeline_sleep": 0,
                "pipeline_poll_interval": 0.2,
                "merge_logs": True,
            },
        })
        m = ServiceManager(config_path=config_path)
        try:
            assert m.start("experiments")
            outer_pid = m.get_service_pid("experiments")
            # wait until group A is serving and its long bench is running
            assert wait_for(lambda: marker_a.exists() and m.is_running("bench_long"), timeout=20)
            # manual stop of the public group name
            assert m.stop("group_a")
            code = wait_exit(outer_pid, timeout=30)
            assert code != 0, "outer pipeline must abort after a stopped group"
            assert not marker_b.exists(), "group B must never start"
            assert not m.is_alive("_group_a__service")
            assert not m.is_alive("_group_b__service")
            assert not m.is_running("bench_long")
        finally:
            m.stop("experiments")
            m.stop("group_a")
            m.stop("group_b")

    def test_bench_inherits_group_env(self, tmp_path):
        """After-ready tasks inherit the serve group's env (host/port/model)."""
        marker = tmp_path / "ready_marker"
        serve, ready = make_serve_scripts(tmp_path, marker)
        results = tmp_path / "results.txt"
        bench = write_script(tmp_path, "bench.sh", f'echo "$host:$port:$model" >> {results}')
        config_path = write_config(tmp_path, {
            "bench": {"cmd": f"bash {bench}"},
            "group": {
                "cmd": f"bash {serve}",
                "env": {"host": "127.0.0.1", "port": 8123, "model": "demo-model"},
                "ready": f"bash {ready}",
                "ready_timeout": 15,
                "ready_poll_interval": 0.1,
                "pipeline_after_ready": ["bench"],
                "stop_after_pipeline": True,
                "pipeline_sleep": 0,
                "pipeline_poll_interval": 0.2,
            },
        })
        m = ServiceManager(config_path=config_path)
        try:
            assert m.start("group")
            pid = m.get_service_pid("group")
            assert wait_exit(pid, timeout=30) == 0
            assert results.read_text().strip() == "127.0.0.1:8123:demo-model"
        finally:
            m.stop("group")

    def test_stop_cleans_orphaned_service(self, tmp_path):
        """SIGKILLed wrapper: stopping the public name still reaps the service."""
        m, marker, results = self._group_config(tmp_path, stop_after=False)
        try:
            assert m.start("group")
            pid = m.get_service_pid("group")
            assert wait_for(lambda: results.exists(), timeout=20)
            assert wait_for(lambda: "Keeping" in (m.log_dir / "group.log").read_text(), timeout=10)
            # kill the wrapper hard, bypassing its cleanup handler
            os.kill(pid, signal.SIGKILL)
            wait_exit(pid, timeout=10)
            assert m.is_alive("_group__service"), "service orphaned but alive"
            assert m.stop("group")
            assert wait_for(lambda: not m.is_alive("_group__service"), timeout=15)
        finally:
            m.stop("group")
