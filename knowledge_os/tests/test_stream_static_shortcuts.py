"""Day-better: stream OpenAI path must share static ≤2-word shortcuts with sync chat."""

from pathlib import Path

VS = Path(__file__).resolve().parents[2] / "src" / "agents" / "bridge" / "victoria_server.py"

_SHORT_GREETING_CANONICAL = "Привет! Чем могу помочь?"


def test_static_shortcut_helper_exists():
    text = VS.read_text(encoding="utf-8")
    assert "def _static_simple_shortcut_reply" in text
    assert "_SHORT_GREETING_POOL" in text
    assert "_pick_greeting_reply" in text
    start = text.index("_SHORT_GREETING_POOL")
    end = text.index("\ndef _force_deep_analysis_reason", start)
    block = text[start:end]
    assert _SHORT_GREETING_CANONICAL in block
    assert 'return "Чем могу помочь?"' in block
    assert "len(goal_lower.split()) <= 2" in block
    assert "_pick_greeting_reply(_SHORT_GREETING_POOL" in block


def test_stream_path_uses_static_shortcut_before_run_task():
    text = VS.read_text(encoding="utf-8")
    chat = text.index('@app.post("/v1/chat/completions")')
    stream_fork = text.index("# --- РЕАЛИЗАЦИЯ СТРИМИНГА (OPENAI COMPATIBLE) ---", chat)
    # Shortcut gate must sit BEFORE the full stream generator that calls run_task.
    assert "_static_shortcut = _static_simple_shortcut_reply" in text[chat:stream_fork]
    assert (
        "if _static_shortcut and request.stream:" in text[chat:stream_fork]
        or "if _static_shortcut and request.stream:" in text[chat:stream_fork]
    )
    assert "openai_shortcut_stream_generator" in text[chat:stream_fork]
    assert "static shortcut (skip run_task)" in text[chat:stream_fork]
    # Full stream still exists after the shortcut early-return.
    assert "run_task(task_req, req, async_mode=False)" in text[stream_fork : stream_fork + 8000]


def test_static_shortcut_behavior_via_exec():
    """Light behavioral check without importing the full FastAPI app."""
    text = VS.read_text(encoding="utf-8")
    # Pull pool + pick helper + shortcut reply (shared soft-vary PART B).
    start = text.index("# Soft-vary PART B: greeting shortcuts")
    end = text.index("\ndef _force_deep_analysis_reason", start)
    helper_src = text[start:end]

    def is_fact_seeking_question(content: str) -> bool:
        return False

    import hashlib
    from typing import Optional  # noqa: F401 — used by helper annotations

    ns: dict = {
        "Optional": Optional,
        "hashlib": hashlib,
        "is_fact_seeking_question": is_fact_seeking_question,
    }
    exec(helper_src, ns)  # noqa: S102 — test-only isolated exec of our own helper
    fn = ns["_static_simple_shortcut_reply"]
    pool = ns["_SHORT_GREETING_POOL"]
    assert _SHORT_GREETING_CANONICAL in pool
    assert fn("пинг") == "Чем могу помочь?"
    assert fn("привет") in pool
    assert "помочь" in fn("привет")
    assert fn("кто ты") == "Да, я Виктория, Team Lead корпорации ATRA."
    assert fn("скажи одно слово") == "ок"
    assert fn("напиши подробный план миграции базы и деплоя") is None
    # Deterministic: same message → same pick
    assert fn("привет") == fn("привет")
