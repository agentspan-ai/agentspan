"""Regression tests for the two bugs found in the first live run against ah5r-prod:
  1. cloudEnvironmentTag is absent from the workflow input -> must be derived.
  2. customer-cluster tasks must be routed to the cluster's agent domain via
     task_to_domain, or the in-cluster agent never polls them.

Uses a fake workflow client — deterministic, no network.
"""
from oncall_agent.conductor_client import ConductorDispatcher


class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeWF:
    def __init__(self, input_data):
        self._input = input_data
        self.started = []

    def get_workflow(self, workflow_id, include_tasks=False):
        return _Obj(
            input=self._input, status="COMPLETED", tasks=[], output={"ok": True},
            workflow_id=workflow_id,
        )

    def start_workflow(self, request):
        self.started.append(request)
        return "wf-started-id"


def _dispatcher(input_data) -> ConductorDispatcher:
    # Skip __init__ so we don't construct a real Conductor client / hit the network.
    d = ConductorDispatcher.__new__(ConductorDispatcher)
    d._wf = FakeWF(input_data)
    return d


def test_cloud_env_tag_derived_when_absent():
    d = _dispatcher({"organizationId": "3f0c549d-d50e-416c", "clusterName": "viz-stage"})
    assert d.get_context("exec")["cloudEnvironmentTag"] == "c3f0c5-viz-stage"


def test_cloud_env_tag_used_when_present():
    d = _dispatcher(
        {"organizationId": "3f0c549d", "clusterName": "viz-stage", "cloudEnvironmentTag": "explicit"}
    )
    assert d.get_context("exec")["cloudEnvironmentTag"] == "explicit"


def test_dispatch_routes_customer_tasks_to_cluster_domain():
    d = _dispatcher({"organizationId": "org123", "clusterName": "viz-stage"})
    ctx = d.get_context("exec")
    d.dispatch("GET_PODS_DATA", "get_pods_data", ctx, timeout_s=1, poll_s=0)

    req = d._wf.started[-1]
    assert req.task_to_domain["*"] == "org123#-#viz-stage"
    assert req.task_to_domain["prepare_agent_handler"] == "NO_DOMAIN"
    assert req.correlation_id == "org123#-#viz-stage"
    # command + params land in agentHandlerRequest
    assert req.input["agentHandlerRequest"]["command"] == "GET_PODS_DATA"
    assert req.input["cloudEnvironmentTag"] == "corg12-viz-stage"


# ── nested cluster identity (live failure 2026-07-27) ───────────────────
# Twilio's health_check schedulers pass ONLY organizationId at the top level and
# put the cluster under agentHandlerRequest.clusterName (Ocean's scheduler passes
# clusterName/clusterId top-level, which is why it never showed up before).
# Reading only the top level left clusterName None -> the routing domain became
# "<org>#-#None", prepare_agent_handler FAILED, every tool returned nothing, and
# the triage invented a root cause ("cluster deregistered") from the null ids.

_TWILIO_INPUT = {
    "organizationId": "3590779c-c02f-4c82-b26d-2176504fd4fa",
    "agentHandlerRequest": {"clusterName": "twilio-non-prod-us", "command": "HEALTH_CHECK"},
}


def test_cluster_name_read_from_agent_handler_request():
    ctx = _dispatcher(_TWILIO_INPUT).get_context("exec")
    assert ctx["clusterName"] == "twilio-non-prod-us"
    assert ctx["cloudEnvironmentTag"] == "c35907-twilio-non-prod-us"


def test_top_level_cluster_name_wins_over_nested():
    d = _dispatcher(
        {
            "organizationId": "org123",
            "clusterName": "top-level",
            "agentHandlerRequest": {"clusterName": "nested"},
        }
    )
    assert d.get_context("exec")["clusterName"] == "top-level"


def test_nested_cluster_name_routes_to_the_agent_domain():
    d = _dispatcher(_TWILIO_INPUT)
    d.dispatch("GET_PODS_DATA", "get_pods_data", d.get_context("exec"), timeout_s=1, poll_s=0)

    req = d._wf.started[-1]
    org = "3590779c-c02f-4c82-b26d-2176504fd4fa"
    assert req.task_to_domain["*"] == f"{org}#-#twilio-non-prod-us"
    assert "None" not in req.task_to_domain["*"]


# ── transport recovery (live failure 2026-07-23) ────────────────────────
# A transient network blip left conductor-python's client with a dead socket
# ("Bad file descriptor") and a poisoned auth token; every retry reused the
# broken client and the poll loop wedged for hours. The dispatcher must
# rebuild its client and retry once on a failed call.


class _BrokenWF:
    def get_workflow(self, *a, **k):
        raise OSError(9, "Bad file descriptor")

    def start_workflow(self, *a, **k):
        raise OSError(9, "Bad file descriptor")

    def search(self, *a, **k):
        raise OSError(9, "Bad file descriptor")


class _FlakyFactory:
    """First build returns a dead client; later builds return a healthy fake."""

    def __init__(self, good):
        self.builds = 0
        self._good = good

    def __call__(self):
        self.builds += 1
        return _BrokenWF() if self.builds == 1 else self._good


def test_dispatcher_rebuilds_client_after_transport_failure():
    good = FakeWF({"organizationId": "0123456789", "clusterName": "c1"})
    factory = _FlakyFactory(good)
    d = ConductorDispatcher("url", "k", "s", client_factory=factory)

    ctx = d.get_context("exec-1")

    assert ctx["organizationId"] == "0123456789"
    assert factory.builds == 2  # broken client replaced exactly once


def test_dispatcher_raises_when_rebuild_also_fails():
    import pytest

    class _AlwaysBroken:
        builds = 0

        def __call__(self):
            self.builds += 1
            return _BrokenWF()

    d = ConductorDispatcher("url", "k", "s", client_factory=_AlwaysBroken())
    with pytest.raises(OSError):
        d.get_context("exec-1")


def test_timed_out_health_checks_count_as_failing():
    from types import SimpleNamespace as N
    from oncall_agent.conductor_client import _run_failing
    assert _run_failing(N(status="TIMED_OUT", reason_for_incompletion="Task poll timed out after 20 seconds"))
    assert _run_failing(N(status="FAILED", reason_for_incompletion=None))
    assert not _run_failing(N(status="COMPLETED", reason_for_incompletion=None))


def test_every_dispatched_workflow_says_who_triggered_it(monkeypatch):
    from oncall_agent.conductor_client import ConductorDispatcher
    sent = {}
    d = ConductorDispatcher.__new__(ConductorDispatcher)
    d._call = lambda op: op()
    d._wf = type("W", (), {"start_workflow": lambda self, req: sent.update(inp=req.input) or "WF1",
                           "get_workflow": lambda self, wid, include_tasks=True: type("R", (), {"status": "COMPLETED", "tasks": [], "workflow_id": wid, "output": {}, "input": {}})()})()
    monkeypatch.delenv("ONCALL_TRIGGERED_BY", raising=False)
    try:
        d.dispatch("KUBECTL_UNRESTRICTED", "kubectl_unrestricted", {"organizationId": "o", "clusterName": "c"},
                   {"unrestrictedCommand": "get pods"}, timeout_s=1, poll_s=0)
    except Exception:
        pass  # only the start request matters here
    assert sent["inp"]["triggeredBy"] == "Manan's bot"
