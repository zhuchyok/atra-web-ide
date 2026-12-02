import asyncio
import atexit
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import asyncpg

# [v149.54] Гарантия подписи всех пулов процесса (task_status_audit/app_name)
try:
    from db_signature import install as _install_db_signature

    _install_db_signature()
except ImportError:
    try:
        from app.db_signature import install as _install_db_signature

        _install_db_signature()
    except ImportError:
        pass

try:
    from aiohttp import web

    _AIOHTTP_AVAILABLE = True
except ImportError:
    _AIOHTTP_AVAILABLE = False
    web = None

try:
    from prometheus_client import Counter, Gauge, Histogram

    _PROMETHEUS_AVAILABLE = True
except ImportError:
    _PROMETHEUS_AVAILABLE = False
    Counter = Histogram = Gauge = None

if _PROMETHEUS_AVAILABLE:
    _worker_tasks_total = Counter(
        "worker_tasks_total", "Total tasks processed", ["queue", "status"]
    )
    _worker_task_duration_seconds = Histogram(
        "worker_task_duration_seconds", "Task execution duration", ["queue"]
    )
    _worker_active = Gauge(
        "worker_active_tasks", "Number of active tasks being processed", ["queue"]
    )

# Сингулярность 10.0: Импорты с поддержкой разных путей (Docker/Local)
try:
    from ai_core import run_smart_agent_async
    from expert_contract import ExpertContract
    from knowledge_fabric import get_knowledge_fabric
    from react_agent import ReActAgent
    from redis_manager import redis_manager
    from services.knowledge_service import knowledge_service
except ImportError:
    try:
        from app.ai_core import run_smart_agent_async
        from app.expert_contract import ExpertContract
        from app.knowledge_fabric import get_knowledge_fabric
        from app.react_agent import ReActAgent
        from app.redis_manager import redis_manager
        from app.services.knowledge_service import knowledge_service
    except ImportError:
        # Fallback для тестов или специфических окружений
        import sys

        sys.path.append(os.path.dirname(os.path.abspath(__file__)))
        from ai_core import run_smart_agent_async
        from redis_manager import redis_manager
        from services.knowledge_service import knowledge_service

        try:
            from react_agent import ReActAgent
        except ImportError:
            ReActAgent = None

try:
    from task_isolation import (
        isolation_enabled,
        judge_should_skip,
        resolve_adopt_identity,
        with_task_isolation,
    )
except ImportError:
    from app.task_isolation import (
        isolation_enabled,
        judge_should_skip,
        resolve_adopt_identity,
        with_task_isolation,
    )

try:
    from ollama_slot_pin import pinned_options
except ImportError:
    from app.ollama_slot_pin import pinned_options

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("ExpertWorker")

DB_URL = os.getenv("DATABASE_URL")

# [v149.58] JUDGE-GATE: рубричная оценка ответа судьёй перед completed.
# Принцип владельца (качество > скорость): слабый ответ → 1 перегенерация с
# фидбеком, а не «completed как есть». Судья — лёгкая модель на РУКАХ (11437),
# fail-open: судья недоступен → гейт пропускается, задачи не блокируются.
JUDGE_GATE_ENABLED = os.getenv("JUDGE_GATE_ENABLED", "true").lower() in ("1", "true", "yes")
JUDGE_GATE_MIN_SCORE = float(os.getenv("JUDGE_GATE_MIN_SCORE", "6"))
JUDGE_GATE_MAX_REGEN = int(os.getenv("JUDGE_GATE_MAX_REGEN", "1"))
# [v150.26] SELF-HEAL: при Adversarial Rejection задача не fail'ится сразу,
# а перегенерируется с УЧЁТОМ причины отказа (текст из attack_report критика).
SELF_HEAL_MAX_REGEN = int(os.getenv("SELF_HEAL_MAX_REGEN", "2"))
JUDGE_GATE_URL = os.getenv("JUDGE_GATE_URL", "http://host.docker.internal:11437/api/chat")
JUDGE_GATE_MODEL = os.getenv("JUDGE_GATE_MODEL", "phi3.5:3.8b")
# [v149.58] Фолбэк-полоса судьи: если руки (11437) перегружены — судим на
# coder-инстансе (11436), он отдельный планировщик и редко забит.
# [v149.62] coder-фолбэк УДАЛЁН: qwen2.5-coder как судья текстов ненадёжен —
# 24.10 при hands-503 выдавал score=1 почти всем (массовое ложное клеймение
# low_quality). Судим только на руках; недоступны — fail-open (гейт молчит).
JUDGE_GATE_FALLBACK_URL = os.getenv("JUDGE_GATE_FALLBACK_URL", "")
JUDGE_GATE_FALLBACK_MODEL = os.getenv("JUDGE_GATE_FALLBACK_MODEL", "")
# 240с: принцип владельца — скорость не важна. Судья ЖДЁТ очереди на руках,
# а не отключает гейт при нагрузке; fail-open остаётся на реальные сбои.
JUDGE_GATE_TIMEOUT = float(os.getenv("JUDGE_GATE_TIMEOUT", "240"))


def _ollama_url_for_model(model: Optional[str]) -> str:
    """Route coder to dedicated Ollama. Wisdom never goes to 11434/11436."""
    m = (model or "").strip()
    if m and "wisdom" in m.lower():
        return (
            os.getenv("MLX_API_URL")
            or os.getenv("MLX_BASE_URL")
            or "http://host.docker.internal:11435"
        ).rstrip("/")
    base_default = os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434").rstrip("/")
    executor_model = os.getenv("VICTORIA_EXECUTOR_MODEL", "victoria-wisdom-24k:latest")
    if (
        m
        and "wisdom" not in str(executor_model).lower()
        and (m == executor_model or m.rstrip(":latest") == executor_model.rstrip(":latest"))
    ):
        return os.getenv("OLLAMA_EXECUTOR_BASE_URL", base_default).rstrip("/")
    if m and "coder" in m.lower():
        return os.getenv("OLLAMA_EXECUTOR_BASE_URL", base_default).rstrip("/")
    # [v150.27] phi-утечка на 11434: phi3.5 — модель РУК, гонять её на мозгевой
    # порт запрещено контрактом v150.8 (guard выгружает, воркеры снова грузят).
    if m.startswith("phi3.5"):
        return (os.getenv("OLLAMA_HANDS_URL") or "http://host.docker.internal:11437").rstrip("/")
    return base_default


try:
    from app.expert_stream_routing import SHARED_EXPERT_STREAM, worker_stream_name
except ImportError:
    from expert_stream_routing import SHARED_EXPERT_STREAM, worker_stream_name
try:
    from app.stream_reclaim import (
        classify_pending,
        live_consumers_from_hash,
        pending_id,
        should_xack_after_process,
    )
except ImportError:
    from stream_reclaim import (
        classify_pending,
        live_consumers_from_hash,
        pending_id,
        should_xack_after_process,
    )

_expert_name_env = os.getenv("EXPERT_NAME", "").strip()
STREAM_NAME = worker_stream_name(_expert_name_env)
GROUP_NAME = "expert_workers"
# [v149.44] hostname одинаков у части воркеров -> один consumer на всех:
# autoclaim перебрасывал задачи между процессами = дублирование выполнения.
CONSUMER_NAME = f"worker_{os.uname()[1]}_{uuid.uuid4().hex[:8]}"
RUNTIME_WORKER_HEARTBEAT_KEY = os.getenv(
    "RUNTIME_WORKER_HEARTBEAT_KEY", "runtime:expert_heartbeats"
)
RUNTIME_WORKER_HEARTBEAT_TTL_SEC = int(os.getenv("RUNTIME_WORKER_HEARTBEAT_TTL_SEC", "90"))
HITL_ENFORCE_HIGH_RISK_TASKS = os.getenv("HITL_ENFORCE_HIGH_RISK_TASKS", "false").lower() in (
    "true",
    "1",
    "yes",
)
HITL_APPROVAL_TIMEOUT_SEC = int(os.getenv("HITL_APPROVAL_TIMEOUT_SEC", "900"))
HITL_HIGH_RISK_LEVELS = {
    item.strip().lower()
    for item in os.getenv("HITL_HIGH_RISK_LEVELS", "high,critical").split(",")
    if item.strip()
}

# Глобальный пул соединений (Singularity 21.9: Один пул — один процесс)
_db_pool = None
_last_success_ts = 0

# [SINGULARITY 30.0] Preemption State Tracking
# Maps task_id (str) -> pid (int) of the background process
_active_background_tasks: Dict[str, int] = {}
# List of suspended task_ids
_suspended_tasks: List[str] = []
_inference_executor = None


def _get_inference_executor():
    """DI-style singleton ThreadPoolExecutor for heavy inference wrappers."""
    global _inference_executor
    if _inference_executor is None:
        from concurrent.futures import ThreadPoolExecutor

        _inference_executor = ThreadPoolExecutor(max_workers=1)
    return _inference_executor


def _shutdown_inference_executor():
    global _inference_executor
    if _inference_executor is not None:
        try:
            _inference_executor.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass
        _inference_executor = None


atexit.register(_shutdown_inference_executor)


def _is_truthy_env(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _extract_monster_audit_path(description: str, metadata: Dict) -> Optional[str]:
    """Extract target Python file path from monster delegation audit prompt."""
    for key in ("source_path", "file_path", "target_file", "path"):
        value = metadata.get(key) if isinstance(metadata, dict) else None
        if isinstance(value, str) and value.strip().endswith(".py"):
            return value.strip().rstrip(".,:;)")

    path_patterns = (
        r"(/app/[^\s,;:]+\.py)",
        r"(/Users/[^\s,;:]+\.py)",
        r"(knowledge_os/[^\s,;:]+\.py)",
    )
    for pattern in path_patterns:
        match = re.search(pattern, description)
        if match:
            return match.group(1).rstrip(".,:;)")
    return None


def _resolve_existing_python_path(raw_path: str) -> Optional[str]:
    if not raw_path:
        return None

    candidates = [raw_path]
    clean = raw_path.lstrip("./")
    if clean.startswith("app/"):
        candidates.append(f"/app/{clean}")
    else:
        candidates.append(f"/app/{clean}")
        candidates.append(f"/app/knowledge_os/{clean}")
    if clean.startswith("knowledge_os/"):
        candidates.append(f"/app/{clean}")
    else:
        candidates.append(f"/app/knowledge_os/{clean}")
    candidates.append(os.path.join(os.getcwd(), clean))

    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


_MEMBERSHIP_NEEDLE_RE = re.compile(
    r"""(?P<q>['"])(?P<body>(?:(?!(?P=q)).)*)(?P=q)\s+(?:not\s+)?in\b""",
    re.IGNORECASE,
)


def _line_has_runtime_pip_install(line: str) -> bool:
    """Detect runtime pip execution, not checker conditions/prompts."""
    normalized = (line or "").lower()
    if "pip" not in normalized or "install" not in normalized:
        return False
    # Membership meta-check: code that LOOKS FOR pip install string (incl. not in).
    for m in _MEMBERSHIP_NEEDLE_RE.finditer(line or ""):
        body = m.group("body").lower()
        if "pip" in body and "install" in body:
            return False
    if "not in text" in normalized or "not in normalized" in normalized:
        return False
    if "subprocess." in normalized:
        return True
    if "os.system(" in normalized:
        return True
    return False


def _run_monster_pip_runtime_audit(description: str, metadata: Dict) -> Optional[str]:
    """
    Fast deterministic audit for prompts like:
    "проверь файл ... есть ли pip install в рантайме".
    Returns None when prompt is not applicable or file is unavailable.
    """
    if not _is_truthy_env(os.getenv("MONSTER_AUDIT_FAST_PATH", "true"), default=True):
        return None

    prompt = (description or "").lower()
    if "pip install" not in prompt:
        return None
    if "проверь файл" not in prompt and "check file" not in prompt:
        return None

    raw_path = _extract_monster_audit_path(description or "", metadata or {})
    if not raw_path:
        return "НЕ МОГУ ПРОВЕРИТЬ: путь к файлу не распознан в задаче."
    resolved_path = _resolve_existing_python_path(raw_path)
    if not resolved_path:
        return f"ФАЙЛ НЕ НАЙДЕН: {raw_path}"

    # INVARIANT (#65): scan ONLY file lines from resolved_path — never goal/prompt.
    findings: List[str] = []
    try:
        with open(resolved_path, encoding="utf-8", errors="ignore") as f:
            for idx, line in enumerate(f, 1):
                if _line_has_runtime_pip_install(line):
                    findings.append(f"{resolved_path}:{idx}: {line.strip()[:220]}")
    except Exception as err:
        return f"ПРОБЛЕМА\nФайл: {resolved_path}\nНе удалось провести проверку файла: {err}"

    if findings:
        citations = "\n".join(f"- {line}" for line in findings[:5])
        return (
            f"ПРОБЛЕМА\nФайл: {resolved_path}\nНайдены признаки runtime pip install:\n{citations}"
        )

    return (
        "ОК\n"
        f"Файл: {resolved_path}\n"
        "Runtime вызовов pip install через subprocess/os.system/python -m pip install не обнаружено."
    )


def _run_monster_secret_header_audit(description: str, metadata: Dict) -> Optional[str]:
    """
    Deterministic audit for prompts like:
    "есть ли hardcoded секреты/пароли в первых 30 строках".
    """
    if not _is_truthy_env(os.getenv("MONSTER_AUDIT_FAST_PATH", "true"), default=True):
        return None

    prompt = (description or "").lower()
    is_secret_prompt = ("hardcoded" in prompt or "секрет" in prompt or "парол" in prompt) and (
        "первых 30 строк" in prompt or "first 30 lines" in prompt
    )
    if not is_secret_prompt:
        return None

    raw_path = _extract_monster_audit_path(description or "", metadata or {})
    if not raw_path:
        return None
    resolved_path = _resolve_existing_python_path(raw_path)
    if not resolved_path:
        return None

    suspicious: List[str] = []
    # Heuristics: assignment-like patterns with sensitive keywords.
    # Skip obviously safe env lookups and placeholders.
    key_markers = ("password", "passwd", "secret", "token", "apikey", "api_key", "private_key")
    safe_markers = ("os.getenv", "environ.get", "${", "<secret>", "changeme", "example", "dummy")
    try:
        with open(resolved_path, encoding="utf-8", errors="ignore") as f:
            for idx, line in enumerate(f, 1):
                if idx > 30:
                    break
                stripped = line.strip()
                lowered = stripped.lower()
                if not stripped or stripped.startswith("#"):
                    continue
                if not any(marker in lowered for marker in key_markers):
                    continue
                if "=" not in stripped:
                    continue
                if any(safe in lowered for safe in safe_markers):
                    continue
                if re.search(r"=\s*[\"'][^\"']{3,}[\"']", stripped):
                    suspicious.append(f"{resolved_path}:{idx}: {stripped[:220]}")
    except Exception as err:
        return f"ПРОБЛЕМА\nФайл: {resolved_path}\nНе удалось провести проверку файла: {err}"

    if suspicious:
        citations = "\n".join(f"- {line}" for line in suspicious[:5])
        return (
            "ПРОБЛЕМА\n"
            f"Файл: {resolved_path}\n"
            "В первых 30 строках найдены потенциально hardcoded секреты/пароли:\n"
            f"{citations}"
        )

    return f"ОК\nФайл: {resolved_path}\nВ первых 30 строках hardcoded секреты/пароли не обнаружены."


async def _publish_worker_runtime_heartbeat(expert_name: str):
    """Publish liveness for orchestrator assignment decisions."""
    client = await redis_manager.get_client()
    payload = json.dumps(
        {
            "ts": int(time.time()),
            "consumer": CONSUMER_NAME,
            "pid": os.getpid(),
            "expert_name": expert_name,
            "last_success_ts": _last_success_ts,
        }
    )
    await client.hset(RUNTIME_WORKER_HEARTBEAT_KEY, expert_name, payload)


async def get_db_pool():
    """Возвращает глобальный пул соединений с БД"""
    global _db_pool
    if _db_pool is None:
        _db_pool = await asyncpg.create_pool(
            DB_URL,
            min_size=1,
            max_size=5,
            max_inactive_connection_lifetime=300,
            command_timeout=60,
        )
    return _db_pool


async def judge_gate_score(question: str, answer: str, task_id: str = ""):
    """[v149.58] Судья качества: score 1-10 + замечания. (None, None) = судья недоступен."""
    import httpx

    if not str(answer or "").strip():
        logger.info("[JUDGE-GATE] skip empty")
        return None, "empty_answer"
    if judge_should_skip(question=question, answer=answer, current_task_id=task_id):
        logger.info("[JUDGE-GATE] skip mismatch")
        return None, "context_mismatch"

    prompt = (
        "Ты строгий контролёр качества ответов. Оцени ОТВЕТ ассистента относительно ЗАДАНИЯ "
        "по шкале 1-10: 9-10 — полный конкретный ответ по существу с фактами; 6-8 — в целом "
        "отвечает, но есть пробелы; 1-5 — не отвечает на вопрос, отговорки, вода, пустые обещания.\n\n"
        f"ЗАДАНИЕ: {str(question)[:1200]}\n\n"
        f"ОТВЕТ: {str(answer)[:2500]}\n\n"
        'Верни ТОЛЬКО JSON: {"score": <1-10>, "issues": "<главные недостатки одной фразой или пусто>"}'
    )
    try:
        last_err = None
        for base_url, model in (
            (JUDGE_GATE_URL, JUDGE_GATE_MODEL),
            *(
                ((JUDGE_GATE_FALLBACK_URL, JUDGE_GATE_FALLBACK_MODEL),)
                if JUDGE_GATE_FALLBACK_URL
                else ()
            ),
        ):
            try:
                async with httpx.AsyncClient(timeout=JUDGE_GATE_TIMEOUT) as client:
                    resp = await client.post(
                        base_url,
                        json={
                            "model": model,
                            "messages": [{"role": "user", "content": prompt}],
                            "stream": False,
                            "format": "json",
                            "options": pinned_options(
                                model,
                                extra={"num_predict": 200, "temperature": 0.1},
                            ),
                        },
                    )
                if resp.status_code != 200:
                    last_err = f"{base_url} -> {resp.status_code}"
                    continue
                data = json.loads(resp.json().get("message", {}).get("content", "{}"))
                score = float(data.get("score", 0))
                if score < 1 or score > 10:
                    last_err = f"{base_url} -> bad score {score}"
                    continue
                return score, str(data.get("issues", "") or "")
            except Exception as attempt_err:
                last_err = attempt_err
                continue
        logger.debug(f"[JUDGE-GATE] judge unavailable, fail-open: {last_err}")
        return None, None
    except Exception as judge_err:
        logger.debug(f"[JUDGE-GATE] judge unavailable, fail-open: {judge_err}")
        return None, None


# [SINGULARITY 26.1] AgentScope Actor Model Integration
# Try real agentscope first, fall back to lightweight shim (same interface)
try:
    from agentscope.agent import AgentBase
    from agentscope.message import Msg

    _AGENTSCOPE_REAL = True
    logger.info("✅ [ACTOR] Using real AgentScope library")
except ImportError:
    try:
        from agentscope.agents import AgentBase  # legacy path (agentscope < 1.0)
        from agentscope.message import Msg

        _AGENTSCOPE_REAL = True
        logger.info("✅ [ACTOR] Using real AgentScope library (legacy path)")
    except ImportError:
        try:
            from agentscope_shim import AgentBase, Msg

            _AGENTSCOPE_REAL = False
            logger.info("⚡ [ACTOR] Using AgentScope shim (minimal fallback)")
        except ImportError:
            AgentBase = object
            Msg = dict
            _AGENTSCOPE_REAL = False
            logger.warning("⚠️ [ACTOR] No AgentScope or shim available")


class VictoriaExpertActor(AgentBase):
    """
    [AGENT SCOPE] Expert as a Distributed Actor.
    Implements 'Let it crash' philosophy and isolated state.
    [SINGULARITY 26.2] Swarm & Handoff Support.
    [SINGULARITY 26.3] Event Sourcing & State Recovery.
    Works with real agentscope OR with the lightweight agentscope_shim.
    """

    def __init__(self, name: str, role: str, persona: str, task_id: str = None):
        super().__init__(name=name, sys_prompt=persona)
        self.role = role
        self.task_id = task_id
        self._db_pool = None

    async def _get_conn(self):
        if not self._db_pool:
            self._db_pool = await get_db_pool()
        return self._db_pool

    async def record_event(self, event_type: str, payload: dict):
        """Записать событие в лог (Event Sourcing)"""
        pool = await self._get_conn()

        # [FIX 28.9] Handle non-UUID task IDs (e.g. from R&D or manual triggers)
        task_uuid = None
        if self.task_id:
            try:
                task_uuid = uuid.UUID(self.task_id)
            except ValueError:
                # TODO: Convert f-string to %s formatting for performance
                logger.info(f"DEBUG: Non-UUID task_id detected: {self.task_id}")
                payload["original_task_id"] = self.task_id

        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO actor_events (actor_name, task_id, event_type, payload) VALUES ($1, $2, $3, $4)",
                self.name,
                task_uuid,
                event_type,
                json.dumps(payload),
            )

    async def save_snapshot(self):
        """Сохранить полный снимок состояния"""
        state = self.state_dict()
        pool = await self._get_conn()

        task_uuid = None
        if self.task_id:
            try:
                task_uuid = uuid.UUID(self.task_id)
            except ValueError:
                pass

        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO actor_states (actor_name, task_id, state_data) VALUES ($1, $2, $3)",
                self.name,
                task_uuid,
                json.dumps(state),
            )

    async def recover_state(self):
        """Восстановить состояние из последнего снимка и лога событий"""
        if not self.task_id:
            return

        task_uuid = None
        try:
            task_uuid = uuid.UUID(self.task_id)
        except ValueError:
            return  # Cannot recover if not a valid UUID in DB

        pool = await self._get_conn()
        async with pool.acquire() as conn:
            snapshot = await conn.fetchrow(
                "SELECT state_data FROM actor_states WHERE actor_name = $1 AND task_id = $2 ORDER BY created_at DESC LIMIT 1",
                self.name,
                task_uuid,
            )
            if snapshot:
                self.load_state_dict(json.loads(snapshot["state_data"]))
                # TODO: Convert f-string to %s formatting for performance
                logger.info(f"🔄 [RECOVERY] {self.name} restored from snapshot.")

    def reply(self, x: dict = None) -> dict:
        # Sync stub for AgentScope pipeline compatibility.
        # Real async processing goes through process_async() called from process_task().
        # TODO: Convert f-string to %s formatting for performance
        logger.info(f"🎭 [ACTOR:{self.name}] Processing message (sync stub)...")
        if x and "content" in x:
            asyncio.create_task(self.record_event("receive_message", {"content": x["content"]}))
        res = {
            "role": "assistant",
            "content": f"[Actor {self.name}: use process_async() for real work]",
            "name": self.name,
        }
        asyncio.create_task(self.record_event("reply_generated", res))
        return res

    async def process_async(self, task_description: str, category: str = "general") -> str:
        """Real async task processing via ai_core (the live replacement for stub reply())."""
        await self.record_event("task_started", {"description": task_description[:200]})

        # [SINGULARITY 28.2] Add contract enforcement to prompt
        try:
            from cursor_method import CURSOR_METHOD_PROMPT
        except ImportError:
            from app.cursor_method import CURSOR_METHOD_PROMPT

        contract_instruction = ExpertContract.format_prompt_instruction()
        full_prompt = f"{CURSOR_METHOD_PROMPT}{task_description}\n\n{contract_instruction}"

        import hashlib as _hashlib

        result = await run_smart_agent_async(
            full_prompt,
            expert_name=self.name,
            category=category,
            # [v149.65] изоляция per-call: хэш промпта вместо task_id (в этом
            # методе его нет) — сессии разных вызовов не смешиваются
            session_id="agent:" + _hashlib.md5(full_prompt.encode()).hexdigest()[:12],
        )
        text = str(result.get("result") if isinstance(result, dict) else result)
        await self.record_event("task_finished", {"result_len": len(text)})
        return text

    async def initiate_handoff(
        self, to_expert: str, task: str, context: dict, contract: dict = None
    ):
        """Инициализировать передачу задачи другому эксперту (Singularity 26.2)"""
        try:
            await self.record_event("handoff_initiated", {"to": to_expert, "task": task})
            from explicit_handoffs import get_handoff_manager

            manager = get_handoff_manager()
            if manager:
                handoff = manager.create_handoff(
                    from_agent=self.name,
                    to_agent=to_expert,
                    task=task,
                    context=context,
                    expected_output=f"Result matching contract: {contract}",
                )
                if contract:
                    handoff.validation_schema = contract
                # TODO: Convert f-string to %s formatting for performance
                logger.info(f"🚀 [SWARM] {self.name} initiated handoff to {to_expert}")
                return handoff
        except Exception as e:
            # TODO: Convert f-string to %s formatting for performance
            logger.error(f"❌ [SWARM] Handoff initiation failed: {e}")
        return None


