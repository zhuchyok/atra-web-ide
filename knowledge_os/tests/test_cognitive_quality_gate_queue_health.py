import importlib.util
from pathlib import Path

_GATE = Path(__file__).resolve().parents[2] / "scripts" / "cognitive_quality_gate.py"
_spec = importlib.util.spec_from_file_location("cognitive_gate_under_test", _GATE)
_mod = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_mod)


def _xinfo_payload(*, lag: int = 0, pending: int = 0, consumers: int = 1) -> str:
    return "\n".join(
        [
            "name",
            "expert_workers",
            "consumers",
            str(consumers),
            "pending",
            str(pending),
            "lag",
            str(lag),
        ]
    )


def test_queue_health_ok_across_overflow_shared_and_dedicated(monkeypatch):
    def fake_run(cmd: str, timeout: int = 30):
        if "XINFO GROUPS stream:expert_tasks:" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=2), ""
        if "XINFO GROUPS stream:expert_tasks" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XLEN" in cmd:
            return 0, "0", ""
        return 1, "", "unexpected"

    monkeypatch.setenv("EXPERT_STREAM_DEDICATED", "true")
    monkeypatch.setenv("EXPERT_DEDICATED_WORKERS", "Анна,Виктория,heavy")
    monkeypatch.setattr(_mod, "run", fake_run)

    res = _mod.queue_health()
    assert res["ok"] is True
    assert res["lag"] == 0
    assert res["pending"] == 0
    assert len(res["streams"]) >= 2


def test_queue_health_fails_when_dedicated_stream_has_lag(monkeypatch):
    def fake_run(cmd: str, timeout: int = 30):
        if "stream:expert_tasks:Анна" in cmd and "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=7, pending=0, consumers=1), ""
        if "XINFO GROUPS stream:expert_tasks:" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XINFO GROUPS stream:expert_tasks" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XLEN" in cmd:
            return 0, "0", ""
        return 1, "", "unexpected"

    monkeypatch.setenv("EXPERT_STREAM_DEDICATED", "true")
    monkeypatch.setenv("EXPERT_DEDICATED_WORKERS", "Анна")
    monkeypatch.setattr(_mod, "run", fake_run)

    res = _mod.queue_health()
    assert res["ok"] is False
    anna = [x for x in res["streams"] if x.get("stream") == "expert_tasks:Анна"][0]
    assert anna["lag"] == 7
    assert anna["ok"] is False


def test_queue_health_missing_group_with_backlog_is_failure(monkeypatch):
    def fake_run(cmd: str, timeout: int = 30):
        if "stream:expert_tasks:overflow" in cmd and "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XINFO GROUPS stream:expert_tasks" in cmd and "stream:expert_tasks:" not in cmd:
            return 0, "", ""
        if "XLEN stream:expert_tasks" in cmd:
            return 0, "12", ""
        return 1, "", "unexpected"

    monkeypatch.setenv("EXPERT_STREAM_DEDICATED", "false")
    monkeypatch.setattr(_mod, "run", fake_run)

    res = _mod.queue_health()
    assert res["ok"] is False
    shared = [x for x in res["streams"] if x.get("stream") == "expert_tasks"][0]
    assert shared.get("missing_group") is True
    assert shared.get("xlen") == 12


def test_queue_health_dedicated_legacy_shared_zero_consumers_empty_ok(monkeypatch):
    """Bare expert_tasks is optional under dedicated: consumers=0 + empty backlog → OK."""

    def fake_run(cmd: str, timeout: int = 30):
        if "stream:expert_tasks:overflow" in cmd and "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=2), ""
        if "stream:expert_tasks:Анна" in cmd and "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XINFO GROUPS stream:expert_tasks" in cmd and "stream:expert_tasks:" not in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=0), ""
        if "XLEN stream:expert_tasks" in cmd and "stream:expert_tasks:" not in cmd:
            return 0, "0", ""
        return 1, "", "unexpected"

    monkeypatch.setenv("EXPERT_STREAM_DEDICATED", "true")
    monkeypatch.setenv("EXPERT_DEDICATED_WORKERS", "Анна")
    monkeypatch.setattr(_mod, "run", fake_run)

    res = _mod.queue_health()
    assert res["ok"] is True
    shared = [x for x in res["streams"] if x.get("stream") == "expert_tasks"][0]
    assert shared.get("optional") is True
    assert shared.get("consumers") == 0
    assert shared.get("ok") is True


