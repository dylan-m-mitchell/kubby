"""Tests for `kubby.service.KubbyService` — the UI-agnostic domain layer.

Everything here runs against fakes: no minikube, no kubectl, no podman, no
network. The point is to pin the behaviors the TUI will lean on — the
single-job lock, callback ordering, and the "completion always fires"
contract. Tool installation is gone, so there is nothing here that elevates.
"""
from __future__ import annotations

import io
import json
import subprocess
import threading

import pytest

from kubby import service as service_mod
from kubby.cluster import ResourceRef
from kubby.service import KubbyService


# ---------------------------------------------------------------------------
# helpers / fakes
# ---------------------------------------------------------------------------


def collect():
    """Return (on_log, on_job_done) recorders."""
    lines: list[str] = []
    payloads: list[dict] = []
    return lines, payloads, (lines.append), (payloads.append)


class FakeProc:
    """Configurable `subprocess.Popen` stand-in.

    ``block`` (an Event) makes ``wait(timeout=...)`` park until released, so
    a test can observe the job as "still running".
    """

    def __init__(
        self,
        stdout: str = "",
        stderr: str = "",
        rc: int = 0,
        block: threading.Event | None = None,
    ) -> None:
        self.stdout = io.StringIO(stdout)
        self.stderr = io.StringIO(stderr)
        self.rc = rc
        self.block = block
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        if self.block is not None:
            ok = self.block.wait(30 if timeout is None else min(timeout, 30))
            if not ok:
                raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0)
        return self.rc

    def kill(self) -> None:
        self.killed = True
        if self.block is not None:
            self.block.set()


class HangingProc(FakeProc):
    """`wait(timeout=...)` always times out; `wait()` after kill returns."""

    def __init__(self) -> None:
        super().__init__()
        self._waits = 0

    def wait(self, timeout: float | None = None) -> int:
        if timeout is not None:
            self._waits += 1
            raise subprocess.TimeoutExpired(cmd="minikube", timeout=timeout)
        return 0


def start_blocking_job(svc: KubbyService, monkeypatch, action="start"):
    """Start a minikube job that stays alive until the returned Event is set."""
    release = threading.Event()
    proc = FakeProc(stdout="line one\nline two\n", block=release)
    monkeypatch.setattr(service_mod.subprocess, "Popen", lambda *a, **k: proc)
    result = getattr(svc, f"{action}_minikube")()
    assert result["ok"] is True, result
    return release


def wait_until(pred, timeout=5.0) -> bool:
    deadline = threading.Event()
    waited = 0.0
    while waited < timeout:
        if pred():
            return True
        deadline.wait(0.02)
        waited += 0.02
    return pred()


# ---------------------------------------------------------------------------
# minikube jobs
# ---------------------------------------------------------------------------