async def _mark_llm_call(conn, task_id: str) -> None:
    """[BUG FIX] Обновляет last_llm_call_at перед реальным LLM-вызовом.
    Защита от RAG-infinite-loop: сбрасывалка проверяет это поле, а не updated_at
    (который обновляет heartbeat каждые 15с, маскируя зависание в RAG-фазе).
    Google SRE principle: track the operation that matters, not the heartbeat proxy.
    [v150.71] last_real_progress_at — та же колонка, что смотрит cognitive_quality_gate.
    Overflow раньше её не писал → hung in_progress с NULL не считался stale.
    """
    try:
        try:
            uuid.UUID(str(task_id))
        except ValueError:
            return
        await conn.execute(
            "UPDATE tasks SET last_llm_call_at = NOW(), last_real_progress_at = NOW() "
            "WHERE id = $1 AND status = 'in_progress'",
            task_id,
        )
    except Exception as _e:
        # TODO: Convert f-string to %s formatting for performance
        logger.debug(f"[LLM_CALL_MARK] Failed to update last_llm_call_at for {task_id}: {_e}")


def _as_uuid_str(value: Optional[str]) -> Optional[str]:
    """Return canonical UUID string or None."""
    if not value:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError):
        return None


async def _upsert_identity_mapping(conn, external_task_id: str, canonical_task_id: str) -> None:
    """Persist short-id to UUID mapping for cross-system synchronization."""
    if not external_task_id or not canonical_task_id:
        return
    if external_task_id == canonical_task_id:
        return
    try:
        exists = await conn.fetchval(
            "SELECT 1 FROM tasks WHERE id = $1::uuid",
            str(canonical_task_id),
        )
        if not exists:
            return
        await conn.execute(
            """
            INSERT INTO task_identity_map (external_task_id, canonical_task_id)
            VALUES ($1, $2::uuid)
            ON CONFLICT (external_task_id)
            DO UPDATE SET canonical_task_id = EXCLUDED.canonical_task_id,
                          updated_at = NOW()
            """,
            str(external_task_id),
            str(canonical_task_id),
        )
    except asyncpg.exceptions.UndefinedTableError:
        # Backward compatibility while migration is rolling out.
        pass
    except asyncpg.exceptions.ForeignKeyViolationError:
        pass
    except Exception as map_err:
        logger.debug(
            f"⚠️ [TASK-ID] Failed to upsert task identity map {external_task_id} -> {canonical_task_id}: {map_err}"
        )


