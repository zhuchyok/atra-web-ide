"""Shared Cursor-method snippet for Victoria, workers, and swarm."""

from __future__ import annotations

import os
import re

CURSOR_METHOD_PROMPT = (
    "МЕТОД CURSOR (обязателен): факты до вывода; "
    "не говори «готово» без доказательства (команда, тест, health); "
    "корень, не симптом; KISS.\n"
)

BARE_DONE_MARKERS = (
    "готово",
    "задача выполнена",
    "done",
    "всё работает",
    "все работает",
)
UNVERIFIED_SUCCESS_MARKERS = (
    "тесты пройдены",
    "тесты зелёные",
    "тесты зеленые",
    "задача закрыта",
    "фиксирую статус",
    "задача выполнена",
)
EVIDENCE_MARKERS = (
    "pytest",
    "curl",
    "pending=",
    "in_progress=",
    "passed",
    "exit_code",
    "/health",
    "assert",
    "8010",
    "docker",
)


def is_bare_done(result: str) -> bool:
    """True if the answer claims done/ok without a check artifact."""
    text = (result or "").strip().lower()
    if not text:
        return False
    if any(e in text for e in EVIDENCE_MARKERS):
        return False
    if any(m in text for m in UNVERIFIED_SUCCESS_MARKERS):
        return True
    if len(text) > 80:
        return False
    return any(m in text for m in BARE_DONE_MARKERS)


BARE_DONE_REFUSAL = (
    "Не заявляю «готово» без доказательства (нужен вывод команды, теста или /health)."
)


def reject_bare_done_answer(text: str) -> str:
    """Egress guard: replace bare-done claims with an honest refusal."""
    if is_bare_done(text):
        return BARE_DONE_REFUSAL
    return text or ""


def should_journal_task(summary: str, execution_mode: str | None = None) -> bool:
    """Skip fast-path noise; keep real work and failures."""
    if execution_mode == "fast_path":
        return False
    return not (summary or "").lower().startswith("fast-path")


_STUB_WRITE_MARKERS = (
    "задача ещё выполняется",
    "задача еще выполняется",
    "все источники недоступны",
    "извините, сейчас я не могу",
    "ошибка парсинга ответа модели",
    "traceback (most recent call last)",
)

_PGBOUNCER_WRITE_RE = re.compile(
    r"pgbouncer|default_pool_size|\b6432\b|переходим к (?:выполнению|исполнению)\s+тз",
    re.IGNORECASE,
)


def _memory_write_gate_enabled() -> bool:
    v = (os.getenv("VICTORIA_MEMORY_WRITE_GATE", "1") or "1").strip().lower()
    return v not in ("0", "false", "off", "no")


def should_reject_memory_write(text: str) -> tuple[bool, str]:
    """WS2 write-gate: True, reason → skip INSERT into knowledge_nodes.

    Gate assistant/lesson text only (not user questions). Fail-open on errors.
    Kill-switch: VICTORIA_MEMORY_WRITE_GATE=0.
    """
    try:
        if not _memory_write_gate_enabled():
            return False, ""
        raw = (text or "").strip()
        if not raw:
            return True, "empty"
        low = raw.lower()
        try:
            from task_detector import looks_like_pgbouncer_recipe as _pgb
        except Exception:
            try:
                from src.agents.bridge.task_detector import (  # type: ignore
                    looks_like_pgbouncer_recipe as _pgb,
                )
            except Exception:

                def _pgb(t: str) -> bool:
                    return bool(_PGBOUNCER_WRITE_RE.search(t or ""))

        if _pgb(raw):
            return True, "pgbouncer_recipe"
        if is_bare_done(raw):
            return True, "bare_done"
        if any(m in low for m in _STUB_WRITE_MARKERS):
            return True, "stub"
        if (
            low.startswith("symbol find") or low.startswith("multi-file find")
        ) and "error: repo path required" in low:
            return True, "symbol_find_stub"
        if low.startswith("list_directory") and "error: allowlisted dir required" in low:
            return True, "list_directory_stub"
        return False, ""
    except Exception:
        return False, ""