def test_queue_health_dedicated_legacy_shared_missing_ok(monkeypatch):
    """Bare expert_tasks missing entirely under dedicated mode → OK."""

    def fake_run(cmd: str, timeout: int = 30):
        if "stream:expert_tasks:overflow" in cmd and "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "stream:expert_tasks:Анна" in cmd and "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XINFO GROUPS stream:expert_tasks" in cmd and "stream:expert_tasks:" not in cmd:
            return 1, "", "ERR no such key"
        return 1, "", "unexpected"

    monkeypatch.setenv("EXPERT_STREAM_DEDICATED", "true")
    monkeypatch.setenv("EXPERT_DEDICATED_WORKERS", "Анна")
    monkeypatch.setattr(_mod, "run", fake_run)

    res = _mod.queue_health()
    assert res["ok"] is True
    shared = [x for x in res["streams"] if x.get("stream") == "expert_tasks"][0]
    assert shared.get("optional") is True
    assert shared.get("missing") is True


def test_queue_health_dedicated_legacy_shared_orphaned_backlog_fails(monkeypatch):
    """Bare expert_tasks under dedicated fails only when backlog is orphaned."""

    def fake_run(cmd: str, timeout: int = 30):
        if "stream:expert_tasks:overflow" in cmd and "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "stream:expert_tasks:Анна" in cmd and "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XINFO GROUPS stream:expert_tasks" in cmd and "stream:expert_tasks:" not in cmd:
            return 0, _xinfo_payload(lag=3, pending=0, consumers=0), ""
        if "XLEN stream:expert_tasks" in cmd and "stream:expert_tasks:" not in cmd:
            return 0, "3", ""
        return 1, "", "unexpected"

    monkeypatch.setenv("EXPERT_STREAM_DEDICATED", "true")
    monkeypatch.setenv("EXPERT_DEDICATED_WORKERS", "Анна")
    monkeypatch.setattr(_mod, "run", fake_run)

    res = _mod.queue_health()
    assert res["ok"] is False
    shared = [x for x in res["streams"] if x.get("stream") == "expert_tasks"][0]
    assert shared.get("optional") is True
    assert shared.get("ok") is False
    assert shared.get("consumers") == 0


def test_queue_health_shared_mode_still_requires_consumers(monkeypatch):
    """When dedicated is off, bare expert_tasks stays strict (consumers >= 1)."""

    def fake_run(cmd: str, timeout: int = 30):
        if "stream:expert_tasks:overflow" in cmd and "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XINFO GROUPS stream:expert_tasks" in cmd and "stream:expert_tasks:" not in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=0), ""
        if "XLEN" in cmd:
            return 0, "0", ""
        return 1, "", "unexpected"

    monkeypatch.setenv("EXPERT_STREAM_DEDICATED", "false")
    monkeypatch.setattr(_mod, "run", fake_run)

    res = _mod.queue_health()
    assert res["ok"] is False
    shared = [x for x in res["streams"] if x.get("stream") == "expert_tasks"][0]
    assert shared.get("consumers") == 0
    assert shared.get("ok") is False
    assert "optional" not in shared


def test_contract_flags_match_policy_allows_insufficient_data_mode():
    contract = {"mode": "enforce", "enforce": "1"}
    routing = {"ok": True, "sufficient_data": False, "status": "insufficient_data"}
    assert _mod._contract_flags_match_policy(contract, routing) is True


def test_stream_lag_observe_warn_only_classifies_buckets(monkeypatch):
    """Ghost history / lag / bleed → severity warn, ok always True (gate stays green)."""

    scan_keys = "\n".join(
        [
            "stream:expert_tasks",
            "stream:expert_tasks:overflow",
            "stream:expert_tasks:ghost",
            "stream:expert_tasks:bleed",
        ]
    )

    def fake_run(cmd: str, timeout: int = 30):
        if "--scan" in cmd and "stream:expert_tasks*" in cmd:
            return 0, scan_keys, ""
        if "XINFO GROUPS stream:expert_tasks:overflow" in cmd:
            return 0, _xinfo_payload(lag=5, pending=0, consumers=2), ""
        if "XINFO GROUPS stream:expert_tasks:ghost" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=0), ""
        if "XINFO GROUPS stream:expert_tasks:bleed" in cmd:
            return 0, _xinfo_payload(lag=1473, pending=0, consumers=0), ""
        if "XINFO GROUPS stream:expert_tasks" in cmd and "stream:expert_tasks:" not in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XLEN stream:expert_tasks:ghost" in cmd:
            return 0, "42", ""
        return 1, "", "unexpected"

    monkeypatch.setattr(_mod, "run", fake_run)
    res = _mod.stream_lag_observe()

    assert res["ok"] is True
    assert res["severity"] == "warn"
    assert res["streams_scanned"] == 4
    assert res["lag_sum"] == 5 + 1473
    assert res["orphan_idle_count"] == 1
    assert res["lag_with_consumers_count"] == 1
    assert res["orphan_bleed_count"] == 1
    assert res["bleed_ok"] is False
    assert res["orphan_idle"][0]["stream"] == "stream:expert_tasks:ghost"
    assert res["orphan_idle"][0]["xlen"] == 42
    assert res["lag_with_consumers"][0]["lag"] == 5
    assert res["orphan_bleed"][0]["lag"] == 1473
    assert res["top_streams"][0]["lag"] == 1473