async def _resolve_canonical_task_id(
    conn, external_task_id: str, metadata: dict
) -> tuple[Optional[str], str]:
    """
    Resolve canonical Postgres UUID for a task from direct ID, metadata, or mapping table.
    Returns tuple(UUID string or None, resolution source).
    """
    direct_uuid = _as_uuid_str(external_task_id)
    if direct_uuid:
        return direct_uuid, "resolved_by_direct"

    metadata = metadata or {}
    candidate_fields = (
        "canonical_task_id",
        "db_task_id",
        "parent_task_id",
        "original_task_id",
    )
    for field in candidate_fields:
        candidate_uuid = _as_uuid_str(metadata.get(field))
        if candidate_uuid:
            return candidate_uuid, "resolved_by_metadata"

    try:
        mapped_id = await conn.fetchval(
            "SELECT canonical_task_id::text FROM task_identity_map WHERE external_task_id = $1",
            str(external_task_id),
        )
        if mapped_id:
            return str(mapped_id), "resolved_by_mapping"
    except asyncpg.exceptions.UndefinedTableError:
        # Backward compatibility while migration is rolling out.
        return None, "unresolved"
    except Exception as map_err:
        # TODO: Convert f-string to %s formatting for performance
        logger.debug(f"⚠️ [TASK-ID] Failed to resolve mapping for {external_task_id}: {map_err}")

    # Legacy fallback: recover mapping from tasks metadata for already created verification/handoff chains.
    try:
        metadata_match = await conn.fetchval(
            """
            SELECT id::text
            FROM tasks
            WHERE metadata->>'verification_task_id' = $1
               OR metadata->>'original_task_id' = $1
               OR metadata->>'external_task_id' = $1
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            str(external_task_id),
        )
        if metadata_match:
            return str(metadata_match), "resolved_by_legacy_metadata"
    except Exception as legacy_err:
        logger.debug(
            f"⚠️ [TASK-ID] Legacy metadata fallback failed for {external_task_id}: {legacy_err}"
        )
    return None, "unresolved"


async def _bootstrap_canonical_task(
    conn, external_task_id: str, expert_name: str, description: str, metadata: dict
) -> Optional[str]:
    """
    Create a canonical tasks row for legacy/non-UUID blackboard tasks.
    This unblocks ownership/status updates in Postgres.
    """
    try:
        canonical_task_id = str(uuid.uuid4())
        safe_description = (description or "").strip() or f"Blackboard task {external_task_id}"
        title = safe_description[:200]
        metadata = metadata or {}
        merged_metadata = {
            **metadata,
            "external_task_id": external_task_id,
            "canonical_task_bootstrap": True,
        }

        assignee_expert_id = await conn.fetchval(
            "SELECT id FROM experts WHERE name = $1 LIMIT 1", expert_name
        )
        await conn.execute(
            """
            INSERT INTO tasks (id, title, description, status, priority, assignee_expert_id, metadata)
            VALUES ($1::uuid, $2, $3, 'pending', 'high', $4, $5::jsonb)
            ON CONFLICT (id) DO NOTHING
            """,
            canonical_task_id,
            title,
            safe_description,
            assignee_expert_id,
            json.dumps(merged_metadata, ensure_ascii=False),
        )
        await _upsert_identity_mapping(conn, external_task_id, canonical_task_id)
        logger.warning(
            f"🆔 [TASK-ID] Bootstrapped canonical task {canonical_task_id} for external id {external_task_id}"
        )
        return canonical_task_id
    except Exception as bootstrap_err:
        logger.error(
            f"❌ [TASK-ID] Failed to bootstrap canonical task for {external_task_id}: {bootstrap_err}"
        )
        return None


@with_task_isolation
async def process_task(task_data: dict):
    """Выполняет задачу и сохраняет результат."""
    task_id = str(task_data["task_id"])
    expert_name = task_data["expert_name"]
    description = task_data["description"]
    _task_goal_for_exp = str(description or "")
    queue_name = task_data.get("queue_name", STREAM_NAME)
    metadata = task_data.get("metadata", {}) or {}
    contract = task_data.get("contract", {}) or {}
    if not isinstance(contract, dict):
        contract = {}
    contract_trace = {
        "version": str(contract.get("version") or "1"),
        "intent": contract.get("intent") or "execute_assigned_task",
        "output_schema": contract.get("output_schema") or "expert_response_v1",
        "risk_level": contract.get("risk_level") or "medium",
        "audit_required": bool(contract.get("audit_required", False)),
    }

    # [SINGULARITY 31.3 / v133] Skills injection for expert
    _expert_skills_context = ""
    try:
        try:
            from app.worker.worker_memory import load_skills_for_expert
        except ImportError:
            from worker.worker_memory import load_skills_for_expert

        _role = ""
        _dept = ""
        if isinstance(metadata, dict):
            _role = str(metadata.get("expert_role") or metadata.get("role") or "")
            _dept = str(metadata.get("department") or "")
        if not _role:
            try:
                _pool = await get_db_pool()
                async with _pool.acquire() as _conn:
                    _row = await _conn.fetchrow(
                        "SELECT role, department FROM experts WHERE name = $1 LIMIT 1",
                        expert_name,
                    )
                    if _row:
                        _role = str(_row.get("role") or "")
                        _dept = str(_row.get("department") or "")
            except Exception as _role_err:
                logger.debug("[SKILLS] role lookup skipped: %s", _role_err)

        _expert_skills_context = await load_skills_for_expert(
            expert_name, description, role=_role, department=_dept
        )
        if _expert_skills_context:
            description = _expert_skills_context + "\n\n" + description
            logger.info(
                "📋 [SKILLS] Injected skills for %s (role=%s dept=%s chars=%s)",
                expert_name,
                _role or "-",
                _dept or "-",
                len(_expert_skills_context),
            )
        # [SKILL-LOOP] READ: top-3 experience lessons relevant to task goal
        try:
            try:
                from app.skill_experience_loop import (
                    append_experience_lessons,
                    fetch_experience_lessons,
                )
            except ImportError:
                from skill_experience_loop import (
                    append_experience_lessons,
                    fetch_experience_lessons,
                )

            _skip_exp_ev = False
            try:
                from task_detector import is_evidence_tool_goal as _ev_goal

                _skip_exp_ev = bool(_ev_goal(_task_goal_for_exp or ""))
            except Exception:
                _gl = (_task_goal_for_exp or "").lower()
                _skip_exp_ev = any(
                    m in _gl for m in ("read_file", "git_diff", "printenv", "cursor_method.md")
                )
            if not _skip_exp_ev:
                # user_text = pre-append goal snapshot (not description after ОПЫТ).
                _exp_lessons = await fetch_experience_lessons(
                    _task_goal_for_exp, 3, user_text=_task_goal_for_exp or ""
                )
                if _exp_lessons:
                    description = append_experience_lessons(description, _exp_lessons)
                logger.info(
                    "🧠 [SKILL-LOOP] Injected %s experience lesson(s) for %s",
                    len(_exp_lessons),
                    expert_name,
                )
        except Exception as _exp_read_err:
            logger.debug("[SKILL-LOOP] experience read skipped: %s", _exp_read_err)
    except Exception as _sk_err:
        logger.warning("[SKILLS] Not available for %s: %s", expert_name, _sk_err)

    def _extract_source_attribution() -> List[Dict[str, str]]:
        md = metadata if isinstance(metadata, dict) else {}
        candidates: List[Dict[str, str]] = []

        def _push(source_type: str, source_ref: str, note: str = ""):
            if not source_ref:
                return
            candidates.append(
                {
                    "source_type": source_type,
                    "source_ref": str(source_ref)[:256],
                    "note": str(note)[:256] if note else "",
                }
            )

        for key in (
            "source_refs",
            "sources",
            "citations",
            "knowledge_node_ids",
            "knowledge_ids",
            "vector_doc_ids",
        ):
            value = md.get(key)
            if isinstance(value, list):
                for item in value[:20]:
                    if isinstance(item, dict):
                        _push(
                            item.get("source_type", key),
                            item.get("source_ref") or item.get("id") or "",
                            item.get("note", ""),
                        )
                    else:
                        _push(key, str(item))

        for scalar_key in ("source", "source_path", "dataset", "doc_id", "external_task_id"):
            scalar_val = md.get(scalar_key)
            if scalar_val:
                _push(scalar_key, str(scalar_val))

        dedup: Dict[str, Dict[str, str]] = {}
        for item in candidates:
            dedup_key = f"{item['source_type']}::{item['source_ref']}"
            if dedup_key not in dedup:
                dedup[dedup_key] = item
        return list(dedup.values())[:25]

    is_vip = metadata.get("is_vip", False) or metadata.get("is_dialogue", False)
    is_rd = metadata.get("is_rd", False)
    db_task_id: Optional[str] = None
    is_valid_uuid = False
    # Ignore stale stream messages for tasks already in terminal state.
    # This prevents workers from re-processing cancelled/completed tasks after restarts.
    try:
        pool = await get_db_pool()
        async with pool.acquire() as conn:
            current_status = await conn.fetchval(
                """
                SELECT status
                FROM tasks
                WHERE id::text = $1
                   OR COALESCE(metadata->>'external_task_id', '') = $1
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                str(task_id),
            )
            if current_status in {"cancelled", "completed", "failed"}:
                logger.info(
                    "⏭️ [STALE-STREAM] Skip task %s for %s: status=%s",
                    task_id,
                    expert_name,
                    current_status,
                )
                return "skip_terminal"
    except Exception as stale_check_err:
        logger.debug("Stale stream pre-check failed for %s: %s", task_id, stale_check_err)

    # [SINGULARITY 30.0] Task Preemption Logic
    if is_vip:
        try:
            client = await redis_manager.get_client()
            ice_mode = await client.get("system:ice_mode")
            if ice_mode:
                logger.warning(
                    f"❄️ [ICE_MODE] VIP task {task_id} detected. Suspending background tasks..."
                )
                for bg_task_id in list(_active_background_tasks.keys()):
                    if bg_task_id != task_id:
                        pid = _active_background_tasks.get(bg_task_id)
                        if pid:
                            try:
                                os.kill(pid, signal.SIGSTOP)
                                if bg_task_id not in _suspended_tasks:
                                    _suspended_tasks.append(bg_task_id)
                                logger.info(
                                    f"⏸️ [PREEMPTION] Suspended task {bg_task_id} (PID: {pid})"
                                )
                            except ProcessLookupError:
                                _active_background_tasks.pop(bg_task_id, None)
        except Exception as e:
            # TODO: Convert f-string to %s formatting for performance
            logger.error(f"❌ [PREEMPTION] Failed to suspend tasks: {e}")

    # [SINGULARITY 30.0] Pre-flight Memory Cleanup for heavy/R&D tasks
    if is_rd or metadata.get("heavy") or metadata.get("complex"):
        try:
            # [SINGULARITY 30.5] Predictive Unloading
            try:
                from app.model_memory_manager import get_memory_manager

                mmm = get_memory_manager()
                intensity = metadata.get("resource_intensity", "normal")
                await mmm.predictive_unload(intensity)
            except Exception:
                pass

            import psutil

            ram_usage = psutil.virtual_memory().percent
            if ram_usage > 75:
                logger.warning(
                    f"🧹 [PRE-FLIGHT GC] High RAM usage ({ram_usage}%). Cleaning up before heavy task {task_id}..."
                )
                import ctypes
                import ctypes.util
                import gc

                gc.collect()
                try:
                    libc = ctypes.CDLL(ctypes.util.find_library("c"))
                    libc.malloc_trim(0)
                except Exception:
                    pass

                # Trigger global model cleanup via MemoryManager if possible
                try:
                    from app.model_memory_manager import get_model_memory_manager

                    mmm = get_model_memory_manager()
                    await mmm.cleanup_unused_models(aggressive=True)
                    logger.info("✅ [PRE-FLIGHT GC] Global model cleanup completed")
                except Exception:
                    pass
        except Exception as gc_err:
            # TODO: Convert f-string to %s formatting for performance
            logger.debug(f"Pre-flight GC failed: {gc_err}")

    # TODO: Convert f-string to %s formatting for performance
    logger.info(f"🛠️ [WORKER] Начало выполнения задачи {task_id} для {expert_name}")
    # TODO: Convert f-string to %s formatting for performance
    logger.info(f"DEBUG_PRINT: task_data metadata: {task_data.get('metadata')}")

    # [SINGULARITY 29.2] Background Heartbeat Task
    async def heartbeat_loop():
        start_time = time.time()
        last_progress_notify = start_time
        try:
            from services.blackboard_service import get_blackboard_service

            bb = get_blackboard_service()
            while True:
                await bb.heartbeat_task(str(task_id), expert_name)

                # [SINGULARITY 29.4] Notify progress for long tasks (every 30 min)
                now = time.time()
                if (
                    task_data.get("metadata", {}).get("is_rd")
                    and (now - last_progress_notify) > 1800
                ):
                    try:
                        from services.notification_service import get_notification_service

                        notifier = get_notification_service()
                        duration_h = (now - start_time) / 3600
                        await notifier.notify(
                            "🧠 R&D в процессе",
                            f"Эксперт {expert_name} всё ещё синтезирует решение для: {description[:50]}...\nДлительность: {duration_h:.1f} ч.",
                            priority="low",
                            tags=["brain", "hourglass"],
                        )
                        last_progress_notify = now
                    except Exception:
                        pass

                await asyncio.sleep(20)  # Heartbeat every 20s (TTL is 60s)
        except asyncio.CancelledError:
            pass
        except Exception as hb_err:
            # TODO: Convert f-string to %s formatting for performance
            hb_msg = str(hb_err)
            if "Lost task own" in hb_msg:
                logger.warning("❌ [HEARTBEAT] Loop failed for %s: %s", task_id, hb_err)
            else:
                logger.error("❌ [HEARTBEAT] Loop failed for %s: %s", task_id, hb_err)

    hb_task = asyncio.create_task(heartbeat_loop())

    # [SINGULARITY 30.5] Sidecar Heartbeat: Dedicated Thread for Heartbeats
    def start_sidecar_heartbeat(task_id: str, expert_name: str, task_data: dict, description: str):
        """Запускает heartbeat в отдельном потоке, чтобы не зависеть от GIL/async loop основного процесса."""
        import json
        import threading
        import time

        from redis import Redis

        def heartbeat_thread_func():
            start_time = time.time()
            last_progress_notify = start_time

            # Create a dedicated sync Redis client for the thread
            # [SINGULARITY 30.5] Use UDS if available
            redis_url = os.getenv("REDIS_URL", "redis://knowledge_os_redis:6379/0")
            try:
                if redis_url.startswith("unix://"):
                    path = redis_url.replace("unix://", "")
                    client = Redis(unix_socket_path=path, decode_responses=True)
                else:
                    # Parse host/port from redis://knowledge_os_redis:6379/0
                    import re

                    match = re.match(r"redis://([^:]+):(\d+)", redis_url)
                    if match:
                        host, port = match.groups()
                        client = Redis(host=host, port=int(port), decode_responses=True)
                    else:
                        client = Redis(host="knowledge_os_redis", port=6379, decode_responses=True)

                heartbeat_key = f"blackboard:heartbeat:{task_id}"

                while not getattr(threading.current_thread(), "stopped", False):
                    try:
                        # Direct Redis call (atomic)
                        client.set(heartbeat_key, expert_name, ex=300)

                        # Progress notification (every 30 min)
                        now = time.time()
                        if (
                            task_data.get("metadata", {}).get("is_rd")
                            and (now - last_progress_notify) > 1800
                        ):
                            # For notifications, we still use the async bus via a separate mechanism or just log
                            # In a real sidecar, we might use a dedicated notification queue
                            last_progress_notify = now

                    except Exception as e:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.info(f"❌ [SIDECAR-HEARTBEAT] Error: {e}")

                    time.sleep(20)
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.info(f"❌ [SIDECAR-HEARTBEAT] Thread failed to start: {e}")

        thread = threading.Thread(target=heartbeat_thread_func, daemon=True)
        thread.start()
        return thread

    # Sidecar heartbeat thread is optional and may remain disabled.
    hb_thread = None

    # [SINGULARITY 30.0] Inference isolation through shared singleton executor.
    executor = _get_inference_executor()

    async def run_in_executor(func, *args):
        loop = asyncio.get_running_loop()
        # [SINGULARITY 30.0] Track PID for preemption
        # Note: ThreadPoolExecutor doesn't give us PIDs easily,
        # but expert_worker usually runs in a way that we can track the main process
        # or if it spawns subprocesses (like ReActAgent might).
        # For now, we track the current PID as a placeholder if it's an R&D task.
        if is_rd:
            _active_background_tasks[task_id] = os.getpid()

        try:
            return await loop.run_in_executor(executor, func, *args)
        finally:
            if is_rd:
                _active_background_tasks.pop(task_id, None)

    task_start_time = time.perf_counter()
    if _PROMETHEUS_AVAILABLE:
        _worker_active.labels(queue=queue_name).inc()

    # actor объявлен на уровне функции, чтобы блок except мог записать task_failed event
    actor = None

    # [SINGULARITY 24.3] Fix 3: TTL для диалоговых задач — пропускаем устаревшие
    if task_data.get("metadata", {}).get("is_dialogue"):
        created_at_str = task_data.get("created_at")
        if created_at_str:
            try:
                task_created_at = datetime.fromisoformat(created_at_str)
                age_seconds = (datetime.now(timezone.utc) - task_created_at).total_seconds()
                if age_seconds > 300:  # 5 минут
                    logger.warning(
                        f"⏭️ [STALE] Пропускаем диалоговую задачу {task_id} для {expert_name} (возраст: {age_seconds:.0f}s > 300s)"
                    )
                    if _PROMETHEUS_AVAILABLE:
                        _worker_active.labels(queue=queue_name).dec()
                    return
            except Exception as age_err:
                # TODO: Convert f-string to %s formatting for performance
                logger.debug(f"⚠️ [TTL] Не удалось проверить возраст задачи: {age_err}")

    try:
        # [SINGULARITY 21.9] Circuit Breaker: Таймаут задачи
        # Для диалоговых задач — 300s, иначе WORKER_TASK_TOTAL_TIMEOUT (по умолчанию 3600s)
        is_dialogue_task = bool(task_data.get("metadata", {}).get("is_dialogue"))

        # [SINGULARITY 27.2] Three-tier adaptive timeout (Netflix Hystrix + AWS practice):
        #
        #  Tier 1 — Dialogue / live chat     : 300s   (must be fast, user waiting)
        #  Tier 2 — Quick orchestrator tasks  : 900s   (simple delegated: audit, review, analysis)
        #  Tier 3 — Heavy orchestrator tasks  : 1800s  (complex: write module, refactor, deep analysis)
        #  Tier 4 — victoria_monster_delegation: 300s  (background scan, fail-fast & retry)
        #  Default (non-orchestrator)          : WORKER_TASK_TOTAL_TIMEOUT env (default 3600s)
        #
        # "Heavy" signal: title starts with "[HANDOFF" or description > 500 chars
        # or metadata.complex=true set by enhanced_orchestrator.
        #
        # Rationale: 600s was too tight for coding/refactor tasks (LLM needs 5-15 min on MLX).
        # But 3600s blocks a worker for 1 hour on a failed attempt.
        # → 900s/1800s is the sweet spot: enough for real work, fast enough for retry.
        _desc_lower = (description or "").lower()
        _looks_like_monster_prompt = "pip install" in _desc_lower and (
            "проверь файл" in _desc_lower or "check file" in _desc_lower
        )
        is_monster_audit = (
            task_data.get("metadata", {}).get("source") == "victoria_monster_delegation"
            or _looks_like_monster_prompt
        )
        is_orchestrator_task = task_data.get("category") == "orchestrator_assignment"
        _task_meta = task_data.get("metadata", {}) or {}
        _is_complex = bool(_task_meta.get("complex")) or len(task_data.get("description", "")) > 500

        # [SINGULARITY 30.2] Adaptive Timeouts based on Ice Mode
        try:
            _ice_client = await redis_manager.get_client()
            _ice_mode = await _ice_client.get("system:ice_mode")
            if _ice_mode == b"hard" or _ice_mode == "hard":
                _ice_factor = 10.0
                logger.warning(
                    f"❄️ [ADAPTIVE TIMEOUT] Hard Ice Mode detected. Increasing timeout by {_ice_factor}x"
                )
            elif _ice_mode == b"soft" or _ice_mode == "soft":
                _ice_factor = 3.0
                logger.info(
                    f"❄️ [ADAPTIVE TIMEOUT] Soft Ice Mode detected. Increasing timeout by {_ice_factor}x"
                )
            else:
                _ice_factor = 1.0
        except Exception:
            _ice_factor = 1.0

        if is_monster_audit:
            TASK_TOTAL_TIMEOUT = 300.0 * _ice_factor
        elif is_orchestrator_task:
            if _is_complex:
                # Heavy delegated task: give it up to 30 min, but env-overridable
                TASK_TOTAL_TIMEOUT = (
                    float(os.getenv("ORCHESTRATOR_HEAVY_TIMEOUT", "3600")) * _ice_factor
                )  # [FIX] 60 min for heavy
            else:
                # [v149.58f] quality-first: 900с рвал задачи, стоящие в очереди
                # за перегруженным мозгом (QC Ксении отменена на 900с, не дойдя
                # до judge). 3600с: задача может думать час, скорость не важна.
                TASK_TOTAL_TIMEOUT = (
                    float(os.getenv("ORCHESTRATOR_TASK_TIMEOUT", "3600")) * _ice_factor
                )
        else:
            TASK_TOTAL_TIMEOUT = (
                300.0 if is_dialogue_task else float(os.getenv("WORKER_TASK_TOTAL_TIMEOUT", "3600"))
            ) * _ice_factor

        # Hard upper bound for long-running worker tasks to avoid "appears hung for hours"
        # when ice-mode multiplier is active.
        if not is_dialogue_task:
            timeout_cap = float(os.getenv("WORKER_TASK_TIMEOUT_MAX_SEC", "2700"))
            if TASK_TOTAL_TIMEOUT > timeout_cap:
                logger.warning(
                    "⛔ [TIMEOUT CAP] Capping task timeout %.0fs -> %.0fs (expert=%s task=%s)",
                    TASK_TOTAL_TIMEOUT,
                    timeout_cap,
                    expert_name,
                    task_id,
                )
                TASK_TOTAL_TIMEOUT = timeout_cap

        # [SINGULARITY 24.3] Если активен флаг dialogue_active — не-диалоговые задачи пропускаем
        # Это гарантирует что воркеры не заблокированы тяжёлыми задачами во время Живого Чата
        if not is_dialogue_task and not is_monster_audit:
            try:
                _flag_client = await redis_manager.get_client()
                _dialogue_active = await _flag_client.get("dialogue_active")
                if _dialogue_active:
                    logger.info(
                        f"⏭️ [PRIORITY] Пропускаем не-диалоговую задачу {task_id} — активен dialogue_active флаг"
                    )
                    return
            except Exception:
                pass  # Если Redis недоступен — продолжаем обычно

        # [SINGULARITY 26.2] Swarm MsgHub Context
        is_swarm = bool(task_data.get("metadata", {}).get("is_swarm", False))
        if is_swarm:
            try:
                from agentscope.msghub import msghub

                # Воркер подключается к MsgHub задачи
                # TODO: Convert f-string to %s formatting for performance
                logger.info(f"🐝 [SWARM] Expert {expert_name} joining MsgHub for task {task_id}")
            except ImportError:
                pass

        async with asyncio.timeout(TASK_TOTAL_TIMEOUT):
            pool = await get_db_pool()
            async with pool.acquire() as conn:
                db_task_id, resolution_source = await _resolve_canonical_task_id(
                    conn, task_id, metadata
                )
                if not db_task_id:
                    db_task_id = await _bootstrap_canonical_task(
                        conn,
                        external_task_id=task_id,
                        expert_name=expert_name,
                        description=description,
                        metadata=metadata,
                    )
                    if db_task_id:
                        resolution_source = "resolved_by_bootstrap"
                is_valid_uuid = db_task_id is not None
                if is_valid_uuid:
                    await _upsert_identity_mapping(conn, task_id, db_task_id)
                    task_data.setdefault("metadata", {})
                    task_data["metadata"]["canonical_task_id"] = db_task_id
                    task_data["metadata"]["identity_resolution"] = resolution_source
                    try:
                        _metrics_client = await redis_manager.get_client()
                        await _metrics_client.hincrby(
                            "task:id_resolution_metrics", resolution_source, 1
                        )
                        await _metrics_client.hset(
                            "task:id_resolution_metrics",
                            "updated_at",
                            datetime.now(timezone.utc).isoformat(),
                        )
                    except Exception:
                        pass
                else:
                    logger.warning(
                        f"⚠️ [TASK-ID] No canonical UUID for {task_id}. SQL updates are skipped."
                    )
                    try:
                        _metrics_client = await redis_manager.get_client()
                        await _metrics_client.hincrby("task:id_resolution_metrics", "unresolved", 1)
                        await _metrics_client.hset(
                            "task:id_resolution_metrics",
                            "updated_at",
                            datetime.now(timezone.utc).isoformat(),
                        )
                    except Exception:
                        pass
                    await _handle_task_error(
                        task_id,
                        "unresolved canonical task id",
                        None,
                        expert_name=expert_name,
                    )
                    return
                # [PEAK-GUARD] Defer low-priority/background sources under local-hardware pressure.
                # This guard lives in worker path to catch tasks that bypass orchestrator dispatch budget.
                background_sources = {
                    s.strip().lower()
                    for s in os.getenv(
                        "ORCHESTRATOR_BACKGROUND_SOURCES",
                        "security_responder,nightly_hypothesis_debate",
                    ).split(",")
                    if s.strip()
                }
                background_max_per_cycle = max(
                    0, int(os.getenv("ORCHESTRATOR_BACKGROUND_MAX_DISPATCH_PER_CYCLE", "1"))
                )
                if is_valid_uuid and background_max_per_cycle == 0:
                    source_name = str((metadata or {}).get("source") or "").strip().lower()
                    if source_name in background_sources:
                        defer_min = max(1, int(os.getenv("ORCHESTRATOR_BACKGROUND_RETRY_MIN", "5")))
                        retry_after_dt = datetime.now(timezone.utc) + timedelta(minutes=defer_min)
                        await conn.execute(
                            """
                            UPDATE tasks
                            SET status = 'pending',
                                retry_after = $2::timestamptz,
                                updated_at = NOW(),
                                metadata = COALESCE(metadata, '{}'::jsonb) || $3::jsonb
                            WHERE id = $1
                            """,
                            db_task_id,
                            retry_after_dt,
                            json.dumps(
                                {
                                    "dispatch_deferred_at": datetime.now(timezone.utc).isoformat(),
                                    "dispatch_deferred_reason": "background_budget_cap_worker_guard",
                                    "dispatch_deferred_source": source_name,
                                },
                                ensure_ascii=False,
                            ),
                        )
                        await redis_manager.update_task_status(task_id, "pending")
                        logger.info(
                            "⏱️ [PEAK-GUARD] Deferred background task %s source=%s until=%s",
                            task_id,
                            source_name,
                            retry_after_dt.isoformat(),
                        )
                        await redis_manager.release_task_lock(task_id)
                        try:
                            from services.blackboard_service import get_blackboard_service

                            bb = get_blackboard_service()
                            await bb.release_task(task_id, expert_name)
                        except Exception:
                            pass
                        return
                if is_valid_uuid:
                    # [SINGULARITY 27.1] Guard: skip if task already completed/failed in DB.
                    # This prevents the stale-xclaim loop: when Ollama times out, the Redis stream
                    # message stays in XPENDING past the 5-min threshold, gets re-claimed by another
                    # worker, and the task is processed again concurrently even though it's done.
                    _row = await conn.fetchrow(
                        "SELECT status, updated_at, last_llm_call_at FROM tasks WHERE id = $1",
                        db_task_id,
                    )
                    _current_status = _row["status"] if _row else None
                    _task_updated_at = _row["updated_at"] if _row else None
                    _task_last_llm_call_at = _row["last_llm_call_at"] if _row else None
                    if _current_status in ("completed", "failed", "cancelled"):
                        logger.info(
                            f"⏭️ [SKIP] Task {task_id} already {_current_status} in DB — "
                            f"skipping re-processing (stale stream message)"
                        )
                        return "skip_terminal"
                    # Zombie guard: in_progress but without real progress means previous worker stalled.
                    # Prefer last_llm_call_at over updated_at to avoid heartbeat-masked hangs.
                    if _current_status == "in_progress" and _task_updated_at is not None:
                        _stale_guard_point = _task_last_llm_call_at or _task_updated_at
                        _age_sec = (datetime.now(timezone.utc) - _stale_guard_point).total_seconds()
                        _reclaim_after_sec = max(
                            120, int(os.getenv("WORKER_STALE_INPROGRESS_RECLAIM_SEC", "300"))
                        )
                        if _age_sec < _reclaim_after_sec:
                            logger.info(
                                f"⏭️ [SKIP] Task {task_id} in_progress, updated {_age_sec:.0f}s ago — "
                                f"another worker is likely processing it"
                            )
                            return "skip_in_progress"

                    try:
                        try:
                            from app.turn_harness.child import ceiling_mode, inspect_child
                        except ImportError:
                            from turn_harness.child import ceiling_mode, inspect_child

                        _ceiling = ceiling_mode()
                        if _ceiling != "off":
                            _meta = metadata if isinstance(metadata, dict) else {}
                            _tool = str(_meta.get("requested_tool") or "write_file")
                            _ok, _why = inspect_child(_meta, _tool)
                            if not _ok:
                                logger.warning("[CHILD] %s task=%s (%s)", _ceiling, task_id, _why)
                                if _ceiling == "enforce":
                                    await conn.execute(
                                        "UPDATE tasks SET status = 'failed', updated_at = NOW(), "
                                        "metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb "
                                        "WHERE id = $1",
                                        db_task_id,
                                        json.dumps(
                                            {
                                                "turn_end_reason": "tool_error",
                                                "child_violation": _why,
                                            }
                                        ),
                                    )
                                    return
                    except Exception as _child_e:
                        logger.warning("[CHILD] check skipped task=%s: %s", task_id, _child_e)

                    await conn.execute(
                        "UPDATE tasks SET status = 'in_progress', updated_at = NOW(), "
                        "last_real_progress_at = NOW() WHERE id = $1",
                        db_task_id,
                    )
                    await conn.execute(
                        """
                        UPDATE tasks
                        SET metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb
                        WHERE id = $1
                        """,
                        db_task_id,
                        json.dumps(
                            {
                                "external_task_id": task_id,
                                "identity_resolution": resolution_source,
                                "processing_worker": expert_name,
                                "started_at": datetime.now(timezone.utc).isoformat(),
                                "last_progress_at": datetime.now(timezone.utc).isoformat(),
                                "task_contract": contract_trace,
                            },
                            ensure_ascii=False,
                        ),
                    )
                    # Fetch retry_count from DB (not in Redis stream payload)
                    _db_retry_count = await conn.fetchval(
                        "SELECT COALESCE(retry_count, 0) FROM tasks WHERE id = $1", db_task_id
                    )
                    if _db_retry_count is not None:
                        task_data["retry_count"] = _db_retry_count

                await redis_manager.update_task_status(
                    task_id, "in_progress", metadata={"expert": expert_name}
                )

                # [SINGULARITY 26.3] Actor Recovery & State Management
                try:
                    actor = VictoriaExpertActor(
                        name=expert_name,
                        role="Expert",
                        persona="",
                        task_id=str(db_task_id or task_id),
                    )
                    await actor.recover_state()
                    # Записываем старт НЕМЕДЛЕННО — до LLM-вызова, чтобы событие было даже при падении
                    await actor.record_event(
                        "task_started",
                        {
                            "description": description[:200],
                            "category": task_data.get("category", "general"),
                        },
                    )
                except Exception as actor_err:
                    # TODO: Convert f-string to %s formatting for performance
                    logger.warning(f"⚠️ [ACTOR] Recovery failed: {actor_err}")

                # 2. Выполняем через AI Core или ReAct Agent (Singularity 14.0)
                # ... (логика выбора агента) ...

                # [SINGULARITY 24.3] Живой Чат: Публикация мысли эксперта
                if task_data.get("metadata", {}).get("is_dialogue"):
                    try:
                        # [SINGULARITY 24.3] Fix: Universal import for EventBus
                        try:
                            from app.event_bus import Event, EventType, get_event_bus
                        except ImportError:
                            from event_bus import Event, EventType, get_event_bus

                        bus = get_event_bus()
                        import uuid

                        await bus.publish(
                            Event(
                                event_id=str(uuid.uuid4()),
                                event_type=EventType.EXPERT_THOUGHT,
                                payload={
                                    "dialogue_id": task_data.get("metadata", {}).get("dialogue_id"),
                                    "expert_name": expert_name,
                                    "thought": f"Приступаю к анализу вопроса: {description[:100]}...",
                                },
                                source=expert_name,
                            )
                        )
                    except Exception as e:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.debug(f"⚠️ [DIALOGUE] Failed to publish thought: {e}")

                # [SINGULARITY 24.3] Fast Path для диалоговых задач — MLX (victoria-wisdom) или Ollama (phi3.5)
                if is_dialogue_task:
                    logger.info(
                        f"🎯 [DIALOGUE FAST PATH] Запуск для {expert_name} (task {task_id})"
                    )
                    try:
                        import httpx

                        # [SINGULARITY 25.0] Expert Priority Detection for Dialogue
                        is_vip_expert = False
                        try:
                            # NOTE: do not shadow outer `conn` from task transaction scope.
                            # Shadowing caused "connection has been released back to the pool"
                            # when later task status updates reused the wrong handle.
                            async with pool.acquire() as priority_conn:
                                expert_priority = await priority_conn.fetchval(
                                    "SELECT priority FROM experts WHERE name = $1", expert_name
                                )
                                if expert_priority == "VIP":
                                    is_vip_expert = True
                                    logger.info(
                                        f"🌟 [VIP DIALOGUE] Expert {expert_name} has VIP priority"
                                    )
                        except Exception as e:
                            # TODO: Convert f-string to %s formatting for performance
                            logger.debug(f"Failed to fetch expert priority for dialogue: {e}")

                        _ollama_base = (
                            os.getenv("OLLAMA_BASE_URL")
                            or os.getenv("OLLAMA_API_URL")
                            or "http://host.docker.internal:11434"
                        )
                        # [v150.8] FAST PATH рук — на выделенный инстанс 11437:
                        # свой планировщик, не морится потоком мозга
                        _hands_base = (
                            os.getenv("OLLAMA_HANDS_URL") or "http://host.docker.internal:11437"
                        )
                        _mlx_base = "http://host.docker.internal:11435"
                        # Prefer explicit DIALOGUE_MODEL, but default to a fast local model
                        # to keep expert dialogue responses within collection timeout.
                        _dialogue_model = os.getenv(
                            "DIALOGUE_MODEL",
                            os.getenv("DIALOGUE_FALLBACK_MODEL", "phi3.5:3.8b"),
                        )

                        # [SINGULARITY 27.2] DNA-Aware Dialogue: Use ExpertDNAManager for personas
                        try:
                            from expert_dna_manager import get_expert_dna_manager

                            dna_mgr = get_expert_dna_manager()
                            _expert_dna = await dna_mgr.get_expert_dna(expert_name)
                            if _expert_dna:
                                _persona = _expert_dna
                            else:
                                _persona = (
                                    f"Ты — {expert_name}, эксперт корпорации Singularity 21.5."
                                )
                        except Exception as dna_err:
                            # TODO: Convert f-string to %s formatting for performance
                            logger.debug(f"Failed to load DNA for dialogue: {dna_err}")
                            _persona = f"Ты — {expert_name}, эксперт корпорации Singularity 21.5."

                        try:
                            from cursor_method import CURSOR_METHOD_PROMPT as _CMP
                        except ImportError:
                            from app.cursor_method import CURSOR_METHOD_PROMPT as _CMP

                        _system = (
                            f"{_persona}\n\n{_CMP}"
                            "Отвечай от первого лица кратко (2-3 предложения), в своём стиле."
                        )

                        # Очищаем description от служебного префикса "УЧАСТИЕ В ДИАЛОГЕ [id]: ..."
                        import re as _re

                        _clean_desc = _re.sub(
                            r"^УЧАСТИЕ В ДИАЛОГЕ \[[\w\-]+\]:\s*", "", description
                        ).strip()

                        _messages = [
                            {"role": "system", "content": _system},
                            {"role": "user", "content": _clean_desc},
                        ]
                        report_text = None

                        # victoria-wisdom → MLX (в Ollama не работает для чата)
                        # phi3.5/другие → Ollama (MLX накапливает stuck requests для малых моделей)
                        _use_mlx = (
                            "victoria-wisdom" in _dialogue_model or "wisdom" in _dialogue_model
                        )

                        _headers = {}
                        if is_vip_expert:
                            _headers["X-Request-Priority"] = "high"

                        if _use_mlx:
                            # TODO: Convert f-string to %s formatting for performance
                            logger.info(f"🎯 [FAST PATH] MLX victoria-wisdom для {expert_name}")
                            try:
                                await _mark_llm_call(conn, db_task_id or task_id)
                                async with httpx.AsyncClient(timeout=300.0) as _hc:
                                    _resp = await _hc.post(
                                        f"{_mlx_base}/api/chat",
                                        json={
                                            "model": _dialogue_model,
                                            "messages": _messages,
                                            "stream": False,
                                            "options": {"num_predict": 100},
                                        },
                                        headers=_headers,
                                    )
                                    logger.info(
                                        f"🔍 [FAST PATH] MLX status={_resp.status_code} for {expert_name}"
                                    )
                                    if _resp.status_code == 200:
                                        report_text = (
                                            _resp.json().get("message", {}).get("content", "")
                                        )
                                        # Убираем артефакты модели: ведущие точки/пробелы и эхо вопроса
                                        if report_text:
                                            report_text = report_text.strip().lstrip(".\n").strip()
                                            # Regex: удаляем эхо вопроса в начале (с любыми обёртками)
                                            _echo = _re.escape(_clean_desc)
                                            report_text = _re.sub(
                                                rf"^[\s\.]*{_echo}[\s\.]*", "", report_text
                                            ).strip()
                                        logger.info(
                                            f"✅ [FAST PATH] MLX ответил для {expert_name} ({len(report_text or '')} chars)"
                                        )
                                    else:
                                        logger.warning(
                                            f"⚠️ [FAST PATH] MLX вернул {_resp.status_code}"
                                        )
                            except asyncio.CancelledError:
                                raise
                            except Exception as _mlx_err:
                                # TODO: Convert f-string to %s formatting for performance
                                logger.warning(f"⚠️ [FAST PATH] MLX ошибка: {_mlx_err}")
                        else:
                            # Ollama с retry для небольших моделей (phi3.5 и др.)
                            for _attempt in range(3):
                                try:
                                    await _mark_llm_call(conn, db_task_id or task_id)
                                    async with httpx.AsyncClient(timeout=180.0) as _hc:
                                        _resp = await _hc.post(
                                            f"{_hands_base}/api/chat",
                                            json={
                                                "model": _dialogue_model,
                                                "messages": _messages,
                                                "stream": False,
                                                # [v150.79] Pin слота рук: 8192. 4096/16384 =
                                                # reload runner и выселение nomic.
                                                "options": pinned_options(
                                                    _dialogue_model,
                                                    extra={
                                                        "num_predict": int(
                                                            os.getenv(
                                                                "EXPERT_DIALOGUE_NUM_PREDICT",
                                                                "4096",
                                                            )
                                                        ),
                                                    },
                                                ),
                                            },
                                            headers=_headers,
                                        )
                                        logger.info(
                                            f"🔍 [FAST PATH] Ollama status={_resp.status_code} for {expert_name} (attempt {_attempt + 1})"
                                        )
                                        if _resp.status_code == 200:
                                            report_text = (
                                                _resp.json().get("message", {}).get("content", "")
                                            )
                                            logger.info(
                                                f"✅ [FAST PATH] Ollama ответил для {expert_name} ({len(report_text or '')} chars)"
                                            )
                                            break
                                        elif _resp.status_code == 503 and _attempt < 2:
                                            logger.info(
                                                f"⏳ [FAST PATH] Ollama 503, retry {_attempt + 1}/3 через 5s..."
                                            )
                                            await asyncio.sleep(5)
                                        else:
                                            logger.warning(
                                                f"⚠️ [FAST PATH] Ollama вернул {_resp.status_code}: {_resp.text[:100]}"
                                            )
                                            break
                                except asyncio.CancelledError:
                                    raise
                                except Exception as _oe:
                                    logger.warning(
                                        f"⚠️ [FAST PATH] Ollama exception (attempt {_attempt + 1}): {_oe}"
                                    )
                                    if _attempt < 2:
                                        await asyncio.sleep(5)
                        # ... (rest of the code) ...

                        if not report_text:
                            raise ValueError(f"LLM не ответил ({'MLX' if _use_mlx else 'Ollama'})")
                        logger.info(
                            f"✅ [DIALOGUE FAST PATH] {expert_name} ответил ({len(report_text)} chars)"
                        )
                    except Exception as fast_err:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.warning(f"⚠️ [DIALOGUE FAST PATH] Fallback на ai_core: {fast_err}")

                        # [SINGULARITY 24.7] Retry Intelligence: Downgrade model on failure
                        _retry_category = "fast" if "wisdom" in _dialogue_model else "general"
                        await _mark_llm_call(conn, db_task_id or task_id)
                        report = await run_smart_agent_async(
                            description,
                            expert_name=expert_name,
                            category=_retry_category,
                            is_vip=True,
                            session_id=f"task:{task_id}",
                        )
                        report_text = str(
                            report.get("result") if isinstance(report, dict) else report
                        )

                elif is_monster_audit:
                    report_text = _run_monster_pip_runtime_audit(description, metadata)
                    if not report_text:
                        report_text = _run_monster_secret_header_audit(description, metadata)
                    if report_text:
                        logger.info(
                            "⚡ [MONSTER FAST AUDIT] Completed deterministic scan for %s",
                            task_id,
                        )
                    else:
                        await _mark_llm_call(conn, db_task_id or task_id)
                        report = await run_smart_agent_async(
                            description,
                            expert_name=expert_name,
                            category="general",
                            is_vip=False,
                            session_id=f"task:{task_id}",
                        )
                        report_text = str(
                            report.get("result") if isinstance(report, dict) else report
                        )
                elif task_data.get("metadata", {}).get("complex") or expert_name == "Виктория":
                    # TODO: Convert f-string to %s formatting for performance
                    logger.info(f"🧠 [WORKER] Используем ReAct Agent для сложной задачи {task_id}")
                    try:
                        model_hint = task_data.get("metadata", {}).get("model_hint")
                        react_model = model_hint or "phi3.5:3.8b"
                        if "wisdom" in str(react_model).lower():
                            react_model = "phi3.5:3.8b"
                        logger.info(
                            f"DEBUG_PRINT: Initializing ReActAgent with model: {react_model}"
                        )
                        agent = ReActAgent(
                            agent_name=expert_name,
                            model_name=react_model,
                        )
                        # TODO: Convert f-string to %s formatting for performance
                        logger.info(f"DEBUG_PRINT: Calling agent.run() for task {task_id}")
                        await _mark_llm_call(conn, db_task_id or task_id)

                        # [SINGULARITY 27.2] Event Sourcing: Record task start if actor exists
                        if actor:
                            await actor.record_event(
                                "react_agent_started",
                                {"model": react_model},
                            )

                        report = await agent.run(goal=description)
                        # TODO: Convert f-string to %s formatting for performance
                        logger.info(f"DEBUG_PRINT: agent.run() finished for task {task_id}")
                        # [SINGULARITY 21.26] Fix: ReActAgent returns 'response', not 'result'
                        if isinstance(report, dict) and "response" in report:
                            report_text = report["response"]
                        else:
                            report_text = str(
                                report.get("result") if isinstance(report, dict) else report
                            )

                        # [SINGULARITY 27.2] Event Sourcing: Record task completion
                        if actor:
                            await actor.record_event(
                                "react_agent_completed", {"result_len": len(report_text or "")}
                            )
                    except Exception as e:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.error(f"⚠️ Ошибка ReAct Agent, fallback на AI Core: {e}")
                        await _mark_llm_call(conn, db_task_id or task_id)

                        if actor:
                            await actor.record_event("react_agent_failed", {"error": str(e)})

                        report = await run_smart_agent_async(
                            description,
                            expert_name=expert_name,
                            category=task_data.get("category", "general"),
                            is_vip=is_dialogue_task,
                        )
                        report_text = str(
                            report.get("result") if isinstance(report, dict) else report
                        )
                else:
                    await _mark_llm_call(conn, db_task_id or task_id)

                    # [SINGULARITY 27.2] Event Sourcing: Record AI Core start
                    if actor:
                        await actor.record_event(
                            "ai_core_started", {"category": task_data.get("category", "general")}
                        )

                    logger.info(
                        "🔍 [DESC-TRACE] len=%s head=%r TAIL=%r",
                        len(description or ""),
                        (description or "")[:80],
                        (description or "")[-150:],
                    )
                    report = await run_smart_agent_async(
                        description,
                        expert_name=expert_name,
                        category=task_data.get("category", "general"),
                        is_vip=is_dialogue_task,
                        session_id=f"task:{task_id}",
                    )
                    report_text = str(report.get("result") if isinstance(report, dict) else report)

                    # [SINGULARITY 27.2] Event Sourcing: Record AI Core completion
                    if actor:
                        await actor.record_event(
                            "ai_core_completed", {"result_len": len(report_text or "")}
                        )

                # 3. Сохраняем результат
                if isinstance(report_text, dict):
                    report_text = json.dumps(report_text, ensure_ascii=False, indent=2)
                else:
                    report_text = str(report_text)

                # Guardrail: do not mark task completed when model returned stub/unavailable response.
                _report_low = (report_text or "").lower()
                _stub_markers = (
                    "[system: all llm sources unavailable]",
                    "all llm sources unavailable",
                    "все источники недоступны",
                    "llm sources unavailable",
                    # [v150.26] Агент-H: 13/34 Rejection-фейлов — стаб-фолбэки
                    # react_agent.py:1568 доходили до судьи зря
                    "извините, сейчас я не могу",
                    "не удалось получить",
                    "все модели недоступны",
                    "все модели были недоступны",
                )
                if any(marker in _report_low for marker in _stub_markers):
                    raise RuntimeError("All LLM sources unavailable (stub response)")

                # [SINGULARITY 26.2] Swarm Handoff Detection
                if "HANDOFF:" in report_text and "TASK:" in report_text:
                    try:
                        import re as _re

                        # [FIX] Support both latin and cyrillic expert names (Игорь, Viktor, etc.)
                        _to_expert = _re.search(r"HANDOFF:\s*@?([\w\u0400-\u04FF_-]+)", report_text)
                        _task_desc = _re.search(
                            r"TASK:\s*(.+?)(?=CONTRACT:|HANDOFF:|$)", report_text, _re.DOTALL
                        )
                        _contract = _re.search(r"CONTRACT:\s*(\{.*?\})", report_text, _re.DOTALL)

                        if _to_expert and _task_desc:
                            to_name = _to_expert.group(1)
                            task_msg = _task_desc.group(1).strip()
                            contract_json = None
                            if _contract:
                                try:
                                    contract_json = json.loads(_contract.group(1))
                                except Exception:
                                    pass

                            from explicit_handoffs import get_handoff_manager

                            manager = get_handoff_manager()
                            if manager:
                                manager.create_handoff(
                                    from_agent=expert_name,
                                    to_agent=to_name,
                                    task=task_msg,
                                    context={
                                        "parent_result": report_text,
                                        "parent_task_id": task_id,
                                    },
                                    expected_output=f"Swarm handoff result for {to_name}",
                                )
                                if contract_json:
                                    h_list = manager.get_pending_handoffs(to_name)
                                    if h_list:
                                        h_list[0].validation_schema = contract_json

                            # [SINGULARITY 27.0] Create real DB subtask so workers actually pick it up
                            # parent_task_id links this new task to its origin for tracing
                            try:
                                import uuid as _uuid_mod

                                _subtask_id = _uuid_mod.uuid4()
                                _subtask_title = f"[HANDOFF from {expert_name}] {task_msg[:120]}"
                                _subtask_meta = json.dumps(
                                    {
                                        "handoff_from": expert_name,
                                        "parent_task_id": str(task_id),
                                        "contract": contract_json,
                                        "is_handoff": True,
                                    }
                                )
                                # Idempotent insert: wrap in try/except for unique violation (23505).
                                # The dedup index prevents duplicate pending/in_progress tasks with same title.
                                # Erlang principle: let it crash → catch gracefully, not loudly fail.
                                try:
                                    await conn.execute(
                                        """
                                        INSERT INTO tasks
                                            (id, parent_task_id, title, description, status, priority,
                                             metadata, created_at, updated_at)
                                        VALUES
                                            ($1, $2, $3, $4, 'pending', 5, $5::jsonb, NOW(), NOW())
                                        """,
                                        _subtask_id,
                                        # [v149.21] uuid здесь — UnboundLocalError: локальный
                                        # `import uuid` в другой ветке process_task делает имя
                                        # локальным для всей функции. Используем _uuid_mod (импорт
                                        # в этом же блоке, строкой выше).
                                        _uuid_mod.UUID(str(db_task_id)) if is_valid_uuid else None,
                                        _subtask_title,
                                        task_msg,
                                        _subtask_meta,
                                    )
                                except Exception as _ins_err:
                                    _err_str = str(_ins_err)
                                    if (
                                        "unique" in _err_str.lower()
                                        or "23505" in _err_str
                                        or "dedup" in _err_str.lower()
                                    ):
                                        logger.info(
                                            f"⏭️ [SWARM] Subtask already queued for handoff from {expert_name} "
                                            f"(dedup — idempotent skip)"
                                        )
                                    else:
                                        raise
                                logger.info(
                                    f"🐝 [SWARM] {expert_name} → {to_name}: subtask {_subtask_id} created in DB "
                                    f"(parent={task_id})"
                                )
                                await actor.record_event(
                                    "handoff_created",
                                    {
                                        "to_agent": to_name,
                                        "subtask_id": str(_subtask_id),
                                        "task_msg": task_msg[:200],
                                    },
                                )
                            except Exception as _sub_err:
                                logger.error(
                                    f"❌ [SWARM] Failed to create subtask in DB: {_sub_err}"
                                )

                    except Exception as he:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.error(f"❌ [SWARM] Handoff detection failed: {he}")

                # [SINGULARITY 27.0] Stub/unavailable result → requeue with exponential backoff
                # "Все источники недоступны" = ALL LLM routes failed — not a result, just a miss.
                # Do NOT mark completed; put back in queue so a worker can retry when LLMs free up.
                _STUB_MARKER = "все источники недоступны"
                _MAX_RETRIES = int(os.getenv("TASK_MAX_RETRIES", "3"))
                _is_stub = _STUB_MARKER in report_text.lower()
                _retry_count = task_data.get("retry_count") or 0

                if _is_stub and is_valid_uuid:
                    if _retry_count < _MAX_RETRIES:
                        _backoff_minutes = 2**_retry_count * 5  # 5, 10, 20 minutes
                        await conn.execute(
                            """
                            UPDATE tasks
                            SET status = 'pending',
                                retry_count = retry_count + 1,
                                retry_after = NOW() + ($2 || ' minutes')::INTERVAL,
                                updated_at = NOW()
                            WHERE id = $1
                            """,
                            db_task_id,
                            str(_backoff_minutes),
                        )
                        await redis_manager.update_task_status(task_id, "pending")
                        logger.warning(
                            f"♻️ [REQUEUE] Task {task_id} got stub result "
                            f"(attempt {_retry_count + 1}/{_MAX_RETRIES}) "
                            f"— requeueing in {_backoff_minutes}m"
                        )
                        return
                    else:
                        logger.warning(
                            f"🚫 [REQUEUE] Task {task_id} exhausted {_MAX_RETRIES} retries — marking failed"
                        )
                        await conn.execute(
                            "UPDATE tasks SET status='failed', result=$2, updated_at=NOW() WHERE id=$1",
                            db_task_id,
                            report_text,
                        )
                        await redis_manager.update_task_status(
                            task_id, "failed", result=report_text
                        )
                        return

                # [SINGULARITY 31.3] Board consultation for high-priority tasks
                priority = task_data.get("metadata", {}).get("priority", 5)
                if isinstance(priority, str):
                    priority = 8 if priority.lower() == "high" else 5

                if priority >= 8:
                    try:
                        from strategic_board import consult_board

                        goal_snip = str(
                            task_data.get("description")
                            or task_data.get("goal")
                            or task_data.get("title")
                            or task_id
                        )[:100]
                        await consult_board(
                            question=f"Задача приоритета {priority}: {goal_snip}",
                            source="task_escalation",
                        )
                    except Exception as board_err:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.warning(f"[BOARD] Consult failed (non-critical): {board_err}")

                    # [SINGULARITY 28.7] Mandatory Adversarial Trust Gate
                    # [v150.26] SELF-HEAL: Rejection → перегенерация с причиной
                    # отказа, а не мгновенный failed. Причина (attack_report)
                    # пробрасывается в новый промпт как доп. инструкция.
                    _self_heal_attempt = 0
                    while True:
                        try:
                            from adversarial_critic import verify_high_priority_task

                            verification = await verify_high_priority_task(
                                str(task_id), report_text
                            )
                            verification_reason = str(
                                verification.get("verification_reason") or ""
                            ).strip()
                            degraded_reasons = {
                                "critic_output_parse_error",
                                "critic_unavailable_or_empty_output",
                            }
                            if verification_reason in degraded_reasons:
                                logger.warning(
                                    "⚠️ [TRUST GATE] Degraded verification for task %s: %s",
                                    task_id,
                                    verification_reason,
                                )
                            if verification.get("survived", True):
                                logger.info(
                                    "🛡️ [TRUST GATE] Task %s SURVIVED adversarial attack (reason=%s).",
                                    task_id,
                                    verification_reason or "unspecified",
                                )
                                break
                            _rejection_reason = str(verification.get("attack_report") or "").strip()
                            if _self_heal_attempt >= SELF_HEAL_MAX_REGEN:
                                logger.error(
                                    "💀 [TRUST GATE] Task %s REJECTED after %d self-heal попыток: %s",
                                    task_id,
                                    _self_heal_attempt,
                                    _rejection_reason,
                                )
                                raise ValueError(f"Adversarial Rejection: {_rejection_reason}")
                            # [v150.26] Регенерация с УЧЁТОМ причины отказа:
                            # причина идёт в промпт (run_smart_agent_async не
                            # имеет system-параметра — доп. контекст через prompt).
                            _self_heal_attempt += 1
                            logger.warning(
                                "🔁 [SELF-HEAL] Task %s: Rejection (попытка %d/%d). Причина: %s — перегенерация",
                                task_id,
                                _self_heal_attempt,
                                SELF_HEAL_MAX_REGEN,
                                _rejection_reason[:200],
                            )
                            _heal_prompt = (
                                str(description or task_id)
                                + "\n\n[SELF-HEAL] ПРЕДЫДУЩАЯ ПОПЫТКА ОТКЛОНЕНА. "
                                + f"Причина: {_rejection_reason[:1000]}. "
                                + "Исправь именно это. Не повторяй ошибки предыдущей версии."
                            )
                            _heal_raw = await run_smart_agent_async(
                                _heal_prompt,
                                expert_name=expert_name,
                                category=task_data.get("category", "general"),
                                is_vip=is_dialogue_task,
                                session_id=f"task:{task_id}:selfheal",
                            )
                            _heal_text = str(
                                _heal_raw.get("result")
                                if isinstance(_heal_raw, dict)
                                else _heal_raw
                            )
                            if (
                                isinstance(_heal_text, str)
                                and _heal_text.strip()
                                and not _heal_text.startswith("⚠️ Не удалось получить")
                                and "все источники недоступны" not in _heal_text.lower()
                            ):
                                report_text = _heal_text
                            else:
                                logger.warning(
                                    "⚠️ [SELF-HEAL] Task %s: регенерация пустая/стаб — повтор проверки",
                                    task_id,
                                )
                        except ValueError:
                            raise
                        except Exception as gate_err:
                            logger.warning(
                                f"⚠️ [TRUST GATE] Verification skipped due to error: {gate_err}"
                            )
                            break

                # [SINGULARITY 29.7] Auto-Verification Loop for R&D
                is_rd = task_data.get("metadata", {}).get("is_rd")
                is_verification = task_data.get("metadata", {}).get("is_verification")

                if is_rd and not is_verification:
                    logger.info(
                        f"🔍 [SINGULARITY 29.7] Triggering Cross-Verification for R&D task {task_id}"
                    )
                    try:
                        from services.blackboard_service import get_blackboard_service

                        bb = get_blackboard_service()

                        verification_task_id = f"VERIFY_{task_id}_{uuid.uuid4().hex[:8]}"
                        verification_goal = f"### CROSS-VERIFICATION REQUIRED\n\nExpert {expert_name} has proposed an R&D solution for: {description[:100]}...\n\n**PROPOSED SOLUTION:**\n{report_text[:1000]}\n\n**TASK:** Audit this solution for technical feasibility, security risks, and architectural alignment. Provide a 'GO' or 'REJECT' decision with reasoning."

                        # Target a different expert (e.g. QA or Security)
                        target_expert = "Анна" if expert_name != "Анна" else "Алексей"

                        await bb.post_goal(
                            verification_task_id,
                            verification_goal,
                            {
                                "original_task_id": str(task_id),
                                "canonical_task_id": db_task_id,
                                "source_expert": expert_name,
                                "target_expert": target_expert,
                                "is_verification": True,
                                "priority": "high",
                                "category": "r&d_optimization",
                            },
                        )
                        logger.info(
                            f"✅ [SINGULARITY 29.7] Verification task {verification_task_id} posted to Blackboard."
                        )

                        # We mark the original as 'completed' but with a note that it's pending verification
                        # In a more complex system, we'd have a 'pending_verification' status.
                        # For now, we use metadata to track this.
                        if is_valid_uuid:
                            await conn.execute(
                                "UPDATE tasks SET metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb WHERE id = $1",
                                db_task_id,
                                json.dumps(
                                    {
                                        "verification_status": "pending",
                                        "verification_task_id": verification_task_id,
                                    }
                                ),
                            )
                    except Exception as v_err:
                        logger.error(
                            f"❌ [SINGULARITY 29.7] Failed to trigger verification: {v_err}"
                        )

                source_attribution = _extract_source_attribution()
                effective_risk = str(
                    metadata.get("risk_level") or contract_trace.get("risk_level") or "medium"
                ).lower()
                hitl_payload = {
                    "enabled": HITL_ENFORCE_HIGH_RISK_TASKS,
                    "checkpoint": "pre_completion_high_risk",
                    "requested": False,
                    "required": effective_risk in HITL_HIGH_RISK_LEVELS,
                }
                if effective_risk in HITL_HIGH_RISK_LEVELS:
                    try:
                        from human_approval import get_approval_system

                        approval_system = get_approval_system()
                        approval_id = await approval_system.request_approval(
                            requester_agent=expert_name,
                            action_description=f"production high-risk task completion: {task_id} {description[:120]}",
                            estimated_impact=f"risk={effective_risk}; source_count={len(source_attribution)}",
                            trace_id=str(task_id),
                        )
                        if approval_id:
                            hitl_payload["requested"] = True
                            hitl_payload["approval_id"] = approval_id
                            hitl_payload["status"] = "pending"
                            if HITL_ENFORCE_HIGH_RISK_TASKS:
                                approved = await approval_system.wait_for_approval(
                                    approval_id, timeout_seconds=HITL_APPROVAL_TIMEOUT_SEC
                                )
                                hitl_payload["status"] = (
                                    "approved" if approved else "rejected_or_timeout"
                                )
                                if not approved and is_valid_uuid:
                                    await conn.execute(
                                        """
                                        UPDATE tasks
                                        SET status = 'pending',
                                            retry_after = NOW() + INTERVAL '5 minutes',
                                            updated_at = NOW(),
                                            metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb
                                        WHERE id = $1
                                        """,
                                        db_task_id,
                                        json.dumps(
                                            {
                                                "hitl_status": "awaiting_approval",
                                                "hitl_approval_id": approval_id,
                                                "last_progress_at": datetime.now(
                                                    timezone.utc
                                                ).isoformat(),
                                            },
                                            ensure_ascii=False,
                                        ),
                                    )
                                    await redis_manager.update_task_status(task_id, "pending")
                                    logger.warning(
                                        "⏸️ [HITL] Task %s paused pending approval id=%s",
                                        task_id,
                                        approval_id,
                                    )
                                    return
                    except Exception as hitl_err:
                        logger.warning(
                            "⚠️ [HITL] checkpoint failed for task=%s: %s", task_id, hitl_err
                        )
                        hitl_payload["error"] = str(hitl_err)[:300]

                audit_trail = {
                    "schema": "expert_audit_v1",
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "risk_level": effective_risk,
                    "result_sha256": hashlib.sha256(
                        report_text.encode("utf-8", errors="ignore")
                    ).hexdigest(),
                    "source_count": len(source_attribution),
                    "source_attribution": source_attribution,
                    "contract_trace": contract_trace,
                    "hitl": hitl_payload,
                }

                # [v149.51] QC-live (Глеб, 12.10 + 14.10×2): стаб «модели не дали текста»
                # НЕ ответ — completed со стабом ложь в реестре задач (аудит-слой 7:
                # error-text как результат). Ре-очередь с бэкоффом; после 3 попыток —
                # честный failed. API-контракт ai_core (строка для пользователя) не трогаем.
                _stub_like = isinstance(report_text, str) and (
                    report_text.startswith("⚠️ Не удалось получить ответ от локальных моделей")
                    or len(report_text.strip()) < 40
                )
                if _stub_like:
                    _stub_source = str((metadata or {}).get("source") or "").strip().lower()
                    _stub_max_retries = max(1, int(os.getenv("LLM_STUB_MAX_RETRIES", "3")))
                    _stub_background_sources = {
                        s.strip().lower()
                        for s in os.getenv(
                            "LLM_STUB_BACKGROUND_SOURCES",
                            "security_responder,nightly_hypothesis_debate,launchd_watchdog,predictive_monitor",
                        ).split(",")
                        if s.strip()
                    }
                    _stub_retry_base_minutes = max(
                        1, int(os.getenv("LLM_STUB_RETRY_BASE_MINUTES", "5"))
                    )
                    _stub_background_retry_minutes = max(
                        5, int(os.getenv("LLM_STUB_BACKGROUND_RETRY_MINUTES", "30"))
                    )
                    if not report_text.strip():
                        report_text = (
                            "⚠️ Не удалось получить ответ от локальных моделей (пустой ответ). "
                            "Повторите запрос или проверьте MLX health: 11435."
                        )
                    try:
                        stub_retries = int((metadata or {}).get("llm_stub_retries", 0))
                    except (TypeError, ValueError):
                        stub_retries = 0
                    if is_valid_uuid and stub_retries < _stub_max_retries:
                        _backoff_minutes = _stub_retry_base_minutes * max(1, 2**stub_retries)
                        await conn.execute(
                            """
                            UPDATE tasks
                            SET status = 'pending',
                                retry_after = NOW() + ($3 || ' minutes')::INTERVAL,
                                updated_at = NOW(),
                                metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb
                            WHERE id = $1
                            """,
                            db_task_id,
                            json.dumps(
                                {
                                    "llm_stub_retries": stub_retries + 1,
                                    "last_error": "llm_no_text_stub_requeued",
                                    "last_progress_at": datetime.now(timezone.utc).isoformat(),
                                    "llm_stub_source": _stub_source,
                                    "next_retry_after": (
                                        datetime.now(timezone.utc)
                                        + timedelta(minutes=_backoff_minutes)
                                    ).isoformat(),
                                },
                                ensure_ascii=False,
                            ),
                            str(_backoff_minutes),
                        )
                        await redis_manager.update_task_status(task_id, "pending")
                        logger.warning(
                            "🔁 [STUB-GUARD] Task %s: LLM вернул стаб — ре-очередь (попытка %s/%s, backoff=%sm)",
                            task_id,
                            stub_retries + 1,
                            _stub_max_retries,
                            _backoff_minutes,
                        )
                        await redis_manager.release_task_lock(task_id)
                        if hb_thread is not None:
                            hb_thread.stopped = True
                        try:
                            from services.blackboard_service import get_blackboard_service

                            bb = get_blackboard_service()
                            bb_client = await bb.redis.get_client()
                            await bb_client.delete(f"blackboard:heartbeat:{task_id}")
                            await bb.release_task(task_id, expert_name)
                        except Exception:
                            pass
                        return
                    # For background/internal sources, exhausted stub retries should not become hard-fail.
                    # Keep task pending with longer backoff to avoid false incident noise under transient
                    # model pressure (security/nightly waves).
                    if is_valid_uuid and _stub_source in _stub_background_sources:
                        await conn.execute(
                            """
                            UPDATE tasks
                            SET status = 'pending',
                                retry_after = NOW() + ($3 || ' minutes')::INTERVAL,
                                updated_at = NOW(),
                                metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb
                            WHERE id = $1
                            """,
                            db_task_id,
                            json.dumps(
                                {
                                    "last_error": "llm_no_text_stub_deferred",
                                    "llm_stub_retries": stub_retries,
                                    "llm_stub_source": _stub_source,
                                    "llm_stub_deferred": True,
                                    "llm_stub_deferred_reason": "background_source_exhausted",
                                    "last_progress_at": datetime.now(timezone.utc).isoformat(),
                                    "next_retry_after": (
                                        datetime.now(timezone.utc)
                                        + timedelta(minutes=_stub_background_retry_minutes)
                                    ).isoformat(),
                                },
                                ensure_ascii=False,
                            ),
                            str(_stub_background_retry_minutes),
                        )
                        await redis_manager.update_task_status(task_id, "pending")
                        logger.warning(
                            "⏳ [STUB-GUARD] Task %s: source=%s exhausted retries -> deferred pending (%sm) instead of failed",
                            task_id,
                            _stub_source or "unknown",
                            _stub_background_retry_minutes,
                        )
                        await redis_manager.release_task_lock(task_id)
                        if hb_thread is not None:
                            hb_thread.stopped = True
                        try:
                            from services.blackboard_service import get_blackboard_service

                            bb = get_blackboard_service()
                            bb_client = await bb.redis.get_client()
                            await bb_client.delete(f"blackboard:heartbeat:{task_id}")
                            await bb.release_task(task_id, expert_name)
                        except Exception:
                            pass
                        return
                    if is_valid_uuid:
                        await conn.execute(
                            """
                            UPDATE tasks
                            SET status = 'failed',
                                result = $2,
                                updated_at = NOW(),
                                metadata = COALESCE(metadata, '{}'::jsonb) || $3::jsonb
                            WHERE id = $1
                            """,
                            db_task_id,
                            report_text,
                            json.dumps(
                                {
                                    "last_error": "llm_no_text_stub_exhausted",
                                    "llm_stub_retries": stub_retries,
                                    "last_progress_at": datetime.now(timezone.utc).isoformat(),
                                },
                                ensure_ascii=False,
                            ),
                        )
                        await redis_manager.update_task_status(task_id, "failed")
                        logger.error(
                            "⛔ [STUB-GUARD] Task %s: стаб после %s ретраев — честный failed",
                            task_id,
                            stub_retries,
                        )
                        await redis_manager.release_task_lock(task_id)
                        if hb_thread is not None:
                            hb_thread.stopped = True
                        try:
                            from services.blackboard_service import get_blackboard_service

                            bb = get_blackboard_service()
                            bb_client = await bb.redis.get_client()
                            await bb_client.delete(f"blackboard:heartbeat:{task_id}")
                            await bb.release_task(task_id, expert_name)
                        except Exception:
                            pass
                        return

                # [v149.58] JUDGE-GATE: рубричная оценка; слабый ответ → 1
                # перегенерация с фидбеком. Fail-open: судья недоступен → пропуск.
                if (
                    JUDGE_GATE_ENABLED
                    and isinstance(report_text, str)
                    and report_text.strip()
                    and description
                ):
                    try:
                        _gate_question = (
                            description if isinstance(description, str) else str(description or "")
                        )
                        if judge_should_skip(
                            question=_gate_question,
                            answer=report_text,
                            current_task_id=str(task_id),
                        ):
                            logger.info(
                                "🧑‍⚖️ [JUDGE-GATE] skip mismatch task=%s",
                                task_id,
                            )
                            try:
                                gate_meta = {"judge_skipped": "context_mismatch"}
                                if is_valid_uuid:
                                    _meta_pool = await get_db_pool()
                                    async with _meta_pool.acquire() as _meta_conn:
                                        await _meta_conn.execute(
                                            """
                                            UPDATE tasks
                                            SET metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb
                                            WHERE id = $1
                                            """,
                                            db_task_id,
                                            json.dumps(gate_meta, ensure_ascii=False),
                                        )
                                metadata = {**(metadata or {}), **gate_meta}
                            except Exception as _gm_err:
                                logger.warning(
                                    "[JUDGE-GATE] mismatch meta write failed for %s: %s",
                                    task_id,
                                    _gm_err,
                                )
                            gate_score, gate_issues = None, "context_mismatch"
                        else:
                            gate_score, gate_issues = await judge_gate_score(
                                _gate_question, report_text, task_id=str(task_id)
                            )
                        gate_regen = 0
                        try:
                            gate_regen = int((metadata or {}).get("judge_regen", 0))
                        except (TypeError, ValueError):
                            gate_regen = 0
                        if gate_score is not None and gate_score < JUDGE_GATE_MIN_SCORE:
                            if gate_regen < JUDGE_GATE_MAX_REGEN:
                                logger.warning(
                                    "🧑‍⚖️ [JUDGE-GATE] Task %s: score=%.0f < %.0f — перегенерация. Замечания: %s",
                                    task_id,
                                    gate_score,
                                    JUDGE_GATE_MIN_SCORE,
                                    (gate_issues or "н/д")[:150],
                                )
                                fix_prompt = (
                                    _gate_question
                                    + f"\n\n[КОНТРОЛЬ КАЧЕСТВА] Предыдущая версия ответа оценена на {gate_score:.0f}/10. "
                                    + f"Замечания: {gate_issues or 'недостаточно полно и конкретно'}. "
                                    + "Напиши ответ заново: полностью ответь на задание, приведи конкретику и факты, без воды и метакомментариев."
                                )
                                regen_raw = await run_smart_agent_async(
                                    fix_prompt,
                                    expert_name=expert_name,
                                    category=task_data.get("category", "general"),
                                    is_vip=is_dialogue_task,
                                    session_id=f"task:{task_id}:regen",
                                )
                                regen_text = str(
                                    regen_raw.get("result")
                                    if isinstance(regen_raw, dict)
                                    else regen_raw
                                )
                                if (
                                    isinstance(regen_text, str)
                                    and regen_text.strip()
                                    and not regen_text.startswith("⚠️ Не удалось получить")
                                ):
                                    score2, issues2 = await judge_gate_score(
                                        _gate_question, regen_text
                                    )
                                    if score2 is None or score2 >= gate_score:
                                        report_text = regen_text
                                        gate_score = score2 if score2 is not None else gate_score
                                        gate_issues = issues2
                                        gate_regen += 1
                                        logger.info(
                                            "🧑‍⚖️ [JUDGE-GATE] Task %s: перегенерация принята (score=%s)",
                                            task_id,
                                            f"{score2:.0f}" if score2 is not None else "n/a",
                                        )
                                    else:
                                        logger.info(
                                            "🧑‍⚖️ [JUDGE-GATE] Task %s: перегенерация хуже (%.0f < %.0f) — оставляем первую",
                                            task_id,
                                            score2,
                                            gate_score,
                                        )
                            else:
                                logger.info(
                                    "🧑‍⚖️ [JUDGE-GATE] Task %s: score=%.0f — лимит регенераций исчерпан, завершаем",
                                    task_id,
                                    gate_score,
                                )
                        if gate_score is not None and gate_score < JUDGE_GATE_MIN_SCORE:
                            # [v149.58] Честность: слабый ответ уходит потребителю
                            # с явной пометкой low_quality (не фейковый completed)
                            logger.error(
                                "⚠️ [JUDGE-GATE] Task %s: завершение со score=%.0f — помечаем low_quality",
                                task_id,
                                gate_score,
                            )
                            report_text = (
                                "⚠️ [Качество ответа понижено контролёром (score "
                                + f"{gate_score:.0f}/10). Замечания: {(gate_issues or 'н/д')[:200]}]\n\n"
                                + report_text
                            )
                        if gate_score is not None:
                            try:
                                gate_meta = {
                                    "judge_score": gate_score,
                                    "judge_issues": (gate_issues or "")[:300],
                                    "judge_regen": gate_regen,
                                }
                                if is_valid_uuid:
                                    # [v149.60] свежий коннект: внешний conn к этому
                                    # моменту уже возвращён в пул (InterfaceError)
                                    _meta_pool = await get_db_pool()
                                    async with _meta_pool.acquire() as _meta_conn:
                                        await _meta_conn.execute(
                                            """
                                            UPDATE tasks
                                            SET metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb
                                            WHERE id = $1
                                            """,
                                            db_task_id,
                                            json.dumps(gate_meta, ensure_ascii=False),
                                        )
                                metadata = {**(metadata or {}), **gate_meta}
                            except Exception as _gm_err:
                                # [v149.58] loud: потеря judge-меты = слепой аудит качества
                                logger.warning(
                                    "[JUDGE-GATE] meta write failed for %s: %s",
                                    task_id,
                                    _gm_err,
                                )
                    except Exception as gate_err:
                        logger.debug(f"[JUDGE-GATE] skipped: {gate_err}")

                completion_committed = True
                global _last_success_ts
                _last_success_ts = int(time.time())
                _finish_status = "completed"
                _finish_result = report_text
                _ceiling = os.getenv("CHILD_CEILING", "off").strip().lower()
                if _ceiling in {"log", "enforce"}:
                    try:
                        try:
                            from app.turn_harness.child import result_violation
                        except ImportError:
                            from turn_harness.child import result_violation

                        _why = result_violation(
                            metadata if isinstance(metadata, dict) else {},
                            report_text,
                        )
                        if _why:
                            logger.warning("[CHILD] %s task=%s (%s)", _ceiling, task_id, _why)
                            if _ceiling == "enforce":
                                _finish_status = "failed"
                                _finish_result = json.dumps(
                                    {"error": "schema", "detail": _why},
                                    ensure_ascii=False,
                                )
                    except Exception as _child_finish_e:
                        logger.warning(
                            "[CHILD] result check skipped task=%s: %s",
                            task_id,
                            _child_finish_e,
                        )

                if is_valid_uuid:
                    # TODO: Convert f-string to %s formatting for performance
                    logger.info(
                        "DEBUG_PRINT: Updating task %s to %s in DB", task_id, _finish_status
                    )
                    finish_pool = await get_db_pool()
                    async with finish_pool.acquire() as finish_conn:
                        _update_res = await finish_conn.execute(
                            """
                            UPDATE tasks
                            SET status = $4,
                                result = $2,
                                completed_at = CASE WHEN $4 = 'completed' THEN NOW() ELSE completed_at END,
                                updated_at = NOW(),
                                metadata = COALESCE(metadata, '{}'::jsonb) || $3::jsonb
                            WHERE id = $1
                              AND status = 'in_progress'
                        """,
                            db_task_id,
                            _finish_result,
                            json.dumps(
                                {
                                    "completion_reason": (
                                        "worker_success"
                                        if _finish_status == "completed"
                                        else "child_schema"
                                    ),
                                    "completed_by": expert_name,
                                    "last_progress_at": datetime.now(timezone.utc).isoformat(),
                                    "task_contract_version": contract_trace["version"],
                                    "task_contract_output_schema": contract_trace["output_schema"],
                                    "task_contract_risk_level": contract_trace["risk_level"],
                                    "source_attribution": source_attribution,
                                    "audit_trail": audit_trail,
                                },
                                ensure_ascii=False,
                            ),
                            _finish_status,
                        )
                        try:
                            _updated_rows = int(str(_update_res).split()[-1])
                        except Exception:
                            _updated_rows = 0
                        if _updated_rows == 0:
                            completion_committed = False
                            _final_status = await finish_conn.fetchval(
                                "SELECT status FROM tasks WHERE id = $1", db_task_id
                            )
                            logger.info(
                                "⏭️ [WORKER] Completion skipped for %s: current_status=%s",
                                task_id,
                                _final_status,
                            )

                if completion_committed:
                    try:
                        await redis_manager.update_task_status(
                            task_id, "completed", result=report_text
                        )
                    except Exception as status_err:
                        logger.warning(
                            "⚠️ [WORKER] Redis completed status update failed for %s: %s",
                            task_id,
                            status_err,
                        )
                    try:
                        try:
                            from memory.journal_manager import record_worker_outcome
                        except ImportError:
                            from app.memory.journal_manager import record_worker_outcome

                        _journal_pool = await get_db_pool()
                        await record_worker_outcome(
                            _journal_pool,
                            expert_name,
                            db_task_id or task_id,
                            summary=f"Task completed: {str(description or task_id)[:200]}",
                            learnings=(report_text or "")[:400],
                            importance=6,
                            execution_mode="success",
                        )
                    except Exception as j_err:
                        logger.debug("Journaling skipped for success %s: %s", task_id, j_err)

                    # [SKILL-LOOP] WRITE: compact experience on successful completion
                    if _finish_status == "completed":
                        try:
                            try:
                                from app.skill_experience_loop import (
                                    maybe_commit_expert_experience,
                                )
                            except ImportError:
                                from skill_experience_loop import (
                                    maybe_commit_expert_experience,
                                )

                            _goal_for_exp = ""
                            if isinstance(metadata, dict):
                                _goal_for_exp = str(
                                    metadata.get("goal")
                                    or metadata.get("title")
                                    or metadata.get("original_description")
                                    or ""
                                ).strip()
                            if not _goal_for_exp:
                                _goal_for_exp = str(_task_goal_for_exp or task_id or "")[:300]
                            await maybe_commit_expert_experience(
                                goal=_goal_for_exp,
                                result=str(report_text or "")[:400],
                                expert_name=str(expert_name or ""),
                                outcome="passed",
                            )
                        except Exception as _exp_write_err:
                            logger.debug(
                                "[SKILL-LOOP] experience write skipped for %s: %s",
                                task_id,
                                _exp_write_err,
                            )

                # [SINGULARITY 26.3] Extract reasoning_trace and store in task metadata
                if "<reasoning_trace>" in report_text and is_valid_uuid:
                    try:
                        import re as _re

                        _trace_match = _re.search(
                            r"<reasoning_trace>(.*?)</reasoning_trace>", report_text, _re.DOTALL
                        )
                        if _trace_match:
                            _trace = _trace_match.group(1).strip()
                            trace_pool = await get_db_pool()
                            async with trace_pool.acquire() as trace_conn:
                                await trace_conn.execute(
                                    "UPDATE tasks SET metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb WHERE id = $1",
                                    db_task_id,
                                    json.dumps({"reasoning_trace": _trace[:2000]}),
                                )
                            # TODO: Convert f-string to %s formatting for performance
                            logger.info(f"🧠 [REFLECTION] reasoning_trace saved for task {task_id}")
                    except Exception as _te:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.debug(f"reasoning_trace extraction failed: {_te}")

                # [SINGULARITY 26.3] Final State Snapshot
                if actor:
                    try:
                        await actor.save_snapshot()
                        await actor.record_event("task_completed", {"result_len": len(report_text)})
                    except Exception:
                        pass

                # Сингулярность 10.0: Снимаем блокировку идемпотентности
                await redis_manager.release_task_lock(task_id)

                # 4. Сохраняем инсайт в базу знаний (через Knowledge Fabric)
                try:
                    fabric = get_knowledge_fabric()
                    await fabric.store(
                        report_text,
                        expert_name,
                        metadata={
                            "task_id": task_id,
                            "source": "worker_service",
                            "fabric_unified": True,
                        },
                    )
                except Exception as fabric_err:
                    logger.warning(
                        "⚠️ [WORKER] Non-critical fabric.store failed for %s: %s",
                        task_id,
                        fabric_err,
                    )

                # [SINGULARITY 30.5] Stop Sidecar Heartbeat (if enabled)
                if hb_thread is not None:
                    hb_thread.stopped = True

                try:
                    from services.blackboard_service import get_blackboard_service

                    bb = get_blackboard_service()
                    client = await bb.redis.get_client()
                    await client.delete(f"blackboard:heartbeat:{task_id}")
                    # [SINGULARITY 31.2] Release task from expert's active set
                    await bb.release_task(task_id, expert_name)
                    await client.hdel("blackboard:goals", str(task_id))
                    if db_task_id:
                        await client.hdel("blackboard:goals", str(db_task_id))

                    # [SINGULARITY 29.3] Notify R&D completion
                    if task_data.get("metadata", {}).get("is_rd"):
                        try:
                            from services.notification_service import get_notification_service

                            notifier = get_notification_service()
                            await notifier.notify(
                                "🚀 R&D задача завершена",
                                f"Эксперт {expert_name} завершил R&D: {description[:100]}...",
                                priority="high",
                                tags=["rocket", "brain"],
                            )
                        except Exception:
                            pass
                except Exception:
                    pass

                # [SINGULARITY 24.3] Живой Чат: Публикация ответа эксперта в EventBus
                if task_data.get("metadata", {}).get("is_dialogue"):
                    try:
                        # [SINGULARITY 24.3] Fix: Universal import for EventBus
                        try:
                            from app.event_bus import Event, EventType, get_event_bus
                        except ImportError:
                            from event_bus import Event, EventType, get_event_bus

                        import uuid

                        bus = get_event_bus()
                        dialogue_id = task_data.get("metadata", {}).get("dialogue_id")

                        await bus.publish(
                            Event(
                                event_id=str(uuid.uuid4()),
                                event_type=EventType.EXPERT_RESPONSE,
                                payload={
                                    "dialogue_id": dialogue_id,
                                    "expert_name": expert_name,
                                    "response": report_text,
                                },
                                source=expert_name,
                            )
                        )
                        logger.info(
                            f"🎭 [DIALOGUE] Expert {expert_name} published response for {dialogue_id}"
                        )
                    except Exception as e:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.error(f"⚠️ [DIALOGUE] Failed to publish response: {e}")

                # [SINGULARITY 30.0] Post-task Memory Release Hook
                try:
                    import psutil

                    ram_usage = psutil.virtual_memory().percent
                    if ram_usage > 85:
                        used_model = metadata.get("model_hint") or os.getenv("VICTORIA_MODEL")
                        # Never unload immortal models
                        from ollama_keep_alive_policy import IMMORTAL_MODELS

                        is_immortal = any(m in (used_model or "") for m in IMMORTAL_MODELS)

                        if used_model and not is_immortal:
                            logger.warning(
                                f"♻️ [POST-TASK] High RAM ({ram_usage}%). Releasing model {used_model}..."
                            )
                            import httpx

                            ollama_base = _ollama_url_for_model(used_model)
                            async with httpx.AsyncClient(timeout=5.0) as _hc:
                                await _hc.post(
                                    f"{ollama_base}/api/generate",
                                    json={"model": used_model, "prompt": "", "keep_alive": 0},
                                )
                            # TODO: Convert f-string to %s formatting for performance
                            logger.info(f"✅ [POST-TASK] Model {used_model} released from VRAM/RAM")
                except Exception as release_err:
                    # TODO: Convert f-string to %s formatting for performance
                    logger.debug(f"Post-task memory release failed: {release_err}")

                # TODO: Convert f-string to %s formatting for performance
                logger.info(f"✅ [WORKER] Задача {task_id} успешно завершена")

                if _PROMETHEUS_AVAILABLE:
                    duration = time.perf_counter() - task_start_time
                    _worker_tasks_total.labels(queue=queue_name, status="completed").inc()
                    _worker_task_duration_seconds.labels(queue=queue_name).observe(duration)
                    _worker_active.labels(queue=queue_name).dec()

                # [SWISS-CLOCK] PUBLISH completion event для pub/sub подписчиков (perpetual_evolution и др.)
                try:
                    _redis_client = await redis_manager.get_client()
                    await _redis_client.publish(f"task:completed:{task_id}", "completed")
                except Exception as _pub_err:
                    # TODO: Convert f-string to %s formatting for performance
                    logger.debug(f"[PUBSUB] Publish failed (non-critical): {_pub_err}")

                # [SINGULARITY 26.4] Детерминированный handoff — без LLM-тегов
                try:
                    from explicit_handoffs import detect_deterministic_handoff

                    auto_handoff = detect_deterministic_handoff(
                        from_agent=expert_name,
                        task_description=description,
                        task_result=report_text[:300],
                        category=task_data.get("category", "general"),
                    )
                    if auto_handoff:
                        logger.info(
                            f"🔀 [AUTO-HANDOFF] {expert_name} → {auto_handoff.to_agent} "
                            f"| ID: {auto_handoff.handoff_id}"
                        )

                        # [SINGULARITY 28.6] Peer-to-Peer Market: Post handoff to Blackboard
                        try:
                            from services.blackboard_service import get_blackboard_service

                            blackboard = get_blackboard_service()
                            await blackboard.post_goal(
                                auto_handoff.handoff_id,
                                f"HANDOFF from {expert_name}: {auto_handoff.task}",
                                {
                                    "original_task_id": str(task_id),
                                    "canonical_task_id": db_task_id,
                                    "target_expert": auto_handoff.to_agent,
                                    "priority": "high",
                                    "is_handoff": True,
                                },
                            )
                        except Exception as h_err:
                            # TODO: Convert f-string to %s formatting for performance
                            logger.warning(f"⚠️ [MARKET] Failed to post handoff: {h_err}")

                        if actor:
                            await actor.record_event(
                                "handoff_created",
                                {
                                    "to_agent": auto_handoff.to_agent,
                                    "handoff_id": auto_handoff.handoff_id,
                                },
                            )
                except Exception as _hf_err:
                    # TODO: Convert f-string to %s formatting for performance
                    logger.debug(f"[HANDOFF] Deterministic check failed (non-critical): {_hf_err}")

    except asyncio.TimeoutError:
        logger.error(
            f"⌛ [CIRCUIT BREAKER] Задача {task_id} прервана по таймауту ({TASK_TOTAL_TIMEOUT}с)"
        )
        error_msg = f"Task timed out after {TASK_TOTAL_TIMEOUT}s (Circuit Breaker)"

        # [SINGULARITY 30.5] Stop Sidecar Heartbeat
        if hb_thread is not None:
            hb_thread.stopped = True

            # [SINGULARITY 30.0] Resume suspended tasks on timeout
            try:
                await actor.record_event(
                    "task_failed", {"reason": "timeout", "timeout_sec": TASK_TOTAL_TIMEOUT}
                )
            except Exception:
                pass
        if _PROMETHEUS_AVAILABLE:
            _worker_tasks_total.labels(queue=queue_name, status="timeout").inc()
            _worker_active.labels(queue=queue_name).dec()
        await _handle_task_error(task_id, error_msg, db_task_id, expert_name=expert_name)

    except Exception as e:
        # TODO: Convert f-string to %s formatting for performance
        logger.error(f"❌ [WORKER] Ошибка задачи {task_id}: {e}", exc_info=True)
        error_msg = str(e)
        error_type = type(e).__name__

        # [SINGULARITY 30.5] Stop Sidecar Heartbeat
        if hb_thread is not None:
            hb_thread.stopped = True

        if _PROMETHEUS_AVAILABLE:
            _worker_tasks_total.labels(queue=queue_name, status="failed").inc()
            _worker_active.labels(queue=queue_name).dec()

        # [SINGULARITY 30.0] Resume suspended tasks on error
        try:
            await _handle_task_error(
                task_id,
                f"{error_type}: {error_msg}",
                locals().get("db_task_id"),
                expert_name=expert_name,
            )
        except Exception as handle_err:
            logger.error("❌ [WORKER] _handle_task_error failed for %s: %s", task_id, handle_err)


