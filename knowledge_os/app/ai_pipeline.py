"""
Extracted pipeline phases from run_smart_agent_async_impl (ai_core.py).
Каждая фаза — отдельная функция для тестирования и поддержки.
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ─── Phase 1: Prompt Preparation ─────────────────────────────────────────


def _is_evidence_tool_goal(user_prompt: Optional[str]) -> bool:
    """File/git/env evidence asks — no crystals/experience bleed (PgBouncer recipe hijack)."""
    try:
        from task_detector import is_evidence_tool_goal as _bridge_ev

        return bool(_bridge_ev(user_prompt or ""))
    except Exception:
        pass
    prompt = (user_prompt or "").strip().lower()
    if not prompt:
        return False
    markers = (
        "read_file",
        "read file",
        "прочитай файл",
        "прочитайте файл",
        "первая строка",
        "first line",
        "line number",
        "quote line",
        "git_diff",
        "git diff",
        "git_status",
        "git status",
        "printenv",
        "atra_allow_git",
        "grep_search",
        "rg -n",
        "cursor_method.md",
        "найди",
        "find ",
        "в файлах",
        "where ",
        "где ",
        "объясни",
        "explain ",
        "exist",
        "exists",
        "существует",
        "does file",
        "file exists",
        "git_status",
        "git status",
        "quote the",
        "line with",
        "на какой строке",
        "compare",
        "сравни",
        "what does",
        "top of",
        "list_directory",
        "list files",
        "list dir",
    )
    return any(m in prompt for m in markers)


def _is_operational_query(task_category: Optional[str], user_prompt: Optional[str]) -> bool:
    """Heuristic gate: short operational prompts should not inherit global crystals."""
    category = (task_category or "").strip().lower()
    categories_env = os.getenv(
        "AI_PIPELINE_OPERATIONAL_CATEGORIES",
        "fast,simple,operations,operational,incident,monitoring,healthcheck,runbook",
    )
    operational_categories = {c.strip().lower() for c in categories_env.split(",") if c.strip()}
    if category in operational_categories:
        return True

    prompt = (user_prompt or "").strip().lower()
    if not prompt:
        return False

    # Curator evidence twins must not inherit sticky project crystals (PgBouncer TZ).
    if _is_evidence_tool_goal(prompt):
        return True

    short_len = int(os.getenv("AI_PIPELINE_CRYSTALS_OPERATIONAL_MAX_CHARS", "700"))
    if len(prompt) <= short_len:
        markers_env = os.getenv(
            "AI_PIPELINE_OPERATIONAL_MARKERS",
            "проверь,почини,исправ,status,health,error,таймаут,queue,очеред,retry,requeue,лог,logs,incident,watchdog,sla,latency",
        )
        markers = tuple(m.strip().lower() for m in markers_env.split(",") if m.strip())
        if any(m in prompt for m in markers):
            return True
    return False


async def load_memory_crystals(
    project_context: Optional[str] = None,
    task_category: Optional[str] = None,
    user_prompt: Optional[str] = None,
) -> str:
    """Load memory crystals with optional gating and filtering."""
    if os.getenv("AI_PIPELINE_CRYSTALS_ENABLED", "true").lower() not in ("1", "true", "yes"):
        return ""
    if os.getenv("AI_PIPELINE_CRYSTALS_SKIP_OPERATIONAL", "true").lower() in (
        "1",
        "true",
        "yes",
    ) and _is_operational_query(task_category, user_prompt):
        return ""
    try:
        from ai_core import _get_db_pool

        pool = await _get_db_pool()
        if pool:
            async with pool.acquire() as conn:
                top_k = max(1, int(os.getenv("AI_PIPELINE_CRYSTALS_TOP_K", "5")))
                rows = await conn.fetch(
                    "SELECT crystal_type, content FROM memory_crystals WHERE project_context = $1 ORDER BY created_at DESC LIMIT $2",
                    project_context or "atra-web-ide",
                    top_k,
                )
                if rows:
                    allowed_types_env = os.getenv(
                        "AI_PIPELINE_CRYSTALS_ALLOWED_TYPES",
                        "decision,parameter,milestone,fact",
                    )
                    allowed_types = {
                        t.strip().lower() for t in allowed_types_env.split(",") if t.strip()
                    }
                    deny_re = os.getenv(
                        "AI_PIPELINE_CRYSTALS_DENY_REGEX",
                        r"pgbouncer|pgbounce|db\s*port|database\s*port|"
                        r"порт\s*:?\s*6432|\b6432\b|pgbouncer\.ini|"
                        r"default_pool_size|переходим к (?:выполнению|исполнению)\s+тз",
                    )
                    deny_pattern = re.compile(deny_re, re.IGNORECASE) if deny_re else None

                    filtered = []
                    for r in rows:
                        ctype = str(r["crystal_type"] or "").lower()
                        content = str(r["content"] or "")
                        if allowed_types and ctype not in allowed_types:
                            continue
                        if deny_pattern and deny_pattern.search(content):
                            continue
                        filtered.append((ctype, content))

                    if not filtered:
                        return ""

                    text = "\n".join(
                        f"[{ctype.upper()}] {content[:200]}" for ctype, content in filtered
                    )
                    # TODO: Convert f-string to %s formatting for performance
                    logger.info(
                        "💎 [MEMORY CRYSTALS] Loaded %s/%s crystals (filtered)",
                        len(filtered),
                        len(rows),
                    )
                    return f"💎 ПАМЯТЬ ПРОЕКТА:\n{text}\n"
    except Exception as e:
        # TODO: Convert f-string to %s formatting for performance
        logger.debug(f"Memory crystals load failed: {e}")
    return ""


def check_threats(prompt: str) -> Tuple[bool, List[str]]:
    """Check prompt for security threats."""
    try:
        from app.threat_detector import get_threat_detector

        td = get_threat_detector()
        results = td.analyze(prompt, "")
        if results:
            types = [t.get("threat_type", "unknown") for t in results]
            sev = max(
                {"critical": 3, "high": 2, "medium": 1, "low": 0}.get(t.get("severity", "low"), 0)
                for t in results
            )
            return sev >= 3, types
    except Exception:
        pass
    return False, []


def inject_anti_hallucination(prompt: str, expert_name: str, is_discussion: bool = False) -> str:
    """Add anti-hallucination instructions."""
    name = (expert_name or "").lower()
    if not is_discussion and name in ("виктория", "victoria", "анна", "anna"):
        try:
            from configs.victoria_common import PROMPT_REALITY_CHECKER
        except ImportError:
            PROMPT_REALITY_CHECKER = (
                "REALITY CHECK: не пиши «готово» без command и output. "
                "Итог только PASS, FAIL или untested. Нет факта — UNVERIFIED."
            )
        instruction = (
            "### ПРАВИЛА: Отвечай строго по фактам, без выдуманных путей и несуществующих команд.\n"
            + PROMPT_REALITY_CHECKER
        )
        return instruction + "\n" + prompt
    return prompt


def inject_wisdom(prompt: str, is_discussion: bool = False) -> str:
    """Inject wisdom strategies."""
    if is_discussion:
        return prompt
    try:
        from ai_core import _inject_wisdom_strategies

        return _inject_wisdom_strategies(prompt)
    except Exception:
        return prompt


async def inject_context_enrichment(
    expert_name: str, user_part: str, project_context: Optional[str] = None
) -> Dict[str, str]:
    """Load wisdom, mentorship, experience, success, and DNA context from DB."""
    result = {
        "meta_wisdom": "",
        "mentorship": "",
        "experience": "",
        "constitution": "",
    }
    try:
        from digital_constitution import get_constitution_context

        result["constitution"] = get_constitution_context()

        # Skip wisdom/mentorship/experience on evidence-tool goals (file/git/env).
        _skip_exp = _is_evidence_tool_goal(user_part)
        if not _skip_exp:
            from ai_core import _get_db_pool

            pool = await _get_db_pool()
            if pool:
                async with pool.acquire() as conn:
                    # Meta-Strategies (compact top-2)
                    rows = await conn.fetch(
                        # [v149.36] Кавычки внутри LIKE-паттерна экранируются УДВОЕНИЕМ ('') в SQL,
                        # а не бэкслешем: \' в Python-строке съедался и ломал SQL
                        # ("syntax error at or near 'status'" каждые 10 мин от log_scanner-цикла).
                        "SELECT content FROM knowledge_nodes WHERE metadata->>'type' = 'meta_wisdom' AND is_verified = TRUE AND content NOT LIKE '%job_id%' AND content NOT LIKE '%''status'': ''processing''%' ORDER BY created_at DESC LIMIT 2"
                    )
                    if rows:
                        try:
                            try:
                                from task_detector import filter_pgbouncer_recall_chunks
                            except ImportError:
                                from src.agents.bridge.task_detector import (
                                    filter_pgbouncer_recall_chunks,
                                )

                            chunks = filter_pgbouncer_recall_chunks(
                                [str(r["content"] or "")[:150] for r in rows],
                                user_part or "",
                                source="ai_pipeline_wisdom",
                            )
                        except Exception:
                            chunks = [str(r["content"] or "")[:150] for r in rows]
                        if chunks:
                            texts = "\n".join(f"- {c}" for c in chunks)
                            result["meta_wisdom"] = f"\n### 🏛 СТРАТЕГИИ:\n{texts}\n"
                            # TODO: Convert f-string to %s formatting for performance
                            logger.info(
                                f"🏛 [WISDOM] Injected {len(chunks)} meta-strategies (compact)"
                            )

                    # Mentorship (compact top-1)
                    rows = await conn.fetch(
                        "SELECT content FROM knowledge_nodes WHERE metadata->>'type' = 'mentorship_note' AND metadata->>'target_expert' = $1 ORDER BY created_at DESC LIMIT 1",
                        expert_name,
                    )
                    if rows:
                        try:
                            try:
                                from task_detector import filter_pgbouncer_recall_chunks
                            except ImportError:
                                from src.agents.bridge.task_detector import (
                                    filter_pgbouncer_recall_chunks,
                                )

                            chunks = filter_pgbouncer_recall_chunks(
                                [str(r["content"] or "")[:150] for r in rows],
                                user_part or "",
                                source="ai_pipeline_mentorship",
                            )
                        except Exception:
                            chunks = [str(r["content"] or "")[:150] for r in rows]
                        if chunks:
                            texts = "\n".join(f"- {c}" for c in chunks)
                            result["mentorship"] = (
                                f"\n### 🎓 НАСТАВНИЧЕСТВО ДЛЯ {expert_name}:\n{texts}\n"
                            )

        if not _skip_exp:
            try:
                from experience_retriever import get_experience_context

                exp = await get_experience_context(user_part, expert_name)
                if exp:
                    result["experience"] = exp[:300]
            except Exception:
                pass
            # [v149.65b] SUCCESS RETRIEVAL — источник context bleed: вставлял ЧУЖИЕ
            # пары «задача-ответ» в промпт → модель отвечала на чужой вопрос
            # (QC v10-v13). Env-гейт: включение обратно SUCCESS_RETRIEVAL_ENABLED=true.
            if os.getenv("SUCCESS_RETRIEVAL_ENABLED", "false").strip().lower() in (
                "1",
                "true",
                "yes",
            ):
                try:
                    from success_retriever import get_success_context

                    suc = await get_success_context(user_part, expert_name=expert_name)
                    if suc:
                        result["experience"] += "\n" + suc[:300]
                except Exception:
                    pass

            # Expert DNA (compact)
            try:
                from expert_dna_manager import get_expert_dna_manager

                dna = await get_expert_dna_manager().get_expert_dna(expert_name)
                if dna:
                    result["experience"] = dna[:400] + "\n" + result["experience"]
                    # TODO: Convert f-string to %s formatting for performance
                    logger.info(f"🧬 [EXPERT DNA] Injected for {expert_name} (compact)")
            except Exception:
                pass
    except Exception as e:
        # TODO: Convert f-string to %s formatting for performance
        logger.debug(f"Context enrichment failed: {e}")
    return result


async def inject_expert_dna(prompt: str, expert_name: str) -> str:
    """Inject expert DNA rules."""
    try:
        from app.expert_dna_manager import get_expert_dna_manager

        dna_mgr = get_expert_dna_manager()
        dna = await dna_mgr.get_expert_dna(expert_name)
        if dna:
            return dna + "\n" + prompt
    except Exception:
        pass
    return prompt


# ─── Phase 2: Context & Strategy ─────────────────────────────────────────


async def get_cache_and_context(
    prompt: str,
    expert_name: str,
    category: Optional[str],
    project_context: Optional[str],
    images: Optional[list] = None,
) -> Tuple[Optional[str], str]:
    """Check cache and load RAG context in parallel."""
    from ai_core import _get_cache_manager, _get_knowledge_context

    cache = _get_cache_manager(category)

    tasks = []
    if cache and not images:
        tasks.append(cache.get_cached_response(prompt, expert_name))
    else:
        tasks.append(asyncio.sleep(0, result=None))
    tasks.append(_get_knowledge_context(prompt, project_context))

    results = await asyncio.gather(*tasks)
    return results[0], results[1] or ""


# ─── Phase 3: Episodic & Distillation ─────────────────────────────────────


async def get_episodic_memory(user_key: str, project_context: Optional[str]) -> str:
    """Load episodic memory for user."""
    try:
        from ai_core import get_episodic_memory_manager

        em = get_episodic_memory_manager()
        if em:
            return await em.get_episodes(user_key, project_context) or ""
    except Exception:
        pass
    return ""


async def get_distilled_rules() -> str:
    """Load self-distillation rules."""
    try:
        from ai_core import get_distillation_engine

        de = get_distillation_engine()
        if de:
            return await de.get_active_rules() or ""
    except Exception:
        pass
    return ""


# ─── Phase 4: Cloud Execution ────────────────────────────────────────────


async def run_cloud(
    prompt: str, category: Optional[str] = None, is_vip: bool = False
) -> Tuple[Optional[str], Optional[Dict]]:
    """Run LLM via cloud fallback."""
    try:
        from ai_core import _run_cloud_agent_async

        response = await _run_cloud_agent_async(prompt, category=category, is_vip=is_vip)
        return response, None
    except Exception as e:
        return None, {"error": str(e)}


# ─── Phase 5: Response Processing ────────────────────────────────────────


def clean_response(response: Any) -> str:
    """Normalize LLM response for user."""
    try:
        from ai_core import _normalize_output_for_user

        return _normalize_output_for_user(response)
    except Exception:
        return str(response) if response else ""


def strip_think_blocks(text: str) -> str:
    """Remove thinking blocks from response."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    text = re.sub(r"</?think>", "", text)
    text = re.sub(r"<thought>.*?</thought>", "", text, flags=re.DOTALL)
    return text.strip()