class TestMinikubeJobs:
    def test_job_streams_logs_in_order_then_reports_done(self, monkeypatch):
        lines, payloads, on_log, on_done = collect()
        release = threading.Event()
        proc = FakeProc(stdout="alpha\nbeta\n", stderr="gamma\n", block=release)
        monkeypatch.setattr(service_mod.subprocess, "Popen", lambda *a, **k: proc)
        svc = KubbyService(on_log=on_log, on_job_done=on_done)

        assert svc.start_minikube() == {"ok": True, "started": True, "action": "start"}
        assert svc.is_job_running() is True
        assert svc.job_kind == "start"

        release.set()
        assert wait_until(lambda: not svc.is_job_running())

        # The `$ argv` line leads, then both streams' lines in arrival order,
        # then the success marker.
        assert lines[0].startswith("$ minikube start")
        assert "alpha" in lines and "beta" in lines and "gamma" in lines
        assert lines.index("alpha") < lines.index("beta")
        assert lines[-1] == "✓ minikube start succeeded"

        assert payloads == [{"ok": True, "error": None, "action": "start"}]
        assert svc.job_kind is None

    def test_second_job_rejected_while_first_is_alive(self, monkeypatch):
        svc = KubbyService()
        release = threading.Event()
        proc = FakeProc(block=release)
        monkeypatch.setattr(service_mod.subprocess, "Popen", lambda *a, **k: proc)
        first = svc.start_minikube()
        assert first["ok"] is True

        second = svc.start_minikube()
        assert second["ok"] is False
        assert "already in progress" in second["error"]
        assert "start" in second["error"]

        third = svc.delete_minikube()
        assert third["ok"] is False

        release.set()
        assert wait_until(lambda: not svc.is_job_running())
        # Slot is free again.
        monkeypatch.setattr(
            service_mod.subprocess, "Popen", lambda *a, **k: FakeProc()
        )
        assert svc.stop_minikube()["ok"] is True
        assert wait_until(lambda: not svc.is_job_running())

    def test_done_fires_on_nonzero_exit(self, monkeypatch):
        lines, payloads, on_log, on_done = collect()
        monkeypatch.setattr(
            service_mod.subprocess, "Popen",
            lambda *a, **k: FakeProc(stderr="boom\n", rc=3),
        )
        svc = KubbyService(on_log=on_log, on_job_done=on_done)
        svc.start_minikube()
        assert wait_until(lambda: not svc.is_job_running())
        assert payloads == [{"ok": False, "error": "exit code 3", "action": "start"}]
        assert any("failed (exit 3)" in line for line in lines)

    def test_failure_names_the_stage_and_minikubes_own_advice(self, monkeypatch):
        # Real output from a genuine failure: minikube repeats the error
        # three times inside box-drawing banners, and the one actionable
        # sentence is buried mid-wall. The summary is what makes that
        # readable without scrolling.
        stderr = (
            "* Failed to start podman container. "
            'Running "minikube delete" may fix it: driver start: exit status 125\n'
            "stderr:\n"
            "Error: no such container\n"
            "X Exiting due to GUEST_PROVISION: error provisioning guest: "
            "Failed to start host\n"
        )
        lines, payloads, on_log, on_done = collect()
        monkeypatch.setattr(
            service_mod.subprocess, "Popen",
            lambda *a, **k: FakeProc(stderr=stderr, rc=80),
        )
        svc = KubbyService(on_log=on_log, on_job_done=on_done)
        svc.start_minikube()
        assert wait_until(lambda: not svc.is_job_running())

        assert payloads[0]["error"] == "exit code 80"
        assert any(
            "failed at: GUEST_PROVISION: error provisioning guest" in line
            for line in lines
        ), lines
        assert any("try: minikube delete, then start again" in line for line in lines)

    def test_docker_not_running_points_at_the_runtime_and_containerd(
        self, monkeypatch
    ):
        stderr = "X Exiting due to RUNTIME_ENABLE: Failed to enable container runtime: docker not running\n"
        lines, _payloads, on_log, on_done = collect()
        monkeypatch.setattr(
            service_mod.subprocess, "Popen",
            lambda *a, **k: FakeProc(stderr=stderr, rc=80),
        )
        svc = KubbyService(on_log=on_log, on_job_done=on_done)
        svc.start_minikube()
        assert wait_until(lambda: not svc.is_job_running())

        assert any("failed at: RUNTIME_ENABLE" in line for line in lines), lines
        assert any(
            "containerd" in line and "switch the runtime" in line
            for line in lines
        ), lines

    def test_failure_summary_is_omitted_when_minikube_says_nothing_useful(
        self, monkeypatch
    ):
        # A plain failure must not gain invented advice.
        lines, _payloads, on_log, on_done = collect()
        monkeypatch.setattr(
            service_mod.subprocess, "Popen",
            lambda *a, **k: FakeProc(stderr="boom\n", rc=3),
        )
        svc = KubbyService(on_log=on_log, on_job_done=on_done)
        svc.start_minikube()
        assert wait_until(lambda: not svc.is_job_running())
        assert not any("failed at:" in line or "try:" in line for line in lines)

    def test_summary_does_not_mutate_the_streamed_output(self, monkeypatch):
        # The full log is the record; the summary is additive only.
        stderr = "X Exiting due to HOST_PROVISION: something broke\n"
        lines, _payloads, on_log, on_done = collect()
        monkeypatch.setattr(
            service_mod.subprocess, "Popen",
            lambda *a, **k: FakeProc(stderr=stderr, rc=7),
        )
        svc = KubbyService(on_log=on_log, on_job_done=on_done)
        svc.start_minikube()
        assert wait_until(lambda: not svc.is_job_running())
        assert any(line == stderr.strip() for line in lines), lines

    def test_done_fires_on_timeout(self, monkeypatch):
        _lines, payloads, on_log, on_done = collect()
        monkeypatch.setattr(
            service_mod.subprocess, "Popen", lambda *a, **k: HangingProc()
        )
        svc = KubbyService(on_log=on_log, on_job_done=on_done)
        svc.start_minikube()
        assert wait_until(lambda: not svc.is_job_running())
        assert payloads[0]["ok"] is False
        assert "timed out" in payloads[0]["error"]

    def test_done_fires_when_binary_missing(self, monkeypatch):
        _lines, payloads, on_log, on_done = collect()

        def raise_missing(*a, **k):
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr(service_mod.subprocess, "Popen", raise_missing)
        svc = KubbyService(on_log=on_log, on_job_done=on_done)
        svc.start_minikube()
        assert wait_until(lambda: not svc.is_job_running())
        assert payloads == [
            {"ok": False, "error": "minikube binary not found on PATH", "action": "start"}
        ]

    def test_unknown_action_rejected(self):
        svc = KubbyService()
        assert svc._kick_job("explode") == {"ok": False, "error": "unknown action: 'explode'"}

    def test_raising_consumer_cannot_kill_a_job(self, monkeypatch):
        """A buggy UI callback must not abort the job thread."""
        payloads: list[dict] = []

        def bad_log(line: str) -> None:
            raise RuntimeError("consumer exploded")

        release = threading.Event()
        monkeypatch.setattr(
            service_mod.subprocess, "Popen",
            lambda *a, **k: FakeProc(stdout="still here\n", block=release),
        )
        svc = KubbyService(on_log=bad_log, on_job_done=payloads.append)
        svc.start_minikube()
        release.set()
        assert wait_until(lambda: not svc.is_job_running())
        assert payloads and payloads[0]["ok"] is True


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------