async def _handle_task_error(
    external_task_id: str, error_msg: str, canonical_task_id: Optional[str], expert_name: str = None
):
    """
    Обработка ошибок задачи с retry-логикой.
    [SWISS-CLOCK] Унифицировано со smart_worker: transient errors → re-queue с exp backoff + jitter.
    Постоянные ошибки (attempt_count >= 3) → failed + [SINGULARITY 27.2] DNA Mutation.
    """
    import random as _random
    from datetime import datetime, timedelta, timezone

    _is_transient = any(
        m in (error_msg or "").lower()
        for m in (
            "timeout",
            "503",
            "circuit breaker",
            "maximum pending",
            "все источники недоступны",
            "connection",
            "unavailable",
        )
    )
    _err_lc = (error_msg or "").lower()
    _is_circuit_breaker = "circuit breaker" in _err_lc or "timed out" in _err_lc

    try:
        if canonical_task_id and _is_transient:
            pool = await get_db_pool()
            async with pool.acquire() as conn:
                meta_raw = await conn.fetchval(
                    "SELECT metadata FROM tasks WHERE id = $1", canonical_task_id
                )
                try:
                    meta = json.loads(meta_raw) if isinstance(meta_raw, str) else (meta_raw or {})
                except Exception:
                    meta = {}

                def _safe_meta_int(key: str, default: int = 0) -> int:
                    try:
                        val = meta.get(key, default)
                        if isinstance(val, bool):
                            return default
                        if isinstance(val, (int, float)):
                            return int(val)
                        sval = str(val).strip()
                        if sval.isdigit():
                            return int(sval)
                    except Exception:
                        pass
                    return default

                attempt_count = _safe_meta_int("attempt_count", 0) + 1
                circuit_breaker_count = (
                    _safe_meta_int("circuit_breaker_count", 0) + 1 if _is_circuit_breaker else 0
                )
                cb_max_retries = int(os.getenv("TASK_CIRCUIT_BREAKER_MAX_RETRIES", "2"))

                # [P1 LOOP-BREAKER] Повторяющиеся Circuit Breaker таймауты не должны
                # бесконечно ходить по pending/retry; переводим в manual triage.
                if _is_circuit_breaker and circuit_breaker_count >= cb_max_retries:
                    existing_result = await conn.fetchval(
                        "SELECT COALESCE(result, '') FROM tasks WHERE id = $1", canonical_task_id
                    )
                    existing_result_lc = str(existing_result or "").strip().lower()
                    task_source = str(meta.get("source", "")).strip().lower()
                    is_curator_task = task_source == "curator_autonomous"
                    has_meaningful_existing_result = bool(existing_result_lc) and not (
                        existing_result_lc.startswith("task timed out after")
                        or existing_result_lc.startswith("cancelled:")
                        or existing_result_lc.startswith("[auto_fallback]")
                    )
                    should_complete = is_curator_task or has_meaningful_existing_result
                    final_status = "completed" if should_complete else "cancelled"
                    fallback_reason = (
                        "curator_circuit_breaker_degraded_completed"
                        if should_complete
                        else "circuit_breaker_loop_exhausted"
                    )
                    await conn.execute(
                        """
                        UPDATE tasks
                        SET status = $4,
                            retry_after = NULL,
                            updated_at = NOW(),
                            result = $2,
                            metadata = COALESCE(metadata, '{}'::jsonb) || $3::jsonb
                        WHERE id = $1
                        """,
                        canonical_task_id,
                        error_msg,
                        json.dumps(
                            {
                                "last_attempt_failed": True,
                                "attempt_count": attempt_count,
                                "circuit_breaker_count": circuit_breaker_count,
                                "last_error": error_msg[:300],
                                "auto_fallback_reason": fallback_reason,
                                "manual_cancel_reason": (
                                    "policy_circuit_breaker_cap" if not should_complete else ""
                                ),
                                "failed_requires_intervention": not should_complete,
                                "circuit_breaker_recovered_with_existing_result": bool(
                                    has_meaningful_existing_result
                                ),
                                "task_contract_version": "smart_worker_v1",
                                "task_contract_output_schema": "free_text",
                                "diagnostic_path": "expert_worker_manual_triage",
                            }
                        ),
                        final_status,
                    )
                    await redis_manager.update_task_status(
                        external_task_id, final_status, result=error_msg
                    )
                    logger.error(
                        "🧯 [CIRCUIT-BREAKER LOOP] Task %s moved to %s/manual triage after %s consecutive CB timeouts",
                        external_task_id,
                        final_status,
                        circuit_breaker_count,
                    )
                    await redis_manager.release_task_lock(external_task_id)
                    try:
                        from services.blackboard_service import get_blackboard_service

                        bb = get_blackboard_service()
                        await bb.release_task(external_task_id, expert_name)
                    except Exception:
                        pass
                    return

                # [SINGULARITY 27.2] Increased max retries: 3 → 5 for transient LLM overload.
                # Netflix Hystrix principle: distinguishing transient (Ollama busy) from permanent failures.
                # Backoff: 120s, 240s, 480s, 600s, 600s (+jitter 0-60s each)
                _MAX_ATTEMPTS = int(os.getenv("TASK_MAX_ATTEMPTS", "5"))
                if attempt_count < _MAX_ATTEMPTS:
                    # Exponential backoff + jitter (AWS best practice)
                    # Wider jitter (0-60s) spreads thundering herd when Ollama recovers
                    base = 120  # seconds (CB recovery_timeout = 120s)
                    exp_delay = min(base * (2 ** max(attempt_count - 1, 0)), 600)
                    jitter = _random.randint(0, 60)
                    retry_delay = exp_delay + jitter
                    retry_after_dt = datetime.now(timezone.utc) + timedelta(seconds=retry_delay)
                    retry_after = retry_after_dt.isoformat()

                    await conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'pending',
                            updated_at = NOW(),
                            retry_after = $3::timestamptz,
                            metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb
                        WHERE id = $1
                        """,
                        canonical_task_id,
                        json.dumps(
                            {
                                "last_attempt_failed": True,
                                "attempt_count": attempt_count,
                                "circuit_breaker_count": circuit_breaker_count,
                                "last_error": error_msg[:300],
                                "next_retry_after": retry_after,
                                "llm_unavailable": True,
                            }
                        ),
                        retry_after_dt,
                    )
                    await redis_manager.update_task_status(external_task_id, "pending")
                    logger.warning(
                        f"⏳ [RETRY] Task {external_task_id} re-queued (attempt {attempt_count}/{_MAX_ATTEMPTS}, "
                        f"retry in {retry_delay}s): {error_msg[:80]}"
                    )
                    await redis_manager.release_task_lock(external_task_id)
                    # [SINGULARITY 31.2] Release task from expert's active set in Blackboard for retry
                    try:
                        from services.blackboard_service import get_blackboard_service

                        bb = get_blackboard_service()
                        await bb.release_task(external_task_id, expert_name)
                    except Exception:
                        pass
                    return  # не fail — будет повтор

        # Постоянная ошибка или исчерпаны попытки → fail
        await redis_manager.update_task_status(external_task_id, "failed", result=error_msg)
        if canonical_task_id:
            pool = await get_db_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'failed',
                        result = $2,
                        metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object('last_error', $3::text)
                    WHERE id = $1
                    """,
                    canonical_task_id,
                    error_msg,
                    error_msg[:200],
                )

                # [SINGULARITY 27.2] DNA Mutation Loop: Learning from 5% errors
                if expert_name:
                    try:
                        from codebase_mutation_engine import get_mutation_engine

                        mutation = get_mutation_engine()
                        await mutation._update_expert_dna_on_failure(expert_name, error_msg)
                        logger.info(
                            f"🧬 [DNA] Mutation triggered for {expert_name} after permanent failure."
                        )
                    except Exception as mut_err:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.debug(f"Failed to trigger DNA mutation: {mut_err}")
                    try:
                        try:
                            from memory.journal_manager import record_worker_outcome
                        except ImportError:
                            from app.memory.journal_manager import record_worker_outcome

                        await record_worker_outcome(
                            pool,
                            expert_name,
                            canonical_task_id or external_task_id,
                            summary=f"Task failed: {external_task_id}",
                            learnings=f"Error: {error_msg[:400]}",
                            importance=7,
                            execution_mode="failure",
                            metadata={"error": error_msg[:300]},
                        )
                    except Exception as j_err:
                        logger.debug(
                            "Journaling skipped for failure %s: %s",
                            external_task_id,
                            j_err,
                        )

        await redis_manager.release_task_lock(external_task_id)
        # [SINGULARITY 31.2] Release task from expert's active set in Blackboard
        try:
            from services.blackboard_service import get_blackboard_service

            bb = get_blackboard_service()
            await bb.release_task(external_task_id, expert_name)
        except Exception:
            pass
    except Exception as e:
        # TODO: Convert f-string to %s formatting for performance
        logger.error(f"⚠️ Не удалось сохранить ошибку в БД/Redis: {e}")