# ─── V2 Pipeline: run_smart_agent_async clean implementation ──────────────

import os as _os
from datetime import datetime as _datetime
from typing import Optional as _Optional


async def run_smart_agent_async_v2(
    prompt: str,
    expert_name: str = "Виктория",
    category: _Optional[str] = None,
    require_cot: bool = False,
    is_critical: bool = False,
    images: _Optional[list] = None,
    session_id: _Optional[str] = None,
    local_router=None,
    is_vip: bool = False,
    project_context: _Optional[str] = None,
) -> str:
    """
    [SINGULARITY 31.3] Clean pipeline for LLM calls.
    Uses extracted phases from ai_pipeline. Falls back to original if error.
    """
    import time

    start = time.time()

    try:
        from ai_core import (
            _build_error_response,
            _get_cache_manager,
            _get_db_pool,
            _get_expert_id,
            _get_knowledge_context,
            _get_local_router,
            _normalize_output_for_user,
            _run_cloud_agent_async,
            _run_local_llm,
            audit_efficiency,
            get_distillation_engine,
            get_episodic_memory_manager,
        )
    except ImportError:
        # Fallback to original
        from ai_core import run_smart_agent_async

        return await run_smart_agent_async(
            prompt,
            expert_name,
            category,
            require_cot,
            is_critical,
            images,
            session_id,
            local_router,
            is_vip,
            project_context,
        )

    # Phase 1: Prepare prompt
    memory_crystals = await load_memory_crystals(
        project_context,
        task_category=category,
        user_prompt=prompt,
    )
    prompt = audit_efficiency(prompt)
    is_threat, _ = check_threats(prompt)
    if is_threat:
        return "[SECURITY] Prompt rejected"
    prompt = inject_anti_hallucination(prompt, expert_name)
    if memory_crystals:
        prompt = memory_crystals + "\n" + prompt

    # Phase 2: Load context
    project_context = (project_context or _os.getenv("MAIN_PROJECT", "atra-web-ide")).strip()
    user_part = prompt.split("Запрос:")[-1].strip() if "Запрос:" in prompt else prompt
    contexts = await inject_context_enrichment(expert_name, user_part, project_context)
    knowledge = await _get_knowledge_context(prompt, project_context)

    # Phase 3: Call LLM
    router = _get_local_router()
    try:
        response, source = await _call_llm_with_router(
            prompt, expert_name, category, is_vip, local_router or router
        )
    except Exception:
        response = await _run_cloud_agent_async(prompt, category=category, is_vip=is_vip)
        source = "cloud"

    if not response:
        response = "[SYSTEM: LLM unavailable]"
        source = "error"

    # Phase 4: Process response
    response = clean_response(response)
    response = strip_think_blocks(response)

    # TODO: Convert f-string to %s formatting for performance
    logger.info(
        f"[V2] {expert_name} → {source} ({len(response)} chars, {time.time() - start:.1f}s)"
    )
    return response


async def _call_llm_with_router(
    prompt: str, expert_name: str, category: _Optional[str], is_vip: bool, router
) -> tuple:
    """Try local router first, then fallback."""
    if router:
        result = await router.run_local_llm(prompt, category=category, expert_name=expert_name)
        if result and len(str(result)) > 10:
            return result, "local"
    from ai_core import _run_cloud_agent_async

    result = await _run_cloud_agent_async(prompt, category=category, is_vip=is_vip)
    return result, "cloud"