class TestPreflight:
    """`get_minikube_prerequisites()` — what blocks a start, and why."""

    @staticmethod
    def _settings(**overrides):
        settings = {
            "driver": "podman",
            "container_runtime": "",
            "rootless": True,
            "cpus": "2",
            "memory": "2g",
            "kubernetes_version": "",
            "addons": ["default"],
        }
        settings.update(overrides)
        return {"minikube": settings}

    @staticmethod
    def _profile(driver="podman", runtime="containerd", name="minikube", rc=0):
        return subprocess.CompletedProcess(
            args=[],
            returncode=rc,
            stdout=json.dumps({
                "valid": [{
                    "Name": name,
                    "Config": {
                        "Driver": driver,
                        "KubernetesConfig": {"ContainerRuntime": runtime},
                    },
                }],
            }),
            stderr="",
        )

    @pytest.fixture
    def host(self, monkeypatch):
        """A host with all four binaries, and a profile answer per test."""
        monkeypatch.setattr(service_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(service_mod.settings_mod, "load", lambda: self._settings())
        answers: list[subprocess.CompletedProcess] = [self._profile()]

        def fake_run(args, **kwargs):
            assert args[:3] == ["minikube", "profile", "list"]
            return answers[-1]

        monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
        return answers

    def test_healthy_existing_profile_passes(self, host):
        result = KubbyService().get_minikube_prerequisites()
        assert result["ok"] is True, result["issues"]

    def test_no_existing_profile_passes(self, host):
        host[-1] = self._profile(name="other")
        assert KubbyService().get_minikube_prerequisites()["ok"] is True

    def test_rootless_docker_runtime_on_an_existing_profile_is_repaired(self, host):
        # The reported failure used to be permanent: the profile had Docker
        # stored, and minikube cannot run Docker inside rootless podman.
        # `start` *can* switch the runtime, and automatic mode now asks for
        # containerd whenever rootless is on, so this is a valid start.
        host[-1] = self._profile(driver="podman", runtime="docker")
        result = KubbyService().get_minikube_prerequisites()
        assert result["ok"] is True, result["issues"]

    def test_explicit_docker_runtime_under_rootless_podman_is_blocked(
        self, host, monkeypatch
    ):
        # Only a deliberate choice can still reach the broken combination.
        monkeypatch.setattr(
            service_mod.settings_mod, "load",
            lambda: self._settings(container_runtime="docker"),
        )
        host[-1] = self._profile(driver="podman", runtime="docker")
        result = KubbyService().get_minikube_prerequisites()

        assert result["ok"] is False
        text = " ".join(result["issues"])
        assert "Docker cannot start inside a rootless Podman node" in text
        assert "containerd" in text

    def test_fresh_rootless_podman_with_docker_runtime_is_blocked(self, host, monkeypatch):
        # No profile yet, so minikube would try it for the first time and
        # fail only after pulling images.
        monkeypatch.setattr(
            service_mod.settings_mod, "load",
            lambda: self._settings(container_runtime="docker"),
        )
        host[-1] = self._profile(name="other")
        result = KubbyService().get_minikube_prerequisites()
        assert result["ok"] is False
        assert any("rootless Podman" in issue for issue in result["issues"])

    def test_changed_driver_is_reported(self, host, monkeypatch):
        # minikube exits GUEST_DRIVER_MISMATCH here; say it up front.
        monkeypatch.setattr(
            service_mod.settings_mod, "load",
            lambda: self._settings(driver="docker"),
        )
        host[-1] = self._profile(driver="podman", runtime="containerd")
        result = KubbyService().get_minikube_prerequisites()

        assert result["ok"] is False
        assert any(
            "driver" in issue and "Delete the cluster" in issue
            for issue in result["issues"]
        )

    def test_changed_runtime_is_left_to_minikube(self, host, monkeypatch):
        # Unlike the driver, the runtime is switchable on start, so drift is
        # not an issue — the next start applies it.
        monkeypatch.setattr(
            service_mod.settings_mod, "load",
            lambda: self._settings(container_runtime="cri-o"),
        )
        host[-1] = self._profile(driver="podman", runtime="containerd")
        assert KubbyService().get_minikube_prerequisites()["ok"] is True

    def test_profile_query_failure_is_not_a_preflight_failure(self, host):
        host[-1] = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="minikube is old"
        )
        assert KubbyService().get_minikube_prerequisites()["ok"] is True

    def test_unparsable_profile_json_is_not_a_preflight_failure(self, host):
        host[-1] = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="not json", stderr=""
        )
        assert KubbyService().get_minikube_prerequisites()["ok"] is True

    def test_profile_query_timeout_is_not_a_preflight_failure(self, host, monkeypatch):
        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="minikube", timeout=10)

        monkeypatch.setattr(service_mod.subprocess, "run", timeout)
        assert KubbyService().get_minikube_prerequisites()["ok"] is True

    def test_profile_query_oserror_is_not_a_preflight_failure(self, host, monkeypatch):
        def missing(*args, **kwargs):
            raise OSError("no such file")

        monkeypatch.setattr(service_mod.subprocess, "run", missing)
        assert KubbyService().get_minikube_prerequisites()["ok"] is True

    def test_profile_is_not_queried_when_minikube_is_missing(self, monkeypatch):
        monkeypatch.setattr(service_mod.shutil, "which", lambda name: None)
        monkeypatch.setattr(service_mod.settings_mod, "load", lambda: self._settings())

        def must_not_run(*args, **kwargs):
            raise AssertionError("profile list should not run without minikube")

        monkeypatch.setattr(service_mod.subprocess, "run", must_not_run)
        result = KubbyService().get_minikube_prerequisites()
        assert result["ok"] is False
        assert any("minikube is not installed" in issue for issue in result["issues"])

    def test_missing_driver_binary_still_blocks(self, host, monkeypatch):
        monkeypatch.setattr(
            service_mod.shutil, "which",
            lambda name: None if name == "podman" else f"/usr/bin/{name}",
        )
        result = KubbyService().get_minikube_prerequisites()
        assert result["ok"] is False
        assert any("'podman' on PATH" in issue for issue in result["issues"])