async def worker_loop():
    """Основной цикл воркера: слушает Redis Stream."""

    def _log_worker_exit(reason: str) -> None:
        logger.warning(
            "🛑 [WORKER] exit reason=%s expert=%s",
            reason,
            os.getenv("EXPERT_NAME", "?"),
        )

    atexit.register(lambda: _log_worker_exit("atexit"))

    def _on_signal(signum, _frame):
        _log_worker_exit(f"signal:{signum}")

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    client = await redis_manager.get_client()

    # [SINGULARITY 28.7] Identify this worker
    expert_name = os.getenv("EXPERT_NAME", f"Worker_{os.uname().nodename}")
    # TODO: Convert f-string to %s formatting for performance
    logger.info("🆔 [WORKER] I am identified as: %s", expert_name)

    # [SINGULARITY 31.3] Agent messaging for all worker paths
    try:
        from app.agent_messaging import listen, start_presence_broadcast

        # Add suffix to avoid identity collision with main agents (e.g. Виктория)
        _agent_id = f"{expert_name}-Worker"
        asyncio.create_task(listen(_agent_id))
        asyncio.create_task(start_presence_broadcast(_agent_id, [expert_name.lower()]))
        # TODO: Convert f-string to %s formatting for performance
        logger.info(f"🔗 [AGENT_MSG] Expert '{_agent_id}' subscribed")
    except Exception as e:
        # TODO: Convert f-string to %s formatting for performance
        logger.debug(f"[AGENT_MSG] Init: {e}")

    enforce_target_expert = os.getenv("BLACKBOARD_ENFORCE_TARGET_EXPERT", "true").lower() in (
        "true",
        "1",
        "yes",
    )
    verification_experts = {
        item.strip()
        for item in os.getenv("BLACKBOARD_VERIFICATION_EXPERTS", "Анна,Алексей").split(",")
        if item.strip()
    }
    rd_excluded_experts = {
        item.strip()
        for item in os.getenv("BLACKBOARD_RD_EXCLUDED_EXPERTS", "").split(",")
        if item.strip()
    }

    def _eligible_for_task(task_goal: dict) -> bool:
        metadata_local = task_goal.get("metadata", {}) or {}
        task_id_local = str(task_goal.get("task_id", ""))
        target_expert = metadata_local.get("target_expert")
        category = str(metadata_local.get("category", "")).lower()
        is_verification = bool(metadata_local.get("is_verification")) or task_id_local.startswith(
            "VERIFY_"
        )
        is_rd_task = (
            bool(metadata_local.get("is_rd"))
            or category.startswith("r&d")
            or task_id_local.startswith("RD_")
        )

        if enforce_target_expert and target_expert and target_expert != expert_name:
            return False
        if is_verification and verification_experts and expert_name not in verification_experts:
            return False
        if is_rd_task and rd_excluded_experts and expert_name in rd_excluded_experts:
            return False
        return True

    async def publish_runtime_presence():
        """Continuously refresh worker liveness heartbeat in Redis."""
        interval = max(10, RUNTIME_WORKER_HEARTBEAT_TTL_SEC // 3)
        while True:
            try:
                await _publish_worker_runtime_heartbeat(expert_name)
            except Exception as hb_err:
                # TODO: Convert f-string to %s formatting for performance
                logger.warning(f"⚠️ [RUNTIME-HEARTBEAT] Failed for {expert_name}: {hb_err}")
            await asyncio.sleep(interval)

    # [SINGULARITY 28.8] Autonomous Infrastructure: Self-Provisioning
    # If queue is too long, try to spawn a sibling worker
    async def monitor_queue_and_provision():
        """Monitor Redis stream and spawn new workers if needed."""
        try:
            while True:
                client = await redis_manager.get_client()
                # [FIX 28.9] Use pending count instead of total stream length
                groups_info = await client.xinfo_groups(f"stream:{STREAM_NAME}")
                pending_count = 0
                for group in groups_info:
                    if group["name"] == GROUP_NAME:
                        pending_count = group["pending"]

                if pending_count > 10:  # Threshold for spawning
                    logger.warning(
                        f"🚀 [PROVISIONING] High load detected ({pending_count} pending tasks). Spawning sibling..."
                    )
                    try:
                        # Simple docker-compose scale command (requires access to docker socket)
                        subprocess.Popen(
                            [
                                "docker-compose",
                                "up",
                                "-d",
                                "--scale",
                                f"expert-worker-heavy={pending_count // 5 + 1}",
                            ]
                        )
                    except Exception as e:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.error(f"❌ [PROVISIONING] Failed to scale: {e}")

                await asyncio.sleep(60)
        except Exception as e:
            # TODO: Convert f-string to %s formatting for performance
            logger.error(f"❌ [PROVISIONING] Monitor failed: {e}")

    asyncio.create_task(monitor_queue_and_provision())
    asyncio.create_task(publish_runtime_presence())

    # [SINGULARITY 28.7] Decentralized Task Pickup & Bidding
    bb_autonomy_concurrency = max(1, int(os.getenv("SMART_WORKER_MAX_CONCURRENT", "1")))
    bb_autonomy_semaphore = asyncio.Semaphore(bb_autonomy_concurrency)

    async def _run_autonomy_payload(payload: dict):
        async with bb_autonomy_semaphore:
            await process_task(payload)

    async def monitor_blackboard_tasks():
        """Фоновый демон для поиска и захвата задач с Blackboard."""
        # TODO: Convert f-string to %s formatting for performance
        logger.info("👀 [AUTONOMY] Blackboard monitor started for %s", expert_name)
        try:
            from resource_guard import get_resource_guard
            from services.blackboard_service import get_blackboard_service

            blackboard = get_blackboard_service()
            guard = get_resource_guard()

            while True:
                unclaimed = await blackboard.get_unclaimed_tasks()
                policy_client = await redis_manager.get_client()
                throttle_rd_bidding = await policy_client.get("system:throttle_rd_bidding")
                for task_goal in unclaimed:
                    task_id = task_goal["task_id"]
                    status = task_goal.get("status")
                    if not _eligible_for_task(task_goal):
                        continue
                    metadata_local = task_goal.get("metadata", {}) or {}
                    try:
                        pool_local = await get_db_pool()
                        async with pool_local.acquire() as conn_local:
                            canonical_task_id, _ = await _resolve_canonical_task_id(
                                conn_local, str(task_id), metadata_local
                            )
                            if canonical_task_id:
                                db_state = await conn_local.fetchrow(
                                    """
                                    SELECT status,
                                           COALESCE(metadata->>'processing_worker', '') AS processing_worker,
                                           (
                                               SELECT e.name
                                               FROM experts e
                                               WHERE e.id = tasks.assignee_expert_id
                                           ) AS assignee_name,
                                           updated_at,
                                           last_llm_call_at
                                    FROM tasks
                                    WHERE id = $1
                                    """,
                                    canonical_task_id,
                                )
                                if db_state:
                                    db_status = str(db_state["status"] or "")
                                    assignee_name = str(db_state["assignee_name"] or "").strip()
                                    if assignee_name and assignee_name != expert_name:
                                        logger.debug(
                                            "⏭️ [AUTONOMY] Skip blackboard claim for %s: DB assignee is %s",
                                            task_id,
                                            assignee_name,
                                        )
                                        continue
                                    if db_status in ("completed", "failed", "cancelled"):
                                        try:
                                            await policy_client.hdel(
                                                "blackboard:goals", str(task_id)
                                            )
                                        except Exception:
                                            pass
                                        continue
                                    if db_status == "in_progress":
                                        owner = (db_state["processing_worker"] or "").strip()
                                        progress_ts = (
                                            db_state["last_llm_call_at"] or db_state["updated_at"]
                                        )
                                        reclaim_after_sec = max(
                                            120,
                                            int(
                                                os.getenv(
                                                    "WORKER_STALE_INPROGRESS_RECLAIM_SEC", "300"
                                                )
                                            ),
                                        )
                                        age_sec = (
                                            (
                                                datetime.now(timezone.utc) - progress_ts
                                            ).total_seconds()
                                            if progress_ts is not None
                                            else 0
                                        )
                                        if (
                                            owner
                                            and owner != expert_name
                                            and age_sec < reclaim_after_sec
                                        ):
                                            logger.debug(
                                                "⏭️ [AUTONOMY] Skip blackboard claim for %s: owned by %s (age %.0fs)",
                                                task_id,
                                                owner,
                                                age_sec,
                                            )
                                            continue
                    except Exception as db_guard_err:
                        logger.debug(
                            "Autonomy DB ownership guard skipped for %s: %s",
                            task_id,
                            db_guard_err,
                        )
                    is_rd_task = bool(metadata_local.get("is_rd")) or str(task_id).startswith("RD_")
                    if throttle_rd_bidding and is_rd_task:
                        logger.info(
                            f"🛡️ [SLA] RD bidding throttled, skipping task {task_id} for {expert_name}"
                        )
                        continue

                    # Phase 1: Bidding
                    if status == "bidding_open":
                        health_score = await guard.get_health_score()
                        expertise_score = 0.5
                        if any(
                            kw in task_goal["goal"].lower() for kw in ["security", "audit", "fix"]
                        ):
                            if expert_name in ("Владимир", "Даниил"):
                                expertise_score = 0.9

                        bid_score = (expertise_score * 0.6) + (health_score * 0.4)
                        await blackboard.post_bid(task_id, expert_name, bid_score)
                        await asyncio.sleep(3)
                        winner = await blackboard.resolve_auction(task_id)
                        if winner == expert_name:
                            # TODO: Convert f-string to %s formatting for performance
                            logger.info("🏆 [AUCTION] %s WON task %s", expert_name, task_id)
                            payload = {
                                "task_id": task_id,
                                "expert_name": expert_name,
                                "description": task_goal["goal"],
                                "metadata": {
                                    **task_goal["metadata"],
                                    "source": "blackboard_auction",
                                },
                            }
                            asyncio.create_task(_run_autonomy_payload(payload))

                    # Phase 2: Legacy Claim
                    elif status == "unclaimed":
                        if await blackboard.claim_task(task_id, expert_name):
                            logger.error(
                                f"🤝 [AUTONOMY] {expert_name} self-assigned task {task_id} from Blackboard"
                            )
                            payload = {
                                "task_id": task_goal["task_id"],
                                "expert_name": expert_name,
                                "description": task_goal["goal"],
                                "metadata": {
                                    **task_goal["metadata"],
                                    "source": "blackboard_autonomy",
                                },
                            }
                            asyncio.create_task(_run_autonomy_payload(payload))

                await asyncio.sleep(10)
        except Exception as e:
            # TODO: Convert f-string to %s formatting for performance
            logger.error(f"❌ [AUTONOMY] Blackboard monitor failed: {e}")

    # [SINGULARITY 30.4] Resurrection Logic: Recover tasks assigned to this expert on startup
    async def recover_my_tasks():
        """Периодический поиск и возобновление задач, закрепленных за этим экспертом."""
        recovery_interval = max(30, int(os.getenv("WORKER_RECOVERY_INTERVAL_SEC", "90")))
        stale_progress_minutes = max(
            5, int(os.getenv("WORKER_RECOVERY_STALE_PROGRESS_MINUTES", "12"))
        )
        stale_claim_minutes = max(10, int(os.getenv("WORKER_RECOVERY_STALE_CLAIM_MINUTES", "20")))
        first_pass = True
        while True:
            try:
                # Wait a bit for EventBus/Redis Bridge to stabilize on first pass
                if first_pass:
                    await asyncio.sleep(5)
                    first_pass = False

                client = await redis_manager.get_client()
                goals_key = "blackboard:goals"
                all_goals = await client.hgetall(goals_key)
                pool = await get_db_pool()

                recovered_count = 0
                # Keep one warm acquire for pool readiness, but do per-step fresh acquires
                # below to avoid accidental reuse of a released proxy across long recovery loops.
                async with pool.acquire() as _unused_conn:
                    for tid_bytes, raw in all_goals.items():
                        tid = tid_bytes.decode() if isinstance(tid_bytes, bytes) else tid_bytes
                        data = json.loads(raw)

                        if data.get("status") == "claimed" and data.get("assignee") == expert_name:
                            metadata_local = data.get("metadata", {}) or {}
                            async with pool.acquire() as resolve_conn:
                                db_task_id, _ = await _resolve_canonical_task_id(
                                    resolve_conn, tid, metadata_local
                                )
                            if not db_task_id:
                                claimed_at = data.get("claimed_at")
                                if claimed_at:
                                    try:
                                        claimed_dt = datetime.fromisoformat(
                                            str(claimed_at).replace("Z", "+00:00")
                                        )
                                        age_seconds = (
                                            datetime.now(timezone.utc) - claimed_dt
                                        ).total_seconds()
                                        if age_seconds > stale_claim_minutes * 60:
                                            data["status"] = "bidding_open"
                                            data["assignee"] = None
                                            data["reclaimed_at"] = datetime.now(
                                                timezone.utc
                                            ).isoformat()
                                            data["recovery_skip_reason"] = (
                                                "stale_claim_unresolved_canonical"
                                            )
                                            await client.hset(goals_key, tid, json.dumps(data))
                                            await client.delete(f"blackboard:heartbeat:{tid}")
                                            logger.warning(
                                                "♻️ [RESURRECTION] Reopened stale claimed goal %s (unresolved canonical id, age %.0fs)",
                                                tid,
                                                age_seconds,
                                            )
                                            continue
                                    except Exception:
                                        pass
                                # Do not resurrect unresolved non-canonical task ids.
                                # Blind resume here creates infinite reclaim/redispatch loops.
                                data["recovery_skip_reason"] = "unresolved_canonical_id"
                                await client.hset(goals_key, tid, json.dumps(data))
                                logger.warning(
                                    "⏭️ [RESURRECTION] Skip unresolved goal %s for %s (no canonical task id)",
                                    tid,
                                    expert_name,
                                )
                                continue
                            if db_task_id:
                                async with pool.acquire() as state_conn:
                                    state = await state_conn.fetchrow(
                                        "SELECT status, updated_at, last_llm_call_at FROM tasks WHERE id = $1",
                                        db_task_id,
                                    )
                                if not state:
                                    # Ghost Redis goal: task row gone → infinite resume storm.
                                    await client.hdel(goals_key, tid)
                                    await client.delete(f"blackboard:heartbeat:{tid}")
                                    try:
                                        await client.srem(
                                            f"blackboard:active_tasks:{expert_name}", tid
                                        )
                                    except Exception:
                                        pass
                                    logger.warning(
                                        "🧹 [RESURRECTION] Removed ghost goal %s for %s (missing in DB)",
                                        tid,
                                        expert_name,
                                    )
                                    continue
                                task_status = state["status"]
                                if task_status in ("completed", "failed", "cancelled"):
                                    await client.hdel(goals_key, tid)
                                    await client.delete(f"blackboard:heartbeat:{tid}")
                                    try:
                                        await client.srem(
                                            f"blackboard:active_tasks:{expert_name}", tid
                                        )
                                    except Exception:
                                        pass
                                    logger.info(
                                        "🧹 [RESURRECTION] Removed terminal task goal %s (%s) for %s",
                                        tid,
                                        task_status,
                                        expert_name,
                                    )
                                    continue
                                progress_ts = state["last_llm_call_at"] or state["updated_at"]
                                if task_status == "in_progress" and progress_ts is not None:
                                    age_seconds = (
                                        datetime.now(timezone.utc) - progress_ts
                                    ).total_seconds()
                                    if age_seconds > stale_progress_minutes * 60:
                                        async with pool.acquire() as update_conn:
                                            await update_conn.execute(
                                                """
                                                UPDATE tasks
                                                SET status = 'pending',
                                                    assignee_expert_id = NULL,
                                                    updated_at = NOW(),
                                                    metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb
                                                WHERE id = $1
                                                  AND status = 'in_progress'
                                                """,
                                                db_task_id,
                                                json.dumps(
                                                    {
                                                        "worker_recovery_requeue": True,
                                                        "worker_recovery_requeue_reason": "stale_no_progress",
                                                        "worker_recovery_requeue_at": datetime.now(
                                                            timezone.utc
                                                        ).isoformat(),
                                                        "worker_recovery_expert": expert_name,
                                                    }
                                                ),
                                            )
                                        data["status"] = "bidding_open"
                                        data["assignee"] = None
                                        data["reclaimed_at"] = datetime.now(
                                            timezone.utc
                                        ).isoformat()
                                        data["recovery_skip_reason"] = "stale_no_progress"
                                        await client.hset(goals_key, tid, json.dumps(data))
                                        await client.delete(f"blackboard:heartbeat:{tid}")
                                        logger.warning(
                                            "♻️ [RESURRECTION] Requeued stale task %s after %.0fs without progress",
                                            tid,
                                            age_seconds,
                                        )
                                        continue
                                    # Task is actively progressing inside SLA window.
                                    # Do not re-spawn processing from recovery loop.
                                    continue

                            recovery_probe = {
                                "task_id": tid,
                                "metadata": metadata_local,
                            }
                            if not _eligible_for_task(recovery_probe):
                                data["status"] = "bidding_open"
                                data["assignee"] = None
                                data["reclaimed_at"] = datetime.now(timezone.utc).isoformat()
                                data["recovery_skip_reason"] = "policy_mismatch"
                                await client.hset(goals_key, tid, json.dumps(data))
                                await client.delete(f"blackboard:heartbeat:{tid}")
                                logger.warning(
                                    f"🧭 [RESURRECTION] Reopened task {tid} due to routing policy mismatch for {expert_name}"
                                )
                                continue

                            # TODO: Convert f-string to %s formatting for performance
                            logger.info("🔄 [RESURRECTION] Found my task %s. Resuming...", tid)
                            payload = {
                                "task_id": tid,
                                "expert_name": expert_name,
                                "description": data["goal"],
                                "metadata": {**metadata_local, "source": "blackboard_resurrection"},
                            }
                            asyncio.create_task(_run_autonomy_payload(payload))
                            recovered_count += 1

                if recovered_count > 0:
                    logger.info(
                        "✅ [RESURRECTION] Successfully resumed %s tasks for %s",
                        recovered_count,
                        expert_name,
                    )
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.error(f"❌ [RESURRECTION] Recovery failed: {e}")

            await asyncio.sleep(recovery_interval)

    # Start the monitor and recovery
    asyncio.create_task(monitor_blackboard_tasks())
    asyncio.create_task(recover_my_tasks())

    # Создаем группу потребителей, если её нет
    try:
        await client.xgroup_create(f"stream:{STREAM_NAME}", GROUP_NAME, mkstream=True)
    except Exception:
        pass  # Группа уже существует

    # Запускаем систему самообучения корпорации (Singularity 14.0)
    try:
        from corporation_self_learning import get_corporation_learner

        learner = get_corporation_learner()
        # Запускаем в фоне (интервал 6 часов)
        asyncio.create_task(learner.start_continuous_learning(interval_hours=6))
        logger.info("🧠 [SINGULARITY 10.0] Collective Learning system started")
    except Exception as e:
        # TODO: Convert f-string to %s formatting for performance
        logger.warning(f"⚠️ [SINGULARITY 10.0] Could not start collective learning: {e}")

    logger.info(
        "🚀 [WORKER] Воркер запущен. expert=%s dedicated_stream=%s shared_fallback=%s",
        _expert_name_env or "(any)",
        STREAM_NAME,
        SHARED_EXPERT_STREAM,
    )

    # [SINGULARITY 24.3] Живой Чат: Инициализация EventBus и Redis Bridge
    try:
        # [SINGULARITY 24.3] Fix: Universal import for EventBus
        try:
            from app.event_bus import get_event_bus
        except ImportError:
            from event_bus import get_event_bus

        from event_bus_redis_bridge import start_redis_bridge

        bus = get_event_bus()
        await bus.start()
        await start_redis_bridge(bus)
        logger.info("🌉 [WORKER] EventBus Redis Bridge запущен для Живого Чата")
    except Exception as e:
        # TODO: Convert f-string to %s formatting for performance
        logger.warning(f"⚠️ [WORKER] Не удалось запустить EventBus Bridge: {e}")

    # [FULL FIX 2026-04-08] Get DB pool once for the worker lifetime
    db_pool = await get_db_pool()
    supported_contract_versions = {
        item.strip()
        for item in os.getenv("WORKER_SUPPORTED_CONTRACT_VERSIONS", "1").split(",")
        if item.strip()
    }

    def _normalize_contract(payload: dict) -> Optional[dict]:
        """Validate task contract envelope and return normalized contract."""
        contract = payload.get("contract") or {}
        payload_meta = payload.get("metadata") or {}
        if not isinstance(payload_meta, dict):
            payload_meta = {}
        contract_enforce = bool(payload_meta.get("contract_enforce", True))
        if not isinstance(contract, dict):
            logger.warning("⚠️ [CONTRACT] Invalid contract type for task=%s", payload.get("task_id"))
            return None
        version = str(contract.get("version") or "1")
        if version not in supported_contract_versions:
            if contract_enforce:
                logger.warning(
                    "⚠️ [CONTRACT] Unsupported contract version=%s for task=%s",
                    version,
                    payload.get("task_id"),
                )
                return None
            logger.warning(
                "⚠️ [CONTRACT] Shadow mode pass-through for unsupported version=%s task=%s",
                version,
                payload.get("task_id"),
            )
        normalized = {
            "version": version,
            "intent": contract.get("intent") or "execute_assigned_task",
            "output_schema": contract.get("output_schema") or "expert_response_v1",
            "risk_level": contract.get("risk_level") or "medium",
            "freshness_sla_sec": 900,
            "audit_required": bool(contract.get("audit_required", False)),
            "enforce": contract_enforce,
        }
        try:
            normalized["freshness_sla_sec"] = int(contract.get("freshness_sla_sec") or 900)
        except Exception:
            pass
        return normalized

    # [FULL FIX 2026-04-08 / Sergey] Cleanup stale event_bus_stream consumer groups on startup.
    # Each restart/reconnect creates a new group. After months they accumulate (248+).
    # Safe cleanup: groups with 0 pending and 0 consumers are orphaned.
    try:
        eb_groups = await client.xinfo_groups("event_bus_stream")
        stale_eb_groups = [
            g["name"] for g in eb_groups if g.get("pending", 0) == 0 and g.get("consumers", 0) == 0
        ]
        if stale_eb_groups:
            for gname in stale_eb_groups:
                try:
                    await client.xgroup_destroy("event_bus_stream", gname)
                except Exception:
                    pass
            logger.info(
                f"🧹 [WORKER] Cleaned up {len(stale_eb_groups)} stale event_bus_stream groups"
            )
    except Exception as e:
        # TODO: Convert f-string to %s formatting for performance
        logger.warning(f"⚠️ [WORKER] event_bus_stream cleanup skipped: {e}")

    # Safe periodic cleanup of stale consumers for current stream/group.
    cleanup_enabled = os.getenv("WORKER_CLEANUP_STALE_CONSUMERS", "true").lower() in (
        "true",
        "1",
        "yes",
    )
    cleanup_interval_sec = max(
        30, int(os.getenv("WORKER_CLEANUP_STALE_CONSUMERS_INTERVAL_SEC", "300"))
    )
    cleanup_idle_ms = max(
        60000, int(os.getenv("WORKER_CLEANUP_STALE_CONSUMERS_IDLE_MS", "3600000"))
    )
    cleanup_limit = max(1, int(os.getenv("WORKER_CLEANUP_STALE_CONSUMERS_LIMIT", "50")))
    last_cleanup_ts = 0.0

    async def _cleanup_stale_stream_consumers() -> int:
        if not cleanup_enabled:
            return 0
        removed = 0
        stream_key = f"stream:{STREAM_NAME}"
        try:
            consumers = await client.xinfo_consumers(stream_key, GROUP_NAME)
        except Exception as e:
            logger.debug("consumer cleanup skipped for %s: %s", stream_key, e)
            return 0

        for c in consumers or []:
            name = c.get("name")
            if isinstance(name, bytes):
                name = name.decode("utf-8", errors="ignore")
            if not name or str(name) == CONSUMER_NAME:
                continue
            pending = int(c.get("pending") or 0)
            idle = int(c.get("idle") or 0)
            if pending == 0 and idle >= cleanup_idle_ms:
                try:
                    await client.xgroup_delconsumer(stream_key, GROUP_NAME, str(name))
                    removed += 1
                    if removed >= cleanup_limit:
                        break
                except Exception as e:
                    logger.debug(
                        "failed delconsumer stream=%s group=%s consumer=%s: %s",
                        stream_key,
                        GROUP_NAME,
                        name,
                        e,
                    )
        if removed > 0:
            logger.info(
                "🧹 [WORKER] stale consumers removed=%s stream=%s group=%s idle_ms>=%s",
                removed,
                stream_key,
                GROUP_NAME,
                cleanup_idle_ms,
            )
        return removed

    # Startup hygiene pass (safe: pending==0 only).
    await _cleanup_stale_stream_consumers()
    _inflight_msg_ids: set[str] = set()

    while True:
        try:
            now_ts = time.time()
            if now_ts - last_cleanup_ts >= cleanup_interval_sec:
                await _cleanup_stale_stream_consumers()
                last_cleanup_ts = now_ts
            # [v150.81] Classify PEL: zombie / reclaim dead-consumer / keep live+inflight.
            # Do not STALE-DROP ids we just claimed — that made XAUTOCLAIM a no-op.

            pending_info = await client.xpending(f"stream:{STREAM_NAME}", GROUP_NAME)
            if pending_info["pending"] > 0:
                p_range = await client.xpending_range(
                    f"stream:{STREAM_NAME}", GROUP_NAME, "-", "+", 10
                )
                if p_range:
                    try:
                        raw_hb = await client.hgetall(RUNTIME_WORKER_HEARTBEAT_KEY)
                    except Exception:
                        raw_hb = {}
                    classified = classify_pending(
                        p_range,
                        live_consumers=live_consumers_from_hash(raw_hb, now=time.time()),
                        inflight_ids=_inflight_msg_ids,
                        min_idle_ms=300000,
                    )
                    # Phase 1: Zombies → DLQ + PostgreSQL sync
                    zombie_candidates = [
                        pending_id(p) for p in classified["zombies"] if pending_id(p)
                    ]
                    if zombie_candidates:
                        zombie_msg_ids = []
                        zombie_task_ids = []
                        for zmid in zombie_candidates:
                            try:
                                raw = await client.xrange(f"stream:{STREAM_NAME}", zmid, zmid)
                                if raw:
                                    _, zdata = raw[0]
                                    raw_payload = zdata.get("payload") or zdata.get(b"payload")
                                    if raw_payload:
                                        zpayload = (
                                            json.loads(raw_payload)
                                            if isinstance(raw_payload, (str, bytes))
                                            else raw_payload
                                        )
                                        task_id = zpayload.get("task_id")
                                        if task_id:
                                            # Guardrail: never DLQ-kill a task that still has a live
                                            # blackboard heartbeat ownership; this is an active run.
                                            hb_key = f"blackboard:heartbeat:{task_id}"
                                            if await client.exists(hb_key):
                                                logger.info(
                                                    "🛟 [DLQ-GUARD] Skip zombie kill for active heartbeat task_id=%s msg_id=%s",
                                                    task_id,
                                                    zmid,
                                                )
                                                continue
                                            zombie_task_ids.append(task_id)
                                        zombie_msg_ids.append(zmid)
                                    else:
                                        zombie_msg_ids.append(zmid)
                                else:
                                    zombie_msg_ids.append(zmid)
                            except Exception as ze:
                                logger.warning(
                                    f"⚠️ [DLQ] Could not read zombie payload {zmid}: {ze}"
                                )
                                # Fail-safe: keep original DLQ behavior if payload lookup fails.
                                zombie_msg_ids.append(zmid)
                        if zombie_msg_ids:
                            logger.warning(
                                f"💀 [DLQ] Killing {len(zombie_msg_ids)} zombie messages, task_ids={zombie_task_ids}"
                            )
                            await client.xack(f"stream:{STREAM_NAME}", GROUP_NAME, *zombie_msg_ids)
                        if zombie_task_ids:
                            zombie_uuid_ids = [
                                parsed
                                for parsed in (_as_uuid_str(zid) for zid in zombie_task_ids)
                                if parsed
                            ]
                            if not zombie_uuid_ids:
                                logger.warning(
                                    "💀 [DLQ] No canonical UUID task_ids in zombie batch; skipping SQL status update."
                                )
                                # НЕ continue — нужно чтобы Phase 3a/3b/3c выполнились
                            if zombie_uuid_ids:
                                async with db_pool.acquire() as conn:
                                    updated = await conn.execute(
                                        """UPDATE tasks
                                           SET status = 'failed', updated_at = NOW(),
                                               metadata = jsonb_set(
                                                   COALESCE(metadata::jsonb, '{}'::jsonb),
                                                   '{dlq_reason}',
                                                   '"zombie_redis_exceeded_delivery_limit"'
                                               )
                                           WHERE id = ANY($1::uuid[])
                                             AND status IN ('pending', 'in_progress')""",
                                        zombie_uuid_ids,
                                    )
                                logger.warning(
                                    f"💀 [DLQ] PostgreSQL updated: {updated} zombie tasks → failed"
                                )

                    # Phase 2: Xclaim dead-consumer idle (not live heartbeat, not inflight)
                    claimable = [pending_id(p) for p in classified["reclaim"] if pending_id(p)]
                    if claimable:
                        logger.info(
                            f"🛠️ [WORKER] Claiming {len(claimable)} stale tasks for {CONSUMER_NAME}"
                        )
                        await client.xclaim(
                            f"stream:{STREAM_NAME}", GROUP_NAME, CONSUMER_NAME, 300000, claimable
                        )

            # Phase 3a: Read OUR pending messages (id="0" — includes just-xclaimed ones)
            pending_mine = await client.xreadgroup(
                GROUP_NAME, CONSUMER_NAME, {f"stream:{STREAM_NAME}": "0"}, count=5
            )

            # Phase 3b: heartbeat-aware reclaim is Phase 2 xclaim of classified["reclaim"].
            # Blind XAUTOCLAIM here would steal live 2700s tasks after delayed ACK.
            stale_messages = []

            # Phase 3c: New messages (blocking 5s)
            messages = await client.xreadgroup(
                GROUP_NAME, CONSUMER_NAME, {f"stream:{STREAM_NAME}": ">"}, count=1, block=5000
            )

            # [v150.81] Do not ACK-drop idle PEL. Dead consumers go through reclaim.
            # Skip in-flight so xreadgroup("0") does not double-run a long task.
            if pending_mine:
                pending_mine = [
                    (
                        s,
                        [
                            m
                            for m in ms
                            if (
                                m[0].decode("utf-8", errors="replace")
                                if isinstance(m[0], bytes)
                                else str(m[0])
                            )
                            not in _inflight_msg_ids
                        ],
                    )
                    for s, ms in pending_mine
                ]
                pending_mine = [(s, ms) for s, ms in pending_mine if ms]
                if not pending_mine:
                    pending_mine = None

            all_messages = []
            if stale_messages:
                all_messages.append((f"stream:{STREAM_NAME}", stale_messages))
            if messages:
                all_messages.extend(messages)
            if pending_mine:
                all_messages.extend(pending_mine)

            if not all_messages:
                continue

            for stream, msgs in all_messages:
                for msg_id, data in msgs:
                    try:
                        # Belt-and-suspenders: drop any zombie that slipped through Phase 1
                        info = await client.xpending_range(
                            f"stream:{STREAM_NAME}", GROUP_NAME, msg_id, msg_id, 1
                        )
                        if info and info[0]["times_delivered"] > 10:
                            logger.error(
                                f"💀 [DLQ] Message {msg_id} slipped through Phase 1. Dropping."
                            )
                            await client.xack(f"stream:{STREAM_NAME}", GROUP_NAME, msg_id)
                            continue

                        raw_payload = data.get(b"payload") or data.get("payload")
                        if isinstance(raw_payload, (str, bytes)):
                            payload = json.loads(raw_payload)
                        else:
                            payload = {
                                k.decode() if isinstance(k, bytes) else k: v.decode()
                                if isinstance(v, bytes)
                                else v
                                for k, v in data.items()
                            }
                        payload["queue_name"] = STREAM_NAME
                        normalized_contract = _normalize_contract(payload)
                        if not normalized_contract:
                            await client.xack(f"stream:{STREAM_NAME}", GROUP_NAME, msg_id)
                            continue
                        payload["contract"] = normalized_contract
                        payload_expert = payload.get("expert_name")
                        _expert_pool = os.getenv("EXPERT_POOL_MODE", "false").lower() in (
                            "true",
                            "1",
                            "yes",
                        )
                        if payload_expert and payload_expert != expert_name:
                            if _expert_pool:
                                run_expert, slot_expert, _action = resolve_adopt_identity(
                                    expert_name, payload_expert, True
                                )
                                logger.info(
                                    "🔄 [POOL] Adopting expert '%s' (slot '%s') for task %s restore_worker=%s",
                                    run_expert,
                                    slot_expert,
                                    payload.get("task_id"),
                                    slot_expert,
                                )
                                payload["expert_name"] = run_expert
                                payload["_slot_expert_name"] = slot_expert
                                if not isolation_enabled():
                                    expert_name = payload_expert
                            else:
                                logger.info(
                                    "⏭️ [WORKER] Skip чужого payload: payload=%s worker=%s task=%s",
                                    payload_expert,
                                    expert_name,
                                    payload.get("task_id"),
                                )

                        if payload_expert and payload_expert != expert_name and not _expert_pool:
                            # Do not drop foreign deliveries: requeue so the correct expert can consume.
                            metadata = payload.get("metadata") or {}
                            if not isinstance(metadata, dict):
                                metadata = {}
                            mismatch_hops = int(metadata.get("expert_mismatch_hops", 0))
                            if mismatch_hops >= 3:
                                task_id = str(payload.get("task_id") or "")
                                logger.error(
                                    "🛑 [MISMATCH-RECOVERY] Stop republish loop after mismatch hops: task=%s payload=%s worker=%s hops=%s",
                                    task_id,
                                    payload_expert,
                                    expert_name,
                                    mismatch_hops,
                                )
                                try:
                                    if task_id:
                                        pool = await get_db_pool()
                                        async with pool.acquire() as conn:
                                            db_task_id, _ = await _resolve_canonical_task_id(
                                                conn, task_id, metadata
                                            )
                                            if db_task_id:
                                                expected_expert_id = None
                                                try:
                                                    expected_expert_id = await conn.fetchval(
                                                        "SELECT id FROM experts WHERE name = $1 LIMIT 1",
                                                        str(payload_expert),
                                                    )
                                                except Exception as resolve_err:
                                                    logger.debug(
                                                        "⚠️ [MISMATCH-RECOVERY] Failed to resolve expected expert '%s': %s",
                                                        payload_expert,
                                                        resolve_err,
                                                    )

                                                mismatch_meta = {
                                                    "payload_mismatch_requeued": True,
                                                    "payload_mismatch_requeued_at": datetime.now(
                                                        timezone.utc
                                                    ).isoformat(),
                                                    "payload_mismatch_worker": expert_name,
                                                    "payload_expected_expert": payload_expert,
                                                    "expert_mismatch_hops": 0,
                                                    "payload_mismatch_exhausted": True,
                                                }
                                                retry_after = datetime.now(
                                                    timezone.utc
                                                ) + timedelta(minutes=2)
                                                mismatch_meta["next_retry_after"] = (
                                                    retry_after.isoformat()
                                                )
                                                if payload_expert:
                                                    mismatch_meta["target_expert"] = str(
                                                        payload_expert
                                                    )

                                                recovery_meta = json.dumps(
                                                    mismatch_meta, ensure_ascii=False
                                                )
                                                if expected_expert_id:
                                                    await conn.execute(
                                                        """
                                                        UPDATE tasks
                                                        SET status = 'pending',
                                                            assignee_expert_id = $2,
                                                            retry_after = $3,
                                                            updated_at = NOW(),
                                                            metadata = (
                                                                COALESCE(metadata, '{}'::jsonb)
                                                                - 'dispatched_to_stream_at'
                                                            ) || $4::jsonb
                                                        WHERE id = $1
                                                          AND status IN ('pending', 'in_progress')
                                                        """,
                                                        db_task_id,
                                                        expected_expert_id,
                                                        retry_after,
                                                        recovery_meta,
                                                    )
                                                else:
                                                    await conn.execute(
                                                        """
                                                        UPDATE tasks
                                                        SET status = 'pending',
                                                            assignee_expert_id = NULL,
                                                            retry_after = $2,
                                                            updated_at = NOW(),
                                                            metadata = (
                                                                COALESCE(metadata, '{}'::jsonb)
                                                                - 'dispatched_to_stream_at'
                                                            ) || $3::jsonb
                                                        WHERE id = $1
                                                          AND status IN ('pending', 'in_progress')
                                                        """,
                                                        db_task_id,
                                                        retry_after,
                                                        recovery_meta,
                                                    )
                                                logger.info(
                                                    "🧭 [MISMATCH-RECOVERY] Task %s parked for orchestrator redispatch (retry_after=%s expected=%s)",
                                                    db_task_id,
                                                    mismatch_meta["next_retry_after"],
                                                    payload_expert,
                                                )
                                except Exception as requeue_err:
                                    logger.warning(
                                        "⚠️ [MISMATCH-RECOVERY] Failed to park task %s: %s",
                                        task_id,
                                        requeue_err,
                                    )
                                await client.xack(f"stream:{STREAM_NAME}", GROUP_NAME, msg_id)
                                continue

                            metadata["expert_mismatch_hops"] = mismatch_hops + 1
                            metadata["last_mismatch_worker"] = expert_name
                            metadata["last_mismatch_at"] = datetime.now(timezone.utc).isoformat()
                            payload["metadata"] = metadata

                            try:
                                from app.expert_stream_routing import publish_expert_payload
                            except ImportError:
                                from expert_stream_routing import publish_expert_payload

                            await publish_expert_payload(client, payload_expert, payload)
                            await client.xack(f"stream:{STREAM_NAME}", GROUP_NAME, msg_id)
                            continue

                        # [CONCURRENCY] Background process_task (up to 2700s).
                        # ACK after result so XAUTOCLAIM can reclaim a dead worker's PEL.
                        # In-flight set stops xreadgroup("0") from double-running.
                        _mid = (
                            msg_id.decode("utf-8", errors="replace")
                            if isinstance(msg_id, bytes)
                            else str(msg_id)
                        )
                        if _mid in _inflight_msg_ids:
                            continue
                        _inflight_msg_ids.add(_mid)

                        async def _run_task(_p=payload, _id=msg_id, _mid=_mid):
                            # skip_in_progress: leave PEL (default). Legacy always-ACK via env.
                            _outcome = None
                            try:
                                _outcome = await process_task(_p)
                            except asyncio.CancelledError:
                                logger.warning(
                                    "⚠️ [WORKER] task cancelled (timeout leak) id=%s — not failing worker",
                                    _id,
                                )
                                return
                            except Exception as e:
                                logger.error(f"❌ [WORKER] Ошибка обработки сообщения {_id}: {e}")
                                _task_id = _p.get("task_id") if isinstance(_p, dict) else None
                                if _task_id:
                                    try:
                                        async with db_pool.acquire() as conn:
                                            _db_id, _ = await _resolve_canonical_task_id(
                                                conn,
                                                _task_id,
                                                _p.get("metadata") or {},
                                            )
                                            if _db_id:
                                                await conn.execute(
                                                    """UPDATE tasks
                                                       SET status = 'failed',
                                                           updated_at = NOW(),
                                                           metadata = COALESCE(metadata, '{}'::jsonb) ||
                                                               jsonb_build_object('worker_error', $2::text)
                                                       WHERE id = $1
                                                         AND status IN ('pending', 'in_progress')""",
                                                    _db_id,
                                                    str(e),
                                                )
                                    except Exception as _db_err:
                                        logger.warning(
                                            f"⚠️ [WORKER] Failed to mark task failed {_id}: {_db_err}"
                                        )
                            finally:
                                _inflight_msg_ids.discard(_mid)
                                _ack_inprogress_skip = os.getenv(
                                    "WORKER_ACK_ON_INPROGRESS_SKIP", "false"
                                ).lower() in ("true", "1", "yes")
                                if should_xack_after_process(
                                    _outcome,
                                    ack_inprogress_skip=_ack_inprogress_skip,
                                ):
                                    try:
                                        await client.xack(f"stream:{STREAM_NAME}", GROUP_NAME, _id)
                                    except Exception as _xack_err:
                                        logger.warning(
                                            f"⚠️ [WORKER] Failed to xack {_id}: {_xack_err}"
                                        )
                                else:
                                    logger.info(
                                        "⏭️ [PEL-KEEP] skip_in_progress — leave %s in PEL for reclaim",
                                        _id,
                                    )

                        asyncio.create_task(_run_task())
                    except Exception as e:
                        # TODO: Convert f-string to %s formatting for performance
                        logger.error(f"❌ [WORKER] Ошибка обработки сообщения {msg_id}: {e}")
                        try:
                            await client.xack(f"stream:{STREAM_NAME}", GROUP_NAME, msg_id)
                        except Exception as xack_err:
                            # TODO: Convert f-string to %s formatting for performance
                            logger.warning(f"⚠️ [WORKER] Failed to xack on msg {msg_id}: {xack_err}")

        except asyncio.CancelledError:
            logger.warning(
                "⚠️ [WORKER] CancelledError in loop (timeout leak) — continue, expert=%s",
                os.getenv("EXPERT_NAME", "?"),
            )
            await asyncio.sleep(1)
        except Exception as e:
            # TODO: Convert f-string to %s formatting for performance
            logger.error(f"⚠️ [WORKER] Ошибка в цикле: {e}")
            await asyncio.sleep(5)


async def metrics_handler(request):
    try:
        from prometheus_client import REGISTRY, generate_latest

        metrics = generate_latest(REGISTRY)
        return web.Response(body=metrics, content_type="text/plain")
    except ImportError:
        return web.Response(
            text="# prometheus_client not installed\n",
            content_type="text/plain",
            status=503,
        )
    except Exception as e:
        return web.Response(
            text=f"# metrics error: {type(e).__name__}\n",
            content_type="text/plain",
            status=500,
        )


async def health_handler(request):
    return web.json_response({"status": "healthy", "worker": "expert"})


def start_metrics_server(port=8001):
    app = web.Application()
    app.router.add_get("/metrics", metrics_handler)
    app.router.add_get("/health", health_handler)
    return app


def run_metrics_only(port=8001):
    """Запуск только HTTP сервера для метрик (без воркера)."""
    app = start_metrics_server(port)
    # TODO: Convert f-string to %s formatting for performance
    logger.info(f"📊 [METRICS] Starting metrics server on port {port}")
    web.run_app(app, host="0.0.0.0", port=port, print=lambda x: None)


def run_worker_with_metrics(port=8001):
    """Запуск и воркера и HTTP сервера метрик параллельно."""

    async def run_both():
        # [SINGULARITY 31.3] Agent messaging init
        try:
            from app.agent_messaging import listen, start_presence_broadcast

            _en = os.getenv("EXPERT_NAME", "expert")
            asyncio.create_task(listen(_en))
            asyncio.create_task(start_presence_broadcast(_en, [_en.lower()]))
            # TODO: Convert f-string to %s formatting for performance
            logger.info(f"🔗 [AGENT_MSG] Expert '{_en}' subscribed")
        except Exception as e:
            # TODO: Convert f-string to %s formatting for performance
            logger.debug(f"[AGENT_MSG] Init unavailable: {e}")

        metrics_app = start_metrics_server(port)
        metrics_runner = web.AppRunner(metrics_app)
        await metrics_runner.setup()
        metrics_site = web.TCPSite(metrics_runner, "0.0.0.0", port)
        await metrics_site.start()
        # TODO: Convert f-string to %s formatting for performance
        logger.info(f"📊 [METRICS] Metrics server started on port {port}")
        try:
            await worker_loop()
        finally:
            await metrics_runner.cleanup()

    asyncio.get_event_loop().run_until_complete(run_both())


if __name__ == "__main__":
    import sys

    enable_metrics = os.getenv("ENABLE_METRICS", "false").lower() in ("true", "1", "yes")
    metrics_port = int(os.getenv("METRICS_PORT", "8001"))
    run_as_metrics_only = "--metrics-only" in sys.argv

    async def metrics_handler(request):
        try:
            from prometheus_client import REGISTRY, generate_latest

            metrics = generate_latest(REGISTRY)
            return web.Response(body=metrics, content_type="text/plain")
        except ImportError:
            return web.Response(
                text="# prometheus_client not installed\n",
                content_type="text/plain",
                status=503,
            )
        except Exception as e:
            return web.Response(
                text=f"# metrics error: {type(e).__name__}\n",
                content_type="text/plain",
                status=500,
            )

    async def health_handler(request):
        return web.json_response({"status": "healthy", "worker": "expert"})

    def start_metrics_server(port=8001):
        app = web.Application()
        app.router.add_get("/metrics", metrics_handler)
        app.router.add_get("/health", health_handler)
        return app

    def run_metrics_only(port=8001):
        """Запуск только HTTP сервера для метрик (без воркера)."""
        app = start_metrics_server(port)
        # TODO: Convert f-string to %s formatting for performance
        logger.info(f"📊 [METRICS] Starting metrics server on port {port}")
        web.run_app(app, host="0.0.0.0", port=port, print=lambda x: None)

    def run_worker_with_metrics(port=8001):
        """Запуск и воркера и HTTP сервера метрик параллельно."""

        async def run_both():
            metrics_app = start_metrics_server(port)
            metrics_runner = web.AppRunner(metrics_app)
            await metrics_runner.setup()
            metrics_site = web.TCPSite(metrics_runner, "0.0.0.0", port)
            await metrics_site.start()
            # TODO: Convert f-string to %s formatting for performance
            logger.info(f"📊 [METRICS] Metrics server started on port {port}")
            try:
                await worker_loop()
            finally:
                await metrics_runner.cleanup()

        asyncio.get_event_loop().run_until_complete(run_both())

    if "--metrics" in sys.argv or enable_metrics:
        if run_as_metrics_only:
            run_metrics_only(metrics_port)
        else:
            run_worker_with_metrics(metrics_port)
    else:

        async def _run_with_messaging():
            # [SINGULARITY 31.3] Agent messaging init
            try:
                from app.agent_messaging import listen, start_presence_broadcast

                _en = os.getenv("EXPERT_NAME", "expert")
                asyncio.create_task(listen(_en))
                asyncio.create_task(start_presence_broadcast(_en, [_en.lower()]))
                # TODO: Convert f-string to %s formatting for performance
                logger.info(f"🔗 [AGENT_MSG] Expert '{_en}' subscribed")
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.debug(f"[AGENT_MSG] Init unavailable: {e}")
            await worker_loop()

        try:
            asyncio.run(_run_with_messaging())
        except KeyboardInterrupt:
            logger.info("🛑 [WORKER] Остановка по сигналу пользователя")