def test_stream_lag_observe_clean_is_ok_severity(monkeypatch):
    def fake_run(cmd: str, timeout: int = 30):
        if "--scan" in cmd:
            return 0, "stream:expert_tasks:overflow\n", ""
        if "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        return 1, "", "unexpected"

    monkeypatch.setattr(_mod, "run", fake_run)
    res = _mod.stream_lag_observe()
    assert res["ok"] is True
    assert res["severity"] == "ok"
    assert res["lag_sum"] == 0
    assert res["bleed_ok"] is True
    assert res["orphan_idle_count"] == 0


def test_stream_lag_observe_scan_error_stays_ok(monkeypatch):
    def fake_run(cmd: str, timeout: int = 30):
        if "--scan" in cmd:
            return 1, "", "redis down"
        return 1, "", "unexpected"

    monkeypatch.setattr(_mod, "run", fake_run)
    res = _mod.stream_lag_observe()
    assert res["ok"] is True
    assert res["severity"] == "warn"
    assert "error" in res


def test_stream_lag_observe_excluded_from_operational_pass(monkeypatch):
    """stream_lag_observe must not gate operational_pass even with huge lag."""

    def fake_run(cmd: str, timeout: int = 30):
        if "docker ps" in cmd:
            names = [
                "victoria-agent",
                "knowledge_os_orchestrator",
                "knowledge_os_worker",
                "knowledge_os-expert-worker-anna-1",
                "knowledge_os-expert-worker-victoria-1",
                "knowledge_os-expert-worker-heavy-1",
                "board-scheduler",
                "knowledge_rest",
            ]
            return 0, "\n".join(f"{n}|Up (healthy)" for n in names), ""
        if "docker inspect" in cmd:
            return 0, "", ""
        if "--scan" in cmd:
            return 0, "stream:expert_tasks:bleed\n", ""
        if "XINFO GROUPS stream:expert_tasks:bleed" in cmd:
            return 0, _xinfo_payload(lag=1473, pending=0, consumers=0), ""
        if "XINFO GROUPS" in cmd:
            return 0, _xinfo_payload(lag=0, pending=0, consumers=1), ""
        if "XLEN" in cmd:
            return 0, "0", ""
        return 0, "", ""

    monkeypatch.setenv("EXPERT_STREAM_DEDICATED", "true")
    monkeypatch.setenv("EXPERT_DEDICATED_WORKERS", "Анна")
    monkeypatch.setattr(_mod, "run", fake_run)
    monkeypatch.setattr(
        _mod,
        "contract_flags",
        lambda: {"ok": True, "mode": "observe", "enforce": "0"},
    )
    monkeypatch.setattr(
        _mod,
        "routing_quality",
        lambda: {
            "ok": True,
            "sufficient_data": True,
            "status": "evaluated",
            "events_total_window": 200,
            "routing_win_rate": 0.9,
            "decision_regret_rate": 0.05,
            "latency_p95_ms": 1000,
        },
    )
    monkeypatch.setattr(
        _mod,
        "task_kpis",
        lambda: {"ok": True, "pending": 0, "in_progress": 0},
    )
    monkeypatch.setattr(_mod, "model_env_discipline", lambda: {"ok": True, "v35_hits": []})
    monkeypatch.setattr(_mod, "_contract_flags_match_policy", lambda c, r: True)

    report = _mod.summary_report()
    observe = report["checks"]["stream_lag_observe"]
    assert observe["ok"] is True
    assert observe["severity"] == "warn"
    assert observe["lag_sum"] == 1473
    assert observe["bleed_ok"] is False
    # Huge observe lag must not flip operational_pass.
    assert report["checks"]["queue_health"]["ok"] is True
    assert report["operational_pass"] is True