# ---------------------------------------------------------------------------
# cluster info
# ---------------------------------------------------------------------------


class TestClusterInfo:
    @staticmethod
    def _cp(stdout="", stderr="", rc=0):
        return subprocess.CompletedProcess(args=[], returncode=rc,
                                           stdout=stdout, stderr=stderr)

    @pytest.fixture
    def kubectl(self, monkeypatch):
        """Fake kubectl: nodes + namespaces answer, pods fails."""
        monkeypatch.setattr(service_mod.shutil, "which",
                            lambda name: "/usr/bin/kubectl" if name == "kubectl" else None)

        nodes = {"items": [{
            "metadata": {
                "name": "minikube",
                "labels": {"node-role.kubernetes.io/control-plane": ""},
            },
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }]}
        namespaces = {"items": [{"metadata": {"name": "default"}},
                                {"metadata": {"name": "kube-system"}}]}

        def fake_run(args, **kwargs):
            joined = " ".join(args)
            if joined == "kubectl config current-context":
                return self._cp(stdout="minikube\n")
            if joined.startswith("kubectl version"):
                return self._cp(stdout=json.dumps(
                    {"serverVersion": {"gitVersion": "v1.30.1"}}))
            if "get nodes" in joined:
                return self._cp(stdout=json.dumps(nodes))
            if "get namespaces" in joined:
                return self._cp(stdout=json.dumps(namespaces))
            if "get pods" in joined:
                return self._cp(rc=1, stderr="error: the server is currently unable")
            return self._cp(rc=1, stderr="unexpected")

        monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
        return fake_run

    def test_tolerates_failing_pod_query(self, kubectl):
        svc = KubbyService()
        info = svc.get_cluster_info()

        assert info["running"] is True
        assert info["context"] == "minikube"
        assert info["version"] == "v1.30.1"
        # nodes + namespaces survived even though `get pods -A` failed
        assert [n["name"] for n in info["nodes"]] == ["minikube"]
        assert info["nodes"][0]["status"] == "Ready"
        assert "control-plane" in info["nodes"][0]["roles"]
        assert [ns["name"] for ns in info["namespaces"]] == ["default", "kube-system"]
        assert info["pod_count"] == 0
        assert all(ns["pods"] == [] for ns in info["namespaces"])

    def test_missing_kubectl(self, monkeypatch):
        monkeypatch.setattr(service_mod.shutil, "which", lambda name: None)
        assert KubbyService().get_cluster_info() == {
            "running": False, "error": "kubectl not found on PATH",
        }

    def test_unreachable_cluster_keeps_context(self, monkeypatch):
        monkeypatch.setattr(service_mod.shutil, "which", lambda name: "/usr/bin/kubectl")

        def fake_run(args, **kwargs):
            joined = " ".join(args)
            if joined == "kubectl config current-context":
                return TestClusterInfo._cp(stdout="minikube\n")
            if joined.startswith("kubectl version"):
                return TestClusterInfo._cp(rc=1, stderr="connection refused")
            return TestClusterInfo._cp(rc=1, stderr="")

        monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
        info = KubbyService().get_cluster_info()
        assert info["running"] is False
        assert info["error"] == "connection refused"
        assert info["context"] == "minikube"


