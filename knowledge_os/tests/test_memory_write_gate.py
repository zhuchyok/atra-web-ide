"""WS2 memory write-gate: reject landfill before knowledge_nodes INSERT."""

from __future__ import annotations

import importlib
import os

import pytest


def _reload_cursor_method(monkeypatch, enabled: str = "1"):
    monkeypatch.setenv("VICTORIA_MEMORY_WRITE_GATE", enabled)
    import app.cursor_method as cm

    importlib.reload(cm)
    return cm


def test_reject_pgbouncer_recipe(monkeypatch):
    cm = _reload_cursor_method(monkeypatch, "1")
    reject, reason = cm.should_reject_memory_write(
        "Принято. Переходим к исполнению ТЗ по PgBouncer (порт 6432)."
    )
    assert reject is True
    assert reason == "pgbouncer_recipe"


def test_reject_bare_done(monkeypatch):
    cm = _reload_cursor_method(monkeypatch, "1")
    reject, reason = cm.should_reject_memory_write("готово")
    assert reject is True
    assert reason == "bare_done"


def test_reject_symbol_find_stub(monkeypatch):
    cm = _reload_cursor_method(monkeypatch, "1")
    reject, reason = cm.should_reject_memory_write(
        "Symbol find (no LLM):\nError: repo path required (docs|src|...)."
    )
    assert reject is True
    assert reason == "symbol_find_stub"


def test_reject_empty(monkeypatch):
    cm = _reload_cursor_method(monkeypatch, "1")
    reject, reason = cm.should_reject_memory_write("   ")
    assert reject is True
    assert reason == "empty"


def test_allow_evidence_lesson(monkeypatch):
    cm = _reload_cursor_method(monkeypatch, "1")
    reject, reason = cm.should_reject_memory_write(
        "Facts before conclusions. KISS. pytest -q → 3 passed."
    )
    assert reject is False
    assert reason == ""


def test_gate_off_passthrough(monkeypatch):
    cm = _reload_cursor_method(monkeypatch, "0")
    reject, reason = cm.should_reject_memory_write("готово")
    assert reject is False
    assert reason == ""


@pytest.mark.asyncio
async def test_commit_experience_lesson_rejects_landfill(monkeypatch):
    monkeypatch.setenv("VICTORIA_MEMORY_WRITE_GATE", "1")
    import app.cursor_method as cm
    importlib.reload(cm)
    from app import skill_experience_loop as loop

    out = await loop.commit_experience_lesson(
        goal="stream lag",
        outcome="passed",
        lesson="готово",
        source="test",
    )
    assert out.get("status") == "rejected"
    assert out.get("reason") == "bare_done"


def test_learn_from_task_wires_write_gate():
    """Residual P0: victoria_server._learn_from_task must call write-gate."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    src = (root / "src" / "agents" / "bridge" / "victoria_server.py").read_text(
        encoding="utf-8"
    )
    assert "async def _learn_from_task" in src
    assert "should_reject_memory_write" in src
    assert 'source=learn_from_task' in src or 'source="learn_from_task"' in src