# ---------------------------------------------------------------------------
# cluster graph
# ---------------------------------------------------------------------------


class TestClusterGraph:
    """`get_cluster_graph()` — the wiring behind the picture.

    Each fake answers one resource type, so a test can prove that any single
    failing call degrades to empty instead of blanking the whole graph.
    """

    @staticmethod
    def _cp(stdout="", stderr="", rc=0):
        return subprocess.CompletedProcess(args=[], returncode=rc,
                                           stdout=stdout, stderr=stderr)

    @staticmethod
    def _fake_kubectl(responses: dict[str, object], seen: list | None = None):
        """Build a fake `subprocess.run` keyed by a substring of the argv.

        Anything unrecognised fails, so a new call added to the service shows
        up as a failing test rather than silently returning nothing.
        """
        def fake_run(args, **kwargs):
            joined = " ".join(args)
            if seen is not None:
                seen.append(joined)
            for needle, payload in responses.items():
                if needle in joined:
                    if isinstance(payload, str):
                        return TestClusterGraph._cp(rc=1, stderr=payload)
                    return TestClusterGraph._cp(stdout=json.dumps(payload))
            if joined == "kubectl config current-context":
                return TestClusterGraph._cp(stdout="minikube\n")
            if joined.startswith("kubectl version"):
                return TestClusterGraph._cp(
                    stdout=json.dumps({"serverVersion": {"gitVersion": "v1.35.1"}}))
            if "get nodes" in joined:
                return TestClusterGraph._cp(stdout=json.dumps(
                    {"items": [{"metadata": {"name": "minikube"},
                                "status": {"conditions": [{"type": "Ready",
                                                           "status": "True"}]}}]}))
            if "get namespaces" in joined:
                return TestClusterGraph._cp(stdout=json.dumps(
                    {"items": [{"metadata": {"name": "default"}},
                               {"metadata": {"name": "kube-system"}}]}))
            return TestClusterGraph._cp(rc=1, stderr="unexpected")
        return fake_run

    @pytest.fixture
    def wired(self, monkeypatch):
        """A cluster with one service fronted by an ingress, one pod."""
        monkeypatch.setattr(service_mod.shutil, "which",
                            lambda name: "/usr/bin/kubectl" if name == "kubectl" else None)
        responses = {
            "get pods -A": {"items": [{
                "metadata": {"name": "web-7d-abc", "namespace": "default",
                             "ownerReferences": [{"kind": "ReplicaSet",
                                                  "name": "web-7d"}]},
                "spec": {"nodeName": "minikube", "podIP": "10.244.0.9"},
                "status": {"phase": "Running"},
            }]},
            "get deploy,statefulset,daemonset": {"items": [
                {"kind": "Deployment", "metadata": {"name": "web", "namespace": "default"},
                 "status": {"readyReplicas": 1, "replicas": 1}}]},
            "get replicasets": {"items": [
                {"kind": "ReplicaSet",
                 "metadata": {"name": "web-7d", "namespace": "default",
                              "ownerReferences": [{"kind": "Deployment", "name": "web"}]}}]},
            "get svc -A": {"items": [
                {"metadata": {"name": "web-svc", "namespace": "default"},
                 "spec": {"type": "ClusterIP", "clusterIP": "10.96.0.20",
                          "selector": {"app": "web"},
                          "ports": [{"port": 80, "targetPort": 8080}]}}]},
            "get endpointslices": {"items": [
                {"metadata": {"name": "web-svc-abc", "namespace": "default",
                              "labels": {"kubernetes.io/service-name": "web-svc"}},
                 "endpoints": [{"addresses": ["10.244.0.9"],
                                "targetRef": {"kind": "Pod", "name": "web-7d-abc",
                                              "namespace": "default"}}]}]},
            "get ingress -A": {"items": [
                {"metadata": {"name": "web", "namespace": "default"},
                 "spec": {"ingressClassName": "nginx",
                          "rules": [{"host": "shop.example",
                                     "http": {"paths": [{"backend": {
                                         "service": {"name": "web-svc",
                                                     "namespace": "default"}}}]}}]}}]},
        }
        seen: list[str] = []
        monkeypatch.setattr(service_mod.subprocess, "run",
                            self._fake_kubectl(responses, seen))
        return seen

    def test_wires_service_to_pod_through_the_endpointslice(self, wired):
        graph = KubbyService().get_cluster_graph()
        assert graph["available"] is True
        (svc,) = graph["services"]
        assert svc["backing_pods"] == [{"namespace": "default", "pod": "web-7d-abc"}]
        # and the pod is named by its Deployment, not its ReplicaSet hash
        (pod,) = graph["namespaces"][0]["pods"]
        assert pod["workload"]["name"] == "web"

    def test_ingress_backend_service_is_recorded(self, wired):
        graph = KubbyService().get_cluster_graph()
        (ing,) = graph["ingresses"]
        assert ing["rules"] == [
            {"host": "shop.example", "service": "web-svc", "namespace": "default"}
        ]

    def test_uses_endpointslices_not_the_deprecated_endpoints_api(self, wired):
        KubbyService().get_cluster_graph()
        assert not any("get endpoints " in call or call.endswith("get endpoints")
                       for call in wired)
        assert any("get endpointslices" in call for call in wired)

    def test_each_call_fails_independently(self, monkeypatch):
        """One dead API must not blank the picture."""
        monkeypatch.setattr(service_mod.shutil, "which",
                            lambda name: "/usr/bin/kubectl" if name == "kubectl" else None)
        responses = {
            # ingress is the one that breaks
            "get ingress -A": "error: the server is currently unable to serve the request",
            "get svc -A": {"items": [
                {"metadata": {"name": "db-svc", "namespace": "default"},
                 "spec": {"type": "ClusterIP", "selector": {"app": "db"},
                          "ports": [{"port": 5432}]}}]},
        }
        monkeypatch.setattr(service_mod.subprocess, "run",
                            self._fake_kubectl(responses))
        graph = KubbyService().get_cluster_graph()
        assert graph["available"] is True
        assert graph["ingresses"] == []
        # the service with no endpoints is exactly the diagnostic we want
        assert graph["services"][0]["backing_pods"] == []

    def test_unparsable_json_degrades_to_empty(self, monkeypatch):
        monkeypatch.setattr(service_mod.shutil, "which",
                            lambda name: "/usr/bin/kubectl" if name == "kubectl" else None)

        def fake_run(args, **kwargs):
            joined = " ".join(args)
            if joined == "kubectl config current-context":
                return TestClusterGraph._cp(stdout="minikube\n")
            if joined.startswith("kubectl version"):
                return TestClusterGraph._cp(
                    stdout=json.dumps({"serverVersion": {"gitVersion": "v1.35.1"}}))
            if "get nodes" in joined or "get namespaces" in joined:
                return TestClusterGraph._cp(stdout=json.dumps({"items": []}))
            if "get svc" in joined:
                return TestClusterGraph._cp(stdout="not json at all")
            return TestClusterGraph._cp(rc=1, stderr="")

        monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
        graph = KubbyService().get_cluster_graph()
        assert graph["available"] is True
        assert graph["services"] == []

    def test_no_kubectl_is_unavailable_not_an_exception(self, monkeypatch):
        monkeypatch.setattr(service_mod.shutil, "which", lambda name: None)
        graph = KubbyService().get_cluster_graph()
        assert graph["available"] is False
        assert "kubectl" in graph["error"]

    def test_cluster_down_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(service_mod.shutil, "which",
                            lambda name: "/usr/bin/kubectl" if name == "kubectl" else None)

        def fake_run(args, **kwargs):
            joined = " ".join(args)
            if joined == "kubectl config current-context":
                return TestClusterGraph._cp(stdout="minikube\n")
            return TestClusterGraph._cp(rc=1, stderr="connection refused")

        monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
        graph = KubbyService().get_cluster_graph()
        assert graph["available"] is False
        assert graph["error"] == "connection refused"


# ---------------------------------------------------------------------------
# resource editing
# ---------------------------------------------------------------------------


class TestResourceEditing:
    """The edit path's I/O: one object in, diff/apply from stdin, no log echo."""

    @staticmethod
    def _cp(stdout="", stderr="", rc=0):
        return subprocess.CompletedProcess(args=[], returncode=rc,
                                           stdout=stdout, stderr=stderr)

    @pytest.fixture(autouse=True)
    def kubectl(self, monkeypatch):
        monkeypatch.setattr(service_mod.shutil, "which",
                            lambda name: "/usr/bin/kubectl" if name == "kubectl" else None)

    def test_get_fetches_one_object_and_sanitises_it(self, monkeypatch):
        seen: dict = {}
        raw = (
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: settings\n"
            "  namespace: default\n"
            "  resourceVersion: \"12\"\n"
            "  uid: abc\n"
            "data:\n"
            "  generation: user-value\n"
            "status:\n"
            "  ignored: true\n"
        )

        def fake_run(args, **kwargs):
            seen["args"] = args
            seen["input"] = kwargs.get("input")
            return self._cp(stdout=raw)

        monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
        result = KubbyService().get_resource_yaml(
            ResourceRef("ConfigMap", "settings", "default")
        )

        assert result["ok"] is True
        assert "resourceVersion" not in result["yaml"]
        assert "uid:" not in result["yaml"]
        assert "status:" not in result["yaml"]
        assert "  generation: user-value\n" in result["yaml"]
        assert "-A" not in seen["args"]
        assert seen["args"][:5] == [
            "kubectl", "get", "configmap", "settings", "-n",
        ]
        # A read has nothing to send.
        assert seen["input"] is None

    def test_get_failure_is_reported_not_raised(self, monkeypatch):
        monkeypatch.setattr(
            service_mod.subprocess, "run",
            lambda *a, **k: self._cp(rc=1, stderr='Error from server (NotFound): "web" not found'),
        )
        result = KubbyService().get_resource_yaml(
            ResourceRef("Deployment", "web", "default")
        )
        assert result["ok"] is False
        assert "not found" in result["error"]
        assert result["yaml"] == ""

    @pytest.mark.parametrize(
        ("returncode", "ok", "changed"),
        [(0, True, False), (1, True, True), (2, False, False)],
    )
    def test_diff_exit_codes(self, monkeypatch, returncode, ok, changed):
        """Exit 1 is differences, not a failure — the single most likely bug."""
        monkeypatch.setattr(
            service_mod.subprocess, "run",
            lambda *a, **k: self._cp(
                stdout="--- live\n+++ edited\n", stderr="", rc=returncode
            ),
        )
        result = KubbyService().diff_resource("kind: Pod\n")
        assert result["ok"] is ok
        assert result["changed"] is changed
        if ok:
            assert result["error"] is None

    def test_diff_sends_yaml_on_stdin_and_never_argv_or_the_log(self, monkeypatch):
        seen: dict = {}
        yaml_text = "kind: Secret\ndata:\n  password: c2VjcmV0\n"
        lines: list[str] = []

        def fake_run(args, **kwargs):
            seen["args"] = args
            seen["input"] = kwargs["input"]
            return self._cp(stdout="--- live\n+++ edited\n", rc=1)

        monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
        svc = KubbyService(on_log=lines.append)
        result = svc.diff_resource(yaml_text)

        assert result["changed"] is True
        assert seen["args"] == ["kubectl", "diff", "-f", "-"]
        assert seen["input"] == yaml_text
        assert "password" not in " ".join(seen["args"])
        # A Secret's diff contains its values; the log panel keeps history.
        assert lines == []

    def test_diff_error_includes_stderr(self, monkeypatch):
        monkeypatch.setattr(
            service_mod.subprocess, "run",
            lambda *a, **k: self._cp(rc=3, stderr="error: no server"),
        )
        result = KubbyService().diff_resource("kind: Pod\n")
        assert result == {
            "ok": False,
            "changed": False,
            "diff": "",
            "error": "error: no server",
        }

    def test_apply_sends_yaml_on_stdin_and_returns_output(self, monkeypatch):
        seen: dict = {}

        def fake_run(args, **kwargs):
            seen["args"] = args
            seen["input"] = kwargs["input"]
            return self._cp(stdout="deployment.apps/web configured\n")

        monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
        svc = KubbyService()
        result = svc.apply_resource("kind: Pod\n")

        assert result == {
            "ok": True,
            "output": "deployment.apps/web configured\n",
            "error": None,
        }
        assert seen["args"] == ["kubectl", "apply", "-f", "-"]
        assert seen["input"] == "kind: Pod\n"

    def test_apply_failure_keeps_stderr(self, monkeypatch):
        monkeypatch.setattr(
            service_mod.subprocess, "run",
            lambda *a, **k: self._cp(rc=1, stdout="", stderr="unknown field spec.foo"),
        )
        result = KubbyService().apply_resource("kind: Pod\n")
        assert result["ok"] is False
        assert result["error"] == "unknown field spec.foo"

    def test_mutation_is_refused_while_a_minikube_job_holds_the_slot(
        self, monkeypatch
    ):
        svc = KubbyService()
        release = start_blocking_job(svc, monkeypatch)
        try:
            result = svc.apply_resource("kind: Pod\n")
            assert result["ok"] is False
            assert "start" in result["error"]
            assert "already in progress" in result["error"]
        finally:
            release.set()
            assert wait_until(lambda: not svc.is_job_running())

    def test_minikube_job_is_refused_while_a_mutation_holds_the_slot(
        self, monkeypatch
    ):
        started = threading.Event()
        release = threading.Event()
        result_holder: list[dict] = []

        def fake_run(args, **kwargs):
            started.set()
            assert release.wait(30)
            return self._cp(stdout="configured\n")

        monkeypatch.setattr(service_mod.subprocess, "run", fake_run)
        svc = KubbyService()
        worker = threading.Thread(
            target=lambda: result_holder.append(svc.apply_resource("kind: Pod\n")),
            daemon=True,
        )
        worker.start()
        try:
            assert started.wait(5)
            result = svc.start_minikube()
            assert result["ok"] is False
            assert "apply" in result["error"]
            assert "already in progress" in result["error"]
        finally:
            release.set()
            worker.join(timeout=5)
        assert result_holder and result_holder[0]["ok"] is True

    def test_current_context_is_read_from_kubectl(self, monkeypatch):
        monkeypatch.setattr(
            service_mod.subprocess, "run",
            lambda *a, **k: self._cp(stdout="minikube\n"),
        )
        assert KubbyService().get_current_context() == {
            "ok": True, "context": "minikube", "error": None,
        }

    def test_unreadable_context_is_an_error(self, monkeypatch):
        monkeypatch.setattr(
            service_mod.subprocess, "run",
            lambda *a, **k: self._cp(rc=1, stderr="error: current-context is not set"),
        )
        result = KubbyService().get_current_context()
        assert result["ok"] is False
        assert "current-context" in result["error"]


# ---------------------------------------------------------------------------
# misc
# ---------------------------------------------------------------------------


class TestMisc:
    def test_list_local_images_forwards_query_and_env(self, monkeypatch):
        seen: dict = {}

        def fake_search_local(query=None, env=None):
            seen["query"] = query
            seen["env"] = env
            return [{"name": "nginx:alpine", "local": True}]

        monkeypatch.setattr(service_mod.images_mod, "search_local", fake_search_local)
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/real/libs")

        svc = KubbyService()
        out = svc.list_local_images("nginx")

        assert out == [{"name": "nginx:alpine", "local": True}]
        assert seen["query"] == "nginx"
        assert seen["env"]["LD_LIBRARY_PATH"] == "/real/libs"

        svc.list_local_images()
        assert seen["query"] is None

    def test_subprocess_env_restores_original_ld_library_path(self, monkeypatch):
        monkeypatch.setenv("LD_LIBRARY_PATH", "/bundled")
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/original")
        env = KubbyService._subprocess_env()
        assert env["LD_LIBRARY_PATH"] == "/original"

        monkeypatch.delenv("LD_LIBRARY_PATH_ORIG")
        env = KubbyService._subprocess_env()
        assert "LD_LIBRARY_PATH" not in env

    def test_system_info_shape(self):
        info = KubbyService().system_info()
        assert set(info) == {
            "platform", "release", "python",
            "package_manager_label", "elevation",
        }
        assert info["python"]  # non-empty

    def test_settings_round_trip_through_service(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            service_mod.settings_mod, "CONFIG_DIR", tmp_path / "kubby"
        )
        monkeypatch.setattr(
            service_mod.settings_mod, "CONFIG_FILE",
            tmp_path / "kubby" / "settings.json",
        )
        svc = KubbyService()
        loaded = svc.get_minikube_settings()
        assert "minikube" in loaded
        assert svc.save_minikube_settings({"minikube": loaded["minikube"]}) == {"ok": True}
        assert svc.save_minikube_settings(["not a dict"]) == {  # type: ignore[arg-type]
            "ok": False,
            "error": "settings must be a JSON object",
        }
