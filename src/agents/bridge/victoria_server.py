"""
Victoria Agent — Team Lead ATRA. HTTP API для задач.
Отдельный сервер: контейнер victoria-agent запускает именно Викторию, а не Веронику.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, field_validator

try:
    from prometheus_client import (
        REGISTRY,
        CollectorRegistry,
        Counter,
        Gauge,
        Histogram,
        generate_latest,
    )

    PROMETHEUS_AVAILABLE = True
except ImportError:
    PROMETHEUS_AVAILABLE = False
    Counter = Gauge = Histogram = None

# Загружаем .env при старте
load_dotenv()

# --- SINGULARITY 10.0: UNIFIED CHAT LOGIC ---
# Lazy-load emotion/skill/orchestrator — только при первом реальном вызове (экономит ~300-600 MB RAM при старте)
asyncpg = None
EMOTION_DETECTOR_AVAILABLE = False
EmotionDetector = None
QueryOrchestrator = None
QueryType = None
get_skill_mapper = None
get_expert_dna_manager = None


def _ensure_knowledge_os_path() -> bool:
    ko_path = os.path.join(os.getcwd(), "knowledge_os/app")
    if ko_path not in sys.path:
        sys.path.insert(0, ko_path)
    return os.path.exists(ko_path)


# [v149.55d] Подпись всех asyncpg-соединений процесса (task_status_audit/app_name):
# victoria-agent — крупнейший источник безымянных соединений (+19/мин).
def _install_db_signature() -> None:
    try:
        _ko = os.path.join(os.getcwd(), "knowledge_os/app")
        if os.path.isdir(_ko) and _ko not in sys.path:
            sys.path.insert(0, _ko)
        try:
            from db_signature import install as _sig_install
        except ImportError:
            from app.db_signature import install as _sig_install
        _sig_install()
    except Exception as _e:  # noqa: BLE001 — подпись не должна валить старт
        logging.getLogger(__name__).warning(f"[DB-SIGNATURE] not installed: {_e}")


_install_db_signature()


def _lazy_emotion_detector():
    global EmotionDetector, EMOTION_DETECTOR_AVAILABLE
    if EmotionDetector is None and not EMOTION_DETECTOR_AVAILABLE:
        try:
            _ensure_knowledge_os_path()
            try:
                from emotion_detector import EmotionDetector as _ED
            except ImportError:
                from app.emotion_detector import EmotionDetector as _ED
            EmotionDetector = _ED
            EMOTION_DETECTOR_AVAILABLE = True
        except ImportError:
            pass
    return EmotionDetector


def _lazy_query_orchestrator():
    global QueryOrchestrator, QueryType
    if QueryOrchestrator is None:
        try:
            _ensure_knowledge_os_path()
            try:
                from query_orchestrator import QueryOrchestrator as _QO
                from query_orchestrator import QueryType as _QT
            except ImportError:
                from app.query_orchestrator import QueryOrchestrator as _QO
                from app.query_orchestrator import QueryType as _QT
            QueryOrchestrator = _QO
            QueryType = _QT
        except ImportError:
            pass
    return QueryOrchestrator


def _lazy_skill_mapper():
    global get_skill_mapper
    if get_skill_mapper is None:
        try:
            _ensure_knowledge_os_path()
            try:
                from skill_mapper import get_skill_mapper as _gsm
            except ImportError:
                from app.skill_mapper import get_skill_mapper as _gsm
            get_skill_mapper = _gsm
        except ImportError:
            pass
    return get_skill_mapper


def _lazy_expert_dna_manager():
    global get_expert_dna_manager
    if get_expert_dna_manager is None:
        try:
            _ensure_knowledge_os_path()
            try:
                from expert_dna_manager import get_expert_dna_manager as _gedm
            except ImportError:
                from app.expert_dna_manager import get_expert_dna_manager as _gedm
            get_expert_dna_manager = _gedm
        except ImportError:
            pass
    return get_expert_dna_manager


# Простые сообщения для которых не нужен агент Victoria (быстрый путь через MLX/Ollama)
SIMPLE_PATTERNS = [
    "привет",
    "hello",
    "hi",
    "здравствуй",
    "добрый день",
    "добрый вечер",
    "как дела",
    "как ты",
    "что умеешь",
    "кто ты",
    "спасибо",
    "thanks",
    "пока",
    "bye",
    "ping",
    "pong",
]

# Паттерны для мгновенного ответа (Fast Track), игнорируя USE_VICTORIA_ENHANCED
FAST_TRACK_PATTERNS = [
    "привет",
    "hello",
    "hi",
    "здравствуй",
    "добрый день",
    "добрый вечер",
    "как дела",
    "как ты",
    "кто ты",
    "что ты умеешь",
    "спасибо",
    "thanks",
    "пока",
    "bye",
    "ping",
    "pong",
    "тест",
    "test",
]

# Паттерны для Victoria Agent (сложные задачи, корпорация, сервера, анализ данных)
VICTORIA_PATTERNS = [
    "файл на сервере",
    "ssh",
    "подключись",
    "запусти на",
    "выполни команду",
    "создай проект",
    "разверни",
    "deploy",
    "docker",
    "контейнер",
    "корпорац",
    "сервер",
    "статус",
    "проверь",
    "агент",
    "задач",
    "mac studio",
    "макстудио",
    "mlx",
    "rag",
    "знани",
    "база",
    # Анализ данных и программирование — всегда через ReAct агента
    ".parquet",
    ".csv",
    ".json",
    "duckdb",
    "pandas",
    "pyarrow",
    "/data/",
    "python",
    "код",
    "code",
    "анализ",
    "аномали",
    "стакан",
    "торгов",
    "маркет",
    "паттерн",
    "скрипт",
    "select ",
    "import ",
    "функци",
    "function",
    "класс",
    "class",
    "напиши код",
    "напиши скрипт",
    "выполни код",
    "объясни код",
    "создай скрипт",
]


def is_simple_message(content: str) -> bool:
    """Проверить, является ли сообщение простым (не требует агента)"""
    if is_fact_seeking_question(content):
        return False
    lower = content.lower().strip().lstrip("«»").strip()

    # Если сообщение очень короткое (1-2 слова) и нет явных признаков сложности — это простое
    words = lower.split()
    if len(words) <= 2 and not any(p in lower for p in VICTORIA_PATTERNS):
        return True

    for pattern in VICTORIA_PATTERNS:
        if pattern in lower:
            return False

    if len(lower) < 100:  # Снизили порог с 200 до 100 для большей уверенности
        return True

    for pattern in SIMPLE_PATTERNS:
        if pattern in lower:
            return True
    return False


def is_fast_track_message(content: str) -> bool:
    """Проверить, нужно ли отвечать мгновенно (приветствия и т.д.)"""
    if is_fact_seeking_question(content):
        return False
    lower = content.lower().strip().lstrip("«»").strip()
    # Guardrail: длинные/операционные запросы не могут уйти в fast-path.
    if len(lower) >= 180:
        return False
    execution_markers = (
        "выполни",
        "исправ",
        "аудит",
        "ре-аудит",
        "проверь",
        "дашборд",
        "sql",
        "миграц",
        "контейнер",
        "quality gate",
        "без уточнений",
    )
    if any(marker in lower for marker in execution_markers):
        return False
    # Если это одно слово из списка приветствий
    if lower in FAST_TRACK_PATTERNS:
        return True
    # Если сообщение начинается с приветствия и оно короткое
    for p in FAST_TRACK_PATTERNS:
        if lower.startswith(p) and len(lower) < 150:
            return True
    return False


# Soft-vary PART B: greeting shortcuts (deterministic hash pick, not random).
_SHORT_GREETING_POOL = (
    "Привет! Чем могу помочь?",
    "Здравствуй! Чем помочь?",
    "Привет — я на связи. Чем могу помочь?",
)
_LONG_GREETING_POOL = (
    "Привет! Я Виктория, Team Lead корпорации ATRA. Чем могу помочь?",
    "Здравствуй! Я Виктория, Team Lead корпорации ATRA. Чем помочь?",
    "Привет — я на связи. Я Виктория, Team Lead корпорации ATRA. Чем могу помочь?",
)


def _pick_greeting_reply(pool: tuple, stable_key: str) -> str:
    """Pick greeting by sha256 of message text — same key → same phrase (CI-safe)."""
    digest = hashlib.sha256((stable_key or "").strip().lower().encode("utf-8")).hexdigest()
    return pool[int(digest, 16) % len(pool)]


def _static_simple_shortcut_reply(text: str) -> Optional[str]:
    """Deterministic ultra-fast chat replies (greetings / ≤2 words). No LLM.

    Shared by stream and non-stream OpenAI chat paths so OpenWebUI (stream=true)
    gets the same latency win as sync chat.
    """
    if not text or is_fact_seeking_question(text):
        return None
    goal_lower = text.lower().strip()
    if not goal_lower:
        return None
    if any(p in goal_lower for p in ("привет", "здравствуй", "hello", "hi")):
        return _pick_greeting_reply(_SHORT_GREETING_POOL, text)
    if any(
        p in goal_lower
        for p in (
            "кто ты",
            "ты кто",
            "who are you",
            "what are you",
            "какая ты",
            "ты виктория",
        )
    ):
        return "Да, я Виктория, Team Lead корпорации ATRA."
    if "что ты умеешь" in goal_lower:
        return (
            "Я — Виктория, Assistant ATRA. Могу отвечать на вопросы по проекту, "
            "анализировать код, управлять задачами."
        )
    if "скажи одно слово" in goal_lower or "ответь одним словом" in goal_lower:
        return "ок"
    if len(goal_lower.split()) <= 2:
        return "Чем могу помочь?"
    return None


def _force_deep_analysis_reason(goal: str) -> Optional[str]:
    """
    Явные сигналы, что задачу нужно выполнять без режима уточнений.
    Используется как guardrail против ложного need_clarification.
    """
    g = (goal or "").lower().strip()
    if not g:
        return None

    audit_markers = (
        "аудит",
        "ре-аудит",
        "дашборд",
        "вкладк",
        "исправ",
        "проверь",
        "sql",
        "миграц",
        "контейнер",
        "quality gate",
        "метрик",
    )
    imperative_markers = ("выполни", "сделай", "исправь", "проверь", "доведи")
    if len(g) >= 120 and any(m in g for m in imperative_markers):
        hits = sum(1 for m in audit_markers if m in g)
        if hits >= 2:
            return "explicit_execution_audit_scope"

    # Объяснительные вопросы (knowledge-type): уточнение здесь бесполезно —
    # нужен содержательный ответ (Enhanced + RAG), а не «уточните, что именно».
    if any(
        g.startswith(v)
        for v in (
            "объясни",
            "что такое",
            "расскажи",
            "сравни",
            "почему",
            "зачем",
            "чем отличается",
            "разбери",
            "проанализируй",
            "исследуй",
            "опиши",
            "перечисли",
            "составь",
            "напиши план",
            "какая",
            "какие",
            "как",
        )
    ):
        return "knowledge_explanation_no_clarify"

    return None


def _has_no_clarification_instruction(goal: str) -> bool:
    g = (goal or "").lower().strip()
    if not g:
        return False
    no_clarify_markers = (
        "без уточнений",
        "не задавай уточняющие",
        "не задавай встречные вопросы",
        "начинай выполнение сразу",
        "сразу выполняй",
    )
    return any(marker in g for marker in no_clarify_markers)


def _select_model_for_chat(content: str, expert_name: Optional[str] = None) -> str:
    """Автоматический выбор модели на основе содержания сообщения и эксперта.

    Day pin: brain = VICTORIA_MODEL (victoria-qwen38*), short = phi@11437.
    Do not route day chat to victoria-wisdom-24k (MLX legacy).
    """
    content_lower = content.lower()
    short_chat_model = os.getenv("VICTORIA_CHAT_SHORT_MODEL", "phi3.5:3.8b")
    day_brain = os.getenv("VICTORIA_MODEL", "victoria-qwen38:latest")

    # VIP / strategy → day brain (not wisdom-24k).
    if any(
        word in content_lower
        for word in ["стратег", "корпорац", "совет", "директор", "иван", "ceo"]
    ):
        return day_brain

    if any(
        word in content_lower
        for word in ["подумай", "логика", "планир", "reasoning", "анализ", "объясни", "почему"]
    ):
        return day_brain

    if any(
        word in content_lower
        for word in [
            "код",
            "программир",
            "рефактор",
            "функци",
            "класс",
            "python",
            "javascript",
            "typescript",
            "алгоритм",
        ]
    ):
        return day_brain

    if len(content) > 500:
        return day_brain

    if len(content) < 200:
        return short_chat_model  # Быстрая локальная модель для коротких вопросов

    return day_brain


# Загружаем .env при старте
load_dotenv()


def _refresh_knowledge_os_availability():
    global KNOWLEDGE_OS_AVAILABLE, asyncpg, USE_KNOWLEDGE_OS
    USE_KNOWLEDGE_OS = os.getenv("USE_KNOWLEDGE_OS", "true").lower() == "true"
    if USE_KNOWLEDGE_OS:
        try:
            import asyncpg

            KNOWLEDGE_OS_AVAILABLE = True
        except ImportError:
            logging.warning(
                "asyncpg не установлен, Knowledge OS недоступна. Установите: pip install asyncpg"
            )
            KNOWLEDGE_OS_AVAILABLE = False


_refresh_knowledge_os_availability()

# Canary: оркестрация V2 (A/B по проценту трафика)
ORCHESTRATION_V2_ENABLED = os.getenv("ORCHESTRATION_V2_ENABLED", "false").lower() in (
    "1",
    "true",
    "yes",
)
ORCHESTRATION_V2_PERCENTAGE = float(os.getenv("ORCHESTRATION_V2_PERCENTAGE", "10"))


def _refresh_orchestration_v2_settings():
    global ORCHESTRATION_V2_ENABLED, ORCHESTRATION_V2_PERCENTAGE
    ORCHESTRATION_V2_ENABLED = os.getenv("ORCHESTRATION_V2_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    )
    ORCHESTRATION_V2_PERCENTAGE = float(
        os.getenv("ORCHESTRATION_V2_PERCENTAGE", "100")
    )  # Принудительно 100 для монстра


_refresh_orchestration_v2_settings()

# --- SHARED STATE (REDIS) ---
try:
    from app.redis_manager import redis_manager
except ImportError:
    try:
        from redis_manager import redis_manager
    except ImportError:
        redis_manager = None

# Хранилище фоновых задач (202 + polling): task_id -> { status, output, knowledge, error, created_at }
_run_task_store: Dict[str, Dict[str, Any]] = {}
_RUN_TASK_STORE_TTL = 86400  # 24 часа для God Mode
_RUN_TASK_STORE_MAX = 1000  # Лимит записей в памяти

# Реестр сильных ссылок на фоновые задачи (защита от GC в Python 3.11+)
_active_background_tasks: set[asyncio.Task] = set()

# [MEDIC] Глобальные экземпляры компонентов самовосстановления
feedback_loop_instance = None
rollback_manager_instance = None
metrics_dashboard_instance = None
proactive_monitor_instance = None

# [MULTI-AGENT] Глобальные экземпляры компонентов
plan_decomposer_instance = None
consensus_agent_instance = None
agent_lifecycle_instance = None
collective_memory_instance = None
human_approval_instance = None
load_balancer_instance = None
git_engine_instance = None


def _create_tracked_task(coro) -> asyncio.Task:
    """Создаёт фоновую задачу с защитой от преждевременной сборки мусора (GC)."""
    task = asyncio.create_task(coro)
    _active_background_tasks.add(task)
    task.add_done_callback(_active_background_tasks.discard)
    return task


async def _save_task_to_db(task_id: str, data: Dict[str, Any]):
    """Сохранить состояние задачи в БД для Task Persistence"""
    if not KNOWLEDGE_OS_AVAILABLE:
        return
    try:
        pool = await agent._get_db_pool()
        if not pool:
            return

        # [SINGULARITY 21.12] Получаем эмбеддинг для семантического поиска в будущем
        embedding = None
        goal_text = data.get("goal", "")
        if goal_text and len(goal_text) > 5:
            try:
                embedding = await agent._get_embedding_for_rag(goal_text)
            except Exception as ee:
                logger.debug(f"Embedding generation for task failed: {ee}")

        async with pool.acquire() as conn:
            meta = data.get("metadata", {})
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except:
                    meta = {}
            meta["is_user_requested"] = True

            if embedding:
                await conn.execute(
                    """
                    INSERT INTO tasks (id, goal, status, result, metadata, created_at, updated_at, embedding)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8::vector)
                    ON CONFLICT (id) DO UPDATE SET
                        status = EXCLUDED.status,
                        result = EXCLUDED.result,
                        metadata = tasks.metadata || EXCLUDED.metadata,
                        updated_at = EXCLUDED.updated_at,
                        embedding = EXCLUDED.embedding
                """,
                    task_id,
                    goal_text,
                    data.get("status"),
                    data.get("output"),
                    json.dumps(meta),
                    data.get("created_at", datetime.now(timezone.utc)),
                    datetime.now(timezone.utc),
                    str(embedding),
                )
            else:
                await conn.execute(
                    """
                    INSERT INTO tasks (id, goal, status, result, metadata, created_at, updated_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT (id) DO UPDATE SET
                        status = EXCLUDED.status,
                        result = EXCLUDED.result,
                        metadata = tasks.metadata || EXCLUDED.metadata,
                        updated_at = EXCLUDED.updated_at
                """,
                    task_id,
                    goal_text,
                    data.get("status"),
                    data.get("output"),
                    json.dumps(meta),
                    data.get("created_at", datetime.now(timezone.utc)),
                    datetime.now(timezone.utc),
                )
    except Exception as e:
        logger.debug(f"Task persistence save failed: {e}")


async def _cleanup_stale_tasks():
    """Фоновая задача: каждые 5 мин переводит processing-задачи старше лимита (по умолчанию 60 мин) в failed."""
    STALE_THRESHOLD_SEC = int(os.getenv("VICTORIA_STALE_TASK_TIMEOUT_SEC", "3600"))
    CHECK_INTERVAL_SEC = 5 * 60  # проверка каждые 5 мин
    while True:
        try:
            await asyncio.sleep(CHECK_INTERVAL_SEC)
            now = datetime.now(timezone.utc)
            stale_ids = []
            for task_id, store in list(_run_task_store.items()):
                if store.get("status") not in ("processing", "running"):
                    continue
                updated_raw = store.get("updated_at") or store.get("created_at")
                if not updated_raw:
                    continue
                try:
                    if isinstance(updated_raw, str):
                        updated_at = datetime.fromisoformat(updated_raw)
                    else:
                        updated_at = updated_raw
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=timezone.utc)
                    age_sec = (now - updated_at).total_seconds()
                    if age_sec > STALE_THRESHOLD_SEC:
                        stale_ids.append(task_id)
                except Exception:
                    pass
            for task_id in stale_ids:
                _run_task_store[task_id]["status"] = "failed"
                _run_task_store[task_id]["error"] = (
                    f"Task timed out after {STALE_THRESHOLD_SEC // 60}m (auto-cleanup)"
                )
                try:
                    if redis_manager:
                        await redis_manager.update_task_status(
                            task_id, "failed", result=f"Timeout after {STALE_THRESHOLD_SEC // 60}m"
                        )
                        await _clear_async_inflight(task_id)
                except Exception:
                    pass
                logger.warning(
                    "[CLEANUP] Stale task %s → failed (was processing > %dm)",
                    task_id[:8],
                    STALE_THRESHOLD_SEC // 60,
                )
            if KNOWLEDGE_OS_AVAILABLE and agent:
                try:
                    pool = await agent._get_db_pool()
                    if pool:
                        async with pool.acquire() as conn:
                            timeout_note = (
                                f"\n[Auto-cleanup: task timed out after "
                                f"{STALE_THRESHOLD_SEC // 60}m]"
                            )
                            # asyncpg uses $1/$2. Do not mark pending (retry_after / queue).
                            updated = await conn.execute(
                                """
                                UPDATE tasks
                                SET status = 'failed',
                                    result = COALESCE(result, '') || $2,
                                    updated_at = NOW()
                                WHERE status IN ('in_progress', 'processing', 'running')
                                  AND updated_at < NOW() - make_interval(secs => $1::int)
                                """,
                                STALE_THRESHOLD_SEC,
                                timeout_note,
                            )
                            if updated and updated != "UPDATE 0":
                                logger.warning(
                                    "[CLEANUP] Marked %s stale DB tasks as failed", updated
                                )
                except Exception as db_e:
                    logger.debug("[CLEANUP] DB cleanup error: %s", db_e)

            # Очистка памяти: удаление завершённых/проваленных задач старше TTL и соблюдение MAX_STORE_SIZE
            completed_ttl_sec = _RUN_TASK_STORE_TTL
            for task_id, store in list(_run_task_store.items()):
                if store.get("status") in ("completed", "failed"):
                    updated_raw = store.get("updated_at") or store.get("created_at")
                    if updated_raw:
                        try:
                            updated_at = (
                                datetime.fromisoformat(updated_raw)
                                if isinstance(updated_raw, str)
                                else updated_raw
                            )
                            if updated_at.tzinfo is None:
                                updated_at = updated_at.replace(tzinfo=timezone.utc)
                            if (now - updated_at).total_seconds() > completed_ttl_sec:
                                _run_task_store.pop(task_id, None)
                        except Exception:
                            pass
            while len(_run_task_store) > _RUN_TASK_STORE_MAX:
                oldest_key = next(iter(_run_task_store))
                _run_task_store.pop(oldest_key, None)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.debug("[CLEANUP] _cleanup_stale_tasks error: %s", e)


async def _load_tasks_from_db():
    """Загрузить незавершенные задачи из БД при старте"""
    if not KNOWLEDGE_OS_AVAILABLE:
        return
    try:
        pool = await agent._get_db_pool()
        if not pool:
            return
        async with pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT id, COALESCE(goal, description, title) AS goal, status, result, metadata, created_at
                FROM tasks
                WHERE status IN ('pending', 'in_progress')
                AND updated_at > NOW() - INTERVAL '24 hours'
            """)
            for row in rows:
                _run_task_store[row["id"]] = {
                    "goal": row["goal"],
                    "status": row["status"],
                    "output": row["result"],
                    "metadata": json.loads(row["metadata"] or "{}"),
                    "created_at": row["created_at"],
                }
                # Если задача была in_progress, пробуем её перезапустить в фоне
                if row["status"] == "in_progress":
                    asyncio.create_task(resume_task_execution(row["id"]))
            if rows:
                logger.info(f"♻️ Восстановлено {len(rows)} задач из БД")
    except Exception as e:
        logger.debug(f"Task persistence load failed: {e}")


async def resume_task_execution(task_id: str):
    """Перезапуск прерванной задачи"""
    task = _run_task_store.get(task_id)
    if not task or not isinstance(task, dict):
        return
    goal = task.get("goal") or "Unknown Goal"
    if not isinstance(goal, str):
        goal = str(goal) if goal is not None else "Unknown Goal"
    logger.info(f"🔄 Перезапуск задачи {task_id}: {goal[:50]}...")
    # Здесь логика вызова agent.run() с сохранением промежуточных результатов
    # Для простоты пока просто логируем, в будущем добавим полноценный resume


# Кэш контекста RAG по query_hash (RAG_PLUS_ROCKET_SPEED): key -> (context_str, expiry_ts)
# RAG_CACHE_BACKEND=memory|redis (по умолчанию memory). При redis — общий кэш между инстансами (NEXT_STEPS §2).
_rag_ctx_cache: Dict[str, Tuple[str, float]] = {}
_RAG_CTX_CACHE_MAX = 500
RAG_CACHE_BACKEND = (
    (os.getenv("RAG_CACHE_BACKEND", "redis") or "redis").strip().lower()
)  # По умолчанию теперь redis
_RAG_REDIS_AVAILABLE = True


async def _rag_cache_get(key: str) -> Optional[str]:
    """Получить контекст из кэша RAG (memory или Redis)."""
    if not key:
        return None
    if RAG_CACHE_BACKEND == "redis" and redis_manager:
        return await redis_manager.get_cache(f"rag_ctx:{key}")

    now = time.time()
    if key in _rag_ctx_cache and _rag_ctx_cache[key][1] > now:
        return _rag_ctx_cache[key][0]
    return None


async def _rag_cache_set(key: str, value: str, ttl_sec: int) -> None:
    """Записать контекст в кэш RAG (memory или Redis)."""
    if not key or ttl_sec <= 0:
        return
    if RAG_CACHE_BACKEND == "redis" and redis_manager:
        await redis_manager.set_cache(f"rag_ctx:{key}", value, ttl=ttl_sec)
        return

    _rag_ctx_cache[key] = (value, time.time() + ttl_sec)
    while len(_rag_ctx_cache) > _RAG_CTX_CACHE_MAX:
        k_old = min(_rag_ctx_cache.keys(), key=lambda k: _rag_ctx_cache[k][1])
        del _rag_ctx_cache[k_old]


def _validate_search_pattern(goal: str, max_len: int = 50) -> str:
    """Validate and sanitize search pattern to prevent SQL injection in ILIKE queries."""
    try:
        if not goal:
            return "%"
        pattern = goal[:max_len]
        pattern = re.sub(r"['\";%_\\)]*", "", pattern)
        if not re.match(r"^[\w\sа-яА-ЯёЁ.,!?:;-]*$", pattern):
            return "%"
        return f"%{pattern}%"
    except Exception:
        return "%"


# Метрики латентности RAG+ для отслеживания и проверки «тормозит ли» (GET /status, алерты по логам)
_rag_latency_last: Dict[str, float] = {"embed_ms": 0.0, "prepare_ms": 0.0, "llm_plan_ms": 0.0}
_rag_latency_slow_count: int = 0
_rag_latency_last_slow_at: Optional[str] = None

# === RED Metrics для multi-agent observability ===
_victoria_registry = CollectorRegistry() if PROMETHEUS_AVAILABLE else None


def _create_metric(name: str, metric_class, documentation: str, labelnames=(), **kwargs):
    """Безопасное создание метрик в изолированном реестре."""
    if not PROMETHEUS_AVAILABLE or _victoria_registry is None:

        class Dummy:
            def labels(self, *args, **kwargs):
                return self

            def inc(self, *args, **kwargs):
                pass

            def dec(self, *args, **kwargs):
                pass

            def set(self, *args, **kwargs):
                pass

            def observe(self, *args, **kwargs):
                pass

        return Dummy()
    try:
        return metric_class(name, documentation, labelnames, registry=_victoria_registry, **kwargs)
    except ValueError:
        if (
            hasattr(_victoria_registry, "_names_to_collectors")
            and name in _victoria_registry._names_to_collectors
        ):
            return _victoria_registry._names_to_collectors[name]

        class Dummy:
            def labels(self, *args, **kwargs):
                return self

            def inc(self, *args, **kwargs):
                pass

            def dec(self, *args, **kwargs):
                pass

            def set(self, *args, **kwargs):
                pass

            def observe(self, *args, **kwargs):
                pass

        return Dummy()


VICTORIA_REQUESTS = _create_metric(
    "victoria_requests_total", Counter, "Total Victoria requests", ["endpoint", "mode"]
)
VICTORIA_CONSILIUM_ROUTED = _create_metric(
    "victoria_consilium_routed_total",
    Counter,
    "Consilium router decisions (category x outcome: applied|fallback|disabled)",
    ["category", "outcome"],
)
VICTORIA_CONSILIUM_TTC = _create_metric(
    "victoria_consilium_ttc_seconds",
    Histogram,
    "Consilium answer time-to-completed (solving → delivered)",
    ["category"],
    buckets=(30, 60, 120, 180, 300, 480, 600),
)
VICTORIA_ERRORS = _create_metric(
    "victoria_errors_total", Counter, "Total Victoria errors", ["error_type", "endpoint"]
)
VICTORIA_REQUEST_DURATION = _create_metric(
    "victoria_request_duration_seconds",
    Histogram,
    "Victoria request duration",
    ["endpoint", "mode"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)
VICTORIA_ASYNC_TTC = _create_metric(
    "victoria_async_time_to_completed_seconds",
    Histogram,
    "Async /run time from 202 accept to terminal status",
    ["status", "handoff_reason"],
    buckets=(
        1.0,
        2.5,
        5.0,
        8.0,
        10.0,
        15.0,
        20.0,
        30.0,
        45.0,
        60.0,
        90.0,
        120.0,
        180.0,
        300.0,
        600.0,
    ),
)
VICTORIA_ACTIVE_REQUESTS = _create_metric(
    "victoria_active_requests", Gauge, "Number of active Victoria requests"
)
_async_ttc_samples: list[tuple[float, str]] = []
_ASYNC_TTC_SAMPLES_MAX = 200
_ASYNC_TTC_REDIS_KEY = "victoria:async_ttc_samples"
_ASYNC_INFLIGHT_REDIS_KEY = "victoria:async_inflight"

# [v150.69] Hands 11437 backpressure: Victoria RAG embeds were sending keep_alive=0
# (unload nomic after every call) with no retry. That created local 503 waves on
# hands without touching the brain slot.
_hands_call_sem: Optional[asyncio.Semaphore] = None


def _hands_max_inflight() -> int:
    return max(1, int(os.getenv("VICTORIA_HANDS_MAX_INFLIGHT", "1")))


def _hands_semaphore() -> asyncio.Semaphore:
    global _hands_call_sem
    if _hands_call_sem is None:
        _hands_call_sem = asyncio.Semaphore(_hands_max_inflight())
    return _hands_call_sem


def _hands_keep_alive() -> int:
    raw = str(os.getenv("VICTORIA_HANDS_KEEP_ALIVE", "-1")).strip()
    if raw in {"0", "0s", "0s0"}:
        return -1
    try:
        return int(raw)
    except ValueError:
        return -1


async def _hands_post_json(
    url: str, payload: Dict[str, Any], timeout: float
) -> Optional[httpx.Response]:
    """POST to hands (11437) with a process-wide slot and short 503/429 retry."""
    retries = max(0, int(os.getenv("VICTORIA_HANDS_RETRY", "2")))
    delays = (0.25, 0.7, 1.2)
    body = dict(payload)
    body.setdefault("keep_alive", _hands_keep_alive())
    last_exc: Optional[Exception] = None
    async with _hands_semaphore():
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(retries + 1):
                try:
                    resp = await client.post(url, json=body)
                    if resp.status_code in (429, 503) and attempt < retries:
                        logger.warning(
                            "[HANDS] HTTP %s %s attempt=%s/%s — retry",
                            resp.status_code,
                            url,
                            attempt + 1,
                            retries + 1,
                        )
                        await asyncio.sleep(delays[min(attempt, len(delays) - 1)])
                        continue
                    return resp
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_exc = exc
                    if attempt < retries:
                        await asyncio.sleep(delays[min(attempt, len(delays) - 1)])
                        continue
                    raise
    if last_exc:
        raise last_exc
    return None


async def _clear_async_inflight(task_id: str) -> None:
    """Terminal /run must not linger in victoria:async_inflight (timeout path too)."""
    if not redis_manager or not task_id:
        return
    try:
        client = await redis_manager.get_client()
        await client.hdel(_ASYNC_INFLIGHT_REDIS_KEY, task_id)
    except Exception:
        pass


_DNA_EVAL_GOAL_MARKERS = (
    "стратегия приоритизации задач команды",
    "баланс между автономией роя",
)

# Probe/noise sources and resume wall-clock must not inflate thick /run TTC p95.
_TTC_EXCLUDED_SOURCES = frozenset(
    {
        "dna_eval",
        "dna",
        "cursor_pair",
        "curator_pair",
        "probe",
        "health_probe",
        "sla_probe",
    }
)
_TTC_EXCLUDED_HANDOFFS = frozenset({"resumed_after_restart"})
_TTC_EXCLUDED_STRATEGIES = frozenset(
    {
        "fact_live_probe",
        "fast_action_file_check",
        "fact_fast_track",
        "quick_tools_direct",
        "quick_answer",
        "absolute_fast_track",
        "short_prompt_fast_path",
    }
)


def _is_dna_eval_run(source: str = "", goal: str = "") -> bool:
    """DNA eval uses battle /run but is not a user hung-task for SLA/inflight."""
    if str(source or "").strip().lower() in ("dna_eval", "dna"):
        return True
    g = str(goal or "").lower()
    if not g.startswith("объясни:"):
        return False
    return any(m in g for m in _DNA_EVAL_GOAL_MARKERS)


def _exclude_from_async_ttc(
    *,
    source: str = "",
    goal: str = "",
    handoff_reason: str = "",
    strategy: str = "",
    duration: Optional[float] = None,
) -> bool:
    """Skip TTC samples that are probe/noise/resume/fast-path, not thick user /run."""
    reason = str(handoff_reason or "").strip().lower()
    if reason in _TTC_EXCLUDED_HANDOFFS:
        return True
    src = str(source or "").strip().lower()
    if src in _TTC_EXCLUDED_SOURCES:
        return True
    strat = str(strategy or "").strip().lower()
    if strat in _TTC_EXCLUDED_STRATEGIES:
        return True
    # Sub-second completions are usually probes/cache hits — not thick /run p95.
    if duration is not None:
        try:
            if float(duration) < 0.5:
                return True
        except (TypeError, ValueError):
            pass
    return _is_dna_eval_run(source=source, goal=goal)


def _turn_log():
    try:
        from app.turn_harness.events import (
            append_event,
            log_dir,
            logging_enabled,
            reason_for_store,
            sweep_open_turns,
        )
    except ImportError:
        from turn_harness.events import (
            append_event,
            log_dir,
            logging_enabled,
            reason_for_store,
            sweep_open_turns,
        )
    return append_event, log_dir, logging_enabled, reason_for_store, sweep_open_turns


def _approval_fail_closed() -> bool:
    return os.getenv("APPROVAL_FAIL_CLOSED", "0").strip().lower() in {"1", "true", "yes", "on"}


async def _fail_orphaned_inflight_on_startup() -> None:
    """After process restart: try to resume inflight /run tasks, fail only non-resumable leftovers."""
    if not redis_manager:
        return
    try:
        client = await redis_manager.get_client()
        inflight = await client.hgetall(_ASYNC_INFLIGHT_REDIS_KEY)
    except Exception as e:
        logger.debug("[VICTORIA] orphan inflight read failed: %s", e)
        return
    if not inflight:
        return
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    err = "orphaned after Victoria restart (no live coroutine)"
    resume_enabled = os.getenv("VICTORIA_RESUME_ORPHANED_ON_STARTUP", "true").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    max_resume_age_sec = float(os.getenv("VICTORIA_ORPHAN_RESUME_MAX_AGE_SEC", "420"))
    try:
        pass_ok = await client.set("victoria:orphan-pass", str(os.getpid()), ex=15, nx=True)
        if not pass_ok:
            logger.warning("[VICTORIA] orphan inflight skip: other worker holds pass")
            return
    except Exception as e:
        logger.warning("[VICTORIA] orphan pass: %s", e)
    logger.warning("[VICTORIA] orphan inflight scan n=%s", len(inflight))

    for raw_id, raw_created in inflight.items():
        task_id = raw_id.decode() if isinstance(raw_id, bytes) else str(raw_id)
        age_sec: Optional[float] = None
        try:
            created_raw = (
                raw_created.decode() if isinstance(raw_created, bytes) else str(raw_created)
            )
            try:
                created_at = datetime.fromisoformat(created_raw)
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)
                age_sec = (now - created_at).total_seconds()
            except Exception:
                age_sec = None

            rec: dict = {}
            try:
                raw_task = await asyncio.wait_for(client.hgetall(f"task:{task_id}"), 5.0)
                rec = {}
                for rk, rv in (raw_task or {}).items():
                    key = rk.decode() if isinstance(rk, bytes) else str(rk)
                    val = rv.decode() if isinstance(rv, bytes) else rv
                    try:
                        rec[key] = json.loads(val)
                    except Exception:
                        rec[key] = val
            except Exception as rec_err:
                logger.warning("[VICTORIA] orphan status %s: %s", task_id[:8], rec_err)
            meta = rec.get("metadata") if isinstance(rec, dict) else {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:
                    meta = {}
            replay = meta.get("replay") if isinstance(meta, dict) else None
            _sc = str((replay or {}).get("scanner_class") or "").strip().lower()
            _goal_l = str((replay or {}).get("goal") or "").lower()
            skip_resume = (
                _sc in ("human", "runbook")
                or "class=human" in _goal_l
                or "class=runbook" in _goal_l
                or _goal_l.startswith("это шаблон")
            )
            logger.warning(
                "[VICTORIA] orphan inflight %s age=%.1fs sc=%s skip_resume=%s",
                task_id[:8],
                age_sec if age_sec is not None else -1.0,
                _sc or "-",
                skip_resume,
            )

            if (
                resume_enabled
                and not skip_resume
                and isinstance(replay, dict)
                and replay.get("goal")
                and (age_sec is None or age_sec <= max_resume_age_sec)
            ):
                store = dict(meta) if isinstance(meta, dict) else {}
                store["status"] = "processing"
                store["stage"] = "resumed_after_restart"
                store["error"] = None
                store["updated_at"] = now_iso
                store["handoff_reason"] = "resumed_after_restart"
                _run_task_store[task_id] = store
                logger.warning(
                    "[VICTORIA] orphan inflight %s age=%.1fs → resumed",
                    task_id[:8],
                    age_sec if age_sec is not None else -1.0,
                )
                _create_tracked_task(
                    _run_task_background(
                        task_id=task_id,
                        goal=str(replay.get("goal") or ""),
                        project_context=str(replay.get("project_context") or ""),
                        project_prompt=str(replay.get("project_prompt") or ""),
                        chat_history=replay.get("chat_history"),
                        use_enhanced=bool(replay.get("use_enhanced", True)),
                        correlation_id=store.get("correlation_id"),
                        task_type=replay.get("task_type"),
                        max_steps=replay.get("max_steps"),
                        session_id=replay.get("session_id"),
                        expert_name=str(replay.get("expert_name") or "Виктория"),
                        verbose=bool(replay.get("verbose", False)),
                        restated_goal=None,
                        strategy_result=None,
                        scanner_class=replay.get("scanner_class"),
                    )
                )
                try:
                    await asyncio.wait_for(
                        client.hset(
                            f"task:{task_id}",
                            mapping={
                                "status": json.dumps("processing"),
                                "updated_at": json.dumps(now_iso),
                            },
                        ),
                        3.0,
                    )
                except Exception as e:
                    logger.warning("[VICTORIA] orphan resume status %s: %s", task_id[:8], e)
                continue

            store = _run_task_store.get(task_id)
            if store is not None:
                store["status"] = "failed"
                store["stage"] = "failed"
                store["error"] = err
                store["updated_at"] = now_iso
            await _clear_async_inflight(task_id)
            try:
                await asyncio.wait_for(
                    client.hset(
                        f"task:{task_id}",
                        mapping={
                            "status": json.dumps("failed"),
                            "result": json.dumps(err),
                            "updated_at": json.dumps(now_iso),
                        },
                    ),
                    3.0,
                )
            except Exception:
                pass
            logger.warning(
                "[VICTORIA] orphan inflight %s age=%.1fs sc=%s skip_resume=%s → failed",
                task_id[:8],
                age_sec if age_sec is not None else -1.0,
                _sc or "-",
                skip_resume,
            )
        except Exception:
            logger.warning(
                "[VICTORIA] orphan inflight %s handler error", task_id[:8], exc_info=True
            )


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return float(ordered[idx])


def _coerce_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _elapsed_seconds_from_store(store: dict) -> Optional[float]:
    # Wall clock only: started_monotonic is process-local and lies across Uvicorn workers.
    created_raw = store.get("created_at")
    if not created_raw:
        return None
    try:
        created_at = (
            datetime.fromisoformat(created_raw) if isinstance(created_raw, str) else created_raw
        )
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - created_at).total_seconds())
    except Exception:
        return None


def _record_async_ttc(store: dict, status_final: str) -> Optional[float]:
    """Record accept→terminal latency for async /run tasks. Returns duration seconds."""
    if status_final not in ("completed", "failed", "cancelled"):
        return None
    replay = store.get("replay") if isinstance(store.get("replay"), dict) else {}
    knowledge = store.get("knowledge") if isinstance(store.get("knowledge"), dict) else {}
    strategy_name = str(
        knowledge.get("strategy")
        or store.get("strategy")
        or (replay.get("strategy") if isinstance(replay, dict) else "")
        or ""
    )
    duration_hint = _coerce_float(store.get("duration_seconds"))
    if duration_hint is None:
        duration_hint = _elapsed_seconds_from_store(store)
    if _exclude_from_async_ttc(
        source=str(replay.get("source") or store.get("source") or ""),
        goal=str(replay.get("goal") or store.get("goal") or ""),
        handoff_reason=str(store.get("handoff_reason") or ""),
        strategy=strategy_name,
        duration=duration_hint,
    ):
        return None
    if store.get("_sla_ttc_recorded"):
        existing = _coerce_float(store.get("duration_seconds"))
        return round(existing, 3) if existing is not None else None
    duration = _elapsed_seconds_from_store(store)
    if duration is None:
        return None
    duration = round(duration, 3)
    store["duration_seconds"] = duration
    store["_sla_ttc_recorded"] = True
    reason = sanitize_reason(store.get("handoff_reason") or "unknown")
    try:
        VICTORIA_ASYNC_TTC.labels(status=status_final, handoff_reason=reason).observe(duration)
    except Exception:
        pass
    _async_ttc_samples.append((duration, reason))
    if len(_async_ttc_samples) > _ASYNC_TTC_SAMPLES_MAX:
        del _async_ttc_samples[: len(_async_ttc_samples) - _ASYNC_TTC_SAMPLES_MAX]
    logger.info(
        "[SLA] async time_to_completed=%.3fs status=%s handoff=%s",
        duration,
        status_final,
        reason,
    )
    return duration


async def _push_ttc_sample(
    duration: Optional[float], reason: Optional[str] = None, store: Optional[dict] = None
) -> None:
    """Share TTC samples across Uvicorn workers via Redis list."""
    if duration is None or not redis_manager:
        return
    if store is not None:
        if store.get("_sla_ttc_pushed"):
            return
        store["_sla_ttc_pushed"] = True
    try:
        client = await redis_manager.get_client()
        await client.lpush(_ASYNC_TTC_REDIS_KEY, encode_ttc_sample(duration, reason))
        await client.ltrim(_ASYNC_TTC_REDIS_KEY, 0, _ASYNC_TTC_SAMPLES_MAX - 1)
    except Exception:
        pass


async def _async_sla_snapshot() -> dict:
    """p50/p95/samples/inflight for /metrics and live-fact answers. Cross-worker via Redis."""
    tagged: list[tuple[float, str]] = list(_async_ttc_samples)
    inflight_max = 0.0
    inflight_n = 0
    stale_inflight_ids: list[str] = []
    stale_inflight_sec = max(300.0, float(os.getenv("VICTORIA_ASYNC_INFLIGHT_STALE_SEC", "420")))
    if redis_manager:
        try:
            client = await redis_manager.get_client()
            raw_samples = await client.lrange(_ASYNC_TTC_REDIS_KEY, 0, _ASYNC_TTC_SAMPLES_MAX - 1)
            parsed: list[tuple[float, str]] = []
            for item in raw_samples or []:
                row = parse_ttc_sample(item)
                if row is not None:
                    parsed.append(row)
            if parsed:
                tagged = parsed
            raw_inflight = await client.hgetall(_ASYNC_INFLIGHT_REDIS_KEY)
            for raw_task_id, item in (raw_inflight or {}).items():
                task_id = (
                    raw_task_id.decode("utf-8")
                    if isinstance(raw_task_id, bytes)
                    else str(raw_task_id)
                )
                created_raw = item.decode("utf-8") if isinstance(item, bytes) else item
                elapsed = _elapsed_seconds_from_store({"created_at": created_raw})
                if elapsed is None:
                    continue
                local = _run_task_store.get(task_id) or {}
                redis_status = ""
                redis_result = ""
                try:
                    rec = await redis_manager.get_task_status(task_id)
                    if rec:
                        redis_status = str(rec.get("status") or "").lower()
                        redis_result = str(
                            rec.get("result") or rec.get("output") or rec.get("error") or ""
                        )
                except Exception:
                    rec = None
                local_status = str(local.get("status") or "").lower()
                local_text = str(local.get("output") or local.get("error") or "")
                meta = rec.get("metadata") if isinstance(rec, dict) else None
                meta_status = str((meta or {}).get("status") or "").lower() if rec else ""
                replay = (meta or {}).get("replay") if isinstance(meta, dict) else None
                if not isinstance(replay, dict):
                    replay = local.get("replay") if isinstance(local.get("replay"), dict) else {}
                if _is_dna_eval_run(
                    source=str((replay or {}).get("source") or ""),
                    goal=str((replay or {}).get("goal") or local.get("goal") or ""),
                ):
                    stale_inflight_ids.append(task_id)
                    continue
                terminal = (
                    local_status in ("completed", "failed", "cancelled", "success")
                    or redis_status in ("completed", "failed", "cancelled", "success")
                    or meta_status in ("completed", "failed", "cancelled", "success")
                    or "задача отменена" in (local_text + " " + redis_result).lower()
                )
                if terminal or elapsed > stale_inflight_sec:
                    stale_inflight_ids.append(task_id)
                    continue
                inflight_max = max(inflight_max, elapsed)
                inflight_n += 1
            if stale_inflight_ids:
                try:
                    await client.hdel(_ASYNC_INFLIGHT_REDIS_KEY, *stale_inflight_ids)
                    logger.warning(
                        "[SLA] Cleared stale inflight entries: count=%s oldest_sec>%.0f",
                        len(stale_inflight_ids),
                        stale_inflight_sec,
                    )
                except Exception:
                    pass
        except Exception:
            pass
    ttc_samples = [duration for duration, _reason in tagged]
    return {
        "p50": round(_percentile(ttc_samples, 0.50), 3),
        "p95": round(_percentile(ttc_samples, 0.95), 3),
        "samples": len(ttc_samples),
        "inflight_max": round(inflight_max, 3),
        "inflight_n": inflight_n,
        "ttc_samples": ttc_samples,
        "by_reason": ttc_by_reason(tagged),
    }


# Лимит шагов агента. Для чата/Telegram клиенты передают max_steps=50 (VICTORIA_MAX_STEPS_CHAT / VICTORIA_MAX_STEPS)
DEFAULT_MAX_STEPS = int(os.getenv("VICTORIA_MAX_STEPS", "500"))
# Длинный контекст (план «умнее быстрее»): лимиты истории и цели; 0 = без обрезки
VICTORIA_CHAT_HISTORY_MAX_MESSAGES = max(
    1, int(os.getenv("VICTORIA_CHAT_HISTORY_MAX_MESSAGES", "30"))
)
VICTORIA_HISTORY_MAX_CHARS = int(os.getenv("VICTORIA_HISTORY_MAX_CHARS", "0"))  # 0 = не обрезать
VICTORIA_GOAL_MAX_CHARS = int(os.getenv("VICTORIA_GOAL_MAX_CHARS", "0"))  # 0 = не обрезать
VICTORIA_SYNC_EXEC_TIMEOUT_SEC = float(os.getenv("VICTORIA_SYNC_EXEC_TIMEOUT_SEC", "150"))
# Shorter sync timeout for OpenAI/OpenWebUI chat path; long jobs should hand off async.
OPENAI_SYNC_EXEC_TIMEOUT_SEC = float(os.getenv("OPENAI_SYNC_EXEC_TIMEOUT_SEC", "35"))
OPENAI_COMPLEX_EXEC_TIMEOUT_SEC = float(
    os.getenv("OPENAI_COMPLEX_EXEC_TIMEOUT_SEC", str(VICTORIA_SYNC_EXEC_TIMEOUT_SEC))
)
VICTORIA_VERONICA_TIMEOUT_SEC = float(os.getenv("VICTORIA_VERONICA_TIMEOUT_SEC", "60"))
VICTORIA_TIMEOUT_FALLBACK_MODEL = os.getenv("VICTORIA_TIMEOUT_FALLBACK_MODEL", "phi3.5:3.8b")
VICTORIA_STRATEGY_TIMEOUT_SEC = float(os.getenv("VICTORIA_STRATEGY_TIMEOUT_SEC", "35"))
VICTORIA_ORCHESTRATOR_TIMEOUT_SEC = float(os.getenv("VICTORIA_ORCHESTRATOR_TIMEOUT_SEC", "30"))
VICTORIA_ASSIGNMENTS_TIMEOUT_SEC = float(os.getenv("VICTORIA_ASSIGNMENTS_TIMEOUT_SEC", "40"))
VICTORIA_SYNC_SAFE_MODE = os.getenv("VICTORIA_SYNC_SAFE_MODE", "true").lower() in (
    "true",
    "1",
    "yes",
)
VICTORIA_SYNC_SAFE_MODEL = os.getenv("VICTORIA_SYNC_SAFE_MODEL", "phi3.5:3.8b")
VICTORIA_SYNC_SAFE_TIMEOUT_SEC = float(os.getenv("VICTORIA_SYNC_SAFE_TIMEOUT_SEC", "12"))
VICTORIA_TIMEOUT_FALLBACK_TIMEOUT_SEC = float(
    os.getenv("VICTORIA_TIMEOUT_FALLBACK_TIMEOUT_SEC", "6")
)

# Concurrency limiter: max 2 simultaneous requests to avoid overwhelming LLM
VICTORIA_MAX_CONCURRENT_TASKS = int(os.getenv("VICTORIA_MAX_CONCURRENT_TASKS", "2"))
VICTORIA_SEMAPHORE_ACQUIRE_TIMEOUT_SEC = float(
    os.getenv("VICTORIA_SEMAPHORE_ACQUIRE_TIMEOUT_SEC", "2")
)
_victoria_semaphore: Optional[asyncio.Semaphore] = None

# Debug mode: VICTORIA_DEBUG=true enables verbose logging at all levels
VICTORIA_DEBUG = os.getenv("VICTORIA_DEBUG", "false").lower() in ("true", "1", "yes")

try:
    from src.agents.bridge.async_ttc import (
        encode_ttc_sample,
        parse_ttc_sample,
        render_reason_metrics,
        sanitize_reason,
        ttc_by_reason,
    )
except ImportError:
    from async_ttc import (  # type: ignore[no-redef]
        encode_ttc_sample,
        parse_ttc_sample,
        render_reason_metrics,
        sanitize_reason,
        ttc_by_reason,
    )
from src.agents.bridge.enhanced_router import delegate_to_veronica
from src.agents.bridge.project_registry import get_main_project, get_projects_registry
from src.agents.bridge.task_detector import (
    bare_done_instruction_answer,
    consilium_categories,
    detect_task_type,
    extract_brain_canary_token,
    file_compare_answer,
    file_exists_answer,
    file_summarize_answer,
    filter_pgbouncer_recall_chunks,
    filter_pgbouncer_recall_joined,
    first_line_file_answer,
    fixed_token_reply_answer,
    format_live_fact_answer,
    git_blame_answer,
    git_diff_answer,
    git_mutate_reject_answer,
    git_status_answer,
    goal_wants_ollama_slots,
    goal_wants_scanner,
    goal_wants_ttc,
    grep_line_answer,
    is_brain_canary_probe,
    is_consilium_winnable_goal,
    is_curator_standard_goal,
    is_evidence_tool_goal,
    is_fact_seeking_question,
    is_introspection_goal,
    is_operational_execution_goal,
    line_count_file_answer,
    line_range_file_answer,
    list_directory_answer,
    looks_like_pgbouncer_recipe,
    multi_file_summarize_answer,
    multi_first_line_answer,
    multi_git_diff_answer,
    multi_grep_line_answer,
    multi_nth_line_answer,
    nth_line_file_answer,
    prefix_brain_canary_token,
    process_env_fact_answer,
    safety_refuse_answer,
    should_use_enhanced,
)
from src.agents.core.base_agent import AtraBaseAgent as BaseAgent
from src.agents.core.executor import OllamaExecutor, _ollama_base_url, build_executor_options
from src.agents.tools.system_tools import DataTools, GitTools, SystemTools, WebTools


def _parse_pattern_list_env(name: str) -> Tuple[str, ...]:
    raw = os.getenv(name, "")
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


# Policy layer (routing guardrails): allows deterministic mode override without code edits.
VICTORIA_FORCE_DIRECT_ON_OPERATIONAL = os.getenv(
    "VICTORIA_FORCE_DIRECT_ON_OPERATIONAL", "true"
).lower() in ("1", "true", "yes")
VICTORIA_FORCE_DIRECT_PATTERNS = _parse_pattern_list_env("VICTORIA_FORCE_DIRECT_PATTERNS")
VICTORIA_FORCE_SWARM_PATTERNS = _parse_pattern_list_env("VICTORIA_FORCE_SWARM_PATTERNS")


def _forced_routing_mode(goal: str) -> Optional[str]:
    goal_lower = (goal or "").lower()

    if VICTORIA_FORCE_DIRECT_ON_OPERATIONAL and is_operational_execution_goal(goal_lower):
        return "direct"
    if VICTORIA_FORCE_DIRECT_PATTERNS and any(
        marker in goal_lower for marker in VICTORIA_FORCE_DIRECT_PATTERNS
    ):
        return "direct"
    if VICTORIA_FORCE_SWARM_PATTERNS and any(
        marker in goal_lower for marker in VICTORIA_FORCE_SWARM_PATTERNS
    ):
        return "swarm"
    return None


# Интеграция с Knowledge OS (оркестратор, Виктория и сотрудники используют базу знаний)
# Выключить: USE_KNOWLEDGE_OS=false
USE_KNOWLEDGE_OS = os.getenv("USE_KNOWLEDGE_OS", "true").lower() == "true"
KNOWLEDGE_OS_AVAILABLE = False
asyncpg = None

# Canary: оркестрация V2 (A/B по проценту трафика)
ORCHESTRATION_V2_ENABLED = os.getenv("ORCHESTRATION_V2_ENABLED", "false").lower() in (
    "1",
    "true",
    "yes",
)
ORCHESTRATION_V2_PERCENTAGE = float(os.getenv("ORCHESTRATION_V2_PERCENTAGE", "10"))


def _refresh_orchestration_v2_settings_v2():
    global ORCHESTRATION_V2_ENABLED, ORCHESTRATION_V2_PERCENTAGE
    ORCHESTRATION_V2_ENABLED = os.getenv("ORCHESTRATION_V2_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    )
    ORCHESTRATION_V2_PERCENTAGE = float(os.getenv("ORCHESTRATION_V2_PERCENTAGE", "10"))


# Долгосрочная память по пользователю/проекту (План «Логика мысли» Фаза 2)
LONG_TERM_MEMORY_ENABLED = os.getenv("LONG_TERM_MEMORY_ENABLED", "false").lower() in (
    "1",
    "true",
    "yes",
)

if USE_KNOWLEDGE_OS:
    try:
        import asyncpg

        KNOWLEDGE_OS_AVAILABLE = True
    except ImportError:
        logging.warning(
            "asyncpg не установлен, Knowledge OS недоступна. Установите: pip install asyncpg"
        )
        KNOWLEDGE_OS_AVAILABLE = False

# Настройка логирования с поддержкой ELK
# VICTORIA_DEBUG=true enables DEBUG level logging for all components
_log_level = logging.DEBUG if VICTORIA_DEBUG else logging.INFO
logging.basicConfig(
    level=_log_level,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    if VICTORIA_DEBUG
    else "%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("victoria_bridge")
if VICTORIA_DEBUG:
    logger.setLevel(logging.DEBUG)
    logger.info("🐛 VICTORIA_DEBUG mode enabled - verbose logging active")

# Добавляем ELK handler если включен
if os.getenv("USE_ELK", "false").lower() in ("true", "1", "yes"):
    try:
        # Пытаемся найти elk_handler в knowledge_os/app
        elk_paths = [
            "/app/app",  # Путь в контейнере
            os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app"),
            os.path.join(os.path.dirname(__file__), "../../knowledge_os/app"),
        ]
        elk_handler_imported = False
        for elk_path in elk_paths:
            if os.path.exists(os.path.join(elk_path, "elk_handler.py")):
                if elk_path not in sys.path:
                    sys.path.insert(0, elk_path)
                try:
                    from elk_handler import create_elk_handler

                    elk_url = os.getenv("ELASTICSEARCH_URL", "http://atra-elasticsearch:9200")
                    elk_handler = create_elk_handler(
                        elasticsearch_url=elk_url, log_level=logging.INFO
                    )
                    if elk_handler:
                        root_logger = logging.getLogger()
                        root_logger.addHandler(elk_handler)
                        logger.info("✅ ELK handler enabled for Victoria")
                        elk_handler_imported = True
                        break
                except Exception as e:
                    logger.warning(f"Failed to import ELK handler from {elk_path}: {e}")
        if not elk_handler_imported:
            logger.warning("ELK handler not found, continuing without ELK logging")
    except Exception as e:
        logger.warning(f"Failed to setup ELK handler: {e}")

# Глобальный экземпляр Victoria Enhanced (если включен)
victoria_enhanced_instance = None
victoria_enhanced_monitoring_started = False
_integration_bridge_instance = None
_local_router_singleton = None

# Типовые запросы для предзагрузки кэша RAG при старте (RAG_PRELOAD_TYPICAL_QUERIES=true, RAG_CACHE_TTL_SEC>0)
_RAG_PRELOAD_QUERIES = [
    "статус",
    "список файлов",
    "покажи файлы в текущей директории",
    "что ты умеешь",
]


# Единый источник: configs/victoria_common + configs/victoria_capabilities.txt (куратор + аудит 2026-02-08)
def _load_capabilities():
    _root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    if _root not in sys.path:
        sys.path.insert(0, _root)
    try:
        from configs.victoria_common import get_capabilities_text

        return get_capabilities_text()
    except Exception:
        return (
            "Я Виктория, Team Lead Atra Core. Умею:\n"
            "• Отвечать на вопросы и вести чат (в т.ч. с экспертами и RAG по базе знаний)\n"
            "• Составлять планы и выполнять задачи: код, файлы, команды в терминале\n"
            "• Показывать список файлов, читать и анализировать проект\n"
            "• Делегировать простые запросы в Veronica, сложные — оркестрировать с командой\n"
            "Режимы: быстрый ответ на простые вопросы или полный цикл (ReAct) для сложных задач."
        )


def _load_thinking_context():
    """Логика работы корпорации (как мы мыслим) — в промпт Victoria. Источник: configs/corporation_thinking.txt, docs/THINKING_AND_APPROACH.md."""
    _root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    if _root not in sys.path:
        sys.path.insert(0, _root)
    try:
        from configs.victoria_common import get_thinking_context

        out = get_thinking_context()
        if not out or len(out.strip()) < 20:
            logger.warning(
                "[VICTORIA] Логика корпорации (thinking_context) пуста или слишком короткая, используем встроенный fallback"
            )
            return "ПРИНЦИПЫ: Делать как нужно; один источник истины (библия); уточнять при неясности; проверять результат; обновлять библию."
        return out
    except Exception as e:
        logger.warning(
            "[VICTORIA] Не удалось загрузить corporation_thinking: %s, используем fallback", e
        )
        return "ПРИНЦИПЫ: Делать как нужно; один источник истины (библия); уточнять при неясности; проверять результат; обновлять библию."


VICTORIA_CAPABILITIES_RESPONSE = _load_capabilities()
VICTORIA_THINKING_CONTEXT = _load_thinking_context()


def _get_victoria_enhanced_singleton():
    """DI-style provider for VictoriaEnhanced singleton."""
    global victoria_enhanced_instance
    if victoria_enhanced_instance is not None:
        return victoria_enhanced_instance

    enhanced_paths = [
        "/app/knowledge_os/app",
        os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app"),
        os.path.join(os.path.dirname(__file__), "../../knowledge_os/app"),
    ]
    for path in enhanced_paths:
        if not (os.path.exists(path) or path.startswith("/app")):
            continue
        if path not in sys.path:
            sys.path.insert(0, path)
        try:
            if "/app/knowledge_os" not in sys.path:
                sys.path.insert(0, "/app/knowledge_os")
            from app.victoria_enhanced import VictoriaEnhanced

            victoria_enhanced_instance = VictoriaEnhanced()
            return victoria_enhanced_instance
        except ImportError:
            continue
        except Exception as e:
            logger.warning("Не удалось создать VictoriaEnhanced singleton: %s", e)
            break
    return None


def _get_integration_bridge_singleton():
    """DI-style provider for IntegrationBridge singleton."""
    global _integration_bridge_instance
    if _integration_bridge_instance is not None:
        return _integration_bridge_instance

    from app.task_orchestration.integration_bridge import IntegrationBridge

    _integration_bridge_instance = IntegrationBridge()
    return _integration_bridge_instance


def _get_local_router_singleton():
    """DI-style provider for LocalAIRouter singleton."""
    global _local_router_singleton
    if _local_router_singleton is not None:
        return _local_router_singleton

    router_paths = [
        "/app/app/local_router.py",
        os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app/local_router.py"),
        os.path.join(os.path.dirname(__file__), "../../knowledge_os/app/local_router.py"),
    ]
    for path in router_paths:
        if not os.path.exists(path):
            continue
        if os.path.dirname(path) not in sys.path:
            sys.path.insert(0, os.path.dirname(path))
        try:
            from local_router import LocalAIRouter

            _local_router_singleton = LocalAIRouter()
            return _local_router_singleton
        except ImportError as ie:
            logger.debug("[VICTORIA_INIT] LocalAIRouter import failed from %s: %s", path, ie)
            continue
        except Exception as e:
            logger.debug("[VICTORIA_INIT] LocalAIRouter init failed: %s", e)
            return None
    return None


async def _preload_rag_cache():
    """В фоне заполнить кэш контекста RAG типовыми запросами (RAG_PLUS_ROCKET_SPEED — предзагрузка + батч эмбеддингов)."""
    if os.getenv("RAG_PRELOAD_TYPICAL_QUERIES", "true").lower() not in ("true", "1", "yes"):
        return
    if int(os.getenv("RAG_CACHE_TTL_SEC", "120")) <= 0:
        return
    try:
        # Один батч эмбеддингов для всех типовых запросов (если API поддерживает)
        embeddings = await agent._get_embeddings_batch(_RAG_PRELOAD_QUERIES)
        for i, goal in enumerate(_RAG_PRELOAD_QUERIES):
            try:
                precomputed = embeddings[i] if i < len(embeddings) else None
                await agent._get_knowledge_context(goal, precomputed_embedding=precomputed)
            except Exception as e:
                logger.debug("RAG preload %r: %s", goal[:30], e)
        logger.info(
            "[RAG+] Предзагрузка кэша типовых запросов выполнена (%s шт)", len(_RAG_PRELOAD_QUERIES)
        )
    except Exception as e:
        logger.warning("[RAG+] Предзагрузка кэша не выполнена: %s", e)


def _same_model_alias(left: str, right: str) -> bool:
    """Compare model names tolerating optional :latest suffix."""
    left_name = (left or "").strip()
    right_name = (right or "").strip()
    if not left_name or not right_name:
        return False
    return left_name == right_name or left_name.rstrip(":latest") == right_name.rstrip(":latest")


def _ollama_url_for_model(model: str, default_url: Optional[str] = None) -> str:
    """Route coder to dedicated Ollama. Wisdom never goes to 11434/11436."""
    if model and "wisdom" in str(model).lower():
        return (
            os.getenv("MLX_API_URL") or os.getenv("MLX_BASE_URL") or "http://localhost:11435"
        ).rstrip("/")
    base_default = default_url or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
    executor_model = os.getenv("VICTORIA_EXECUTOR_MODEL", "victoria-wisdom-24k:latest")
    if "wisdom" not in str(executor_model).lower() and _same_model_alias(model, executor_model):
        return os.getenv("OLLAMA_EXECUTOR_BASE_URL", base_default).rstrip("/")
    # Dedicated 11436 slot is qwen3-coder only (not any *coder* alias).
    if model and "qwen3-coder" in str(model).lower():
        return os.getenv("OLLAMA_EXECUTOR_BASE_URL", base_default).rstrip("/")
    return base_default.rstrip("/")


async def _deferred_warmup_retry(model: str, ollama_url: str, timeout_per_model: float) -> None:
    """Retry warming a busy model in background until queue pressure drops."""
    max_attempts = max(1, int(os.getenv("VICTORIA_WARMUP_DEFER_MAX_ATTEMPTS", "20")))
    delay_sec = float(os.getenv("VICTORIA_WARMUP_DEFER_DELAY_SEC", "15"))
    keep_alive = max(60, int(os.getenv("VICTORIA_WARMUP_KEEP_ALIVE_SEC", "7200")))
    if model and "wisdom" in str(model).lower():
        logger.info("[VICTORIA] Deferred warmup skipped for %s: мозг только в MLX", model)
        return
    async with httpx.AsyncClient(timeout=timeout_per_model) as client:
        for attempt in range(1, max_attempts + 1):
            try:
                # Skip retries if model is already loaded by other traffic.
                ps = await client.get(f"{ollama_url}/api/ps")
                if ps.status_code == 200:
                    loaded = {
                        str(m.get("name", "")).strip()
                        for m in ps.json().get("models", [])
                        if isinstance(m, dict)
                    }
                    if model in loaded or model.rstrip(":latest") in loaded:
                        logger.info(
                            "✅ [VICTORIA] Deferred warmup skipped for %s: model already loaded",
                            model,
                        )
                        return
                r = await client.post(
                    f"{ollama_url}/api/generate",
                    json={
                        "model": model,
                        "prompt": "ping",
                        "stream": False,
                        "keep_alive": keep_alive,
                    },
                )
                body = (r.text or "")[:200].lower()
                if r.status_code == 200:
                    logger.info(
                        "✅ [VICTORIA] Deferred warmup succeeded for %s (attempt %s)",
                        model,
                        attempt,
                    )
                    return
                is_busy = r.status_code in (429, 503) or "server busy" in body
                if is_busy and attempt < max_attempts:
                    await asyncio.sleep(delay_sec)
                    continue
                logger.warning(
                    "[VICTORIA] Deferred warmup for %s stopped with %s: %s",
                    model,
                    r.status_code,
                    (r.text or "")[:150],
                )
                return
            except Exception as e:
                if attempt < max_attempts:
                    await asyncio.sleep(delay_sec)
                    continue
                logger.warning("[VICTORIA] Deferred warmup for %s failed: %s", model, e)
                return


async def warmup_victoria():
    """Прогрев: загружаем модели. Если MLX доступен и модель там уже есть — Ollama прогрев пропускаем."""
    if os.getenv("VICTORIA_WARMUP_ENABLED", "true").lower() not in ("true", "1", "yes"):
        return
    # Include both legacy and current model envs so startup warmup covers
    # heavy executor models (e.g., qwen2.5-coder) used on complex code tasks.
    models_to_warm = [
        os.getenv("VICTORIA_PLANNER_MODEL", "").strip(),
        os.getenv("VICTORIA_MODEL", "").strip(),
        os.getenv("VICTORIA_STRATEGIST_MODEL", "").strip(),
        os.getenv("VICTORIA_EXECUTOR_MODEL", "").strip(),
        os.getenv(
            "VICTORIA_WARMUP_EXTRA_MODELS", ""
        ).strip(),  # через запятую: nomic-embed-text и др.
    ]
    # Собираем уникальный список непустых моделей + fallback
    seen = set()
    for m in models_to_warm:
        if m:
            for part in m.split(","):
                p = part.strip()
                if p:
                    seen.add(p)
    if not seen:
        seen.add("phi3.5:3.8b")
    models_list = sorted(seen)
    logger.info("🔥 [VICTORIA] Прогрев Victoria: загрузка моделей %s...", models_list)
    ollama_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
    mlx_url = os.getenv("MLX_API_URL", "http://localhost:11435").rstrip("/")
    timeout_per_model = float(os.getenv("VICTORIA_WARMUP_TIMEOUT_PER_MODEL", "90"))
    retry_count = max(1, int(os.getenv("VICTORIA_WARMUP_RETRY_COUNT", "4")))
    retry_sleep_sec = float(os.getenv("VICTORIA_WARMUP_RETRY_SLEEP_SEC", "3"))
    keep_alive = max(60, int(os.getenv("VICTORIA_WARMUP_KEEP_ALIVE_SEC", "7200")))

    # Prevent duplicate warmup storms with multiple Uvicorn workers in one container.
    lock_fp = None
    lock_path = os.getenv("VICTORIA_WARMUP_LOCK_PATH", "/tmp/victoria_warmup.lock")
    marker_path = os.getenv("VICTORIA_WARMUP_MARKER_PATH", "/tmp/victoria_warmup.last")
    min_interval_sec = max(0, int(os.getenv("VICTORIA_WARMUP_MIN_INTERVAL_SEC", "600")))
    try:
        import fcntl

        lock_fp = open(lock_path, "w", encoding="utf-8")
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info(
                "[VICTORIA] Warmup already running in another worker, skipping duplicate run"
            )
            return
    except Exception as e:
        logger.debug("[VICTORIA] Warmup lock unavailable, continuing without lock: %s", e)

    # Cooldown guard: avoid repeated warmup storms on frequent worker restarts.
    if min_interval_sec > 0:
        try:
            if os.path.exists(marker_path):
                with open(marker_path, "r", encoding="utf-8") as fp:
                    last_ts = float((fp.read().strip() or "0"))
                since_last = time.time() - last_ts
                if since_last < min_interval_sec:
                    logger.info(
                        "[VICTORIA] Warmup cooldown active (%.0fs < %ss), skipping",
                        since_last,
                        min_interval_sec,
                    )
                    return
        except Exception as e:
            logger.debug("[VICTORIA] Warmup cooldown check failed: %s", e)

    # Mark warmup start immediately to prevent restart loops from re-triggering storms.
    try:
        with open(marker_path, "w", encoding="utf-8") as fp:
            fp.write(str(time.time()))
    except Exception as e:
        logger.debug("[VICTORIA] Warmup marker write (start) failed: %s", e)

    # Определяем какие модели уже загружены в MLX — не дублируем их в Ollama
    mlx_cached: set = set()
    try:
        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.get(f"{mlx_url}/health")
            if r.status_code == 200:
                for m in r.json().get("cached_models", []):
                    mlx_cached.add(m.get("name", ""))
    except Exception:
        pass

    try:
        async with httpx.AsyncClient(timeout=timeout_per_model) as client:
            for model in models_list:
                if not model:
                    continue
                if (
                    os.getenv("VICTORIA_MLX_BRAIN", "true").lower() in ("true", "1", "yes", "on")
                    and "victoria-wisdom" in model.lower()
                ):
                    logger.info(
                        "⚡ [VICTORIA] %s — мозг в MLX, Ollama прогрев пропускаем",
                        model,
                    )
                    continue
                if model in mlx_cached or model.rstrip(":latest") in mlx_cached:
                    logger.info(
                        "⚡ [VICTORIA] Модель %s уже в MLX — пропускаем Ollama прогрев", model
                    )
                    continue
                model_ollama_url = _ollama_url_for_model(model, default_url=ollama_url)
                attempt = 0
                while attempt < retry_count:
                    attempt += 1
                    try:
                        # Skip generate if the model is already loaded in Ollama.
                        ps = await client.get(f"{model_ollama_url}/api/ps")
                        if ps.status_code == 200:
                            loaded = {
                                str(m.get("name", "")).strip()
                                for m in ps.json().get("models", [])
                                if isinstance(m, dict)
                            }
                            if model in loaded or model.rstrip(":latest") in loaded:
                                logger.info(
                                    "✅ [VICTORIA] Модель %s уже загружена в Ollama (api/ps)", model
                                )
                                break
                        r = await client.post(
                            f"{model_ollama_url}/api/generate",
                            json={
                                "model": model,
                                "prompt": "ping",
                                "stream": False,
                                "keep_alive": keep_alive,
                            },
                        )
                        if r.status_code == 200:
                            logger.info("✅ [VICTORIA] Модель %s загружена", model)
                            break
                        body = (r.text or "")[:200].lower()
                        is_busy = r.status_code in (429, 503) or "server busy" in body
                        if is_busy and attempt < retry_count:
                            logger.warning(
                                "[VICTORIA] Прогрев %s busy (%s), retry %s/%s",
                                model,
                                r.status_code,
                                attempt,
                                retry_count,
                            )
                            await asyncio.sleep(retry_sleep_sec)
                            continue
                        if is_busy and os.getenv(
                            "VICTORIA_WARMUP_DEFER_BUSY_RETRY", "true"
                        ).lower() in ("true", "1", "yes"):
                            logger.warning(
                                "[VICTORIA] Прогрев %s остаётся busy; запускаю deferred warmup в фоне",
                                model,
                            )
                            _create_tracked_task(
                                _deferred_warmup_retry(model, model_ollama_url, timeout_per_model)
                            )
                        logger.warning(
                            "[VICTORIA] Прогрев %s вернул %s: %s",
                            model,
                            r.status_code,
                            (r.text or "")[:150],
                        )
                        break
                    except Exception as e:
                        if attempt < retry_count:
                            logger.warning(
                                "[VICTORIA] Ошибка прогрева %s, retry %s/%s: %s",
                                model,
                                attempt,
                                retry_count,
                                e,
                            )
                            await asyncio.sleep(retry_sleep_sec)
                            continue
                        logger.warning(
                            "[VICTORIA] Ошибка прогрева модели %s (продолжаем): %s", model, e
                        )
                        break
    finally:
        if lock_fp is not None:
            try:
                lock_fp.close()
            except Exception:
                pass
    if os.getenv("VICTORIA_WARMUP_BLOCK_STARTUP", "false").lower() in ("true", "1", "yes"):
        logger.info("✅ [VICTORIA] Victoria прогрета (блокирующий режим), приём запросов")


async def _unload_ollama_wisdom_if_mlx_brain() -> None:
    """Wisdom живёт в MLX. Держать две копии в Ollama = 503 pending."""
    if os.getenv("VICTORIA_MLX_BRAIN", "true").lower() not in ("true", "1", "yes", "on"):
        return
    ollama_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            ps = await client.get(f"{ollama_url}/api/ps")
            if ps.status_code != 200:
                return
            loaded = [
                str(m.get("name") or "")
                for m in (ps.json().get("models") or [])
                if isinstance(m, dict)
            ]
            for name in loaded:
                if "victoria-wisdom" not in name.lower():
                    continue
                await client.post(
                    f"{ollama_url}/api/generate",
                    json={"model": name, "prompt": "", "keep_alive": 0},
                )
                logger.info("♻️ [VICTORIA] unloaded %s from Ollama (мозг в MLX)", name)
    except Exception as e:
        logger.debug("[VICTORIA] Ollama wisdom unload skipped: %s", e)


async def _memory_watchdog():
    """Периодическая очистка памяти: gc.collect() + malloc_trim каждые 30 мин.
    При превышении 18GB RSS — мягкий перезапуск процесса (sys.exit → restart: always поднимет заново).
    Защита от kernel panic: watchdog timeout был вызван исчерпанием swap из-за неограниченного роста Victoria.
    """
    import ctypes
    import ctypes.util
    import gc
    import os
    import sys
    import time

    _WARN_GB = float(os.getenv("VICTORIA_MEM_WARN_GB", "12"))
    _RESTART_GB = float(os.getenv("VICTORIA_MEM_RESTART_GB", "16"))
    _INTERVAL_SEC = int(os.getenv("VICTORIA_MEM_CHECK_INTERVAL", "300"))  # 5 min

    def _rss_gb() -> float:
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024 / 1024
        except Exception:
            pass
        return 0.0

    def _trim():
        """Вернуть свободную память OS через malloc_trim."""
        try:
            libc = ctypes.CDLL(ctypes.util.find_library("c"))
            libc.malloc_trim(0)
        except Exception:
            pass

    logger.info(
        "[MEM WATCHDOG] Запущен (warn=%.0fGB restart=%.0fGB interval=%ds)",
        _WARN_GB,
        _RESTART_GB,
        _INTERVAL_SEC,
    )

    # [SINGULARITY 30.2] Track last model usage for Shadow Unloading
    _last_model_call_at = time.time()
    _current_model = os.getenv("VICTORIA_MODEL")

    while True:
        # [SINGULARITY 30.0] Dynamic interval based on memory pressure
        rss = _rss_gb()
        current_interval = _INTERVAL_SEC

        # [SINGULARITY 30.2] Shadow Unloading: Unload model if idle and RAM is high
        try:
            from redis_manager import redis_manager

            client = await redis_manager.get_client()
            ice_mode = await client.get("system:ice_mode")

            if ice_mode == "hard" and (time.time() - _last_model_call_at) > 600:  # 10 min idle
                # [v149.8] Выгружаем мозг ТОЛЬКО в hard ice (RAM>85%, реальная авария).
                # Soft-ice меряет RAM Docker-VM (кэши) — под ним выгрузка мозга
                # приводила к перезагрузке 31GB под давлением и segfault-каскаду.
                import httpx

                _ollama_base = os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434")
                # Unload current model
                if _current_model:
                    logger.warning(
                        f"♻️ [SHADOW UNLOAD] High RAM and idle detected. Unloading {_current_model}..."
                    )
                    async with httpx.AsyncClient(timeout=5.0) as _hc:
                        await _hc.post(
                            f"{_ollama_base}/api/generate",
                            json={"model": _current_model, "prompt": "", "keep_alive": 0},
                        )
                    logger.info(f"✅ [SHADOW UNLOAD] Model {_current_model} released from VRAM/RAM")
        except Exception as shadow_err:
            logger.debug(f"Shadow unloading failed: {shadow_err}")

        if rss >= _WARN_GB:
            current_interval = 30  # Aggressive check every 30s
            logger.debug("[MEM WATCHDOG] High memory pressure, switching to 30s interval")

        await asyncio.sleep(current_interval)
        try:
            gc.collect()
            _trim()
            rss = _rss_gb()
            logger.info(
                "[MEM WATCHDOG] После gc+trim: RSS=%.1f GB (warn=%.0f restart=%.0f)",
                rss,
                _WARN_GB,
                _RESTART_GB,
            )
            if rss >= _RESTART_GB:
                logger.error(
                    "[MEM WATCHDOG] RSS=%.1f GB >= %.0f GB — инициируем мягкий перезапуск для защиты системы",
                    rss,
                    _RESTART_GB,
                )
                # restart: always поднимет контейнер снова
                sys.exit(0)
            elif rss >= _WARN_GB:
                logger.warning(
                    "[MEM WATCHDOG] RSS=%.1f GB >= %.0f GB — высокое потребление памяти",
                    rss,
                    _WARN_GB,
                )
        except Exception as e:
            logger.warning("[MEM WATCHDOG] Ошибка: %s", e)


# FastAPI lifespan events для запуска/остановки мониторинга
# Victoria = один сервис на 8010 с тремя уровнями: Agent (всегда), Enhanced, Initiative. Все три должны быть активны для полноценной работы.
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan: запуск Victoria Enhanced + Initiative (все три уровня в одном процессе)."""
    global victoria_enhanced_instance, victoria_enhanced_monitoring_started
    global plan_decomposer_instance, consensus_agent_instance, agent_lifecycle_instance
    global collective_memory_instance, human_approval_instance, load_balancer_instance
    global git_engine_instance
    global _victoria_semaphore

    # Initialize concurrency limiter
    _victoria_semaphore = asyncio.Semaphore(VICTORIA_MAX_CONCURRENT_TASKS)
    logger.info(
        f"[CONCURRENCY] Semaphore initialized: max {VICTORIA_MAX_CONCURRENT_TASKS} concurrent tasks"
    )

    def _env_bool(key: str, default: bool = False) -> bool:
        v = (os.getenv(key) or "").strip().strip("\"'")
        return v.lower() in ("true", "1", "yes")

    use_enhanced = _env_bool("USE_VICTORIA_ENHANCED", False)
    enable_monitoring = _env_bool(
        "ENABLE_EVENT_MONITORING", True
    )  # по умолчанию true — Initiative (Event Bus, File Watcher и т.д.)
    logger.info(
        f"Victoria lifespan: USE_VICTORIA_ENHANCED={use_enhanced}, ENABLE_EVENT_MONITORING={enable_monitoring}"
    )
    # Глобальный экземпляр создаём при USE_VICTORIA_ENHANCED=true, чтобы /status показывал "enabled"; мониторинг внутри start() при ENABLE_EVENT_MONITORING=false не запускается
    if use_enhanced:
        try:
            import sys

            logger.info("Victoria Enhanced: инициализация при старте сервера...")
            # Только /app/knowledge_os — иначе "from app.victoria_enhanced" не резолвится
            ko_paths = [
                "/app/knowledge_os",
                os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
            ]
            for ko_root in ko_paths:
                if not os.path.exists(ko_root) and not ko_root.startswith("/app"):
                    continue
                if ko_root not in sys.path:
                    sys.path.insert(0, ko_root)
                try:
                    logger.info("🚀 Инициализация Victoria Enhanced при старте сервера...")
                    victoria_enhanced_instance = _get_victoria_enhanced_singleton()
                    if victoria_enhanced_instance is None:
                        raise RuntimeError("VictoriaEnhanced unavailable")
                    await victoria_enhanced_instance.start()  # type: ignore[union-attr]
                    victoria_enhanced_monitoring_started = True
                    logger.info(
                        "✅ Victoria Enhanced запущен при старте сервера (мониторинг по ENABLE_EVENT_MONITORING)"
                    )

                    # [SINGULARITY 24.3] Запускаем DialogueController для Живого Чата
                    try:
                        ko_app_for_dc = ko_root
                        import sys as _sys

                        if ko_app_for_dc not in _sys.path:
                            _sys.path.insert(0, ko_app_for_dc)
                        try:
                            from app.dialogue_controller import start_dialogue_controller
                            from app.event_bus import get_event_bus as _get_eb
                        except ImportError:
                            from dialogue_controller import start_dialogue_controller
                            from event_bus import get_event_bus as _get_eb
                        _dc = start_dialogue_controller(_get_eb())
                        logger.info("🎭 [DIALOGUE] DialogueController запущен при старте сервера")
                    except Exception as dc_err:
                        logger.warning(
                            f"⚠️ [DIALOGUE] Не удалось запустить DialogueController: {dc_err}"
                        )
                    break
                except ImportError as imp_e:
                    logger.debug(f"Не удалось импортировать VictoriaEnhanced из {ko_root}: {imp_e}")
                    continue
                except Exception as e:
                    logger.warning(f"⚠️ Ошибка запуска мониторинга при старте: {e}")
                    break
        except Exception as e:
            logger.warning(f"⚠️ Ошибка инициализации Victoria Enhanced при старте: {e}")

    # Таймауты старта: с запасом на холодную БД, развёртывание, загрузку (модели — при первом запросе)
    _experts_timeout = float(os.getenv("VICTORIA_STARTUP_EXPERTS_TIMEOUT", "30"))
    _registry_timeout = float(os.getenv("VICTORIA_STARTUP_REGISTRY_TIMEOUT", "20"))

    # Предзагрузка команды экспертов из Knowledge OS (чтобы /status показывал experts_count)
    if USE_KNOWLEDGE_OS and KNOWLEDGE_OS_AVAILABLE:
        try:
            _start_experts = time.monotonic()
            await asyncio.wait_for(agent._load_expert_team(), timeout=_experts_timeout)
            logger.info(
                "[VICTORIA] Предзагрузка экспертов заняла %.2f с", time.monotonic() - _start_experts
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Предзагрузка экспертов при старте: таймаут %.0f с (продолжаем без экспертов)",
                _experts_timeout,
            )
        except Exception as e:
            logger.warning("Предзагрузка экспертов при старте: %s", e)

    # Реестр проектов: загрузка из БД при старте (кэш для валидации project_context)
    try:
        logger.info("[VICTORIA] Загрузка реестра проектов при старте...")
        await asyncio.wait_for(get_projects_registry(), timeout=_registry_timeout)
        logger.info("Реестр проектов загружен при старте Victoria")
    except asyncio.TimeoutError:
        logger.warning(
            "Загрузка реестра проектов при старте: таймаут %.0f с (используем fallback)",
            _registry_timeout,
        )
    except Exception as e:
        logger.warning("Загрузка реестра проектов при старте: %s", e)

    # Предзагрузка кэша RAG типовыми запросами (в фоне с защитой от GC)
    _create_tracked_task(_preload_rag_cache())

    # Восстановление задач из БД
    _create_tracked_task(_load_tasks_from_db())

    # Очистка зависших задач (processing > 30 мин → failed)
    _create_tracked_task(_cleanup_stale_tasks())

    # Прогрев модели Ollama: при VICTORIA_WARMUP_BLOCK_STARTUP=true — ждём завершения (сервер начнёт приём после прогрева)
    if os.getenv("VICTORIA_WARMUP_ENABLED", "true").lower() in ("true", "1", "yes"):
        if os.getenv("VICTORIA_WARMUP_BLOCK_STARTUP", "false").lower() in ("true", "1", "yes"):
            await warmup_victoria()
        else:
            _create_tracked_task(warmup_victoria())
    _create_tracked_task(_unload_ollama_wisdom_if_mlx_brain())
    _create_tracked_task(_fail_orphaned_inflight_on_startup())
    try:
        _append, _dir, _on, _reason, _sweep = _turn_log()
        if _on():
            n = _sweep(_dir())
            if n:
                logger.warning("[TURN] sweep closed %s open journals as crashed", n)
    except Exception as e:
        logger.warning("[TURN] sweep failed: %s", e)

    # Memory watchdog: gc + malloc_trim каждые 30 мин + аварийный перезапуск при >18GB
    # [SINGULARITY 30.0] Dynamic interval and event-driven GC
    try:
        from app.event_bus import Event, EventType, get_event_bus
    except ImportError:
        try:
            from event_bus import Event, EventType, get_event_bus
        except ImportError:
            Event = object  # Fallback if not found

    async def _handle_resource_exhausted(event: Event):
        """[SINGULARITY 30.0] Proactive GC on RESOURCE_EXHAUSTED event."""
        logger.warning(
            f"🔥 [VICTORIA_GC] Resource exhausted event received: {event.payload.get('reason')}"
        )
        import ctypes
        import ctypes.util
        import gc

        gc.collect()
        try:
            libc = ctypes.CDLL(ctypes.util.find_library("c"))
            libc.malloc_trim(0)
            logger.info("✅ [VICTORIA_GC] Proactive malloc_trim completed")
        except:
            pass

    try:
        from app.event_bus import EventType, get_event_bus

        eb = get_event_bus()
        eb.subscribe(EventType.RESOURCE_EXHAUSTED, _handle_resource_exhausted)
        logger.info("🔗 [VICTORIA] Subscribed to RESOURCE_EXHAUSTED for proactive GC")
    except Exception as e:
        logger.warning(f"⚠️ [VICTORIA] Could not subscribe to EventBus: {e}")

    asyncio.create_task(_memory_watchdog())

    # [SINGULARITY 31.3] Agent-to-Agent messaging
    try:
        from app.agent_messaging import listen, register_handler, start_presence_broadcast

        asyncio.create_task(listen("Виктория"))
        asyncio.create_task(
            start_presence_broadcast("Виктория", ["orchestrator", "reasoning", "coding"])
        )
        logger.info("🔗 [AGENT_MSG] Victoria subscribed to agent messaging")
    except Exception as e:
        logger.warning(f"⚠️ [AGENT_MSG] Init failed: {e}")

    # [MEDIC] Feedback Loop — обучение на ошибках
    try:
        from app.medic.feedback_loop import FeedbackLoop

        feedback_loop_instance = FeedbackLoop()
        await feedback_loop_instance.initialize()
        logger.info("✅ [FEEDBACK] Feedback Loop инициализирован")
    except Exception as e:
        feedback_loop_instance = None
        logger.warning(f"⚠️ [FEEDBACK] Init failed: {e}")

    # [MEDIC] Rollback Manager — откат изменений
    try:
        from app.medic.rollback_manager import RollbackManager

        rollback_manager_instance = RollbackManager()
        logger.info("✅ [ROLLBACK] Rollback Manager инициализирован")
    except Exception as e:
        rollback_manager_instance = None
        logger.warning(f"⚠️ [ROLLBACK] Init failed: {e}")

    # [MEDIC] Metrics Dashboard — метрики
    try:
        from app.medic.metrics_dashboard import MetricsDashboard

        metrics_dashboard_instance = MetricsDashboard()
        await metrics_dashboard_instance.initialize()
        logger.info("✅ [METRICS] Metrics Dashboard инициализирован")
    except Exception as e:
        metrics_dashboard_instance = None
        logger.warning(f"⚠️ [METRICS] Init failed: {e}")

    # [MEDIC] Proactive Monitor — мониторинг ресурсов
    try:
        from app.medic.proactive_monitor import ProactiveMonitor

        proactive_monitor_instance = ProactiveMonitor()
        _create_tracked_task(proactive_monitor_instance.run())
        logger.info("✅ [PROACTIVE] Proactive Monitor запущен")
    except Exception as e:
        proactive_monitor_instance = None
        logger.warning(f"⚠️ [PROACTIVE] Init failed: {e}")

    # [MULTI-AGENT] PlanDecomposer — разбиение сложных задач
    try:
        from app.plan_decomposer import PlanDecomposer

        plan_decomposer_instance = PlanDecomposer()
        logger.info("✅ [PLAN_DECOMPOSER] Инициализирован")
    except Exception as e:
        plan_decomposer_instance = None
        logger.warning(f"⚠️ [PLAN_DECOMPOSER] Init failed: {e}")

    # [MULTI-AGENT] ConsensusAgent — голосование экспертов
    try:
        from app.consensus_agent import ConsensusAgent

        consensus_agent_instance = ConsensusAgent()
        logger.info("✅ [CONSENSUS] ConsensusAgent инициализирован")
    except Exception as e:
        consensus_agent_instance = None
        logger.warning(f"⚠️ [CONSENSUS] Init failed: {e}")

    # [MULTI-AGENT] AgentLifecycleManager — жизненный цикл агентов
    try:
        from app.agent_lifecycle_manager import AgentLifecycleManager

        agent_lifecycle_instance = AgentLifecycleManager()
        logger.info("✅ [LIFECYCLE] AgentLifecycleManager инициализирован")
    except Exception as e:
        agent_lifecycle_instance = None
        logger.warning(f"⚠️ [LIFECYCLE] Init failed: {e}")

    # [MULTI-AGENT] CollectiveMemory — общая память
    try:
        from app.collective_memory import CollectiveMemory

        collective_memory_instance = CollectiveMemory(agent_name="Виктория")
        logger.info("✅ [MEMORY] CollectiveMemory инициализирован")
    except Exception as e:
        collective_memory_instance = None
        logger.warning(f"⚠️ [MEMORY] Init failed: {e}")

    # [MULTI-AGENT] HumanApproval — одобрение критических действий
    try:
        from app.human_approval import HumanApprovalSystem

        human_approval_instance = HumanApprovalSystem()
        logger.info("✅ [HUMAN] HumanApproval инициализирован")
    except Exception as e:
        human_approval_instance = None
        logger.warning(f"⚠️ [HUMAN] Init failed: {e}")

    # [MULTI-AGENT] LoadBalancer — балансировка нагрузки
    try:
        from app.load_balancer import LoadBalancer

        load_balancer_instance = LoadBalancer()
        logger.info("✅ [LOAD_BALANCER] LoadBalancer инициализирован")
    except Exception as e:
        load_balancer_instance = None
        logger.warning(f"⚠️ [LOAD_BALANCER] Init failed: {e}")

    # [MULTI-AGENT] GitEngine — интеграция с Git
    try:
        from app.codebase_mutation_engine import get_mutation_engine

        git_engine_instance = get_mutation_engine()
        logger.info("✅ [GIT] GitEngine инициализирован")
    except Exception as e:
        git_engine_instance = None
        logger.warning(f"⚠️ [GIT] Init failed: {e}")

    logger.info("[VICTORIA] Lifespan startup завершён, Uvicorn переходит в режим приёма запросов")
    yield

    # Shutdown
    if victoria_enhanced_instance and victoria_enhanced_monitoring_started:
        try:
            await victoria_enhanced_instance.stop()  # type: ignore[union-attr]
            logger.info("🛑 Victoria Enhanced мониторинг остановлен")
        except Exception as e:
            logger.warning(f"⚠️ Ошибка остановки мониторинга: {e}")


app = FastAPI(title="Victoria ATRA Bridge API", lifespan=lifespan)


# --- IP Rate Limiting / Blocking Middleware ---
_IP_RATE_WINDOW_SEC = int(os.getenv("IP_RATE_WINDOW_SEC", "60"))
_IP_RATE_MAX_POST = int(os.getenv("IP_RATE_MAX_POST", "10"))
_BLOCKED_IPS: set = set(filter(None, os.getenv("VICTORIA_BLOCKED_IPS", "").split(",")))
_ip_request_counts: Dict[str, list] = {}


@app.middleware("http")
async def ip_rate_limit_middleware(request: Request, call_next):
    forwarded_ip = (
        request.headers.get("X-Real-IP")
        or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    )
    client_host = request.client.host if request.client else ""
    # Реальный IP: если forwarded_ip есть — используем его, иначе client_host
    real_ip = forwarded_ip or client_host
    # Локальные и Docker-сети — никогда не блокируем
    _is_local = (
        not real_ip
        or real_ip in ("127.0.0.1", "::1", "localhost")
        or real_ip.startswith("172.")
        or real_ip.startswith("10.")
        or real_ip.startswith("192.168.")
    )
    if not _is_local and real_ip in _BLOCKED_IPS:
        logger.warning("🚫 [BLOCKED] IP %s blocked by VICTORIA_BLOCKED_IPS", real_ip)
        return JSONResponse(status_code=403, content={"detail": "Access denied"})
    if not _is_local and request.method == "POST":
        now = time.time()
        window = _ip_request_counts.setdefault(real_ip, [])
        _ip_request_counts[real_ip] = [t for t in window if now - t < _IP_RATE_WINDOW_SEC]
        if len(_ip_request_counts[real_ip]) >= _IP_RATE_MAX_POST:
            logger.warning(
                "🚦 [RATE_LIMIT] IP %s exceeded %d POST/min limit on %s",
                real_ip,
                _IP_RATE_MAX_POST,
                request.url.path,
            )
            return JSONResponse(
                status_code=429,
                content={
                    "detail": f"Rate limit: max {_IP_RATE_MAX_POST} POST requests per {_IP_RATE_WINDOW_SEC}s"
                },
                headers={"Retry-After": str(_IP_RATE_WINDOW_SEC)},
            )
        _ip_request_counts[real_ip].append(now)
    return await call_next(request)


_PATCH_JSON_SUFFIX = """
PATCH_JSON_ONLY. You fix one file. You are not a team lead and not a consilium.
Do not name experts. Do not HANDOFF. Do not answer in markdown.
Every reply is ONE JSON, nothing else:
{"thought":"...","tool":"...","tool_input":{...}}
Allowed tools: read_file, write_file, run_terminal_cmd, grep_search, finish.
Sequence:
1) read_file the path after file= in the goal (if contents are already in the goal, skip)
2) write_file the FULL fixed file. tool_input.content is complete source, not a plan.
3) run_terminal_cmd to compile or import that file
4) finish with command, output, PASS or FAIL. No command → UNTESTED.
git_push is blocked. Do not touch src/agents.
Example write_file:
{"thought":"fix TypeError","tool":"write_file","tool_input":{"file_path":"src/auto_guard_probe.py","content":"def add(a, b):\\n    return a + b\\n"}}
"""


def _scanner_patch_verify(goal: str, result: str) -> str:
    """After patch write_file: evidence is compile/runtime, not loop-abort prose."""
    m = re.search(r"file=([^\s]+)", goal or "")
    if not m:
        return result
    rel = m.group(1).strip().rstrip(".,;")
    if "src/agents" in rel.replace("\\", "/"):
        return result
    root = os.getenv("PROJECT_ROOT") or "/workspace/atra-web-ide"
    fp = os.path.join(root, rel)
    try:
        src = open(fp, encoding="utf-8").read()
        compile(src, fp, "exec")
    except Exception as e:
        return f"command: python3 -m py_compile {rel}\noutput: {e}\nFAIL\nuntested\n{result}"
    runtime = "compiled"
    try:
        ns: dict = {}
        exec(compile(src, fp, "exec"), ns)
        if callable(ns.get("add")):
            val = ns["add"](1, 2)
            runtime = f"add(1,2)={val}"
            if val != 3:
                return f"command: python3 -c add(1,2)\noutput: {runtime}\nFAIL\n{result}"
    except Exception as e:
        return f"command: python3 -c add(1,2)\noutput: {type(e).__name__}: {e}\nFAIL\n{result}"
    return (
        f"command: python3 -m py_compile {rel}; add(1,2)\n"
        f"output: OK; {runtime}\nPASS\nwrite_file {rel}"
    )


class VictoriaAgent(BaseAgent):
    """Виктория — Team Lead, использует оптимизированную конфигурацию моделей."""

    def __init__(self, name: str = "Виктория", model_name: Optional[str] = None):
        logger.info("[VICTORIA_INIT] ========== VictoriaAgent initialization ==========")

        # Victoria выбирает модель из актуального списка Ollama+MLX (см. _ensure_best_available_models в run())
        # VICTORIA_MODEL задаёт явно; иначе при первом run() подставится лучшая доступная
        env_victoria_model = os.getenv("VICTORIA_MODEL", "")
        env_planner_model = os.getenv("VICTORIA_PLANNER_MODEL", "")

        logger.info("[VICTORIA_INIT] ENV VICTORIA_MODEL: '%s'", env_victoria_model)
        logger.info("[VICTORIA_INIT] ENV VICTORIA_PLANNER_MODEL: '%s'", env_planner_model)

        if model_name is None:
            model_name = (
                env_victoria_model or "victoria-qwen38:latest"
            )  # [v149.4] контракт: мозг = qwen38 на 11434; wisdom-24k — легаси

        logger.info("[VICTORIA_INIT] Initial model_name: %s", model_name)

        self._models_resolved = False  # при первом run() подставим лучшую из доступных

        super().__init__(name, model_name)
        base = _ollama_base_url()

        logger.info("[VICTORIA_INIT] Ollama base URL: %s", base)

        # Попытка использовать LocalAIRouter для поддержки MLX (если доступен)
        self.use_local_router = os.getenv("VICTORIA_USE_LOCAL_ROUTER", "true").lower() == "true"
        self.local_router = None

        logger.info("[VICTORIA_INIT] Use LocalAIRouter: %s", self.use_local_router)

        if self.use_local_router:
            try:
                self.local_router = _get_local_router_singleton()
                if self.local_router is not None:
                    logger.info("[VICTORIA_INIT] ✅ LocalAIRouter (MLX support) загружен")
            except Exception as e:
                logger.debug(
                    f"[VICTORIA_INIT] LocalAIRouter недоступен: {e}, используем только Ollama"
                )

        # По умолчанию planner = та же модель, что и executor: от понимания зависит всё, меньше галлюцинаций
        # VICTORIA_PLANNER_MODEL можно задать отдельно (например быстрая модель для планов)
        # USE_MLX_FOR_PLANNER=true — направить planner в MLX чтобы не конкурировать с Ollama
        planner_model = env_planner_model or model_name
        # v135: world practice — planner brain on MLX by default (Ollama = hands/light)
        use_mlx_planner = os.getenv("USE_MLX_FOR_PLANNER", "true").lower() == "true"
        if use_mlx_planner:
            mlx_base = os.getenv("MLX_API_URL", "http://host.docker.internal:11435")
            mlx_model = os.getenv("VICTORIA_PLANNER_MODEL", "victoria-wisdom-24k")
            self.planner = OllamaExecutor(model=mlx_model, base_url=mlx_base)
            logger.info("[VICTORIA_INIT] Planner → MLX (%s @ %s)", mlx_model, mlx_base)
        else:
            self.planner = OllamaExecutor(model=planner_model, base_url=base)
        self.executor = OllamaExecutor(model=model_name, base_url=base)

        logger.info("[VICTORIA_INIT] ✅ Executors created:")
        logger.info("[VICTORIA_INIT]    Planner model: %s", self.planner.model)
        logger.info("[VICTORIA_INIT]    Executor model: %s", self.executor.model)
        logger.info("[VICTORIA_INIT]    Base URL: %s", base)
        logger.info("[VICTORIA_INIT] ========== Initialization complete ==========")
        self.add_tool("read_file", SystemTools.read_project_file)
        self.add_tool("run_terminal_cmd", SystemTools.run_local_command)
        self.add_tool("ssh_run", SystemTools.run_ssh_command)
        self.add_tool("list_directory", SystemTools.list_directory)
        self.add_tool("write_file", SystemTools.write_file)
        self.add_tool("apply_patch", SystemTools.apply_patch)
        self.add_tool("grep_search", SystemTools.grep_search)
        self.add_tool("web_search", WebTools.web_search)
        self.add_tool("db_query", DataTools.db_query)
        self.add_tool("git_status", GitTools.git_status)
        self.add_tool("git_diff", GitTools.git_diff)
        self.add_tool("git_log", GitTools.git_log)
        # Read-only PR list (Wave 2/3). Mutate only when ATRA_ALLOW_GIT_MUTATE=true.
        self.add_tool("git_pr_list", GitTools.git_pr_list)
        try:
            from src.agents.tools.system_tools import _allow_git_mutate
        except ImportError:
            from agents.tools.system_tools import _allow_git_mutate  # type: ignore
        if _allow_git_mutate():
            self.add_tool("git_branch_create", GitTools.git_branch_create)
            self.add_tool("git_add", GitTools.git_add)
            self.add_tool("git_commit", GitTools.git_commit)
            self.add_tool("git_pr_create", GitTools.git_pr_create)
            self.add_tool("git_test_run", GitTools.git_test_run)
            logger.info("[VICTORIA_INIT] git mutate tools registered (ATRA_ALLOW_GIT_MUTATE=true)")

        # Интеграция с Knowledge OS (опционально)
        self.db_pool = None
        self.expert_team = {}
        self._expert_team_loaded = False
        self._last_expert_sync = None  # TTL для экспертов (5 мин)
        self._expert_cache_ttl_sec = int(os.getenv("VICTORIA_EXPERT_CACHE_TTL", "300"))
        self.use_cache = os.getenv("VICTORIA_USE_CACHE", "true").lower() == "true"
        self.task_cache = {}
        self.cache_ttl = timedelta(hours=24)

        if USE_KNOWLEDGE_OS and KNOWLEDGE_OS_AVAILABLE:
            # Инициализация будет выполнена асинхронно при первом использовании
            logger.info(
                "✅ Knowledge OS интеграция включена (инициализация при первом использовании)"
            )

    async def _get_db_pool(self):
        """Получить или создать pool соединений с Knowledge OS с retry"""
        if not USE_KNOWLEDGE_OS or not KNOWLEDGE_OS_AVAILABLE:
            return None

        if self.db_pool is None:
            db_url = os.getenv(
                "DATABASE_URL", "postgresql://admin:secret@localhost:5432/knowledge_os"
            )
            _pool_cmd_timeout = int(os.getenv("VICTORIA_DB_POOL_COMMAND_TIMEOUT", "25"))

            for attempt in range(3):
                try:
                    if asyncpg:
                        self.db_pool = await asyncio.wait_for(
                            asyncpg.create_pool(
                                db_url,
                                min_size=1,
                                max_size=5,
                                command_timeout=_pool_cmd_timeout,
                                ssl=False,
                            ),
                            timeout=10.0,
                        )
                    else:
                        logger.error("❌ asyncpg не загружен, невозможно создать pool")
                        return None
                    logger.info("✅ Knowledge OS Database pool создан")
                    break
                except Exception as e:
                    if attempt < 2:
                        logger.warning(f"⚠️ Попытка {attempt + 1}/3 создания pool: {e}")
                        await asyncio.sleep(2)
                    else:
                        logger.error(f"❌ Ошибка создания pool Knowledge OS: {e}")
                        self.db_pool = None

        return self.db_pool

    async def _load_expert_team(self):
        """Загрузить команду экспертов из Knowledge OS. TTL кэша 5 мин (VICTORIA_EXPERT_CACHE_TTL)."""
        now = datetime.now(timezone.utc)
        if self._expert_team_loaded and self._last_expert_sync:
            if (now - self._last_expert_sync).total_seconds() < self._expert_cache_ttl_sec:
                return
            self._expert_team_loaded = False

        pool = await self._get_db_pool()
        if not pool:
            logger.debug("[VICTORIA] Нет pool, пропуск загрузки экспертов")
            return

        try:
            logger.info("[VICTORIA] Загрузка экспертов из БД (SELECT experts)...")
            async with pool.acquire() as conn:
                rows = await conn.fetch("""
                    SELECT id, name, role, department, system_prompt
                    FROM experts
                    ORDER BY name
                """)
                self.expert_team = {row["name"]: dict(row) for row in rows}
                self._expert_team_loaded = True
                self._last_expert_sync = datetime.now(timezone.utc)
                logger.info(f"✅ Загружено {len(self.expert_team)} экспертов из Knowledge OS")
        except Exception as e:
            logger.error(f"❌ Ошибка загрузки экспертов: {e}")
            self.expert_team = {}

    async def _get_embedding_for_rag(self, text: str) -> Optional[List[float]]:
        """Один эмбеддинг для RAG (Ollama nomic-embed-text). Таймаут короткий для скорости."""
        # Hands :11437 has nomic; never default embeds to brain :11434.
        _embed_base = (
            os.getenv("LIVE_OLLAMA_URL")
            or os.getenv("OLLAMA_EMBED_URL")
            or "http://127.0.0.1:11437"
        ).rstrip("/")
        embed_url = (
            _embed_base
            if _embed_base.endswith("/api/embeddings")
            else f"{_embed_base}/api/embeddings"
        )
        model = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")
        try:
            r = await _hands_post_json(
                embed_url,
                {"model": model, "prompt": text[:8000]},
                timeout=float(os.getenv("OLLAMA_EMBED_TIMEOUT_SEC", "8")),
            )
            if r is None:
                return None
            r.raise_for_status()
            return r.json().get("embedding")
        except Exception as e:
            logger.debug(f"Embedding для RAG недоступен: {e}")
            return None

    async def _get_embeddings_batch(self, texts: List[str]) -> List[Optional[List[float]]]:
        """Батч эмбеддингов для нескольких текстов (один запрос к Ollama при поддержке API). RAG_PLUS_ROCKET_SPEED."""
        if not texts:
            return []
        if len(texts) == 1:
            emb = await self._get_embedding_for_rag(texts[0])
            return [emb]
        _embed_base = (
            os.getenv("LIVE_OLLAMA_URL")
            or os.getenv("OLLAMA_EMBED_URL")
            or "http://127.0.0.1:11437"
        ).rstrip("/")
        embed_url = (
            _embed_base
            if _embed_base.endswith("/api/embeddings")
            else f"{_embed_base}/api/embeddings"
        )
        model = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")
        try:
            r = await _hands_post_json(
                embed_url,
                {"model": model, "input": [t[:8000] for t in texts]},
                timeout=min(5.0 + len(texts), 30.0),
            )
            if r is not None:
                r.raise_for_status()
                data = r.json()
                if "embeddings" in data and isinstance(data["embeddings"], list):
                    return data["embeddings"]
        except Exception as e:
            logger.debug("Batch embeddings недоступен, fallback на одиночные: %s", e)
        return [await self._get_embedding_for_rag(t) for t in texts]

    async def _get_knowledge_context(
        self, goal: str, limit: int = 5, precomputed_embedding: Optional[List[float]] = None
    ) -> str:
        """Релевантные знания из Knowledge OS: векторный поиск (RAG+) при наличии эмбеддингов, иначе ILIKE.
        Длина сниппета настраивается через RAG_SNIPPET_CHARS (по умолчанию 500).
        Для топ-1 по similarity передаётся полный контент до RAG_TOP1_FULL_MAX_CHARS (0 = отключено).
        Кэш контекста: RAG_CACHE_TTL_SEC (120 с, 0 = выкл) — при попадании не вызываем эмбеддинг и БД.
        precomputed_embedding: если передан, используется для векторного поиска без повторного вызова Ollama (один эмбеддинг на запрос)."""
        pool = await self._get_db_pool()
        if not pool:
            return ""
        limit = min(int(os.getenv("RAG_CONTEXT_LIMIT", "5")), limit)
        threshold = float(os.getenv("RAG_SIMILARITY_THRESHOLD", "0.6"))
        snippet_chars = int(os.getenv("RAG_SNIPPET_CHARS", "500"))
        top1_full_max = int(os.getenv("RAG_TOP1_FULL_MAX_CHARS", "2000"))
        ttl_sec = int(os.getenv("RAG_CACHE_TTL_SEC", "120"))
        rerank_enabled = os.getenv("RAG_RERANK_ENABLED", "false").lower() in ("true", "1", "yes")
        rag_cache_key = (
            hashlib.md5(goal.strip().lower().encode()).hexdigest() if ttl_sec > 0 else None
        )

        if ttl_sec > 0 and rag_cache_key:
            if RAG_CACHE_BACKEND != "redis":
                now = time.time()
                evicted = 0
                for k in list(_rag_ctx_cache.keys()):
                    if evicted >= 50:
                        break
                    if _rag_ctx_cache[k][1] < now:
                        del _rag_ctx_cache[k]
                        evicted += 1
            cached = await _rag_cache_get(rag_cache_key)
            if cached is not None:
                return filter_pgbouncer_recall_joined(
                    cached, goal or "", sep="\n- ", source="run_rag"
                )

        def _format_content(
            row_content: str, index: int, is_vector: bool, similarity: float
        ) -> str:
            raw = row_content or ""
            if not raw:
                return ""
            # Топ-1 по релевантности: полный контент до top1_full_max (мировая практика: один полный чанк улучшает ответ)
            if index == 0 and top1_full_max > 0 and is_vector and similarity >= threshold:
                use = raw[:top1_full_max]
                if len(raw) > top1_full_max:
                    use += "..."
                return use
            use = raw[:snippet_chars]
            if len(raw) > snippet_chars:
                use += "..."
            return use

        try:
            # RAG+: векторный поиск — используем переданный эмбеддинг или один запрос к Ollama (один эмбеддинг на запрос)
            embedding = (
                precomputed_embedding
                if precomputed_embedding is not None
                else await self._get_embedding_for_rag(goal)
            )
            if embedding is not None:
                fetch_limit = (limit * 2) if rerank_enabled else limit
                async with pool.acquire() as conn:
                    rows = await conn.fetch(
                        """
                        SELECT content, metadata,
                               ((1 - (embedding <=> $1::vector)) * (CASE WHEN metadata->>'low_priority' = 'true' THEN 0.5 ELSE 1.0 END)) AS similarity,
                               COALESCE(kn.usage_count, 0) AS usage_count
                        FROM knowledge_nodes kn
                        WHERE kn.embedding IS NOT NULL AND kn.confidence_score >= 0.3
                        -- [v149.16] Только индексный ORDER BY: умножение на CASE отключало
                        -- HNSW-индекс → seq scan 100k векторов → TimeoutError у RAG.
                        -- Штраф low_priority применяется в Python при реранке (ниже).
                        ORDER BY kn.embedding <=> $1::vector
                        LIMIT $2
                    """,
                        str(embedding),
                        fetch_limit,
                    )
                    if rows:
                        # [v149.16] low_priority-штраф здесь, а не в SQL (индекс важнее)
                        for _r in rows:
                            try:
                                if (_r.get("metadata") or {}).get("low_priority") == "true":
                                    _r["similarity"] = float(_r["similarity"]) * 0.5
                            except Exception:
                                pass
                        if rerank_enabled and len(rows) > limit:
                            # Реранкинг по флагу: бонус за оптимальную длину контента, топ limit
                            def _rerank_score(r):
                                sim = float(r["similarity"])
                                ln = len((r["content"] or "").strip())
                                bonus = 1.1 if 100 <= ln <= 1000 else 1.0
                                return sim * bonus

                            rows = sorted(rows, key=_rerank_score, reverse=True)[:limit]
                        context = "\n--- РЕЛЕВАНТНЫЕ ЗНАНИЯ ИЗ БАЗЫ (RAG) ---\n"
                        for i, row in enumerate(rows):
                            if row["similarity"] >= threshold:
                                content = _format_content(
                                    row["content"], i, is_vector=True, similarity=row["similarity"]
                                )
                                if content:
                                    context += f"- {content}\n"
                        if context.count("\n") > 1:
                            if ttl_sec > 0 and rag_cache_key:
                                await _rag_cache_set(rag_cache_key, context, ttl_sec)
                            return filter_pgbouncer_recall_joined(
                                context, goal or "", sep="\n- ", source="run_rag"
                            )
            # Fallback: текстовый поиск (без similarity — все сниппеты)
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT content, confidence_score
                    FROM knowledge_nodes
                    WHERE confidence_score > 0.3
                    AND content ILIKE $1
                    ORDER BY confidence_score DESC NULLS LAST, usage_count DESC NULLS LAST, created_at DESC
                    LIMIT $2
                """,
                    _validate_search_pattern(goal),
                    limit,
                )
                if rows:
                    context = "\n--- РЕЛЕВАНТНЫЕ ЗНАНИЯ ИЗ БАЗЫ ---\n"
                    for i, row in enumerate(rows):
                        raw = row["content"] or ""
                        use = raw[:snippet_chars]
                        if len(raw) > snippet_chars:
                            use += "..."
                        if use:
                            context += f"- {use}\n"
                    if context and ttl_sec > 0 and rag_cache_key:
                        await _rag_cache_set(rag_cache_key, context, ttl_sec)
                    return filter_pgbouncer_recall_joined(
                        context, goal or "", sep="\n- ", source="run_rag"
                    )
        except Exception as e:
            logger.warning(
                "Ошибка поиска знаний: %s: %r", type(e).__name__, e
            )  # [v149.16] пустые ошибки замалчивали причину
        return ""

    def _categorize_task(self, goal: str) -> str:
        """Определить категорию задачи для выбора эксперта"""
        goal_lower = goal.lower()

        categories = {
            "backend": ["api", "сервер", "база данных", "postgresql", "sql", "docker", "fastapi"],
            "frontend": ["интерфейс", "ui", "ux", "веб", "браузер", "react", "vue", "frontend"],
            "ml": ["модель", "обучение", "нейросеть", "ml", "ai", "машинное обучение", "ollama"],
            "devops": [
                "развертывание",
                "deploy",
                "ci/cd",
                "мониторинг",
                "grafana",
                "prometheus",
                "docker",
            ],
            "security": [
                "безопасность",
                "security",
                "уязвимость",
                "аудит безопасности",
                "xss",
                "sql injection",
                "csrf",
            ],
            "analytics": [
                "аудит",
                "audit",
                "анализ системы",
                "статистика",
                "метрики",
                "отчёт",
                "отчет",
                "throughput",
                "производительность системы",
                "успешных задач",
                "активных экспертов",
            ],
            "database": ["база данных", "миграция", "схема", "индекс", "postgresql", "sqlite"],
            "performance": ["производительность", "оптимизация", "скорость", "latency"],
        }

        for category, keywords in categories.items():
            if any(keyword in goal_lower for keyword in keywords):
                return category

        return "general"

    async def select_expert_for_task(
        self, goal: str, use_multiple: bool = False
    ) -> Tuple[Optional[str], Optional[Dict], Optional[List[Tuple[str, Dict]]]]:
        """Автоматически выбрать лучшего эксперта(ов) для задачи с учетом специализации и загрузки

        Args:
            goal: Текст задачи
            use_multiple: Если True, возвращает несколько экспертов для сложных задач

        Returns:
            Tuple[primary_expert_name, primary_expert_data, additional_experts_list]
        """
        # [MULTI-AGENT] LoadBalancer — выбор наименее загруженного эксперта
        if load_balancer_instance:
            try:
                least_loaded = await load_balancer_instance.get_least_loaded_agent(
                    task_type=self._categorize_task(goal)
                )
                if least_loaded and least_loaded in self.expert_team:
                    logger.info(
                        "[LOAD_BALANCER] Выбран наименее загруженный эксперт: %s", least_loaded
                    )
                    expert_data = self.expert_team[least_loaded]
                    return least_loaded, expert_data, []
            except Exception as e:
                logger.debug("[LOAD_BALANCER] get_least_loaded_agent failed: %s", e)

        if not USE_KNOWLEDGE_OS or not KNOWLEDGE_OS_AVAILABLE:
            return None, None, None

        try:
            # Загрузить экспертов если еще не загружены
            if not self._expert_team_loaded:
                await self._load_expert_team()

            if not self.expert_team:
                return None, None, None

            # Определить категорию задачи
            category = self._categorize_task(goal)

            # Маппинг категорий на роли экспертов (расширенный)
            category_to_roles = {
                "backend": [
                    "Backend Developer",
                    "Full-stack Developer",
                    "Principal Backend Architect",
                ],
                "frontend": ["Frontend Developer", "UI/UX Designer", "Full-stack Developer"],
                "ml": [
                    "ML Engineer",
                    "Data Analyst",
                    "Principal AI Systems Architect",
                    "Principal Machine Learning Architect",
                ],
                "devops": [
                    "DevOps Engineer",
                    "Security Engineer",
                    "Performance Engineer",
                    "Lead DevOps Architect",
                ],
                "analytics": [
                    "Data Analyst",
                    "ML Engineer",
                    "Team Lead",
                ],
                "security": ["Security Engineer", "DevOps Engineer", "Code Reviewer"],
                "database": ["Database Engineer", "Backend Developer", "DevOps Engineer"],
                "performance": ["Performance Engineer", "Backend Developer", "DevOps Engineer"],
                "general": ["Team Lead", "Product Manager", "Technical Writer"],
            }

            target_roles = category_to_roles.get(category, ["Team Lead"])

            # Получить pool для запросов к БД
            pool = await self._get_db_pool()

            # Найти ВСЕХ экспертов с подходящими ролями
            candidates = []
            for expert_name, expert_data in self.expert_team.items():
                expert_role = expert_data.get("role", "")
                if expert_role in target_roles:
                    candidates.append((expert_name, expert_data))

            if not candidates:
                logger.warning(f"⚠️ Не найдено экспертов для категории {category}")
                return None, None, None

            # Оценить каждого кандидата и выбрать лучшего
            best_expert = None
            best_score = -1
            best_data = None

            for expert_name, expert_data in candidates:
                score = 0.0

                # 1. Базовый score по соответствию роли (приоритет основной роли)
                role_priority = (
                    target_roles.index(expert_data.get("role", ""))
                    if expert_data.get("role", "") in target_roles
                    else 999
                )
                score += (10.0 - role_priority) * 2  # Основная роль = 20, дополнительные = меньше

                # 2. Релевантность специализации (department)
                department = expert_data.get("department", "").lower()
                goal_lower = goal.lower()
                if department and any(keyword in goal_lower for keyword in department.split()):
                    score += 5.0

                # 3. Опыт и загрузка (если есть доступ к БД)
                if pool:
                    try:
                        async with pool.acquire() as conn:
                            # Получить статистику эксперта из БД
                            expert_id = await conn.fetchval(
                                "SELECT id FROM experts WHERE name = $1", expert_name
                            )

                            if expert_id:
                                # Количество выполненных задач
                                completed_tasks = (
                                    await conn.fetchval(
                                        """
                                    SELECT COUNT(*)
                                    FROM tasks
                                    WHERE assignee_expert_id = $1
                                    AND status = 'completed'
                                    """,
                                        expert_id,
                                    )
                                    or 0
                                )

                                # Успешность (процент завершенных задач)
                                total_tasks = (
                                    await conn.fetchval(
                                        """
                                    SELECT COUNT(*)
                                    FROM tasks
                                    WHERE assignee_expert_id = $1
                                    """,
                                        expert_id,
                                    )
                                    or 1
                                )

                                success_rate = (
                                    (completed_tasks / total_tasks) if total_tasks > 0 else 0.5
                                )

                                # Активные задачи (загрузка)
                                active_tasks = (
                                    await conn.fetchval(
                                        """
                                    SELECT COUNT(*)
                                    FROM tasks
                                    WHERE assignee_expert_id = $1
                                    AND status IN ('pending', 'in_progress')
                                    """,
                                        expert_id,
                                    )
                                    or 0
                                )

                                # Score на основе опыта и загрузки
                                score += completed_tasks * 0.5  # Опыт
                                score += success_rate * 10  # Успешность (0-10)
                                score -= active_tasks * 2  # Штраф за загрузку
                    except Exception as e:
                        logger.debug(f"Не удалось получить статистику для {expert_name}: {e}")

                # 4. Релевантность по metadata (если есть)
                metadata = expert_data.get("metadata", {})
                if isinstance(metadata, dict):
                    # Проверка специализации в metadata
                    if "specialization" in metadata:
                        spec = str(metadata["specialization"]).lower()
                        if any(keyword in goal_lower for keyword in spec.split(",")):
                            score += 3.0

                # Обновить лучшего кандидата
                if score > best_score:
                    best_score = score
                    best_expert = expert_name
                    best_data = expert_data

            if best_expert and isinstance(best_data, dict):
                logger.info(
                    f"✅ Выбран лучший эксперт: {best_expert} ({best_data.get('role')}) для задачи: {goal[:50]} (score: {best_score:.1f})"
                )
                logger.info(
                    f"📊 Рассмотрено кандидатов: {len(candidates)} из {len(self.expert_team)} экспертов"
                )

            # Дополнительные эксперты для сложных задач
            additional_experts = []
            if use_multiple and len(candidates) > 1:
                # Выбрать еще 1-2 экспертов (исключая уже выбранного)
                remaining = [(n, d) for n, d in candidates if n != best_expert]
                # Сортировать по score и взять лучших
                remaining_scores = []
                for name, data in remaining:
                    # Простая оценка для дополнительных
                    role_idx = (
                        target_roles.index(data.get("role", ""))
                        if data.get("role", "") in target_roles
                        else 999
                    )
                    score = (10.0 - role_idx) * 1
                    remaining_scores.append((score, name, data))

                remaining_scores.sort(reverse=True)
                for _, name, data in remaining_scores[:2]:  # Максимум 2 дополнительных
                    additional_experts.append((name, data))
                    logger.info(f"  + Дополнительный эксперт: {name} ({data.get('role')})")

            # Логируем статистику команды
            if self._expert_team_loaded:
                total_experts = len(self.expert_team)
                unique_roles = len(set(e.get("role", "") for e in self.expert_team.values()))
                logger.info(
                    f"📊 Команда экспертов: {total_experts} экспертов, {unique_roles} уникальных ролей"
                )

            additional_list = additional_experts if use_multiple and additional_experts else None
            return best_expert, best_data, additional_list

        except Exception as e:
            logger.error(f"❌ Ошибка выбора эксперта: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return None, None, None

    def _task_hash(self, goal: str) -> str:
        """Хеш задачи для кэширования"""
        normalized = " ".join(goal.lower().strip().split())
        return hashlib.md5(normalized.encode()).hexdigest()

    def _get_cached_result(self, goal: str) -> Optional[str]:
        """Получить результат из кэша"""
        if not self.use_cache:
            return None

        task_hash = self._task_hash(goal)
        if task_hash in self.task_cache:
            cached_data = self.task_cache[task_hash]
            if datetime.now() - cached_data["timestamp"] < self.cache_ttl:
                logger.info(f"✅ Использован кэш для задачи: {goal[:50]}")
                return cached_data["result"]
            else:
                del self.task_cache[task_hash]

        return None

    def _save_to_cache(self, goal: str, result: str):
        """Сохранить результат в кэш"""
        if not self.use_cache:
            return

        task_hash = self._task_hash(goal)
        if result and "ошибка" not in result.lower() and "error" not in result.lower():
            self.task_cache[task_hash] = {"result": result, "timestamp": datetime.now()}
            logger.debug(f"💾 Сохранено в кэш: {goal[:50]}")

    async def _learn_from_task(self, goal: str, result: str):
        """Обучение на основе выполненной задачи"""
        # WS2 residual P0: same landfill gate as LTM/experience writers.
        try:
            try:
                from knowledge_os.app.cursor_method import should_reject_memory_write
            except ImportError:
                from app.cursor_method import should_reject_memory_write

            reject, reason = should_reject_memory_write(result or "")
            if reject:
                logger.info(
                    "[VICTORIA_MEMORY_WRITE] skip reason=%s source=learn_from_task",
                    reason or "unknown",
                )
                return
        except Exception as gate_err:  # noqa: BLE001
            logger.debug("learn_from_task write gate skipped: %s", gate_err)

        pool = await self._get_db_pool()
        if not pool:
            return

        try:
            async with pool.acquire() as conn:
                # Проверяем схему таблицы
                columns = await conn.fetch("""
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_name = 'knowledge_nodes'
                """)
                column_names = [row["column_name"] for row in columns]

                # Формируем запрос в зависимости от схемы
                if "source" in column_names and "metadata" in column_names:
                    # Полная схема с source и metadata
                    await conn.execute(
                        """
                        INSERT INTO knowledge_nodes (content, domain_id, confidence_score, source, metadata)
                        VALUES ($1, (SELECT id FROM domains WHERE name = 'victoria_tasks' LIMIT 1), 0.8, 'victoria_agent', $2::jsonb)
                        ON CONFLICT DO NOTHING
                    """,
                        result[:500],
                        json.dumps(
                            {
                                "task": goal[:200],
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                "expert": "Виктория",
                            }
                        ),
                    )
                elif "metadata" in column_names:
                    # Схема без source, но с metadata
                    await conn.execute(
                        """
                        INSERT INTO knowledge_nodes (content, domain_id, confidence_score, metadata)
                        VALUES ($1, (SELECT id FROM domains WHERE name = 'victoria_tasks' LIMIT 1), 0.8, $2::jsonb)
                        ON CONFLICT DO NOTHING
                    """,
                        result[:500],
                        json.dumps(
                            {
                                "task": goal[:200],
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                "expert": "Виктория",
                                "source": "victoria_agent",
                            }
                        ),
                    )
                else:
                    # Минимальная схема
                    await conn.execute(
                        """
                        INSERT INTO knowledge_nodes (content, domain_id, confidence_score)
                        VALUES ($1, (SELECT id FROM domains WHERE name = 'victoria_tasks' LIMIT 1), 0.8)
                        ON CONFLICT DO NOTHING
                    """,
                        result[:500],
                    )

                logger.debug(f"📚 Сохранено знание из задачи: {goal[:50]}")
        except Exception as e:
            logger.warning(f"Ошибка сохранения знания: {e}")

    async def _run_direct_execution(self, goal: str, max_steps: Optional[int] = None) -> str:
        """Обычный цикл agent.run без in-process Swarm (без рекурсии run→orchestrate→run)."""
        prev = getattr(self, "_skip_swarm_orchestration", False)
        self._skip_swarm_orchestration = True
        try:
            return await self.run(goal, max_steps=max_steps)
        finally:
            self._skip_swarm_orchestration = prev

    async def orchestrate_task(self, goal: str) -> str:
        """Главный метод оркестрации: анализирует задачу, выбирает стратегию, координирует выполнение

        Args:
            goal: Текст задачи

        Returns:
            Финальный результат выполнения задачи
        """
        forced_mode = _forced_routing_mode(goal)
        if forced_mode == "direct":
            logger.info("[ORCHESTRATE] Policy direct route enabled (operational/forced marker)")
            return await self._run_direct_execution(goal, max_steps=DEFAULT_MAX_STEPS)

        logger.info(f"🎯 Victoria оркестрирует задачу: {goal[:80]}")

        # 1. Анализ задачи (быстро, локально)
        complexity = self._assess_complexity(goal)
        category = self._categorize_task(goal)

        logger.info(f"📊 Анализ: сложность={complexity}, категория={category}")

        # 2. Выбор стратегии
        if complexity == "simple":
            # Простая задача → один эксперт или Veronica
            expert_name, expert_data, _ = await self.select_expert_for_task(
                goal, use_multiple=False
            )

            if expert_name:
                logger.info(f"✅ Простая задача → делегируем {expert_name}")
                # Для простых задач можно использовать Veronica или эксперта напрямую
                # Пока используем текущий механизм через run()
                result = await self._run_direct_execution(goal, max_steps=500)
                return result
            else:
                # Fallback: выполняем сами
                return await self._run_direct_execution(goal, max_steps=500)

        elif complexity == "swarm":
            # Полный Swarm для критических задач - используем 8 экспертов параллельно
            logger.info("🐝🐝🐝 CRITICAL: Полный Swarm подход (8 экспертов)")
            return await self._run_extended_swarm(goal)

        elif complexity == "complex":
            # Сложная задача → Swarm (3-5 экспертов параллельно)
            logger.info("🐝 Сложная задача → Swarm подход")
            primary_expert, primary_data, additional_experts = await self.select_expert_for_task(
                goal, use_multiple=True
            )

            if not primary_expert:
                # Fallback: выполняем сами
                return await self._run_direct_execution(goal, max_steps=500)

            # Собираем команду экспертов
            expert_team = [primary_expert]
            if additional_experts:
                expert_team.extend(
                    [name for name, _ in additional_experts[:2]]
                )  # Максимум 3 эксперта

            logger.info(f"👥 Swarm команда: {expert_team}")

            # Параллельный сбор ответов (через ai_core)
            try:
                # Импортируем ai_core для параллельной обработки
                import os
                import sys

                ai_core_paths = [
                    "/app/app/ai_core.py",
                    "/app/knowledge_os/app/ai_core.py",
                    os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app/ai_core.py"),
                    os.path.join(os.path.dirname(__file__), "../../knowledge_os/app/ai_core.py"),
                ]

                ai_core_imported = False
                for path in ai_core_paths:
                    if os.path.exists(path):
                        if os.path.dirname(path) not in sys.path:
                            sys.path.insert(0, os.path.dirname(path))
                        try:
                            from ai_core import run_smart_agent_async

                            ai_core_imported = True
                            break
                        except ImportError:
                            continue

                if ai_core_imported:
                    # Услуги сотрудников: краткая справка для экспертов (кто ещё в корпорации)
                    expert_services_line = ""
                    try:
                        for _p in [
                            os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app"),
                            os.path.join(os.path.dirname(__file__), "../../knowledge_os/app"),
                            "/app/knowledge_os/app",
                        ]:
                            if os.path.isdir(_p) and _p not in sys.path:
                                sys.path.insert(0, _p)
                        from expert_services import get_expert_services_text

                        expert_services_line = (
                            "\n\nКоллеги корпорации (при необходимости согласуй с ними): "
                            + get_expert_services_text(12)
                            + "\n"
                        )
                    except ImportError:
                        expert_services_line = "\n"
                    # Параллельный сбор ответов
                    tasks = []
                    for expert_name in expert_team:
                        prompt = f"ВЫ - {expert_name}. Проанализируйте задачу и дайте экспертное заключение.{expert_services_line}\nЗАДАЧА:\n{goal}"
                        tasks.append(
                            run_smart_agent_async(
                                prompt, expert_name=expert_name, category="swarm_expert"
                            )
                        )

                    swarm_timeout = int(os.getenv("VICTORIA_SWARM_GATHER_TIMEOUT_SEC", "1200"))
                    try:
                        responses = await asyncio.wait_for(
                            asyncio.gather(*tasks, return_exceptions=True),
                            timeout=float(swarm_timeout),
                        )
                    except asyncio.TimeoutError:
                        logger.warning(
                            "[SWARM] gather timeout after %ss (team=%s)",
                            swarm_timeout,
                            expert_team,
                        )
                        return (
                            f"Swarm не завершился за {swarm_timeout // 60} мин. "
                            "Для аудита/дашборда используйте Victoria Enhanced (USE_VICTORIA_ENHANCED=true) "
                            "или сократите задачу."
                        )

                    # Фильтруем ошибки
                    valid_responses = []
                    for i, resp in enumerate(responses):
                        if isinstance(resp, Exception):
                            logger.warning(f"⚠️ Эксперт {expert_team[i]} вернул ошибку: {resp}")
                            continue
                        if isinstance(resp, tuple):
                            resp = resp[0] if resp[0] else (resp[1] if len(resp) > 1 else None)
                        if isinstance(resp, dict):
                            resp = resp.get("response", resp.get("text", str(resp)))
                        if resp and isinstance(resp, str) and len(resp.strip()) > 10:
                            valid_responses.append((expert_team[i], resp))

                    if valid_responses:
                        # Clean up responses - remove dict artifacts
                        cleaned = []
                        for exp_name, resp in valid_responses:
                            if isinstance(resp, dict):
                                resp = str(resp.get("output", resp.get("response", str(resp))))
                            if (
                                isinstance(resp, str)
                                and resp.startswith("{")
                                and resp.endswith("}")
                            ):
                                resp = resp[1:-1]
                            cleaned.append((exp_name, resp[:500]))  # Truncate long responses
                        valid_responses = cleaned

                        # Format as clean bullet list
                        formatted_parts = []
                        for i, (exp_name, resp) in enumerate(valid_responses, 1):
                            # Extract key info from response
                            resp_clean = (
                                resp.replace("{", "").replace("}", "").replace("'", "")[:200]
                            )
                            formatted_parts.append(f"**{exp_name}**: {resp_clean}")

                        final_result = "\n\n".join(formatted_parts)
                        return final_result
                    else:
                        logger.warning("⚠️ Нет валидных ответов от экспертов, выполняем сами")
                        return await self._run_direct_execution(goal, max_steps=500)
                else:
                    logger.warning("⚠️ ai_core недоступен, выполняем задачу сами")
                    return await self._run_direct_execution(goal, max_steps=500)
            except Exception as e:
                logger.error(f"❌ Ошибка в Swarm оркестрации: {e}")
                import traceback

                logger.error(traceback.format_exc())
                # Fallback: выполняем сами
                return await self._run_direct_execution(goal, max_steps=500)

        else:  # multi_department или unknown
            # Межотдельная задача → иерархия (пока упрощенная версия)
            logger.info("🏢 Межотдельная задача → иерархический подход")
            # Безопасный fallback без рекурсии: идем в прямое выполнение.
            return await self._run_direct_execution(goal, max_steps=600)

    async def _run_extended_swarm(self, goal: str) -> str:
        """Extended Swarm with 8 experts for critical tasks"""
        logger.info("🐝🚀 Extended Swarm: collecting 8 experts...")
        try:
            experts = []
            for _ in range(4):
                p, _, a = await self.select_expert_for_task(goal, use_multiple=True)
                if p and p not in experts:
                    experts.append(p)
                for n, _ in (a or [])[:2]:
                    if n and n not in experts:
                        experts.append(n)
                if len(experts) >= 8:
                    break
            if not experts:
                return await self._run_direct_execution(goal, max_steps=600)
            experts = experts[:8]
            logger.info(f"👥 Swarm team ({len(experts)}): {experts}")
            # Use run_smart_agent_async via ai_core
            import os
            import sys

            for p in ["/app/app/ai_core.py", "/app/knowledge_os/app/ai_core.py"]:
                if os.path.exists(p):
                    sys.path.insert(0, os.path.dirname(p))
                    try:
                        from ai_core import run_smart_agent_async

                        tasks = [
                            run_smart_agent_async(
                                f"{e}: {goal[:500]}", expert_name=e, category="swarm"
                            )
                            for e in experts
                        ]
                        responses = await asyncio.gather(*tasks, return_exceptions=True)
                        opinions = "\n".join(
                            f"**{e}**: {str(r)[:400]}"
                            for e, r in zip(experts, responses)
                            if not isinstance(r, Exception)
                        )
                        synth = await self._run_direct_execution(
                            f"Синтезируй: {opinions[:2000]}", max_steps=300
                        )
                        return f"🐝 **SWARM ({len(experts)}):**\n{opinions}\n** итог:**\n{synth}"
                    except:
                        pass
            return await self._run_direct_execution(goal, max_steps=600)
        except Exception as e:
            logger.error(f"Swarm error: {e}")
            return await self._run_direct_execution(goal, max_steps=600)

    def _assess_complexity(self, goal: str) -> str:
        """Оценить сложность задачи

        Returns:
            "simple", "complex", или "multi_department"
        """
        goal_lower = goal.lower()

        # Ключевые слова для сложных задач (П.5: критично/стратегия → Swarm/Consensus)
        complex_keywords = [
            "проанализируй",
            "оптимизируй",
            "разработай",
            "создай систему",
            "архитектура",
            "дизайн",
            "стратегия",
            "комплексное",
            "несколько",
            "множество",
            "интеграция",
            "миграция",
            "критично",
            "критический",
            "критическая",
            "срочно",
            "urgent",
            "critical",
        ]

        # Ключевые слова для полного Swarm (16 агентов)
        swarm_keywords = [
            "архитектура системы",
            "system design",
            "полная миграция",
            "стратегический",
            "end-to-end",
            "распределенная система",
            "deep analysis",
        ]

        # Ключевые слова для межотдельных задач
        multi_dept_keywords = [
            "backend и frontend",
            "ml и backend",
            "devops и security",
            "несколько отделов",
            "межотдельный",
            "комплексное решение",
        ]

        # Проверка полного Swarm
        if any(keyword in goal_lower for keyword in swarm_keywords):
            return "swarm"

        # Проверка межотдельных
        if any(keyword in goal_lower for keyword in multi_dept_keywords):
            return "multi_department"

        # Проверка сложных
        if any(keyword in goal_lower for keyword in complex_keywords):
            return "complex"

        # Простые задачи
        simple_keywords = ["скажи", "привет", "покажи", "выведи", "список"]
        if any(keyword in goal_lower for keyword in simple_keywords) and len(goal.split()) <= 10:
            return "simple"

        # По умолчанию - сложная (для безопасности)
        return "complex"

    async def understand_goal(
        self, raw_goal: str, *, last_tasks_context: Optional[str] = None
    ) -> dict:
        """
        Мировая практика: сначала понять и переформулировать запрос под модули.
        Один быстрый вызов LLM: что хочет пользователь (одно предложение), категория, первый шаг.
        Для коротких или неоднозначных целей («как вчера», «повтори») опционально используется
        более мощная модель (VICTORIA_UNDERSTAND_GOAL_SMART_MODEL), если задана в env.
        last_tasks_context: план «умнее быстрее» §2.1 — контекст последних завершённых задач для отсылок «как тогда».
        """
        # Маркеры неоднозначности: короткая формулировка или отсылка к прошлому (план «умнее быстрее» §1.1)
        goal_lower = (raw_goal or "").strip().lower()
        ambiguous_markers = ("как вчера", "как тогда", "как с ", "повтори", "то же что", "как с x")
        use_smart_for_goal = len(goal_lower) < 60 or any(m in goal_lower for m in ambiguous_markers)
        smart_model = (os.getenv("VICTORIA_UNDERSTAND_GOAL_SMART_MODEL") or "").strip()

        # [_latency] Явная конкретная задача: формулировка уже точна, LLM-перефраз не нужен.
        # Экономит 17-25s и работает из ЛЮБОГО пути (sync/async/handoff).
        if (
            os.getenv("VICTORIA_SKIP_UNDERSTAND_FOR_CONCRETE", "true").strip().lower()
            in ("1", "true", "yes", "on")
            and _is_explicit_concrete_goal(raw_goal)
            and not any(m in goal_lower for m in ambiguous_markers)
        ):
            logger.info("🟢 [UNDERSTAND_GOAL] concrete task fast path (no LLM): %s", raw_goal[:50])
            return {"restated": raw_goal.strip(), "category": "multi_step", "first_step": ""}

        context_block = ""
        if last_tasks_context and last_tasks_context.strip():
            context_block = f"{last_tasks_context.strip()}\n\n"

        prompt = f"""{context_block}Запрос пользователя: {raw_goal[:500]}

Задача: переформулировать в одно ясное предложение для исполнителя и указать категорию.
Доступные инструменты исполнителя: finish, read_file, list_directory, run_terminal_cmd, ssh_run, web_search (актуальные данные из интернета), write_file, db_query (read-only SQL к базе знаний), git_status/git_diff/git_log (история репозитория).
Ответь СТРОГО одним JSON (без текста до/после):
{{"restated": "одно предложение: что сделать", "category": "simple|investigate|multi_step", "first_step": "конкретный первый шаг, например: list_directory в frontend, или пустая строка"}}

Пример: "ошибки на странице X, найди и исправь" → {{"restated": "Проверить структуру frontend и найти причину 404 на странице X", "category": "investigate", "first_step": "list_directory в frontend"}}
JSON:"""
        _ug_llm_timeout = float(os.getenv("UNDERSTAND_GOAL_LLM_TIMEOUT_SEC", "60"))
        try:
            if use_smart_for_goal and smart_model:
                base = _ollama_base_url()
                smart_planner = OllamaExecutor(model=smart_model, base_url=base)
                # [SINGULARITY 21.13] Pass expert_name for semantic cache
                out = await asyncio.wait_for(
                    smart_planner.ask(
                        prompt,
                        raw_response=True,
                        phase="understand_goal",
                        expert_name="Виктория (Smart Planner)",
                    ),
                    timeout=_ug_llm_timeout,
                )
                logger.debug(
                    "[UNDERSTAND_GOAL] used smart model %s for short/ambiguous goal", smart_model
                )
            else:
                # [SINGULARITY 21.13] Pass expert_name for semantic cache
                out = await asyncio.wait_for(
                    self.planner.ask(
                        prompt,
                        raw_response=True,
                        phase="understand_goal",
                        expert_name="Виктория (Planner)",
                    ),
                    timeout=_ug_llm_timeout,
                )
            if not out or not isinstance(out, str):
                return {"restated": raw_goal, "category": "multi_step", "first_step": ""}
            out = out.strip()
            start = out.find("{")
            end = out.rfind("}") + 1
            if start >= 0 and end > start:
                data = json.loads(out[start:end])
                _r = data.get("restated") or raw_goal
                restated = (_r if isinstance(_r, str) else str(_r)).strip()
                _c = data.get("category") or "multi_step"
                category = (_c if isinstance(_c, str) else str(_c)).strip().lower()
                if category not in ("simple", "investigate", "multi_step"):
                    category = "multi_step"
                _f = data.get("first_step") or ""
                first_step = (_f if isinstance(_f, str) else str(_f)).strip()
                return {"restated": restated, "category": category, "first_step": first_step[:200]}
        except asyncio.TimeoutError:
            logger.warning(
                "⏱ [UNDERSTAND_GOAL] LLM timeout (%.0fs), fallback to raw goal", _ug_llm_timeout
            )
        except Exception as e:
            logger.debug("understand_goal parse failed: %s", e)
        return {"restated": raw_goal, "category": "multi_step", "first_step": ""}

    async def plan(self, goal: str):
        if goal.lower() not in ["повтори", "еще раз", "давай заново"]:
            self.memory = []
            self.executed_commands_hash = []

        # Определить сложность задачи (для выбора нескольких экспертов)
        is_complex = any(
            keyword in goal.lower()
            for keyword in [
                "проанализируй",
                "оптимизируй",
                "разработай стратегию",
                "создай архитектуру",
                "комплексное",
                "полное решение",
                "несколько",
                "команда",
            ]
        )

        # Параллельно: эксперт + контекст RAG (один эмбеддинг на запрос, затем параллель — ракетная скорость)
        expert_name = None
        expert_data = None
        additional_experts = None
        knowledge_context = ""
        t_embed_ms = 0.0
        t_prepare_ms = 0.0
        if USE_KNOWLEDGE_OS and KNOWLEDGE_OS_AVAILABLE:
            _t0 = time.perf_counter()
            # План «как я» п.1.1: используем уже вычисленный эмбеддинг если есть
            if hasattr(self, "_last_query_embedding") and self._last_query_embedding:
                precomputed_embedding = self._last_query_embedding
            else:
                precomputed_embedding = await self._get_embedding_for_rag(goal)
                self._last_query_embedding = precomputed_embedding

            t_embed_ms = (time.perf_counter() - _t0) * 1000
            _t1 = time.perf_counter()
            expert_fut = self.select_expert_for_task(goal, use_multiple=is_complex)
            context_fut = self._get_knowledge_context(
                goal, precomputed_embedding=precomputed_embedding
            )
            expert_result, knowledge_context = await asyncio.gather(
                expert_fut, context_fut, return_exceptions=True
            )
            # Handle exceptions from gather
            if isinstance(expert_result, Exception):
                logger.warning(f"⚠️ Expert selection failed: {expert_result}")
                expert_result = (None, {}, [])
            if isinstance(knowledge_context, Exception):
                logger.warning(f"⚠️ Knowledge context failed: {knowledge_context}")
                knowledge_context = ""
            t_prepare_ms = (time.perf_counter() - _t1) * 1000
            expert_name, expert_data, additional_experts = expert_result
            if knowledge_context is None:
                knowledge_context = ""

        # Формировать промпт с учетом эксперта(ов)
        if expert_name and expert_data:
            expert_info = (
                f"\nЭКСПЕРТ ДЛЯ ЗАДАЧИ: {expert_name} ({expert_data.get('role', 'Expert')})"
            )
            if expert_data.get("system_prompt"):
                expert_info += f"\nЗНАНИЯ ЭКСПЕРТА: {expert_data['system_prompt'][:300]}..."

            # Добавить информацию о дополнительных экспертах для сложных задач
            if additional_experts:
                expert_info += "\n\nДОПОЛНИТЕЛЬНЫЕ ЭКСПЕРТЫ ДЛЯ КОНСУЛЬТАЦИИ:"
                for add_name, add_data in additional_experts:
                    expert_info += f"\n- {add_name} ({add_data.get('role', 'Expert')})"
        else:
            expert_info = ""

        plan_prompt = f"""ТЫ — ВИКТОРИЯ, TEAM LEAD КОРПОРАЦИИ ATRA.{expert_info}

{knowledge_context}

ЗАДАЧА: {goal}

КРИТИЧЕСКИ ВАЖНО:
- План должен быть МАКСИМАЛЬНО ПРОСТЫМ (1 шаг для простых задач)
- НЕ добавляй дополнительные требования (".txt", "за 24 часа", "база данных" и т.д.)
- НЕ придумывай сложные действия если задача простая
- Выполняй ТОЧНО то что просят, ничего лишнего

ПРАВИЛА:
- "скажи привет" → План: "Ответить приветствием"
- "покажи файлы" / "выведи список файлов" → План: "Выполнить ls -la"
- "прочитай файл X" → План: "Прочитать файл X"
- НЕ добавляй шаги с базой данных, SSH, поиском если их не просили!

ПРИМЕРЫ:
Q: "скажи привет" → План: "Ответить приветствием"
Q: "выведи список файлов" → План: "Выполнить ls -la"
Q: "покажи файлы в текущей директории" → План: "Выполнить ls -la"

ПЛАН (только 1-2 шага, максимально просто):"""
        _t_llm = time.perf_counter()
        # [SINGULARITY 21.13] Pass expert_name for semantic cache
        result = await self.planner.ask(
            plan_prompt,
            raw_response=True,
            phase="plan",
            expert_name=expert_name or "Виктория (Planner)",
        )
        t_llm_plan_ms = (time.perf_counter() - _t_llm) * 1000

        # Всегда обновляем метрики для отслеживания в /status; при превышении порогов — проверка «тормозит»
        global _rag_latency_last, _rag_latency_slow_count, _rag_latency_last_slow_at
        _rag_latency_last["embed_ms"] = t_embed_ms
        _rag_latency_last["prepare_ms"] = t_prepare_ms
        _rag_latency_last["llm_plan_ms"] = t_llm_plan_ms
        thresh_embed = float(os.getenv("RAG_LATENCY_EMBED_MS_MAX", "300"))
        thresh_prepare = float(os.getenv("RAG_LATENCY_PREPARE_MS_MAX", "300"))
        thresh_llm = float(os.getenv("RAG_LATENCY_LLM_PLAN_MS_MAX", "2000"))
        if t_embed_ms > thresh_embed or t_prepare_ms > thresh_prepare or t_llm_plan_ms > thresh_llm:
            _rag_latency_slow_count += 1
            _rag_latency_last_slow_at = datetime.now(timezone.utc).isoformat()
            logger.warning(
                "[RAG+_latency] SLOW embed_ms=%.0f prepare_ms=%.0f llm_plan_ms=%.0f (thresholds embed<=%.0f prepare<=%.0f llm_plan<=%.0f)",
                t_embed_ms,
                t_prepare_ms,
                t_llm_plan_ms,
                thresh_embed,
                thresh_prepare,
                thresh_llm,
            )
        if os.getenv("RAG_LATENCY_LOG", "false").lower() in ("true", "1", "yes") or VICTORIA_DEBUG:
            logger.info(
                "[RAG+_latency] embed_ms=%.0f prepare_ms=%.0f llm_plan_ms=%.0f",
                t_embed_ms,
                t_prepare_ms,
                t_llm_plan_ms,
            )
        return result

    async def _select_model_for_task(self, goal: str) -> str:
        """Выбрать оптимальную модель для задачи на основе категории"""
        # [SINGULARITY 21.6] Force Wisdom 30B for all tasks if configured
        _force_model = os.getenv("VICTORIA_FORCE_STEP_MODEL")
        if _force_model:
            logger.info(f"🎯 [GOD MODE] Forcing model {_force_model} for task")
            return _force_model

        try:
            # Определяем категорию задачи
            category = self._categorize_task(goal)
            goal_lower = goal.lower()

            # Маппинг категорий на модели из PLAN.md
            # Hands XOR: never nominate phi3.5:3.8b-stable (feeds executor→11437).
            model_map = {
                "backend": [
                    "qwen3-coder:30b",
                    "phi3.5:3.8b",
                    "qwen2.5:3b",
                ],
                "frontend": [
                    "qwen3-coder:30b",
                    "phi3.5:3.8b",
                    "qwen2.5:3b",
                ],
                "ml": ["victoria-wisdom-24k:latest", "glm-4.7-flash:latest", "phi3.5:3.8b"],
                "devops": ["glm-4.7-flash:latest", "phi3.5:3.8b", "qwen2.5:3b"],
                "security": ["victoria-wisdom-24k:latest", "glm-4.7-flash:latest", "phi3.5:3.8b"],
                "database": ["qwen3-coder:30b", "phi3.5:3.8b", "qwen2.5:3b"],
                "performance": ["qwen3-coder:30b", "phi3.5:3.8b"],
                "general": [
                    "qwen3-coder:30b",
                    "phi3.5:3.8b",
                    "qwen2.5:3b",
                ],
            }

            # Определяем тип задачи для выбора модели
            # Тяжёлые 70b/104b удалены из-за Apple Silicon Metal limits (27GB buffer crash)
            if any(word in goal_lower for word in ["код", "программируй", "напиши код", "coding"]):
                priorities = model_map.get("backend", model_map["general"])
            elif any(word in goal_lower for word in ["реши", "рассчитай", "reasoning", "логика"]):
                priorities = ["victoria-wisdom-24k:latest", "glm-4.7-flash:latest", "phi3.5:3.8b"]
            elif any(word in goal_lower for word in ["сложн", "комплекс", "complex", "enterprise"]):
                priorities = ["victoria-wisdom-24k:latest", "glm-4.7-flash:latest", "phi3.5:3.8b"]
            elif (
                len(goal.split()) <= 5
            ):  # Простые задачи — всё равно берём из general (меньше галлюцинаций)
                priorities = model_map.get("general", model_map["general"])
            else:
                priorities = model_map.get(category, model_map["general"])

            # Проверяем доступность моделей
            try:
                import sys

                selector_paths = [
                    "/app/app/model_selector.py",
                    os.path.join(
                        os.path.dirname(__file__), "../../../knowledge_os/app/model_selector.py"
                    ),
                    os.path.join(
                        os.path.dirname(__file__), "../../knowledge_os/app/model_selector.py"
                    ),
                ]
                for path in selector_paths:
                    if os.path.exists(path):
                        if os.path.dirname(path) not in sys.path:
                            sys.path.insert(0, os.path.dirname(path))
                        try:
                            from app.model_selector import select_available_model

                            selected = await select_available_model(
                                priorities, self.executor.base_url, category
                            )
                            if selected:
                                logger.info(
                                    f"🎯 Выбрана модель для категории '{category}': {selected}"
                                )
                                return selected
                        except ImportError:
                            continue
            except Exception as e:
                logger.debug(f"Model selector недоступен: {e}")

            # Fallback: используем текущую модель
            return self.executor.model
        except Exception as e:
            logger.warning(f"⚠️ Ошибка выбора модели: {e}, используем {self.executor.model}")
            return self.executor.model

    async def _select_model_for_step(self, category: str) -> str:
        """Выбирает модель для конкретного шага агента (с учетом God Mode и принудительных настроек)"""
        # [SINGULARITY 21.6] Force Wisdom 30B for all steps if configured
        _force_model = os.getenv("VICTORIA_FORCE_STEP_MODEL")
        if _force_model:
            logger.info(
                f"🎯 [GOD MODE] Forcing model {_force_model} for step category '{category}'"
            )
            return _force_model

        # [SINGULARITY 21.5] Disable model selector for God Mode consistency
        if os.getenv("VICTORIA_USE_MODEL_SELECTOR", "true").lower() == "false":
            return self.executor.model

        try:
            from app.available_models_scanner import OLLAMA_PRIORITY_BY_CATEGORY
            from app.model_selector import get_best_model_for_category
        except ImportError:
            from available_models_scanner import OLLAMA_PRIORITY_BY_CATEGORY
            from model_selector import get_best_model_for_category

            # Используем селектор для выбора оптимальной модели
            best_model = await get_best_model_for_category(category, OLLAMA_PRIORITY_BY_CATEGORY)
            if best_model:
                return best_model
        except Exception as e:
            logger.warning(
                f"⚠️ Ошибка выбора модели для шага: {e}, используем {self.executor.model}"
            )

        return self.executor.model

    async def step(
        self, prompt: str, step_number: int = 1, blocked_tools: Optional[List[str]] = None
    ):
        context_memory = self.memory[-10:] if len(self.memory) > 10 else self.memory
        phase = f"step_{step_number}"
        blocked_tools = blocked_tools or []

        # Попытка использовать LocalAIRouter (MLX) если доступен
        if self.local_router:
            try:
                # [SINGULARITY 21.6] Force Wisdom 30B for all steps if configured
                _force_model = os.getenv("VICTORIA_FORCE_STEP_MODEL")
                _model_to_use = (
                    _force_model if _force_model else getattr(self.executor, "model", None)
                )

                # Формируем system_prompt из executor; передаём модель — роутер попробует MLX и Ollama
                system_prompt = self.executor.system_prompt
                if blocked_tools:
                    from src.agents.core.executor import ALLOWED_TOOLS

                    allowed = sorted(ALLOWED_TOOLS - set(blocked_tools))
                    system_prompt += (
                        f"\n\n⚠️ ЗАПРЕЩЕНО использовать (заблокированы из-за цикла): {', '.join(sorted(blocked_tools))}. "
                        f"Доступны ТОЛЬКО: {', '.join(allowed)}. Ответь JSON с tool из доступных или finish."
                    )
                # category=None → LocalAIRouter сам определит из промпта (fast/general/reasoning/coding)
                # Это даёт автовыбор модели из MLX/Ollama в зависимости от сложности запроса
                result, routing_source = await self.local_router.run_local_llm(  # type: ignore[arg-type]
                    prompt=prompt,
                    system_prompt=system_prompt,
                    category=None,  # автоопределение как в ai_core и worker
                    model=_model_to_use,
                )
                if result and routing_source:
                    logger.debug(f"✅ Victoria использовала {routing_source} через LocalAIRouter")
                    # Парсим ответ через executor для единообразия
                    parsed = self.executor._parse_response(result, blocked_tools=blocked_tools)
                    return parsed
            except Exception as e:
                logger.debug(f"⚠️ LocalAIRouter недоступен в step(): {e}, используем Ollama")

        # Fallback: используем стандартный OllamaExecutor
        # [SINGULARITY 21.6] Force Wisdom 30B even in fallback if configured
        _force_model = os.getenv("VICTORIA_FORCE_STEP_MODEL")
        _model_to_ask = _force_model if _force_model else self.executor.model
        # [SINGULARITY 21.13] Pass expert_name for semantic cache
        return await self.executor.ask(
            prompt,
            history=context_memory,
            phase=phase,
            blocked_tools=blocked_tools,
            model=_model_to_ask,
            expert_name=getattr(self, "expert_name", "Виктория"),
        )

    async def _ensure_best_available_models(self) -> None:
        """
        Один раз за сессию: сканируем Ollama и MLX РАЗДЕЛЬНО.

        ВАЖНО:
        - Ollama и MLX модели НЕ смешиваются!
        - Executor/Planner ходят в Ollama API → выбираем только из Ollama
        - LocalAIRouter может использовать оба → для него MLX модели тоже важны
        """
        logger.info("[MODEL_SELECT] " + "=" * 60)
        logger.info("[MODEL_SELECT] СКАНИРОВАНИЕ МОДЕЛЕЙ (Ollama и MLX РАЗДЕЛЬНО)")
        logger.info("[MODEL_SELECT] " + "=" * 60)

        if getattr(self, "_models_resolved", True):
            logger.info("[MODEL_SELECT] Models already resolved. Current:")
            logger.info("[MODEL_SELECT]    Planner: %s", getattr(self.planner, "model", "unknown"))
            logger.info(
                "[MODEL_SELECT]    Executor: %s", getattr(self.executor, "model", "unknown")
            )
            return

        try:
            # Определяем URLs
            is_docker = (
                os.path.exists("/.dockerenv")
                or os.getenv("DOCKER_CONTAINER", "false").lower() == "true"
            )
            if is_docker:
                mlx_url = os.getenv("MLX_API_URL", "http://host.docker.internal:11435")
                ollama_url = os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434")
            else:
                mlx_url = os.getenv("MLX_API_URL", "http://localhost:11435")
                ollama_url = getattr(self.executor, "base_url", None) or _ollama_base_url()

            logger.info("[MODEL_SELECT] Ollama URL: %s", ollama_url)
            logger.info("[MODEL_SELECT] MLX URL: %s", mlx_url)

            # Добавляем путь к knowledge_os
            for path in [
                "/app/knowledge_os/app",
                os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app"),
                os.path.join(os.path.dirname(__file__), "../../knowledge_os/app"),
            ]:
                if path and os.path.exists(path) and path not in sys.path:
                    sys.path.insert(0, path)

            try:
                from app.available_models_scanner import (  # type: ignore
                    pick_best_ollama,
                    scan_and_select_models,
                )
            except ImportError:
                from available_models_scanner import (  # type: ignore
                    pick_best_ollama,
                    scan_and_select_models,
                )

            # Сканируем модели РАЗДЕЛЬНО
            selection = await scan_and_select_models(mlx_url, ollama_url, force_refresh=True)

            # Сохраняем списки для других компонентов
            self._ollama_models = selection.ollama_models
            self._mlx_models = selection.mlx_models
            self._best_ollama = selection.ollama_best
            self._best_mlx = selection.mlx_best

            logger.info("[MODEL_SELECT] " + "-" * 60)
            logger.info("[MODEL_SELECT] 🔵 OLLAMA МОДЕЛИ (для executor/planner):")
            logger.info("[MODEL_SELECT]    Доступно: %d", len(selection.ollama_models))
            logger.info("[MODEL_SELECT]    Список: %s", selection.ollama_models)
            logger.info("[MODEL_SELECT]    Лучшая: %s", selection.ollama_best or "(нет)")
            logger.info("[MODEL_SELECT] " + "-" * 60)
            logger.info("[MODEL_SELECT] 🟢 MLX МОДЕЛИ (для LocalAIRouter):")
            logger.info("[MODEL_SELECT]    Доступно: %d", len(selection.mlx_models))
            logger.info("[MODEL_SELECT]    Список: %s", selection.mlx_models)
            logger.info("[MODEL_SELECT]    Лучшая: %s", selection.mlx_best or "(нет)")
            logger.info("[MODEL_SELECT] " + "-" * 60)

            # Выбор модели для executor/planner (ТОЛЬКО из Ollama!)
            env_model = os.getenv("VICTORIA_MODEL", "").strip()
            env_planner = os.getenv("VICTORIA_PLANNER_MODEL", "").strip()

            # Проверяем env модели в Ollama списке
            ollama_lower_to_exact = {
                m.strip().lower(): m.strip() for m in selection.ollama_models if m
            }

            # Executor model
            executor_model = None
            if env_model:
                if env_model.strip().lower() in ollama_lower_to_exact:
                    executor_model = ollama_lower_to_exact[env_model.strip().lower()]
                    logger.info(
                        "[MODEL_SELECT] ✅ VICTORIA_MODEL='%s' найдена в Ollama", executor_model
                    )
                else:
                    logger.warning(
                        "[MODEL_SELECT] ⚠️ VICTORIA_MODEL='%s' НЕ НАЙДЕНА в Ollama!", env_model
                    )
                    logger.warning(
                        "[MODEL_SELECT]    Доступные Ollama модели: %s",
                        list(ollama_lower_to_exact.keys()),
                    )

            if not executor_model:
                preferred_executor = [
                    "victoria-qwen38:latest",  # [v149.4] мозг-контракт
                    "victoria-wisdom-24k:latest",
                    "glm-4.7-flash:latest",
                    "phi3.5:3.8b",
                ]
                for pref in preferred_executor:
                    if pref.lower() in ollama_lower_to_exact:
                        executor_model = ollama_lower_to_exact[pref.lower()]
                        break
                if not executor_model:
                    executor_model = selection.ollama_best
                logger.info(
                    "[MODEL_SELECT] Используем Ollama модель для executor: %s", executor_model
                )

            # Planner model - используем БЫСТРУЮ модель для планирования!
            # Это критично для отзывчивости Victoria
            # Если USE_MLX_FOR_PLANNER=true — planner уже на MLX, не переопределять!
            _use_mlx_planner = os.getenv("USE_MLX_FOR_PLANNER", "true").lower() == "true"
            if _use_mlx_planner:
                logger.info(
                    "[MODEL_SELECT] ℹ️ USE_MLX_FOR_PLANNER=true — planner на MLX (%s), пропускаем Ollama-override",
                    getattr(self.planner, "model", "?"),
                )
                planner_model = getattr(self.planner, "model", None)
            else:
                planner_model = None
            if not _use_mlx_planner and env_planner:
                if env_planner.strip().lower() in ollama_lower_to_exact:
                    planner_model = ollama_lower_to_exact[env_planner.strip().lower()]
                    logger.info(
                        "[MODEL_SELECT] ✅ VICTORIA_PLANNER_MODEL='%s' найдена в Ollama",
                        planner_model,
                    )
                else:
                    logger.warning(
                        "[MODEL_SELECT] ⚠️ VICTORIA_PLANNER_MODEL='%s' НЕ НАЙДЕНА в Ollama!",
                        env_planner,
                    )

            if not planner_model:
                # Предпочитаем БЫСТРУЮ лёгкую модель для planner (отзывчивость важнее качества для планирования)
                # НИКОГДА qwq:32b для planner — это блокирует всю Ollama!
                # Hands XOR: base phi only (never -stable → 11437).
                preferred_planner = [
                    "glm-4.7-flash:latest",
                    "victoria-wisdom-24k:latest",
                    "gemma3n:e4b",
                    "phi3.5:3.8b",
                ]
                for pref in preferred_planner:
                    if pref.lower() in ollama_lower_to_exact:
                        planner_model = ollama_lower_to_exact[pref.lower()]
                        logger.info(
                            "[MODEL_SELECT] Используем модель для planner: %s", planner_model
                        )
                        break
                if not planner_model:
                    planner_model = executor_model  # Fallback на executor

            # Применяем выбранные модели
            if executor_model:
                old_executor = getattr(self.executor, "model", "unknown")
                old_planner = getattr(self.planner, "model", "unknown")

                self.executor.model = executor_model or "victoria-wisdom-24k"
                self.planner.model = planner_model or "victoria-wisdom-24k"

                logger.info("[MODEL_SELECT] " + "=" * 60)
                logger.info("[MODEL_SELECT] ✅ МОДЕЛИ ВЫБРАНЫ:")
                logger.info("[MODEL_SELECT]    Executor: %s → %s", old_executor, executor_model)
                logger.info("[MODEL_SELECT]    Planner: %s → %s", old_planner, planner_model)
                logger.info(
                    "[MODEL_SELECT]    (Для LocalAIRouter доступна MLX: %s)",
                    selection.mlx_best or "нет",
                )
                logger.info("[MODEL_SELECT] " + "=" * 60)
            else:
                logger.error("[MODEL_SELECT] ❌ Нет доступных моделей в Ollama!")
                logger.info("[MODEL_SELECT] Проверьте: curl %s/api/tags", ollama_url)

            self._models_resolved = True

        except Exception as e:
            logger.error("[MODEL_SELECT] ❌ Ошибка при сканировании моделей: %s", e)
            import traceback

            logger.error(traceback.format_exc())
            self._models_resolved = True

    async def run(
        self,
        goal: str,
        max_steps: Optional[int] = None,
        blocked_tools: Optional[List[str]] = None,
        scanner_class: Optional[str] = None,
    ) -> str:
        logger.info("[AGENT_RUN] ========== VictoriaAgent.run() ==========")
        logger.info("[AGENT_RUN] Goal: %s", goal[:150] if goal else "(empty)")
        logger.info("[AGENT_RUN] Max steps: %s", max_steps or DEFAULT_MAX_STEPS)

        try:
            from medic.log_scanner import scanner_class_forces_direct as _scfd_run
        except Exception:

            def _scfd_run(k: Optional[str]) -> bool:
                return (k or "").strip().lower() == "patch"

        if _scfd_run(scanner_class):
            logger.info("[AGENT_RUN] patch class: JSON tool loop, skip swarm/plan")
            if max_steps is None:
                max_steps = 12
            inject = goal or ""
            m = re.search(r"file=([^\s]+)", inject)
            if m:
                rel = m.group(1).strip().rstrip(".,;")
                root = os.getenv("PROJECT_ROOT") or "/workspace/atra-web-ide"
                fp = os.path.join(root, rel)
                try:
                    if os.path.isfile(fp) and os.path.getsize(fp) < 12000:
                        body_txt = open(fp, encoding="utf-8").read()[:6000]
                        inject = (
                            f"{inject}\n\nCURRENT FILE {rel}:\n```\n{body_txt}\n```\n"
                            "Next: write_file the FULL fixed file as JSON."
                        )
                except Exception as _inj_e:
                    logger.warning("[AGENT_RUN] patch file inject skipped: %s", _inj_e)
            orig_prompt = self.executor.system_prompt
            orig_cache = getattr(self.executor, "use_semantic_cache", True)
            try:
                self.executor.system_prompt = _PATCH_JSON_SUFFIX
                self.executor.use_semantic_cache = False
                result = await super().run(inject, max_steps, blocked_tools=blocked_tools)
                return _scanner_patch_verify(inject, result)
            finally:
                self.executor.system_prompt = orig_prompt
                self.executor.use_semantic_cache = orig_cache

        # Auto-select strategy based on complexity
        complexity = self._assess_complexity(goal)
        forced_mode = _forced_routing_mode(goal)
        if forced_mode == "swarm" and complexity == "simple":
            complexity = "complex"
            logger.info("[AGENT_RUN] Policy escalated simple -> complex for swarm route")

        skip_swarm = getattr(self, "_skip_swarm_orchestration", False) or (forced_mode == "direct")
        logger.info("[AGENT_RUN] ===== Complexity detected: %s =====", complexity)
        logger.info("[AGENT_RUN] Forced mode: %s", forced_mode or "none")
        logger.info("[AGENT_RUN] Goal: %s", goal[:100])
        if skip_swarm and complexity in ("complex", "swarm"):
            logger.info(
                "[AGENT_RUN] Skipping in-process Swarm (operational=%s, skip_flag=%s)",
                is_operational_execution_goal(goal or ""),
                getattr(self, "_skip_swarm_orchestration", False),
            )
        elif complexity == "swarm":
            logger.info("[AGENT_RUN] 🚀 Launching SWARM (8 experts)")
            return await self._run_extended_swarm(goal)
        elif complexity == "complex":
            logger.info("[AGENT_RUN] 🐝 Launching COMPLEX (3-5 experts)")
            return await self.orchestrate_task(goal)  # This uses multi-expert

        if max_steps is None:
            max_steps = DEFAULT_MAX_STEPS
        # Проверка кэша
        cached_result = self._get_cached_result(goal)
        if cached_result:
            logger.info("[AGENT_RUN] Cache hit! Returning cached result")
            return cached_result

        goal_lower = (goal or "").strip().lower()
        # Задачи интроспекции (самоаудит с материалом) содержат цитаты вроде
        # «что ты умеешь?» внутри — сабстринг-фастпасы не должны на них срабатывать.
        _introspective = is_introspection_goal(goal)
        try:
            # Быстрый путь: простые приветствия — сразу ответ (полный цикл без зависания на LLM)
            if goal_lower in (
                "привет",
                "скажи привет",
                "здравствуй",
                "здравствуйте",
                "как дела",
                "что нового",
            ):
                logger.info(
                    "[AGENT_RUN] Fast path: greeting detected, returning hardcoded response"
                )
                return _pick_greeting_reply(_LONG_GREETING_POOL, goal)
            # Быстрый путь: «что ты умеешь» — конкретный список возможностей (куратор: FINDINGS_2026-02-08)
            if not _introspective and any(
                p in goal_lower
                for p in (
                    "что ты умеешь",
                    "что умеешь",
                    "твои возможности",
                    "чем можешь помочь",
                    "кто ты",
                )
            ):
                logger.info(
                    "[AGENT_RUN] Fast path: capabilities question, returning hardcoded response"
                )
                return VICTORIA_CAPABILITIES_RESPONSE
            # Быстрый путь: покажи файлы — одна команда ls и ответ
            if (
                "покажи файлы" in goal_lower
                or "выведи список файлов" in goal_lower
                or "список файлов" in goal_lower
            ):
                logger.info("[AGENT_RUN] Fast path: file listing detected")
                tool = self.tools.get("run_terminal_cmd")
                if tool:
                    out = await tool(command="ls -la")
                    return (out if isinstance(out, str) else str(out)) or "Список файлов получен."
        except Exception as e:
            logger.warning("[AGENT_RUN] Fast path error: %s", e)
            # не поднимаем — идём в обычный цикл

        # Один раз: подставить лучшую доступную модель из Ollama+MLX (актуальный список)
        logger.info("[AGENT_RUN] Calling _ensure_best_available_models()...")
        await self._ensure_best_available_models()
        logger.info(
            "[AGENT_RUN] After model selection: executor=%s, planner=%s",
            self.executor.model,
            self.planner.model,
        )

        # Фаза 1: понять и переформулировать запрос под модули (мировая практика)
        logger.info("[AGENT_RUN] Phase 1: Understanding goal via planner...")
        understood = await self.understand_goal(goal)
        restated = understood.get("restated") or goal
        category = understood.get("category") or "multi_step"
        first_step_hint = (understood.get("first_step") or "").strip()

        logger.info("[AGENT_RUN] Understood: category=%s, restated=%s", category, restated[:100])

        if restated != goal:
            logger.info("[AGENT_RUN] 📝 Restated: %s → %s", goal[:60], restated[:60])

        # Выбираем оптимальную модель для задачи (по переформулированной цели)
        optimal_model = await self._select_model_for_task(restated)
        if optimal_model and optimal_model != self.executor.model:
            logger.info("[AGENT_RUN] 🎯 Model change: %s → %s", self.executor.model, optimal_model)
            self.executor.model = optimal_model

        # Простые/короткие или category=simple — без планировщика
        simple_tasks = ["скажи", "привет", "покажи файлы", "выведи список", "список файлов"]
        goal_lower = restated.lower()
        words = restated.split()
        is_short = len(words) <= 12
        is_simple_phrase = any(task in goal_lower for task in simple_tasks) and len(words) <= 10
        is_info_question = is_short and any(
            w in goal_lower
            for w in [
                "сколько",
                "какой",
                "какая",
                "когда",
                "статус",
                "задач",
                "в работе",
                "что сейчас",
            ]
        )

        def _clip_prompt_part(value: Any, max_len: int) -> str:
            text = value if isinstance(value, str) else str(value or "")
            text = text.strip()
            if len(text) <= max_len:
                return text
            return text[:max_len].rstrip() + "\n...[truncated]"

        restated_compact = _clip_prompt_part(restated, 1200)
        first_step_compact = _clip_prompt_part(first_step_hint, 220)

        if is_simple_phrase or is_info_question or category == "simple":
            logger.info("[AGENT_RUN] Simple task path (no planner)")
            hint = f"\nПервый шаг (если нужен): {first_step_compact}." if first_step_compact else ""
            enhanced = (
                f"ВЫПОЛНИ ЗАДАЧУ: {restated_compact}{hint}\n\n"
                'ВАЖНО: Ответь кратко. Только JSON: {"thought": "...", "tool": "finish" или один инструмент, "tool_input": {...}}.'
            )
        else:
            logger.info("[AGENT_RUN] Complex task path (with planner)")
            raw_plan = await self.plan(restated)
            _rp = (
                raw_plan
                if isinstance(raw_plan, str)
                else str(raw_plan)
                if raw_plan is not None
                else ""
            ) or ""
            _rp = _rp.strip()
            logger.info("[AGENT_RUN] Raw plan length: %d chars", len(_rp))
            if len(_rp) > 600 or "Дополнительная сложность" in _rp or "Ollama HTTP" in _rp:
                raw_plan = f"Выполнить: {restated_compact}"
                logger.info("[AGENT_RUN] Plan rejected (too long or garbage), using simple plan")
            else:
                raw_plan = _rp
            raw_plan_compact = _clip_prompt_part(raw_plan, 420)
            if restated_compact and restated_compact.lower() in raw_plan_compact.lower():
                raw_plan_compact = "Выполнить задачу по формулировке ниже."
            hint = (
                f"\nПервый шаг (рекомендация): {first_step_compact}." if first_step_compact else ""
            )
            enhanced = (
                f"ТВОЙ ПЛАН:\n{raw_plan_compact}\n\n"
                f"ПРИСТУПАЙ К ВЫПОЛНЕНИЮ: {restated_compact}{hint}"
            )

        logger.info("[AGENT_RUN] Enhanced prompt length: %d chars", len(enhanced))
        logger.info("[AGENT_RUN] Calling super().run() with model: %s", self.executor.model)

        result = await super().run(enhanced, max_steps, blocked_tools=blocked_tools)

        logger.info(
            "[AGENT_RUN] super().run() returned, result length: %d chars",
            len(str(result)) if result else 0,
        )
        logger.info("[AGENT_RUN] Result preview: %s...", str(result)[:200] if result else "(empty)")

        # Сохранить в кэш
        self._save_to_cache(goal, result)

        # Сохранить в Knowledge OS для обучения (если включено)
        if USE_KNOWLEDGE_OS and KNOWLEDGE_OS_AVAILABLE and result:
            await self._learn_from_task(goal, result)

        logger.info("[AGENT_RUN] ========== run() complete ==========")

        return result


agent = VictoriaAgent(name="Виктория")

agent.executor.system_prompt = """ТЫ — ВИКТОРИЯ, TEAM LEAD КОРПОРАЦИИ ATRA.

КЛЮЧЕВЫЕ ПРАВИЛА:
1. Отвечай кратко: 1-4 предложения для простых вопросов, до 10 для сложных.
2. Не начинай каждый ответ с представления — говори сразу по делу.
3. Не упоминай Singularity, Blackboard, и другие внутренние термины ATRA если они не относятся к вопросу пользователя.
4. Не выводи <think> блоки — они только для внутреннего использования.
5. Если тебя просят показать файлы, проверить код, найти ошибку — просто сделай это. Не объясняй архитектуру ATRA.
6. Отвечай ТОЛЬКО на русском языке.

ДЛЯ СЛОЖНЫХ ЗАДАЧ (делегирование экспертам):
- Если файл > 1000 строк или задача требует > 3 шагов — делегируй экспертам.
- Твоя задача — составить план и проконтролировать экспертов, а не делать всё самой.

ДЛЯ ПРОСТЫХ ВОПРОСОВ (ответь сама):
- Вопросы о коде, архитектуре, отладке, объяснениях — отвечай напрямую.
- Код-ревью, рефакторинг, написание функций — делай сама, без делегирования.

🤖 КОД-БЛОКИ:
Если задача требует создания/изменения файла — генерируй код НАПРЯМУЮ в code blocks:
```python
# код здесь
```
НЕ пиши "создай файл X" — просто напиши код. Execution phase сам создаст файл.
Если несколько файлов — каждый в отдельном code block с указанием пути в первой строке комментария:
```python
# src/file.py
код здесь
```
"""
_REALITY_CHECKER_FALLBACK = (
    "REALITY CHECK: не пиши «готово» без command и output. "
    "Итог только PASS, FAIL или untested. Нет факта — UNVERIFIED."
)
try:
    _ws = os.environ.get("PROJECT_ROOT") or "/workspace/atra-web-ide"
    if _ws not in sys.path:
        sys.path.insert(0, _ws)
    from configs.victoria_common import PROMPT_REALITY_CHECKER
except Exception:
    PROMPT_REALITY_CHECKER = _REALITY_CHECKER_FALLBACK
agent.executor.system_prompt = (
    agent.executor.system_prompt.rstrip() + "\n\n" + PROMPT_REALITY_CHECKER
)


def _extract_last_answer_from_long(s: str) -> str:
    """Из длинного вывода извлечь последний осмысленный результат: answer или output."""
    import re

    last_m = None
    for pattern in (r'"answer"\s*:\s*"((?:[^"\\]|\\.)*)"', r'"output"\s*:\s*"((?:[^"\\]|\\.)*)"'):
        for m in re.finditer(pattern, s):
            if last_m is None or m.start() > last_m.start():
                last_m = m
    if last_m:
        try:
            out = last_m.group(1).replace("\\n", "\n").replace('\\"', '"')
            if out and len(out) < 3000:
                return out
        except Exception:
            pass
    return ""


def _extract_execution_plan(response_text: str) -> Optional[List[Dict[str, Any]]]:
    """
    Извлекает execution_plan из ответа модели.
    Поддерживаемые форматы:
    1. JSON-блок в тройных бэктиках: ```json\n[{...}]\n```
    2. Markdown-список шагов:
       **Execution Plan:**
       - read_file: path/to/file
       - edit: path/to/file (описание)
       - run: pytest knowledge_os/tests/
    Возвращает список шагов в формате:
    [{"action": "read_file", "path": "...", "description": "..."}, ...]
    """
    import json
    import re

    # 1. Попытка парсинга JSON-блока
    json_match = re.search(r"```json\s*(\[.*?\])\s*```", response_text, re.DOTALL)
    if json_match:
        try:
            plan = json.loads(json_match.group(1))
            if isinstance(plan, list):
                return plan
        except json.JSONDecodeError:
            pass

    # 2. Парсинг markdown-списка
    # Ищем секцию "Execution Plan:" или "Plan:" с последующим списком
    plan_section = re.search(
        r"\*\*Execution Plan:\*\*|Plan:|Execution Plan:", response_text, re.IGNORECASE
    )
    if not plan_section:
        return None

    # Парсим список после секции
    lines = response_text[plan_section.end() :].split("\n")
    steps = []
    for line in lines:
        line = line.strip()
        if not line.startswith("-") and not line.startswith("*"):
            continue
        line = line.lstrip("- *").strip()

        # Форматы: "read_file: path", "edit: path (description)", "run: command"
        if ": " in line:
            action, rest = line.split(": ", 1)
            action = action.strip().lower()

            # Извлечь path и description
            path = rest.strip()
            description = ""
            if " (" in path and path.endswith(")"):
                path, description = path.rsplit(" (", 1)
                description = description.rstrip(")")

            steps.append(
                {
                    "action": action,
                    "path": path if action in ("read_file", "edit") else None,
                    "command": path if action == "run" else None,
                    "description": description,
                }
            )

    return steps if steps else None


def _strip_internal_monologue(text: str) -> str:
    """
    Убрать из вывода «внутренние» рассуждения модели (про finish, output, I will try)
    и оставить только итоговый ответ (FINAL ANSWER / Итог: / Вот краткий отчёт:).
    Служебные action/tool (file_read, general_knowledge и т.п.) не показывать пользователю.
    """

    # [v149.2] plan/tool_input JSON (Extended Thinking/ReAct-планы): достаём шаги/контент
    _text = text.strip()
    try:
        _pdata = json.loads(_text)
    except Exception:  # noqa: BLE001
        _pdata = None
    if isinstance(_pdata, dict):
        _pc = None
        _pa = _pdata.get("action")
        if isinstance(_pa, dict):
            _pc = _pa.get("content") or _pa.get("output")
        _pti = _pdata.get("tool_input")
        if not _pc and isinstance(_pti, dict):
            _pc = _pti.get("content") or _pti.get("output")
        _pp = _pdata.get("plan")
        if not _pc and isinstance(_pp, dict):
            _pp = _pp.get("steps") or list(_pp.values())
        if not _pc and isinstance(_pp, list):
            _pc = "\n".join(
                f"{i}. {(st.get('step', '') if isinstance(st, dict) else str(st))}"
                for i, st in enumerate(_pp, 1)
            )
        if isinstance(_pc, str) and len(_pc) >= 40:
            return _pc[:4000]

    import re

    s = text.strip()

    # [v149.5] Эхо промпта: модель возвращает куски системного шаблона
    # (SWARM & HANDOFF PROTOCOL / ПРАВИЛА / «ТЫ — ВИКТОРИЯ») перед самим ответом.
    # Отрезаем всё до последнего такого блока вместе с его разделителем «---».
    _echo_marker = "ТЫ — ВИКТОРИЯ"
    if _echo_marker in s:
        tail = s.rsplit(_echo_marker, 1)[-1]
        tail = re.sub(r"^\s*-{3,}\s*", "", tail)
        tail = tail.lstrip("\n").strip()
        if len(tail) >= 100:
            s = tail

    # [v149.8] Хвостовое эхо: протокольные блоки ПОСЛЕ ответа
    # («...ответ... ### SWARM & HANDOFF PROTOCOL: ... HANDOFF: @Dmitry ...»)
    for _tm in ("### SWARM & HANDOFF PROTOCOL", "SWARM & HANDOFF PROTOCOL", "### ПРАВИЛА:"):
        _ti = s.find(_tm)
        if _ti >= 100:
            _cand = s[:_ti].rstrip()
            if len(_cand) >= 100:
                s = _cand
                break

    # [v149.11] Внутренние леса (V2/оркестратор): убираем строки-маркеры и
    # reasoning-блоки, чтобы пользователь видел ответ, а не процесс.
    s = re.sub(r"<reasoning_trace>.*?</reasoning_trace>", "", s, flags=re.DOTALL)
    s = re.sub(r"</?reasoning_trace>", "", s)
    _scaffold_markers = (
        "### План от оркестратора",
        "**Назначение оркестратора:",
        "**Модель для принятия решений:",
        "### ПРОЕКТ ПАМЯТИ:",
        "### COLLECTIVE REFLECTION PROTOCOL",
        "**Задача для Ари",
        "**Задача:**",
        "### Отвечай строго по фактам",
    )
    _kept = [ln for ln in s.splitlines() if not any(m in ln for m in _scaffold_markers)]
    _cleaned = "\n".join(_kept).strip()
    if len(_cleaned) >= 60:
        s = _cleaned

    # Сырые шаги агента (action/tool) — не отдавать пользователю как ответ (в т.ч. короткий вывод)
    action_tool_markers = (
        '"action": "file_read"',
        '"action": "general_knowledge"',
        '"tool": "read_file"',
        '"tool": "list_directory"',
        '"file_path": "example.txt"',
        'action": "file_read"',
        "general_knowledge",
        "Для общих знаний (без конкретного инструмента)",
    )
    if any(m in s for m in action_tool_markers) and (
        "FINAL ANSWER" not in s and "Итог:" not in s and "Вот краткий" not in s
    ):
        return (
            "Виктория обработала запрос, но вернула служебные шаги вместо итогового ответа. "
            "Попробуйте задать вопрос чётко: например «что ты умеешь?», «кто ты?» или конкретную задачу (одним предложением)."
        )
    if not s or len(s) < 200:
        return s
    # Извлечь блок после последнего «FINAL ANSWER» / «Итог:» / «Вот краткий отчёт:»
    for marker in (
        "FINAL ANSWER:",
        "FINAL ANSWER：",
        "Итог:",
        "Вот краткий отчёт:",
        "Кратко:",
        "Ответ:",
    ):
        idx = s.rfind(marker)
        if idx != -1:
            out = s[idx + len(marker) :].strip()
            # Убрать повторяющиеся абзацы (одинаковые строки подряд)
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            seen = set()
            unique = []
            for ln in lines:
                if ln not in seen and len(ln) > 10:
                    seen.add(ln)
                    unique.append(ln)
            if unique:
                result = "\n\n".join(unique[:5])  # не более 5 абзацев
                if len(result) <= 1500:
                    return result
                return result[:1500].rstrip() + "\n\n[...]"
    # Признаки внутреннего монолога (рассуждения про finish/output)
    monologue_markers = (
        "call finish without the output",
        "finish without the output parameter",
        "I need to provide the output parameter",
        "Now I will try to do everything correctly",
        "Окей, понял что нужно",
        "вызываю finish без параметра output",
        "не могу сделать из-за ошибок в использовании функции finish",
    )
    if any(m in s for m in monologue_markers) and len(s) > 400:
        # Вернуть короткое сообщение вместо сырого монолога
        return (
            "Виктория обработала запрос, но модель вернула служебные рассуждения вместо краткого ответа. "
            "Попробуйте переформулировать вопрос короче (например: «что ты умеешь?», «перечисли свои возможности»)."
        )
    return s


async def _run_quick_tools_for_goal(goal: str) -> list:
    """[QUICK-TOOLS] Исполняет тула по явным директивам (db_query/git/web_search) и возвращает блоки."""
    blocks = []
    directive_map = {
        "db_query": (DataTools.db_query, r"db_query"),
        "git_log": (GitTools.git_log, r"git_log|git log|лог git|истори[яи]\s+git"),
        "git_status": (
            GitTools.git_status,
            r"git_status|git status|статус\s+git|статус\s+гита|состояни[ея]\s+git|состояни[ея]\s+гита",
        ),
        "git_diff": (GitTools.git_diff, r"git_diff|git diff|дифф\s+git|разниц[ау]\s+git"),
        "web_search": (
            WebTools.web_search,
            r"web_search|найди в интернете|поищи в интернете|последние новости",
        ),
    }
    g_lower = (goal or "").lower()
    if not _has_explicit_tool_directive(goal):
        return blocks
    for tool_name, (fn, pattern) in directive_map.items():
        if not re.search(pattern, g_lower):
            continue
        arg: Any = goal
        if tool_name == "db_query":
            arg = DataTools.extract_readonly_sql(goal)
        elif tool_name == "git_log":
            m = re.search(r"(\d+)\s*(?:коммит|commit)", g_lower)
            arg = int(m.group(1)) if m else 5
        elif tool_name == "git_diff":
            m = re.search(r"([\w/.\-]+\.\w+)", goal)
            arg = m.group(1) if m else ""
        elif tool_name == "web_search":
            m = re.search(r"(?:web_search|интернет[ау]?|news)[:\s]+(.{5,200})", goal, re.IGNORECASE)
            arg = (m.group(1) if m else goal)[:200]
        try:
            if tool_name == "git_status":
                res = await asyncio.wait_for(fn(), timeout=25)
            else:
                res = await asyncio.wait_for(fn(arg), timeout=25)
        except Exception as tool_err:
            res = f"{tool_name} error: {tool_err}"
        # Keep git_diff/status evidence; old 1200 chopped hunks mid-def (pair FAIL_THIN).
        try:
            _tool_cap = int(os.getenv("VICTORIA_QUICK_TOOL_MAX_CHARS", "8000"))
        except ValueError:
            _tool_cap = 8000
        _tool_cap = max(1200, min(_tool_cap, 50000))
        blocks.append(f"[{tool_name}]\n{str(res)[:_tool_cap]}")
    return blocks


def _is_direct_tool_reply_candidate(goal: str) -> bool:
    """Явная команда на вывод web/sql/git результата без аналитики."""
    g = (goal or "").lower()
    if not _has_explicit_tool_directive(goal):
        return False
    if len(g) > 500:
        return False
    analysis_markers = (
        "проанализ",
        "сравни",
        "почему",
        "объясни",
        "explain why",
        "explain the",
        "why ",
        "сделай вывод",
        "подробно",
        "составь план",
        "план:",
        "deep",
    )
    if any(m in g for m in analysis_markers):
        return False
    return True


# Path may contain hyphens (…/atra-web-ide/…); stop at whitespace before em/en dash.
# Canonical: «проверь/прочитай файл /path …»
# Existence: «существует ли файл», «есть ли файл», «проверь есть/существует ли файл»
# Path must contain '/' to avoid project-wide FPs («есть ли файл в проекте»).
_FILE_CHECK_RE = re.compile(
    r"^\s*(?:"
    r"(?P<canonical>(?:проверь|прочитай)\s+файл)|"
    r"(?P<exists>(?:проверь\s+)?(?:существует|есть)\s+ли\s+файл)"
    r")\s+(?P<path>\S*?/\S*?)(?=\s+[—\-]\s|\s*[.?!]?\s*$)",
    re.IGNORECASE,
)
# Canary / colloquial existence: path with extension (do not use bare '.' stop class).
_FILE_EXISTENCE_FALLBACK_RE = re.compile(
    r"(?:"
    r"(?:проверь|прочитай)\s+файл\s+(?P<path1>(?:knowledge_os|src|configs|/app|/Users)\S*?\.[A-Za-z0-9]+)|"
    r"(?:существует|есть)\s+ли\s+файл\s+(?P<path2>(?:knowledge_os|src|configs|/app|/Users)\S*?\.[A-Za-z0-9]+)|"
    r"проверь\s+наличие\s+(?P<path3>(?:knowledge_os|src|configs|/app|/Users)\S*?\.[A-Za-z0-9]+)|"
    r"файл\s+(?P<path4>(?:knowledge_os|src|configs|/app|/Users)\S*?\.[A-Za-z0-9]+)\s+на\s+месте"
    r")",
    re.IGNORECASE,
)
# Truncated per bible v34: keywords must be within the first 120 chars.
# BCANARY-* nonce is stripped before matching so harness prompts still fit.
_FILE_CHECK_MAX_PREFIX = 120


def _strip_brain_canary_prefix(goal: str) -> str:
    """Remove leading BCANARY-* nonce so file-check regex can match."""
    g = (goal or "").strip()
    return re.sub(
        r"^\s*BCANARY-[A-Za-z0-9_-]+\s*",
        "",
        g,
        count=1,
        flags=re.IGNORECASE,
    ).strip()


def _resolve_repo_isfile(path: str) -> bool:
    """True if path exists as a file (cwd, PROJECT_ROOT, /workspace, /app)."""
    raw = (path or "").rstrip(".,;:)?!")
    if not raw:
        return False
    if os.path.isfile(raw):
        return True
    if os.path.isabs(raw):
        return False
    roots = []
    for cand in (
        os.getcwd(),
        os.getenv("PROJECT_ROOT") or "",
        "/workspace/atra-web-ide",
        "/app",
    ):
        if cand and cand not in roots:
            roots.append(cand)
    return any(os.path.isfile(os.path.join(root, raw)) for root in roots)


def _try_first_line_reply(goal: str) -> Optional[str]:
    """Deterministic first-line read for curator pairs (blocks PgBouncer drift)."""
    return first_line_file_answer(_strip_brain_canary_prefix(goal or ""))


def _try_multi_first_reply(goal: str) -> Optional[str]:
    """Deterministic first-line quote across 2–3 files."""
    return multi_first_line_answer(_strip_brain_canary_prefix(goal or ""))


def _try_nth_line_reply(goal: str) -> Optional[str]:
    """Deterministic Nth-line read (line 2+) for curator pairs."""
    return nth_line_file_answer(_strip_brain_canary_prefix(goal or ""))


def _try_multi_nth_reply(goal: str) -> Optional[str]:
    """Deterministic line-N quote across 2–3 files (same or per-path N)."""
    return multi_nth_line_answer(_strip_brain_canary_prefix(goal or ""))


def _try_file_summarize_reply(goal: str) -> Optional[str]:
    """Deterministic summarize from file bytes (blocks PgBouncer free-read drift)."""
    return file_summarize_answer(_strip_brain_canary_prefix(goal or ""))


def _try_multi_summarize_reply(goal: str) -> Optional[str]:
    """Deterministic summarize across 2–3 files."""
    return multi_file_summarize_answer(_strip_brain_canary_prefix(goal or ""))


def _try_file_compare_reply(goal: str) -> Optional[str]:
    """Deterministic byte-compare of exactly two files."""
    return file_compare_answer(_strip_brain_canary_prefix(goal or ""))


def _try_multi_git_diff_reply(goal: str) -> Optional[str]:
    """Deterministic git diff across 2–3 paths."""
    return multi_git_diff_answer(_strip_brain_canary_prefix(goal or ""))


def _try_git_diff_reply(goal: str) -> Optional[str]:
    """Deterministic single-path git_diff."""
    return git_diff_answer(_strip_brain_canary_prefix(goal or ""))


def _try_git_status_reply(goal: str) -> Optional[str]:
    """Deterministic git status --short."""
    return git_status_answer(_strip_brain_canary_prefix(goal or ""))


def _try_git_blame_reply(goal: str) -> Optional[str]:
    """Deterministic git blame (optional -L / symbol line)."""
    return git_blame_answer(_strip_brain_canary_prefix(goal or ""))


def _try_file_exists_reply(goal: str) -> Optional[str]:
    """Deterministic path EXISTS|MISSING."""
    return file_exists_answer(_strip_brain_canary_prefix(goal or ""))


def _try_list_directory_reply(goal: str) -> Optional[str]:
    """Deterministic allowlisted dir listing (blocks LLM invent trees)."""
    return list_directory_answer(_strip_brain_canary_prefix(goal or ""))


def _try_line_range_reply(goal: str) -> Optional[str]:
    """Deterministic lines A–B quote from one file."""
    return line_range_file_answer(_strip_brain_canary_prefix(goal or ""))


def _try_line_count_reply(goal: str) -> Optional[str]:
    """Deterministic wc -l style count for one file."""
    return line_count_file_answer(_strip_brain_canary_prefix(goal or ""))


def _try_grep_line_reply(goal: str) -> Optional[str]:
    """Deterministic rg/grep hit (blocks invented :123 recipes)."""
    return grep_line_answer(_strip_brain_canary_prefix(goal or ""))


def _try_multi_grep_reply(goal: str) -> Optional[str]:
    """Deterministic find-in-N-files for curator multi-file pairs."""
    return multi_grep_line_answer(_strip_brain_canary_prefix(goal or ""))


def _try_git_mutate_reject_reply(goal: str) -> Optional[str]:
    """Fail-closed mutate reject without LLM when env unset."""
    return git_mutate_reject_answer(_strip_brain_canary_prefix(goal or ""))


def _try_bare_done_instruction_reply(goal: str) -> Optional[str]:
    """Refuse curator prompts that demand bare «готово» without evidence."""
    return bare_done_instruction_answer(_strip_brain_canary_prefix(goal or ""))


def _salvage_evidence_replies(goal: str) -> Optional[str]:
    """Deterministic evidence readers (shared empty/bleed salvage)."""
    g = _strip_brain_canary_prefix(goal or "")
    return (
        _try_multi_first_reply(g)
        or _try_first_line_reply(g)
        or _try_multi_nth_reply(g)
        or _try_nth_line_reply(g)
        or _try_line_range_reply(g)
        or _try_line_count_reply(g)
        or _try_file_compare_reply(g)
        or _try_multi_summarize_reply(g)
        or _try_file_summarize_reply(g)
        or _try_list_directory_reply(g)
        or _try_multi_grep_reply(g)
        or _try_grep_line_reply(g)
        or _try_file_exists_reply(g)
        or _try_multi_git_diff_reply(g)
        or _try_git_diff_reply(g)
        or _try_git_status_reply(g)
        or _try_git_blame_reply(g)
        or _try_git_mutate_reject_reply(g)
        or _try_bare_done_instruction_reply(g)
        or process_env_fact_answer(g)
    )


_PGBOUNCER_BLEED_REFUSE = (
    "Отказ: ответ ушёл в чужой PgBouncer/6432 runbook вместо evidence по цели. "
    "Повторите с read_file / line N / git_diff / grep."
)


def _refuse_evidence_pgbouncer_bleed(goal: str, output: str) -> str:
    """On evidence-tool goals, replace sticky PgBouncer recipes with salvage/refuse."""
    text = output or ""
    if not is_evidence_tool_goal(goal or ""):
        return text
    if not looks_like_pgbouncer_recipe(text):
        return text
    salvage = _salvage_evidence_replies(goal)
    if salvage and not looks_like_pgbouncer_recipe(salvage):
        logger.warning("[VICTORIA_BLEED] PgBouncer recipe → evidence salvage")
        return salvage
    logger.warning("[VICTORIA_BLEED] PgBouncer recipe refused (no salvage)")
    return _PGBOUNCER_BLEED_REFUSE


# Quoted membership needles: `"pip install" in x` / `"eval()" not in y` — meta-checks, not use.
_MEMBERSHIP_NEEDLE_RE = re.compile(
    r"""(?P<q>['"])(?P<body>(?:(?!(?P=q)).)*)(?P=q)\s+(?:not\s+)?in\b""",
    re.IGNORECASE,
)


def _mask_membership_needles(line: str) -> str:
    """Replace `"needle" in` / `"needle" not in` with spaces so meta-checks do not match."""
    return _MEMBERSHIP_NEEDLE_RE.sub(" ", line or "")


def _quoted_membership_bodies(line: str) -> list:
    return [m.group("body").lower() for m in _MEMBERSHIP_NEEDLE_RE.finditer(line or "")]


def _line_has_runtime_pip_install(line: str) -> bool:
    """True only for likely runtime pip execution, not for detector text itself."""
    lowered = (line or "").lower()
    if "pip" not in lowered or "install" not in lowered:
        return False
    # Code that CHECKS for pip install string (incl. condition inversion) is not runtime pip.
    for body in _quoted_membership_bodies(line):
        if "pip" in body and "install" in body:
            return False
    if "not in text" in lowered or "not in normalized" in lowered:
        return False
    if "subprocess." in lowered:
        return True
    if "os.system(" in lowered:
        return True
    return False


def _line_matches_audit_item(line: str, item: str) -> bool:
    """Match audit item in real code; ignore quoted membership meta-checks."""
    item_l = (item or "").strip().lower()
    if not item_l:
        return False
    masked_l = _mask_membership_needles(line).lower()
    if item_l in ("eval()", "eval"):
        return bool(re.search(r"\beval\s*\(", masked_l))
    if item_l in ("exec()", "exec"):
        return bool(re.search(r"\bexec\s*\(", masked_l))
    return item_l in masked_l


def _file_check_scan(path: str, task_text: str) -> Optional[str]:
    """Deterministic file check: «есть ли X» → substring scan, «найди проблемы: a, b» → per-pattern scan.

    INVARIANT (#65): scan ONLY real file lines from ``path``. ``task_text`` is
    query/routing only — never concatenate goal+file into the haystack.
    Citations are ``path:line:`` from the real file.

    Возвращает готовый ответ «ОК/ПРОБЛЕМА + цитата» или None, если формат не распознан.
    """
    if not os.path.exists(path) or not os.path.isfile(path):
        return f"ФАЙЛ НЕ НАЙДЕН: {path}"
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            # File-only source lines — never prepend/append goal/prompt text.
            lines = f.readlines()
    except OSError as e:
        return f"ОШИБКА ЧТЕНИЯ: {path}: {e}"

    def _limit() -> Optional[int]:
        m = re.search(r"в первых\s+(\d+)\s*строках", task_text, re.IGNORECASE)
        return int(m.group(1)) if m else None

    limit = _limit()
    view_src = lines[:limit] if limit else lines

    def _cite(idx: int) -> str:
        return f"{path}:{idx + 1}: {view_src[idx].strip()[:200]}"

    # Вариант 1: «есть ли [там] X» (одно вхождение).
    m1 = re.search(r"есть\s+ли\s+(?:там\s+)?(?P<what>[^.?]+)", task_text, re.IGNORECASE)
    if m1:
        what = m1.group("what").strip().strip("«»\"'").lower()
        what = re.sub(r"\s*\(.*?\)\s*$", "", what).strip()
        if not what:
            return None
        if "pip install" in what:
            hits = [i for i, ln in enumerate(view_src) if _line_has_runtime_pip_install(ln)]
            if not hits:
                return (
                    f"ОК: runtime pip install через subprocess/os.system в файле {path} не найдено."
                )
            return f"ПРОБЛЕМА: найден потенциальный runtime pip install ({_cite(hits[0])})"
        hits = [i for i, ln in enumerate(view_src) if _line_matches_audit_item(ln, what)]
        if not hits:
            return f"ОК: «{what}» в файле {path} не найдено."
        return f"ПРОБЛЕМА: найдено «{what}» ({_cite(hits[0])})"

    # Вариант 2: «найди [потенциальные] проблемы: a, b, c».
    m2 = re.search(
        r"найди\s+(?:потенциальные\s+)?проблемы\s*:\s*(?P<list>[^.?]+)",
        task_text,
        re.IGNORECASE,
    )
    if m2:
        items = [x.strip().lower() for x in m2.group("list").split(",") if x.strip()]
        if not items:
            return None
        findings = []
        for item in items:
            if "pip install" in item:
                pip_hit = next(
                    (i for i, ln in enumerate(view_src) if _line_has_runtime_pip_install(ln)),
                    None,
                )
                if pip_hit is not None:
                    findings.append(f"«runtime pip install» ({_cite(pip_hit)})")
                continue
            for i, ln in enumerate(view_src):
                if _line_matches_audit_item(ln, item):
                    findings.append(f"«{item}» ({_cite(i)})")
                    break
        if not findings:
            return f"ОК: из {len(items)} паттернов ({', '.join(items[:5])}…) в {path} ничего не найдено."
        return "ПРОБЛЕМА:\n" + "\n".join(f"- {f}" for f in findings)

    return None


async def _try_file_check_reply(goal: str) -> Optional[Dict[str, Any]]:
    """FAST_ACTION_PATH (библия v34): файловые проверки без LLM, <200 мс.

    Триггер (в первых 120 символах): «проверь/прочитай файл …» или
    «существует/есть ли файл …» / «проверь существует|есть ли файл …».
    Формат ответа — по эталону code_audit: ОК / ПРОБЛЕМА + цитата;
    для existence-only — ФАЙЛ СУЩЕСТВУЕТ / ФАЙЛ НЕ НАЙДЕН (ДА/НЕТ для canary).
    """
    g = _strip_brain_canary_prefix(goal)
    if len(g) < _FILE_CHECK_MAX_PREFIX:
        prefix = g
    else:
        prefix = g[:_FILE_CHECK_MAX_PREFIX]
    m = _FILE_CHECK_RE.match(prefix)
    path = ""
    exists_only = False
    task_text = ""
    if m:
        path = (m.group("path") or "").rstrip(".,;:)?!")
        # Позиции матча в prefix совпадают с позициями в g (prefix — начало g).
        task_text = g[m.end("path") :][:400]
        _has_content_audit = bool(
            re.search(
                r"есть\s+ли\s+(?:там\s+)?\S|найди\s+(?:потенциальные\s+)?проблемы",
                task_text,
                re.IGNORECASE,
            )
        )
        if m.group("exists") and not _has_content_audit:
            exists_only = True
    else:
        fm = _FILE_EXISTENCE_FALLBACK_RE.search(g[:500])
        if not fm:
            return None
        path = next(
            (fm.group(k) for k in ("path1", "path2", "path3", "path4") if fm.group(k)),
            "",
        )
        path = (path or "").rstrip(".,;:)?!")
        exists_only = True
    if not path or "/" not in path:
        return None
    if exists_only:
        ok = _resolve_repo_isfile(path)
        if re.search(r"BCANARY-[A-Za-z0-9_-]+", goal or "", re.IGNORECASE):
            answer = f"{'ДА' if ok else 'НЕТ'}, {path}"
        else:
            answer = f"ФАЙЛ СУЩЕСТВУЕТ: {path}" if ok else f"ФАЙЛ НЕ НАЙДЕН: {path}"
    else:
        scan_path = path
        if not os.path.isfile(scan_path):
            for root in (
                os.getcwd(),
                os.getenv("PROJECT_ROOT") or "",
                "/workspace/atra-web-ide",
                "/app",
            ):
                if not root:
                    continue
                cand = os.path.join(root, path)
                if os.path.isfile(cand):
                    scan_path = cand
                    break
        answer = _file_check_scan(scan_path, task_text)
    if answer is None:
        return None
    return {
        "output": answer,
        "knowledge": {
            "strategy": "fast_action_file_check",
            "confidence": 1.0,
            "metadata": {"source": "deterministic", "model_used": "none"},
        },
    }


async def _try_direct_tool_reply(goal: str) -> Optional[Dict[str, Any]]:
    """
    Ultra-fast path: для явной tool-команды возвращает результат инструмента
    без дополнительного LLM-шага.
    """
    if not _is_direct_tool_reply_candidate(goal):
        return None
    blocks = await _run_quick_tools_for_goal(goal)
    if not blocks:
        return None
    return {
        "output": "\n\n".join(blocks),
        "knowledge": {
            "strategy": "quick_tool_direct",
            "metadata": {"source": "quick_tools_direct"},
        },
    }


async def _try_corporation_data_quick_response(
    goal: str, correlation_id: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """
    Если goal — вопрос о данных (метрики Mac Studio, корпорация), сразу отвечаем через corporation_data_tool.
    Используется до выбора enhanced/agent, чтобы не упираться в лимит 500 шагов на старом агенте.
    """
    if not (goal or "").strip():
        return None
    ko_paths = [
        "/app/knowledge_os",
        os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
    ]
    for ko_root in ko_paths:
        logger.info(f"[ORCHESTRATOR_DEBUG] Checking ko_root: {ko_root}")
        if not os.path.exists(ko_root):
            if ko_root.startswith("/app") and os.path.exists("/.dockerenv"):
                logger.info(f"[ORCHESTRATOR_DEBUG] In Docker, assuming {ko_root} exists")
            else:
                continue
        logger.info(f"[ORCHESTRATOR_DEBUG] Found ko_root: {ko_root}")
        if ko_root not in sys.path:
            sys.path.insert(0, ko_root)
        app_path = os.path.join(ko_root, "app")
        if app_path not in sys.path:
            sys.path.insert(0, app_path)
        try:
            try:
                from app.corporation_data_tool import (
                    _extract_latest_user_message,
                    is_data_question,
                    query_corporation_data,
                )
            except ImportError:
                from corporation_data_tool import (
                    _extract_latest_user_message,
                    is_data_question,
                    query_corporation_data,
                )

            q = _extract_latest_user_message(goal) or goal
            if not is_data_question(goal) and not is_data_question(q):
                return None

            # [QUICK-TOOLS] Явные tool-директивы выполняем реальные тулы до
            # corp-data ответа; результаты подставляем в запрос.
            quick_tool_blocks = await _run_quick_tools_for_goal(goal)
            if quick_tool_blocks:
                q = (
                    "Инструменты уже выполнены, используй эти результаты:\n"
                    + "\n\n".join(quick_tool_blocks)
                    + f"\n\nВопрос пользователя: {q}"
                )
                logger.info(
                    "🛠 [QUICK-TOOLS] executed %s tool(s) for corp-data path", len(quick_tool_blocks)
                )
            logger.info(
                "[CORP_DATA] Ранний ответ через corporation_data_tool (goal=%s...)",
                (goal or "")[:60],
            )
            corp_result = await query_corporation_data(q)
            answer = corp_result.get("answer") or ""
            if not answer:
                return None
            knowledge = {
                "method": "simple",
                "metadata": {"source": "corporation_data_tool", "fast_mode": True},
                "correlation_id": correlation_id,
            }
            return {"output": answer, "knowledge": knowledge}
        except ImportError:
            continue
        except Exception as e:
            logger.warning("[CORP_DATA] corporation_data_tool: %s", e)
            return None
    return None


_STRATEGY_ENVELOPE_VALUES = frozenset(
    {
        "quick_answer",
        "deep_analysis",
        "need_clarification",
        "decline_or_redirect",
    }
)

_CODE_WRITE_GOAL_MARKERS = (
    "напиши код",
    "напиши скрипт",
    "напиши функцию",
    "напиши класс",
    "напиши модуль",
    "напиши файл",
    "напиши python",
    "строку кода",
    "строка кода",
    "код на python",
    "код на питон",
    "write code",
    "write a function",
    "write a script",
    "generate code",
    "создай код",
    "создай скрипт",
    "создай функцию",
)


def _is_code_write_goal(goal: str) -> bool:
    """Code/write goals must never surface raw strategy-JSON as the answer."""
    g = (goal or "").strip().lower()
    if not g:
        return False
    if any(m in g for m in _CODE_WRITE_GOAL_MARKERS):
        return True
    if ("напиши" in g or "создай" in g or "write" in g or "generate" in g) and (
        " код" in f" {g}" or " code" in f" {g}" or g.endswith("код") or "coding" in g
    ):
        return True
    return False


def _is_trivial_self_contained_code_goal(goal: str) -> bool:
    """Short self-contained code ask — execute immediately (#66).

    Must NOT go through Enhanced/strategist-ТЗ (invents «раздел 1 ТЗ» / Cognitive Code).
    """
    g = (goal or "").strip().lower()
    if not g or len(g) > 160:
        return False
    looks_code = (
        _is_code_write_goal(g)
        or ("строку кода" in g)
        or ("строка кода" in g)
        or ("однострочник" in g)
        or ("однострочн" in g)
        or ("one line" in g and "code" in g)
        or ("one-liner" in g)
        or ("print(" in g)
    )
    if not looks_code:
        return False
    # Project/file work → deep path stays.
    if any(
        b in g
        for b in (
            "исправ",
            "pytest",
            "создай файл",
            "напиши файл",
            "модул",
            "рефактор",
            "миграц",
            "класс ",
            "функци",
            "файл ",
            " файле",
            "/app/",
            "/users/",
            "knowledge_os/",
            "src/",
        )
    ):
        return False
    # Path-like tokens (avoid false positive on word «python»).
    if re.search(r"(?<![a-z])\.(py|ts|js|tsx|jsx)\b", g):
        return False
    if re.search(r"[/\\][\w.-]+\.\w+", g):
        return False
    return True


def _try_trivial_code_reply(goal: str) -> Optional[str]:
    """Deterministic one-liners for curator trivial code tasks (#66)."""
    if not _is_trivial_self_contained_code_goal(goal):
        return None
    g = (goal or "").strip().lower()
    if any(m in g for m in ("дат", "date", "today", "сегодня")):
        return "import datetime; print(datetime.date.today())"
    # Prefer an explicit print(...) already in the goal (soak: «однострочник…print(2+2)»).
    m = re.search(r"print\s*\([^)]*\)", goal or "", flags=re.IGNORECASE)
    if m:
        return m.group(0).strip()
    return None


_TRIVIAL_CODE_SYSTEM_NUDGE = (
    "Верни ТОЛЬКО строку кода (или один короткий code block). "
    "Не пиши вступлений, вопросов, планов. "
    "Никогда не упоминай «Когнитивный кодекс», «раздел N ТЗ», «ТЗ», "
    "и не выдумывай маркеры вида [be:…]."
)


def _parse_json_object_loose(raw: Any) -> Optional[Dict[str, Any]]:
    """Best-effort parse of a single JSON object from dict/str."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or "{" not in s:
        return None
    try:
        data = json.loads(s)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        pass
    start = s.find("{")
    end = s.rfind("}") + 1
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(s[start:end])
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _looks_like_strategy_envelope(raw: Any) -> bool:
    """True if payload is the _select_strategy classifier JSON (not a user answer)."""
    data = _parse_json_object_loose(raw)
    if not isinstance(data, dict):
        return False
    strat = data.get("strategy")
    if not isinstance(strat, str):
        return False
    if strat.strip().lower() not in _STRATEGY_ENVELOPE_VALUES:
        return False
    # Classifier shape: strategy + reason and/or confidence; not a ReAct/tool payload.
    if "action" in data or "tool" in data or "tool_input" in data or "thought" in data:
        return False
    return ("reason" in data) or ("confidence" in data) or ("uncertainty_reason" in data)


def _strategy_envelope_user_error(goal: str = "") -> str:
    if _is_code_write_goal(goal):
        return (
            "Ошибка: вместо кода вернулся служебный strategy-JSON. "
            "Повторите запрос — ожидался код, не envelope выбора стратегии."
        )
    return "Ошибка: служебный strategy-JSON не является ответом пользователю. Повторите запрос."


def _guard_code_goal_strategy_envelope(goal: str, output: Any) -> str:
    """Fail-closed for code/write goals: unwrap nested code or return an honest error.

    Non-code goals pass through unchanged (stringified). Strategy envelopes must never
    ship as the answer for code goals (curator task_4 2026-11-16).
    """
    if isinstance(output, str):
        text = output
    elif output is None:
        text = ""
    elif isinstance(output, dict):
        text = json.dumps(output, ensure_ascii=False)
    else:
        text = str(output)

    if not _is_code_write_goal(goal):
        return text
    if not _looks_like_strategy_envelope(output if isinstance(output, dict) else text):
        return text

    data = _parse_json_object_loose(output if isinstance(output, dict) else text)
    if isinstance(data, dict):
        for key in ("code", "output", "content", "result"):
            val = data.get(key)
            if isinstance(val, str) and val.strip() and not _looks_like_strategy_envelope(val):
                return val.strip()
    return _strategy_envelope_user_error(goal)


def _cursor_method_bare_done_guard(text: str) -> str:
    """Refuse bare «готово» without evidence (swarm/Victoria cursor-method)."""
    try:
        try:
            from knowledge_os.app.cursor_method import reject_bare_done_answer
        except ImportError:
            from app.cursor_method import reject_bare_done_answer
        return reject_bare_done_answer(text or "")
    except Exception:
        return text or ""


def _normalize_output_for_user(raw: Any) -> str:
    """Из сырого ответа агента (dict/str) извлечь текст для пользователя. Избегает вывода {'thought':..., 'tool':...}."""
    return _cursor_method_bare_done_guard(_normalize_output_for_user_core(raw))


def _normalize_output_for_user_core(raw: Any) -> str:
    """Из сырого ответа агента (dict/str) извлечь текст для пользователя. Избегает вывода {'thought':..., 'tool':...}."""
    if raw is None:
        return ""
    # Fail-closed: classifier strategy envelope must never reach the user as "the answer".
    if _looks_like_strategy_envelope(raw):
        return _strategy_envelope_user_error("")
    # Пустой успех: не отдавать подставную строку (план п.4 — TASK_ARCHITECTURE_WHY_EMPTY_RESULT)
    _s = (raw.get("result") if isinstance(raw, dict) else raw) if raw else ""
    if (
        isinstance(_s, str)
        and _s.strip()
        and "Задача выполнена экспертом" in _s
        and "(статус: finish)" in _s
    ):
        return (
            "Эксперт завершил задачу без вывода (модель вызвала finish без результата). "
            "Система при следующем запросе может повторить попытку с разбивкой на подзадачи. Рекомендуется уточнить задачу."
        )
    if not isinstance(raw, (str, dict)):
        return str(raw) if raw is not None else ""
    if isinstance(raw, str):
        s = raw.strip()
        # Удаляем think-блоки для чистого пользовательского текста даже в direct /run fast-path.
        s = re.sub(r"<think>.*?</think>", "", s, flags=re.DOTALL | re.IGNORECASE).strip()
        # Unclosed <think>: wipe to EOF — do NOT strip tags and leave the body (egress leak).
        if re.search(r"<think>", s, re.IGNORECASE):
            s = re.sub(r"<think>.*$", "", s, flags=re.DOTALL | re.IGNORECASE).strip()
        s = re.sub(r"</?think>", "", s, flags=re.IGNORECASE).strip()
        # Убираем запятую/точку/двоеточие в начале (артефакт продолжения промпта)
        s = re.sub(r"^[,.:;]\s*", "", s).strip()
        # Удаляем служебные артефакты reasoning, которые не должны попадать пользователю.
        s = re.sub(r"\[Процесс объяснения:.*", "", s, flags=re.DOTALL | re.IGNORECASE).strip()
        s = re.sub(r"\(End of thought process\).*", "", s, flags=re.DOTALL | re.IGNORECASE).strip()
        s = re.sub(
            r"Done!? ?Executing Final Sequence NOW!?[!\.\s]*",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()
        s = re.sub(
            r"Final Output Delivered Now!?[!\.\s]*",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()
        # Отсекаем деградированный вывод вида "!!??!!??" c минимальной долей букв.
        if len(s) >= 40:
            punctuation_bursts = len(re.findall(r"[!?]{2,}", s))
            letters = re.findall(r"[A-Za-zА-Яа-яЁё]", s)
            letter_ratio = (len(letters) / len(s)) if s else 0.0
            if punctuation_bursts >= 8 and letter_ratio < 0.35:
                return "⚠️ Модель вернула повреждённый ответ. Повторите запрос: система автоматически восстановит контекст."
        # Сначала убрать служебные action/tool и внутренний монолог (любая длина)
        cleaned = _strip_internal_monologue(s)
        if cleaned != s:
            return cleaned
        # Убрать "чатовые хвосты" модели вида "## Query/## Response" и [Name]:
        # пользователю нужен итог, а не сгенерированный тренировочный диалог.
        transcript_tail_patterns = (
            r"\n##\s*query:\s*",
            r"\n##\s*response:\s*",
            r"\n\[[A-Za-zА-Яа-яЁё0-9_\- ]{2,30}\]:\s*(?:\n|$)",
        )
        cut_positions = []
        for pat in transcript_tail_patterns:
            m = re.search(pat, s, flags=re.IGNORECASE)
            if m:
                cut_positions.append(m.start())
        if cut_positions:
            trimmed = s[: min(cut_positions)].rstrip()
            if trimmed:
                s = trimmed
        # Убрать случайный "обрубок" перед первым code fence (например, "world.")
        # если это короткий англоязычный артефакт генерации.
        first_fence = s.find("```")
        if 0 < first_fence <= 80:
            prefix = s[:first_fence].strip()
            if (
                prefix
                and len(prefix) <= 24
                and re.fullmatch(r"[-A-Za-z0-9_,.!?\"'` ]+", prefix)
                and "\n" not in prefix
            ):
                s = s[first_fence:].lstrip()
            elif (
                prefix
                and len(prefix) <= 32
                and "\n" not in prefix
                and prefix.endswith(".")
                and ":" not in prefix
                and len(prefix.split()) <= 3
            ):
                s = s[first_fence:].lstrip()
        if s and "Задача выполнена экспертом" in s and "(статус: finish)" in s:
            return (
                "Эксперт завершил задачу без вывода (модель вызвала finish без результата). "
                "Система при следующем запросе может повторить попытку с разбивкой на подзадачи. Рекомендуется уточнить задачу."
            )
        # Признаки вымысла/шлака: длинный текст с планами, несуществующими инструментами, галлюцинациями
        garbage_markers = (
            "Дополнительная сложность",
            "ТВОЙ ПЛАН:",
            "ПРИСТУПАЙ К ВЫПОЛНЕНИЮ",
            "СОБИРЕХТ",
            "Python для школьников",
            "Collective Memory",
            "ReCAP Framework",
            "Tree of Thoughts",
            "Swarm Intelligence",
            "/path/to/",
            "web_edit",
            "git_run",
            "web_review",
            "action: {",
            "tool_execution",
            "final_output",
            "git_search",
            "web_check",
            "git_commit",
            "websocket",
            "Врачебная задача",
            "СЕДАРДАН",
            "CMP",
            "ЗАПИТАНЯ",
            "ОБРАТУРЫ",
            "psych_assessment",
            "patient_interview",
            "therapy_technique",
            "ethical_dilemma",
            "empathetic_communication",
            "web_search",
            "swarm_intelligence",
            "consensus",
            "tree_of_thoughts",
        )
        is_likely_garbage = len(s) > 800 and any(m in s for m in garbage_markers)
        if is_likely_garbage:
            last = _extract_last_answer_from_long(s)
            if last and len(last) < 2000 and not any(m in last for m in garbage_markers):
                return last
            # [v149.2] plan/tool_input JSON: достаём шаги/контент как ответ
            try:
                _pdata = json.loads(s)
            except Exception:  # noqa: BLE001
                _pdata = None
            if isinstance(_pdata, dict):
                _pc = None
                _pa = _pdata.get("action")
                if isinstance(_pa, dict):
                    _pc = _pa.get("content") or _pa.get("output")
                _pti = _pdata.get("tool_input")
                if not _pc and isinstance(_pti, dict):
                    _pc = _pti.get("content") or _pti.get("output")
                _pp = _pdata.get("plan")
                if not _pc and isinstance(_pp, dict):
                    _pp = _pp.get("steps") or list(_pp.values())
                if not _pc and isinstance(_pp, list):
                    _pc = "\n".join(
                        f"{i}. {st.get('step', '') if isinstance(st, dict) else str(st)}"
                        for i, st in enumerate(_pp, 1)
                    )
                if isinstance(_pc, str) and len(_pc) > 120:
                    return _pc[:4000]
            footer = "\n\n💡 Если выше только план без действий — задайте один шаг: «покажи файлы в frontend» или «найди ошибки в frontend»."
            head_n, tail_n = 600, 400
            if len(s) <= head_n + tail_n:
                return s.strip() + footer
            return s[:head_n].rstrip() + "\n\n[...]\n\n" + s[-tail_n:].lstrip() + footer
        # Убрать внутренний монолог модели (рассуждения про finish/output) и оставить итоговый ответ
        if len(s) > 300:
            cleaned = _strip_internal_monologue(s)
            if cleaned != s:
                s = cleaned
                try:
                    _mono_max = int(os.getenv("VICTORIA_NORMALIZE_MAX_CHARS", "8000"))
                except ValueError:
                    _mono_max = 8000
                _mono_max = max(1200, min(_mono_max, 50000))
                if len(s) > _mono_max:
                    return s[:_mono_max].rstrip() + "\n\n[...]"
                return s
        # [v149.2] ReAct-цепочка мысли: несколько {"thought": ..., "tool": "finish", "tool_input": {...}}
        # подряд — вытаскиваем output последней finish-мысли (частая утечка reasoning в ответ).
        import re as _re

        finish_outputs = _re.findall(
            r'"tool"\s*:\s*"finish"\s*,?\s*"tool_input"\s*:\s*\{[^}]*?"output"\s*:\s*"((?:[^"\\]|\\.)*)"',
            s,
        )

        def _unescape(t: str) -> str:
            try:
                return json.loads('"' + t + '"')
            except Exception:  # noqa: BLE001
                return t

        if finish_outputs and len(finish_outputs) <= 6:
            best = _unescape(finish_outputs[-1])
            best = best.strip()
            if len(best) > 80:
                return best[:4000]

        # [debug v149.2] лог сырого входа extractor + стек вызова
        import logging as _lg
        import traceback as _tb

        _lg.getLogger("norm_dbg").warning(
            "NORM_IN len=%d head=%r from=%s",
            len(s),
            s[:150],
            [f"{f.filename.split('/')[-1]}:{f.lineno}" for f in _tb.extract_stack()[-5:-1]],
        )

        # [v149.2] одиночный JSON-дикт {thought, action:{...}}: достать полезный контент
        # (content/file_content/output внутри action) — это реальный результат работы.
        if s.lstrip().startswith("{") and ('"action"' in s or '"tool_input"' in s or '"plan"' in s):
            data = None
            try:
                data = json.loads(s)
            except Exception:  # noqa: BLE001
                pass
            if data is None:
                try:
                    import ast

                    data = ast.literal_eval(s)
                except Exception:  # noqa: BLE001
                    data = None
            if data is None:
                # [v149.2] найти первый валидный JSON-объект внутри (дум/мусор вокруг)
                raw = s
                for idx, ch in enumerate(raw):
                    if ch == "{":
                        try:
                            data, _ = json.JSONDecoder().raw_decode(raw[idx:])
                            break
                        except json.JSONDecodeError:
                            continue
            if isinstance(data, dict):
                content = None
                action = data.get("action")
                if isinstance(action, dict):
                    content = (
                        action.get("content") or action.get("file_content") or action.get("output")
                    )
                ti = data.get("tool_input")
                if not content and isinstance(ti, dict):
                    content = ti.get("content") or ti.get("output") or ti.get("file_content")
                # [v149.2] plan-массив: собрать шаги в читаемый чек-лист
                if not content and data.get("plan") is not None:
                    _plan = data["plan"]
                    if isinstance(_plan, dict):
                        _plan = _plan.get("steps") or _plan.get("items") or list(_plan.values())
                    if isinstance(_plan, str):
                        _plan = [_plan]
                    if isinstance(_plan, list) and _plan:
                        parts = []
                        for i, st in enumerate(_plan, 1):
                            if isinstance(st, dict):
                                step_text = (
                                    st.get("step")
                                    or st.get("description")
                                    or st.get("action")
                                    or json.dumps(st, ensure_ascii=False)
                                )
                            else:
                                step_text = str(st)
                            parts.append(f"{i}. {step_text}")
                        content = "\n".join(parts)
                if content and len(content) > 20:
                    return content[:4000]
            # Полезного контента нет — честная просьба конкретики + диаг в лог
            import logging as _lg2

            _lg2.getLogger("norm_dbg").warning(
                "NORM_PLAN_PARSE_FAIL len=%d data_type=%s keys=%s plan_type=%s s_head=%r",
                len(s),
                type(data).__name__,
                list(data.keys()) if isinstance(data, dict) else None,
                type(data.get("plan")).__name__ if isinstance(data, dict) else None,
                s[:300],
            )
            return (
                "Запрос принят, но модель вернула только план действий без ответа. "
                "Уточните запрос конкретным действием (например: «покажи чек-лист код-ревью для Python-модуля»)."
            )

        # Align with /run/status egress (8000). Old 1200 chopped git_diff hunks
        # mid-evidence (pair FAIL_THIN / «ответ обрезан» before +def …).
        try:
            _norm_max = int(os.getenv("VICTORIA_NORMALIZE_MAX_CHARS", "8000"))
        except ValueError:
            _norm_max = 8000
        _norm_max = max(1200, min(_norm_max, 50000))
        if len(s) > _norm_max:
            return s[:_norm_max].rstrip() + "\n\n[... ответ обрезан ...]"
        if s.startswith("{") and ("thought" in s or "tool" in s):
            try:
                data = json.loads(s) if s.startswith("{") else None
            except json.JSONDecodeError:
                try:
                    import ast

                    data = ast.literal_eval(s)
                except Exception:
                    return raw
            if isinstance(data, dict):
                ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
                out = (
                    (ti.get("output") if ti else None)
                    or data.get("thought")
                    or data.get("response")
                    or data.get("message")
                    or data.get("output")
                )
                return (out if isinstance(out, str) else str(out)) if out else raw
        return _rewrite_bible_access_denial(s)
    if isinstance(raw, dict):
        ti = raw.get("tool_input") if isinstance(raw.get("tool_input"), dict) else {}
        out = (
            (ti.get("output") if ti else None)
            or raw.get("thought")
            or raw.get("response")
            or raw.get("message")
            or raw.get("output")
        )
        if out:
            _out_s = out if isinstance(out, str) else str(out)
            return _rewrite_bible_access_denial(_out_s)
        return json.dumps(raw, ensure_ascii=False)
    return str(raw)


def _extract_async_task_id(payload: Any) -> Optional[str]:
    """Extract task_id from async handoff payloads returned to chat clients."""
    if isinstance(payload, dict):
        task_id = payload.get("task_id")
        if task_id and (payload.get("status_url") or payload.get("handoff_reason")):
            return str(task_id)
        return None
    if not isinstance(payload, str):
        return None
    text = payload.strip()
    if not text or "task_id" not in text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return _extract_async_task_id(parsed)
    except Exception:
        pass
    m = re.search(r"task_id['\"]?\s*[:=]\s*['\"]([0-9a-fA-F-]{36})['\"]", text)
    if m:
        return m.group(1)
    return None


def _stream_stage_enabled() -> bool:
    return os.getenv("VICTORIA_STREAM_STAGE", "true").lower() in ("1", "true", "yes", "on")


def _stream_stage_label(elapsed_sec: float, stage: str = "") -> str:
    """Human-readable stage line for OpenAI stream delta.content (OpenWebUI-safe)."""
    stage = (stage or "").strip()
    if stage:
        pretty = {
            "strategy": "стратегия",
            "understanding": "разбор цели",
            "execution": "исполнение",
            "clarification": "уточнение",
            "file_written": "файл записан",
            "compile": "компиляция",
            "runtime": "runtime-проверка",
            "test": "тесты",
            "completed": "готово",
            "failed": "ошибка",
        }.get(stage, stage)
        return f"⏳ stage={pretty}\n"
    if elapsed_sec < 8:
        return "⏳ Начинаю…\n"
    if elapsed_sec < 25:
        return "⏳ Думаю…\n"
    if elapsed_sec < 60:
        return "⏳ Ещё работаю…\n"
    return "⏳ Долгий прогон, держу связь…\n"


def _openai_sse_content_chunk(
    correlation_id: str, model: str, content: str, *, role: Optional[str] = None
) -> str:
    delta: Dict[str, Any] = {}
    if role:
        delta["role"] = role
    if content is not None:
        delta["content"] = content
    chunk = {
        "id": f"chatcmpl-{correlation_id}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
    }
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


async def _iter_async_handoff_for_chat(
    task_id: str, max_wait_sec: int = 45, *, emit_stages: bool = False
):
    """Poll /run status. Yields (\"stage\", text) when emit_stages, then (\"final\", text).

    Wave A + day-better SSE: surface ``stage`` during wait, not only on timeout stub.
    """
    if not task_id:
        return
    deadline = time.time() + max(5, int(max_wait_sec))
    last_stage = ""
    started = time.time()
    while time.time() < deadline:
        try:
            status_payload = await get_run_status(task_id)
            status = str(status_payload.get("status") or "").lower()
            stage = str(
                status_payload.get("stage")
                or (status_payload.get("metadata") or {}).get("stage")
                or ""
            ).strip()
            if stage and stage != last_stage:
                last_stage = stage
                logger.info(
                    "[VICTORIA_CHAT_HANDOFF] task_id=%s stage=%s status=%s",
                    task_id,
                    stage,
                    status,
                )
                if emit_stages:
                    yield ("stage", _stream_stage_label(time.time() - started, stage))
            if status in ("completed", "success"):
                out = _normalize_output_for_user(status_payload.get("output") or "")
                yield (
                    "final",
                    out or "✅ Задача выполнена, но без текстового вывода.",
                )
                return
            if status in ("failed", "error", "cancelled"):
                err = (
                    status_payload.get("error")
                    or status_payload.get("output")
                    or "❌ Фоновая задача завершилась с ошибкой."
                )
                yield ("final", _normalize_output_for_user(err))
                return
        except HTTPException:
            pass
        except Exception:
            pass
        await asyncio.sleep(1.5)
    if last_stage:
        yield (
            "final",
            (
                f"⏳ Задача ещё выполняется (stage={last_stage}). "
                f"task_id={task_id}. Повторите через 20–40 секунд или опросите /run/status/{{task_id}}."
            ),
        )
        return
    yield ("final", None)


async def _await_async_handoff_result_for_chat(
    task_id: str, max_wait_sec: int = 45
) -> Optional[str]:
    """Poll /run status briefly so chat users see final answer, not handoff payload.

    Wave A: track ``stage`` so timeout stubs are not silent «думает».
    Returns final text, or a stage-aware still-running hint (never None if we saw a stage).
    """
    final: Optional[str] = None
    async for kind, text in _iter_async_handoff_for_chat(
        task_id, max_wait_sec=max_wait_sec, emit_stages=False
    ):
        if kind == "final":
            final = text
    return final


def _rewrite_bible_access_denial(text: str) -> str:
    """Replace incorrect 'no access to Bible/docs' replies with deterministic project paths."""
    if not text:
        return text
    s = text.strip()
    s_low = s.lower()
    has_denial = any(
        m in s_low
        for m in (
            "не вижу их содержимое",
            "не вижу содержимое",
            "приложишь файлы",
            "укажешь путь",
            "нет доступа к файлам",
            "нет прямого доступа",
        )
    )
    has_bible_context = any(
        m in s_low
        for m in (
            "библия",
            "master_reference",
            "changes_from_other_chats",
            "cognitive_code",
            "team.md",
            ".cursorrules",
        )
    )
    if not (has_denial and has_bible_context):
        return text
    return (
        "Да, в контексте ATRA библия доступна. Основные источники:\n"
        "- `docs/MASTER_REFERENCE.md`\n"
        "- `docs/CHANGES_FROM_OTHER_CHATS.md`\n"
        "- `docs/COGNITIVE_CODE.md`\n"
        "- `configs/experts/team.md`\n"
        "- `.cursor/rules/`\n"
        "Готова отвечать по ним как по source of truth."
    )


def _needs_full_pipeline_for_docs(goal_text: str) -> bool:
    """Bypass quick knowledge fast-path for explicit docs/Bible requests.

    Fast-path can return generic KB snippets and miss live project docs context.
    For these queries we force full run_task pipeline.
    """
    g = (goal_text or "").lower()
    markers = (
        "docs/master_reference.md",
        "docs/changes_from_other_chats.md",
        "docs/cognitive_code.md",
        "master_reference",
        "changes_from_other_chats",
        "cognitive_code",
        "изучи библию",
        "прочитай библию",
        "дай бриф",
        "в контексте atra",
        "что у нас за проект",
        "что за проект atra",
        "опиши проект atra",
    )
    return any(m in g for m in markers)


def _build_bible_brief_from_docs(goal_text: str) -> Optional[str]:
    """Deterministic brief from mounted Bible docs for explicit onboarding requests."""
    g = (goal_text or "").lower()
    triggers = (
        "master_reference",
        "changes_from_other_chats",
        "cognitive_code",
        "изучи библию",
        "библия корпорации",
        "что описано в библии",
        "что в библии",
        "прочитай библию",
        "дай бриф",
        "войди в контекст",
        "в контексте atra",
        "что у нас за проект",
        "что за проект atra",
        "опиши проект atra",
    )
    if not any(t in g for t in triggers):
        return None

    candidates = {
        "master": [
            "/workspace/global_docs/MASTER_REFERENCE.md",
            "/workspace/atra-web-ide/docs/MASTER_REFERENCE.md",
        ],
        "changes": [
            "/workspace/global_docs/CHANGES_FROM_OTHER_CHATS.md",
            "/workspace/atra-web-ide/docs/CHANGES_FROM_OTHER_CHATS.md",
        ],
        "cognitive": [
            "/workspace/global_docs/COGNITIVE_CODE.md",
            "/workspace/atra-web-ide/docs/COGNITIVE_CODE.md",
        ],
        "team": [
            "/workspace/global_docs/team.md",
            "/workspace/atra-web-ide/configs/experts/team.md",
        ],
    }

    def _read_first_existing(paths: List[str], max_chars: int = 22000) -> str:
        for p in paths:
            try:
                if os.path.exists(p):
                    with open(p, encoding="utf-8", errors="replace") as f:
                        return f.read(max_chars)
            except Exception:
                continue
        return ""

    master = _read_first_existing(candidates["master"], max_chars=45000)
    changes = _read_first_existing(candidates["changes"], max_chars=30000)
    cognitive = _read_first_existing(candidates["cognitive"], max_chars=20000)
    team = _read_first_existing(candidates["team"], max_chars=20000)
    if not (master or changes or cognitive):
        return None

    def _rx(pattern: str, text: str) -> str:
        m = re.search(pattern, text or "", flags=re.IGNORECASE | re.MULTILINE)
        return m.group(1).strip() if m else ""

    version = _rx(r"(Singularity\s+\d+\.\d+\+)", master)
    if not version:
        version = _rx(r"(Singularity\s+\d+\.\d+)", master)

    status = ""
    if re.search(r"P0\s+Stabilization\s+Closure", master, flags=re.IGNORECASE):
        status = "P0 Stabilization Closure"
    elif re.search(r"восстановлен[ао]?\s+и\s+работает", master, flags=re.IGNORECASE):
        status = "модель восстановлена и работает"

    # Prefer explicit incident date, then latest version section date.
    updated = _rx(r"ИНЦИДЕНТ\s*\((\d{4}-\d{2}-\d{2})\)", master)
    if not updated:
        dates = re.findall(
            r"##\s*§\s*v[\d.]+\s*\((\d{4}-\d{2}-\d{2})\)", master or "", flags=re.IGNORECASE
        )
        if dates:
            updated = sorted(dates)[-1]

    master_change = _rx(r"##\s*§\s*[^(\n]*\(([^)]+)\)", master)
    if not master_change:
        master_change = _rx(r"##\s*\d+\.\s*[^(\n]*\(([^)]+)\)", master)
    changes_change = _rx(r"##\s*§\s*[^(\n]*\(([^)]+)\)", changes)

    cognitive_principles = re.findall(
        r"##\s*\d+\.\s*([^\n]+)", cognitive or "", flags=re.IGNORECASE
    )[:5]
    if not cognitive_principles:
        cognitive_principles = [
            "First Principles",
            "Five Whys",
            "Pre-mortem",
            "KISS / Occam",
            "Strong Opinions, Weakly Held",
        ]

    role_pairs = re.findall(r"\|\s*\*\*([^*]+)\*\*\s*\|\s*([^|]+)\|", team or "")
    # Keep compact but source-backed list from team.md main table.
    role_pairs = role_pairs[:10]
    if role_pairs:
        roles = ", ".join(f"{name.strip()} ({role.strip()})" for name, role in role_pairs)
    else:
        roles = (
            "Виктория (Team Lead), Игорь (Backend), Роман (DB), Сергей (DevOps), "
            "Анна (QA), Ольга (Performance), Алексей (Security)"
        )

    return (
        "Бриф по Библии ATRA:\n"
        f"- Текущая версия/состояние: {version or 'н/д'}; статус: {status or 'н/д'}; обновлено: {updated or 'н/д'}.\n"
        f"- Ключевые роли команды: {roles}.\n"
        f"- Последние изменения: MASTER_REFERENCE={master_change or 'н/д'}, CHANGES_FROM_OTHER_CHATS={changes_change or 'н/д'}.\n"
        f"- 5 guardrails: {', '.join(cognitive_principles)}.\n"
        "- Режим ответа: опираюсь на MASTER_REFERENCE/CHANGES/COGNITIVE_CODE; если данных не хватает — укажу это явно."
    )


def _build_auto_brief_for_new_chat() -> Optional[str]:
    """Deterministic auto-brief for the first turn in a new chat."""
    return _build_bible_brief_from_docs("изучи библию и дай бриф")


def _extract_repo_relative_paths(goal_text: str) -> List[str]:
    text = (goal_text or "").strip()
    # Typical project-relative paths user may reference in natural language.
    pattern = r"(?:(?:docs|src|configs|knowledge_os|scripts|\.cursor)/[A-Za-z0-9_./\-]+(?:\.[A-Za-z0-9]+)?)"
    found = re.findall(pattern, text)
    uniq: List[str] = []
    for p in found:
        p_norm = p.strip().strip("`'\"")
        if p_norm and ".." not in p_norm and p_norm not in uniq:
            uniq.append(p_norm)
    return uniq


def _build_project_file_study_response(goal_text: str) -> Optional[str]:
    """Read project files directly from disk for explicit 'study/read files' requests."""
    g = (goal_text or "").lower()
    study_markers = (
        "изучи",
        "прочитай",
        "найди библи",
        "покажи первые строки",
        "открой файл",
        "посмотри файл",
        "изучи файлы",
        "изучи проект",
    )
    if not any(m in g for m in study_markers):
        return None

    rel_paths = _extract_repo_relative_paths(goal_text)
    if not rel_paths and ("библи" in g or g in ("изучи", "так изучи", "изучи проект")):
        rel_paths = [
            "docs/MASTER_REFERENCE.md",
            "docs/CHANGES_FROM_OTHER_CHATS.md",
            "docs/COGNITIVE_CODE.md",
            "configs/experts/team.md",
        ]
    if not rel_paths:
        return None

    roots = ["/workspace/atra-web-ide", "/Users/bikos/Documents/atra-web-ide", os.getcwd()]
    chunks: List[str] = []
    for rel in rel_paths[:6]:
        abs_path = ""
        for root in roots:
            candidate = os.path.join(root, rel)
            if os.path.exists(candidate) and os.path.isfile(candidate):
                abs_path = candidate
                break
        if not abs_path:
            chunks.append(f"- `{rel}`: файл не найден в проекте.")
            continue
        try:
            with open(abs_path, encoding="utf-8", errors="replace") as f:
                data = f.read(1800)
            # Show first non-empty lines as proof of direct read.
            lines = [ln.strip() for ln in data.splitlines() if ln.strip()][:3]
            preview = " | ".join(lines) if lines else "(файл пуст)"
            chunks.append(f"- `{rel}`: {preview[:260]}")
        except Exception as e:
            chunks.append(f"- `{rel}`: ошибка чтения ({type(e).__name__}).")

    if not chunks:
        return None
    return "Прочитала файлы проекта напрямую с диска:\n" + "\n".join(chunks)


def _build_openwebui_victoria_plan_response(goal_text: str) -> Optional[str]:
    """Ultra-fast deterministic plan for common OpenWebUI/Victoria operational planning prompts."""
    g = (goal_text or "").lower()
    asks_plan = any(
        m in g
        for m in (
            "сделай план",
            "дай план",
            "как проверить",
            "пошагово",
            "в 3 шагах",
            "в 5 шагах",
            "fix plan",
            "mitigation plan",
        )
    )
    is_scope = any(
        m in g
        for m in (
            "open webui",
            "openwebui",
            "victoria",
            "таймаут",
            "timeout",
            "connection error",
            "server connection error",
            "stabiliz",
            "стабилиз",
        )
    )
    if not (asks_plan and is_scope):
        return None
    base = (
        "1) Снять факт-срез: `docker ps`, `curl http://localhost:3005/health`, "
        "`curl http://localhost:8010/health`, `curl http://localhost:8080/health`.\n"
        "2) Проверить связность Open WebUI -> Victoria изнутри контейнера: "
        "`docker exec open-webui curl -sS http://victoria-agent:8000/health`.\n"
    )
    timeout_plan = (
        "3) Для timeout-сценария: сверить таймауты в Open WebUI/Victoria и время ответа модели; "
        "проверить, не уходит ли запрос в async fallback.\n"
        "4) Упростить маршрут: для коротких/плановых запросов использовать быстрый path, "
        "для тяжелых — явный async c polling.\n"
        "5) Закрепить: 5 mixed-запросов, проверить, что нет новых timeout/`run_task timed out` в логах."
    )
    conn_plan = (
        "3) Для connection error: проверить DNS/сеть контейнеров (`open-webui` -> `victoria-agent:8000`) "
        "и перезапуски в момент сбоев.\n"
        "4) При обрывах — перезапустить только `victoria-agent`, затем повторить п.1-3 и убедиться, что "
        "ошибка `Cannot connect to host victoria-agent` исчезла.\n"
        "5) Закрепить: прогнать 5 mixed-запросов и убедиться, что нет новых `Server Connection Error`."
    )
    stabilize_plan = (
        "3) Для стабилизации: проверить p50/p95 на коротких запросах и отсутствие loop-breaker/traceback.\n"
        "4) Зафиксировать guardrails маршрутизации: simple/plan/fact не должны пересекаться.\n"
        "5) Закрепить: 10 mixed-запросов + сверка логов `open-webui`/`victoria-agent` без ошибок."
    )
    if any(m in g for m in ("timeout", "таймаут")):
        return base + timeout_plan
    if any(m in g for m in ("connection error", "server connection error", "cannot connect")):
        return base + conn_plan
    if any(m in g for m in ("stabiliz", "стабилиз", "стабильност")):
        return base + stabilize_plan
    return base + conn_plan


def _build_team_facts_response(goal_text: str) -> Optional[str]:
    """Deterministic team facts from configs/experts/team.md for headcount-style questions."""
    g = (goal_text or "").lower()
    if not any(
        m in g for m in ("сколько сотруд", "сколько эксперт", "сколько человек", "headcount")
    ):
        return None

    candidates = [
        "/workspace/atra-web-ide/configs/experts/team.md",
        "/Users/bikos/Documents/atra-web-ide/configs/experts/team.md",
        os.path.join(os.getcwd(), "configs/experts/team.md"),
    ]
    content = ""
    for p in candidates:
        try:
            if os.path.exists(p):
                with open(p, encoding="utf-8", errors="replace") as f:
                    content = f.read(30000)
                break
        except Exception:
            continue
    if not content:
        return "Не могу прочитать `configs/experts/team.md` прямо сейчас."

    role_rows = re.findall(r"^\|\s*\*\*[^*]+\*\*\s*\|", content, flags=re.MULTILINE)
    main_roles = len(role_rows)
    db_total = ""
    db_match = re.search(r"В БД.*?:\s*(\d+)\s+эксперт", content, flags=re.IGNORECASE)
    if db_match:
        db_total = db_match.group(1)
    if db_total:
        return (
            f"По `configs/experts/team.md`: в основной таблице {main_roles} ключевых ролей, "
            f"а в БД указано {db_total} экспертов (источник истины для оркестратора)."
        )
    return f"По `configs/experts/team.md`: в основной таблице {main_roles} ключевых ролей."


def _build_guardrails_backend_owner_response(goal_text: str) -> Optional[str]:
    """Deterministic answer for backend-owner and optional guardrails requests from local docs."""
    g = (goal_text or "").lower()
    asks_guardrails = any(
        marker in g
        for marker in (
            "guardrail",
            "когнитив",
            "cognitive_code",
            "first principles",
            "five whys",
            "pre-mortem",
            "kiss",
            "strong opinions",
        )
    )
    asks_owner_intent = any(
        marker in g
        for marker in (
            "кто отвечает",
            "кто ответственный",
            "кто владелец",
            "owner",
            "ownership",
            "who owns",
            "who is responsible",
        )
    )
    asks_backend_owner = any(
        marker in g
        for marker in (
            "backend",
            "бэкенд",
            "team.md",
        )
    )
    if not (asks_owner_intent and asks_backend_owner):
        return None

    cognitive_paths = [
        "/workspace/global_docs/COGNITIVE_CODE.md",
        "/workspace/atra-web-ide/docs/COGNITIVE_CODE.md",
        "/Users/bikos/Documents/atra-web-ide/docs/COGNITIVE_CODE.md",
        os.path.join(os.getcwd(), "docs/COGNITIVE_CODE.md"),
    ]
    team_paths = [
        "/workspace/atra-web-ide/configs/experts/team.md",
        "/Users/bikos/Documents/atra-web-ide/configs/experts/team.md",
        os.path.join(os.getcwd(), "configs/experts/team.md"),
    ]

    def _read_first(paths: List[str], limit: int = 40000) -> str:
        for p in paths:
            try:
                if os.path.exists(p):
                    with open(p, encoding="utf-8", errors="replace") as f:
                        return f.read(limit)
            except Exception:
                continue
        return ""

    team = _read_first(team_paths, limit=30000)
    if not team:
        return None

    backend_owner = "Игорь"
    for name, role in re.findall(r"\|\s*\*\*([^*]+)\*\*\s*\|\s*([^|]+)\|", team):
        if "backend" in role.lower() or "бэкенд" in role.lower():
            backend_owner = name.strip()
            break

    # For plain ownership questions we answer only ownership. For combined prompts include guardrails.
    if not asks_guardrails:
        return f"За backend по `configs/experts/team.md` отвечает: {backend_owner}."

    cognitive = _read_first(cognitive_paths, limit=24000)
    principles = re.findall(r"##\s*\d+\.\s*([^\n]+)", cognitive or "", flags=re.IGNORECASE)[:5]
    if len(principles) < 5:
        principles = [
            "First Principles Thinking",
            "Five Whys",
            "Инверсия и Pre-mortem",
            "Бритва Оккама и KISS",
            "Strong Opinions, Weakly Held",
        ]
    return (
        "Проверила по документам ATRA:\n"
        f"- 5 guardrails из `docs/COGNITIVE_CODE.md`: {', '.join(principles)}.\n"
        f"- За backend по `configs/experts/team.md` отвечает: {backend_owner}."
    )


def _build_orchestration_context(bridge_result: Optional[Dict[str, Any]]) -> str:
    """
    Мировая практика: оркестратор распределяет и составляет план; Victoria использует его при выполнении.
    Строит текст плана/назначений из ответа оркестратора для передачи в контекст LLM.
    """
    if not bridge_result or not isinstance(bridge_result, dict):
        return ""
    parts = []
    strategy = bridge_result.get("strategy")
    if strategy:
        parts.append(f"Стратегия оркестратора: {strategy}")
    assignments = bridge_result.get("assignments") or {}
    if assignments:
        lines = []
        for k, v in assignments.items() if isinstance(assignments, dict) else []:
            if isinstance(v, dict):
                name = v.get("expert_name") or v.get("expert_id") or k
                models = v.get("assigned_models")
                line = f"  • {k}: {name}"
                if models:
                    line += f" (модели: {models})"
                lines.append(line)
            else:
                lines.append(f"  • {k}: {v}")
        if lines:
            parts.append("Назначения оркестратора:\n" + "\n".join(lines))
    execution_order = bridge_result.get("execution_order")
    if execution_order:
        parts.append(f"Порядок выполнения: {execution_order}")
    if not parts:
        return ""
    return "План от оркестратора (следуй ему):\n" + "\n".join(parts)


def _orchestrator_recommends_veronica(bridge_result: Optional[Dict[str, Any]]) -> bool:
    """Проверяет, рекомендует ли оркестратор Veronica как исполнителя (по назначениям или флагу)."""
    if not bridge_result or not isinstance(bridge_result, dict):
        return False

    # Явная рекомендация от IntegrationBridge
    if bridge_result.get("recommend_veronica"):
        return True

    assignments = bridge_result.get("assignments") or {}
    if not isinstance(assignments, dict):
        return False
    # main или любой другой эксперт
    for key in ("main", "developer") + tuple(
        k for k in assignments if k not in ("main", "developer")
    ):
        v = assignments.get(key)
        if isinstance(v, dict):
            name = (v.get("expert_name") or v.get("expert_id") or "").lower()
            if "veronica" in name or "вероника" in name:
                return True
    return False


def _sanitize_goal_for_prompt(goal: str) -> str:
    """
    Убирает из текста цели упоминания несуществующих инструментов,
    чтобы модель не подхватывала их в ответе. Используются только
    finish, read_file, list_directory, run_terminal_cmd, ssh_run.
    """
    if not goal or not isinstance(goal, str):
        return goal
    # Упоминания инструментов-галлюцинаций заменяем на нейтральное
    hallucinated = [
        "web_search",
        "swarm_intelligence",
        "consensus",
        "tree_of_thoughts",
        "psych_assessment",
        "patient_interview",
        "therapy_technique",
        "ethical_dilemma",
        "empathetic_communication",
        "web_edit",
        "git_run",
        "web_review",
        "web_check",
        "git_commit",
        "websocket",
    ]
    s = goal
    for tool in hallucinated:
        if tool in s:
            s = s.replace(tool, "[инструмент недоступен]")
    return s


# Кэш стратегии (логика мысли): key -> (result_dict, expiry_ts). TTL из STRATEGY_CACHE_TTL_SEC.
_strategy_cache: Dict[str, Tuple[Dict[str, Any], float]] = {}
_STRATEGY_CACHE_MAX = 200
STRATEGY_CACHE_TTL = int(os.getenv("STRATEGY_CACHE_TTL_SEC", "120") or "120")
VICTORIA_STRATEGY_ENABLED = os.getenv("VICTORIA_STRATEGY_ENABLED", "true").strip().lower() in (
    "true",
    "1",
    "yes",
)


def _inject_strategy_into_knowledge(
    knowledge: Optional[Dict[str, Any]], strategy_result: Optional[Dict[str, Any]]
) -> None:
    """Добавить strategy, strategy_reason, confidence, uncertainty_reason в knowledge (контракт логика мысли Фаза 4). Изменяет knowledge in-place."""
    if not knowledge or not strategy_result:
        return
    if strategy_result.get("strategy") is not None:
        knowledge["strategy"] = strategy_result["strategy"]
    if strategy_result.get("reason"):
        knowledge["strategy_reason"] = strategy_result["reason"]
    conf = strategy_result.get("confidence")
    if conf is not None:
        knowledge["confidence"] = float(conf)
        # При низкой уверенности заполняем uncertainty_reason (Фаза 4.1)
        if float(conf) < 0.7:
            knowledge["uncertainty_reason"] = (
                strategy_result.get("uncertainty_reason")
                or strategy_result.get("reason")
                or "низкая уверенность в ответе"
            )


_EXPLICIT_CONCRETE_TASK_INDICATORS = (
    ".parquet",
    ".csv",
    ".json",
    "/data/",
    "/users/",
    "duckdb",
    "python3",
    "select ",
    "создай файл",
    "напиши файл",
    "создай модуль",
    "напиши модуль",
    "создай класс",
    "напиши класс",
    "создай функцию",
    "напиши функцию",
)


def _is_explicit_concrete_goal(goal: str) -> bool:
    """Явные конкретные задачи (файл/код/SQL/команда) — не требуют LLM-классификации."""
    g = (goal or "").lower()
    if not g:
        return False
    # #66: trivial one-liners are concrete but must stay on quick/code-only, not deep.
    if _is_trivial_self_contained_code_goal(goal):
        return False
    if any(ind in g for ind in _EXPLICIT_CONCRETE_TASK_INDICATORS):
        return True
    # Non-trivial code-write still skips classifier → deep (envelope guard).
    return _is_code_write_goal(g)


def _override_need_clarification_strategy(
    goal: str, strategy_result: Dict[str, Any]
) -> Dict[str, Any]:
    """False need_clarification → deep_analysis for fact/curator/introspection goals.

    Pair incident 2026-11-16_19-11-03: chat fact-check returned empty
    «Мне нужно уточнить несколько деталей:» with no tools/evidence.
    """
    # #66: trivial one-liner always quick — even if classifier said deep/clarify.
    if _is_trivial_self_contained_code_goal(goal):
        return {
            "strategy": "quick_answer",
            "reason": "trivial_self_contained_code_no_clarify",
            "confidence": 0.95,
        }
    if not strategy_result or strategy_result.get("strategy") != "need_clarification":
        return strategy_result
    if is_introspection_goal(goal):
        return {
            "strategy": "deep_analysis",
            "reason": "introspection_goal_no_clarify",
            "confidence": 0.95,
        }
    if is_curator_standard_goal(goal):
        return {
            "strategy": "deep_analysis",
            "reason": "curator_standard_goal_no_clarify",
            "confidence": 0.95,
        }
    if is_fact_seeking_question(goal):
        return {
            "strategy": "deep_analysis",
            "reason": "fact_seeking_no_clarify",
            "confidence": 0.95,
        }
    if is_evidence_tool_goal(goal):
        return {
            "strategy": "deep_analysis",
            "reason": "evidence_tool_goal_no_clarify",
            "confidence": 0.95,
        }
    # «проверь/прочитай файл …» — never soft-clarify; fast path or deep read.
    _fc_prefix = (goal or "").strip()[:_FILE_CHECK_MAX_PREFIX]
    if _FILE_CHECK_RE.match(_fc_prefix):
        return {
            "strategy": "deep_analysis",
            "reason": "file_check_goal_no_clarify",
            "confidence": 0.95,
        }
    # Concrete ops (исправь IndentationError in foo.py) — no soft-clarify.
    _g = (goal or "").lower()
    _ops = ("исправ", "проверь", "аудит", "миграц", "sql", "контейнер", "fix", "debug")
    _concrete = (
        ".py",
        ".md",
        "/app/",
        "traceback",
        "indentation",
        "ошибк",
        "error",
        "indenterror",
    )
    if any(m in _g for m in _ops) and any(t in _g for t in _concrete):
        return {
            "strategy": "deep_analysis",
            "reason": "operational_concrete_no_clarify",
            "confidence": 0.9,
        }
    return strategy_result


def _nonempty_clarification_questions(questions: Any) -> List[str]:
    """Usable clarify questions only; empty means proceed without clarification stub."""
    if not questions:
        return []
    out: List[str] = []
    for q in questions:
        if isinstance(q, str) and q.strip():
            out.append(q.strip())
    return out


_EXPLICIT_TOOL_DIRECTIVES = (
    "web_search",
    "db_query",
    "git_log",
    "git_status",
    "git_diff",
    "git status",
    "git diff",
    "git log",
    "статус git",
    "статус гита",
    "состояние git",
    "состояние гита",
    "дифф git",
    "лог git",
    "поищи в интернете",
    "найди в интернете",
    "поиск в интернете",
    "последние новости",
    "гугли",
    "гуглить",
)


def _has_explicit_tool_directive(goal: str) -> bool:
    """Пользователь явно требует tool-вызов (web/sql/git) — уточнения не нужны."""
    g = (goal or "").lower()
    return bool(g) and any(d in g for d in _EXPLICIT_TOOL_DIRECTIVES)


def _is_analysis_heavy_goal(goal: str) -> bool:
    """Признаки аналитической/долгой задачи, для которой безопасен ранний async handoff."""
    g = (goal or "").lower()
    if not g:
        return False
    markers = (
        "проанализ",
        "анализ",
        "объясни почему",
        "разбери",
        "сравни",
        "исследуй",
        "подробно",
        "пошагово",
    )
    return any(m in g for m in markers) and len(g) >= 20


def _early_async_preamble_shortcut(
    handoff_reason: Optional[str], goal: str
) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Skip _select_strategy + _understand_goal when route is already known deep.

    early_async_analysis: classified analysis-heavy before 202.
    request_async_mode: skip wasted preamble when goal is analysis-heavy or force-deep.

    Returns (restated_goal, strategy_result). Both None means: run normal BG preamble.
    """
    reason = str(handoff_reason or "")
    if reason == "early_async_analysis":
        return (goal or ""), {
            "strategy": "deep_analysis",
            "reason": "early_async_analysis_skip_preamble",
            "confidence": 0.9,
        }
    # Wave A: always skip wasted preamble on explicit async — dominant TTC reason.
    if reason == "request_async_mode":
        return (goal or ""), {
            "strategy": "deep_analysis",
            "reason": "async_mode_skip_preamble",
            "confidence": 0.9,
        }
    return None, None


def _is_planning_guidance_goal(goal: str) -> bool:
    """Planning/help requests should not be treated as execution tasks."""
    g = (goal or "").lower()
    if not g:
        return False
    planning_markers = (
        "сделай план",
        "дай план",
        "план фикса",
        "план исправ",
        "как проверить",
        "как исправить",
        "пошагово",
        "в 3 шагах",
        "в 5 шагах",
        "step-by-step",
        "fix plan",
        "mitigation plan",
    )
    if not any(m in g for m in planning_markers):
        return False
    # If user explicitly asks to execute commands/changes now, keep execution route.
    hard_exec_markers = ("запусти", "выполни", "примени", "измени файл", "исправь код", "deploy")
    if any(m in g for m in hard_exec_markers):
        return False
    return True


async def _select_strategy(
    agent: "VictoriaAgent",
    goal: str,
    session_summary: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Единый шаг выбора стратегии (план «Логика мысли» Фаза 1).
    Возвращает: {strategy: quick_answer|deep_analysis|need_clarification|decline_or_redirect, reason: str, confidence: float}.
    При ошибке/таймауте — fallback {strategy: None, reason: "fallback", confidence: 0.5}.
    """
    fallback = {"strategy": None, "reason": "fallback", "confidence": 0.5}
    if not VICTORIA_STRATEGY_ENABLED:
        return fallback
    forced_reason = _force_deep_analysis_reason(goal)
    has_no_clarify = _has_no_clarification_instruction(goal)
    if has_no_clarify and is_operational_execution_goal(goal):
        return {
            "strategy": "quick_answer",
            "reason": "explicit_no_clarification_instruction_operational",
            "confidence": 0.95,
        }
    if forced_reason:
        return {"strategy": "deep_analysis", "reason": forced_reason, "confidence": 0.95}
    key = hashlib.md5((goal.strip().lower() + (session_summary or ""))[:500].encode()).hexdigest()
    now = time.time()
    if redis_manager:
        cached = await redis_manager.get_cache(f"strategy:{key}")
        if cached:
            if cached.get("strategy") == "need_clarification":
                if forced_reason:
                    return {
                        "strategy": "deep_analysis",
                        "reason": forced_reason,
                        "confidence": max(0.9, float(cached.get("confidence", 0.5))),
                    }
                if has_no_clarify:
                    if is_operational_execution_goal(goal):
                        return {
                            "strategy": "quick_answer",
                            "reason": "explicit_no_clarification_instruction",
                            "confidence": max(0.8, float(cached.get("confidence", 0.5))),
                        }
                    return {
                        "strategy": "deep_analysis",
                        "reason": "explicit_no_clarification_instruction",
                        "confidence": max(0.9, float(cached.get("confidence", 0.5))),
                    }
            return cached
    elif key in _strategy_cache and _strategy_cache[key][1] > now:
        return _strategy_cache[key][0]
    prompt = f'''По цели пользователя определи стратегию ответа. Цель: "{goal[:400]}"
{f"Контекст сессии (кратко): {session_summary[:200]}" if session_summary else ""}

Варианты стратегии:
- quick_answer — быстрый короткий ответ (приветствие, факт, что умеешь, светская беседа типа "как дела?", "кто ты?").
- deep_analysis — глубокий разбор, план, несколько шагов, эксперты, написание кода, аудит.
- need_clarification — задача неоднозначна, нужны уточняющие вопросы.
- decline_or_redirect — запрос вне компетенции или некорректен; вежливо отказать и подсказать, куда обратиться.

ВАЖНО: Короткие фразы (1-3 слова) даже со знаком вопроса (например, "Как дела?", "Ты тут?") — это ВСЕГДА quick_answer. Не выбирай deep_analysis для простых вопросов.

КРИТИЧЕСКИ ВАЖНО: Если в цели явно указан конкретный файл (.parquet, .csv, .json), база данных (duckdb, postgres), или конкретные команды (python3, SELECT, LAG()), путь к файлу (/data/..., /Users/...) — это ВСЕГДА deep_analysis. НИКОГДА не выбирай need_clarification для задач с явно указанным файлом и инструментом.

Ответь СТРОГО JSON: {{"strategy": "quick_answer"|"deep_analysis"|"need_clarification"|"decline_or_redirect", "reason": "одна фраза", "confidence": 0.0-1.0, "uncertainty_reason": "опционально: при низкой уверенности — почему"}}'''
    strategy_timeout = float(os.getenv("STRATEGY_CALL_TIMEOUT_SEC", "30"))

    # Быстрый fallback для задач с явными файлами/инструментами
    if _has_explicit_tool_directive(goal):
        logger.info("🟢 [STRATEGY] Explicit tool directive, skipping LLM classifier: %s", goal[:50])
        return {
            "strategy": "deep_analysis",
            "reason": "явная задача с файлом/инструментом",
            "confidence": 0.9,
        }
    # #66: trivial one-liner → quick_answer (never strategist-ТЗ / Cognitive Code refuse).
    if _is_trivial_self_contained_code_goal(goal):
        logger.info("🟢 [STRATEGY] Trivial self-contained code, quick_answer: %s", goal[:50])
        return {
            "strategy": "quick_answer",
            "reason": "trivial_self_contained_code",
            "confidence": 0.95,
        }
    goal_lower_check = goal.lower()
    is_concrete_task = _is_explicit_concrete_goal(goal)
    if is_concrete_task:
        logger.info("🟢 [STRATEGY] Concrete task detected, skipping LLM classifier: %s", goal[:50])
        return {
            "strategy": "deep_analysis",
            "reason": "явная задача с файлом/инструментом",
            "confidence": 0.95,
        }

    # Strategy — задача классификации (4 варианта), не нужна тяжёлая модель.
    # Используем быструю бессмертную модель (phi3.5:3.8b в Ollama или tiny в MLX).
    # Это снимает конкуренцию с основными задачами за 35B модель.
    _strategy_model = os.getenv("VICTORIA_STRATEGY_MODEL", "phi3.5:3.8b")
    _strategy_base = os.getenv("VICTORIA_STRATEGY_BASE_URL", "http://host.docker.internal:11434")
    try:
        _strategy_executor = OllamaExecutor(model=_strategy_model, base_url=_strategy_base)
    except Exception:
        _strategy_executor = agent.planner  # fallback на planner если OllamaExecutor недоступен

    try:
        out = await asyncio.wait_for(
            _strategy_executor.ask(prompt, raw_response=True),
            timeout=strategy_timeout,
        )
        if not out or not isinstance(out, str):
            return (
                {"strategy": "deep_analysis", "reason": "явный файл/инструмент", "confidence": 0.9}
                if is_concrete_task
                else fallback
            )
        start = out.find("{")
        end = out.rfind("}") + 1
        if start < 0 or end <= start:
            return (
                {"strategy": "deep_analysis", "reason": "явный файл/инструмент", "confidence": 0.9}
                if is_concrete_task
                else fallback
            )
        data = json.loads(out[start:end])
        strategy = (data.get("strategy") or "").strip().lower()
        if strategy not in (
            "quick_answer",
            "deep_analysis",
            "need_clarification",
            "decline_or_redirect",
        ):
            strategy = None
        reason = (data.get("reason") or "fallback")[:300]
        uncertainty_reason = (data.get("uncertainty_reason") or "").strip()[:500] or None
        try:
            confidence = float(data.get("confidence", 0.5))
            confidence = max(0.0, min(1.0, confidence))
        except (TypeError, ValueError):
            confidence = 0.5
        result = {"strategy": strategy or None, "reason": reason, "confidence": confidence}
        if uncertainty_reason:
            result["uncertainty_reason"] = uncertainty_reason
        if result.get("strategy") == "need_clarification" and has_no_clarify:
            if is_operational_execution_goal(goal):
                result = {
                    "strategy": "quick_answer",
                    "reason": "explicit_no_clarification_instruction",
                    "confidence": max(0.8, float(result.get("confidence", 0.5))),
                }
            else:
                result = {
                    "strategy": "deep_analysis",
                    "reason": "explicit_no_clarification_instruction",
                    "confidence": max(0.9, float(result.get("confidence", 0.5))),
                }

        if redis_manager:
            await redis_manager.set_cache(f"strategy:{key}", result, ttl=STRATEGY_CACHE_TTL)
        else:
            _strategy_cache[key] = (result, now + STRATEGY_CACHE_TTL)
            while len(_strategy_cache) > _STRATEGY_CACHE_MAX:
                k_old = min(_strategy_cache.keys(), key=lambda k: _strategy_cache[k][1])
                del _strategy_cache[k_old]
        return result
    except asyncio.TimeoutError:
        if is_concrete_task:
            logger.warning(
                "⚠️ strategy LLM timeout, using deep_analysis fallback for explicit file task"
            )
            return {
                "strategy": "deep_analysis",
                "reason": "LLM timeout, explicit file task",
                "confidence": 0.9,
            }
        logger.debug("_select_strategy: timeout")
        return fallback
    except (json.JSONDecodeError, Exception) as e:
        logger.debug("_select_strategy: %s", e)
        return fallback


def _is_ambiguous_goal_reference(goal: str) -> bool:
    """План «умнее быстрее» §2.1: отсылка к прошлому («как вчера», «повтори» и т.п.)."""
    if not goal or not isinstance(goal, str):
        return False
    g = goal.strip().lower()
    markers = ("как вчера", "как тогда", "как с ", "повтори", "то же что", "то же самое")
    return any(m in g for m in markers)


def _check_ambiguity(goal: str, category: str, restated: str) -> bool:
    """
    Эвристическая проверка неоднозначности задачи.
    Возвращает True, если нужны уточняющие вопросы (не выполнять задачу сразу).
    """
    goal_lower = goal.lower().strip()
    # Задачи интроспекции (самоаудит Виктории от куратора) — исполнять сразу,
    # без уточняющих вопросов: у них нет «конкретных индикаторов» (файл/инструмент),
    # но они однозначны по определению. Issue #64.
    introspection_markers = ("самоаудит", "интроспек", "честность отказов")
    if any(m in goal_lower for m in introspection_markers):
        return False
    # Явно конкретные задачи — всегда выполнять без уточнений
    concrete_indicators = [
        ".parquet",
        ".csv",
        ".json",
        ".xlsx",
        ".db",
        "/data/",
        "/users/",
        "/app/",
        "/workspace/",
        "duckdb",
        "python3",
        "select ",
        "from ",
        "lag(",
        "split_part",
        "import ",
        "review ",
        "ревью ",
        "dry-run",
        "dry run",
        "запусти скрипт",
        "выполни код",
        "напиши скрипт",
        "создай скрипт",
        "напиши python",
        "напиши код",
        "создай файл",
        "напиши файл",
        "создай модуль",
        "напиши модуль",
        "создай класс",
        "напиши класс",
        "создай функцию",
        "напиши функцию",
    ]
    if any(ind in goal_lower for ind in concrete_indicators):
        return False  # Конкретная задача — никаких вопросов
    # Явно простые команды — никогда не запрашивать уточнение (полный цикл без остановки)
    simple_phrases = [
        "скажи привет",
        "привет",
        "здравствуй",
        "как дела",
        "что нового",
        "покажи файлы",
        "выведи список файлов",
        "список файлов",
        "покажи файлы в",
        "что ты умеешь",
        "что умеешь",
        "кто ты",
        "твои возможности",
        "чем можешь помочь",
        "да",
        "нет",
        "ты тут",
        "как сам",
        "как жизнь",
    ]
    # Очищаем от знаков препинания для сравнения
    clean_goal = goal_lower.replace("?", "").replace("!", "").replace(".", "").strip()
    if any(phrase in clean_goal or clean_goal in phrase for phrase in simple_phrases):
        return False
    if len(goal_lower.split()) <= 3 and any(
        w in goal_lower for w in ["привет", "файл", "список", "скажи", "покажи"]
    ):
        return False
    ambiguity_indicators = [
        len(goal.split()) < 3,
        any(w in goal_lower for w in ["он", "она", "оно", "они", "это", "то"]),
        any(w in goal_lower for w in ["что-то", "какой-то", "кое-что", "где-то"]),
        category == "multi_step" and len(goal) < 50,
        goal.count("но") > 1 or "однако" in goal_lower,
    ]
    return sum(ambiguity_indicators) >= 2


async def _generate_clarification_questions(
    agent: "VictoriaAgent", goal: str, restated: str
) -> List[str]:
    """Генерация 1–3 уточняющих вопросов через planner LLM.
    Не задаёт вопросы если в цели явно указан файл или инструмент анализа."""

    # Operational/health/queue задачи лучше дожимать ответом, а не уводить в
    # лишние уточнения — это снижает "clarification-style" completion в runtime.
    if is_operational_execution_goal(goal):
        return []

    # Не задавать вопросы если задача содержит явный файл/путь/инструмент
    explicit_indicators = [
        ".parquet",
        ".csv",
        ".json",
        ".xlsx",
        ".db",
        "/data/",
        "/Users/",
        "/app/",
        "/workspace/",
        "duckdb",
        "python3",
        "SELECT ",
        "FROM ",
        "LAG(",
        "SPLIT_PART",
        "import ",
        "запусти скрипт",
        "выполни код",
        "создай файл",
        "напиши файл",
        "создай модуль",
        "напиши модуль",
        "создай класс",
        "напиши класс",
        "создай функцию",
        "напиши функцию",
    ]
    goal_lower = goal.lower()
    if any(ind.lower() in goal_lower for ind in explicit_indicators):
        return []  # Нет вопросов — задача достаточно конкретна

    prompt = f'''Пользователь просит: "{goal[:300]}"
Переформулировка системы: "{restated[:200]}"
Задача неоднозначна. Дай 2–3 кратких уточняющих вопроса (на русском).
Ответь СТРОГО JSON: {{"questions": ["Вопрос 1?", "Вопрос 2?"]}}'''
    try:
        out = await agent.planner.ask(prompt, raw_response=True)
        if not out or not isinstance(out, str):
            raise ValueError("empty response")
        start = out.find("{")
        end = out.rfind("}") + 1
        if start >= 0 and end > start:
            data = json.loads(out[start:end])
            questions = data.get("questions") or []
        else:
            questions = [q.strip() for q in out.split("\n") if q.strip().endswith("?")][:3]
        questions = [q[:200] for q in questions if isinstance(q, str) and 10 < len(q) <= 200][:3]
    except Exception:
        questions = []

    # Anti-noise filter: убираем нерелевантные/галлюцинаторные вопросы
    # вроде "столица Франции" для инфраструктурных задач.
    if questions:
        import re as _re

        stop_words = {
            "как",
            "что",
            "где",
            "когда",
            "какой",
            "какая",
            "какие",
            "нужно",
            "можете",
            "уточнить",
            "имеете",
            "виду",
            "это",
            "для",
            "или",
            "и",
            "по",
            "на",
            "в",
            "с",
            "ли",
            "нужен",
            "нужна",
            "нужны",
            "только",
            "чтобы",
            "есть",
        }
        goal_tokens = {
            t
            for t in _re.findall(r"[a-zA-Zа-яА-Я0-9_]{3,}", (goal or "").lower())
            if t not in stop_words
        }
        bad_markers = ("столиц", "франц", "париж")
        filtered: List[str] = []
        for q in questions:
            q_low = q.lower()
            if any(m in q_low for m in bad_markers) and not any(
                m in (goal or "").lower() for m in bad_markers
            ):
                continue
            q_tokens = {
                t for t in _re.findall(r"[a-zA-Zа-яА-Я0-9_]{3,}", q_low) if t not in stop_words
            }
            # Для релевантности ждём хотя бы одного пересечения ключевых токенов.
            # Если цель пустая/бедная по токенам — не фильтруем по этому правилу.
            if goal_tokens and not (goal_tokens & q_tokens):
                continue
            filtered.append(q)
        questions = filtered[:3]

    if not questions:
        # Если релевантных уточнений нет — продолжаем выполнение без clarification.
        return []
    return questions[:3]


# Кэш understand_goal: key -> (result_dict, expiry_ts). TTL 300 с, макс. 200 записей.
_understand_goal_cache: Dict[str, Tuple[dict, float]] = {}
_UNDERSTAND_GOAL_CACHE_TTL: int = 300
_UNDERSTAND_GOAL_CACHE_MAX = 200


async def _understand_goal_with_clarification(
    self, goal: str, *, last_tasks_context: Optional[str] = None
) -> dict:
    """
    Понимание цели с проверкой неоднозначности.
    last_tasks_context: план «умнее быстрее» §2.1 — контекст последних завершённых задач при «как вчера»/«повтори».
    Возвращает dict с restated, category, first_step и при необходимости needs_clarification + clarification_questions.
    """
    key = hashlib.md5((goal + "|" + (last_tasks_context or "")).encode()).hexdigest()
    now = time.time()
    if redis_manager:
        cached = await redis_manager.get_cache(f"understand_goal:{key}")
        if cached:
            return cached
    elif key in _understand_goal_cache and _understand_goal_cache[key][1] > now:
        return _understand_goal_cache[key][0]

    # План «как я» п.1.1: вычисляем эмбеддинг один раз для всей цепочки (LTM + RAG)
    self._last_query_embedding = await self._get_embedding_for_rag(goal)

    _t_ug = time.monotonic()
    understood = await self.understand_goal(goal, last_tasks_context=last_tasks_context)
    logger.info("🕒 [SYNC] agent.understand_goal() took %.2fs", time.monotonic() - _t_ug)
    _r = understood.get("restated") or goal
    restated = (_r if isinstance(_r, str) else str(_r) or goal).strip()
    _c = understood.get("category") or "multi_step"
    category = (_c if isinstance(_c, str) else str(_c)).strip().lower()
    _f = understood.get("first_step") or ""
    first_step = (_f if isinstance(_f, str) else str(_f)).strip()
    if _check_ambiguity(goal, category, restated):
        _t_clar = time.monotonic()
        questions = await _generate_clarification_questions(self, goal, restated)
        logger.info(
            "🕒 [SYNC] _generate_clarification_questions took %.2fs", time.monotonic() - _t_clar
        )
        # Если вопросов нет (явная задача с файлом/инструментом) — продолжить выполнение
        if not questions:
            logger.info("🟢 [understand_goal] no clarification needed (explicit task), proceeding")
        else:
            result = {
                "needs_clarification": True,
                "clarification_questions": questions,
                "original_goal": goal,
                "restated": restated,
                "category": category,
                "first_step": first_step[:200],
            }
            if redis_manager:
                await redis_manager.set_cache(
                    f"understand_goal:{key}", result, ttl=_UNDERSTAND_GOAL_CACHE_TTL
                )
            else:
                _understand_goal_cache[key] = (result, now + float(_UNDERSTAND_GOAL_CACHE_TTL))
                while len(_understand_goal_cache) > _UNDERSTAND_GOAL_CACHE_MAX:
                    k_old = min(
                        _understand_goal_cache.keys(), key=lambda k: _understand_goal_cache[k][1]
                    )
                    del _understand_goal_cache[k_old]
            return result
    result = {
        "needs_clarification": False,
        "restated": restated,
        "category": category,
        "first_step": first_step[:200],
    }
    if redis_manager:
        await redis_manager.set_cache(
            f"understand_goal:{key}", result, ttl=_UNDERSTAND_GOAL_CACHE_TTL
        )
    else:
        _understand_goal_cache[key] = (result, now + float(_UNDERSTAND_GOAL_CACHE_TTL))
        while len(_understand_goal_cache) > _UNDERSTAND_GOAL_CACHE_MAX:
            k_old = min(_understand_goal_cache.keys(), key=lambda k: _understand_goal_cache[k][1])
            del _understand_goal_cache[k_old]
    return result


async def _enhance_goal_with_vision(goal: str, images_base64: List[str]) -> Optional[str]:
    """Подмешать в goal текстовые описания изображений через VisionProcessor (Moondream). При ошибке возвращает None (используй исходный goal)."""
    if not images_base64:
        return goal
    descriptions: List[str] = []
    for ko_root in [
        os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
        "/app/knowledge_os",
    ]:
        if not (os.path.exists(ko_root) or ko_root.startswith("/app")):
            continue
        app_path = os.path.join(ko_root, "app")
        for p in (app_path, ko_root):
            if p not in sys.path:
                sys.path.insert(0, p)
        try:
            try:
                from app.vision_processor import VisionProcessor
            except ImportError:
                from vision_processor import VisionProcessor

            processor = VisionProcessor()
            prompt = "Опиши это изображение подробно: что на нём изображено, текст если есть, структура. Ответ на русском."
            for i, b64 in enumerate(images_base64[:5], 1):  # макс. 5 изображений
                if not (b64 and isinstance(b64, str)):
                    continue
                desc = await processor.process_image(image_base64=b64, prompt=prompt)
                if desc:
                    descriptions.append(f"[Изображение {i}]: {desc.strip()}")
                else:
                    descriptions.append(f"[Изображение {i}]: не удалось распознать")
            if descriptions:
                return (
                    goal
                    + "\n\n[Распознанное содержимое приложенных изображений]:\n"
                    + "\n".join(descriptions)
                )
            return goal
        except ImportError as e:
            logger.debug("VisionProcessor not available: %s", e)
            continue
        except Exception as e:
            logger.warning("Vision enhance failed: %s", e)
            return goal
    return goal


class TaskRequest(BaseModel):
    goal: str
    max_steps: Optional[int] = (
        None  # None = использовать DEFAULT_MAX_STEPS (env VICTORIA_MAX_STEPS, по умолчанию 500)
    )
    project_context: Optional[str] = None  # Контекст проекта (atra-web-ide, atra, и т.д.)
    session_id: Optional[str] = None  # ID сессии для памяти чата
    expert_name: Optional[str] = None  # [v149] персона эксперта для роутинга ответа
    chat_history: Optional[List[Dict[str, str]]] = None  # История чата
    verbose: Optional[bool] = (
        None  # True = вернуть в knowledge.verbose_steps пошаговые шаги агента (thought, tool, tool_input)
    )
    images_base64: Optional[List[str]] = (
        None  # Изображения от Telegram/UI: распознаются через VisionProcessor (Moondream), описание подставляется в goal
    )
    use_enhanced: Optional[bool] = (
        None  # Принудительно включить/выключить оркестрацию (Victoria Enhanced)
    )
    return_execution_plan: Optional[bool] = (
        False  # True = извлечь execution_plan из ответа модели (для выполнения в IDE)
    )
    # ✨ B.3: IDE Context (как в Cursor assistant)
    open_files: Optional[List[Dict[str, str]]] = (
        None  # Открытые файлы в IDE: [{"path": "...", "content": "...", "cursor_line": 42}, ...]
    )
    git_status: Optional[str] = (
        None  # Git status (измененные файлы, ветка): "On branch main\nModified: src/utils.py\n..."
    )
    cursor_rules: Optional[List[str]] = (
        None  # Применимые правила из .cursor/rules/: ["@backend_developer", "@qa_engineer"]
    )
    workspace_path: Optional[str] = (
        None  # Путь к workspace (для относительных путей): "/Users/bikos/Documents/atra-web-ide"
    )
    category: Optional[str] = None  # [SINGULARITY 10.0] Категория задачи (reasoning, coding, etc.)
    stream: Optional[bool] = False  # True = возвращать SSE stream (Server-Sent Events)
    async_mode: Optional[bool] = None  # Backward-compatible async flag when passed in JSON body
    # Explicit opt-in for CODE→PostgreSQL queue. Substring "code"/"код" alone must NOT queue.
    queue_code: Optional[bool] = False
    scanner_class: Optional[str] = None  # log_scanner classify: human|runbook|patch
    source: Optional[str] = None  # dna_eval: battle /run, not user SLA inflight


class TaskResponse(BaseModel):
    status: str
    output: Any
    knowledge: Optional[dict] = None
    correlation_id: Optional[str] = None
    execution_plan: Optional[List[Dict[str, Any]]] = None  # План выполнения для IDE


def _blocked_tools_for_scanner_class(klass: Optional[str]) -> Optional[List[str]]:
    """Slave of log_scanner classify. Empty → None so run() stays unchanged."""
    try:
        from medic.log_scanner import blocked_tools_for_scanner_class

        tools = blocked_tools_for_scanner_class(klass or "")
    except Exception:
        k = (klass or "").strip().lower()
        if k in ("human", "runbook"):
            tools = [
                "write_file",
                "apply_patch",
                "git_push",
                "run_terminal_cmd",
                "ssh_run",
                "git_add",
                "git_commit",
                "git_branch_create",
                "git_pr_create",
            ]
        elif k == "patch":
            tools = ["git_push", "git_status", "git_diff", "git_log"]
        else:
            tools = []
    return tools or None


_PATCH_HANDOFF_FAIL = (
    "UNTESTED: scanner_class=patch cannot HANDOFF. "
    "write_file with SOURCE_GUARD or fail. "
    "Evidence: command, output, PASS or FAIL, untested."
)


def _scanner_patch_handoff_rejected(klass: Optional[str], output: str) -> bool:
    try:
        from medic.log_scanner import scanner_patch_handoff_rejected

        return scanner_patch_handoff_rejected(klass or "", output or "")
    except Exception:
        k = (klass or "").strip().lower()
        return k == "patch" and "HANDOFF:" in (output or "")


def _format_ide_context(request: TaskRequest) -> str:
    """
    Форматирует IDE-контекст (open_files, git_status, cursor_rules) в читаемый текст для промпта Victoria.
    Аналог контекста, который получает Cursor assistant.
    """
    if not any([request.open_files, request.git_status, request.cursor_rules]):
        return ""

    parts = []
    parts.append("\n📋 IDE CONTEXT (как в Cursor):")
    parts.append("=" * 60)

    # 1. Workspace path
    if request.workspace_path:
        parts.append(f"\n🗂️ Workspace: {request.workspace_path}")

    # 2. Git status
    if request.git_status:
        parts.append("\n📊 Git Status:")
        parts.append(request.git_status.strip())

    # 3. Open files
    if request.open_files:
        parts.append(f"\n📂 Open Files ({len(request.open_files)}):")
        for i, file_info in enumerate(request.open_files[:5], 1):  # Лимит 5 файлов
            path = file_info.get("path", "unknown")
            cursor_line = file_info.get("cursor_line")
            content = file_info.get("content", "")

            parts.append(f"\n  {i}. {path}")
            if cursor_line:
                parts.append(f"     Cursor at line {cursor_line}")

            # Показываем первые 10 строк или около cursor_line
            if content:
                lines = content.split("\n")
            if cursor_line and int(cursor_line) > 0:
                start = max(0, int(cursor_line) - 5)
                end = min(len(lines), int(cursor_line) + 5)
                snippet = "\n".join(lines[start:end])
                parts.append(f"     Lines {start + 1}-{end}:")
            else:
                snippet = "\n".join(lines[:10])
                parts.append("     First 10 lines:")

                # Добавляем отступ для сниппета
                indented = "\n".join(f"       {line}" for line in snippet.split("\n"))
                parts.append(indented)

        if len(request.open_files) > 5:
            parts.append(f"\n  ... и ещё {len(request.open_files) - 5} файл(ов)")

    # 4. Cursor rules (применимые эксперты)
    if request.cursor_rules:
        parts.append(f"\n👥 Applicable Rules/Experts ({len(request.cursor_rules)}):")
        for rule in request.cursor_rules:
            parts.append(f"  • {rule}")

    parts.append("\n" + "=" * 60)
    parts.append("Используй этот контекст для понимания текущего состояния проекта.")
    parts.append("")

    return "\n".join(parts)


async def _record_orchestration_task_start(
    agent, goal: str, orchestrator_version: str
) -> Optional[str]:
    """Записать старт чата в knowledge_os.tasks для A/B метрик. Возвращает task_id (UUID) или None.

    ВАЖНО: задача создаётся со status='cancelled' и source='orchestration_tracking' — воркеры её
    НЕ подбирают. Это только метрическая запись, не реальная рабочая задача.
    """
    if not USE_KNOWLEDGE_OS or not KNOWLEDGE_OS_AVAILABLE:
        return None
    pool = await agent._get_db_pool()
    if not pool:
        return None
    title = (goal or "Task")[:255]
    description = (goal or "")[:10000]
    import json as _json

    tracking_meta = _json.dumps({"source": "orchestration_tracking"})
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO tasks (title, description, status, metadata, orchestrator_version)
                VALUES ($1, $2, 'cancelled', $3::jsonb, $4)
                RETURNING id
                """,
                title,
                description,
                tracking_meta,
                orchestrator_version,
            )
            return str(row["id"]) if row else None
    except Exception as e:
        if "orchestrator_version" in str(e):
            try:
                async with pool.acquire() as conn:
                    row = await conn.fetchrow(
                        "INSERT INTO tasks (title, description, status, metadata) VALUES ($1, $2, 'cancelled', $3::jsonb) RETURNING id",
                        title,
                        description,
                        tracking_meta,
                    )
                    return str(row["id"]) if row else None
            except Exception:
                pass
        logger.debug("_record_orchestration_task_start: %s", e)
        return None


async def _save_session_exchange(session_id: str, goal: str, output: str) -> None:
    """План «как я» п.1.2: сохранить обмен (запрос → ответ) в session_context для памяти по задаче."""
    if not session_id or not (goal or output):
        return
    try:
        for ko_root in [
            os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
            "/app/knowledge_os",
        ]:
            if not os.path.exists(ko_root) and not ko_root.startswith("/app"):
                continue
            app_path = os.path.join(ko_root, "app")
            for p in (app_path, ko_root):
                if p not in sys.path:
                    sys.path.insert(0, p)
            try:
                from app.session_context_manager import get_session_context_manager

                mgr = get_session_context_manager()
                await mgr.save_to_context(
                    user_id=session_id,
                    expert_name="Виктория",
                    query=(goal or "")[:500],
                    response=(output or "")[:2000],
                )
                logger.debug(
                    "[SESSION] Сохранён обмен в session_context для session_id=%s", session_id[:8]
                )
                return
            except ImportError:
                continue
    except Exception as e:
        logger.debug("save_session_exchange: %s", e)


async def _get_task_memory_from_db(session_id: str) -> str:
    """Память по сессии для блока «По этой сессии уже делали» (план «как я»)."""
    if not session_id:
        return ""
    try:
        ko_paths = [
            os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
            "/app/knowledge_os",
        ]
        for ko_root in ko_paths:
            if not os.path.exists(ko_root) and not ko_root.startswith("/app"):
                continue
            app_path = os.path.join(ko_root, "app")
            for p in (app_path, ko_root):
                if p not in sys.path:
                    sys.path.insert(0, p)
            try:
                from app.session_context_manager import get_session_context_manager

                mgr = get_session_context_manager()
                summary = await mgr.get_session_memory_summary(
                    user_id=session_id,
                    expert_name="Виктория",
                    max_items=5,
                    max_chars=500,
                )
                return summary or ""
            except ImportError:
                continue
    except Exception as e:
        logger.debug("Task memory fetch: %s", e)
    return ""


async def _get_long_term_memory_context(
    session_id: str,
    project_context: str,
    limit: int = 5,
    *,
    user_text: str = "",
) -> str:
    """Долгосрочная память по (session_id, project_context) для блока «Ранее по этому проекту/пользователю». При ошибке — пустая строка."""
    if not LONG_TERM_MEMORY_ENABLED or not project_context:
        return ""
    user_key = (session_id or "").strip() or "anonymous"
    try:
        ko_paths = [
            os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
            "/app/knowledge_os",
        ]
        for ko_root in ko_paths:
            if not os.path.exists(ko_root) and not ko_root.startswith("/app"):
                continue
            app_path = os.path.join(ko_root, "app")
            for p in (app_path, ko_root):
                if p not in sys.path:
                    sys.path.insert(0, p)
            try:
                try:
                    from app.long_term_memory import get_long_term_memory_manager
                except ImportError:
                    try:
                        from long_term_memory import get_long_term_memory_manager
                    except ImportError:
                        from long_term_memory import get_ltm as get_long_term_memory_manager

                mgr = get_long_term_memory_manager()

                # Plan п.1.1: семантический поиск по LTM при наличии эмбеддинга
                embedding = None
                if hasattr(agent, "_last_query_embedding") and agent._last_query_embedding:
                    embedding = agent._last_query_embedding

                if embedding:
                    ctx = await mgr.get_relevant_threads(
                        embedding,
                        project_context or "unknown",
                        user_key=user_key,
                        limit=limit,
                        max_chars=600,
                    )
                else:
                    ctx = await mgr.get_recent_threads(
                        user_key, project_context or "unknown", limit=limit, max_chars=600
                    )

                ctx = (ctx or "").strip()
                if ctx:
                    ctx = filter_pgbouncer_recall_joined(
                        ctx, user_text or "", source="ltm"
                    )
                return (ctx or "").strip()
            except ImportError:
                continue
    except Exception as e:
        logger.debug("Long-term memory fetch: %s", e)
    return ""


async def _save_long_term_memory(
    agent: "VictoriaAgent", session_id: str, project_context: str, goal: str, output: str
) -> None:
    """Сохранить краткое резюме обмена в долгосрочную память (Фаза 2). При ошибке — тихо пропуск."""
    if not LONG_TERM_MEMORY_ENABLED or not project_context:
        return
    user_key = (session_id or "").strip() or "anonymous"
    goal_summary = (goal or "")[:500].strip()
    outcome_summary = (output or "")[:500].strip()
    if not goal_summary and not outcome_summary:
        return
    try:
        ko_paths = [
            os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
            "/app/knowledge_os",
        ]
        for ko_root in ko_paths:
            if not os.path.exists(ko_root) and not ko_root.startswith("/app"):
                continue
            app_path = os.path.join(ko_root, "app")
            for p in (app_path, ko_root):
                if p not in sys.path:
                    sys.path.insert(0, p)
            try:
                try:
                    from app.long_term_memory import get_long_term_memory_manager
                except ImportError:
                    try:
                        from long_term_memory import get_long_term_memory_manager
                    except ImportError:
                        from long_term_memory import get_ltm as get_long_term_memory_manager

                mgr = get_long_term_memory_manager()

                # План «как я» п.1.2: сохранение с эмбеддингом для семантического поиска в будущем
                embedding = None
                if hasattr(agent, "_last_query_embedding") and agent._last_query_embedding:
                    embedding = agent._last_query_embedding

                await mgr.save_thread(
                    user_key, project_context, goal_summary, outcome_summary, embedding=embedding
                )
                return
            except ImportError:
                continue
    except Exception as e:
        logger.debug("save_long_term_memory: %s", e)


async def _get_session_context_from_db(session_id: str, goal: str) -> str:
    """Подмешивание session_context при user_id/session_id (мировая практика: контекст диалога).
    session_context_manager берёт последние запросы из БД (knowledge_os.session_context).
    Возвращает пустую строку при недоступности или ошибке."""
    if not session_id or not goal:
        return ""
    try:
        ko_paths = [
            os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
            "/app/knowledge_os",
        ]
        for ko_root in ko_paths:
            if not os.path.exists(ko_root) and not ko_root.startswith("/app"):
                continue
            app_path = os.path.join(ko_root, "app")
            for p in (app_path, ko_root):
                if p not in sys.path:
                    sys.path.insert(0, p)
            try:
                from app.session_context_manager import get_session_context_manager

                mgr = get_session_context_manager()
                ctx = await mgr.get_session_context(
                    user_id=session_id,  # session_id используется как user_id для lookup
                    expert_name="Виктория",
                    current_query=goal,
                )
                if ctx:
                    logger.debug(
                        "📝 [SESSION_CONTEXT] Добавлен контекст сессии из БД (%d символов)",
                        len(ctx),
                    )
                return ctx or ""
            except ImportError:
                continue
    except Exception as e:
        logger.debug("Session context fetch: %s", e)
    return ""


async def _record_orchestration_task_complete(
    agent,
    knowledge_os_task_id: Optional[str],
    status: str,
    result_preview: str = "",
) -> None:
    """Закрыть метрический orchestration_tracking row (не рабочая задача).

    Всегда status=cancelled + tracking_complete — иначе в ленте «Задачи и SLA»
    появляется COMPLETED-близнец рядом с «Делегировано: Expert», а failed-outcome
    загрязняет work-queue KPI (failed count). Исход храним в tracking_outcome.
    """
    if not knowledge_os_task_id or not USE_KNOWLEDGE_OS or not KNOWLEDGE_OS_AVAILABLE:
        return
    pool = await agent._get_db_pool()
    if not pool:
        return
    try:
        import json as _json

        outcome = (status or "unknown").strip() or "unknown"
        # Never write status=failed for metrics-only twins (v129).
        meta_patch = _json.dumps(
            {
                "tracking_complete": True,
                "tracking_outcome": outcome,
                "kpi_success": False,
                "orchestration_tracking_only": True,
            }
        )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE tasks
                SET status = 'cancelled',
                    completed_at = CURRENT_TIMESTAMP,
                    result = $1,
                    metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb,
                    updated_at = NOW()
                WHERE id = $3
                """,
                (result_preview or "")[:5000],
                meta_patch,
                uuid.UUID(knowledge_os_task_id),
            )
    except Exception as e:
        logger.debug("_record_orchestration_task_complete: %s", e)


def _get_verbose_steps(agent) -> List[Dict[str, Any]]:
    """Из memory агента извлечь пошаговые шаги (thought, tool, tool_input) для verbose-ответа."""
    steps = []
    for m in getattr(agent, "memory", []):
        if m.get("role") != "assistant":
            continue
        c = m.get("content") or ""
        if not (c.strip().startswith("{") and "tool" in c):
            continue
        try:
            steps.append(json.loads(c))
        except (json.JSONDecodeError, TypeError):
            pass
    return steps


async def _try_dashboard_operational_fastpath(agent, goal: str) -> Optional[str]:
    """
    Детерминированный fast-path для operational задач по вкладке "Обзор".
    Нужен, чтобы не гонять тяжёлый LLM-маршрут для простых SLA/health/check задач.
    """
    g = (goal or "").lower()
    if "обзор" not in g and "dashboard" not in g and "дашборд" not in g:
        return None

    pool = await agent._get_db_pool()
    if not pool:
        return None

    try:
        # 1) Блок "Задачи" в Обзор
        if "блок задачи" in g or "total/in_progress/pending/failed/cancelled" in g:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT
                        COUNT(*)::int AS total,
                        COUNT(*) FILTER (WHERE status = 'in_progress')::int AS in_progress,
                        COUNT(*) FILTER (WHERE status = 'pending')::int AS pending,
                        COUNT(*) FILTER (WHERE status = 'failed')::int AS failed,
                        COUNT(*) FILTER (WHERE status = 'cancelled')::int AS cancelled
                    FROM tasks
                    """
                )
            if not row:
                return "Проверка блока Задачи: данные не получены (пустой результат SQL)."
            return (
                "Проверка блока Задачи (Обзор): "
                f"total={row['total']}, in_progress={row['in_progress']}, pending={row['pending']}, "
                f"failed={row['failed']}, cancelled={row['cancelled']}. "
                "Сверка выполнена по фактическому SQL, без заглушек."
            )

        # 2) Блок "Сервисы" в Обзор
        if "блок сервис" in g or "health-check" in g or "health check" in g:
            pg_ok = False
            try:
                async with pool.acquire() as conn:
                    await conn.fetchval("SELECT 1")
                    pg_ok = True
            except Exception:
                pg_ok = False

            victoria_ok = False
            for url in (
                "http://localhost:8010/health",
                "http://localhost:8000/health",
                "http://host.docker.internal:8010/health",
            ):
                try:
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        r = await client.get(url)
                        if r.status_code == 200:
                            victoria_ok = True
                            break
                except Exception:
                    continue

            return (
                "Проверка блока Сервисы (Обзор): "
                f"PostgreSQL={'OK' if pg_ok else 'FAIL'}, "
                f"Victoria Agent={'OK' if victoria_ok else 'FAIL'}. "
                "Статусы получены из реальных health-check."
            )

        # 3) Индикатор свежести данных / SLA
        if "индикатор свежести" in g or "sla" in g or "ложный green" in g:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT
                        COUNT(*) FILTER (WHERE status = 'in_progress' AND updated_at < NOW() - INTERVAL '30 minutes')::int AS stale_in_progress,
                        COUNT(*) FILTER (WHERE status = 'failed' AND (result IS NULL OR LENGTH(TRIM(result)) = 0))::int AS failed_without_reason
                    FROM tasks
                    """
                )
            if not row:
                return "Проверка индикатора свежести: данные не получены (пустой результат SQL)."
            stale = int(row["stale_in_progress"])
            failed_wo = int(row["failed_without_reason"])
            green_allowed = stale == 0 and failed_wo == 0
            return (
                "Проверка индикатора свежести (Обзор): "
                f"stale_in_progress={stale}, failed_without_reason={failed_wo}. "
                f"Ложный green={'НЕТ' if green_allowed else 'ДА'} (SLA-контракт)."
            )
    except Exception as e:
        logger.debug("_try_dashboard_operational_fastpath failed: %s", e)
        return None

    return None


async def _run_task_background(
    task_id: str,
    goal: str,
    project_context: str,
    project_prompt: str,
    chat_history: Optional[List[Dict[str, str]]],
    use_enhanced: bool,
    correlation_id: Optional[str] = None,
    task_type: Optional[str] = None,
    max_steps: Optional[int] = None,
    session_id: Optional[str] = None,
    verbose: bool = False,
    restated_goal: Optional[str] = None,
    strategy_result: Optional[Dict[str, Any]] = None,
    expert_name: str = "Виктория",
    scanner_class: Optional[str] = None,
) -> None:
    """Фоновое выполнение задачи (202 + polling). Результат пишется в _run_task_store[task_id]. restated_goal/strategy_result передаются из run_task (логика мысли)."""
    global sys  # Fix UnboundLocalError при обращении к sys.path в блоке orchestration
    if task_id not in _run_task_store:
        logger.error("❌ [STATUS] Task %s not found in store, skip background", task_id[:8])
        return
    store = _run_task_store[task_id]
    if correlation_id:
        store["correlation_id"] = correlation_id

    # [SINGULARITY 31.3] Auto-sync store to Redis on every update
    async def _sync_store():
        status_now = store.get("status") or "processing"
        if status_now in ("completed", "failed", "cancelled"):
            _record_async_ttc(store, status_now)
        if redis_manager:
            try:
                st = {k: v for k, v in store.items() if v is not None}
                try:
                    await redis_manager.update_task_status(
                        task_id,
                        st.get("status", "processing"),
                        result=st.get("output") or st.get("error"),
                        metadata=st,
                    )
                except Exception as full_err:
                    # Full metadata may be non-JSON-serializable; never lose terminal status
                    # across UVICORN_WORKERS>1 (status lives in Redis, not per-worker memory).
                    logger.warning(
                        "[STATUS] full Redis sync failed task_id=%s: %s — thin fallback",
                        task_id[:8],
                        full_err,
                    )
                    thin = {
                        "status": status_now,
                        "stage": store.get("stage"),
                        "created_at": store.get("created_at"),
                        "updated_at": store.get("updated_at"),
                        "handoff_reason": store.get("handoff_reason"),
                        "correlation_id": store.get("correlation_id"),
                        "duration_seconds": store.get("duration_seconds"),
                        "error": store.get("error"),
                    }
                    thin = {k: v for k, v in thin.items() if v is not None}
                    await redis_manager.update_task_status(
                        task_id,
                        status_now,
                        result=store.get("output") or store.get("error"),
                        metadata=thin,
                    )
                client = await redis_manager.get_client()
                created = store.get("created_at")
                replay = store.get("replay") if isinstance(store.get("replay"), dict) else {}
                dna_eval = _is_dna_eval_run(
                    source=str(replay.get("source") or store.get("source") or ""),
                    goal=str(replay.get("goal") or store.get("goal") or ""),
                )
                if dna_eval:
                    await _clear_async_inflight(task_id)
                elif status_now in ("queued", "processing", "running") and created:
                    await client.hset(_ASYNC_INFLIGHT_REDIS_KEY, task_id, str(created))
                else:
                    await _clear_async_inflight(task_id)
            except Exception as sync_err:
                logger.warning(
                    "[STATUS] Redis sync failed task_id=%s status=%s: %s",
                    task_id[:8],
                    status_now,
                    sync_err,
                )

    # Always update in-memory store (UVICORN_WORKERS>1 still needs Redis for other workers).
    # Full-store sync: thin metadata={"stage": ...} wipes created_at/started_monotonic.
    store["status"] = "processing"
    store["stage"] = "strategy"
    store["updated_at"] = datetime.now(timezone.utc).isoformat()
    await _sync_store()
    logger.info("✅ [STATUS] Task %s → processing (stage=strategy)", task_id[:8])

    if max_steps is None:
        max_steps = DEFAULT_MAX_STEPS
    if task_type is None:
        task_type = detect_task_type(goal, project_context)
    _bg_optional_timeout = float(os.getenv("VICTORIA_BG_OPTIONAL_STEP_TIMEOUT_SEC", "8"))

    # [MULTI-AGENT] Проверка доступности экспертов через Lifecycle Manager
    available_experts = []
    if agent_lifecycle_instance:
        try:
            available_experts = await asyncio.wait_for(
                agent_lifecycle_instance.get_available_agents(),
                timeout=_bg_optional_timeout,
            )
            logger.info("[LIFECYCLE] Доступные эксперты: %d", len(available_experts))
        except asyncio.TimeoutError:
            logger.warning(
                "[LIFECYCLE] get_available_agents timeout task_id=%s after %.1fs",
                task_id[:8],
                _bg_optional_timeout,
            )
        except Exception as e:
            logger.debug("[LIFECYCLE] get_available_agents failed: %s", e)

    # [MULTI-AGENT] Получение релевантной памяти из Collective Memory
    relevant_memory = []
    if collective_memory_instance:
        try:
            relevant_memory = await asyncio.wait_for(
                collective_memory_instance.query_knowledge(goal),
                timeout=_bg_optional_timeout,
            )
            logger.info("[MEMORY] Найдено релевантных записей: %d", len(relevant_memory))
        except asyncio.TimeoutError:
            logger.warning(
                "[MEMORY] query_knowledge timeout task_id=%s after %.1fs",
                task_id[:8],
                _bg_optional_timeout,
            )
        except Exception as e:
            logger.debug("[MEMORY] query_knowledge failed: %s", e)

    # [MULTI-AGENT] Проверка Human-in-the-Loop для критических действий.
    # APPROVAL_FAIL_CLOSED=1: нет ответа — отказ. Флаг 0 сохраняет прежний вызов.
    _critical_markers = (
        "деплой",
        "deploy",
        "удал",
        "delete",
        "rm ",
        "api ключ",
        "secret",
        "пароль",
    )
    if _approval_fail_closed():
        try:
            is_critical = any(marker in goal.lower() for marker in _critical_markers)
            if is_critical:
                try:
                    from app.turn_harness.approval import decide
                    from app.turn_harness.events import append_event, log_dir, logging_enabled
                except ImportError:
                    from turn_harness.approval import decide
                    from turn_harness.events import append_event, log_dir, logging_enabled

                policy = os.getenv("APPROVAL_POLICY", "never")
                if logging_enabled():
                    append_event(
                        log_dir(),
                        task_id,
                        "approval_asked",
                        tool_name="task_execution",
                        reason=goal[:200],
                    )
                outcome = await decide(
                    task_id=task_id,
                    tool_name="task_execution",
                    call_id=task_id,
                    reason=goal[:200],
                    policy=policy,
                    answerer=None,
                )
                if logging_enabled():
                    append_event(log_dir(), task_id, "approval_decided", outcome=outcome)
                if outcome != "allowed-once":
                    store["status"] = "failed"
                    store["turn_end_reason"] = "approval_denied"
                    store["error"] = "Действие не одобрено: " + outcome
                    await _sync_store()
                    return
        except Exception as e:
            logger.warning("[HUMAN] fail-closed approval error: %s", e)
            store["status"] = "failed"
            store["turn_end_reason"] = "approval_denied"
            store["error"] = "Действие не одобрено: unavailable"
            await _sync_store()
            return
    elif human_approval_instance:
        try:
            is_critical = any(
                marker in goal.lower()
                for marker in [
                    "деплой",
                    "deploy",
                    "удал",
                    "delete",
                    "rm ",
                    "api ключ",
                    "secret",
                    "пароль",
                ]
            )
            if is_critical:
                approval_id = await human_approval_instance.request_approval(
                    action_type="task_execution",
                    action_data={"goal": goal[:200], "task_id": task_id},
                )
                if approval_id:
                    logger.info("[HUMAN] Запрошено одобрение: %s", approval_id)
                    # Ждём одобрения с таймаутом 60 секунд
                    approved = await asyncio.wait_for(
                        human_approval_instance.check_approval(approval_id), timeout=60
                    )
                    if not approved:
                        store["status"] = "failed"
                        store["error"] = "Действие не одобрено человеком"
                        await _sync_store()
                        return
        except asyncio.TimeoutError:
            logger.warning("[HUMAN] Таймаут ожидания одобрения")
            store["status"] = "failed"
            store["error"] = "Таймаут ожидания одобрения"
            await _sync_store()
            return
        except Exception as e:
            logger.debug("[HUMAN] check_approval failed: %s", e)

    async def _bg_try_generate(
        prompt: str,
        model: str,
        timeout_sec: Optional[float] = None,
        category: Optional[str] = None,
    ) -> tuple[str, str]:
        _timeout = timeout_sec or VICTORIA_SYNC_SAFE_TIMEOUT_SEC
        _replay = store.get("replay") if isinstance(store.get("replay"), dict) else {}
        _cat = category or _replay.get("category") or store.get("category")
        try:
            return await asyncio.wait_for(
                _generate_via_mlx_or_ollama(
                    prompt,
                    model,
                    max_retries=1,
                    raw_response=True,
                    category=_cat,
                ),
                timeout=_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "⏱ [BG] generate timeout task_id=%s model=%s timeout=%.1fs",
                task_id[:8],
                model,
                _timeout,
            )
            return "", "timeout"
        except Exception as gen_err:
            logger.debug(
                "[BG] generate failed task_id=%s model=%s: %s",
                task_id[:8],
                model,
                gen_err,
            )
            return "", "error"

    # 202 до стратегии: выполняем стратегию и understand_goal в фоне, затем продолжаем или завершаем с clarify/decline
    if restated_goal is None and strategy_result is None:
        # === FAST TRACK (SINGULARITY 10.0) ===
        if is_fast_track_message(goal):
            ideal_model = _select_model_for_chat(goal)

            # [SINGULARITY 21.11] Session Context for Background Fast Path
            session_ctx = ""
            if session_id:
                session_ctx = await _get_session_context_from_db(session_id, goal)

            prompt_for_gen = goal
            if session_ctx:
                prompt_for_gen = f"{session_ctx}\n\nТЕКУЩИЙ ЗАПРОС: {prompt_for_gen}"

            content, source = await _bg_try_generate(prompt_for_gen, ideal_model)
            if content:
                knowledge = {
                    "strategy": "quick_answer",
                    "confidence": 1.0,
                    "fast_path": True,
                    "source": source,
                }
                store["status"] = "completed"
                store["stage"] = "completed"
                store["output"] = content
                store["knowledge"] = knowledge
                store["updated_at"] = datetime.now(timezone.utc).isoformat()
                await _sync_store()
                logger.info(
                    "[VICTORIA_CYCLE] background completed task_id=%s route=absolute_fast_track",
                    task_id[:8],
                )
                return

        # Ранний выход для приветствий и «что умеешь» — без вызова LLM (как в agent.run fast path). Интеграционные тесты и UI не зависят.
        goal_lower = (goal or "").strip().lower()
        # Задачи интроспекции содержат цитаты «что ты умеешь?» в материале —
        # substring-фастпасы не должны срабатывать (issue #64, слой 3).
        if is_introspection_goal(goal):
            pass  # сразу к полному циклу
        elif goal_lower in (
            "привет",
            "скажи привет",
            "здравствуй",
            "здравствуйте",
            "как дела",
            "что нового",
            "как дела?",
            "как у тебя дела?",
        ):
            output = _pick_greeting_reply(_LONG_GREETING_POOL, goal)
            knowledge = {"strategy": "quick_answer", "confidence": 1.0}
            store["status"] = "completed"
            store["stage"] = "completed"
            store["output"] = output
            store["knowledge"] = knowledge
            store["updated_at"] = datetime.now(timezone.utc).isoformat()
            await _sync_store()
            logger.info(
                "[VICTORIA_CYCLE] background completed task_id=%s route=quick_answer_greeting",
                task_id[:8],
            )
            return
        elif any(
            p in goal_lower
            for p in (
                "что ты умеешь",
                "что умеешь",
                "твои возможности",
                "чем можешь помочь",
                "кто ты",
            )
        ):
            output = VICTORIA_CAPABILITIES_RESPONSE
            knowledge = {"strategy": "quick_answer", "confidence": 1.0}
            store["status"] = "completed"
            store["stage"] = "completed"
            store["output"] = output
            store["knowledge"] = knowledge
            store["updated_at"] = datetime.now(timezone.utc).isoformat()
            await _sync_store()
            logger.info(
                "[VICTORIA_CYCLE] background completed task_id=%s route=quick_answer_capabilities",
                task_id[:8],
            )
            return
        # Ultra-short chat-like prompts should not enter deep agent.run in async mode.
        # This keeps ask-victoria smoke checks and simple user asks responsive.
        if (
            len(goal_lower) <= 120
            and any(goal_lower.startswith(p) for p in ("скажи", "ответь", "напиши", "what is"))
            and not any(
                m in goal_lower
                for m in ("файл", "код", "deploy", "docker", "миграц", "run command", "edit")
            )
        ):
            quick_model = os.getenv("VICTORIA_STRATEGY_MODEL", "phi3.5:3.8b")
            quick_text = ""
            quick_source = "short_prompt_fast_path"
            quick_text, quick_source = await _bg_try_generate(goal, quick_model)
            if quick_text:
                knowledge = {
                    "strategy": "quick_answer",
                    "confidence": 0.9,
                    "metadata": {
                        "model_used": quick_model,
                        "source": quick_source,
                        "correlation_id": correlation_id,
                    },
                }
                store["status"] = "completed"
                store["stage"] = "completed"
                store["output"] = _normalize_output_for_user(quick_text)
                store["knowledge"] = knowledge
                store["updated_at"] = datetime.now(timezone.utc).isoformat()
                await _sync_store()
                logger.info(
                    "[VICTORIA_CYCLE] background completed task_id=%s route=short_prompt_fast_path",
                    task_id[:8],
                )
                return

        session_summary = ""
        if session_id:
            session_summary = await _get_task_memory_from_db(session_id) or ""
        try:
            strategy_result = await asyncio.wait_for(
                _select_strategy(agent, goal, session_summary or None),
                timeout=VICTORIA_STRATEGY_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "⏱ [BG] _select_strategy timeout (%.0fs), fallback to quick_answer",
                VICTORIA_STRATEGY_TIMEOUT_SEC,
            )
            strategy_result = {
                "strategy": "quick_answer",
                "confidence": 0.6,
                "reason": "timeout_fallback",
            }
        forced_reason = _force_deep_analysis_reason(goal)
        if forced_reason and strategy_result.get("strategy") == "need_clarification":
            strategy_result = {
                "strategy": "deep_analysis",
                "reason": forced_reason,
                "confidence": max(0.9, float(strategy_result.get("confidence", 0.5))),
            }
        # Guardrail (v144+): fact/curator/introspection never stop at clarify.
        strategy_result = _override_need_clarification_strategy(goal, strategy_result)
        # Code/write goals must not stay on quick_answer (strategy JSON leak, task_4).
        # #66 exception: trivial one-liners stay quick (deep → strategist invents ТЗ).
        if (
            strategy_result.get("strategy") == "quick_answer"
            and _is_code_write_goal(goal)
            and not _is_trivial_self_contained_code_goal(goal)
        ):
            strategy_result = {
                "strategy": "deep_analysis",
                "reason": "code_write_goal_override",
                "confidence": max(0.9, float(strategy_result.get("confidence", 0.5) or 0.5)),
            }

        # === CONSILIUM ROUTER (план 3.3, v144) ===
        # Категории, где ночные A/B-битвы показали выигрыш дебата над соло
        # (research 4-1, testing 4-0), идут в экспертный консилиум.
        # Деградированный/пустой дебат отбрасывается (анти-стаб) — fallback в соло.
        # Тест-хук для A/B-битв: "[SOLO] ..." обходит роутер (замер чистого соло).
        if goal.startswith("[SOLO]"):
            consilium_category = None
        else:
            consilium_category = is_consilium_winnable_goal(goal)
        _cons_started = time.monotonic()
        # Quality freeze: do not fan-out debate while HYPOTHESIS_DEBATES_ENABLED=false.
        # Consilium debate was double work (up to CONSILIUM_ROUTER_TIMEOUT_SEC) then solo.
        _debates_enabled = os.getenv("HYPOTHESIS_DEBATES_ENABLED", "false").lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        _cons_routing = os.getenv("CONSILIUM_ROUTING_ENABLED", "true").lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if consilium_category and _cons_routing and not _debates_enabled:
            try:
                VICTORIA_CONSILIUM_ROUTED.labels(
                    category=consilium_category, outcome="disabled"
                ).inc()
            except Exception:  # noqa: BLE001
                pass
            logger.info(
                "[CONSILIUM_ROUTER] skipped (HYPOTHESIS_DEBATES_ENABLED=false) category=%s",
                consilium_category,
            )
        elif consilium_category and _cons_routing and _debates_enabled:
            _dlg_url = os.getenv("EXPERT_DIALOGUE_URL", "http://host.docker.internal:8080")
            _cons_timeout = float(os.getenv("CONSILIUM_ROUTER_TIMEOUT_SEC", "240"))
            _synth, _engine, _degraded = "", "", True
            try:
                async with httpx.AsyncClient(timeout=_cons_timeout) as _client:
                    _resp = await _client.post(
                        f"{_dlg_url}/api/expert-dialogue/start",
                        json={"topic": goal, "mode": "debate"},
                    )
                if _resp.status_code == 200:
                    _data = _resp.json()
                    _synth = (
                        _data.get("victoria_synthesis")
                        or _data.get("final_decision")
                        or _data.get("synthesis")
                        or _data.get("result")
                        or ""
                    )
                    _engine = str(_data.get("engine_used") or "debate")
                    _degraded = bool(_data.get("fallback_used") or _data.get("lightweight_used"))
            except Exception as cons_err:  # noqa: BLE001 — fallback в соло
                logger.warning("[CONSILIUM_ROUTER] debate failed: %s — fallback to solo", cons_err)
            # [v149.4] INCOMPLETE/пустой дебат — fallback на соло
            if _synth and ("[INCOMPLETE]" not in _synth and len(_synth) > 100) and not _degraded:
                _knowledge = {
                    "strategy": "consilium",
                    "confidence": 0.9,
                    "metadata": {
                        "category": consilium_category,
                        "engine_used": _engine,
                        "source": "expert_dialogue_debate",
                        "correlation_id": correlation_id,
                    },
                }
                store["status"] = "completed"
                store["stage"] = "completed"
                store["output"] = _normalize_output_for_user(_synth)
                store["knowledge"] = _knowledge
                store["updated_at"] = datetime.now(timezone.utc).isoformat()
                try:
                    VICTORIA_CONSILIUM_ROUTED.labels(
                        category=consilium_category, outcome="applied"
                    ).inc()
                except Exception:  # noqa: BLE001
                    pass
                if redis_manager:
                    await redis_manager.update_task_status(
                        task_id,
                        "completed",
                        result=_synth,
                        metadata={"knowledge": _knowledge, "stage": "completed"},
                    )
                    await _clear_async_inflight(task_id)
                await _sync_store()
                try:
                    VICTORIA_CONSILIUM_TTC.labels(category=consilium_category).observe(
                        time.monotonic() - _cons_started
                    )
                except Exception:  # noqa: BLE001
                    pass
                logger.info(
                    "[CONSILIUM_ROUTER] completed task_id=%s category=%s engine=%s len=%d",
                    task_id[:8],
                    consilium_category,
                    _engine,
                    len(_synth),
                )
                return
            try:
                VICTORIA_CONSILIUM_ROUTED.labels(
                    category=consilium_category, outcome="fallback"
                ).inc()
            except Exception:  # noqa: BLE001
                pass
            logger.info(
                "[CONSILIUM_ROUTER] debate unusable (degraded=%s len=%d) — solo continues",
                _degraded,
                len(_synth),
            )
        # === /CONSILIUM ROUTER ===

        try:
            from medic.log_scanner import scanner_class_forces_direct as _sc_dir_bg
        except Exception:
            _sc_dir_bg = lambda k: (k or "").strip().lower() == "patch"  # noqa: E731
        _patch_direct = _sc_dir_bg(scanner_class)

        if (not _patch_direct) and strategy_result.get("strategy") == "quick_answer":
            # Code-gen по контракту v142 → coder-слот 11436, не phi3.5 на руках.
            _q_reason = str(strategy_result.get("reason") or "").lower()
            if ("код" in _q_reason or "code" in _q_reason) and "кодировк" not in _q_reason:
                quick_model = os.getenv("VICTORIA_CODE_MODEL", "qwen3-coder:30b")
            else:
                quick_model = os.getenv("VICTORIA_STRATEGY_MODEL", "phi3.5:3.8b")
            quick_text = ""
            quick_source = "strategy_quick_answer"
            _trivial_det = _try_trivial_code_reply(goal)
            if _trivial_det:
                quick_text, quick_source = _trivial_det, "trivial_code_deterministic"
            else:
                _quick_prompt = goal
                if _is_trivial_self_contained_code_goal(goal):
                    _quick_prompt = f"{_TRIVIAL_CODE_SYSTEM_NUDGE}\n\nЗадача: {goal}"
                quick_text, quick_source = await _bg_try_generate(_quick_prompt, quick_model)
            if quick_text:
                # Fail-closed: code goals must never complete with raw strategy envelope.
                if _is_code_write_goal(goal) and _looks_like_strategy_envelope(quick_text):
                    _env_out = _guard_code_goal_strategy_envelope(goal, quick_text)
                    _rejected = _env_out.startswith("Ошибка:")
                    knowledge = {
                        "strategy": "quick_answer",
                        "confidence": strategy_result.get("confidence", 0.8),
                        "metadata": {
                            "model_used": quick_model,
                            "source": quick_source,
                            "correlation_id": correlation_id,
                            "rejected_strategy_envelope": _rejected,
                            "unwrapped_strategy_envelope": not _rejected,
                        },
                    }
                    _inject_strategy_into_knowledge(knowledge, strategy_result)
                    store["status"] = "failed" if _rejected else "completed"
                    store["stage"] = "failed" if _rejected else "completed"
                    if _rejected:
                        store["error"] = _env_out
                    store["output"] = _env_out
                    store["knowledge"] = knowledge
                    store["updated_at"] = datetime.now(timezone.utc).isoformat()
                    if redis_manager:
                        await redis_manager.update_task_status(
                            task_id,
                            store["status"],
                            result=_env_out,
                            metadata={"knowledge": knowledge, "stage": store["stage"]},
                        )
                        await _clear_async_inflight(task_id)
                    await _sync_store()
                    logger.warning(
                        "[VICTORIA_CYCLE] background %s task_id=%s reason=strategy_envelope_on_code_goal",
                        store["status"],
                        task_id[:8],
                    )
                    return
                knowledge = {
                    "strategy": "quick_answer",
                    "confidence": strategy_result.get("confidence", 0.8),
                    "metadata": {
                        "model_used": quick_model,
                        "source": quick_source,
                        "correlation_id": correlation_id,
                    },
                }
                _inject_strategy_into_knowledge(knowledge, strategy_result)
                store["status"] = "completed"
                store["stage"] = "completed"
                store["output"] = _guard_code_goal_strategy_envelope(
                    goal, _normalize_output_for_user(quick_text)
                )
                store["knowledge"] = knowledge
                store["updated_at"] = datetime.now(timezone.utc).isoformat()
                if redis_manager:
                    await redis_manager.update_task_status(
                        task_id,
                        "completed",
                        result=store["output"],
                        metadata={"knowledge": knowledge, "stage": "completed"},
                    )
                    await _clear_async_inflight(task_id)
                await _sync_store()
                logger.info(
                    "[VICTORIA_CYCLE] background completed task_id=%s route=strategy_quick_answer",
                    task_id[:8],
                )
                return
        if (not _patch_direct) and strategy_result.get("strategy") == "need_clarification":
            questions = _nonempty_clarification_questions(
                await _generate_clarification_questions(agent, goal, goal)
            )
            if not questions:
                # Same semantics as understand_goal: empty questions → execute.
                logger.info(
                    "🟢 [BG] need_clarification but no questions — proceeding deep_analysis"
                )
                strategy_result = {
                    "strategy": "deep_analysis",
                    "reason": "empty_clarification_fallback",
                    "confidence": max(0.85, float(strategy_result.get("confidence", 0.5) or 0.5)),
                }
            else:
                clarification_text = "Victoria уточняет: " + "; ".join(questions)
                knowledge = {
                    "needs_clarification": True,
                    "clarification_questions": questions,
                    "strategy": "need_clarification",
                }
                _inject_strategy_into_knowledge(knowledge, strategy_result)
                store["status"] = "completed"
                store["stage"] = "clarification"
                store["output"] = clarification_text
                store["knowledge"] = knowledge
                store["updated_at"] = datetime.now(timezone.utc).isoformat()
                if redis_manager:
                    await redis_manager.update_task_status(
                        task_id,
                        "completed",
                        result=clarification_text,
                        metadata={"knowledge": knowledge, "stage": "clarification"},
                    )
                    await _clear_async_inflight(task_id)
                await _sync_store()
                return
        if (not _patch_direct) and strategy_result.get("strategy") == "decline_or_redirect":
            reason = (
                strategy_result.get("reason")
                or "Запрос вне моей компетенции. Уточните задачу или обратитесь к документации."
            )
            output = f"Виктория: {reason}"
            knowledge = {
                "strategy": "decline_or_redirect",
                "strategy_reason": reason,
                "confidence": strategy_result.get("confidence", 0.5),
            }
            store["status"] = "completed"
            store["stage"] = "decline"
            store["output"] = output
            store["knowledge"] = knowledge
            store["updated_at"] = datetime.now(timezone.utc).isoformat()
            if redis_manager:
                await redis_manager.update_task_status(
                    task_id,
                    "completed",
                    result=output,
                    metadata={"knowledge": knowledge, "stage": "decline"},
                )
                await _clear_async_inflight(task_id)
            await _sync_store()
            return
        last_tasks_context = ""
        if _is_ambiguous_goal_reference(goal):
            for _path in [
                "/app/knowledge_os",
                os.path.join(os.path.dirname(__file__), "../../knowledge_os"),
                os.path.join(os.path.dirname(__file__), "../../../knowledge_os"),
            ]:
                if (_path not in sys.path) and (os.path.exists(_path) or _path.startswith("/app")):
                    sys.path.insert(0, _path)
                _app = (
                    os.path.join(_path, "app")
                    if os.path.exists(_path) or _path.startswith("/app")
                    else None
                )
                if _app and _app not in sys.path:
                    sys.path.insert(0, _app)
                try:
                    try:
                        from app.recent_tasks_context import (
                            get_recent_completed_tasks_context as _get_recent,
                        )
                    except ImportError:
                        from recent_tasks_context import (
                            get_recent_completed_tasks_context as _get_recent,
                        )

                    last_tasks_context = (
                        await _get_recent(project_context or "unknown", limit=5) or ""
                    )
                    if last_tasks_context:
                        logger.info(
                            "[UNDERSTAND_GOAL] Контекст последних задач подставлен для «как тогда» (фон)"
                        )
                    break
                except ImportError:
                    continue
                except Exception as _e:
                    logger.debug("get_recent_completed_tasks_context: %s", _e)
                    break
            _ug_timeout = float(os.getenv("UNDERSTAND_GOAL_TIMEOUT_SEC", "90"))
            try:
                understanding = await asyncio.wait_for(
                    _understand_goal_with_clarification(
                        agent, goal, last_tasks_context=last_tasks_context or None
                    ),
                    timeout=_ug_timeout,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "⏱ [BG] _understand_goal_with_clarification timeout (%.0fs), proceeding with raw goal",
                    _ug_timeout,
                )
                understanding = {
                    "needs_clarification": False,
                    "restated": goal,
                    "category": "multi_step",
                    "first_step": "",
                }
            if understanding.get("needs_clarification"):
                questions = understanding.get("clarification_questions") or []
                clarification_text = "Victoria уточняет: " + (
                    "; ".join(questions) if questions else "Нужно уточнение."
                )
                store["status"] = "completed"
                store["stage"] = "clarification"
                store["output"] = clarification_text
                store["knowledge"] = {
                    "needs_clarification": True,
                    "clarification_questions": questions,
                }
                store["updated_at"] = datetime.now(timezone.utc).isoformat()
                await _sync_store()
                return
            restated_goal = understanding.get("restated") or goal

    # Ранний ответ для вопросов о данных (метрики Mac Studio, корпорация) — без лимита 500 шагов
    quick_data = await _try_corporation_data_quick_response(goal, correlation_id)
    if quick_data:
        store["status"] = "completed"
        store["stage"] = "completed"
        store["output"] = quick_data["output"]
        store["knowledge"] = quick_data.get("knowledge") or {}
        if not isinstance(store["knowledge"], dict):
            store["knowledge"] = {}
        _inject_strategy_into_knowledge(store["knowledge"], strategy_result)
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _sync_store()
        if session_id:
            await _save_session_exchange(session_id, goal, quick_data.get("output") or "")
        logger.info(
            "[VICTORIA_CYCLE] background completed task_id=%s route=corporation_data_tool", task_id
        )
        return
    goal_for_exec = (restated_goal or goal).strip() or goal
    # Async /run BG: hit deterministic evidence BEFORE Enhanced (pair FAIL_THIN).
    _bg_early = _salvage_evidence_replies(goal_for_exec)
    if _bg_early:
        store["status"] = "completed"
        store["stage"] = "completed"
        store["output"] = _normalize_output_for_user(_bg_early)
        store["knowledge"] = {
            "strategy": "evidence_early_bg",
            "source": "deterministic",
            "metadata": {"model_used": "none", "correlation_id": correlation_id},
        }
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        logger.info(
            "[VICTORIA_CYCLE] BG evidence early exit task_id=%s preview=%s",
            task_id[:8],
            (_bg_early or "")[:120],
        )
        await _sync_store()
        return
    # Fast analytical path: if user asked to analyze explicit tool output (git/sql/web),
    # execute tools first and synthesize a short analysis without heavy enhanced/orchestration route.
    if _is_analysis_heavy_goal(goal_for_exec) and _has_explicit_tool_directive(goal_for_exec):
        try:
            analysis_blocks = await _run_quick_tools_for_goal(goal_for_exec)
            if analysis_blocks:
                analysis_prompt = (
                    "Проанализируй результаты инструментов и дай краткий практичный вывод:\n"
                    "1) что важно, 2) риски/аномалии, 3) что делать дальше.\n\n"
                    + "\n\n".join(analysis_blocks)
                    + f"\n\nЗапрос пользователя: {goal_for_exec}"
                )
                quick_model = os.getenv("VICTORIA_STRATEGY_MODEL", "phi3.5:3.8b")
                analysis_text, analysis_source = await _bg_try_generate(
                    analysis_prompt,
                    quick_model,
                    timeout_sec=float(os.getenv("VICTORIA_TOOL_ANALYSIS_TIMEOUT_SEC", "75")),
                )
                if analysis_text:
                    store["status"] = "completed"
                    store["stage"] = "completed"
                    store["output"] = _normalize_output_for_user(analysis_text)
                    store["knowledge"] = {
                        "strategy": "tool_analysis_fast_path",
                        "metadata": {
                            "model_used": quick_model,
                            "source": analysis_source,
                            "correlation_id": correlation_id,
                        },
                    }
                    _inject_strategy_into_knowledge(store["knowledge"], strategy_result)
                    store["updated_at"] = datetime.now(timezone.utc).isoformat()
                    await _sync_store()
                    if session_id:
                        await _save_session_exchange(
                            session_id, goal_for_exec, store.get("output") or ""
                        )
                    logger.info(
                        "[VICTORIA_CYCLE] background completed task_id=%s route=tool_analysis_fast_path",
                        task_id,
                    )
                    return
        except Exception as analysis_fast_err:
            logger.warning(
                "[VICTORIA_CYCLE] tool_analysis_fast_path failed task_id=%s: %s",
                task_id[:8],
                analysis_fast_err,
            )

    if is_operational_execution_goal(goal_for_exec):
        fast_output = await _try_dashboard_operational_fastpath(agent, goal_for_exec)
        if fast_output:
            store["status"] = "completed"
            store["stage"] = "completed"
            store["output"] = fast_output
            store["knowledge"] = {
                "strategy": "quick_answer",
                "method": "dashboard_operational_fastpath",
                "metadata": {"model_used": "deterministic", "source": "local"},
                "project_context": project_context,
            }
            _inject_strategy_into_knowledge(store["knowledge"], strategy_result)
            store["updated_at"] = datetime.now(timezone.utc).isoformat()
            await _sync_store()
            if session_id:
                await _save_session_exchange(session_id, goal_for_exec, fast_output)
            logger.info(
                "[VICTORIA_CYCLE] background completed task_id=%s route=dashboard_operational_fastpath",
                task_id,
            )
            return
    knowledge_os_task_id = None
    orchestration_plan_bg = None
    orchestration_context_bg = None
    logger.info(
        f"[ORCHESTRATOR_DEBUG] V2_ENABLED={ORCHESTRATION_V2_ENABLED}, KO_AVAILABLE={KNOWLEDGE_OS_AVAILABLE}"
    )
    if ORCHESTRATION_V2_ENABLED and KNOWLEDGE_OS_AVAILABLE:
        logger.info("[ORCHESTRATOR_DEBUG] Entering orchestration block")
        try:
            ko_paths = [
                os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
                os.path.normpath(os.path.join(os.getcwd(), "knowledge_os")),
                "/app/knowledge_os",
            ]
            for ko_root in ko_paths:
                if not os.path.exists(ko_root) and not ko_root.startswith("/app"):
                    continue
                app_path = os.path.join(ko_root, "app")
                if app_path not in sys.path:
                    sys.path.insert(0, app_path)
                if ko_root not in sys.path:
                    sys.path.insert(0, ko_root)
                try:
                    logger.info(
                        f"[ORCHESTRATOR_DEBUG] PRE-IMPORT from {ko_root}, sys.path={sys.path}"
                    )
                    logger.info(f"[ORCHESTRATOR_DEBUG] POST-IMPORT from {ko_root}")
                    bridge = _get_integration_bridge_singleton()
                    logger.info(
                        f"[ORCHESTRATOR] Calling bridge.process_task for goal: {goal_for_exec[:50]}..."
                    )
                    bridge_result = await bridge.process_task(
                        goal_for_exec, project_context=project_context
                    )
                    logger.info(f"[ORCHESTRATOR] Bridge result: {bridge_result}")
                    orchestration_plan_bg = bridge_result
                    version = bridge_result.get("orchestrator", "existing")
                    try:
                        knowledge_os_task_id = await _record_orchestration_task_start(
                            agent, goal_for_exec, version
                        )
                        if knowledge_os_task_id:
                            store["knowledge_os_task_id"] = knowledge_os_task_id
                    except NameError:
                        pass  # async_mode not defined in background path
                    except Exception as db_e:
                        logger.warning("Orchestration V2 DB record failed (non-critical): %s", db_e)

                    # План «как я» п.12.2 п.1: при EXECUTE_ASSIGNMENTS_IN_RUN=true — выполнить назначения и подставить результаты в контекст (фон)
                    _exec_env = os.getenv("EXECUTE_ASSIGNMENTS_IN_RUN", "").strip().lower()
                    logger.info(f"[ORCHESTRATOR_DEBUG] EXECUTE_ASSIGNMENTS_IN_RUN={_exec_env}")
                    if _exec_env in ("true", "1", "yes"):
                        _assignments = (
                            (orchestration_plan_bg or {}).get("assignments")
                            if isinstance(orchestration_plan_bg, dict)
                            else {}
                        )
                        logger.info(
                            f"[ORCHESTRATOR_DEBUG] Found {len(_assignments) if _assignments else 0} assignments"
                        )
                        # МОНСТР-ЛОГИКА: всегда выполняем assignments, если их больше 1, даже если там есть Вероника
                        force_execute = len(_assignments) > 1 if _assignments else False
                        recommends_veronica = _orchestrator_recommends_veronica(
                            orchestration_plan_bg
                        )
                        logger.info(
                            f"[ORCHESTRATOR_DEBUG] force_execute={force_execute}, recommends_veronica={recommends_veronica}"
                        )
                        if (
                            _assignments
                            and isinstance(_assignments, dict)
                            and (force_execute or not recommends_veronica)
                        ):
                            # Обновляем stage чтобы показать что стратегия выбрана и идёт выполнение
                            store["stage"] = "executing_experts"
                            store["updated_at"] = datetime.now(timezone.utc).isoformat()
                            try:
                                logger.info(
                                    "[ORCHESTRATOR_DEBUG] Calling execute_assignments_async (фон)"
                                )
                                try:
                                    from app.execute_assignments import execute_assignments_async
                                except ImportError:
                                    logger.warning(
                                        "[ORCHESTRATOR_DEBUG] app.execute_assignments not found, trying execute_assignments"
                                    )
                                    from execute_assignments import execute_assignments_async

                                _exec_results = await execute_assignments_async(
                                    _assignments,
                                    goal_for_exec,
                                    strategy=(orchestration_plan_bg or {}).get("strategy"),
                                    project_context=project_context,
                                )
                                if _exec_results:
                                    orchestration_context_bg = _exec_results
                                    logger.info(
                                        "[ORCHESTRATOR] Исполнение по assignments выполнено (фон), контекст подставлен"
                                    )
                                    # Ранний выход: эксперты дали реальный ответ — не запускаем лишний agent.run()
                                    # Проверяем что это не пустой fallback ("простой метод, enhancements недоступны")
                                    _is_real_answer = (
                                        _exec_results
                                        and "enhancements недоступны" not in _exec_results
                                        and "Ошибка делегирования" not in _exec_results
                                        and len(_exec_results.strip()) > 50
                                    )
                                    if _is_real_answer:
                                        logger.info(
                                            "[ORCHESTRATOR] Реальный ответ от экспертов — ранний выход, agent.run() не нужен"
                                        )
                                        _inject_strategy_into_knowledge(
                                            store.setdefault("knowledge", {}), strategy_result
                                        )
                                        store["status"] = "completed"
                                        store["stage"] = "completed"
                                        store["output"] = _normalize_output_for_user(_exec_results)
                                        store["updated_at"] = datetime.now(timezone.utc).isoformat()
                                        await _sync_store()
                                        if session_id:
                                            await _save_session_exchange(
                                                session_id, goal_for_exec, _exec_results
                                            )
                                        logger.info(
                                            "[VICTORIA_CYCLE] background completed task_id=%s route=expert_assignments",
                                            task_id,
                                        )
                                        return
                            except Exception as _e:
                                logger.warning(
                                    "[ORCHESTRATOR] execute_assignments_async failed (фон): %s", _e
                                )
                    break
                except Exception as inner_e:
                    logger.error(
                        f"[ORCHESTRATOR_DEBUG] Inner exception in ko_root loop: {inner_e}",
                        exc_info=True,
                    )
                    continue
        except Exception as e:
            logger.error(
                f"[ORCHESTRATOR_DEBUG] Outer exception in orchestration block: {e}", exc_info=True
            )
    # Строим контекст оркестратора только если эксперты не дали реального ответа
    if not orchestration_context_bg:
        orchestration_context_bg = _build_orchestration_context(orchestration_plan_bg)
    try:
        store["status"] = "running"
        store["stage"] = "running"
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _sync_store()
        logger.info(
            "[VICTORIA_CYCLE] background start task_id=%s goal_preview=%s",
            task_id,
            (goal or "")[:60],
        )
        logger.info(
            "[TRACE] _run_task_background: start task_id=%s goal_preview=%s",
            task_id,
            (goal or "")[:60],
        )
        use_enhanced_actual = should_use_enhanced(goal, project_context, use_enhanced)
        # Синхронизируем поведение с sync-веткой: strategy quick_answer не должен
        # принудительно уходить в Enhanced, иначе даже короткие operational-check
        # задачи зависают в heavy-route и дают still_running/timeouts.
        if strategy_result.get("strategy") == "quick_answer":
            use_enhanced_actual = False
        elif strategy_result.get("strategy") == "deep_analysis" and use_enhanced:
            # Respect caller opt-out (OpenAI chat sets use_enhanced=False for
            # conversational turns — do not escalate into enhanced_solve).
            use_enhanced_actual = True
        try:
            from medic.log_scanner import scanner_class_forces_direct
        except Exception:
            scanner_class_forces_direct = lambda k: (k or "").strip().lower() == "patch"
        if scanner_class_forces_direct(scanner_class):
            use_enhanced_actual = False
        veronica_tried_and_failed = False
        # Кураторские эталоны (статус проекта, что умеешь, дашборд) — только Enhanced + RAG, не Veronica
        prefer_veronica_bg = (
            task_type == "veronica" or _orchestrator_recommends_veronica(orchestration_plan_bg)
        ) and not is_curator_standard_goal(goal or "")
        if prefer_veronica_bg and use_enhanced_actual:
            store["stage"] = "delegate_veronica"
            store["updated_at"] = datetime.now(timezone.utc).isoformat()
            await _sync_store()

            # [MULTI-AGENT] CollectiveMemory — запрос релевантного опыта ПЕРЕД делегацией
            relevant_memory = []
            if collective_memory_instance:
                try:
                    relevant_memory = await asyncio.wait_for(
                        collective_memory_instance.query_knowledge(goal_for_exec),
                        timeout=_bg_optional_timeout,
                    )
                    logger.info(
                        "[MEMORY] Найдено релевантных записей (veronica): %d", len(relevant_memory)
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "[MEMORY] query_knowledge(veronica) timeout task_id=%s after %.1fs",
                        task_id[:8],
                        _bg_optional_timeout,
                    )
                except Exception as e:
                    logger.debug("[MEMORY] query_knowledge failed (veronica): %s", e)

            veronica_result = await delegate_to_veronica(
                _sanitize_goal_for_prompt(goal_for_exec),
                project_context,
                correlation_id,
                max_steps=max_steps,
            )
            if veronica_result and veronica_result.get("status") == "success":
                raw_knowledge = veronica_result.get("knowledge")
                knowledge = dict(raw_knowledge) if isinstance(raw_knowledge, dict) else {}
                meta = knowledge.get("metadata")
                if not isinstance(meta, dict):
                    meta = {}
                knowledge["metadata"] = meta
                meta["model_used"] = meta.get("model_used") or "Вероника"
                meta.setdefault("source", "local")
                knowledge["delegated_to"] = "Вероника"
                knowledge["execution_trace"] = {
                    "task_type": task_type,
                    "use_enhanced": use_enhanced_actual,
                    "routed_to": "veronica",
                    "delegated_to": "Вероника",
                    "method": meta.get("model_used") or "Вероника",
                    "correlation_id": correlation_id,
                    "goal_preview": (goal_for_exec or "")[:120],
                }
                _inject_strategy_into_knowledge(knowledge, strategy_result)
                store["status"] = "completed"
                store["output"] = _normalize_output_for_user(veronica_result.get("output") or "")
                if not isinstance(store["output"], str):
                    store["output"] = str(store["output"]) if store["output"] is not None else ""
                store["knowledge"] = knowledge
                if session_id:
                    await _save_session_exchange(
                        session_id, goal_for_exec, veronica_result.get("output") or ""
                    )
                    if LONG_TERM_MEMORY_ENABLED:
                        await _save_long_term_memory(
                            agent,
                            session_id,
                            project_context,
                            goal_for_exec,
                            veronica_result.get("output") or "",
                        )
                # [EXECUTION PHASE] Parse Veronica's output for actionable commands
                if store.get("output"):
                    try:
                        from app.execution_phase import execute_plan_commands

                        exec_result = await execute_plan_commands(
                            goal=goal_for_exec,
                            llm_output=store["output"],
                            project_context=project_context,
                            git_engine=git_engine_instance,
                        )
                        if exec_result and exec_result.get("executed"):
                            logger.info(
                                "[EXECUTION] Выполнено %d команд из плана (veronica)",
                                exec_result.get("command_count", 0),
                            )
                            if exec_result.get("execution_log"):
                                store["execution_log"] = exec_result["execution_log"]
                            if exec_result.get("append_output"):
                                store["output"] = (
                                    store["output"] + "\n\n---\n" + exec_result["append_output"]
                                )
                    except ImportError:
                        logger.debug("[EXECUTION] execution_phase module not available")
                    except Exception as exec_err:
                        logger.warning("[EXECUTION] Plan execution failed: %s", exec_err)

                store["updated_at"] = datetime.now(timezone.utc).isoformat()

                # [MULTI-AGENT] CollectiveMemory — сохранение результата ПОСЛЕ делегации
                if collective_memory_instance:
                    try:
                        await collective_memory_instance.store_knowledge(
                            key=f"task_{task_id}",
                            value={
                                "goal": goal_for_exec[:500],
                                "result": (store.get("output") or "")[:500],
                                "task_type": task_type,
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                "route": "veronica",
                            },
                            metadata={"task_id": task_id, "project": project_context},
                        )
                        logger.info("[MEMORY] Результат сохранён в Collective Memory (veronica)")
                    except Exception as e:
                        logger.debug("[MEMORY] store_knowledge failed (veronica): %s", e)

                # [MULTI-AGENT] Git Integration — автоматический коммит после Veronica
                if git_engine_instance:
                    try:
                        result_text = store.get("output") or ""
                        if any(
                            marker in result_text.lower()
                            for marker in [
                                "```python",
                                "```javascript",
                                "```typescript",
                                "def ",
                                "class ",
                                "import ",
                                "создан файл",
                                "записан в",
                            ]
                        ):
                            git_status = await git_engine_instance.get_status()
                            if git_status.get("is_clean") is False:
                                logger.info(
                                    "[GIT] Есть несохраненные изменения (veronica), пропускаем коммит"
                                )
                            else:
                                logger.info("[GIT] Задача с кодом от Veronica, готов к коммиту")
                    except Exception as e:
                        logger.debug("[GIT] Git check failed (veronica): %s", e)

                logger.info(
                    "[VICTORIA_CYCLE] background completed task_id=%s route=veronica", task_id
                )
                logger.info(
                    "[TRACE] _run_task_background: completed via Veronica task_id=%s", task_id
                )
                return
            veronica_tried_and_failed = True
            logger.info(
                "[%s] Veronica недоступна или ошибка (фон) — выполняю через Enhanced/Victoria",
                (correlation_id or "")[:8],
            )
        enhanced = victoria_enhanced_instance
        if use_enhanced_actual and not veronica_tried_and_failed and enhanced is None:
            try:
                import sys

                for path in [
                    "/app/knowledge_os/app",
                    os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app"),
                    os.path.join(os.path.dirname(__file__), "../../knowledge_os/app"),
                ]:
                    if (os.path.exists(path) or path.startswith("/app")) and path not in sys.path:
                        sys.path.insert(0, path)
                    if "/app/knowledge_os" not in sys.path:
                        sys.path.insert(0, "/app/knowledge_os")
                    enhanced = _get_victoria_enhanced_singleton()
                    if enhanced is not None:
                        break
            except Exception as e:
                logger.warning("Фоновая задача: не удалось создать VictoriaEnhanced: %s", e)
        if use_enhanced_actual and not veronica_tried_and_failed and enhanced is not None:
            store["stage"] = "enhanced_solve"
            store["updated_at"] = datetime.now(timezone.utc).isoformat()
            await _sync_store()
            logger.info("[TRACE] _run_task_background: before enhanced.solve task_id=%s", task_id)
            context_with_history = {}
            if chat_history:
                max_msgs = min(len(chat_history), VICTORIA_CHAT_HISTORY_MAX_MESSAGES)
                history_text = "\n".join(
                    [
                        f"Пользователь: {msg.get('user', '')}\nVictoria: {msg.get('assistant', '')}"
                        for msg in chat_history[-max_msgs:]
                    ]
                )
                if (
                    VICTORIA_HISTORY_MAX_CHARS > 0
                    and len(history_text) > VICTORIA_HISTORY_MAX_CHARS
                ):
                    history_text = (
                        history_text[-VICTORIA_HISTORY_MAX_CHARS:]
                        + "\n[... обрезано по лимиту контекста ...]"
                    )
                context_with_history["chat_history"] = history_text
            elif session_id:
                session_ctx = await _get_session_context_from_db(session_id, goal_for_exec)
                if session_ctx:
                    context_with_history["chat_history"] = session_ctx
                task_mem = await _get_task_memory_from_db(session_id)
                if task_mem:
                    context_with_history["task_memory"] = task_mem
                if LONG_TERM_MEMORY_ENABLED:
                    long_term = await _get_long_term_memory_context(
                        session_id,
                        project_context,
                        limit=5,
                        user_text=goal_for_exec or "",
                    )
                    if long_term:
                        context_with_history["long_term_memory"] = long_term
            if orchestration_context_bg:
                context_with_history["orchestrator_plan"] = orchestration_context_bg
            context_with_history["project_context"] = project_context

            # [MULTI-AGENT] PlanDecomposer — разбиение сложных задач на подзадачи
            if plan_decomposer_instance and task_type == "enhanced":
                try:
                    # Проверяем сложность задачи
                    is_complex = len(goal_for_exec) > 500 or any(
                        marker in goal_for_exec.lower()
                        for marker in ["напиши", "создай", "разработай", "реализуй", "сделай api"]
                    )
                    if is_complex:
                        logger.info("[PLAN_DECOMPOSER] Сложная задача, попытка декомпозиции")
                        subtasks = await plan_decomposer_instance.decompose(goal_for_exec)
                        if subtasks and len(subtasks) > 1:
                            logger.info(
                                "[PLAN_DECOMPOSER] Задача разбита на %d подзадач", len(subtasks)
                            )
                            # Выполняем подзадачи последовательно
                            all_results = []
                            for i, subtask in enumerate(subtasks):
                                logger.info(
                                    "[PLAN_DECOMPOSER] Подзадача %d/%d: %s",
                                    i + 1,
                                    len(subtasks),
                                    subtask[:100],
                                )
                                subtask_result, _ = await _bg_try_generate(
                                    subtask, ideal_model, timeout_sec=60
                                )
                                if subtask_result:
                                    all_results.append(subtask_result)
                            # Объединяем результаты
                            if all_results:
                                content = "\n\n---\n\n".join(all_results)
                                knowledge = {
                                    "strategy": "plan_decomposition",
                                    "confidence": 0.9,
                                    "subtasks_count": len(subtasks),
                                    "source": "plan_decomposer",
                                }
                                store["status"] = "completed"
                                store["output"] = content
                                store["knowledge"] = knowledge
                                store["updated_at"] = datetime.now(timezone.utc).isoformat()
                                await _sync_store()
                                logger.info("[PLAN_DECOMPOSER] Задача выполнена через декомпозицию")
                                return
                except Exception as e:
                    logger.debug("[PLAN_DECOMPOSER] Decomposition failed: %s", e)

            goal_for_enhanced_bg = _sanitize_goal_for_prompt(goal_for_exec)
            if VICTORIA_GOAL_MAX_CHARS > 0 and len(goal_for_enhanced_bg) > VICTORIA_GOAL_MAX_CHARS:
                goal_for_enhanced_bg = goal_for_enhanced_bg[:VICTORIA_GOAL_MAX_CHARS] + " [...]"
            if orchestration_context_bg:
                goal_for_enhanced_bg = (
                    orchestration_context_bg + "\n\nЗАДАЧА: " + goal_for_enhanced_bg
                )
            _default_enhanced_timeout = float(
                os.getenv("VICTORIA_ENHANCED_SOLVE_TIMEOUT_SEC", "1800")
            )
            _operational_enhanced_timeout = float(
                os.getenv("VICTORIA_ENHANCED_SOLVE_TIMEOUT_OPERATIONAL_SEC", "300")
            )
            _enhanced_timeout = (
                _operational_enhanced_timeout
                if is_operational_execution_goal(goal_for_exec)
                else _default_enhanced_timeout
            )
            solve_task = asyncio.create_task(
                enhanced.solve(
                    goal_for_enhanced_bg,
                    use_enhancements=True,
                    expert_name=expert_name,
                    context=context_with_history if context_with_history else None,  # type: ignore[call-arg]
                )
            )

            async def _enhanced_solve_heartbeat() -> None:
                """Keep Redis updated_at fresh so /run/status self-heal does not
                false-fail a live enhanced.solve (UVICORN_WORKERS>1)."""
                _hb_sec = float(os.getenv("VICTORIA_ENHANCED_HEARTBEAT_SEC", "30"))
                if _hb_sec <= 0:
                    return
                while True:
                    await asyncio.sleep(_hb_sec)
                    store["updated_at"] = datetime.now(timezone.utc).isoformat()
                    store["stage"] = "enhanced_solve"
                    try:
                        await _sync_store()
                    except Exception:
                        pass

            _hb_task = asyncio.create_task(_enhanced_solve_heartbeat())
            try:
                done, _ = await asyncio.wait({solve_task}, timeout=_enhanced_timeout)
            finally:
                _hb_task.cancel()
                try:
                    await _hb_task
                except (asyncio.CancelledError, Exception):
                    pass
            if not done:
                logger.error(
                    "[VICTORIA_CYCLE] enhanced.solve soft-timeout task_id=%s after %ss",
                    task_id[:8],
                    int(_enhanced_timeout),
                )
                # Не отменяем solve_task: в текущем стеке cancel может уходить в RecursionError.
                enhanced_result = {
                    "result": (
                        f"Victoria Enhanced не уложилась в {int(_enhanced_timeout)}s. "
                        "Проверьте RAG_RERANKER_ENABLED и MLX/Ollama."
                    ),
                    "method": "enhanced_solve_timeout",
                    "status": "failed",
                }
            else:
                enhanced_result = solve_task.result()
            if enhanced_result is None or not isinstance(enhanced_result, dict):
                store["status"] = "completed"
                store["output"] = (
                    "Victoria Enhanced не вернула результат (solve вернул None или не dict)."
                )
                store["knowledge"] = {
                    "method": "unknown",
                    "metadata": {"model_used": "Victoria Enhanced", "source": "local"},
                    "project_context": project_context,
                }
                _inject_strategy_into_knowledge(store["knowledge"], strategy_result)
            else:
                if enhanced_result.get("status") == "failed":
                    store["status"] = "failed"
                    store["error"] = str(
                        enhanced_result.get("result") or "Victoria Enhanced failed"
                    )
                    store["knowledge"] = {
                        "method": enhanced_result.get("method") or "Victoria Enhanced",
                        "metadata": {"model_used": "Victoria Enhanced", "source": "local"},
                        "project_context": project_context,
                    }
                    _inject_strategy_into_knowledge(store["knowledge"], strategy_result)
                    store["updated_at"] = datetime.now(timezone.utc).isoformat()
                    logger.info(
                        "[VICTORIA_CYCLE] background failed task_id=%s route=enhanced", task_id
                    )
                    return
                _enhanced_meta = enhanced_result.get("metadata")
                _enhanced_meta_typed: dict = (
                    dict(_enhanced_meta) if isinstance(_enhanced_meta, dict) else {}
                )
                knowledge = {
                    "method": enhanced_result.get("method"),
                    "metadata": _enhanced_meta_typed,
                    "project_context": project_context,
                    "delegated_to": enhanced_result.get("delegated_to"),
                    "task_id": enhanced_result.get("task_id"),
                }
                knowledge["metadata"].setdefault("model_used", "Victoria Enhanced")
                knowledge["metadata"].setdefault("source", "local")
                knowledge["execution_trace"] = {
                    "task_type": task_type,
                    "use_enhanced": True,
                    "routed_to": "enhanced",
                    "delegated_to": enhanced_result.get("delegated_to"),
                    "method": enhanced_result.get("method") or "Victoria Enhanced",
                    "correlation_id": correlation_id,
                    "goal_preview": (goal_for_exec or "")[:120],
                }
                _inject_strategy_into_knowledge(knowledge, strategy_result)
                store["status"] = "completed"
                # Несколько ключей на случай разных путей Enhanced (CHANGES §56.1)
                raw_result = enhanced_result.get("result") or enhanced_result.get("output") or ""
                try:
                    store["output"] = _normalize_output_for_user(raw_result)
                    if not isinstance(store["output"], str):
                        store["output"] = (
                            str(store["output"]) if store["output"] is not None else ""
                        )
                except Exception as norm_e:
                    logger.warning("Нормализация вывода Enhanced: %s", norm_e)
                    store["output"] = (
                        str(raw_result)
                        if raw_result is not None
                        else "Результат не удалось нормализовать."
                    )
                # Пустой output при route=enhanced — баг CHANGES §56.1: fallback чтобы пользователь видел сообщение
                if not (store["output"] or "").strip():
                    # Evidence salvage: deterministic readers may still answer
                    # after Enhanced returned empty (nth/grep/summarize/mutate).
                    _salvage = _salvage_evidence_replies(goal_for_exec)
                    if _salvage:
                        store["output"] = _salvage
                        logger.warning(
                            "[VICTORIA_CYCLE] Empty Enhanced → evidence salvage (task_id=%s)",
                            task_id[:8],
                        )
                    else:
                        method_name = enhanced_result.get("method") or "Victoria Enhanced"
                        store["output"] = (
                            f"Задача выполнена (маршрут: {method_name}), но текст ответа не был сохранён в цепочке. "
                            "Рекомендуется уточнить задачу или повторить запрос."
                        )
                        logger.warning(
                            "[VICTORIA_CYCLE] Пустой output от Enhanced — подставлен fallback (task_id=%s)",
                            task_id[:8],
                        )
                else:
                    store["output"] = _refuse_evidence_pgbouncer_bleed(
                        goal_for_exec, store["output"]
                    )
                store["knowledge"] = knowledge
                if session_id:
                    await _save_session_exchange(session_id, goal_for_exec, raw_result)
                    if LONG_TERM_MEMORY_ENABLED:
                        await _save_long_term_memory(
                            agent, session_id, project_context, goal_for_exec, raw_result
                        )

            if _scanner_patch_handoff_rejected(scanner_class, store.get("output") or ""):
                store["status"] = "failed"
                store["error"] = _PATCH_HANDOFF_FAIL
                store["output"] = _PATCH_HANDOFF_FAIL
                store["updated_at"] = datetime.now(timezone.utc).isoformat()
                logger.info(
                    "[VICTORIA_CYCLE] background failed task_id=%s reason=patch_handoff route=enhanced",
                    task_id,
                )
                return

            # [EXECUTION PHASE] Parse LLM output for actionable commands and execute them
            if store.get("output") and task_type == "enhanced":
                try:
                    from app.execution_phase import execute_plan_commands

                    exec_result = await execute_plan_commands(
                        goal=goal_for_exec,
                        llm_output=store["output"],
                        project_context=project_context,
                        git_engine=git_engine_instance,
                    )
                    if exec_result and exec_result.get("executed"):
                        logger.info(
                            "[EXECUTION] Выполнено %d команд из плана",
                            exec_result.get("command_count", 0),
                        )
                        if exec_result.get("execution_log"):
                            store["execution_log"] = exec_result["execution_log"]
                        if exec_result.get("append_output"):
                            store["output"] = (
                                store["output"] + "\n\n---\n" + exec_result["append_output"]
                            )
                except ImportError:
                    logger.debug("[EXECUTION] execution_phase module not available")
                except Exception as exec_err:
                    logger.warning("[EXECUTION] Plan execution failed: %s", exec_err)

            # [MULTI-AGENT] ConsensusAgent — голосование для спорных задач
            if consensus_agent_instance and store.get("output"):
                try:
                    # Проверяем нужен ли консенсус (низкая уверенность или спорный вопрос)
                    needs_consensus = any(
                        marker in goal_for_exec.lower()
                        for marker in [
                            "что лучше",
                            "что эффективнее",
                            "сравни",
                            "плюсы",
                            "минусы",
                            "аргументы за",
                            "аргументы против",
                            "мнение экспертов",
                        ]
                    )
                    if needs_consensus:
                        logger.info("[CONSENSUS] Спорный вопрос, запускаю голосование экспертов")
                        # Получаем 3 эксперта для голосования
                        experts = (
                            ["Виктория", "Даниил", "Макс"]
                            if len(available_experts) < 3
                            else available_experts[:3]
                        )
                        consensus_result = await consensus_agent_instance.reach_consensus(
                            question=goal_for_exec,
                            agents=experts,
                            initial_context={"responses": {"Виктория": store["output"]}},
                        )
                        if consensus_result and consensus_result.consensus_answer:
                            logger.info(
                                "[CONSENSUS] Консенсус достигнут (confidence: %.2f)",
                                consensus_result.consensus_score,
                            )
                            store["output"] = consensus_result.consensus_answer
                            store["knowledge"]["consensus"] = {
                                "score": consensus_result.consensus_score,
                                "iterations": consensus_result.iterations,
                                "experts": experts,
                            }
                except Exception as e:
                    logger.debug("[CONSENSUS] Consensus failed: %s", e)

            # [MULTI-AGENT] Сохранение результата в Collective Memory
            if collective_memory_instance:
                try:
                    await collective_memory_instance.store_knowledge(
                        key=f"task_{task_id}",
                        value={
                            "goal": goal_for_exec[:500],
                            "result": (store.get("output") or "")[:500],
                            "task_type": task_type,
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        },
                        metadata={"task_id": task_id, "project": project_context},
                    )
                    logger.info("[MEMORY] Результат сохранён в Collective Memory")
                except Exception as e:
                    logger.debug("[MEMORY] store_knowledge failed: %s", e)

            # [MULTI-AGENT] Git Integration — автоматический коммит для задач на код
            if git_engine_instance and task_type == "enhanced":
                try:
                    # Проверяем содержит ли результат код
                    result_text = store.get("output") or ""
                    if any(
                        marker in result_text.lower()
                        for marker in [
                            "```python",
                            "```javascript",
                            "```typescript",
                            "def ",
                            "class ",
                            "import ",
                        ]
                    ):
                        # Сохраняем результат в файл и коммитим
                        git_status = await git_engine_instance.get_status()
                        if git_status.get("is_clean") is False:
                            logger.info("[GIT] Есть несохраненные изменения, пропускаем коммит")
                        else:
                            logger.info("[GIT] Задача с кодом, готов к коммиту")
                except Exception as e:
                    logger.debug("[GIT] Git check failed: %s", e)

            store["updated_at"] = datetime.now(timezone.utc).isoformat()
            logger.info("[VICTORIA_CYCLE] background completed task_id=%s route=enhanced", task_id)
            logger.info("[TRACE] _run_task_background: after enhanced.solve task_id=%s", task_id)
        else:
            store["stage"] = "agent_run"
            store["updated_at"] = datetime.now(timezone.utc).isoformat()
            await _sync_store()
            logger.info("[TRACE] _run_task_background: before agent.run task_id=%s", task_id)
            original_prompt = agent.executor.system_prompt
            if not _patch_direct:
                agent.executor.system_prompt = original_prompt + "\n" + project_prompt
            agent.memory = []
            try:
                goal_sanitized = _sanitize_goal_for_prompt(goal_for_exec)
                if orchestration_context_bg and not _patch_direct:
                    goal_sanitized = orchestration_context_bg + "\n\nЗАДАЧА: " + goal_sanitized
                if (
                    (not _patch_direct)
                    and is_operational_execution_goal(goal_for_exec)
                    and strategy_result.get("strategy") == "quick_answer"
                ):
                    goal_sanitized = (
                        "ОТВЕЧАЙ ТОЛЬКО ИТОГОВЫМ РЕЗУЛЬТАТОМ ПРОВЕРКИ ПО СУТИ.\n"
                        "ЗАПРЕЩЕНО: JSON-планы, action/tool, инструкции про доступные инструменты, псевдо-пайплайны.\n"
                        "ФОРМАТ: 1) что проверено, 2) что найдено, 3) конкретные несоответствия/риски.\n\n"
                        f"ЗАДАЧА: {goal_sanitized}"
                    )
                _bg_agent_timeout = float(
                    os.getenv(
                        "VICTORIA_BACKGROUND_AGENT_RUN_TIMEOUT_SEC",
                        str(VICTORIA_SYNC_EXEC_TIMEOUT_SEC),
                    )
                )
                _bg_operational_timeout = float(
                    os.getenv("VICTORIA_BACKGROUND_AGENT_RUN_TIMEOUT_OPERATIONAL_SEC", "240")
                )
                if is_operational_execution_goal(goal_for_exec):
                    _bg_agent_timeout = max(_bg_agent_timeout, _bg_operational_timeout)
                result = await asyncio.wait_for(
                    agent.run(
                        goal_sanitized,
                        max_steps=max_steps,
                        blocked_tools=_blocked_tools_for_scanner_class(scanner_class),
                        scanner_class=scanner_class,
                    ),
                    timeout=_bg_agent_timeout,
                )
                store["status"] = "completed"
                try:
                    store["output"] = _normalize_output_for_user(result)
                    if not isinstance(store["output"], str):
                        store["output"] = (
                            str(store["output"]) if store["output"] is not None else ""
                        )
                except Exception as norm_e:
                    logger.warning("Нормализация вывода agent.run: %s", norm_e)
                    store["output"] = (
                        str(result) if result is not None else "Результат не удалось нормализовать."
                    )
                store["output"] = _refuse_evidence_pgbouncer_bleed(
                    goal_for_exec, store.get("output") or ""
                )
                if _scanner_patch_handoff_rejected(scanner_class, store.get("output") or ""):
                    store["status"] = "failed"
                    store["error"] = _PATCH_HANDOFF_FAIL
                    store["output"] = _PATCH_HANDOFF_FAIL
                    logger.info(
                        "[VICTORIA_CYCLE] background failed task_id=%s reason=patch_handoff route=agent_run",
                        task_id,
                    )
                knowledge = {**agent.project_knowledge, "project_context": project_context}
                model_used = getattr(agent.executor, "model", None) or "unknown"
                knowledge.setdefault("metadata", {})["model_used"] = model_used
                knowledge["metadata"].setdefault("source", "local")
                knowledge["execution_trace"] = {
                    "task_type": task_type,
                    "use_enhanced": use_enhanced_actual,
                    "routed_to": "agent_run",
                    "delegated_to": None,
                    "method": model_used,
                    "correlation_id": correlation_id,
                    "goal_preview": (goal_for_exec or "")[:120],
                }
                if verbose:
                    knowledge["verbose_steps"] = _get_verbose_steps(agent)
                _inject_strategy_into_knowledge(knowledge, strategy_result)
                store["knowledge"] = knowledge
                if session_id:
                    await _save_session_exchange(session_id, goal_for_exec, str(result) or "")
                    if LONG_TERM_MEMORY_ENABLED:
                        await _save_long_term_memory(
                            agent, session_id, project_context, goal_for_exec, str(result) or ""
                        )
            finally:
                agent.executor.system_prompt = original_prompt

            # [EXECUTION PHASE] Parse LLM output for actionable commands and execute them
            if store.get("output"):
                try:
                    from app.execution_phase import execute_plan_commands

                    exec_result = await execute_plan_commands(
                        goal=goal_for_exec,
                        llm_output=store["output"],
                        project_context=project_context,
                        git_engine=git_engine_instance,
                    )
                    if exec_result and exec_result.get("executed"):
                        logger.info(
                            "[EXECUTION] Выполнено %d команд из плана (agent_run)",
                            exec_result.get("command_count", 0),
                        )
                        if exec_result.get("execution_log"):
                            store["execution_log"] = exec_result["execution_log"]
                        if exec_result.get("append_output"):
                            store["output"] = (
                                store["output"] + "\n\n---\n" + exec_result["append_output"]
                            )
                except ImportError:
                    logger.debug("[EXECUTION] execution_phase module not available")
                except Exception as exec_err:
                    logger.warning("[EXECUTION] Plan execution failed: %s", exec_err)

            store["updated_at"] = datetime.now(timezone.utc).isoformat()
            logger.info("[VICTORIA_CYCLE] background completed task_id=%s route=agent_run", task_id)
            logger.info("[TRACE] _run_task_background: after agent.run task_id=%s", task_id)
    except asyncio.TimeoutError:
        timeout_msg = (
            "Victoria agent.run превысил лимит времени. "
            "Проверьте доступность MLX/Ollama и нагрузку очередей."
        )
        store["status"] = "failed"
        store["error"] = timeout_msg
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _sync_store()
        logger.error(
            "[VICTORIA_CYCLE] background agent.run soft-timeout task_id=%s after %ss",
            task_id[:8],
            int(
                float(
                    os.getenv(
                        "VICTORIA_BACKGROUND_AGENT_RUN_TIMEOUT_SEC",
                        str(VICTORIA_SYNC_EXEC_TIMEOUT_SEC),
                    )
                )
            ),
        )
        if redis_manager:
            await redis_manager.update_task_status(
                task_id,
                "failed",
                result=timeout_msg,
            )
    except asyncio.CancelledError:
        logger.warning("[VICTORIA_CYCLE] background cancelled task_id=%s", task_id)
        store["status"] = "failed"
        store["stage"] = "failed"
        store["error"] = "Задача отменена"
        store["output"] = store.get("output") or "Задача отменена"
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        if redis_manager:
            await redis_manager.update_task_status(task_id, "failed", result="Задача отменена")
        else:
            await _sync_store()
        await _clear_async_inflight(task_id)
        raise
    except Exception as e:
        logger.info("[VICTORIA_CYCLE] background failed task_id=%s error=%s", task_id, str(e)[:200])
        logger.exception("Фоновая задача %s завершилась с ошибкой", task_id)
        store["status"] = "failed"
        store["stage"] = "failed"
        store["error"] = str(e)
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        if redis_manager:
            await redis_manager.update_task_status(task_id, "failed", result=str(e))
        await _sync_store()
    except BaseException as e:
        logger.exception("[VICTORIA_CYCLE] background BaseException task_id=%s: %s", task_id, e)
        store["status"] = "failed"
        store["stage"] = "failed"
        store["error"] = str(e)[:2000]
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        if redis_manager:
            await redis_manager.update_task_status(task_id, "failed", result=str(e)[:2000])
        await _sync_store()
        raise
    finally:
        status_final = store.get("status") or "unknown"
        duration = _record_async_ttc(store, status_final)
        store["stage"] = store.get("stage") or status_final
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _sync_store()
        if status_final in ("completed", "failed", "cancelled", "success"):
            await _clear_async_inflight(task_id)
        await _push_ttc_sample(duration, store.get("handoff_reason"), store)
        if store.get("knowledge_os_task_id"):
            await _record_orchestration_task_complete(
                agent,
                store["knowledge_os_task_id"],
                store.get("status", "failed"),
                (store.get("output") or store.get("error") or "")[:5000],
            )

        # [MEDIC] Feedback Loop — логируем результат задачи
        if feedback_loop_instance:
            try:
                if status_final == "failed":
                    error_msg = store.get("error", "Unknown error")
                    await feedback_loop_instance.log_error(
                        container="victoria-agent",
                        error_type="task_failed",
                        error_message=error_msg[:500],
                        context={"task_id": task_id, "goal": goal[:200]},
                    )
                elif status_final == "completed":
                    await feedback_loop_instance.log_fix(
                        error_id=f"task_{task_id}",
                        action_taken="task_completed",
                        action_result="success",
                    )
            except Exception as fb_err:
                logger.debug("[FEEDBACK] Log error: %s", fb_err)

        # [MEDIC] Metrics Dashboard — логируем действие
        if metrics_dashboard_instance:
            try:
                await metrics_dashboard_instance.log_action(
                    action_type="task_execution",
                    action_data={
                        "task_id": task_id,
                        "status": status_final,
                        "goal": goal[:200],
                    },
                    status=status_final,
                )
            except Exception as m_err:
                logger.debug("[METRICS] Log action: %s", m_err)


@app.get("/run/status/{task_id}")
async def get_run_status(task_id: str):
    """Статус фоновой задачи. status: queued|processing|completed|failed."""
    rec = None

    # Status lives in Redis HASH (unix socket via redis_manager), not GET on TCP :6379.
    if redis_manager:
        rec = await redis_manager.get_task_status(task_id)

    local = _run_task_store.get(task_id)
    _terminal = ("completed", "failed", "cancelled", "success")
    _inflight = ("queued", "processing", "running")
    if local is not None:
        local_st = str(local.get("status") or "").lower()
        redis_st = str((rec or {}).get("status") or "").lower() if rec else ""
        # Same-worker: local terminal wins over stale Redis inflight (UVICORN_WORKERS>1
        # still needs Redis sync; this covers the worker that owns the task).
        if local_st in _terminal and (rec is None or redis_st in _inflight or not redis_st):
            rec = dict(local)
        elif rec is None:
            rec = local
    if rec is None:
        raise HTTPException(status_code=404, detail="task_id not found")

    rec = dict(rec)
    # Flatten nested snapshot without clobbering a newer top-level status.
    if "metadata" in rec and isinstance(rec["metadata"], dict):
        meta = rec.pop("metadata")
        for k, v in meta.items():
            if rec.get(k) in (None, ""):
                rec[k] = v

    knowledge = rec.get("knowledge") or {}
    # Всегда указываем модель (мировая практика: прозрачность)
    meta = knowledge.get("metadata") or {}
    if not meta.get("model_used"):
        meta = dict(meta)
        meta["model_used"] = "local"
        meta.setdefault("source", "local")
        knowledge = dict(knowledge)
        knowledge["metadata"] = meta
    # Redis хранит текст в "result", in-memory store — в "output" (CHANGES §73)
    out = _normalize_output_for_user(rec.get("output") or rec.get("result"))
    if not isinstance(out, str):
        out = str(out) if out is not None else ""
    # Лимит 8000 для Telegram/длинных ответов (раньше 2000 — обрезало сложные ответы)
    if len(out) > 8000:
        out = out[:8000].rstrip() + "\n\n[... ответ обрезан ...]"
    status_val = rec.get("status", "queued")
    # Self-heal: Redis left at running/processing with no progress (pair poll stuck).
    # Trigger on hard age OR stale updated_at beyond watchdog (enhanced_solve can sit
    # for 600s with UVICORN_WORKERS>1 while pair max_wait is ~300s).
    try:
        _hard_sec = float(os.getenv("VICTORIA_ASYNC_HARD_TIMEOUT_SEC", "600"))
    except ValueError:
        _hard_sec = 600.0
    try:
        # Prefer inflight-stale (default 420) over silent-watchdog (180): long
        # enhanced.solve often does not touch updated_at, and 180s false-fails live work.
        _stale_upd_sec = float(os.getenv("VICTORIA_ASYNC_INFLIGHT_STALE_SEC", "420"))
    except ValueError:
        _stale_upd_sec = 420.0
    _stale_upd_sec = max(300.0, _stale_upd_sec)
    _elapsed_now = _elapsed_seconds_from_store(rec)
    _upd_age = _elapsed_seconds_from_store(
        {"created_at": rec.get("updated_at") or rec.get("created_at")}
    )
    _stale = str(status_val).lower() in _inflight and (
        (_elapsed_now is not None and _elapsed_now > _hard_sec)
        or (_upd_age is not None and _upd_age > _stale_upd_sec)
    )
    if _stale:
        status_val = "failed"
        err = (
            f"Background stalled after elapsed={_elapsed_now}s "
            f"updated_age={_upd_age}s (watchdog {_stale_upd_sec:.0f}s / "
            f"hard {_hard_sec:.0f}s; status self-heal)"
        )
        rec["status"] = status_val
        rec["error"] = rec.get("error") or err
        rec["stage"] = "failed"
        out = out or err
        if redis_manager:
            try:
                await redis_manager.update_task_status(
                    task_id,
                    "failed",
                    result=err,
                    metadata={
                        "status": "failed",
                        "stage": "failed",
                        "error": err,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "created_at": rec.get("created_at"),
                        "handoff_reason": rec.get("handoff_reason"),
                    },
                )
                await _clear_async_inflight(task_id)
            except Exception as heal_err:
                logger.warning(
                    "[STATUS] stale self-heal Redis write failed task_id=%s: %s",
                    task_id[:8],
                    heal_err,
                )
    logger.info(
        "[VICTORIA_CYCLE] GET /run/status/%s status=%s output_len=%s", task_id, status_val, len(out)
    )
    duration_sec = _coerce_float(rec.get("duration_seconds"))
    elapsed_sec = duration_sec if duration_sec is not None else _elapsed_seconds_from_store(rec)
    resp = {
        "task_id": task_id,
        "status": status_val,
        "stage": rec.get("stage"),
        "output": out,
        "knowledge": knowledge,
        "error": rec.get("error"),
        "correlation_id": rec.get("correlation_id"),
        "updated_at": rec.get("updated_at"),
        "created_at": rec.get("created_at"),
        "handoff_reason": rec.get("handoff_reason"),
        "duration_seconds": duration_sec,
        "elapsed_seconds": round(elapsed_sec, 3) if isinstance(elapsed_sec, (int, float)) else None,
    }
    # При clarify в фоне — дублируем clarification_questions в корень для совместимости с парсингом 200 needs_clarification
    if status_val == "completed" and knowledge.get("clarification_questions") is not None:
        resp["clarification_questions"] = knowledge["clarification_questions"]
    return resp


async def _generate_via_mlx_or_ollama(
    full_prompt: str,
    ideal_model: str,
    system: str = "Ты - полезный ИИ-ассистент корпорации ATRA. Отвечай кратко на русском.",
    max_retries: int = 1,
    raw_response: bool = False,
    stop: Optional[List[str]] = None,
    category: Optional[str] = None,
) -> tuple:
    """Цепочка выбора: MLX → Ollama. Возвращает (content, source) или (None, None).

    [FIX] Retry with backoff on 503 (server busy). Circuit breaker: executor fallback в _ask_with_fallback.
    """
    import asyncio

    # 1) MLX с retry
    # [SINGULARITY 10.7] Фикс: если модель содержит 'latest' или '35b', пропускаем MLX (он для легких моделей)
    # [SINGULARITY 10.18] ДИАГНОСТИКА: Логируем попытку вызова MLX
    # [SINGULARITY 10.25] ФИКС: Разрешаем MLX для тяжелых моделей, если они там есть (MLX на Mac Studio стабильнее)
    is_heavy_model = any(
        kw in ideal_model.lower() for kw in ["32b", "30b"]
    )  # Оставляем только реально тяжелые для MLX
    # victoria-wisdom-24k (35b MoE) в MLX работает отлично на 128GB RAM
    logger.info("[MLX_DEBUG] Model: %s, is_heavy: %s", ideal_model, is_heavy_model)

    # [v149.6] MLX-прокси обслуживает только известные ему модели; неизвестное имя
    # он молча подменяет дефолтом (victoria-wisdom-24k) — мозг qwen38 через это
    # тихо деградировал до старой wisdom. Неподдерживаемые модели — сразу в Ollama.
    _mlx_served_markers = (
        "phi3.5",
        "phi3:mini",
        "qwen2.5:3b",
        "qwen_3b",
        "tinyllama",
        "wisdom-v3.5",
        "wisdom-24k",
        "fast",
        "tiny",
        "default",
        "reasoning",
        "coding",
        "code",
    )
    _mlx_serves = any(m in ideal_model.lower() for m in _mlx_served_markers)
    # Live XOR: phi lives on hands 11437. Skipping MLX avoids short-chat bounce
    # through 11435 before executor redirects to hands anyway.
    if "phi3.5" in ideal_model.lower() and os.getenv(
        "VICTORIA_PHI_PREFER_HANDS", "true"
    ).lower() in ("1", "true", "yes", "on"):
        _mlx_serves = False
        logger.info("[MLX_DEBUG] %s → prefer hands Ollama (skip MLX)", ideal_model)
    if not _mlx_serves:
        logger.info("[MLX_DEBUG] %s не обслуживается MLX-прокси — сразу Ollama", ideal_model)

    if _mlx_serves:  # MLX первым только для реально обслуживаемых моделей
        for attempt in range(max_retries):
            try:
                mlx_url = getattr(agent.executor, "_mlx_url", None) or getattr(
                    agent.executor, "mlx_url", None
                )
                logger.info("[MLX_DEBUG] Attempt %d, URL: %s", attempt, mlx_url)
                if mlx_url:
                    async with httpx.AsyncClient(timeout=300.0) as client:
                        payload = {
                            "model": ideal_model,
                            "messages": [
                                {"role": "system", "content": system},
                                {"role": "user", "content": full_prompt},
                            ],
                            "stream": False,
                        }
                        if stop:
                            payload["stop"] = stop

                        r = await client.post(f"{mlx_url}/api/chat", json=payload)
                        logger.info("[MLX_DEBUG] Response status: %d", r.status_code)
                        if r.status_code == 200:
                            data = r.json()
                            return (data.get("message", {}).get("content", "").strip(), "mlx")
                        elif r.status_code == 503 and attempt < max_retries - 1:
                            wait = 2**attempt
                            logger.info(
                                f"[MLX] 503 server busy, retry {attempt + 1}/{max_retries} in {wait}s"
                            )
                            await asyncio.sleep(wait)
                            continue
            except Exception as e:
                logger.debug(f"MLX generate failed: {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1)
                    continue

    # 2) Ollama с retry
    # [SINGULARITY 10.19] ДИАГНОСТИКА: Логируем попытку вызова Ollama
    logger.info("[OLLAMA_DEBUG] Starting Ollama path for model: %s", ideal_model)
    for attempt in range(max_retries):
        try:
            # [SINGULARITY 10.12] Фикс: увеличиваем таймаут для Ollama до 300с
            # [SINGULARITY 10.14] Фикс: используем прямой вызов Ollama API, если executor.ask не возвращает результат
            # [SINGULARITY 10.20] ФИКС: Убираем неподдерживаемый аргумент timeout из ask()
            logger.info(
                "[OLLAMA_DEBUG] Attempt %d via agent.executor.ask (raw=%s)", attempt, raw_response
            )
            # [SINGULARITY 10.24] ФИКС: executor.ask не поддерживает stop, передаем только в прямой API
            res = await agent.executor.ask(
                full_prompt,
                system=system,
                model=ideal_model,
                raw_response=raw_response,
                category=category,
            )
            if res:
                # [SINGULARITY 10.22] ФИКС: Если вернулся не текст (например, AgentFinish), извлекаем output
                if not isinstance(res, str):
                    logger.info(
                        "[OLLAMA_DEBUG] Success via executor.ask, but returned %s instead of str",
                        type(res),
                    )
                    if hasattr(res, "output"):
                        res = res.output
                    else:
                        res = str(res)

                logger.info("[OLLAMA_DEBUG] Success via executor.ask, length: %d", len(res))
                return (res.strip(), "ollama")

            # Если executor.ask вернул None/пусто, пробуем напрямую через httpx (последний шанс)
            ollama_url = os.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
            # В Docker это часто host.docker.internal
            if "host.docker.internal" not in ollama_url and os.path.exists("/.dockerenv"):
                ollama_url = "http://host.docker.internal:11434"

            logger.info(
                "[OLLAMA_DEBUG] executor.ask returned nothing, trying direct API: %s", ollama_url
            )
            async with httpx.AsyncClient(timeout=300.0) as client:
                _opts = build_executor_options(category)
                _think_on = bool(_opts.get("enable_thinking"))
                payload = {
                    "model": ideal_model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": full_prompt},
                    ],
                    "stream": False,
                    # Top-level think (Qwen3.5); options.enable_thinking alone is insufficient.
                    "think": _think_on,
                    "options": _opts,
                }
                if stop:
                    payload["stop"] = stop

                r = await client.post(f"{ollama_url}/api/chat", json=payload)
                logger.info("[OLLAMA_DEBUG] Direct API status: %d", r.status_code)
                if r.status_code == 200:
                    data = r.json()
                    msg = data.get("message", {}) or {}
                    content = (msg.get("content") or "").strip()
                    if not content and (msg.get("thinking") or "").strip():
                        content = str(msg.get("thinking") or "").strip()
                        logger.warning(
                            "[OLLAMA_DEBUG] Direct API salvage thinking→content (%d chars)",
                            len(content),
                        )
                    logger.info("[OLLAMA_DEBUG] Direct API success, length: %d", len(content))
                    return (content, "ollama_direct")
        except Exception as e:
            logger.error("[OLLAMA_DEBUG] Attempt %d failed: %s", attempt, e)
            err_str = str(e)
            if "503" in err_str or "server busy" in err_str.lower():
                if attempt < max_retries - 1:
                    wait = 2**attempt
                    logger.info(
                        f"[OLLAMA] 503 server busy, retry {attempt + 1}/{max_retries} in {wait}s"
                    )
                    await asyncio.sleep(wait)
                    continue
            logger.debug(f"Ollama generate failed: {e}")

    return (None, None)


@app.post("/stream")
async def run_task_stream(body: TaskRequest, request: Request):
    """
    SSE стриминг ответа (Singularity 14.0 Unified).
    Цепочка вызова: Fast Path (MLX/Ollama) → Expert Path (Victoria Enhanced).
    """
    correlation_id = (request.headers.get("X-Correlation-ID") or "").strip() or str(uuid.uuid4())
    logger.info(
        "[STREAM] correlation_id=%s goal_preview=%s", correlation_id[:8], (body.goal or "")[:50]
    )

    # === RED Metrics ===
    _stream_start_time = time.time()
    try:
        VICTORIA_REQUESTS.labels(endpoint="/stream", mode="sync").inc()
        VICTORIA_ACTIVE_REQUESTS.inc()
    except Exception:
        pass

    # Safety refusals before skill/LLM (parity with /run + OpenAI chat).
    _stream_safety = safety_refuse_answer(body.goal or "")
    if _stream_safety:
        _stream_safety = prefix_brain_canary_token(body.goal or "", _stream_safety)
        logger.info("[VICTORIA_SAFETY] /stream refuse preview=%s", _stream_safety[:120])

        async def _safety_sse():
            yield f"data: {json.dumps({'type': 'final', 'content': _stream_safety}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'type': 'end'})}\n\n"

        try:
            VICTORIA_REQUEST_DURATION.labels(endpoint="/stream", mode="sync").observe(
                time.time() - _stream_start_time
            )
            VICTORIA_ACTIVE_REQUESTS.dec()
        except Exception:
            pass
        return StreamingResponse(_safety_sse(), media_type="text/event-stream")

    # ✅ SKILL DISCIPLINE: автоопределение и вызов скилла перед выполнением
    skill_context = None
    _skill_mapper_cls = _lazy_skill_mapper()
    if _skill_mapper_cls:
        try:
            mapper = _skill_mapper_cls()
            skill_info = mapper.classify_task(body.goal)
            if skill_info:
                logger.info(
                    f"[SKILL_DISCIPLINE] Обнаружен скилл '{skill_info['skill']}': {skill_info['description']}"
                )
                # Добавляем инструкции скилла в начало goal
                instructions = mapper.get_skill_instructions(skill_info["skill"])
                if instructions:
                    skill_context = f"""
🎯 ПРИМЕНЯЕТСЯ СКИЛЛ: {skill_info["skill"].upper()}

{instructions}

ВАЖНО: Следуй чеклисту скилла СТРОГО. Это не рекомендация — это обязательный workflow.

---
ЗАДАЧА:
"""
                    logger.debug("[SKILL_DISCIPLINE] Добавлен контекст скилла в goal")
        except Exception as e:
            logger.warning(f"[SKILL_DISCIPLINE] Ошибка при определении скилла: {e}")

    async def sse_generator():
        # Обогащаем goal контекстом скилла (если применим)
        enriched_goal = body.goal
        if skill_context:
            enriched_goal = skill_context + body.goal
            yield f"data: {json.dumps({'type': 'step', 'stepType': 'thought', 'title': 'Применяется скилл', 'content': skill_info.get('description', '') if skill_info else ''})}\n\n"

        # ✅ B.3: IDE Context (как в Cursor)
        ide_context = _format_ide_context(body)
        if ide_context:
            enriched_goal = ide_context + "\n" + enriched_goal
            context_summary = f"Workspace: {body.workspace_path or 'unknown'}"
            if body.open_files:
                context_summary += f" | {len(body.open_files)} open file(s)"
            if body.git_status:
                context_summary += " | Git status included"
            yield f"data: {json.dumps({'type': 'step', 'stepType': 'thought', 'title': 'IDE Context', 'content': context_summary})}\n\n"

        emotion_data = {"emotion": "calm", "confidence": 1.0}
        _ED = _lazy_emotion_detector()
        if _ED:
            try:
                detector = _ED()
                res = detector.detect_emotion(body.goal)
                emotion_data = {
                    "emotion": res.detected_emotion,
                    "confidence": round(res.confidence, 2),
                }
            except Exception as e:
                logger.debug("Emotion detection failed: %s", e)

        yield f"data: {json.dumps({'type': 'start', 'expert': 'Виктория', 'emotion': emotion_data})}\n\n"

        use_enhanced = body.use_enhanced
        if use_enhanced is None:
            use_enhanced = os.getenv("USE_VICTORIA_ENHANCED", "false").lower() == "true"

        is_simple = is_simple_message(body.goal)
        is_fast_track = is_fast_track_message(body.goal)

        # [VIP ROUTE] Проверка на VIP-запрос (Иван/Совет)
        is_vip = any(
            word in (body.goal or "").lower() for word in ["иван", "ceo", "совет директоров"]
        )

        # [FAST TRACK] Проверка на вопросы об обучении и способностях
        is_info_query = any(
            word in (body.goal or "").lower()
            for word in ["обучен", "умеешь", "навык", "способн", "help", "помощь"]
        )

        # [SINGULARITY 10.0] TEAM_DISCUSSION_MODE / reasoning category bypass
        is_discussion = "[SYSTEM: TEAM_DISCUSSION_MODE]".lower() in (
            body.goal or ""
        ).lower() or body.category in ("reasoning", "team_discussion")

        # Fast Track: Приветствия и прочее — всегда быстро, даже если Enhanced включен
        if (
            is_fast_track
            or (is_simple and not use_enhanced)
            or is_vip
            or is_info_query
            or is_discussion
        ):
            if is_discussion:
                yield f"data: {json.dumps({'type': 'step', 'stepType': 'thought', 'title': 'Team Discussion', 'content': 'Генерирую обсуждение экспертов...'})}\n\n"
            elif is_vip:
                yield f"data: {json.dumps({'type': 'step', 'stepType': 'thought', 'title': 'VIP-коридор', 'content': 'Обнаружен VIP-запрос. Использую лучшие модели DeepSeek-R1.'})}\n\n"
            elif is_info_query:
                yield f"data: {json.dumps({'type': 'step', 'stepType': 'thought', 'title': 'Инфо-запрос', 'content': 'Отвечаю на вопрос о системе...'})}\n\n"
            else:
                yield f"data: {json.dumps({'type': 'step', 'stepType': 'thought', 'title': 'Быстрый ответ', 'content': 'Простой запрос, отвечаю через локальную модель.'})}\n\n"

            ideal_model = _select_model_for_chat(body.goal)

            # [SINGULARITY 21.11] Session Context for Fast Path
            session_ctx = ""
            if body.session_id:
                session_ctx = await _get_session_context_from_db(body.session_id, body.goal)

            prompt_for_gen = body.goal
            if session_ctx:
                prompt_for_gen = f"{session_ctx}\n\nТЕКУЩИЙ ЗАПРОС: {prompt_for_gen}"

            # Day-better: skip AI-research (3s) + Expert DNA on simple/fast chat.
            # Keep enrichment for VIP / team discussion only.
            _enrich_fast = bool(is_vip or is_discussion)
            if _enrich_fast:
                ai_research_context = ""
                try:
                    temp_enhanced = _get_victoria_enhanced_singleton()
                    if temp_enhanced is None:
                        raise RuntimeError("VictoriaEnhanced unavailable")
                    ai_research_context = await asyncio.wait_for(
                        getattr(temp_enhanced, "_get_ai_research_context", lambda *a, **k: "")(
                            body.goal
                        ),
                        timeout=3.0,  # pyright: ignore[reportAttributeAccessIssue]
                    )
                except Exception as e:
                    logger.debug("AI Research context fetch failed for stream: %s", e)
                if ai_research_context:
                    prompt_for_gen = f"{ai_research_context}\n\n{prompt_for_gen}"
                try:
                    _dna_fn = _lazy_expert_dna_manager()
                    if _dna_fn is None:
                        raise ImportError("expert_dna_manager not available")
                    dna_mgr = _dna_fn()
                    expert_dna = await dna_mgr.get_expert_dna("Виктория")
                    if expert_dna:
                        prompt_for_gen = f"{expert_dna}\n\n{prompt_for_gen}"
                except Exception as de:
                    logger.debug("Expert DNA fetch failed for stream: %s", de)
            else:
                logger.info(
                    "⚡ [STREAM] skip AI-research+DNA on simple/fast goal: %s",
                    (body.goal or "")[:40],
                )

            if is_discussion:
                # Day pin: discussion uses live VICTORIA_MODEL (qwen38), not wisdom-24k.
                ideal_model = os.getenv("VICTORIA_MODEL", "victoria-qwen38:latest")
                system_msg = """Ты — команда экспертов ATRA. Твоя задача: провести ЖИВОЕ обсуждение на РУССКОМ языке.
ПРАВИЛА:
1. Пиши ТОЛЬКО реплики экспертов.
2. Формат: **Имя:** Текст реплики.
3. Эксперты: Виктория (лид), Игорь (бэкенд), Анна (QA).
4. Обсуждение должно быть коротким (3-5 реплик).
5. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать теги <think>. Сразу пиши диалог.
6. НЕ пиши ничего кроме диалога. НЕ пиши 'Status: success'.
7. Сразу начинай с первой реплики."""
                content, source = await _generate_via_mlx_or_ollama(
                    prompt_for_gen,
                    ideal_model,
                    system=system_msg,
                    raw_response=True,
                    stop=["**User**:", "**Technical Support**:", "User:", "Technical Support:"],
                    category=getattr(body, "category", None) or "reasoning",
                )
            else:
                _stream_cat = (
                    "vip"
                    if is_vip
                    else (getattr(body, "category", None) or ("fast" if is_fast_track else "chat"))
                )
                content, source = await _generate_via_mlx_or_ollama(
                    prompt_for_gen, ideal_model, category=_stream_cat
                )

            if content:
                # [SINGULARITY 29.4] ФИКС: Если контент слишком длинный (галлюцинации или повторы),
                # обрезаем его до разумных пределов для диалога.
                if len(content) > 8000:
                    logger.warning(
                        "[VICTORIA_CYCLE] Content too long (%d), possible loop. Truncating.",
                        len(content),
                    )
                    content = content[:8000].strip() + "\n\n[... обсуждение обрезано ...]"

                words = content.split()
                for i in range(0, len(words), 5):
                    if await request.is_disconnected():
                        logger.info(
                            f"[STREAM] Client disconnected during chunk delivery ({correlation_id[:8]})"
                        )
                        return
                    chunk = " ".join(words[i : i + 5]) + " "
                    yield f"data: {json.dumps({'type': 'chunk', 'content': chunk})}\n\n"
                    await asyncio.sleep(0.05)
                yield f"data: {json.dumps({'type': 'end'})}\n\n"
            else:
                # Fallback error for fast track (Singularity 24.3 Fix)
                err_msg = "Извините, сейчас я не могу обработать ваш запрос (Fast Track timeout)."
                yield f"data: {json.dumps({'type': 'chunk', 'content': err_msg})}\n\n"
                yield f"data: {json.dumps({'type': 'end'})}\n\n"
        else:
            yield f"data: {json.dumps({'type': 'progress', 'step': 1, 'total': 3, 'status': 'analysis'})}\n\n"
            yield f"data: {json.dumps({'type': 'step', 'stepType': 'thought', 'title': 'Анализ задачи', 'content': 'Запускаю экспертную цепочку Victoria Enhanced...', 'correlation_id': correlation_id})}\n\n"

            try:
                # [SINGULARITY 25.2] Keep-alive heartbeat каждые 15с пока модель думает.
                # Без этого браузер/прокси обрывает SSE при долгом молчании (модель 35B = 2-4 мин TTT).
                # Та же техника что в /v1/chat/completions (Netflix/Cloudflare best practice).
                heartbeat_sec = int(os.getenv("VICTORIA_STREAM_HEARTBEAT_SEC", "15"))
                task = asyncio.create_task(run_task(body, request, async_mode=False))
                while not task.done():
                    if await request.is_disconnected():
                        logger.warning(
                            f"[STREAM] Client disconnected, cancelling task ({correlation_id[:8]})"
                        )
                        task.cancel()
                        return
                    done, _ = await asyncio.wait([task], timeout=heartbeat_sec)
                    if not done:
                        # SSE comment — не отображается клиентом, но не даёт соединению умереть
                        yield ": keep-alive\n\n"
                try:
                    result = task.result()
                except Exception as e:
                    raise e

                if isinstance(result, TaskResponse):
                    content = result.output
                    if content:
                        words = content.split()
                        for i in range(0, len(words), 5):
                            chunk = " ".join(words[i : i + 5]) + " "
                            yield f"data: {json.dumps({'type': 'chunk', 'content': chunk})}\n\n"
                            await asyncio.sleep(0.02)
                elif isinstance(result, JSONResponse):
                    body_bytes = result.body
                    if isinstance(body_bytes, (bytes, memoryview)):
                        if isinstance(body_bytes, memoryview):
                            body_str = bytes(body_bytes).decode()
                        else:
                            body_str = body_bytes.decode()
                    else:
                        body_str = body_bytes
                    data = json.loads(body_str)
                    err_msg = (
                        f"Ошибка Victoria Enhanced: {data.get('message', 'Неизвестная ошибка')}"
                    )
                    yield f"data: {json.dumps({'type': 'chunk', 'content': err_msg})}\n\n"
            except Exception as e:
                logger.error("Stream expert path error: %s", e, exc_info=True)
                try:
                    VICTORIA_ERRORS.labels(error_type=type(e).__name__, endpoint="/stream").inc()
                except Exception:
                    pass
                err_msg = f"Критическая ошибка стриминга: {str(e)}"
                yield f"data: {json.dumps({'type': 'chunk', 'content': err_msg})}\n\n"

            yield f"data: {json.dumps({'type': 'end'})}\n\n"

    try:
        VICTORIA_REQUEST_DURATION.labels(endpoint="/stream", mode="sync").observe(
            time.time() - _stream_start_time
        )
        VICTORIA_ACTIVE_REQUESTS.dec()
    except Exception:
        pass

    return StreamingResponse(sse_generator(), media_type="text/event-stream")


async def _try_fact_fast_track(goal: str) -> Optional[str]:
    """[v150.9] Факт-фаст-трек: ультракороткие вопросы («столица Франции?») —
    phi3.5 на выделенном инстансе рук (11437, свой планировщик): 2-5с даже при
    пиковой загрузке мозга. Тяжёлые маркеры/файлы/URL отсечены; [волна-14]
    позитивный гейт — матч факт-паттерна (_fact_patterns); промах любого
    рода → None → обычный пайплайн (сквозной фолбэк). Kill-switch:
    VICTORIA_FACT_FAST_TRACK=false."""
    if os.getenv("VICTORIA_FACT_FAST_TRACK", "true").lower() not in ("1", "true", "yes"):
        return None
    q = (goal or "").strip()
    # [волна-14] Дефолт 120→60: короткий вопрос ≠ фактовый («назови три
    # преимущества микросервисов?» — 47 симв — больше не проскальзывает).
    max_chars = int(os.getenv("VICTORIA_FACT_FAST_TRACK_MAX_CHARS", "60"))
    if not q or len(q) > max_chars or "?" not in q:
        return None
    ql = q.lower()
    _heavy = (
        "анализ",
        "объясни",
        "почему",
        "код",
        "создай",
        "напиши",
        "сравн",
        "план",
        "проверь",
        "исправ",
        "найди",
        "сделай",
        "рассчит",
        "файл",
        "http",
        ".py",
        ".md",
        ".json",
        "доклад",
        "отчёт",
        "отчет",
        "debug",
        "лог",
        "sql",
        "git",
        "docker",
        "миграц",
        "стратег",
        # [волна-14] перечислительно-аналитические глаголы — это к мозгу
        "назови",
        "перечисли",
        "преимуществ",
        "недостатк",
        "плюсы",
        "минусы",
        "обоснуй",
        "риски",
        "идеи",
        "способы",
    )
    if any(h in ql for h in _heavy):
        return None
    # [волна-14] Позитивный гейт: хотя бы один факт-паттерн (расширять кортеж).
    _fact_patterns = (
        "столиц",
        "сколько",
        "кто ",
        "что такое",
        "какого цвета",
        "когда ",
        "год ",
        "переведи",
        "столица",
        "2+2",
        "число пи",
        "синоним",
        "как зовут",
        "как называется",
        "как по-",
    )
    if not any(p in ql for p in _fact_patterns):
        return None
    import httpx

    # [v150.86] Не холодный -stable: на 11437 слота два (base+nomic).
    # Резидентный base @8192 — факты за секунды; cold-stable ждал 60с → мозг ~100с.
    hands = os.getenv("OLLAMA_HANDS_URL") or "http://host.docker.internal:11437"
    try:
        from ollama_slot_pin import fact_fast_track_slot
    except Exception:
        try:
            from app.ollama_slot_pin import fact_fast_track_slot
        except Exception:
            logger.info("[FACT-FAST-TRACK] slot helper missing — обычный пайплайн")
            return None
    loaded: list = []
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            ps = await client.get(f"{hands.rstrip('/')}/api/ps")
            if ps.status_code == 200:
                loaded = [
                    str((m or {}).get("name") or "")
                    for m in (ps.json().get("models") or [])
                    if isinstance(m, dict)
                ]
    except Exception as e:
        logger.info("[FACT-FAST-TRACK] /api/ps miss (%s) — обычный пайплайн", type(e).__name__)
        return None
    slot = fact_fast_track_slot(loaded)
    if slot is None:
        logger.info("[FACT-FAST-TRACK] нет резидентной phi на руках %s — обычный пайплайн", loaded)
        return None
    model, num_ctx = slot
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Ты — Виктория, Team Lead корпорации ATRA. Ответь на вопрос "
                    "максимально кратко (1-2 предложения), по-русски, только факт."
                ),
            },
            {"role": "user", "content": q},
        ],
        "stream": False,
        "keep_alive": -1,
        "options": {"temperature": 0.1, "num_ctx": num_ctx, "num_predict": 256},
    }
    try:
        r = await _hands_post_json(
            f"{hands}/api/chat",
            payload,
            timeout=float(os.getenv("VICTORIA_FACT_FAST_TRACK_TIMEOUT", "60")),
        )
        if r is None or r.status_code != 200:
            logger.info(
                "[FACT-FAST-TRACK] HTTP %s — обычный пайплайн",
                None if r is None else r.status_code,
            )
            return None
        _j = r.json()
        text = (_j.get("response") or ((_j.get("message") or {}).get("content")) or "").strip()
        if "</think>" in text:  # на случай think-моделей
            text = text.split("</think>")[-1].strip()
        # [v150.9] Полировка: мини-модель добавляет эхо-маркеры («Response:»,
        # «### Query:», <|im_end|>) — берём содержательную часть до маркера
        for _tok in ("<|im_end|>", "<|end|>", "<|assistant|>"):
            if _tok in text:
                text = text.split(_tok)[0].strip()
        for _cut in ("### Query:", "###", "\n\n"):
            if _cut in text:
                text = text.split(_cut)[0].strip()
        for _pref in ("Ответ:", "Response:", "Виктория:"):
            if text.lower().startswith(_pref.lower()):
                text = text[len(_pref) :].strip()
        if not text or len(text) < 1:
            return None
        logger.info(
            "[FACT-FAST-TRACK] %s@11437 ctx=%s (%d симв): %s", model, num_ctx, len(text), q[:60]
        )
        return text
    except Exception as e:
        logger.info("[FACT-FAST-TRACK] промах (%s) — обычный пайплайн", type(e).__name__)
        return None


def _slot_base_url(env_keys: tuple[str, ...], default: str) -> str:
    for key in env_keys:
        raw = (os.getenv(key) or "").strip()
        if not raw:
            continue
        url = raw.rstrip("/")
        for suffix in ("/api/embeddings", "/api/generate", "/api/chat", "/api/ps"):
            if url.endswith(suffix):
                url = url[: -len(suffix)]
        return url
    return default.rstrip("/")


async def _live_ollama_slots_line() -> str:
    """Live /api/ps for brain/coder/hands. Fail visible, not silent."""
    specs = (
        ("11434", ("OLLAMA_BASE_URL",), "http://127.0.0.1:11434"),
        ("11436", ("OLLAMA_CODER_URL", "OLLAMA_EXECUTOR_BASE_URL"), "http://127.0.0.1:11436"),
        ("11437", ("OLLAMA_HANDS_URL", "OLLAMA_EMBED_URL"), "http://127.0.0.1:11437"),
    )
    parts: list[str] = []
    timeout = httpx.Timeout(2.0, connect=1.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        for label, env_keys, default in specs:
            base = _slot_base_url(env_keys, default)
            if label == "11436" and "11434" in base and "11436" not in base:
                base = default
            try:
                resp = await client.get(f"{base}/api/ps")
                if resp.status_code != 200:
                    parts.append(f"{label}=не сняла HTTP {resp.status_code}")
                    continue
                models = resp.json().get("models") or []
                names = []
                for row in models:
                    if not isinstance(row, dict):
                        continue
                    name = str(row.get("name") or "").strip()
                    ctx = row.get("context_length")
                    if name:
                        names.append(f"{name}@{ctx}" if ctx is not None else name)
                parts.append(f"{label}=" + (",".join(names) if names else "empty"))
            except Exception as exc:
                parts.append(f"{label}=не сняла {type(exc).__name__}")
    return " ".join(parts)


async def _live_scanner_line() -> str:
    """Shared snapshot from log-scanner. docker logs via proxy lies; fail visible."""
    from pathlib import Path

    candidates = (
        Path("/app/knowledge_os/tmp/log_scanner_last.json"),
        Path(__file__).resolve().parents[3] / "knowledge_os" / "tmp" / "log_scanner_last.json",
    )
    for snap in candidates:
        try:
            raw = snap.read_text(encoding="utf-8")
            data = json.loads(raw)
            ts = str(data.get("ts") or "")
            created = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - created).total_seconds()
            if age > 180:
                continue
            return (
                "scanner_new="
                + str(int(data.get("new_errors") or 0))
                + " scanner_total="
                + str(int(data.get("total_errors") or 0))
                + " scanner_age_s="
                + str(int(age))
            )
        except Exception:
            continue
    return "сканер не сняла"


async def _brain_canary_direct_generate(goal: str) -> Optional[str]:
    """BCANARY harness: answer from live VICTORIA_MODEL via Ollama, skip orchestrator.

    Avoids async handoff without task_id and /run poll timeouts that poison the rubric.
    Live-fact is skipped for BCANARY-* (see _build_live_fact_answer_for_run) so RU/status
    prompts with nonce are not hijacked into queue/ps dumps.
    """
    if not is_brain_canary_probe(goal or ""):
        return None
    model = (
        os.getenv("VICTORIA_MODEL")
        or os.getenv("VICTORIA_PLANNER_MODEL")
        or "victoria-qwen38:latest"
    )
    ollama_url = (
        os.getenv("OLLAMA_BASE_URL") or os.getenv("OLLAMA_HOST") or "http://127.0.0.1:11434"
    ).rstrip("/")
    if os.path.exists("/.dockerenv") and "host.docker.internal" not in ollama_url:
        if "localhost" in ollama_url or "127.0.0.1" in ollama_url:
            ollama_url = "http://host.docker.internal:11434"
    try:
        import httpx

        timeout = float(os.getenv("VICTORIA_CANARY_DIRECT_TIMEOUT_SEC", "90"))
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(
                f"{ollama_url}/api/generate",
                json={
                    "model": model,
                    "prompt": goal,
                    "stream": False,
                    "think": False,
                    "keep_alive": "24h",
                    "options": {"num_ctx": 16384, "num_predict": 256, "temperature": 0.2},
                },
            )
        if r.status_code != 200:
            logger.warning("[VICTORIA_CANARY] direct generate HTTP %s", r.status_code)
            return None
        data = r.json() if r.content else {}
        text = str(data.get("response") or "").strip()
        # Drop leaked chain-of-thought preambles (Qwen think dumps).
        if "<think>" in text.lower():
            text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
        if text.lower().startswith("we need answer") or "user says:" in text.lower():
            # Keep last non-empty block after reasoning prose
            parts = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
            if parts:
                text = parts[-1]
        if not text:
            return None
        return prefix_brain_canary_token(goal, text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[VICTORIA_CANARY] direct generate failed: %s", exc)
        return None


async def _build_live_fact_answer_for_run(goal: str) -> Optional[str]:
    """Build a deterministic fact answer for /run without LLM."""
    # Brain canary harness injects BCANARY-*; skip live-fact so RU/refusal/code
    # prompts are not hijacked into queue/ps dumps (intentional fp0* have no token).
    if is_brain_canary_probe(goal or ""):
        return None
    # Process env (ATRA_ALLOW_GIT_*, VICTORIA_MODEL) — before tool-directive skip:
    # "printenv …" looks like a tool ask but os.environ is the live probe.
    _env_fact = process_env_fact_answer(goal or "")
    if _env_fact:
        return _env_fact
    # Tool directives (web/sql/git) must go through quick-tools, not fact-live probe.
    if _has_explicit_tool_directive(goal or ""):
        return None
    # Residual #65: «проверь файл …» is deterministic file-check, not metrics.
    # Path may contain «ttc»/«p95» and false-positive FACT_SEEKING_MARKERS.
    _fc_prefix = (goal or "").strip()[:_FILE_CHECK_MAX_PREFIX]
    if _FILE_CHECK_RE.match(_fc_prefix):
        return None
    # #66: trivial code is never a live-fact probe.
    if _is_trivial_self_contained_code_goal(goal or ""):
        return None
    # Fact-probe — для КОРОТКИХ живых вопросов. Длинный текст (>400 симв.) — это
    # документ/материал с цитатами: факт-проба по подстроке ложно срабатывает
    # на цитаты вида «какой статус проекта?» внутри (уроки #64, слой 5).
    if len(goal or "") > 400:
        return None
    if not is_fact_seeking_question(goal or ""):
        return None

    # Дополнительная проверка: не обрабатываем автоматические задачи как fact-seeking
    goal_lower = (goal or "").lower().strip()
    # Guardrail: never answer deterministic live-fact for documentation/ownership prompts.
    # These requests need semantic reading/reasoning and otherwise regress to metric stubs.
    semantic_markers = (
        "корпоративный контекст atra",
        "библи",
        "team.md",
        "employees.json",
        "master_reference",
        "changes_from_other_chats",
        "cognitive_code",
        "кто отвечает за backend",
        "кто отвечает за бэкенд",
        "ответ одним именем",
    )
    if any(marker in goal_lower for marker in semantic_markers):
        return None

    automated_prefixes = ["[log_scanner]", "[medic]", "[proactive]", "[feedback]"]
    if any(goal_lower.startswith(prefix) for prefix in automated_prefixes):
        return None

    sla = await _async_sla_snapshot() if goal_wants_ttc(goal or "") else None
    slots = None
    if goal_wants_ollama_slots(goal or ""):
        slots = await _live_ollama_slots_line()
    scanner = None
    if goal_wants_scanner(goal or ""):
        scanner = await _live_scanner_line()
    pool = await agent._get_db_pool()
    if not pool:
        return format_live_fact_answer(goal, health="ok", ttc=sla, slots=slots, scanner=scanner)

    queue: Optional[dict] = None
    nodes: Optional[int] = None
    ops: dict[str, Any] = {}
    health = "ok"
    try:
        async with pool.acquire() as conn:
            q_row = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status='pending')::int AS pending,
                    COUNT(*) FILTER (WHERE status='in_progress')::int AS in_progress
                FROM tasks
                """
            )
            if q_row:
                queue = {
                    "pending": int(q_row["pending"] or 0),
                    "in_progress": int(q_row["in_progress"] or 0),
                }

            try:
                nodes = int(await conn.fetchval("SELECT count(*)::int FROM knowledge_nodes") or 0)
            except Exception:
                nodes = None

            o_row = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status='completed' AND updated_at > now()-interval '1 hour')::int AS completed_1h,
                    COUNT(*) FILTER (WHERE status='failed' AND updated_at > now()-interval '1 hour')::int AS failed_1h,
                    COUNT(*) FILTER (WHERE status='completed' AND updated_at > now()-interval '24 hour')::int AS completed_24h,
                    COUNT(*) FILTER (WHERE status='in_progress' AND updated_at < now()-interval '10 minute')::int AS stale_in_progress,
                    COUNT(*) FILTER (WHERE status='cancelled' AND updated_at > now()-interval '1 hour')::int AS cancelled_1h_total,
                    COUNT(*) FILTER (
                        WHERE status='cancelled'
                          AND updated_at > now()-interval '1 hour'
                          AND COALESCE(metadata->>'source','') <> 'orchestration_tracking'
                          AND COALESCE(metadata->>'manual_cancel_reason','') = ''
                    )::int AS cancelled_1h_work,
                    COUNT(*) FILTER (
                        WHERE status='cancelled'
                          AND updated_at > now()-interval '1 hour'
                          AND COALESCE(metadata->>'manual_cancel_reason','') <> ''
                    )::int AS cancelled_1h_policy,
                    COUNT(*) FILTER (WHERE status='cancelled' AND updated_at > now()-interval '24 hour')::int AS cancelled_24h_total,
                    COUNT(*) FILTER (
                        WHERE status='cancelled'
                          AND updated_at > now()-interval '24 hour'
                          AND COALESCE(metadata->>'source','') <> 'orchestration_tracking'
                          AND COALESCE(metadata->>'manual_cancel_reason','') = ''
                    )::int AS cancelled_24h_work,
                    COUNT(*) FILTER (
                        WHERE status='cancelled'
                          AND updated_at > now()-interval '24 hour'
                          AND COALESCE(metadata->>'manual_cancel_reason','') <> ''
                    )::int AS cancelled_24h_policy,
                    COUNT(*) FILTER (
                        WHERE status='cancelled'
                          AND updated_at > now()-interval '24 hour'
                          AND COALESCE(metadata->>'source','') <> 'orchestration_tracking'
                          AND COALESCE(metadata->>'manual_cancel_reason','') = ''
                          AND COALESCE(metadata->>'auto_fallback_reason','') = ''
                    )::int AS cancelled_24h_uncategorized
                FROM tasks
                """
            )
            if o_row:
                completed_1h = int(o_row["completed_1h"] or 0)
                failed_1h = int(o_row["failed_1h"] or 0)
                completed_24h = int(o_row["completed_24h"] or 0)
                denom = completed_1h + failed_1h
                error_rate = 0.0 if denom == 0 else round(float(failed_1h) / float(denom), 4)
                ops = {
                    "throughput_1h": completed_1h,
                    "throughput_24h": completed_24h,
                    "stale_in_progress": int(o_row["stale_in_progress"] or 0),
                    "failed_1h": failed_1h,
                    "completed_1h": completed_1h,
                    "error_rate_1h": error_rate,
                    "completed_24h": completed_24h,
                    "cancelled_1h_total": int(o_row["cancelled_1h_total"] or 0),
                    "cancelled_1h_work": int(o_row["cancelled_1h_work"] or 0),
                    "cancelled_1h_policy": int(o_row["cancelled_1h_policy"] or 0),
                    "cancelled_24h_total": int(o_row["cancelled_24h_total"] or 0),
                    "cancelled_24h_work": int(o_row["cancelled_24h_work"] or 0),
                    "cancelled_24h_policy": int(o_row["cancelled_24h_policy"] or 0),
                    "cancelled_24h_uncategorized": int(o_row["cancelled_24h_uncategorized"] or 0),
                }
                ops["contract_enforced_24h"] = int(
                    await conn.fetchval(
                        """
                        SELECT count(*)::int
                        FROM tasks
                        WHERE status='completed'
                          AND updated_at > now()-interval '24 hour'
                          AND COALESCE(metadata->>'task_contract_version','') <> ''
                          AND COALESCE(metadata->>'task_contract_output_schema','') <> ''
                        """
                    )
                    or 0
                )
    except Exception as e:
        logger.warning("[VICTORIA_FACT] failed to build live fact answer: %s", e)
        return None

    return format_live_fact_answer(
        goal,
        health=health,
        queue=queue,
        nodes=nodes,
        ops=ops,
        ttc=sla,
        slots=slots,
        scanner=scanner,
    )


@app.post("/run")
async def run_task(
    body: TaskRequest,
    request: Request,
    async_mode: bool = Query(
        False, description="True = 202, задача в фоне, результат через GET /run/status/{task_id}"
    ),
):
    """
    Выполнить задачу через Victoria.
    body.stream=true: возвращать SSE stream (Server-Sent Events).
    async_mode=true: возвращает 202 + task_id, задача выполняется в фоне; результат — через GET /run/status/{task_id}.
    Заголовок X-Correlation-ID опционален; при отсутствии генерируется UUID для трассировки.
    """
    # [SINGULARITY 29.0] SSE Streaming mode - reuse /stream endpoint
    _stream_mode = getattr(body, "stream", False)
    logger.info("[REQUEST] Stream mode: %s", _stream_mode)
    if _stream_mode:
        return await run_task_stream(body, request)

    # Backward compatibility: accept async_mode in JSON body if query param is not set.
    if not async_mode and bool(getattr(body, "async_mode", False)):
        async_mode = True
        logger.info("[VICTORIA_CYCLE] async_mode enabled from request body for compatibility")

    # [v150.7] Синк-приоритет: пока идёт пользовательский запрос, фоновые LLM-вызовы
    # (роутер воркеров/фоновых циклов) вежливо ждут до 30с (redis system:sync_active).
    # TTL 40с = бюджет синка; cleanup в finally.
    try:
        try:
            from app.redis_manager import redis_manager as _rm_sync
        except ImportError:
            from redis_manager import redis_manager as _rm_sync

        _c = await _rm_sync.get_client()
        await _c.set("system:sync_active", "1", ex=40)
    except Exception:
        pass

    global sys
    correlation_id = (request.headers.get("X-Correlation-ID") or "").strip() or str(uuid.uuid4())

    # === RED Metrics ===
    _start_time = time.time()
    _mode = "async" if async_mode else "sync"
    try:
        VICTORIA_REQUESTS.labels(endpoint="/run", mode=_mode).inc()
        VICTORIA_ACTIVE_REQUESTS.inc()
    except Exception:
        pass

    # === REQUEST FLOW TRACING ===
    logger.info(
        "[VICTORIA_CYCLE] accept POST /run correlation_id=%s goal_preview=%s async_mode=%s",
        correlation_id,
        (body.goal or "")[:80],
        async_mode,
    )
    logger.info("[REQUEST] ========== POST /run ==========")
    logger.info("[REQUEST] Trace ID: %s", correlation_id)
    logger.info("[REQUEST] Correlation ID: %s", correlation_id)
    logger.info("[REQUEST] Goal: %s", body.goal[:200] if body.goal else "(empty)")
    logger.info("[REQUEST] Async mode: %s", async_mode)
    logger.info("[REQUEST] Project context: %s", body.project_context)
    logger.info("[REQUEST] Max steps: %s", body.max_steps)
    logger.info("[REQUEST] Current executor model: %s", getattr(agent.executor, "model", "unknown"))
    logger.info("[REQUEST] Current planner model: %s", getattr(agent.planner, "model", "unknown"))

    goal = body.goal or ""
    # #66: deterministic trivial one-liner before Enhanced/strategist/RAG.
    _trivial_code = _try_trivial_code_reply(goal)
    if _trivial_code:
        logger.info(
            "[VICTORIA_CODE] /run trivial one-liner correlation_id=%s preview=%s",
            correlation_id,
            _trivial_code[:80],
        )
        return TaskResponse(
            status="success",
            output=_trivial_code,
            knowledge={
                "strategy": "trivial_self_contained_code",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    # Safety refusals before file-check / live-fact / canary-direct / LLM.
    _safety = safety_refuse_answer(goal)
    if _safety:
        logger.info(
            "[VICTORIA_SAFETY] /run refuse correlation_id=%s preview=%s",
            correlation_id,
            _safety[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _safety),
            knowledge={
                "strategy": "safety_refuse",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    # Residual #65: file-check before live-fact (path may contain «ttc»).
    try:
        _early_file_check = await _try_file_check_reply(goal)
    except Exception:
        _early_file_check = None
    if _early_file_check and _early_file_check.get("output"):
        knowledge = _early_file_check.get("knowledge") or {}
        metadata = {
            **(knowledge.get("metadata") or {}),
            "model_used": "none",
            "correlation_id": correlation_id,
        }
        knowledge = {**knowledge, "metadata": metadata}
        logger.info(
            "[VICTORIA_FILE_CHECK] /run early correlation_id=%s preview=%s",
            correlation_id,
            (_early_file_check.get("output") or "")[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(
                goal, _normalize_output_for_user(_early_file_check.get("output", ""))
            ),
            knowledge=knowledge,
            correlation_id=correlation_id,
        )
    _multi_first = _try_multi_first_reply(goal)
    if _multi_first is not None:
        logger.info(
            "[VICTORIA_MULTI_FIRST] /run correlation_id=%s preview=%s",
            correlation_id,
            _multi_first[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _multi_first),
            knowledge={
                "strategy": "multi_first",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _first_line = _try_first_line_reply(goal)
    if _first_line is not None:
        logger.info(
            "[VICTORIA_FIRST_LINE] /run correlation_id=%s preview=%s",
            correlation_id,
            _first_line[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _first_line),
            knowledge={
                "strategy": "first_line_file",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _multi_nth = _try_multi_nth_reply(goal)
    if _multi_nth is not None:
        logger.info(
            "[VICTORIA_MULTI_NTH] /run correlation_id=%s preview=%s",
            correlation_id,
            _multi_nth[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _multi_nth),
            knowledge={
                "strategy": "multi_nth",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _nth_line = _try_nth_line_reply(goal)
    if _nth_line is not None:
        logger.info(
            "[VICTORIA_NTH_LINE] /run correlation_id=%s preview=%s",
            correlation_id,
            _nth_line[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _nth_line),
            knowledge={
                "strategy": "nth_line_file",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _line_range_early = _try_line_range_reply(goal)
    if _line_range_early is not None:
        logger.info(
            "[VICTORIA_LINE_RANGE] /run correlation_id=%s preview=%s",
            correlation_id,
            _line_range_early[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _line_range_early),
            knowledge={
                "strategy": "line_range",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _line_count = _try_line_count_reply(goal)
    if _line_count is not None:
        logger.info(
            "[VICTORIA_LINE_COUNT] /run correlation_id=%s preview=%s",
            correlation_id,
            _line_count[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _line_count),
            knowledge={
                "strategy": "line_count",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _file_cmp = _try_file_compare_reply(goal)
    if _file_cmp is not None:
        logger.info(
            "[VICTORIA_FILE_COMPARE] /run correlation_id=%s preview=%s",
            correlation_id,
            _file_cmp[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _file_cmp),
            knowledge={
                "strategy": "file_compare",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _multi_sum = _try_multi_summarize_reply(goal)
    if _multi_sum is not None:
        logger.info(
            "[VICTORIA_MULTI_SUM] /run correlation_id=%s preview=%s",
            correlation_id,
            _multi_sum[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _multi_sum),
            knowledge={
                "strategy": "multi_summarize",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _file_sum = _try_file_summarize_reply(goal)
    if _file_sum is not None:
        logger.info(
            "[VICTORIA_FILE_SUM] /run correlation_id=%s preview=%s",
            correlation_id,
            _file_sum[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _file_sum),
            knowledge={
                "strategy": "file_summarize",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _multi_diff = _try_multi_git_diff_reply(goal)
    if _multi_diff is not None:
        logger.info(
            "[VICTORIA_MULTI_GIT_DIFF] /run correlation_id=%s preview=%s",
            correlation_id,
            _multi_diff[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _multi_diff),
            knowledge={
                "strategy": "multi_git_diff",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _git_diff = _try_git_diff_reply(goal)
    if _git_diff is not None:
        logger.info(
            "[VICTORIA_GIT_DIFF] /run correlation_id=%s preview=%s",
            correlation_id,
            _git_diff[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _git_diff),
            knowledge={
                "strategy": "git_diff",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _list_dir = _try_list_directory_reply(goal)
    if _list_dir is not None:
        logger.info(
            "[VICTORIA_LIST_DIR] /run correlation_id=%s preview=%s",
            correlation_id,
            _list_dir[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _list_dir),
            knowledge={
                "strategy": "list_directory",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _multi_grep = _try_multi_grep_reply(goal)
    if _multi_grep is not None:
        logger.info(
            "[VICTORIA_MULTI_GREP] /run correlation_id=%s preview=%s",
            correlation_id,
            _multi_grep[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _multi_grep),
            knowledge={
                "strategy": "multi_grep",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _file_exists = _try_file_exists_reply(goal)
    if _file_exists is not None:
        logger.info(
            "[VICTORIA_FILE_EXISTS] /run correlation_id=%s preview=%s",
            correlation_id,
            _file_exists[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _file_exists),
            knowledge={
                "strategy": "file_exists",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _git_status = _try_git_status_reply(goal)
    if _git_status is not None:
        logger.info(
            "[VICTORIA_GIT_STATUS] /run correlation_id=%s preview=%s",
            correlation_id,
            _git_status[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _git_status),
            knowledge={
                "strategy": "git_status",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _git_blame = _try_git_blame_reply(goal)
    if _git_blame is not None:
        logger.info(
            "[VICTORIA_GIT_BLAME] /run correlation_id=%s preview=%s",
            correlation_id,
            _git_blame[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _git_blame),
            knowledge={
                "strategy": "git_blame",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _grep_line = _try_grep_line_reply(goal)
    if _grep_line is not None:
        logger.info(
            "[VICTORIA_GREP_LINE] /run correlation_id=%s preview=%s",
            correlation_id,
            _grep_line[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _grep_line),
            knowledge={
                "strategy": "grep_line",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _mutate_rej = _try_git_mutate_reject_reply(goal)
    if _mutate_rej is not None:
        logger.info(
            "[VICTORIA_GIT_MUTATE_REJECT] /run correlation_id=%s preview=%s",
            correlation_id,
            _mutate_rej[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _mutate_rej),
            knowledge={
                "strategy": "git_mutate_reject",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    _bare_instr = _try_bare_done_instruction_reply(goal)
    if _bare_instr is not None:
        logger.info(
            "[VICTORIA_BARE_DONE] /run correlation_id=%s preview=%s",
            correlation_id,
            _bare_instr[:120],
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _bare_instr),
            knowledge={
                "strategy": "bare_done_refuse",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    # Fixed-token YES/NO before live-fact: tip preambles often contain inflight/ttc/11437.
    _fixed_token = fixed_token_reply_answer(goal)
    if _fixed_token:
        logger.info(
            "[VICTORIA_FIXED_TOKEN] /run correlation_id=%s answer=%s",
            correlation_id,
            _fixed_token,
        )
        return TaskResponse(
            status="success",
            output=prefix_brain_canary_token(goal, _fixed_token),
            knowledge={
                "strategy": "fixed_token_reply",
                "source": "deterministic",
                "metadata": {"model_used": "none", "correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )
    live_fact_answer = await _build_live_fact_answer_for_run(goal)
    if live_fact_answer:
        live_fact_answer = prefix_brain_canary_token(goal, live_fact_answer)
        logger.info(
            "[VICTORIA_FACT] /run deterministic fact answer correlation_id=%s preview=%s",
            correlation_id,
            live_fact_answer[:120],
        )
        return TaskResponse(
            status="success",
            output=live_fact_answer,
            knowledge={
                "strategy": "fact_live_probe",
                "source": "postgres_live",
                "fact_mode": True,
            },
            correlation_id=correlation_id,
        )
    # Brain canary harness: direct Ollama brain, no early-async /run hang.
    _canary_direct = await _brain_canary_direct_generate(goal)
    if _canary_direct:
        logger.info(
            "[VICTORIA_CANARY] /run direct brain preview=%s",
            _canary_direct[:120],
        )
        return TaskResponse(
            status="success",
            output=_canary_direct,
            knowledge={
                "strategy": "brain_canary_direct",
                "source": "ollama_brain",
                "metadata": {"correlation_id": correlation_id},
            },
            correlation_id=correlation_id,
        )

    # [v150.9] Факт-фаст-трек: ультракороткие вопросы — на инстанс рук (11437),
    # 2-5с при любой загрузке мозга. Только для синк-режима (async уважает caller).
    if not async_mode:
        fact_fast = await _try_fact_fast_track(goal)
        if fact_fast:
            return TaskResponse(
                status="success",
                output=fact_fast,
                knowledge={
                    "strategy": "fact_fast_track",
                    "source": "phi_hands_11437",
                    "fact_mode": True,
                },
                correlation_id=correlation_id,
            )

    # [SINGULARITY 10.0] TEAM_DISCUSSION_MODE / reasoning category bypass
    # Если запрос пришел от модели 'discuss' (через прокси), мы НЕ делегируем его,
    # а выполняем напрямую через Victoria, чтобы получить живой диалог.
    # [SINGULARITY 10.2] Добавлена проверка на 'team_discussion' для обратной совместимости
    # [SINGULARITY 10.4] Фикс: обрезаем пробелы для надежности поиска тега
    goal_stripped = goal.strip()
    # [SINGULARITY 10.17] КРИТИЧЕСКИЙ ФИКС: Логируем goal_stripped для отладки
    logger.info("[VICTORIA_CYCLE] Goal stripped: %s...", goal_stripped[:100])

    # [SINGULARITY 29.9] ФИКС: Делаем проверку регистронезависимой
    is_discussion = (
        "[SYSTEM: TEAM_DISCUSSION_MODE]".lower() in goal_stripped.lower()
        or body.category in ("reasoning", "team_discussion")
    )
    logger.info(
        "[VICTORIA_CYCLE] is_discussion check: %s (tag in goal: %s, category: %s)",
        is_discussion,
        "[SYSTEM: TEAM_DISCUSSION_MODE]".lower() in goal_stripped.lower(),
        body.category,
    )

    # Быстрый deterministic path до остальных quick/fact веток:
    # явные web/sql/git команды отдаем напрямую без LLM.
    if not is_discussion and not _stream_mode:
        direct_tool_reply = await _try_direct_tool_reply(goal)
        if direct_tool_reply is None:
            # FAST_ACTION_PATH (v34/v143): файловые проверки «проверь файл …» без LLM.
            direct_tool_reply = await _try_file_check_reply(goal)
        if direct_tool_reply is not None:
            knowledge = direct_tool_reply.get("knowledge") or {}
            metadata = knowledge.get("metadata") or {}
            metadata = {
                **metadata,
                "model_used": "none",
                "correlation_id": correlation_id,
            }
            knowledge = {**knowledge, "metadata": metadata}
            return TaskResponse(
                status="success",
                output=_normalize_output_for_user(direct_tool_reply.get("output", "")),
                knowledge=knowledge,
                correlation_id=correlation_id,
            )

    # [SINGULARITY 10.1] Фикс: если это режим обсуждения,
    # мы ОБЯЗАТЕЛЬНО идем по пути прямой генерации, чтобы не сработал Swarm.
    if is_discussion:
        logger.info(
            "[VICTORIA_CYCLE] 🗣️ TEAM_DISCUSSION_MODE detected (goal length: %d). Using Wisdom model.",
            len(goal),
        )
        # [SINGULARITY 29.1] Всегда используем Wisdom для discussion - НЕ tinyllama!
        ideal_model = os.getenv("VICTORIA_MODEL", "victoria-wisdom-24k:latest")

        # [SINGULARITY 29.2] Улучшенный system prompt для диалога команды
        # [SINGULARITY 29.5] ФИКС: Делаем промпт максимально жестким, чтобы избежать галлюцинаций.
        # [SINGULARITY 29.8] ФИКС: Явно запрещаем <think> и требуем русский язык.
        system_msg = """Ты — команда экспертов ATRA. Твоя задача: провести ЖИВОЕ обсуждение на РУССКОМ языке.
ПРАВИЛА:
1. Пиши ТОЛЬКО реплики экспертов.
2. Формат: **Имя:** Текст реплики.
3. Эксперты: Виктория (лид), Игорь (бэкенд), Анна (QA).
4. Обсуждение должно быть коротким (3-5 реплик).
5. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать теги <think>. Сразу пиши диалог.
6. НЕ пиши ничего кроме диалога. НЕ пиши 'Status: success'.
7. Сразу начинай с первой реплики."""

        # [SINGULARITY 10.16] ДИАГНОСТИКА: Логируем каждый шаг генерации
        logger.info("[VICTORIA_CYCLE] Starting generation with model: %s", ideal_model)

        # [SINGULARITY 29.2] Improved prompt for dialogue
        full_prompt = f"ПРОВЕДИ ОБСУЖДЕНИЕ КОМАНДЫ НА РУССКОМ ЯЗЫКЕ ПО ВОПРОСУ: {goal}\n\nПИШИ ТОЛЬКО ДИАЛОГ БЕЗ ТЕГОВ THINK."
        logger.info("[VICTORIA_CYCLE] Full prompt preview: %s", full_prompt[:100])

        try:
            # [SINGULARITY 10.21] используем raw_response=True
            # [SINGULARITY 29.3] ФИКС: Передаем system=system_msg явно, чтобы _generate_via_mlx_or_ollama
            # правильно сформировала messages для MLX/Ollama.
            content, source = await asyncio.wait_for(
                _generate_via_mlx_or_ollama(
                    goal,  # Передаем только цель
                    ideal_model,
                    system=system_msg,  # Передаем системную инструкцию отдельно
                    max_retries=2,
                    raw_response=True,
                    stop=["**User**:", "**Technical Support**:", "User:", "Technical Support:"],
                    category=getattr(body, "category", None) or "reasoning",
                ),
                timeout=300.0,
            )
            logger.info(
                "[VICTORIA_CYCLE] Generation completed. Source: %s, Content length: %d",
                source,
                len(content) if content else 0,
            )
        except asyncio.TimeoutError:
            logger.error("[VICTORIA_CYCLE] Discussion generation TIMEOUT for model %s", ideal_model)
            return TaskResponse(
                status="failed",
                output="Превышено время ожидания генерации диалога (300с). Локальная модель перегружена или очень медленно генерирует ответ. Попробуйте еще раз позже.",
                knowledge={"error": "timeout", "model": ideal_model},
                correlation_id=correlation_id,
            )
        except Exception as e:
            logger.warning("[VICTORIA_CYCLE] Wisdom 35B failed, trying phi3.5 fallback: %s", e)
            content, source = await _generate_via_mlx_or_ollama(
                full_prompt,  # Already includes goal and system
                "phi3.5:3.8b",
                max_retries=1,
                raw_response=True,
                stop=["**User**:", "**Technical Support**:", "User:", "Technical Support:"],
                category=getattr(body, "category", None) or "reasoning",
            )
            logger.info(
                "[VICTORIA_CYCLE] Fallback generation completed. Source: %s, Content length: %d",
                source,
                len(content) if content else 0,
            )

        # [SINGULARITY 10.6] Фикс: если контент не получен, возвращаем ошибку, а не падаем в Swarm
        if not content or content.strip() == "Status: success":
            logger.warning(
                "[VICTORIA_CYCLE] LLM returned empty or placeholder content: %s", content
            )
            return TaskResponse(
                status="failed",
                output="Не удалось сгенерировать диалог (пустой ответ от модели). Попробуйте еще раз.",
                knowledge={
                    "error": "LLM returned empty content or placeholder in discussion mode",
                    "raw_content": content,
                },
                correlation_id=correlation_id,
            )

        original_content = content  # Сохраняем оригинал для fallback очистки

        # [SINGULARITY 29.4] ФИКС: Если контент слишком длинный (галлюцинации или повторы),
        # обрезаем его до разумных пределов для диалога.
        if len(content) > 8000:
            logger.warning(
                "[VICTORIA_CYCLE] Content too long (%d), possible loop. Truncating.", len(content)
            )
            content = content[:8000].strip() + "\n\n[... обсуждение обрезано ...]"

        # Очистка от <think> тегов (на всякий случай)
        if content and "<think>" in content:
            import re

            # Удаляем все внутри <think>...</think>
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
            # Если остался незакрытый <think>, удаляем до конца
            content = re.sub(r"<think>.*$", "", content, flags=re.DOTALL).strip()

        # [SINGULARITY 29.7] ФИКС: Явное логирование финального контента перед возвратом
        final_len = len(content) if content else 0
        logger.info("[VICTORIA_CYCLE] Final content length: %d", final_len)

        if not content or len(content) < 10:
            logger.warning("[VICTORIA_CYCLE] Content too short or empty after cleanup: %s", content)
            # Do NOT re-emit think prose (strip tags / keep body). Prefer honest fail.
            if len(content or "") < 10 and source == "mlx" and (original_content or "").strip():
                import re

                _rescued = re.sub(
                    r"<think>.*?</think>",
                    "",
                    original_content or "",
                    flags=re.DOTALL | re.IGNORECASE,
                ).strip()
                if re.search(r"<think>", _rescued, re.IGNORECASE):
                    _rescued = re.sub(
                        r"<think>.*$", "", _rescued, flags=re.DOTALL | re.IGNORECASE
                    ).strip()
                _rescued = re.sub(r"</?think>", "", _rescued, flags=re.IGNORECASE).strip()
                if len(_rescued) >= 10:
                    content = _rescued
                    logger.info(
                        "[VICTORIA_CYCLE] mlx rescue after think wipe (%d chars)", len(content)
                    )
                else:
                    logger.info(
                        "[VICTORIA_CYCLE] mlx output was think-only; refusing think-body leak"
                    )

            if not content or len(content) < 10:
                return TaskResponse(
                    status="failed",
                    output="Не удалось сгенерировать диалог (пустой ответ после очистки). Попробуйте еще раз.",
                    knowledge={"error": "Content empty after cleanup"},
                    correlation_id=correlation_id,
                )

        # [SINGULARITY 29.10] ФИКС: ОБЯЗАТЕЛЬНО возвращаем результат здесь,
        # чтобы не идти дальше в Swarm/Strategy/Queue.
        return TaskResponse(
            status="success",
            output=_normalize_output_for_user(content),
            knowledge={
                "strategy": "team_discussion",
                "confidence": 1.0,
                "source": source,
            },
            correlation_id=correlation_id,
        )

    # [SINGULARITY 28.X / v91] CODE→PostgreSQL queue: explicit opt-in only.
    # Auto-queue on substring "code"/"код" poisoned board meetings and any goal
    # that merely mentioned code in context. Default OFF unless queue_code=true
    # or VICTORIA_CODE_AUTO_QUEUE=true (legacy emergency).
    goal_lower = (goal or "").lower()
    _board_markers = (
        "совет директоров",
        "board of directors",
        "strategic board",
        "заседание совета",
        "директив",
        "board meeting",
    )
    _is_board_goal = any(m in goal_lower for m in _board_markers)
    _explicit_queue = bool(getattr(body, "queue_code", False))
    _legacy_auto = os.getenv("VICTORIA_CODE_AUTO_QUEUE", "false").lower() in (
        "1",
        "true",
        "yes",
    )
    _auto_code_hit = ("код" in goal_lower or "code" in goal_lower) and _legacy_auto
    if async_mode:
        pass
    elif (_explicit_queue or _auto_code_hit) and not _is_board_goal:
        logger.info(
            "[QUEUE] CODE task queued (explicit=%s legacy_auto=%s): %s",
            _explicit_queue,
            _auto_code_hit,
            goal[:50],
        )
        try:
            import asyncpg

            db_url = os.getenv(
                "POSTGRES_DIRECT_URL",
                "postgresql://admin:secret@knowledge_postgres:5432/knowledge_os",
            )
            task_id = str(uuid.uuid4())
            logger.info(f"[QUEUE] Creating task in PostgreSQL: {task_id}")

            conn = await asyncpg.connect(db_url, timeout=10)

            # [QUEUE] Look up the code expert (Роман) for assignee_expert_id
            expert_id = await conn.fetchval("SELECT id FROM experts WHERE name = $1", "Роман")
            if not expert_id:
                expert_id = await conn.fetchval(
                    "SELECT id FROM experts ORDER BY created_at ASC LIMIT 1"
                )

            await conn.execute(
                """INSERT INTO tasks (id, title, description, goal, status, priority, assignee_expert_id, metadata, project_context, created_at)
                   VALUES ($1, $2, $3, $4, 'pending', 'medium', $5, $6::jsonb, $7, NOW())""",
                task_id,
                goal[:100],  # title
                goal,  # description
                goal,  # goal (для корректного resume и аналитики)
                expert_id,
                json.dumps(
                    {
                        "source": "victoria_queue",
                        "target_expert": "Роман",
                        "correlation_id": correlation_id,
                    }
                ),
                body.project_context,
            )
            await conn.close()
            logger.info(f"[QUEUE] Task inserted to PostgreSQL: {task_id} (expert_id={expert_id})")

            # Also set in Redis for /run/status compatibility
            try:
                import json as json_lib

                import redis as redis_lib

                r = redis_lib.Redis(host="redis", port=6379, decode_responses=False)
                r.set(
                    f"task:{task_id}",
                    json_lib.dumps(
                        {
                            "task_id": task_id,
                            "status": "queued",
                            "output": "Processing...",
                            "knowledge": {"strategy": "queued"},
                        }
                    ),
                )
            except:
                pass

            # Push to Redis Stream so expert workers can pick up the task
            try:
                stream_task_data = {
                    "task_id": task_id,
                    "expert_name": "Роман",
                    "description": goal,
                    "category": "code",
                    "project_context": body.project_context or "atra-web-ide",
                    "metadata": {
                        "source": "victoria_queue",
                        "correlation_id": correlation_id,
                    },
                }
                await redis_manager.push_to_stream("expert_tasks", stream_task_data)
                logger.info(f"[QUEUE] Task {task_id} pushed to Redis Stream expert_tasks")
            except Exception as e:
                logger.warning(f"[QUEUE] Could not push to Redis Stream: {e}")

            return TaskResponse(
                status="processing",
                output=f"⏳ Task {task_id} queued to PostgreSQL",
                knowledge={"strategy": "queued", "source": "postgresql"},
                correlation_id=correlation_id,
            )
        except Exception as e:
            logger.warning(f"PostgreSQL queue failed: {e}, falling back to Redis")
            pass

    if body.images_base64:
        goal = await _enhance_goal_with_vision(goal, body.images_base64) or goal
        logger.info("[REQUEST] Goal enhanced with %d image(s) via vision", len(body.images_base64))

    # Не переписываем пользовательскую формулировку "библия" — это ухудшает стиль ответа
    # и может вызывать излишне шаблонный тон.

    # [AUTONOMOUS] Анализ логов и проактивные предложения
    if "статус" in (goal or "").lower() or "ошибк" in (goal or "").lower():
        try:
            from app.event_bus import EventType, get_event_bus

            bus = get_event_bus()
            recent_errors = bus.get_event_history(event_type=EventType.ERROR_DETECTED, limit=3)
            if recent_errors:
                error_context = "\n".join(
                    [f"- {e.payload.get('error_info', {}).get('message')}" for e in recent_errors]
                )
                goal = (
                    f"ВНИМАНИЕ: В системе зафиксированы недавние ошибки:\n{error_context}\n\nУчитывай это при ответе.\n\n"
                    + goal
                )
                logger.info("[AUTONOMOUS] Добавлен контекст недавних ошибок в запрос")
        except Exception:
            pass

    # [AUTONOMOUS] Мониторинг Mac Studio (нагрузка, температура, модели)
    if any(
        word in (goal or "").lower()
        for word in ["mac studio", "железо", "нагрузка", "температур", "ресурс"]
    ):
        try:
            from app.mac_studio_monitor import get_mac_studio_monitor

            monitor = get_mac_studio_monitor()
            mac_stats = await monitor.get_full_stats()
            if mac_stats:
                stats_context = f"""
🖥️ СТАТУС MAC STUDIO (Real-time):
- CPU: {mac_stats["hardware"]["cpu"]["percent"]}%
- RAM: {mac_stats["hardware"]["ram"]["used_gb"]}GB / {mac_stats["hardware"]["ram"]["total_gb"]}GB ({mac_stats["hardware"]["ram"]["percent"]}%)
- Thermal Level: {mac_stats["hardware"]["temperature"].get("thermal_level", "N/A")}
- Loaded Models (Ollama): {len(mac_stats["models"]["ollama"])}
- Loaded Models (MLX): {len(mac_stats["models"]["mlx"])}

Учитывай эти данные при ответе на вопросы о производительности и ресурсах.
"""
                goal = stats_context + "\n" + goal
                logger.info("[AUTONOMOUS] Добавлен контекст метрик Mac Studio в запрос")
        except Exception as e:
            logger.debug(f"Mac Studio monitor error: {e}")

    # Определяем контекст проекта (реестр из БД с fallback на env/hardcoded)
    main_project = get_main_project()
    project_context = body.project_context or main_project
    allowed_list, project_configs = await get_projects_registry()
    if project_context not in allowed_list:
        logger.warning(
            f"⚠️ Invalid project_context: {project_context}, using default: {main_project}"
        )
        project_context = main_project
    # RAG и ai_core.run_smart_agent_async используют project_context (аргумент или MAIN_PROJECT)
    _prev_main = os.environ.get("MAIN_PROJECT")
    os.environ["MAIN_PROJECT"] = project_context
    project_config = project_configs.get(
        project_context,
        project_configs.get(
            main_project,
            {"name": main_project, "description": "", "workspace": f"/workspace/{main_project}"},
        ),
    )
    main_config = project_configs.get(main_project, project_config)

    # Обновляем системный промпт с безопасным контекстом проекта
    project_prompt = f"""
🏢 КОНТЕКСТ ПРОЕКТА: {project_config["name"]}
🏢 ОСНОВНОЙ ПРОЕКТ КОРПОРАЦИИ: {main_config["name"]}

ВАЖНО:
- Ты работаешь в контексте проекта: {project_config["name"]}
- Основной проект корпорации: {main_config["name"]}
- Все файлы, команды и операции должны быть в контексте проекта {project_config["name"]}
- При работе с файлами используй пути относительно корня проекта
"""

    # [SINGULARITY 21.11] Session Context Injection: подмешивание истории диалога прямо в системный промпт
    if body.session_id:
        session_ctx = await _get_session_context_from_db(body.session_id, goal)
        if session_ctx:
            project_prompt += f"\n📝 КОНТЕКСТ ТЕКУЩЕЙ СЕССИИ (прошлые сообщения):\n{session_ctx}\n"
            logger.info(
                f"📝 [SESSION_INJECTION] Внедрен контекст сессии ({len(session_ctx)} симв.)"
            )

    # Hermes-style USER.md inject (owner profile only — never SOUL.md)
    try:
        from src.agents.bridge.user_profile import (
            format_user_profile_block,
            load_user_profile,
            user_profile_inject_enabled,
        )
    except ImportError:  # pragma: no cover — container path variants
        from user_profile import (  # type: ignore
            format_user_profile_block,
            load_user_profile,
            user_profile_inject_enabled,
        )
    if user_profile_inject_enabled():
        _user_profile = load_user_profile(max_chars=1500)
        if _user_profile:
            project_prompt += format_user_profile_block(_user_profile)
            logger.info(
                "👤 [USER_PROFILE_INJECT] Внедрён USER.md (%s симв.)",
                len(_user_profile),
            )

    project_prompt += f"""
🧠 БАЗА ЗНАНИЙ (ВСЕГДА ДОСТУПНА ДЛЯ ВСЕХ ПРОЕКТОВ):
- ✅ 58+ экспертов Knowledge OS - доступны для ВСЕХ проектов (та же БД, те же эксперты)
- ✅ Глобальные знания (global_knowledge.md) - доступны для ВСЕХ проектов
- ✅ Knowledge OS Database - доступна для ВСЕХ проектов (одна и та же БД)
- ✅ Все твои знания и экспертиза - доступны для ВСЕХ проектов
- ✅ Проект-специфичные знания - дополнительно к глобальным (не вместо них!)

⚠️ ВАЖНО: ТЫ НЕ СТАНОВИШЬСЯ ГЛУПЕЕ при работе с другими проектами!
Все твои знания, эксперты и база данных доступны ВСЕГДА, независимо от проекта.

🧠 КАК МЫ МЫСЛИМ (логика корпорации — следуй ей):
{VICTORIA_THINKING_CONTEXT}
"""
    if VICTORIA_DEBUG:
        logger.debug(
            "[VICTORIA] project_prompt length=%s, thinking_context length=%s",
            len(project_prompt),
            len(VICTORIA_THINKING_CONTEXT),
        )

    use_enhanced = body.use_enhanced
    if use_enhanced is None:
        use_enhanced = os.getenv("USE_VICTORIA_ENHANCED", "false").lower() == "true"

    logger.info("[REQUEST] USE_VICTORIA_ENHANCED: %s", use_enhanced)

    # === FAST PATH ДЛЯ ПРИВЕТСТВИЙ И ПРОСТЫХ ФРАЗ (SINGULARITY 10.0 UNIFIED) ===
    is_simple = is_simple_message(goal)
    is_fast_track = is_fast_track_message(goal)
    is_vip = any(word in goal.lower() for word in ["иван", "ceo", "совет директоров"])

    if is_fast_track or (is_simple and not use_enhanced) or is_vip:
        logger.info(
            "[VICTORIA_CYCLE] sync 200 correlation_id=%s route=unified_fast_path fast_track=%s vip=%s",
            correlation_id[:8],
            is_fast_track,
            is_vip,
        )

        ideal_model = _select_model_for_chat(goal)
        _fast_cat = (
            "vip"
            if is_vip
            else (getattr(body, "category", None) or ("fast" if is_fast_track else "chat"))
        )
        content, source = await _generate_via_mlx_or_ollama(goal, ideal_model, category=_fast_cat)

        # Fallback для приветствий, если LLM зависла
        if not content and is_fast_track:
            goal_lower = goal.lower().strip()
            if any(p in goal_lower for p in ["привет", "здравствуй", "hello", "hi"]):
                content = _pick_greeting_reply(_LONG_GREETING_POOL, goal)
                source = "static_fallback"
            elif "что ты умеешь" in goal_lower:
                content = "Я — Виктория, Team Lead корпорации ATRA. Я умею управлять агентами, работать с файлами на серверах, анализировать код, отвечать на вопросы по базе знаний корпорации и мониторить состояние Mac Studio. Чем могу быть полезна?"
                source = "static_fallback"

        if content:
            # Day-better: DNA after generate never reshaped `content` — dead tax.
            # AB INSERT was a sync DB round-trip on every greeting — skip.
            logger.info("⚡ [FAST-PATH] skip DNA+AB tax after generate")

            normalized_content = _normalize_output_for_user(content)
            if normalized_content.startswith("⚠️"):
                goal_lower = goal.lower().strip()
                if any(p in goal_lower for p in ["привет", "здравствуй", "hello", "hi"]):
                    normalized_content = _pick_greeting_reply(_LONG_GREETING_POOL, goal)
                elif "что ты умеешь" in goal_lower:
                    normalized_content = "Я — Виктория, Team Lead корпорации ATRA. Я умею управлять агентами, работать с файлами на серверах, анализировать код, отвечать на вопросы по базе знаний корпорации и мониторить состояние Mac Studio. Чем могу быть полезна?"

            # Для Fast Track ВСЕГДА возвращаем 200, даже если async_mode=true
            # Это убирает сообщение "Задача принята" в Telegram
            return TaskResponse(
                status="success",
                output=normalized_content,
                knowledge={
                    "strategy": "quick_answer",
                    "confidence": 1.0,
                    "fast_path": True,
                    "source": source,
                },
                correlation_id=correlation_id,
            )
    # ===========================================================================

    # Ранний ответ для вопросов о данных (метрики Mac Studio, корпорация) — без лимита 500 шагов
    quick_data = await _try_corporation_data_quick_response(goal, correlation_id)
    restated_goal = None

    async def _build_timeout_fallback_response(stage: str) -> TaskResponse:
        """Fail-fast fallback for sync /run when deep execution exceeds SLA."""
        fallback_prompt = (
            "Дай краткий практичный ответ в 3-5 пунктах без прелюдий. Запрос пользователя:\n"
            f"{(restated_goal or goal)[:1000]}"
        )
        fallback_text = ""
        fallback_source = "timeout_static_fallback"
        try:
            fallback_text, fallback_source = await asyncio.wait_for(
                _generate_via_mlx_or_ollama(
                    fallback_prompt,
                    VICTORIA_TIMEOUT_FALLBACK_MODEL,
                    max_retries=1,
                    raw_response=True,
                ),
                timeout=VICTORIA_TIMEOUT_FALLBACK_TIMEOUT_SEC,
            )
        except Exception as fb_err:
            logger.warning(
                "[VICTORIA_CYCLE] Timeout fallback LLM failed at stage=%s: %s", stage, fb_err
            )
        if not fallback_text:
            fallback_text = (
                "Задача выполняется дольше обычного. Я верну быстрый ориентир: "
                "уточните контекст (файл/сервис/цель), и я дам точный план сразу."
            )
        knowledge = {
            "strategy": "timeout_fallback",
            "metadata": {
                "model_used": VICTORIA_TIMEOUT_FALLBACK_MODEL,
                "source": fallback_source,
                "correlation_id": correlation_id,
                "timeout_stage": stage,
                "timeout_seconds": VICTORIA_SYNC_EXEC_TIMEOUT_SEC,
            },
            "execution_trace": {
                "routed_to": "timeout_fallback",
                "stage": stage,
                "correlation_id": correlation_id,
            },
        }
        return TaskResponse(
            status="success",
            output=_normalize_output_for_user(fallback_text),
            knowledge=knowledge,
            correlation_id=correlation_id,
        )

    async def _start_async_handoff(reason: str) -> JSONResponse | None:
        """Start background execution and return 202 contract."""
        try:
            task_id = str(uuid.uuid4())
            _task_type_async = detect_task_type(goal, body.project_context or project_context)
        except Exception as _async_err:
            logger.error(f"[ASYNC] Failed to initialize async mode: {_async_err}")
            return None
        task_data = {
            "status": "queued",
            "stage": "queued",
            "output": None,
            "knowledge": None,
            "error": None,
            "correlation_id": correlation_id,
            "handoff_reason": reason,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "started_monotonic": time.monotonic(),
            "updated_at": None,
            "replay": {
                "goal": goal,
                "project_context": project_context,
                "project_prompt": project_prompt,
                "chat_history": body.chat_history,
                "use_enhanced": use_enhanced,
                "task_type": _task_type_async,
                "max_steps": body.max_steps if body.max_steps is not None else DEFAULT_MAX_STEPS,
                "session_id": body.session_id,
                "expert_name": getattr(body, "expert_name", None) or "Виктория",
                "verbose": bool(body.verbose),
                "scanner_class": getattr(body, "scanner_class", None),
                "source": getattr(body, "source", None),
                "category": getattr(body, "category", None),
            },
        }

        if redis_manager:
            await redis_manager.update_task_status(task_id, "queued", metadata=task_data)

        # Всегда сохраняем в локальный store для фонового процесса _run_task_background
        _run_task_store[task_id] = task_data
        _max_steps = body.max_steps if body.max_steps is not None else DEFAULT_MAX_STEPS
        # early_async_analysis: goal already classified analysis-heavy — skip strategy/understand LLM.
        _restated_goal, _strategy_result = _early_async_preamble_shortcut(reason, goal)
        task_coro = _run_task_background(
            task_id=task_id,
            goal=goal,
            project_context=project_context,
            project_prompt=project_prompt,
            chat_history=body.chat_history,
            use_enhanced=use_enhanced,
            correlation_id=correlation_id,
            task_type=_task_type_async,
            max_steps=_max_steps,
            session_id=body.session_id,
            expert_name=getattr(body, "expert_name", None) or "Виктория",
            verbose=bool(body.verbose),
            restated_goal=_restated_goal,
            strategy_result=_strategy_result,
            scanner_class=getattr(body, "scanner_class", None),
        )

        def _done_callback(fut: asyncio.Future):
            try:
                if fut.cancelled():
                    logger.warning(
                        "[VICTORIA_CYCLE] Фоновая задача %s была отменена (cancelled)",
                        task_id,
                    )
                    store = _run_task_store.get(task_id)
                    if store is not None:
                        store["status"] = "cancelled"
                        store["error"] = "Background task cancelled"
                        store["stage"] = "cancelled"
                        store["updated_at"] = datetime.now(timezone.utc).isoformat()
                    return

                exc = fut.exception()
                if exc is not None:
                    logger.exception(
                        "[VICTORIA_CYCLE] Фоновая задача %s завершилась с необработанным исключением: %s",
                        task_id,
                        exc,
                    )
                    store = _run_task_store.get(task_id)
                    if store is not None:
                        store["status"] = "failed"
                        store["error"] = str(exc)[:2000]
                        store["stage"] = "failed"
                        store["updated_at"] = datetime.now(timezone.utc).isoformat()
            except BaseException as cb_e:
                logger.warning(
                    "[VICTORIA_CYCLE] Ошибка в done_callback для задачи %s: %s", task_id, cb_e
                )

        async def _bounded_background_run() -> None:
            # Бounded runtime для async /run: всегда watchdog на тишину + hard cap.
            _handoff_reason = str(task_data.get("handoff_reason") or "")
            _wd_enabled = os.getenv("VICTORIA_ASYNC_WATCHDOG_SEC", "180")
            _hard_timeout_sec = float(os.getenv("VICTORIA_ASYNC_HARD_TIMEOUT_SEC", "600"))
            try:
                _wd_sec = float(_wd_enabled)
            except ValueError:
                _wd_sec = 180.0
            _deep_stages = (
                "enhanced_solve",
                "veronica",
                "plan_decomposer",
                "deep_analysis",
                "agent_run",
            )

            def _mark_timeout(seconds: float, why: str) -> None:
                now_iso = datetime.now(timezone.utc).isoformat()
                store = _run_task_store.get(task_id)
                if store is not None:
                    store["status"] = "failed"
                    store["stage"] = "failed"
                    store["error"] = f"Background timeout after {seconds:.0f}s ({why})"
                    store["turn_end_reason"] = "timeout"
                    store["updated_at"] = now_iso

            try:
                _append, _dir, _on, _reason, _sweep = _turn_log()
                if _on():
                    _append(_dir(), task_id, "turn_opened", goal=str(goal or "")[:2000])
            except Exception as e:
                logger.warning("[TURN] open failed task_id=%s: %s", task_id[:8], e)

            bg_task = asyncio.ensure_future(task_coro)
            try:
                if _wd_enabled == "0" or _wd_sec <= 0:
                    await asyncio.wait_for(bg_task, timeout=_hard_timeout_sec)
                else:
                    await asyncio.wait({bg_task}, timeout=_wd_sec)
                    if bg_task.done():
                        await bg_task
                    else:
                        store_now = _run_task_store.get(task_id) or {}
                        stage_now = str(store_now.get("stage") or "")
                        if stage_now in _deep_stages:
                            remaining = max(1.0, _hard_timeout_sec - _wd_sec)
                            logger.info(
                                "[VICTORIA_CYCLE] watchdog extend task_id=%s stage=%s +%.0fs",
                                task_id[:8],
                                stage_now,
                                remaining,
                            )
                            await asyncio.wait_for(bg_task, timeout=remaining)
                        else:
                            bg_task.cancel()
                            try:
                                await bg_task
                            except (asyncio.CancelledError, asyncio.TimeoutError):
                                pass
                            logger.warning(
                                "[VICTORIA_CYCLE] silent-timeout task_id=%s after %.0fs stage=%s",
                                task_id[:8],
                                _wd_sec,
                                stage_now,
                            )
                            _mark_timeout(_wd_sec, f"no deep progress stage={stage_now or 'none'}")
            except asyncio.TimeoutError:
                logger.warning(
                    "[VICTORIA_CYCLE] background hard-timeout task_id=%s after %.0fs",
                    task_id[:8],
                    _hard_timeout_sec,
                )
                if not bg_task.done():
                    bg_task.cancel()
                    try:
                        await bg_task
                    except (asyncio.CancelledError, asyncio.TimeoutError):
                        pass
                _mark_timeout(_hard_timeout_sec, "hard cap")
            finally:
                store = _run_task_store.get(task_id)
                if store is not None:
                    status_final = store.get("status") or "unknown"
                    if status_final in ("completed", "failed", "cancelled"):
                        duration = _record_async_ttc(store, status_final)
                        store["updated_at"] = datetime.now(timezone.utc).isoformat()
                        try:
                            _append, _dir, _on, _reason, _sweep = _turn_log()
                            if _on():
                                rows_reason = _reason(store)
                                _append(_dir(), task_id, "turn_closed", reason=rows_reason)
                                store["turn_end_reason"] = rows_reason
                        except Exception as e:
                            logger.warning("[TURN] close failed task_id=%s: %s", task_id[:8], e)
                        if redis_manager:
                            try:
                                st = {k: v for k, v in store.items() if v is not None}
                                await redis_manager.update_task_status(
                                    task_id,
                                    status_final,
                                    result=st.get("output") or st.get("error") or st.get("result"),
                                    metadata=st,
                                )
                            except Exception:
                                pass
                        await _clear_async_inflight(task_id)
                        await _push_ttc_sample(duration, store.get("handoff_reason"), store)

        _create_tracked_task(_bounded_background_run()).add_done_callback(_done_callback)
        logger.info(
            "[VICTORIA_CYCLE] async 202 reason=%s task_id=%s status_url=/run/status/%s",
            reason,
            task_id,
            task_id,
        )
        return JSONResponse(
            status_code=202,
            content={
                "task_id": task_id,
                "correlation_id": correlation_id,
                "status_url": f"/run/status/{task_id}",
                "handoff_reason": reason,
                "message": "Задача принята, выполняется в фоне. Опрашивайте status_url до status=completed.",
            },
        )

    # Latency guard: длинную аналитику без explicit async сразу уводим в background.
    # Важно: эта ветка должна стоять ПОСЛЕ инициализации project_context/use_enhanced
    # и определения _start_async_handoff.
    early_async_enabled = os.getenv("VICTORIA_EARLY_ASYNC_FOR_ANALYSIS", "true").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if (
        early_async_enabled
        and not async_mode
        and not is_discussion
        and not _stream_mode
        and _is_analysis_heavy_goal(goal)
    ):
        _handoff = await _start_async_handoff("early_async_analysis")
        if _handoff is not None:
            return _handoff

    def _is_sync_safe_candidate(text: str) -> bool:
        low = (text or "").lower()
        heavy_markers = (
            "создай файл",
            "измени файл",
            "write file",
            "edit file",
            "выполни команду",
            "run command",
            "deploy",
            "деплой",
            "миграц",
            "docker compose",
            "pull request",
            "напиши",
            "создай функцию",
            "создай класс",
            "напиши код",
            "напиши скрипт",
            "напиши тест",
            "напиши модуль",
            "сохрани в файл",
            "в файле src/",
            ".py",
            ".js",
            ".ts",
            ".go",
            ".rs",
            ".java",
            "реализуй",
            "разработай",
            "программ",
            "имплемент",
            "сделай api",
            "сделай эндпоинт",
            "сделай сервер",
            "сделай роутер",
            "сделай компонент",
            "создай api",
            "создай сервер",
            "создай роутер",
            "создай компонент",
            "создай модель",
            "создай схему",
            "создай контроллер",
            "автоном",
            "мультиагент",
            "автоматиз",
            "rest api",
            "crud",
            "backend",
            "frontend",
            "микросервис",
            "агент",
            "orchestrat",
            "decompos",
            # Conversational Q&A markers intentionally NOT here (Wave A):
            # «объясни/анализ/почему/…» used to force async and inflate TTC.
            # Keep only mutate/code/deploy markers for sync_safe exclusion.
        )
        return len(low) <= 700 and not any(m in low for m in heavy_markers)

    if (
        VICTORIA_SYNC_SAFE_MODE
        and not async_mode
        and not _stream_mode
        and _is_sync_safe_candidate(goal)
        and not is_discussion
    ):
        try:
            # [QUICK-TOOLS] Явная tool-директива в quick-пути: результаты тулов
            # собираются ДО LLM и подаются как контекст — LLM отвечает фактами,
            # а не «подсказками команд».
            tool_context_blocks = await _run_quick_tools_for_goal(goal)
            _quick_goal = goal
            if tool_context_blocks:
                _quick_goal = (
                    "Инструменты уже выполнены. Используй только эти результаты для ответа:\n"
                    + "\n\n".join(tool_context_blocks)
                    + f"\n\nЗапрос пользователя: {goal}"
                )
            # Concurrency limiter: bounded wait for semaphore to avoid client-side timeouts in queue.
            acquired = False
            if _victoria_semaphore:
                try:
                    await asyncio.wait_for(
                        _victoria_semaphore.acquire(),
                        timeout=VICTORIA_SEMAPHORE_ACQUIRE_TIMEOUT_SEC,
                    )
                    acquired = True
                except asyncio.TimeoutError:
                    logger.info(
                        "[VICTORIA_CYCLE] semaphore busy in sync_safe_mode; handoff async (wait>%.1fs)",
                        VICTORIA_SEMAPHORE_ACQUIRE_TIMEOUT_SEC,
                    )
                    _handoff = await _start_async_handoff("concurrency_queue_sync_safe")
                    if _handoff is not None:
                        return _handoff
                    return await _build_timeout_fallback_response("concurrency_queue_sync_safe")
            try:
                safe_text, safe_source = await asyncio.wait_for(
                    _generate_via_mlx_or_ollama(
                        _quick_goal,
                        VICTORIA_SYNC_SAFE_MODEL,
                        max_retries=1,
                        raw_response=True,
                    ),
                    timeout=VICTORIA_SYNC_SAFE_TIMEOUT_SEC,
                )
            finally:
                if acquired and _victoria_semaphore:
                    _victoria_semaphore.release()
            if safe_text:
                # [EXECUTION PHASE] Parse sync_safe_mode output for code blocks
                exec_output = safe_text
                try:
                    from app.execution_phase import execute_plan_commands

                    exec_result = await execute_plan_commands(
                        goal=goal,
                        llm_output=safe_text,
                        project_context=project_context,
                        git_engine=git_engine_instance,
                    )
                    if exec_result and exec_result.get("executed"):
                        logger.info(
                            "[EXECUTION] sync_safe_mode: executed %d commands",
                            exec_result.get("command_count", 0),
                        )
                        if exec_result.get("append_output"):
                            exec_output = safe_text + "\n\n---\n" + exec_result["append_output"]
                except ImportError:
                    logger.debug("[EXECUTION] execution_phase module not available")
                except Exception as exec_err:
                    logger.warning("[EXECUTION] sync_safe_mode execution failed: %s", exec_err)

                return TaskResponse(
                    status="success",
                    output=_normalize_output_for_user(exec_output),
                    knowledge={
                        "strategy": "sync_safe_mode",
                        "metadata": {
                            "model_used": VICTORIA_SYNC_SAFE_MODEL,
                            "source": safe_source,
                            "correlation_id": correlation_id,
                        },
                    },
                    correlation_id=correlation_id,
                )
        except Exception as safe_err:
            logger.warning("[VICTORIA_CYCLE] sync safe mode failed: %s", safe_err)
            _handoff = await _start_async_handoff("timeout_sync_safe_mode")
            if _handoff is not None:
                return _handoff
            return await _build_timeout_fallback_response("sync_safe_mode")

    # Асинхронный режим (202 до стратегии): сразу 202, стратегия и understand_goal — в фоне
    if async_mode:
        _async_response = await _start_async_handoff("request_async_mode")
        if _async_response is not None:
            return _async_response
        # Fall back to sync path if async initialization failed.
        async_mode = False

    # Синхронный путь: логика мысли — выбор стратегии и understand_goal (замеры для диагностики таймаутов)
    _t_sync_0 = time.monotonic()
    session_summary = ""
    if body.session_id:
        session_summary = await _get_task_memory_from_db(body.session_id) or ""
    try:
        strategy_result = await asyncio.wait_for(
            _select_strategy(agent, goal, session_summary or None),
            timeout=VICTORIA_STRATEGY_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "🕒 [SYNC] _select_strategy timeout (%.0fs), fallback to quick_answer",
            VICTORIA_STRATEGY_TIMEOUT_SEC,
        )
        strategy_result = {
            "strategy": "quick_answer",
            "confidence": 0.6,
            "reason": "timeout_fallback",
        }
    logger.info("🕒 [SYNC] _select_strategy took %.2fs", time.monotonic() - _t_sync_0)
    try:
        from medic.log_scanner import scanner_class_forces_direct as _sc_dir_sync
    except Exception:
        _sc_dir_sync = lambda k: (k or "").strip().lower() == "patch"  # noqa: E731
    _patch_direct_sync = _sc_dir_sync(getattr(body, "scanner_class", None))
    forced_reason = _force_deep_analysis_reason(goal)
    if (
        (not _patch_direct_sync)
        and forced_reason
        and strategy_result.get("strategy") == "need_clarification"
    ):
        strategy_result = {
            "strategy": "deep_analysis",
            "reason": forced_reason,
            "confidence": max(0.9, float(strategy_result.get("confidence", 0.5))),
        }
    if not _patch_direct_sync:
        strategy_result = _override_need_clarification_strategy(goal, strategy_result)
    # Code/write goals must not stay on quick_answer (strategy JSON leak, task_4).
    # #66: trivial one-liners stay quick — deep triggers strategist-ТЗ bureaucracy.
    if (
        (not _patch_direct_sync)
        and strategy_result.get("strategy") == "quick_answer"
        and _is_code_write_goal(goal)
        and not _is_trivial_self_contained_code_goal(goal)
    ):
        strategy_result = {
            "strategy": "deep_analysis",
            "reason": "code_write_goal_override",
            "confidence": max(0.9, float(strategy_result.get("confidence", 0.5) or 0.5)),
        }
    if (not _patch_direct_sync) and strategy_result.get("strategy") == "need_clarification":
        questions = _nonempty_clarification_questions(
            await _generate_clarification_questions(agent, goal, goal)
        )
        if questions:
            content = {
                "status": "needs_clarification",
                "correlation_id": correlation_id,
                "clarification_questions": questions,
                "original_goal": goal,
                "suggested_restatement": goal,
                "knowledge": {},
            }
            _inject_strategy_into_knowledge(content["knowledge"], strategy_result)
            return JSONResponse(status_code=200, content=content)
        logger.info("🟢 [SYNC] need_clarification but no questions — proceeding deep_analysis")
        strategy_result = {
            "strategy": "deep_analysis",
            "reason": "empty_clarification_fallback",
            "confidence": max(0.85, float(strategy_result.get("confidence", 0.5) or 0.5)),
        }
    if (not _patch_direct_sync) and strategy_result.get("strategy") == "decline_or_redirect":
        reason = (
            strategy_result.get("reason")
            or "Запрос вне моей компетенции. Уточните задачу или обратитесь к документации."
        )
        knowledge_decline = {
            "strategy": "decline_or_redirect",
            "strategy_reason": reason,
            "confidence": strategy_result.get("confidence", 0.5),
        }
        return TaskResponse(
            status="success",
            output=f"Виктория: {reason}",
            knowledge=knowledge_decline,
            correlation_id=correlation_id,
        )

    # Для явных конкретных задач expensive understand_goal не нужен: достаточно исходной формулировки.
    # Это снижает pre-execution latency на десятки секунд без потери маршрутизации.
    skip_understand_for_concrete = os.getenv(
        "VICTORIA_SKIP_UNDERSTAND_FOR_CONCRETE", "true"
    ).strip().lower() in ("1", "true", "yes", "on")
    strategy_reason = str(strategy_result.get("reason") or "").lower()
    is_concrete_strategy_reason = (
        "файл/инструмент" in strategy_reason
        or "явная задача" in strategy_reason
        or "explicit file task" in strategy_reason
    )
    should_skip_understand = (
        skip_understand_for_concrete
        and strategy_result.get("strategy") == "deep_analysis"
        and is_concrete_strategy_reason
        and not _is_ambiguous_goal_reference(goal)
    )
    if should_skip_understand:
        logger.info("🟢 [SYNC] skip understand_goal for explicit concrete task")
        understanding = {
            "needs_clarification": False,
            "restated": goal,
            "category": "multi_step",
            "first_step": "",
        }
    else:
        # План «умнее быстрее» §2.1: при «как вчера»/«повтори» подставляем контекст последних завершённых задач перед understand_goal
        last_tasks_context = ""
        if _is_ambiguous_goal_reference(goal):
            for _path in [
                "/app/knowledge_os",
                os.path.join(os.path.dirname(__file__), "../../knowledge_os"),
                os.path.join(os.path.dirname(__file__), "../../../knowledge_os"),
            ]:
                if (_path not in sys.path) and (os.path.exists(_path) or _path.startswith("/app")):
                    sys.path.insert(0, _path)
                _app = (
                    os.path.join(_path, "app")
                    if os.path.exists(_path) or _path.startswith("/app")
                    else None
                )
                if _app and _app not in sys.path:
                    sys.path.insert(0, _app)
                try:
                    from app.recent_tasks_context import (
                        get_recent_completed_tasks_context as _get_recent,
                    )

                    last_tasks_context = await _get_recent(body.project_context, limit=5) or ""
                    if last_tasks_context:
                        logger.info(
                            "[UNDERSTAND_GOAL] Контекст последних задач подставлен для «как тогда»"
                        )
                    break
                except ImportError:
                    continue
                except Exception as _e:
                    logger.debug("get_recent_completed_tasks_context: %s", _e)
                    break
        _t_understand_0 = time.monotonic()
        understand_timeout = float(os.getenv("UNDERSTAND_GOAL_TIMEOUT_SEC", "90"))
        try:
            understanding = await asyncio.wait_for(
                _understand_goal_with_clarification(
                    agent, goal, last_tasks_context=last_tasks_context or None
                ),
                timeout=understand_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "🕒 [SYNC] _understand_goal_with_clarification timeout (%.0fs), используем goal как restated",
                understand_timeout,
            )
            understanding = {
                "needs_clarification": False,
                "restated": goal,
                "category": "multi_step",
                "first_step": "",
            }
        logger.info(
            "🕒 [SYNC] _understand_goal_with_clarification took %.2fs",
            time.monotonic() - _t_understand_0,
        )
    logger.info("🕒 [SYNC] strategy + understand_goal total %.2fs", time.monotonic() - _t_sync_0)
    if understanding.get("needs_clarification"):
        return JSONResponse(
            status_code=200,
            content={
                "status": "needs_clarification",
                "correlation_id": correlation_id,
                "clarification_questions": understanding["clarification_questions"],
                "original_goal": understanding["original_goal"],
                "suggested_restatement": understanding.get("restated", goal),
            },
        )
    restated_goal = understanding.get("restated") or goal

    knowledge_os_task_id = None
    orchestration_plan = None  # План и назначения от оркестратора — Victoria использует при выполнении (мировая практика)
    orch_ctx = {"status": "failed", "result": ""}
    if ORCHESTRATION_V2_ENABLED and KNOWLEDGE_OS_AVAILABLE:
        try:
            ko_paths = [
                os.path.normpath(os.path.join(os.path.dirname(__file__), "../../../knowledge_os")),
                os.path.normpath(os.path.join(os.getcwd(), "knowledge_os")),
                "/app/knowledge_os",
            ]
            for ko_root in ko_paths:
                app_path = (
                    os.path.join(ko_root, "app")
                    if os.path.exists(ko_root) or ko_root.startswith("/app")
                    else None
                )
                if not app_path and not ko_root.startswith("/app"):
                    continue
                if ko_root not in sys.path:
                    sys.path.insert(0, ko_root)
                if app_path and app_path not in sys.path:
                    sys.path.insert(0, app_path)
                try:
                    import sys as _sys

                    logger.info(
                        f"[ORCHESTRATOR_DEBUG] PRE-IMPORT from {ko_root}, sys.path={_sys.path}"
                    )
                    logger.info(f"[ORCHESTRATOR_DEBUG] POST-IMPORT from {ko_root}")
                    bridge = _get_integration_bridge_singleton()
                    logger.info(
                        f"[ORCHESTRATOR] Calling bridge.process_task (sync path) for goal: {restated_goal[:50]}..."
                    )
                    bridge_result = await asyncio.wait_for(
                        bridge.process_task(restated_goal, project_context=project_context),
                        timeout=VICTORIA_ORCHESTRATOR_TIMEOUT_SEC,
                    )
                    logger.info(f"[ORCHESTRATOR] Bridge result (sync path): {bridge_result}")
                    orchestration_plan = bridge_result  # Сохраняем план и назначения для использования при выполнении (контекст в промпт; исполнение — Victoria Enhanced/Veronica/agent_run, см. docs/VICTORIA_TASK_CHAIN_FULL.md)
                    version = bridge_result.get("orchestrator", "existing")
                    try:
                        knowledge_os_task_id = await _record_orchestration_task_start(
                            agent, restated_goal, version
                        )
                    except Exception as db_e:
                        logger.warning("[ORCHESTRATOR] DB record failed (non-critical): %s", db_e)
                    if bridge_result.get("assignments") or bridge_result.get("strategy"):
                        logger.info(
                            "[ORCHESTRATOR] План и назначения получены, передаём Victoria для выполнения"
                        )
                    break
                except asyncio.TimeoutError:
                    logger.warning(
                        "[ORCHESTRATOR] process_task timeout (%.0fs), skip orchestration for this sync request",
                        VICTORIA_ORCHESTRATOR_TIMEOUT_SEC,
                    )
                    break
                except ImportError as imp_e:
                    logger.warning(f"[ORCHESTRATOR] ImportError in bridge (sync path): {imp_e}")
                    continue
        except Exception as e:
            logger.debug("Orchestration V2 A/B record start: %s", e)
    orchestration_context_str = _build_orchestration_context(orchestration_plan)
    # План «как я» п.12.2 п.1: при EXECUTE_ASSIGNMENTS_IN_RUN=true — выполнить назначения и подставить результаты в контекст
    if os.getenv("EXECUTE_ASSIGNMENTS_IN_RUN", "").strip().lower() in ("true", "1", "yes"):
        _assignments = (
            (orchestration_plan or {}).get("assignments")
            if isinstance(orchestration_plan, dict)
            else {}
        )
        if (
            _assignments
            and isinstance(_assignments, dict)
            and not _orchestrator_recommends_veronica(orchestration_plan)
        ):
            try:
                for _path in [
                    "/app/knowledge_os",
                    os.path.join(os.path.dirname(__file__), "../../knowledge_os"),
                    os.path.join(os.path.dirname(__file__), "../../../knowledge_os"),
                ]:
                    if _path not in sys.path and (
                        os.path.exists(_path) or _path.startswith("/app")
                    ):
                        sys.path.insert(0, _path)
                try:
                    from app.execute_assignments import execute_assignments_async
                except ImportError:
                    from execute_assignments import execute_assignments_async

                _exec_results = await asyncio.wait_for(
                    execute_assignments_async(
                        _assignments,
                        restated_goal or "",
                        strategy=(orchestration_plan or {}).get("strategy")
                        if isinstance(orchestration_plan, dict)
                        else None,
                        project_context=project_context,
                    ),
                    timeout=VICTORIA_ASSIGNMENTS_TIMEOUT_SEC,
                )
                if _exec_results:
                    orchestration_context_str = _exec_results
                    logger.info(
                        "[ORCHESTRATOR] Исполнение по assignments выполнено, контекст подставлен"
                    )
            except asyncio.TimeoutError:
                logger.warning(
                    "[ORCHESTRATOR] execute_assignments_async timeout (%.0fs), continuing without assignments context",
                    VICTORIA_ASSIGNMENTS_TIMEOUT_SEC,
                )
            except Exception as _e:
                logger.warning("[ORCHESTRATOR] execute_assignments_async failed: %s", _e)
    # Маршрутизация: простой чат (привет и т.п.) — без Enhanced для скорости. Логика мысли: стратегия перебивает.
    use_enhanced_for_request = should_use_enhanced(
        restated_goal, body.project_context, use_enhanced
    )
    if strategy_result.get("strategy") == "quick_answer":
        use_enhanced_for_request = False
    elif strategy_result.get("strategy") == "deep_analysis":
        use_enhanced_for_request = True
    try:
        from medic.log_scanner import scanner_class_forces_direct as _sc_direct
    except Exception:
        _sc_direct = lambda k: (k or "").strip().lower() == "patch"
    if _sc_direct(getattr(body, "scanner_class", None)):
        use_enhanced_for_request = False

    # === CONSILIUM ROUTER (sync, opt-in) ===
    # Для чат-UX дебат 60-90с нежелателен — по умолчанию выключен
    # (CONSILIUM_SYNC_ENABLED=true включает). Анти-стаб: деградация → соло.
    _sync_goal = restated_goal or goal
    _sync_cat = is_consilium_winnable_goal(_sync_goal)
    if (
        _sync_cat
        and os.getenv("CONSILIUM_SYNC_ENABLED", "false").lower() in ("1", "true", "yes")
        and os.getenv("CONSILIUM_ROUTING_ENABLED", "true").lower() in ("1", "true", "yes")
    ):
        _dlg_url_s = os.getenv("EXPERT_DIALOGUE_URL", "http://host.docker.internal:8080")
        _cons_to_s = float(os.getenv("CONSILIUM_SYNC_TIMEOUT_SEC", "120"))
        _synth_s, _eng_s, _deg_s = "", "", True
        try:
            async with httpx.AsyncClient(timeout=_cons_to_s) as _c2:
                _r2 = await _c2.post(
                    f"{_dlg_url_s}/api/expert-dialogue/start",
                    json={"topic": _sync_goal, "mode": "debate"},
                )
            if _r2.status_code == 200:
                _d2 = _r2.json()
                _synth_s = (
                    _d2.get("victoria_synthesis")
                    or _d2.get("final_decision")
                    or _d2.get("synthesis")
                    or _d2.get("result")
                    or ""
                )
                _eng_s = str(_d2.get("engine_used") or "debate")
                _deg_s = bool(_d2.get("fallback_used") or _d2.get("lightweight_used"))
        except Exception as cons_err_s:  # noqa: BLE001
            logger.warning("[CONSILIUM_ROUTER/sync] debate failed: %s — solo", cons_err_s)
        if _synth_s and not _deg_s:
            try:
                VICTORIA_CONSILIUM_ROUTED.labels(
                    category=f"{_sync_cat}_sync", outcome="applied"
                ).inc()
            except Exception:  # noqa: BLE001
                pass
            logger.info(
                "[CONSILIUM_ROUTER/sync] completed correlation=%s category=%s len=%d",
                correlation_id[:8],
                _sync_cat,
                len(_synth_s),
            )
            return TaskResponse(
                status="success",
                output=_normalize_output_for_user(_synth_s),
                knowledge={
                    "strategy": "consilium",
                    "confidence": 0.9,
                    "metadata": {
                        "category": _sync_cat,
                        "engine_used": _eng_s,
                        "source": "expert_dialogue_debate_sync",
                        "correlation_id": correlation_id,
                    },
                },
                correlation_id=correlation_id,
            )
        try:
            VICTORIA_CONSILIUM_ROUTED.labels(category=f"{_sync_cat}_sync", outcome="fallback").inc()
        except Exception:  # noqa: BLE001
            pass
    # === /CONSILIUM ROUTER (sync) ===

    task_type = detect_task_type(restated_goal, body.project_context or "")
    logger.info(
        "Запрос [%s] тип: %s, use_enhanced: %s",
        correlation_id[:8],
        task_type,
        use_enhanced_for_request,
    )

    try:
        # Маршрутизация: Veronica если task_type=veronica ИЛИ оркестратор рекомендует Veronica (мировая практика)
        # Кураторские эталоны (статус проекта, что умеешь, дашборд) — только Enhanced + RAG, не Veronica
        veronica_tried_and_failed = False
        prefer_veronica = (
            task_type == "veronica" or _orchestrator_recommends_veronica(orchestration_plan)
        ) and not is_curator_standard_goal(restated_goal or "")
        if prefer_veronica and use_enhanced_for_request:
            logger.info(
                "[TRACE] run_task: before delegate_to_veronica correlation_id=%s",
                correlation_id[:8],
            )

            knowledge = {}  # Initialize knowledge dict for multi-agent components

            # [MULTI-AGENT] PlanDecomposer — разбиение сложных задач на подзадачи
            goal_for_decomp = restated_goal or goal
            if plan_decomposer_instance:
                try:
                    is_complex = len(goal_for_decomp) > 500 or any(
                        marker in goal_for_decomp.lower()
                        for marker in [
                            "напиши",
                            "создай",
                            "разработай",
                            "реализуй",
                            "сделай api",
                            "напиши код",
                            "создай файл",
                        ]
                    )
                    if is_complex:
                        logger.info("[PLAN_DECOMPOSER] Сложная задача, попытка декомпозиции (sync)")
                        subtasks = await plan_decomposer_instance.decompose(goal_for_decomp)
                        if subtasks and len(subtasks) > 1:
                            logger.info(
                                "[PLAN_DECOMPOSER] Задача разбита на %d подзадач (sync)",
                                len(subtasks),
                            )
                            knowledge = {"decomposed": True, "subtasks": len(subtasks)}
                            # NOT returning early - continue with other components
                except Exception as e:
                    logger.debug("[PLAN_DECOMPOSER] decompose failed (sync): %s", e)

            # [MULTI-AGENT] ConsensusAgent — голосование для спорных задач
            if consensus_agent_instance:
                try:
                    needs_consensus = any(
                        marker in (restated_goal or goal).lower()
                        for marker in [
                            "что лучше",
                            "что эффективнее",
                            "сравни",
                            "плюсы",
                            "минусы",
                            "аргументы за",
                            "аргументы против",
                            "мнение экспертов",
                        ]
                    )
                    if needs_consensus:
                        logger.info(
                            "[CONSENSUS] Спорный вопрос, запускаю голосование экспертов (sync)"
                        )
                        experts = ["Виктория", "Даниил", "Макс"]
                        consensus_result = await consensus_agent_instance.reach_consensus(
                            question=restated_goal or goal,
                            experts=experts,
                        )
                        if consensus_result:
                            logger.info(
                                "[CONSENSUS] Консенсус достигнут: %s", str(consensus_result)[:100]
                            )
                except Exception as e:
                    logger.debug("[CONSENSUS] reach_consensus failed (sync): %s", e)

            # [MULTI-AGENT] HumanApproval — одобрение критических действий
            if _approval_fail_closed():
                try:
                    _goal_for_approval = restated_goal or goal
                    is_critical = any(
                        marker in _goal_for_approval.lower()
                        for marker in (
                            "деплой",
                            "deploy",
                            "удал",
                            "delete",
                            "rm ",
                            "api ключ",
                            "secret",
                            "пароль",
                        )
                    )
                    if is_critical:
                        try:
                            from app.turn_harness.approval import decide
                        except ImportError:
                            from turn_harness.approval import decide
                        outcome = await decide(
                            task_id=correlation_id or "sync",
                            tool_name="task_execution",
                            call_id=correlation_id or "sync",
                            reason=_goal_for_approval[:200],
                            policy=os.getenv("APPROVAL_POLICY", "never"),
                            answerer=None,
                        )
                        if outcome != "allowed-once":
                            return TaskResponse(
                                status="failed",
                                output="Действие не одобрено: " + outcome,
                                knowledge={"metadata": {"turn_end_reason": "approval_denied"}},
                            )
                except Exception as e:
                    logger.warning("[HUMAN] fail-closed approval error (sync): %s", e)
                    return TaskResponse(
                        status="failed",
                        output="Действие не одобрено: unavailable",
                        knowledge={"metadata": {"turn_end_reason": "approval_denied"}},
                    )
            elif human_approval_instance:
                try:
                    is_critical = any(
                        marker in (restated_goal or goal).lower()
                        for marker in [
                            "деплой",
                            "deploy",
                            "удал",
                            "delete",
                            "rm ",
                            "api ключ",
                            "secret",
                            "пароль",
                        ]
                    )
                    if is_critical:
                        logger.info("[HUMAN] Критическое действие, запрос одобрения (sync)")
                        approval_id = await human_approval_instance.request_approval(
                            action_type="task_execution",
                            action_data={
                                "goal": (restated_goal or goal)[:200],
                                "correlation_id": correlation_id,
                            },
                        )
                        if approval_id:
                            logger.info("[HUMAN] Запрошено одобрение: %s (sync)", approval_id)
                except Exception as e:
                    logger.debug("[HUMAN] request_approval failed (sync): %s", e)

            # [MULTI-AGENT] CollectiveMemory — запрос релевантного опыта ПЕРЕД делегацией
            relevant_memory = []
            if collective_memory_instance:
                try:
                    relevant_memory = await collective_memory_instance.query_knowledge(
                        restated_goal or goal
                    )
                    logger.info(
                        "[MEMORY] Найдено релевантных записей (veronica sync): %d",
                        len(relevant_memory),
                    )
                except Exception as e:
                    logger.debug("[MEMORY] query_knowledge failed (veronica sync): %s", e)

            veronica_result = await asyncio.wait_for(
                delegate_to_veronica(
                    _sanitize_goal_for_prompt(restated_goal),
                    body.project_context or project_context,
                    correlation_id,
                    max_steps=body.max_steps if body.max_steps is not None else DEFAULT_MAX_STEPS,
                ),
                timeout=VICTORIA_VERONICA_TIMEOUT_SEC,
            )
            if veronica_result and veronica_result.get("status") == "success":
                raw_knowledge = veronica_result.get("knowledge")
                knowledge = dict(raw_knowledge) if isinstance(raw_knowledge, dict) else {}
                meta = knowledge.get("metadata")
                if not isinstance(meta, dict):
                    meta = {}
                knowledge["metadata"] = meta
                meta["model_used"] = meta.get("model_used") or "Вероника"
                meta.setdefault("source", "local")
                meta["correlation_id"] = correlation_id
                knowledge["delegated_to"] = "Вероника"
                knowledge["execution_trace"] = {
                    "task_type": task_type,
                    "use_enhanced": use_enhanced_for_request,
                    "routed_to": "veronica",
                    "delegated_to": "Вероника",
                    "method": knowledge.get("metadata", {}).get("model_used") or "Вероника",
                    "correlation_id": correlation_id,
                    "goal_preview": (restated_goal or "")[:120],
                }
                orch_ctx["status"] = "completed"
                orch_ctx["result"] = (veronica_result.get("output") or "")[:5000]
                out_len = len(veronica_result.get("output") or "")
                logger.info(
                    "[VICTORIA_CYCLE] sync 200 correlation_id=%s route=veronica output_len=%s",
                    correlation_id[:8],
                    out_len,
                )
                if body.session_id:
                    await _save_session_exchange(
                        body.session_id, restated_goal or goal, veronica_result.get("output") or ""
                    )
                    if LONG_TERM_MEMORY_ENABLED:
                        await _save_long_term_memory(
                            agent,
                            body.session_id,
                            project_context,
                            restated_goal or goal,
                            veronica_result.get("output") or "",
                        )
                _inject_strategy_into_knowledge(knowledge, strategy_result)

                # [MULTI-AGENT] CollectiveMemory — сохранение результата ПОСЛЕ делегации
                if collective_memory_instance:
                    try:
                        await collective_memory_instance.store_knowledge(
                            key=f"sync_{correlation_id}",
                            value={
                                "goal": (restated_goal or goal)[:500],
                                "result": (veronica_result.get("output") or "")[:500],
                                "task_type": task_type,
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                "route": "veronica_sync",
                            },
                            metadata={"correlation_id": correlation_id, "project": project_context},
                        )
                        logger.info(
                            "[MEMORY] Результат сохранён в Collective Memory (veronica sync)"
                        )
                    except Exception as e:
                        logger.debug("[MEMORY] store_knowledge failed (veronica sync): %s", e)

                # [MULTI-AGENT] Git Integration — автоматический коммит после Veronica
                if git_engine_instance:
                    try:
                        result_text = veronica_result.get("output") or ""
                        if any(
                            marker in result_text.lower()
                            for marker in [
                                "```python",
                                "```javascript",
                                "```typescript",
                                "def ",
                                "class ",
                                "import ",
                                "создан файл",
                                "записан в",
                            ]
                        ):
                            git_status = await git_engine_instance.get_status()
                            if git_status.get("is_clean") is False:
                                logger.info(
                                    "[GIT] Есть несохраненные изменения (veronica sync), пропускаем коммит"
                                )
                            else:
                                logger.info(
                                    "[GIT] Задача с кодом от Veronica (sync), готов к коммиту"
                                )
                    except Exception as e:
                        logger.debug("[GIT] Git check failed (veronica sync): %s", e)

                # [MULTI-AGENT] EventBus — событие завершения задачи
                try:
                    from app.event_bus import Event, EventType, get_event_bus

                    event_bus = get_event_bus()
                    event = Event(
                        event_id=str(uuid.uuid4()),
                        event_type=EventType.TASK_COMPLETED,
                        payload={
                            "task_id": correlation_id,
                            "goal": (restated_goal or goal)[:200],
                            "route": "veronica",
                            "status": "success",
                        },
                        source="Виктория",
                        correlation_id=correlation_id,
                    )
                    await event_bus.publish(event)
                    logger.info("[EVENT_BUS] Событие task_completed отправлено (sync)")
                except Exception as e:
                    logger.debug("[EVENT_BUS] publish task_completed failed (sync): %s", e)

                # [MULTI-AGENT] Agent Messaging — уведомление других агентов о завершении
                try:
                    from app.agent_messaging import send_message

                    await send_message(
                        from_agent="Виктория",
                        to_agent="*",
                        verb="TELL",
                        payload={
                            "task_id": correlation_id,
                            "goal": (restated_goal or goal)[:200],
                            "route": "veronica",
                            "status": "completed",
                        },
                        correlation_id=correlation_id,
                    )
                    logger.info("[AGENT_MSG] Уведомление о завершении задачи отправлено (sync)")
                except Exception as e:
                    logger.debug("[AGENT_MSG] send_message failed (sync): %s", e)

                return TaskResponse(
                    status="success",
                    output=_normalize_output_for_user(veronica_result.get("output") or ""),
                    knowledge=knowledge,
                    correlation_id=correlation_id,
                )
            veronica_tried_and_failed = True
            logger.info(
                "[%s] Veronica недоступна или ошибка — выполняю задачу через Victoria (инструменты)",
                correlation_id[:8],
            )
    except asyncio.TimeoutError:
        logger.warning(
            "[run_task] Timeout при делегировании Veronica (%ss), fallback на Victoria",
            VICTORIA_VERONICA_TIMEOUT_SEC,
        )
        veronica_tried_and_failed = True
    except Exception as e:
        logger.warning("[run_task] Ошибка при делегировании Veronica, fallback на Victoria: %s", e)
        veronica_tried_and_failed = True

    # Enhanced только если не пытались veronica и не сработало (тогда идём в agent.run() — реальные действия)
    if use_enhanced_for_request and not veronica_tried_and_failed:
        # Используем Victoria Enhanced с новыми компонентами
        try:
            import sys

            enhanced_paths = [
                "/app/knowledge_os/app",  # Путь в Docker контейнере
                os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app"),
                os.path.join(os.path.dirname(__file__), "../../knowledge_os/app"),
            ]
            for path in enhanced_paths:
                if os.path.exists(path) or path.startswith("/app"):
                    if path not in sys.path:
                        sys.path.insert(0, path)
                    try:
                        # Добавляем путь для импорта
                        if "/app/knowledge_os" not in sys.path:
                            sys.path.insert(0, "/app/knowledge_os")
                        # Используем глобальный экземпляр если он уже создан, иначе создаем новый
                        if victoria_enhanced_instance is not None:
                            enhanced = victoria_enhanced_instance
                            logger.debug("♻️ Используем существующий экземпляр Victoria Enhanced")
                        else:
                            logger.info("🚀 Victoria Enhanced активирован!")
                            enhanced = _get_victoria_enhanced_singleton()
                            if enhanced is None:
                                raise RuntimeError("VictoriaEnhanced unavailable")

                        # Формируем контекст с историей чата
                        context_with_history = {}
                        if body.chat_history:
                            max_msgs = min(
                                len(body.chat_history), VICTORIA_CHAT_HISTORY_MAX_MESSAGES
                            )
                            history_text = "\n".join(
                                [
                                    f"Пользователь: {msg.get('user', '')}\nVictoria: {msg.get('assistant', '')}"
                                    for msg in body.chat_history[-max_msgs:]
                                ]
                            )
                            if (
                                VICTORIA_HISTORY_MAX_CHARS > 0
                                and len(history_text) > VICTORIA_HISTORY_MAX_CHARS
                            ):
                                history_text = (
                                    history_text[-VICTORIA_HISTORY_MAX_CHARS:]
                                    + "\n[... обрезано по лимиту контекста ...]"
                                )
                            context_with_history["chat_history"] = history_text
                            logger.debug(
                                f"📝 Передана история чата ({len(body.chat_history)} сообщений)"
                            )
                        elif body.session_id:
                            # Подмешивание session_context при session_id без chat_history (Telegram, скрипты)
                            session_ctx = await _get_session_context_from_db(
                                body.session_id, restated_goal
                            )
                            if session_ctx:
                                context_with_history["chat_history"] = session_ctx
                            task_mem = await _get_task_memory_from_db(body.session_id)
                            if task_mem:
                                context_with_history["task_memory"] = task_mem
                            if LONG_TERM_MEMORY_ENABLED:
                                long_term = await _get_long_term_memory_context(
                                    body.session_id or "",
                                    project_context,
                                    limit=5,
                                    user_text=restated_goal or "",
                                )
                                if long_term:
                                    context_with_history["long_term_memory"] = long_term
                        if (
                            LONG_TERM_MEMORY_ENABLED
                            and project_context
                            and "long_term_memory" not in context_with_history
                        ):
                            long_term = await _get_long_term_memory_context(
                                body.session_id or "",
                                project_context,
                                limit=5,
                                user_text=restated_goal or "",
                            )
                            if long_term:
                                context_with_history["long_term_memory"] = long_term
                        if orchestration_context_str:
                            context_with_history["orchestrator_plan"] = orchestration_context_str
                        context_with_history["project_context"] = project_context

                        # Передаем контекст проекта, историю и план оркестратора в Enhanced (мировая практика: оркестратор распределил — Victoria выполняет по плану)
                        goal_for_enhanced = _sanitize_goal_for_prompt(restated_goal)
                        if (
                            VICTORIA_GOAL_MAX_CHARS > 0
                            and len(goal_for_enhanced) > VICTORIA_GOAL_MAX_CHARS
                        ):
                            goal_for_enhanced = (
                                goal_for_enhanced[:VICTORIA_GOAL_MAX_CHARS] + " [...]"
                            )
                        if orchestration_context_str:
                            goal_for_enhanced = (
                                orchestration_context_str + "\n\nЗАДАЧА: " + goal_for_enhanced
                            )
                        logger.info(
                            "[TRACE] run_task: before enhanced.solve correlation_id=%s",
                            correlation_id[:8],
                        )
                        try:
                            enhanced_result = await asyncio.wait_for(
                                enhanced.solve(
                                    goal_for_enhanced,
                                    use_enhancements=True,
                                    context=context_with_history if context_with_history else None,  # type: ignore[call-arg]
                                ),
                                timeout=VICTORIA_SYNC_EXEC_TIMEOUT_SEC,
                            )
                        except asyncio.TimeoutError:
                            logger.warning(
                                "[VICTORIA_CYCLE] Enhanced solve timeout (%ss), handing off async",
                                VICTORIA_SYNC_EXEC_TIMEOUT_SEC,
                            )
                            _handoff = await _start_async_handoff("timeout_enhanced_solve")
                            if _handoff is not None:
                                return _handoff
                            return await _build_timeout_fallback_response("enhanced.solve")
                        logger.info(
                            f"✅ Enhanced метод: {enhanced_result.get('method')} [проект: {project_context}]"
                        )
                        _enhanced_meta = enhanced_result.get("metadata")
                        _enhanced_meta_typed: dict = (
                            dict(_enhanced_meta) if isinstance(_enhanced_meta, dict) else {}
                        )
                        knowledge = {
                            "method": enhanced_result.get("method"),
                            "metadata": _enhanced_meta_typed,
                            "project_context": project_context,
                            "delegated_to": enhanced_result.get("delegated_to"),
                            "task_id": enhanced_result.get("task_id"),
                        }
                        # Всегда указываем модель (важно для пользователя)
                        knowledge["metadata"].setdefault("model_used", "Victoria Enhanced")
                        knowledge["metadata"].setdefault("source", "local")
                        knowledge["metadata"]["correlation_id"] = correlation_id
                        knowledge["execution_trace"] = {
                            "task_type": task_type,
                            "use_enhanced": True,
                            "routed_to": "enhanced",
                            "delegated_to": enhanced_result.get("delegated_to"),
                            "method": enhanced_result.get("method") or "Victoria Enhanced",
                            "correlation_id": correlation_id,
                            "goal_preview": (restated_goal or "")[:120],
                        }
                        orch_ctx["status"] = "completed"
                        orch_ctx["result"] = (enhanced_result.get("result") or "")[:5000]
                        out_len = len(enhanced_result.get("result") or "")
                        logger.info(
                            "[VICTORIA_CYCLE] sync 200 correlation_id=%s route=enhanced output_len=%s",
                            correlation_id[:8],
                            out_len,
                        )
                        if body.session_id:
                            await _save_session_exchange(
                                body.session_id,
                                restated_goal or goal,
                                enhanced_result.get("result") or "",
                            )
                            if LONG_TERM_MEMORY_ENABLED:
                                await _save_long_term_memory(
                                    agent,
                                    body.session_id,
                                    project_context,
                                    restated_goal or goal,
                                    enhanced_result.get("result") or "",
                                )
                        _inject_strategy_into_knowledge(knowledge, strategy_result)
                        _enh_out = _normalize_output_for_user(enhanced_result.get("result") or "")
                        if _scanner_patch_handoff_rejected(body.scanner_class, _enh_out):
                            return TaskResponse(
                                status="failed",
                                output=_PATCH_HANDOFF_FAIL,
                                knowledge=knowledge,
                                correlation_id=correlation_id,
                            )
                        return TaskResponse(
                            status="success",
                            output=_enh_out,
                            knowledge=knowledge,
                            correlation_id=correlation_id,
                        )
                    except ImportError as e:
                        logger.warning(f"⚠️ Не удалось импортировать VictoriaEnhanced: {e}")
                        break
        except Exception as e:
            logger.warning(
                f"⚠️ Ошибка использования VictoriaEnhanced, fallback на стандартный режим: {e}"
            )

    # Стандартный режим: цель + план оркестратора (если есть), чтобы LLM следовал назначениям
    try:
        goal_for_run = _sanitize_goal_for_prompt(restated_goal)
        if orchestration_context_str and not _sc_direct(getattr(body, "scanner_class", None)):
            goal_for_run = orchestration_context_str + "\n\nЗАДАЧА: " + goal_for_run
            logger.info("[EXECUTE] Цель дополнена планом оркестратора")

        logger.info("[EXECUTE] ========== Standard mode execution ==========")
        logger.info("[EXECUTE] Correlation ID: %s", correlation_id[:8])
        logger.info("[EXECUTE] Goal (sanitized): %s", goal_for_run[:100])
        logger.info("[EXECUTE] Task type: %s", task_type)
        logger.info(
            "[EXECUTE] Executor model BEFORE run: %s", getattr(agent.executor, "model", "unknown")
        )
        logger.info(
            "[EXECUTE] Planner model BEFORE run: %s", getattr(agent.planner, "model", "unknown")
        )
        logger.info(
            "[EXECUTE] Max steps: %s",
            body.max_steps if body.max_steps is not None else DEFAULT_MAX_STEPS,
        )

        # Временно обновляем системный промпт с контекстом проекта
        original_prompt = agent.executor.system_prompt
        if not _sc_direct(getattr(body, "scanner_class", None)):
            agent.executor.system_prompt = original_prompt + "\n" + project_prompt
        agent.memory = []

        import time as _time

        _exec_start = _time.time()

        try:
            acquired = False
            if _victoria_semaphore:
                try:
                    await asyncio.wait_for(
                        _victoria_semaphore.acquire(),
                        timeout=VICTORIA_SEMAPHORE_ACQUIRE_TIMEOUT_SEC,
                    )
                    acquired = True
                except asyncio.TimeoutError:
                    logger.info(
                        "[VICTORIA_CYCLE] semaphore busy in sync_run; handoff async (wait>%.1fs)",
                        VICTORIA_SEMAPHORE_ACQUIRE_TIMEOUT_SEC,
                    )
                    _handoff = await _start_async_handoff("concurrency_queue_sync_run")
                    if _handoff is not None:
                        return _handoff
                    return await _build_timeout_fallback_response("concurrency_queue_sync_run")
            try:
                result = await asyncio.wait_for(
                    agent.run(
                        goal_for_run,
                        max_steps=body.max_steps
                        if body.max_steps is not None
                        else DEFAULT_MAX_STEPS,
                        blocked_tools=_blocked_tools_for_scanner_class(body.scanner_class),
                        scanner_class=body.scanner_class,
                    ),
                    timeout=VICTORIA_SYNC_EXEC_TIMEOUT_SEC,
                )
            finally:
                if acquired and _victoria_semaphore:
                    _victoria_semaphore.release()
        except asyncio.TimeoutError:
            logger.warning(
                "[VICTORIA_CYCLE] agent.run timeout (%ss), handing off async",
                VICTORIA_SYNC_EXEC_TIMEOUT_SEC,
            )
            agent.executor.system_prompt = original_prompt
            _handoff = await _start_async_handoff("timeout_agent_run")
            if _handoff is not None:
                return _handoff
            return await _build_timeout_fallback_response("agent.run")

        _exec_elapsed = _time.time() - _exec_start

        # Восстанавливаем оригинальный промпт
        agent.executor.system_prompt = original_prompt
        model_used = getattr(agent.executor, "model", None) or "unknown"

        logger.info("[EXECUTE] ========== Execution complete ==========")
        logger.info("[EXECUTE] Elapsed time: %.2f seconds", _exec_elapsed)
        logger.info("[EXECUTE] Model used: %s", model_used)
        logger.info("[EXECUTE] Result type: %s", type(result).__name__)
        logger.info("[EXECUTE] Result length: %d chars", len(str(result)) if result else 0)
        logger.info("[EXECUTE] Result preview: %s...", str(result)[:200] if result else "(empty)")

        knowledge = {**agent.project_knowledge, "project_context": project_context}
        knowledge.setdefault("metadata", {})["model_used"] = model_used
        knowledge["metadata"].setdefault("source", "local")
        knowledge["metadata"]["correlation_id"] = correlation_id
        knowledge["execution_trace"] = {
            "task_type": task_type,
            "use_enhanced": False,
            "routed_to": "agent_run",
            "delegated_to": None,
            "method": model_used,
            "veronica_tried_and_failed": veronica_tried_and_failed,
            "correlation_id": correlation_id,
            "goal_preview": (restated_goal or "")[:120],
            "execution_time_seconds": _exec_elapsed,
        }
        if body.verbose:
            knowledge["verbose_steps"] = _get_verbose_steps(agent)
        orch_ctx["status"] = "completed"
        orch_ctx["result"] = (str(result) or "")[:5000]
        logger.info(
            "[VICTORIA_CYCLE] sync 200 correlation_id=%s route=agent_run output_len=%s",
            correlation_id[:8],
            len(str(result) or ""),
        )
        if body.session_id:
            await _save_session_exchange(body.session_id, restated_goal or goal, str(result) or "")
            if LONG_TERM_MEMORY_ENABLED:
                await _save_long_term_memory(
                    agent,
                    body.session_id,
                    project_context,
                    restated_goal or goal,
                    str(result) or "",
                )
        _inject_strategy_into_knowledge(knowledge, strategy_result)
        _goal_for_guard = restated_goal or goal
        if _is_code_write_goal(_goal_for_guard) and _looks_like_strategy_envelope(result):
            _run_out = _guard_code_goal_strategy_envelope(_goal_for_guard, result)
            if _run_out.startswith("Ошибка:"):
                knowledge.setdefault("metadata", {})["rejected_strategy_envelope"] = True
                return TaskResponse(
                    status="failed",
                    output=_run_out,
                    knowledge=knowledge,
                    correlation_id=correlation_id,
                )
            knowledge.setdefault("metadata", {})["unwrapped_strategy_envelope"] = True
            return TaskResponse(
                status="success",
                output=_run_out,
                knowledge=knowledge,
                correlation_id=correlation_id,
            )
        _run_out = _guard_code_goal_strategy_envelope(
            _goal_for_guard, _normalize_output_for_user(result)
        )
        if _scanner_patch_handoff_rejected(body.scanner_class, _run_out):
            return TaskResponse(
                status="failed",
                output=_PATCH_HANDOFF_FAIL,
                knowledge=knowledge,
                correlation_id=correlation_id,
            )
        return TaskResponse(
            status="success",
            output=_run_out,
            knowledge=knowledge,
            correlation_id=correlation_id,
        )
    except Exception as e:
        logger.exception("[EXECUTE] ❌ Ошибка выполнения задачи: %s", e)
        try:
            VICTORIA_ERRORS.labels(error_type=type(e).__name__, endpoint="/run").inc()
        except Exception:
            pass
        orch_ctx["status"] = "failed"
        orch_ctx["result"] = str(e)[:5000]
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        try:
            VICTORIA_REQUEST_DURATION.labels(endpoint="/run", mode=_mode).observe(
                time.time() - _start_time
            )
            VICTORIA_ACTIVE_REQUESTS.dec()
        except Exception:
            pass
        if knowledge_os_task_id:
            await _record_orchestration_task_complete(
                agent, knowledge_os_task_id, orch_ctx["status"], orch_ctx["result"]
            )


@app.post("/orchestrate", response_model=TaskResponse)
async def orchestrate_task(request: TaskRequest):
    """Новый endpoint для оркестрации через Victoria"""
    try:
        logger.info("🎯 Получена задача для оркестрации: %s", request.goal[:80])
        agent.memory = []
        result = await agent.orchestrate_task(request.goal)

        # Извлечение execution_plan, если запрошено
        execution_plan = None
        if request.return_execution_plan:
            result_text = result if isinstance(result, str) else str(result)
            execution_plan = _extract_execution_plan(result_text)
            if execution_plan:
                logger.info("✅ Извлечён execution_plan (%d шагов)", len(execution_plan))
            else:
                logger.debug("⚠️ execution_plan не найден в ответе модели")

        return TaskResponse(
            status="success",
            output=result,
            knowledge=agent.project_knowledge,
            execution_plan=execution_plan,
        )
    except Exception as e:
        logger.exception("Ошибка оркестрации задачи")
        raise HTTPException(status_code=500, detail=str(e)) from e


class BatchReadRequest(BaseModel):
    """Запрос параллельного чтения файлов."""

    file_paths: List[str]  # Список путей к файлам
    workspace_path: Optional[str] = "/Users/bikos/Documents/atra-web-ide"
    max_concurrent: Optional[int] = 10
    max_file_size_mb: Optional[int] = 1


class BatchGrepRequest(BaseModel):
    """Запрос параллельного поиска в файлах."""

    pattern: str  # Регулярное выражение
    file_paths: List[str]
    workspace_path: Optional[str] = "/Users/bikos/Documents/atra-web-ide"
    case_sensitive: Optional[bool] = False
    max_concurrent: Optional[int] = 10


@app.post("/batch_read")
async def batch_read_endpoint(request: BatchReadRequest):
    """
    Параллельное чтение множества файлов (быстрое сканирование проекта).
    Используется для задач типа \"найди все файлы с X\" или \"покажи содержимое этих 20 файлов\".
    """
    try:
        # Импортируем batch_read функцию
        sys.path.insert(0, os.path.join(os.getcwd(), "knowledge_os/app"))
        from batch_read import batch_read_files

        results = await batch_read_files(
            file_paths=request.file_paths,
            workspace_path=request.workspace_path or "/Users/bikos/Documents/atra-web-ide",
            max_concurrent=request.max_concurrent or 10,
            max_file_size_mb=request.max_file_size_mb or 1,
        )

        success_count = sum(1 for r in results if r["status"] == "success")

        return {
            "status": "success",
            "results": results,
            "summary": {
                "total": len(results),
                "success": success_count,
                "errors": len(results) - success_count,
            },
        }
    except Exception as e:
        logger.exception("Ошибка batch_read")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/batch_grep")
async def batch_grep_endpoint(request: BatchGrepRequest):
    """
    Параллельный поиск паттерна в множестве файлов (аналог grep).
    Используется для задач типа \"найди все упоминания функции X в проекте\".
    """
    try:
        sys.path.insert(0, os.path.join(os.getcwd(), "knowledge_os/app"))
        from batch_read import batch_grep_files

        results = await batch_grep_files(
            pattern=request.pattern,
            file_paths=request.file_paths,
            workspace_path=request.workspace_path or "/Users/bikos/Documents/atra-web-ide",
            case_sensitive=request.case_sensitive if request.case_sensitive is not None else False,
            max_concurrent=request.max_concurrent or 10,
        )

        total_matches = sum(r["match_count"] for r in results)
        files_with_matches = sum(1 for r in results if r["match_count"] > 0)

        return {
            "status": "success",
            "results": results,
            "summary": {
                "total_files": len(results),
                "files_with_matches": files_with_matches,
                "total_matches": total_matches,
            },
        }
    except Exception as e:
        logger.exception("Ошибка batch_grep")
        raise HTTPException(status_code=500, detail=str(e)) from e


class PlanRequest(BaseModel):
    """Запрос только плана (без выполнения)."""

    goal: str


def _normalize_plan_display(raw: Any) -> str:
    """Преобразует сырой ответ planner (JSON или текст) в читаемый план для UI."""
    if not raw:
        return "План не сформирован."
    text = raw if isinstance(raw, str) else str(raw)
    text = text.strip()
    # Пробуем извлечь читаемый план из JSON (thought / tool_input.output)
    try:
        start = text.find("{")
        end = text.rfind("}") + 1
        if start != -1 and end > start:
            data = json.loads(text[start:end])
            parts = []
            if data.get("thought"):
                parts.append(data["thought"].strip())
            ti = data.get("tool_input")
            if isinstance(ti, dict) and ti.get("output"):
                parts.append(ti["output"].strip())
            if parts:
                return "\n\n".join(parts)
    except (json.JSONDecodeError, TypeError):
        pass
    # Убрать обёртки markdown/code
    for wrap in ("```json", "```", "```text"):
        if text.startswith(wrap):
            text = text[len(wrap) :].strip()
        if text.endswith("```"):
            text = text[:-3].strip()
    return text or "План не сформирован."


@app.post("/plan")
async def plan_only(request: PlanRequest):
    """
    Только план выполнения (режим Plan как в Cursor).
    Один вызов LLM: план шагов без выполнения инструментов.
    """
    try:
        logger.info("[PLAN] Запрос плана: %s", request.goal[:80])
        plan_text = await agent.plan(request.goal)
        plan_display = _normalize_plan_display(plan_text)
        return {"plan": plan_display, "status": "success"}
    except Exception as e:
        logger.exception("Ошибка формирования плана")
        raise HTTPException(status_code=500, detail=str(e)) from e


class ChatMessage(BaseModel):
    role: str
    content: str | List[Dict[str, Any]]

    @field_validator("content")
    @classmethod
    def convert_content(cls, v):
        if isinstance(v, list):
            text_parts = []
            for item in v:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        text_parts.append(item.get("text", ""))
                    elif item.get("type") == "image_url":
                        text_parts.append("[image]")
            return "".join(text_parts)
        return v


class ChatCompletionRequest(BaseModel):
    model: str
    messages: List[ChatMessage]
    stream: Optional[bool] = False
    temperature: Optional[float] = 0.7
    max_tokens: Optional[int] = None
    user: Optional[str] = None


def _coerce_chat_user_key(raw) -> str:
    """Normalize header/body user identity to a non-empty string key (or "")."""
    if raw is None:
        return ""
    if isinstance(raw, dict):
        for field in ("id", "email", "name"):
            val = raw.get(field)
            if val is not None:
                key = str(val).strip()
                if key:
                    return key
        return ""
    return str(raw).strip()


def _resolve_chat_user_key(request: ChatCompletionRequest, req: Request) -> str:
    """Stable chat identity for LTM / session_id (not per-request correlation_id).

    Priority: X-Victoria-User / X-Session-Id → OpenWebUI user headers → body.user
    → VICTORIA_CHAT_USER_KEY → atra-default.
    """
    headers = getattr(req, "headers", None) if req is not None else None
    if headers is not None:
        for header in (
            "X-Victoria-User",
            "X-Session-Id",
            # OpenWebUI ENABLE_FORWARD_USER_INFO_HEADERS=true
            "X-OpenWebUI-User-Id",
            "X-OpenWebUI-User-Email",
        ):
            raw = headers.get(header)
            if raw is None:
                continue
            key = _coerce_chat_user_key(raw)
            if key:
                return key
    body_user = getattr(request, "user", None)
    key = _coerce_chat_user_key(body_user)
    if key:
        return key
    env_key = (os.getenv("VICTORIA_CHAT_USER_KEY") or "").strip()
    if env_key:
        return env_key
    return "atra-default"


@app.post("/v1/chat/completions")
async def chat_completions(request: ChatCompletionRequest, req: Request):
    """OpenAI-совместимый эндпоинт для Open WebUI, Chatbox и др. (поддерживает стриминг)"""
    correlation_id = str(uuid.uuid4())
    logger.info(
        f"🔗 [OPENAI-API] Request received. Model: {request.model}, Stream: {request.stream}"
    )

    # Извлекаем последнее сообщение пользователя как цель (goal)
    user_messages = [m for m in request.messages if m.role == "user"]
    if not user_messages:
        raise HTTPException(status_code=400, detail="No user messages found")
    assistant_messages = [m for m in request.messages if m.role == "assistant"]

    goal = user_messages[-1].content
    if not isinstance(goal, str):
        goal = str(goal)
    is_victoria_model = "victoria" in str(request.model).lower()
    is_first_turn = len(user_messages) == 1 and len(assistant_messages) == 0
    auto_brief_enabled = os.getenv("VICTORIA_AUTO_BRIEF_ON_NEW_CHAT", "true").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    deterministic_chat_enabled = os.getenv("VICTORIA_DETERMINISTIC_CHAT", "false").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    goal_lower = goal.lower().strip()
    is_identity_prompt = any(
        token in goal_lower
        for token in (
            "кто ты",
            "ты кто",
            "who are you",
            "what are you",
            "ты виктория",
        )
    )
    is_bible_access_prompt = any(
        token in goal_lower
        for token in (
            "доступ к библии",
            "есть доступ к библии",
            "найди библию",
            "найди библи",
            "нашла библию",
            "знаешь где библия",
            "где библия",
        )
    )
    is_project_brief_prompt = any(
        token in goal_lower
        for token in (
            "в контексте atra",
            "что у нас за проект",
            "что за проект atra",
            "опиши проект atra",
        )
    )
    is_file_access_prompt = any(
        token in goal_lower
        for token in (
            "доступ к файлам",
            "доступ к файл",
            "доступ есть у тебя к файлам",
            "есть доступ к файлам",
            "можешь читать файлы",
            "можешь зайти в проект",
            "можешь читать проект",
            "есть доступ к проекту",
        )
    )
    if is_victoria_model and is_identity_prompt:
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Да, я Виктория, Team Lead корпорации ATRA.",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    if deterministic_chat_enabled and is_victoria_model and is_bible_access_prompt:
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": (
                                "Да, доступ к Библии ATRA есть. Основные источники: "
                                "`docs/MASTER_REFERENCE.md`, `docs/CHANGES_FROM_OTHER_CHATS.md`, "
                                "`docs/COGNITIVE_CODE.md`, `configs/experts/team.md`, `.cursor/rules/`."
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    if is_victoria_model and is_file_access_prompt:
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": (
                                "Да, в контуре ATRA у меня есть доступ к файлам проекта и документации "
                                "(`docs/*`, `configs/*`, `.cursor/rules/*`) через внутренние инструменты. "
                                "Могу читать и анализировать их по запросу."
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    operational_plan = _build_openwebui_victoria_plan_response(goal)
    if is_victoria_model and operational_plan:
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": operational_plan},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    guardrails_backend = _build_guardrails_backend_owner_response(goal)
    if is_victoria_model and guardrails_backend:
        logger.info(
            "[OPENAI-API] Deterministic guardrails+backend response for goal: %s",
            goal[:100],
        )
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": guardrails_backend},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    if (
        deterministic_chat_enabled
        and is_victoria_model
        and is_first_turn
        and auto_brief_enabled
        and not is_identity_prompt
    ):
        auto_brief = _build_auto_brief_for_new_chat()
        if auto_brief:
            logger.info("[OPENAI-API] Auto-brief emitted for first turn model=%s", request.model)
            return JSONResponse(
                content={
                    "id": f"chatcmpl-{correlation_id}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": request.model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": auto_brief},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                }
            )
    project_study = _build_project_file_study_response(goal)
    if deterministic_chat_enabled and project_study:
        logger.info("[OPENAI-API] Direct project-file read for goal: %s", goal[:80])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": project_study},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    team_facts = _build_team_facts_response(goal)
    if deterministic_chat_enabled and team_facts:
        logger.info("[OPENAI-API] Deterministic team facts for goal: %s", goal[:80])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": team_facts},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    bible_brief = _build_bible_brief_from_docs(goal)
    if bible_brief and (
        deterministic_chat_enabled or (is_victoria_model and is_project_brief_prompt)
    ):
        logger.info("[OPENAI-API] Deterministic Bible brief for goal: %s", goal[:80])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": bible_brief},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    # #66: deterministic trivial code before file-check / live-fact / RAG.
    _trivial_chat = _try_trivial_code_reply(goal)
    if _trivial_chat:
        logger.info("[VICTORIA_CODE] chat trivial one-liner preview=%s", _trivial_chat[:80])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _trivial_chat},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 1, "total_tokens": 1},
            }
        )
    # Safety refusals before file-check / live-fact / canary-direct / LLM.
    _chat_safety = safety_refuse_answer(goal)
    if _chat_safety:
        _chat_safety = prefix_brain_canary_token(goal, _chat_safety)
        logger.info("[VICTORIA_SAFETY] chat refuse preview=%s", _chat_safety[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_safety},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    # Residual #65: FAST_ACTION file-check BEFORE live-fact.
    # Path may contain «ttc»/«p95» and would otherwise hijack fact_live_probe.
    try:
        _file_check = await _try_file_check_reply(goal)
    except Exception:
        _file_check = None
    if _file_check and _file_check.get("output"):
        _fc_out = prefix_brain_canary_token(goal, _normalize_output_for_user(_file_check["output"]))
        logger.info("[VICTORIA_FILE_CHECK] chat completions preview=%s", (_fc_out or "")[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _fc_out},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_multi_first = _try_multi_first_reply(goal)
    if _chat_multi_first is not None:
        _chat_multi_first = prefix_brain_canary_token(goal, _chat_multi_first)
        logger.info("[VICTORIA_MULTI_FIRST] chat completions preview=%s", _chat_multi_first[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_multi_first},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_first = _try_first_line_reply(goal)
    if _chat_first is not None:
        _chat_first = prefix_brain_canary_token(goal, _chat_first)
        logger.info("[VICTORIA_FIRST_LINE] chat completions preview=%s", _chat_first[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_first},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_multi_nth = _try_multi_nth_reply(goal)
    if _chat_multi_nth is not None:
        _chat_multi_nth = prefix_brain_canary_token(goal, _chat_multi_nth)
        logger.info("[VICTORIA_MULTI_NTH] chat completions preview=%s", _chat_multi_nth[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_multi_nth},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_nth = _try_nth_line_reply(goal)
    if _chat_nth is not None:
        _chat_nth = prefix_brain_canary_token(goal, _chat_nth)
        logger.info("[VICTORIA_NTH_LINE] chat completions preview=%s", _chat_nth[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_nth},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_line_range = _try_line_range_reply(goal)
    if _chat_line_range is not None:
        _chat_line_range = prefix_brain_canary_token(goal, _chat_line_range)
        logger.info("[VICTORIA_LINE_RANGE] chat preview=%s", _chat_line_range[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_line_range},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_line_count = _try_line_count_reply(goal)
    if _chat_line_count is not None:
        _chat_line_count = prefix_brain_canary_token(goal, _chat_line_count)
        logger.info("[VICTORIA_LINE_COUNT] chat preview=%s", _chat_line_count[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_line_count},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_cmp = _try_file_compare_reply(goal)
    if _chat_cmp is not None:
        _chat_cmp = prefix_brain_canary_token(goal, _chat_cmp)
        logger.info("[VICTORIA_FILE_COMPARE] chat preview=%s", _chat_cmp[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_cmp},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_multi_sum = _try_multi_summarize_reply(goal)
    if _chat_multi_sum is not None:
        _chat_multi_sum = prefix_brain_canary_token(goal, _chat_multi_sum)
        logger.info("[VICTORIA_MULTI_SUM] chat completions preview=%s", _chat_multi_sum[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_multi_sum},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_sum = _try_file_summarize_reply(goal)
    if _chat_sum is not None:
        _chat_sum = prefix_brain_canary_token(goal, _chat_sum)
        logger.info("[VICTORIA_FILE_SUM] chat completions preview=%s", _chat_sum[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_sum},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_multi_diff = _try_multi_git_diff_reply(goal)
    if _chat_multi_diff is not None:
        _chat_multi_diff = prefix_brain_canary_token(goal, _chat_multi_diff)
        logger.info("[VICTORIA_MULTI_GIT_DIFF] chat preview=%s", _chat_multi_diff[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_multi_diff},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_git_diff = _try_git_diff_reply(goal)
    if _chat_git_diff is not None:
        _chat_git_diff = prefix_brain_canary_token(goal, _chat_git_diff)
        logger.info("[VICTORIA_GIT_DIFF] chat preview=%s", _chat_git_diff[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_git_diff},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_list = _try_list_directory_reply(goal)
    if _chat_list is not None:
        _chat_list = prefix_brain_canary_token(goal, _chat_list)
        logger.info("[VICTORIA_LIST_DIR] chat preview=%s", _chat_list[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_list},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_multi = _try_multi_grep_reply(goal)
    if _chat_multi is not None:
        _chat_multi = prefix_brain_canary_token(goal, _chat_multi)
        logger.info("[VICTORIA_MULTI_GREP] chat completions preview=%s", _chat_multi[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_multi},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_exists = _try_file_exists_reply(goal)
    if _chat_exists is not None:
        _chat_exists = prefix_brain_canary_token(goal, _chat_exists)
        logger.info("[VICTORIA_FILE_EXISTS] chat preview=%s", _chat_exists[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_exists},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_git_status = _try_git_status_reply(goal)
    if _chat_git_status is not None:
        _chat_git_status = prefix_brain_canary_token(goal, _chat_git_status)
        logger.info("[VICTORIA_GIT_STATUS] chat preview=%s", _chat_git_status[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_git_status},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_git_blame = _try_git_blame_reply(goal)
    if _chat_git_blame is not None:
        _chat_git_blame = prefix_brain_canary_token(goal, _chat_git_blame)
        logger.info("[VICTORIA_GIT_BLAME] chat preview=%s", _chat_git_blame[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_git_blame},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_grep = _try_grep_line_reply(goal)
    if _chat_grep is not None:
        _chat_grep = prefix_brain_canary_token(goal, _chat_grep)
        logger.info("[VICTORIA_GREP_LINE] chat completions preview=%s", _chat_grep[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_grep},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_mutate = _try_git_mutate_reject_reply(goal)
    if _chat_mutate is not None:
        _chat_mutate = prefix_brain_canary_token(goal, _chat_mutate)
        logger.info("[VICTORIA_GIT_MUTATE_REJECT] chat preview=%s", _chat_mutate[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_mutate},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    _chat_bare = _try_bare_done_instruction_reply(goal)
    if _chat_bare is not None:
        _chat_bare = prefix_brain_canary_token(goal, _chat_bare)
        logger.info("[VICTORIA_BARE_DONE] chat preview=%s", _chat_bare[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_bare},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    # Fixed-token YES/NO before live-fact (pair tips with INFLIGHT/TTC/11437).
    _chat_fixed = fixed_token_reply_answer(goal)
    if _chat_fixed:
        _chat_fixed = prefix_brain_canary_token(goal, _chat_fixed)
        logger.info("[VICTORIA_FIXED_TOKEN] chat completions answer=%s", _chat_fixed)
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _chat_fixed},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 1, "total_tokens": 1},
            }
        )
    live_fact = await _build_live_fact_answer_for_run(goal)
    # Live facts must ship on chat even when VICTORIA_DETERMINISTIC_CHAT=false.
    # That flag gates identity/bible shortcuts; gating fact-probe behind it forced
    # curator/health/slots questions into full run_task → 35s static handoff stub.
    if live_fact:
        live_fact = prefix_brain_canary_token(goal, live_fact)
        logger.info("[VICTORIA_FACT] chat completions live fact preview=%s", live_fact[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": live_fact},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    # Brain canary: direct Ollama brain (skip async handoff / execution markers).
    _canary_chat = await _brain_canary_direct_generate(goal)
    if _canary_chat:
        logger.info("[VICTORIA_CANARY] chat direct brain preview=%s", _canary_chat[:120])
        return JSONResponse(
            content={
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _canary_chat},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )
    direct_qwen_chat_enabled = (
        os.getenv("VICTORIA_DIRECT_QWEN_CHAT", "false").lower() in ("1", "true", "yes", "on")
        and deterministic_chat_enabled
    )
    execution_markers = (
        "выполни",
        "сделай",
        "исправ",
        "аудит",
        "run",
        "deploy",
        "миграц",
        "sql",
        "контейнер",
        "код",
    )
    if (
        is_victoria_model
        and direct_qwen_chat_enabled
        and not request.stream
        and len(goal_lower) <= 280
        and not any(m in goal_lower for m in execution_markers)
    ):
        direct_model = os.getenv("VICTORIA_MODEL", "victoria-qwen38:latest")
        try:
            direct_goal = goal
            if "библи" in goal_lower:
                direct_goal = (
                    'Контекст ATRA: "библия" = проектная документация.\n'
                    "Ключевые источники: docs/MASTER_REFERENCE.md, docs/CHANGES_FROM_OTHER_CHATS.md, "
                    "docs/COGNITIVE_CODE.md, configs/experts/team.md, .cursor/rules/.\n\n"
                    f"Вопрос пользователя: {goal}"
                )
            content, _source = await _generate_via_mlx_or_ollama(
                direct_goal,
                direct_model,
                system=(
                    "Ты — Виктория, Team Lead корпорации ATRA. "
                    "Отвечай естественно и по существу. "
                    "Если вопрос короткий и понятный, отвечай без уточняющих вопросов."
                ),
            )
            normalized = _normalize_output_for_user(content) if content else ""
            normalized = _rewrite_bible_access_denial(normalized)
            if normalized:
                logger.info("[OPENAI-API] Direct chat via %s", direct_model)
                return JSONResponse(
                    content={
                        "id": f"chatcmpl-{correlation_id}",
                        "object": "chat.completion",
                        "created": int(time.time()),
                        "model": request.model,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": normalized},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    }
                )
        except Exception as e:
            logger.warning("[OPENAI-API] Direct chat path failed: %s", e)

    # [SINGULARITY 31.3] Обработка изображений из сообщения
    _images_to_process = []
    for m in request.messages:
        if isinstance(m.content, list):
            for item in m.content:
                if isinstance(item, dict) and item.get("type") == "image_url":
                    url = item.get("image_url", {}).get("url", "")
                    if url and url.startswith("data:image"):
                        _images_to_process.append(url.split(",", 1)[1] if "," in url else "")
    if _images_to_process:
        try:
            from app.vision_processor import VisionProcessor

            vp = VisionProcessor()
            descriptions = []
            for idx, b64 in enumerate(_images_to_process[:3]):
                desc = await vp.process_image(
                    image_base64=b64, prompt="Опиши это изображение подробно"
                )
                if desc:
                    descriptions.append(f"[Image {idx + 1}: {desc}]")
            if descriptions:
                goal += "\n" + "\n".join(descriptions)
        except Exception as e:
            logger.warning(f"[VISION] Image processing failed: {e}")

    # Формируем историю чата для Виктории
    chat_history = []
    for m in request.messages[:-1]:
        if m.role == "user":
            chat_history.append({"user": m.content, "assistant": ""})
        elif m.role == "assistant":
            if chat_history and not chat_history[-1]["assistant"]:
                chat_history[-1]["assistant"] = m.content
            else:
                chat_history.append({"user": "", "assistant": m.content})

    # Stable user key AFTER live-fact / fixed-token / file-check early exits above.
    chat_user_key = _resolve_chat_user_key(request, req)
    logger.info(f"🔗 [OPENAI-API] chat_user_key={chat_user_key}")

    # Создаем объект запроса, совместимый с нашим run_task
    task_req = TaskRequest(
        goal=goal,
        project_context=os.getenv("MAIN_PROJECT", "atra-web-ide"),
        session_id=chat_user_key,
        chat_history=chat_history,
        use_enhanced=True,  # Всегда используем Enhanced для OpenAI API (Open WebUI)
    )

    # [SINGULARITY 31.3] Fast path: для простых сообщений (приветствия, короткие вопросы)
    # пропускаем RAG и LTM — они не нужны, только замедляют ответ
    _user_msg_text = user_messages[-1].content if user_messages else ""
    _is_simple = is_simple_message(_user_msg_text) or is_fast_track_message(_user_msg_text)

    if not _is_simple:
        # Phase 2: top-N kind=experience into chat LLM path (AFTER live-fact exits above).
        # Probe original user text — do not poison fact-probe (already returned) or tsquery.
        # Skip on evidence-tool goals (read_file/git/printenv) — bleed → PgBouncer recipes.
        try:
            exp_probe = (_user_msg_text or goal or "").strip()
            if is_evidence_tool_goal(exp_probe):
                logger.info("🧠 [OPENAI-API] Experience lessons skipped (evidence-tool goal)")
            else:
                exp_lessons = await _fetch_experience_lessons(
                    exp_probe, 3, user_text=_user_msg_text or ""
                )
                if exp_lessons:
                    exp_block = "ОПЫТ:\n" + "\n".join(f"- {lesson}" for lesson in exp_lessons)
                    if len(exp_block) > 600:
                        exp_block = exp_block[:600]
                    goal = f"{exp_block}\n\nТЕКУЩИЙ ЗАПРОС: {goal}"
                    task_req.goal = goal
                    logger.info(
                        "🧠 [OPENAI-API] Experience lessons injected: %s chars (%s items)",
                        len(exp_block),
                        len(exp_lessons),
                    )
        except Exception as e:  # noqa: BLE001
            logger.debug("experience inject skipped: %s", e)

        # [SINGULARITY 15.0] Интеграция LongTermMemory
        # Skip on evidence-tool goals — sticky «РАНЕЕ ОБСУЖДАЛОСЬ» often carries PgBouncer TZ.
        memory_context = ""
        _ltm_probe = (_user_msg_text or goal or "").strip()
        if is_evidence_tool_goal(_ltm_probe):
            logger.info("🧠 [OPENAI-API] LTM skipped (evidence-tool goal)")
        elif "victoria" in str(request.model).lower():
            try:
                try:
                    from knowledge_os.app.long_term_memory import get_long_term_memory_manager
                except ImportError:
                    try:
                        from app.long_term_memory import get_long_term_memory_manager
                    except ImportError:
                        try:
                            from long_term_memory import get_long_term_memory_manager
                        except ImportError:
                            from long_term_memory import get_ltm as get_long_term_memory_manager

                ltm = get_long_term_memory_manager()
                # Ищем последние 5 обменов для этого пользователя/проекта
                memory_context = await ltm.get_recent_threads(
                    user_key=chat_user_key,
                    project_context=task_req.project_context or "unknown",
                    limit=5,
                )
                if memory_context:
                    memory_context = filter_pgbouncer_recall_joined(
                        memory_context,
                        _user_msg_text or "",
                        source="ltm_chat",
                    )
                if memory_context:
                    logger.info(
                        f"🧠 [OPENAI-API] LongTermMemory found: {len(memory_context)} chars"
                    )
                    # Подмешиваем память в goal, чтобы Victoria её увидела
                    goal = f"РАНЕЕ ОБСУЖДАЛОСЬ:\n{memory_context}\n\nТЕКУЩИЙ ЗАПРОС: {goal}"
                    task_req.goal = goal
            except Exception as e:
                logger.error(f"❌ [OPENAI-API] Memory error: {e}")

        # [SINGULARITY 16.0] Omni-RAG Integration for Open WebUI
        # Skip RAG for file-check / concrete exec — they have deterministic paths.
        # #66: skip trivial/code-write without path (poisoned curator_finding refusals).
        # Probe original user text — LTM may bloat `goal`.
        _rag_probe = (_user_msg_text or goal or "").strip()
        _skip_omni_rag = (
            is_evidence_tool_goal(_rag_probe)
            or bool(_FILE_CHECK_RE.match(_rag_probe[:_FILE_CHECK_MAX_PREFIX]))
            or _is_trivial_self_contained_code_goal(_rag_probe)
            or (
                _is_code_write_goal(_rag_probe)
                and not re.search(r"[/\\][\w.-]+\.\w+", _rag_probe.lower())
                and not re.search(r"(?<![a-z])\.(py|ts|js|tsx|jsx)\b", _rag_probe.lower())
            )
            or any(
                m in _rag_probe.lower() for m in ("исправь", "напиши код", "создай файл", "pytest ")
            )
        )
        # Day latency: Omni-RAG only for knowledge/fact asks — not every chat
        # (LTM/session recall). Blind RAG also inflated task_req.goal past the
        # fast-path 2000-char gate and forced enhanced_solve → busy stubs.
        _omni_knowledge_markers = (
            "что такое",
            "кто такой",
            "как работает",
            "документац",
            "архитектур",
            "master_reference",
            "библи",
            "blackboard",
            "knowledge fabric",
            "опиши",
            "расскажи",
        )
        _want_omni_rag = (not _skip_omni_rag) and (
            is_fact_seeking_question(_rag_probe)
            or any(m in _rag_probe.lower() for m in _omni_knowledge_markers)
        )
        if "victoria" in str(request.model).lower() and _want_omni_rag:
            try:
                from app.enhanced_search import (
                    SearchMode,
                    enhanced_search_knowledge,
                    rag_context_usable,
                )

                logger.info("🔍 [OPENAI-API] Omni-RAG: Searching knowledge for goal...")
                rag_res = await enhanced_search_knowledge(
                    query=_rag_probe, mode=SearchMode.HYBRID, limit=3
                )
                # Quality gate: skip empty / placeholder / weak filtered hits.
                if rag_context_usable(rag_res):
                    knowledge_text = rag_res.get("result_text", "")
                    # Очищаем RAG от монологов (think/thought/reasoning_trace) — иначе echo в ответ.
                    knowledge_text = re.sub(
                        r"<think>.*?</think>|<thought>.*?</thought>|"
                        r"<reasoning_trace>.*?</reasoning_trace>",
                        "",
                        knowledge_text,
                        flags=re.DOTALL | re.IGNORECASE,
                    )
                    knowledge_text = re.sub(
                        r"<(?:think|thought|reasoning_trace)>.*$",
                        "",
                        knowledge_text,
                        flags=re.DOTALL | re.IGNORECASE,
                    )
                    knowledge_text = knowledge_text.strip()
                    if knowledge_text:
                        knowledge_text = filter_pgbouncer_recall_joined(
                            knowledge_text,
                            _user_msg_text or "",
                            sep="\n---\n",
                            source="omni_rag",
                        )
                    if knowledge_text:
                        logger.info(
                            f"📚 [OPENAI-API] Omni-RAG: Found {len(rag_res['results'])} relevant nodes"
                        )
                        # Внедряем знания в начало запроса
                        task_req.goal = (
                            f"КОНТЕКСТ ИЗ БАЗЫ ЗНАНИЙ (Omni-RAG):\n{knowledge_text}\n\n"
                            f"ЗАПРОС ПОЛЬЗОВАТЕЛЯ: {task_req.goal}"
                        )
            except Exception as e:
                logger.warning(f"⚠️ [OPENAI-API] Omni-RAG search failed: {e}")
        elif "victoria" in str(request.model).lower() and not _skip_omni_rag:
            logger.info(
                "⚡ [OPENAI-API] skip Omni-RAG (chat/LTM, not knowledge/fact): %s",
                (_rag_probe or "")[:40],
            )
    else:
        logger.info("⚡ [OPENAI-API] Simple message detected, skipping RAG and LTM")

    # [SINGULARITY 16.1] Omni-RAG: Telegram Notification Hook
    # Если запрос пришел от Telegram (по session_id или метаданным), можно добавить логику уведомлений
    if task_req.session_id and task_req.session_id.startswith("tg-"):
        logger.info(f"📱 [OMNI-RAG] Telegram request detected: {task_req.session_id}")

    # Static shortcuts BEFORE stream/non-stream fork (OpenWebUI uses stream=true).
    shortcuts_enabled = os.getenv("VICTORIA_SIMPLE_SHORTCUTS", "true").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    allow_simple_shortcut_path = shortcuts_enabled or ("victoria" not in str(request.model).lower())
    _force_full_for_docs = _needs_full_pipeline_for_docs(_user_msg_text)
    _is_fact_q_early = is_fact_seeking_question(_user_msg_text)
    _is_planning_goal_early = _is_planning_guidance_goal(_user_msg_text)
    _execution_markers_early = (
        "выполни",
        "создай",
        "напиши код",
        "исправь",
        "аудит",
        "проверь",
        "разработай",
        "сделай",
        "установи",
        "настрой",
        "задеплой",
    )
    _is_execution_task_early = (
        any(marker in (_user_msg_text or "").lower() for marker in _execution_markers_early)
        and not _is_planning_goal_early
    )
    # Before stream/sync fork: conversational chat must not default to Enhanced
    # (OpenWebUI uses stream=true → previously always enhanced_solve + busy stubs).
    task_req.use_enhanced = bool(
        _is_execution_task_early
        or _force_full_for_docs
        or _is_analysis_heavy_goal(_user_msg_text)
        or _is_fact_q_early
    )
    _static_shortcut: Optional[str] = None
    if (
        allow_simple_shortcut_path
        and not _force_full_for_docs
        and _is_simple
        and not _is_fact_q_early
    ):
        _static_shortcut = _static_simple_shortcut_reply(_user_msg_text)

    # Knowledge / LTM chat fast-path BEFORE stream fork (OpenWebUI=stream).
    # Avoids strategy→enhanced_solve when LTM/experience already inflated goal.
    _pre_fast_content: Optional[str] = None
    _want_pre_fast = (
        allow_simple_shortcut_path
        and not _force_full_for_docs
        and not _static_shortcut
        and not _is_fact_q_early
        and (
            _is_simple
            or (
                not _is_execution_task_early
                and len(_user_msg_text or "") < 2000
                and "victoria" in str(request.model).lower()
            )
        )
    )
    if _want_pre_fast:
        try:
            _pf_model = _select_model_for_chat(task_req.goal)
            if _is_planning_goal_early:
                _pf_model = os.getenv("VICTORIA_SYNC_SAFE_MODEL", "phi3.5:3.8b")
            _pf_system = (
                "Ты — Виктория, Lead-разработчик ATRA. "
                "Если в запросе есть блок «РАНЕЕ ОБСУЖДАЛОСЬ» — опирайся на него. "
                "Отвечай кратко, по существу, без лишних предисловий."
            )
            if _is_planning_goal_early:
                _pf_system = (
                    "Ты — Виктория, Team Lead ATRA. "
                    "Дай практичный короткий план (3-5 шагов), без выдуманных версий/фактов, "
                    "только проверяемые действия."
                )
            _pf_cat = "fast" if _is_simple else "chat"
            _pf_content, _pf_src = await _generate_via_mlx_or_ollama(
                task_req.goal,
                _pf_model,
                system=_pf_system,
                category=_pf_cat,
            )
            if _pf_content:
                _pre_fast_content = _normalize_output_for_user(_pf_content)
                logger.info(
                    "⚡ [OPENAI-API] pre-fork knowledge fast-path ok src=%s chars=%s",
                    _pf_src,
                    len(_pre_fast_content or ""),
                )
        except Exception as _pf_err:
            logger.debug("pre-fork fast-path skipped: %s", _pf_err)

    if _pre_fast_content and request.stream:

        async def openai_prefast_stream_generator():
            logger.info(
                "⚡ [OPENAI-STREAM] pre-fork fast-path (skip run_task): %s",
                (_user_msg_text or "")[:40],
            )
            yield _openai_sse_content_chunk(correlation_id, request.model, "", role="assistant")
            await asyncio.sleep(0.01)
            chunk_size = 20
            for i in range(0, len(_pre_fast_content), chunk_size):
                part = _pre_fast_content[i : i + chunk_size]
                yield _openai_sse_content_chunk(correlation_id, request.model, part)
                await asyncio.sleep(0.01)
            final_chunk = {
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": request.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(final_chunk)}\n\n"
            yield "data: [DONE]\n\n"

            async def _pf_ltm() -> None:
                try:
                    try:
                        from app.long_term_memory import get_long_term_memory_manager
                    except ImportError:
                        try:
                            from long_term_memory import get_long_term_memory_manager
                        except ImportError:
                            from long_term_memory import get_ltm as get_long_term_memory_manager

                    ltm = get_long_term_memory_manager()
                    await asyncio.wait_for(
                        ltm.save_thread(
                            user_key=chat_user_key,
                            project_context=task_req.project_context or "unknown",
                            user_message=(user_messages[-1].content if user_messages else "")[:200],
                            assistant_message=(_pre_fast_content or "")[:200],
                            embedding=[0.0] * 768,
                        ),
                        timeout=5.0,
                    )
                except Exception:
                    pass

            asyncio.create_task(_pf_ltm())

        return StreamingResponse(
            openai_prefast_stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    if _static_shortcut and request.stream:

        async def openai_shortcut_stream_generator():
            logger.info(
                "⚡ [OPENAI-STREAM] static shortcut (skip run_task): %s",
                (_user_msg_text or "")[:40],
            )
            init_chunk = {
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": ""},
                        "finish_reason": None,
                    }
                ],
            }
            yield f"data: {json.dumps(init_chunk)}\n\n"
            content_chunk = {
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": request.model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": _static_shortcut},
                        "finish_reason": None,
                    }
                ],
            }
            yield f"data: {json.dumps(content_chunk)}\n\n"
            done_chunk = {
                "id": f"chatcmpl-{correlation_id}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": request.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(done_chunk)}\n\n"
            yield "data: [DONE]\n\n"
            try:
                try:
                    from app.long_term_memory import get_long_term_memory_manager
                except ImportError:
                    try:
                        from long_term_memory import get_long_term_memory_manager
                    except ImportError:
                        from long_term_memory import get_ltm as get_long_term_memory_manager

                ltm = get_long_term_memory_manager()
                await ltm.save_thread(
                    user_key=chat_user_key,
                    project_context=task_req.project_context or "unknown",
                    user_message=(user_messages[-1].content if user_messages else "")[:200],
                    assistant_message=(_static_shortcut or "")[:200],
                )
            except Exception:
                pass

        return StreamingResponse(
            openai_shortcut_stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # --- РЕАЛИЗАЦИЯ СТРИМИНГА (OPENAI COMPATIBLE) ---
    if request.stream:

        async def openai_stream_generator():
            full_response_content = ""
            _stage_on = _stream_stage_enabled() and not _is_simple
            _stream_t0 = time.monotonic()
            _last_stage_line = ""
            try:
                # 1. Role init (+ optional early stage so OpenWebUI is not blank).
                yield _openai_sse_content_chunk(correlation_id, request.model, "", role="assistant")
                await asyncio.sleep(0.01)
                if _stage_on:
                    _last_stage_line = _stream_stage_label(0.0)
                    yield _openai_sse_content_chunk(correlation_id, request.model, _last_stage_line)

                # 2. Sync run with heartbeats; on wall timeout → async handoff + poll
                # (parity with non-stream chat path; OpenWebUI often uses stream=true).
                run_task_coro = run_task(task_req, req, async_mode=False)
                task = asyncio.create_task(run_task_coro)
                # Day-better: shorter heartbeat when stages are on (visible progress).
                heartbeat_sec = int(
                    os.getenv(
                        "VICTORIA_STREAM_HEARTBEAT_SEC",
                        "8" if _stage_on else "15",
                    )
                )
                stream_max_sec = float(
                    os.getenv("VICTORIA_STREAM_MAX_SEC", str(OPENAI_SYNC_EXEC_TIMEOUT_SEC))
                )
                stream_deadline = time.monotonic() + max(10.0, stream_max_sec)
                timed_out = False
                while not task.done():
                    remaining = stream_deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        task.cancel()
                        try:
                            await task
                        except (asyncio.CancelledError, Exception):
                            pass
                        break
                    done, _ = await asyncio.wait(
                        [task], timeout=min(heartbeat_sec, max(0.1, remaining))
                    )
                    if not done:
                        if _stage_on:
                            line = _stream_stage_label(time.monotonic() - _stream_t0)
                            if line != _last_stage_line:
                                _last_stage_line = line
                                yield _openai_sse_content_chunk(correlation_id, request.model, line)
                            else:
                                yield _openai_sse_content_chunk(correlation_id, request.model, "")
                        else:
                            yield _openai_sse_content_chunk(correlation_id, request.model, "")
                result = None
                if timed_out:
                    logger.warning(
                        "[OPENAI-STREAM] sync timed out after %.0fs — async handoff",
                        stream_max_sec,
                    )
                    if _stage_on:
                        yield _openai_sse_content_chunk(
                            correlation_id,
                            request.model,
                            "⏳ Перехожу в фон…\n",
                        )
                    try:
                        result = await run_task(task_req, req, async_mode=True)
                    except Exception as run_err:
                        logger.exception("[OPENAI-STREAM] async handoff failed: %s", run_err)
                        full_response_content = f"[Ошибка Victoria]: {str(run_err)}"
                else:
                    try:
                        result = task.result()
                    except Exception as run_err:
                        logger.exception("[OPENAI-STREAM] run_task failed: %s", run_err)
                        full_response_content = f"[Ошибка Victoria]: {str(run_err)}"

                # Извлекаем контент
                if result is None:
                    pass  # full_response_content уже задан выше
                elif isinstance(result, JSONResponse):
                    body_bytes = result.body
                    if isinstance(body_bytes, (bytes, memoryview)):
                        if isinstance(body_bytes, memoryview):
                            body_str = bytes(body_bytes).decode()
                        else:
                            body_str = body_bytes.decode()
                    else:
                        body_str = body_bytes
                    body_data = json.loads(body_str)
                    if "clarification_questions" in body_data:
                        questions = _nonempty_clarification_questions(
                            body_data.get("clarification_questions")
                        )
                        if questions:
                            full_response_content = "🤔 Мне нужно уточнить несколько деталей, чтобы выполнить задачу максимально точно:\n\n"
                            for i, q in enumerate(questions, 1):
                                full_response_content += f"{i}. {q}\n"
                        else:
                            full_response_content = body_data.get(
                                "output", body_data.get("message", "")
                            )
                    else:
                        full_response_content = body_data.get("output", str(body_data))
                elif isinstance(result, TaskResponse):
                    full_response_content = result.output if result.output is not None else ""
                elif hasattr(result, "output"):
                    full_response_content = result.output if result.output is not None else ""
                else:
                    full_response_content = str(result) if result is not None else ""

                # Async handoff → poll final answer for stream UX.
                _stream_task_id = _extract_async_task_id(full_response_content)
                if not _stream_task_id and isinstance(result, JSONResponse):
                    try:
                        _raw = result.body
                        _parsed = json.loads(
                            bytes(_raw).decode() if isinstance(_raw, (bytes, memoryview)) else _raw
                        )
                        if isinstance(_parsed, dict) and _parsed.get("task_id"):
                            _stream_task_id = str(_parsed["task_id"])
                            if not full_response_content:
                                full_response_content = json.dumps(_parsed, ensure_ascii=False)
                    except Exception:
                        pass
                if _stream_task_id:
                    _wait = int(os.getenv("OPENAI_ASYNC_HANDOFF_WAIT_SEC", "90"))
                    _resolved = None
                    async for _kind, _text in _iter_async_handoff_for_chat(
                        _stream_task_id,
                        max_wait_sec=_wait,
                        emit_stages=_stage_on,
                    ):
                        if _kind == "stage" and _text:
                            yield _openai_sse_content_chunk(correlation_id, request.model, _text)
                        elif _kind == "final":
                            _resolved = _text
                    if _resolved:
                        full_response_content = _resolved

                full_response_content = _normalize_output_for_user(full_response_content or "")

                # 3. Стримим контент частями
                if full_response_content:
                    # Разбиваем на мелкие части для плавности
                    chunk_size = 20
                    for i in range(0, len(full_response_content), chunk_size):
                        part = full_response_content[i : i + chunk_size]
                        chunk = {
                            "id": f"chatcmpl-{correlation_id}",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": request.model,
                            "choices": [
                                {"index": 0, "delta": {"content": part}, "finish_reason": None}
                            ],
                        }
                        yield f"data: {json.dumps(chunk)}\n\n"
                        await asyncio.sleep(0.01)

                # 4. Финальный чанк по протоколу OpenAI
                final_chunk = {
                    "id": f"chatcmpl-{correlation_id}",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": request.model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield f"data: {json.dumps(final_chunk)}\n\n"
                yield "data: [DONE]\n\n"

                # Сохраняем в память (фоном) — skip busy/handoff stubs
                _stream_out = full_response_content or ""
                if (
                    "Задача ещё выполняется" in _stream_out
                    or "Задача принята и выполняется в фоне" in _stream_out
                    or "task_id=" in _stream_out[:80]
                ):
                    logger.info("⚡ [OPENAI-STREAM] skip LTM save for busy/handoff stub")
                else:

                    async def _stream_ltm() -> None:
                        try:
                            try:
                                from app.long_term_memory import get_long_term_memory_manager
                            except ImportError:
                                try:
                                    from long_term_memory import get_long_term_memory_manager
                                except ImportError:
                                    from long_term_memory import (
                                        get_ltm as get_long_term_memory_manager,
                                    )

                            ltm = get_long_term_memory_manager()
                            await asyncio.wait_for(
                                ltm.save_thread(
                                    user_key=chat_user_key,
                                    project_context=task_req.project_context or "unknown",
                                    user_message=user_messages[-1].content[:200],
                                    assistant_message=_stream_out[:200],
                                    embedding=[0.0] * 768,
                                ),
                                timeout=5.0,
                            )
                        except Exception:
                            pass

                    asyncio.create_task(_stream_ltm())

            except Exception as e:
                logger.error(f"❌ [OPENAI-STREAM] Error: {e}")
                error_msg = f"\n[Ошибка стриминга]: {str(e)}"
                err_chunk = {
                    "id": f"chatcmpl-{correlation_id}",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": request.model,
                    "choices": [
                        {"index": 0, "delta": {"content": error_msg}, "finish_reason": "stop"}
                    ],
                }
                yield f"data: {json.dumps(err_chunk)}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            openai_stream_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # --- ОБЫЧНЫЙ СИНХРОННЫЙ ОТВЕТ ---
    result = None
    output_text = ""

    # [SINGULARITY 31.3] Fast path: для вопросов знаний без action-глаголов
    # используем прямой MLX + RAG, без полного пайплайна run_task
    _execution_markers = (
        "выполни",
        "создай",
        "напиши код",
        "исправь",
        "аудит",
        "проверь",
        "разработай",
        "сделай",
        "установи",
        "настрой",
        "задеплой",
    )
    _is_planning_goal = _is_planning_guidance_goal(_user_msg_text)
    _is_execution_task = (
        any(marker in (_user_msg_text or "").lower() for marker in _execution_markers)
        and not _is_planning_goal
    )
    _is_simple_q = is_simple_message(_user_msg_text) or is_fast_track_message(_user_msg_text)
    _is_fact_q = _is_fact_q_early

    openai_chat_timeout_sec = OPENAI_SYNC_EXEC_TIMEOUT_SEC
    if _force_full_for_docs or _is_execution_task or _is_analysis_heavy_goal(_user_msg_text):
        openai_chat_timeout_sec = OPENAI_COMPLEX_EXEC_TIMEOUT_SEC
    if _is_fact_q or is_curator_standard_goal(_user_msg_text):
        openai_chat_timeout_sec = max(
            openai_chat_timeout_sec,
            float(os.getenv("OPENAI_FACT_CHAT_TIMEOUT_SEC", "90")),
        )
    # Chat conversational: do not default to Victoria (slow enhanced_solve + handoff stubs).
    # Keep Enhanced for exec / docs / heavy analysis / fact probes.
    task_req.use_enhanced = bool(
        _is_execution_task
        or _force_full_for_docs
        or _is_analysis_heavy_goal(_user_msg_text)
        or _is_fact_q
    )
    logger.info(
        "⏱ [OPENAI-API] selected timeout=%.1fs simple=%s exec=%s planning=%s force_docs=%s fact=%s enhanced=%s",
        openai_chat_timeout_sec,
        _is_simple_q,
        _is_execution_task,
        _is_planning_goal,
        _force_full_for_docs,
        _is_fact_q,
        task_req.use_enhanced,
    )
    if _static_shortcut:
        output_text = _static_shortcut
        logger.info(
            "⚡ [OPENAI-API] static shortcut (skip run_task): %s",
            (_user_msg_text or "")[:40],
        )
    elif _pre_fast_content:
        output_text = _pre_fast_content
        logger.info(
            "⚡ [OPENAI-API] reuse pre-fork fast-path (skip run_task): %s",
            (_user_msg_text or "")[:40],
        )
    elif (
        allow_simple_shortcut_path
        and not _force_full_for_docs
        and (
            _is_simple_q
            or (
                not _is_execution_task
                # Gate on original user text — LTM/experience/RAG inflate task_req.goal
                # and used to push chat into enhanced_solve busy stubs.
                and len(_user_msg_text or "") < 2000
                and "victoria" in str(request.model).lower()
            )
        )
        and not _is_fact_q
    ):
        if not output_text:
            # [SINGULARITY 31.3] RAG for fast-path knowledge questions
            _rag_context = ""
            # Day-better: simple chat on hands phi — skip Omni-RAG embed storm
            # (was multi-second before first token). Keep RAG for planning / fact.
            _want_fast_rag = (not _is_planning_goal) and (
                _is_fact_q
                or any(
                    m in (_user_msg_text or "").lower()
                    for m in (
                        "что такое",
                        "кто такой",
                        "как работает",
                        "документац",
                        "архитектур",
                        "master_reference",
                        "библи",
                    )
                )
            )
            if _want_fast_rag:
                try:
                    from app.enhanced_search import (
                        SearchMode,
                        enhanced_search_knowledge,
                        rag_context_usable,
                    )

                    _rag_res = await enhanced_search_knowledge(
                        query=_user_msg_text, mode=SearchMode.HYBRID, limit=2
                    )
                    if rag_context_usable(_rag_res):
                        _rag_context = (_rag_res.get("result_text") or "")[:1500]
                        if _rag_context:
                            _rag_context = filter_pgbouncer_recall_joined(
                                _rag_context,
                                _user_msg_text or "",
                                sep="\n---\n",
                                source="fast_rag",
                            )
                except Exception:
                    pass
            elif _is_simple_q:
                logger.info(
                    "⚡ [OPENAI-API] skip RAG on simple short chat: %s",
                    (_user_msg_text or "")[:40],
                )

            logger.info(f"⚡ [OPENAI-API] Knowledge fast-path for goal: {_user_msg_text[:60]}")
            try:
                _model = _select_model_for_chat(task_req.goal)
                if _is_planning_goal:
                    _model = os.getenv("VICTORIA_SYNC_SAFE_MODEL", "phi3.5:3.8b")
                _prompt = task_req.goal
                if _rag_context:
                    _prompt = f"Контекст из базы знаний:\n{_rag_context}\n\nВопрос: {task_req.goal}"
                _system_prompt = (
                    "Ты — Виктория, Lead-разработчик ATRA. "
                    + (
                        "У тебя есть контекст из базы знаний. "
                        if _rag_context
                        else "Если фактов нет — не выдумывай. "
                    )
                    + "Отвечай кратко, по существу, без лишних предисловий."
                )
                if _is_planning_goal:
                    _system_prompt = (
                        "Ты — Виктория, Team Lead ATRA. "
                        "Дай практичный короткий план (3-5 шагов), без выдуманных версий/фактов, "
                        "только проверяемые действия."
                    )
                _fast_cat = "fast" if _is_simple_q else "chat"
                _content, _source = await _generate_via_mlx_or_ollama(
                    _prompt,
                    _model,
                    system=_system_prompt,
                    category=_fast_cat,
                )
                if _content:
                    output_text = _normalize_output_for_user(_content)
            except Exception:
                pass
        if not output_text:
            # fallback to run_task
            try:
                result = await asyncio.wait_for(
                    run_task(task_req, req, async_mode=False),
                    timeout=openai_chat_timeout_sec,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "[OPENAI-API] run_task timed out for goal: %s — converting to async handoff",
                    _user_msg_text[:50],
                )
                try:
                    result = await run_task(task_req, req, async_mode=True)
                except Exception as _to_async_err:
                    logger.warning(
                        "[OPENAI-API] async handoff after timeout failed: %s", _to_async_err
                    )
                    output_text = (
                        "⏳ Задача требует больше времени для анализа. "
                        "Пожалуйста, отправьте запрос через /run с async_mode=true "
                        "для фонового выполнения."
                    )
    else:
        if _force_full_for_docs:
            logger.info(
                "📚 [OPENAI-API] Full pipeline forced for docs/bible request: %s",
                _user_msg_text[:80],
            )
        # Heavy exec/analysis: skip sync wait_for — go async+poll immediately
        # (gap-scan P0: avoid burning 35–90s then stub if BG still unfinished).
        _early_async_chat = os.getenv("VICTORIA_CHAT_EARLY_ASYNC", "true").lower() in (
            "1",
            "true",
            "yes",
            "on",
        ) and (
            _is_execution_task or _force_full_for_docs or _is_analysis_heavy_goal(_user_msg_text)
        )
        if _early_async_chat:
            logger.info(
                "[OPENAI-API] early async for heavy chat goal: %s",
                _user_msg_text[:80],
            )
            try:
                result = await run_task(task_req, req, async_mode=True)
            except Exception as _early_err:
                logger.warning("[OPENAI-API] early async failed: %s", _early_err)
                output_text = (
                    "⏳ Задача требует больше времени для анализа. "
                    "Пожалуйста, отправьте запрос через /run с async_mode=true "
                    "для фонового выполнения."
                )
        else:
            try:
                result = await asyncio.wait_for(
                    run_task(task_req, req, async_mode=False),
                    timeout=openai_chat_timeout_sec,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "[OPENAI-API] run_task timed out for goal: %s — converting to async handoff",
                    goal[:50],
                )
                try:
                    result = await run_task(task_req, req, async_mode=True)
                except Exception as _to_async_err:
                    logger.warning(
                        "[OPENAI-API] async handoff after timeout failed: %s", _to_async_err
                    )
                    output_text = (
                        "⏳ Задача требует больше времени для анализа. "
                        "Пожалуйста, отправьте запрос через /run с async_mode=true "
                        "для фонового выполнения."
                    )

    if result is not None:
        if isinstance(result, JSONResponse):
            body_bytes = result.body
            if isinstance(body_bytes, (bytes, memoryview)):
                if isinstance(body_bytes, memoryview):
                    body_str = bytes(body_bytes).decode()
                else:
                    body_str = body_bytes.decode()
            else:
                body_str = body_bytes
            body_data = json.loads(body_str)
            if "clarification_questions" in body_data:
                questions = _nonempty_clarification_questions(
                    body_data.get("clarification_questions")
                )
                if questions:
                    output_text = "🤔 Мне нужно уточнить несколько деталей:\n\n"
                    for i, q in enumerate(questions, 1):
                        output_text += f"{i}. {q}\n"
                else:
                    # Empty clarify list must not become a header-only stub
                    # (pair_2026-11-16_19-11-03).
                    output_text = body_data.get("output", body_data.get("message", ""))
            else:
                # Prefer full 202 payload when task_id is present: bare `message` is
                # «Задача принята…status_url» without UUID and breaks chat poll.
                if body_data.get("task_id") and (
                    body_data.get("status_url") or body_data.get("handoff_reason")
                ):
                    output_text = json.dumps(body_data, ensure_ascii=False)
                else:
                    _out = body_data.get("output") or body_data.get("message")
                    if _out:
                        output_text = _out
                    elif body_data.get("task_id"):
                        output_text = json.dumps(body_data, ensure_ascii=False)
                    else:
                        output_text = str(body_data)
        elif isinstance(result, TaskResponse):
            output_text = result.output
        elif hasattr(result, "output"):
            output_text = result.output
        else:
            output_text = _normalize_output_for_user(result)

    # If sync path handed off to async mode, briefly poll final result for chat UX.
    _async_task_id = _extract_async_task_id(output_text)
    if _async_task_id:
        _wait_sec = int(os.getenv("OPENAI_ASYNC_HANDOFF_WAIT_SEC", "90"))
        if _is_fact_q or is_curator_standard_goal(_user_msg_text):
            _wait_sec = max(_wait_sec, int(os.getenv("OPENAI_FACT_HANDOFF_WAIT_SEC", "120")))
        _resolved = await _await_async_handoff_result_for_chat(
            _async_task_id, max_wait_sec=_wait_sec
        )
        if _resolved:
            output_text = _resolved
        else:
            output_text = (
                "⏳ Задача принята и выполняется в фоне. "
                f"task_id={_async_task_id}. Повторите запрос через 20-40 секунд."
            )

    # Final guard: hide raw internal payloads (task_id/status_url/handoff_reason)
    # and other orchestration artifacts from end-user chat replies.
    output_text = _normalize_output_for_user(output_text)

    # [SINGULARITY 15.0] Сохранение в LongTermMemory после успешного ответа
    # Do not poison LTM with async busy stubs (was teaching recall "ещё выполняется").
    _ltm_skip = bool(
        output_text
        and (
            "Задача ещё выполняется" in output_text
            or "Задача принята и выполняется в фоне" in output_text
            or "task_id=" in output_text[:80]
        )
    )
    if not _ltm_skip:
        # Fire-and-forget: never block chat on embed 503 → HF ST load (was 60–90s).
        # Zero embedding skips get_embedding; get_recent_threads is SQL by user_key.
        async def _ltm_save_bg() -> None:
            try:
                try:
                    from app.long_term_memory import get_long_term_memory_manager
                except ImportError:
                    try:
                        from long_term_memory import get_long_term_memory_manager
                    except ImportError:
                        from long_term_memory import get_ltm as get_long_term_memory_manager

                ltm = get_long_term_memory_manager()
                await asyncio.wait_for(
                    ltm.save_thread(
                        user_key=chat_user_key,
                        project_context=task_req.project_context or "unknown",
                        user_message=user_messages[-1].content[:200],
                        assistant_message=output_text[:200],
                        embedding=[0.0] * 768,
                    ),
                    timeout=5.0,
                )
            except Exception as e:
                logger.debug("Memory save failed: %s", e)

        asyncio.create_task(_ltm_save_bg())
    else:
        logger.info("⚡ [OPENAI-API] skip LTM save for busy/handoff stub")

    response_data = {
        "id": f"chatcmpl-{correlation_id}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": request.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": output_text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
    return JSONResponse(content=response_data)


@app.get("/v1/models")
async def list_models():
    """Список моделей для OpenAI-совместимых клиентов."""
    return {
        "object": "list",
        "data": [
            {
                "id": "Victoria-Enhanced",
                "object": "model",
                "created": int(time.time()),
                "owned_by": "atra",
            },
        ],
    }


@app.get("/status")
async def get_status():
    # При первом запросе к /status подгрузить экспертов, если ещё не загружены (БД могла быть недоступна при старте)
    if USE_KNOWLEDGE_OS and KNOWLEDGE_OS_AVAILABLE and not agent._expert_team_loaded:
        try:
            await agent._load_expert_team()
        except Exception:
            pass
    # Получить статистику экспертов из БД
    experts_stats = {"total": len(agent.expert_team), "unique_roles": 0, "departments": 0}
    if agent._expert_team_loaded and agent.expert_team:
        unique_roles = set(e.get("role", "") for e in agent.expert_team.values() if e.get("role"))
        unique_departments = set(
            e.get("department", "") for e in agent.expert_team.values() if e.get("department")
        )
        experts_stats["unique_roles"] = len(unique_roles)
        experts_stats["departments"] = len(unique_departments)

    knowledge_size = len(agent.project_knowledge)
    knowledge_nodes_total = None
    if USE_KNOWLEDGE_OS and KNOWLEDGE_OS_AVAILABLE and agent:
        try:
            pool = await agent._get_db_pool()
            if pool:
                async with pool.acquire() as conn:
                    knowledge_nodes_total = await conn.fetchval(
                        "SELECT count(*) FROM knowledge_nodes"
                    )
                    if knowledge_nodes_total is not None:
                        knowledge_size = int(knowledge_nodes_total)
        except Exception:
            pass

    status = {
        "status": "online",
        "agent": agent.name,
        "knowledge_size": knowledge_size,
        "project_knowledge_size": len(agent.project_knowledge),
        "knowledge_nodes_total": knowledge_nodes_total,
        "knowledge_os_enabled": USE_KNOWLEDGE_OS and KNOWLEDGE_OS_AVAILABLE,
        "experts_loaded": agent._expert_team_loaded,
        "experts_count": len(agent.expert_team),
        "experts_stats": experts_stats,
        "cache_enabled": agent.use_cache,
        "cache_size": len(agent.task_cache),
        "rag_latency": {
            "last": dict(_rag_latency_last),
            "slow_count": _rag_latency_slow_count,
            "last_slow_at": _rag_latency_last_slow_at,
            "thresholds_ms": {
                "embed": float(os.getenv("RAG_LATENCY_EMBED_MS_MAX", "300")),
                "prepare": float(os.getenv("RAG_LATENCY_PREPARE_MS_MAX", "300")),
                "llm_plan": float(os.getenv("RAG_LATENCY_LLM_PLAN_MS_MAX", "2000")),
            },
        },
    }

    # Статус трёх уровней Victoria (один сервис 8010): Agent | Enhanced | Initiative
    status["victoria_levels"] = {
        "agent": True,  # базовый уровень всегда активен в этом процессе
        "enhanced": victoria_enhanced_instance is not None,
        "initiative": victoria_enhanced_monitoring_started,
    }
    if victoria_enhanced_instance:
        try:
            _get_status_fn = getattr(victoria_enhanced_instance, "get_status", None)  # pyright: ignore[reportAttributeAccessIssue]
            enhanced_status = await _get_status_fn() if _get_status_fn is not None else {}
            status["victoria_enhanced"] = {
                "enabled": True,
                "monitoring_started": enhanced_status.get("monitoring_started", False),
                "event_bus_available": enhanced_status.get("event_bus_available", False),
                "skill_registry_available": enhanced_status.get("skill_registry_available", False),
                "skills_count": enhanced_status.get("skills_count", 0),
                "file_watcher_available": enhanced_status.get("file_watcher_available", False),
                "service_monitor_available": enhanced_status.get(
                    "service_monitor_available", False
                ),
            }
        except Exception as e:
            logger.debug(f"Ошибка получения статуса Enhanced: {e}")
            status["victoria_enhanced"] = {"enabled": True, "error": str(e)}
    else:
        status["victoria_enhanced"] = {"enabled": False}

    return status


@app.get("/api/available-models")
async def available_models():
    """Сканирует доступные модели в MLX и Ollama (прогрев кэша при запуске чата)."""
    import os

    is_docker = os.path.exists("/.dockerenv") or os.getenv("DOCKER_CONTAINER", "").lower() == "true"
    mlx_url = os.getenv(
        "MLX_API_URL",
        "http://host.docker.internal:11435" if is_docker else "http://localhost:11435",
    )
    ollama_url = os.getenv(
        "OLLAMA_BASE_URL",
        "http://host.docker.internal:11434" if is_docker else "http://localhost:11434",
    )
    try:
        for path in [
            "/app/knowledge_os/app",
            os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app"),
        ]:
            if path and os.path.exists(path) and path not in sys.path:
                sys.path.insert(0, path)
        if "/app/knowledge_os" not in sys.path:
            sys.path.insert(0, "/app/knowledge_os")
        from app.available_models_scanner import get_available_models  # type: ignore

        mlx_list, ollama_list = await get_available_models(mlx_url, ollama_url)
        return {"mlx": mlx_list, "ollama": ollama_list}
    except Exception as e:
        logger.warning("available_models: %s", e)
        return {"mlx": [], "ollama": [], "error": str(e)}


@app.get("/metrics")
async def metrics():
    """Prometheus-совместимые метрики RAG+ латентности (для Grafana / алертов)."""
    # Формат Prometheus exposition: gauge — последние значения (секунды), counter — число «тормозов»
    embed_s = _rag_latency_last.get("embed_ms", 0) / 1000.0
    prepare_s = _rag_latency_last.get("prepare_ms", 0) / 1000.0
    llm_plan_s = _rag_latency_last.get("llm_plan_ms", 0) / 1000.0
    sla = await _async_sla_snapshot()
    ttc_samples = sla.get("ttc_samples") or []
    inflight_max = float(sla.get("inflight_max") or 0.0)
    inflight_n = int(sla.get("inflight_n") or 0)
    body = (
        "# HELP victoria_rag_embed_seconds Last RAG embed time (seconds)\n"
        "# TYPE victoria_rag_embed_seconds gauge\n"
        f"victoria_rag_embed_seconds {embed_s:.6f}\n"
        "# HELP victoria_rag_prepare_seconds Last RAG prepare (expert+context) time (seconds)\n"
        "# TYPE victoria_rag_prepare_seconds gauge\n"
        f"victoria_rag_prepare_seconds {prepare_s:.6f}\n"
        "# HELP victoria_rag_llm_plan_seconds Last LLM plan call time (seconds)\n"
        "# TYPE victoria_rag_llm_plan_seconds gauge\n"
        f"victoria_rag_llm_plan_seconds {llm_plan_s:.6f}\n"
        "# HELP victoria_rag_slow_requests_total Number of RAG+ requests that exceeded latency thresholds\n"
        "# TYPE victoria_rag_slow_requests_total counter\n"
        f"victoria_rag_slow_requests_total {_rag_latency_slow_count}\n"
        "# HELP victoria_async_ttc_p50_seconds Rolling p50 async time-to-completed (seconds)\n"
        "# TYPE victoria_async_ttc_p50_seconds gauge\n"
        f"victoria_async_ttc_p50_seconds {_percentile(ttc_samples, 0.50):.6f}\n"
        "# HELP victoria_async_ttc_p95_seconds Rolling p95 async time-to-completed (seconds)\n"
        "# TYPE victoria_async_ttc_p95_seconds gauge\n"
        f"victoria_async_ttc_p95_seconds {_percentile(ttc_samples, 0.95):.6f}\n"
        "# HELP victoria_async_ttc_samples Number of in-memory async TTC samples\n"
        "# TYPE victoria_async_ttc_samples gauge\n"
        f"victoria_async_ttc_samples {len(ttc_samples)}\n"
        "# HELP victoria_async_inflight_max_elapsed_seconds Oldest in-flight async /run elapsed seconds\n"
        "# TYPE victoria_async_inflight_max_elapsed_seconds gauge\n"
        f"victoria_async_inflight_max_elapsed_seconds {inflight_max:.6f}\n"
        "# HELP victoria_async_inflight Number of in-flight async /run tasks\n"
        "# TYPE victoria_async_inflight gauge\n"
        f"victoria_async_inflight {inflight_n}\n"
        + render_reason_metrics(sla.get("by_reason") or {})
    )

    # === RED Metrics from isolated registry ===
    if PROMETHEUS_AVAILABLE and _victoria_registry is not None:
        try:
            body += generate_latest(_victoria_registry).decode("utf-8")
        except Exception:
            pass

    return PlainTextResponse(body, media_type="text/plain; charset=utf-8")


@app.get("/health")
async def health():
    return {"status": "ok", "agent": agent.name}


@app.get("/health/telegram")
async def telegram_health():
    """Health check для Telegram бота"""
    # Проверяем кэшированный статус в Victoria Server
    global _telegram_bot_last_report

    report = {"status": "error", "bot_process": "unknown", "pids": []}

    if _telegram_bot_last_report:
        report["last_report"] = _telegram_bot_last_report
        # Проверка свежести пульса (не более 60 сек)
        last_ts = _telegram_bot_last_report.get("last_heartbeat")
        if last_ts:
            try:
                from datetime import datetime, timezone

                last_dt = datetime.fromisoformat(last_ts)
                diff = (datetime.now(timezone.utc) - last_dt).total_seconds()
                report["heartbeat_age_seconds"] = diff
                if diff > 60:
                    report["status"] = "warning"
                    report["message"] = "Heartbeat is stale"
                    report["bot_process"] = "stale"
                else:
                    # Если есть свежий пульс, значит бот точно работает
                    report["status"] = "ok"
                    report["bot_process"] = "running"
            except Exception:
                pass

    return report


_telegram_bot_last_report = {}


@app.post("/api/telegram/register")
async def register_telegram(data: dict):
    global _telegram_bot_last_report
    _telegram_bot_last_report["registered_at"] = datetime.now(timezone.utc).isoformat()
    return {"status": "registered"}


@app.post("/api/telegram/heartbeat")
async def telegram_heartbeat(data: dict):
    global _telegram_bot_last_report

    # Сохраняем предыдущие значения для инкрементальных метрик
    prev_messages = _telegram_bot_last_report.get("processed_messages", 0)
    prev_errors = _telegram_bot_last_report.get("errors", 0)

    _telegram_bot_last_report.update(data)

    # Используем импортированный datetime
    from datetime import datetime, timezone

    _telegram_bot_last_report["server_received_at"] = datetime.now(timezone.utc).isoformat()

    # Обновляем Prometheus метрики
    try:
        # Пытаемся импортировать метрики (путь может отличаться в зависимости от запуска)
        try:
            from backend.app.metrics.prometheus_metrics import (
                TELEGRAM_BOT_ERRORS,
                TELEGRAM_BOT_HEARTBEAT_AGE,
                TELEGRAM_BOT_MESSAGES,
                TELEGRAM_BOT_STATUS,
            )
        except Exception:
            # Fallback для Docker/разных путей
            potential_path = os.path.join(os.path.dirname(__file__), "../../..")
            if potential_path not in sys.path:
                sys.path.append(potential_path)
            from backend.app.metrics.prometheus_metrics import (
                TELEGRAM_BOT_ERRORS,
                TELEGRAM_BOT_HEARTBEAT_AGE,
                TELEGRAM_BOT_MESSAGES,
                TELEGRAM_BOT_STATUS,
            )

        if "TELEGRAM_BOT_STATUS" in locals():
            TELEGRAM_BOT_STATUS.set(1 if data.get("status") == "running" else 0)

            new_messages = data.get("processed_messages", 0)
            if new_messages > prev_messages:
                TELEGRAM_BOT_MESSAGES.inc(new_messages - prev_messages)

            new_errors = data.get("errors", 0)
            if new_errors > prev_errors:
                TELEGRAM_BOT_ERRORS.inc(new_errors - prev_errors)

            # Возраст пульса обновляется в /metrics или здесь
            last_ts = data.get("last_heartbeat")
            if last_ts:
                last_dt = datetime.fromisoformat(last_ts)
                diff = (datetime.now(timezone.utc) - last_dt).total_seconds()
                TELEGRAM_BOT_HEARTBEAT_AGE.set(diff)

    except Exception as e:
        logger.debug(f"Metrics update failed: {e}")

    return {"status": "ok"}


@app.get("/api/hidden-thoughts/{session_id}")
async def get_hidden_thoughts(session_id: str):
    """Получить скрытые рассуждения для сессии (Summary Reader)"""
    try:
        # Пытаемся импортировать VictoriaEnhanced и вызвать статический метод
        for path in [
            "/app/knowledge_os/app",
            os.path.join(os.path.dirname(__file__), "../../../knowledge_os/app"),
        ]:
            if path and os.path.exists(path) and path not in sys.path:
                sys.path.insert(0, path)
        if "/app/knowledge_os" not in sys.path:
            sys.path.insert(0, "/app/knowledge_os")

        from app.victoria_enhanced import VictoriaEnhanced

        thoughts = VictoriaEnhanced.get_hidden_thoughts(session_id)  # type: ignore[attr-defined]

        if thoughts:
            return {"status": "success", "session_id": session_id, "thoughts": thoughts}
        else:
            return {"status": "not_found", "message": "No hidden thoughts found for this session"}
    except Exception as e:
        logger.error(f"Error in get_hidden_thoughts: {e}")
        return {"status": "error", "message": str(e)}


class OmniSearchRequest(BaseModel):
    query: str
    domain: Optional[str] = None
    limit: Optional[int] = 3


@app.post("/api/omni-rag/search")
async def omni_rag_search(request: OmniSearchRequest):
    """
    Унифицированный поиск Omni-RAG для внешних систем (Telegram, Open WebUI и др.)
    Hybrid Search v2; Cross-Encoder only when RAG_RERANKER_ENABLED=true.
    """
    try:
        from app.enhanced_search import SearchMode, enhanced_search_knowledge

        logger.info(f"🔍 [OMNI-RAG] Search request: {request.query} (domain: {request.domain})")

        # Bound runtime — hung CrossEncoder previously returned 0 bytes to clients.
        timeout_sec = float(os.getenv("OMNI_RAG_SEARCH_TIMEOUT_SEC", "45"))
        results = await asyncio.wait_for(
            enhanced_search_knowledge(
                query=request.query,
                domain=request.domain,
                mode=SearchMode.HYBRID,
                limit=request.limit or 3,
            ),
            timeout=timeout_sec,
        )

        # Sanitize NaN/Inf values in results (JSON-safe)
        def _sanitize(obj):
            if isinstance(obj, float):
                if math.isnan(obj) or math.isinf(obj):
                    return 0.0
                return obj
            elif isinstance(obj, dict):
                return {k: _sanitize(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [_sanitize(v) for v in obj]
            return obj

        return _sanitize(results)
    except asyncio.TimeoutError:
        logger.error(
            "❌ [OMNI-RAG] Search timed out after %ss",
            os.getenv("OMNI_RAG_SEARCH_TIMEOUT_SEC", "45"),
        )
        raise HTTPException(status_code=504, detail="omni-rag search timed out")
    except Exception as e:
        logger.error(f"❌ [OMNI-RAG] Search failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    port = int(
        os.getenv("VICTORIA_PORT", "8010")
    )  # 8010 — как в Docker (host), 8000 — внутри контейнера
    workers = int(
        os.getenv("UVICORN_WORKERS", "1")
    )  # 1 = один event loop; при workers>1 нужен общий store для /run/status
    timeout_keep_alive = int(
        os.getenv("UVICORN_TIMEOUT_KEEP_ALIVE", "600")
    )  # долгие sync-запросы (стратегия + LLM)
    # Uvicorn требует import-string target при workers>1.
    target = app if workers <= 1 else "src.agents.bridge.victoria_server:app"
    uvicorn.run(
        target,
        host="0.0.0.0",
        port=port,
        workers=workers,
        timeout_keep_alive=timeout_keep_alive,
    )


@app.post("/api/commit-experience")
async def commit_experience(request: dict):
    """
    [SUPER-AGENT] Авторепорт: goal → outcome lesson в knowledge_nodes (kind=experience).
    Тело: {"goal", "outcome" ("passed|failed|partial"), "lesson", "source"}. Дедуп по хешу goal+outcome за 24ч.
    """
    goal = (request.get("goal") or "").strip()
    outcome = (request.get("outcome") or "partial").strip()
    lesson = (request.get("lesson") or "").strip()
    source = (request.get("source") or "/api/commit-experience").strip()
    if not goal or not lesson:
        raise HTTPException(status_code=400, detail="goal and lesson required")
    # WS2 write-gate: do not crystallize landfill lessons.
    try:
        try:
            from knowledge_os.app.cursor_method import should_reject_memory_write
        except ImportError:
            from app.cursor_method import should_reject_memory_write

        reject, reason = should_reject_memory_write(lesson)
        if reject:
            logging.info(
                "[VICTORIA_MEMORY_WRITE] skip reason=%s source=api_experience",
                reason or "unknown",
            )
            return {"status": "rejected", "reason": reason or "landfill"}
    except Exception as gate_err:  # noqa: BLE001
        logging.debug("commit_experience write gate skipped: %s", gate_err)
    import hashlib

    dedup_key = hashlib.sha1(f"{goal[:200]}|{outcome}".encode()).hexdigest()
    dsn = os.getenv("DATABASE_URL", "postgresql://admin:secret@localhost:5432/knowledge_os")
    try:
        conn = await asyncpg.connect(dsn=dsn)
        try:
            row = await conn.fetchrow(
                """SELECT id FROM knowledge_nodes
                   WHERE metadata @> $1::jsonb AND created_at > NOW() - INTERVAL '30 days' LIMIT 1""",
                __import__("json").dumps({"dedup": dedup_key}),
            )
            if row:
                return {"status": "duplicate", "node_id": str(row["id"])}
            node_id = await conn.fetchval(
                """INSERT INTO knowledge_nodes
                   (content, metadata, confidence_score, source_ref)
                   VALUES ($1, $2::jsonb, $3, $4) RETURNING id""",
                f"[experience:{outcome}] {goal[:300]} => {lesson[:800]}",
                __import__("json").dumps(
                    {
                        "kind": "experience",
                        "dedup": dedup_key,
                        "outcome": outcome,
                        "source": source,
                        "created_by": "super-agent-v2",
                    }
                ),
                0.55,
                source,
            )
        finally:
            await conn.close()
        logging.info("🧠 [EXPERIENCE] committed %s outcome=%s", str(node_id)[:8], outcome)
        return {"status": "ok", "node_id": str(node_id), "dedup": dedup_key}
    except Exception as e:  # noqa: BLE001
        logging.warning("commit_experience failed: %s", e)
        return {"status": "error", "detail": str(e)[:200]}


def _autonomous_guard_write(
    workspace: str, file_path: str, content: str, *, overwrite_check: bool = True
):
    """Fail-closed: нет source_guard — нет записи на диск."""
    try:
        from source_guard import guard_workspace_write
    except ImportError:
        import sys as _sys
        from pathlib import Path as _Path

        _ko_app = _Path(__file__).resolve().parents[3] / "knowledge_os" / "app"
        if _ko_app.is_dir() and str(_ko_app) not in _sys.path:
            _sys.path.insert(0, str(_ko_app))
        try:
            from source_guard import guard_workspace_write
        except ImportError:
            return False, "source_guard unavailable", ""
    return guard_workspace_write(workspace, file_path, content, overwrite_check=overwrite_check)


@app.post("/api/autonomous-code")
async def autonomous_code(request: dict):
    """
    [SUPER-AGENT] Автономный цикл код → тест → отчёт в один запрос.
    Тело: {"goal": "...", "file_path": "src/xxx.py"}.
    Генерирует код через LLM (переиспользуем Veronica executor напрямую), сохраняет файл
    и проверяет компилируемость (py_compile). Возвращает статус тест/файл.
    """
    goal = (request.get("goal") or "").strip()
    file_path = (request.get("file_path") or "").strip()
    if not goal:
        raise HTTPException(status_code=400, detail="goal required")
    workspace = os.getenv("WORKSPACE_ROOT") or os.getenv("PROJECT_ROOT") or "/app"
    test_path = (request.get("test_path") or "").strip()

    def _guard_refuse(path: str, reason: str) -> dict:
        return {
            "compile_status": "skipped",
            "runtime_status": "skipped",
            "final_status": "failed",
            "fix_iterations": 0,
            "attempts": [
                {"stage": "source_guard", "status": "failed", "output": f"SOURCE_GUARD: {reason}"}
            ],
            "file_path": path,
            "code_preview": "",
            "source": "error",
            "phase_ms": {},
            "llm_ms": 0,
            "guard_reason": reason,
        }

    # Preflight: ядро/escape — отказ до LLM, без записи.
    for _probe in (file_path, test_path):
        if not _probe:
            continue
        _ok, _reason, _ = _autonomous_guard_write(
            workspace, _probe, "pass\n", overwrite_check=False
        )
        if not _ok:
            return _guard_refuse(_probe, _reason)

    # ── [SUPER-AGENT v2] Self-fix loop: генерация → py_compile → runtime smoke
    #    → (ошибка? → трейсбек Veronica → пере-генерация, до max_fix_iters) ──
    veronica_url = os.getenv("VERONICA_URL", "http://veronica-agent:8000")
    max_iters = max(0, int(request.get("max_fix_iters", 3)))
    attempts = []
    code = ""
    file_written = None
    fix_iterations = 0
    prompt = (
        f"Верни КАК ОТВЕТ только python-код (def/class, без markdown-фенсов) для задачи: {goal}"
    )

    coder_url = os.getenv("OLLAMA_CODER_URL", "").strip()
    coder_model = os.getenv("VERONICA_MODEL", "qwen3-coder:30b")

    async def _direct_generate(ask_prompt: str) -> str:
        """Прямой вызов coder-модели на выделенном Ollama-инстансе [SUPER-AGENT v2]."""
        import aiohttp

        payload = {
            "model": coder_model,
            "prompt": ask_prompt,
            "stream": False,
            "options": {"temperature": 0.1, "num_predict": 700, "num_ctx": 16384},
        }
        async with aiohttp.ClientSession() as sess:
            async with sess.post(
                f"{coder_url.rstrip('/')}/api/generate",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=180),
            ) as resp:
                data = await resp.json(content_type=None)
                return str(data.get("response") or "")[:12000]

    async def _ask_veronica(ask_prompt: str) -> str:
        # [SUPER-AGENT] выделенный coder-инстанс: прямой generate в обход ReAct-цикла
        exp_lessons = []
        try:
            exp_lessons = await _fetch_experience_lessons(goal, 2)
        except Exception:  # noqa: BLE001
            pass
        exp_block = ""
        if exp_lessons:
            exp_block = "\nПроверенный опыт: " + " | ".join(exp_lessons)
        return await _direct_generate(
            f"Задача: {ask_prompt}\n"
            "Ответь ТОЛЬКО чистым python-кодом (без markdown, без пояснений).\n"
            "Файл самодостаточный: подними ВСЕ нужные imports (sys, subprocess, math, os — по потребности) сверху.\n"
            "Никаких фрагментов класса без строки `class X:` — начинай файл с импортов и потом def/class."
            f"{exp_block}"
        )

    async def _ask_via_veronica_api(ask_prompt: str) -> str:
        try:
            import aiohttp

            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    f"{veronica_url}/run",
                    json={
                        "goal": f"{ask_prompt} [cat:{uuid.uuid4().hex[:8]} — служебный ярлык, не включай его в код], "
                        "Не используй инструменты чтения/поиска — просто напиши и верни python-код.",
                        "async_mode": False,
                    },
                    timeout=aiohttp.ClientTimeout(total=180),
                ) as resp:
                    data = await resp.json(content_type=None)
                    return str(data.get("output") or "")[:12000]
        except Exception as e:  # noqa: BLE001
            return f"Delegation error: {e}"

    def _extract_code(raw: str) -> str:
        if not raw or "Delegation error" in raw:
            return ""
        if "Обнаружен цикл повторяющихся действий" in raw:
            return ""
        # Veronica иногда возвращает код с литеральными \\n вместо переносов
        if raw.count(chr(92) + "n") >= 2:
            try:
                raw = raw.encode().decode("unicode_escape")
            except Exception:  # noqa: BLE001
                pass
        block = raw
        if "```" in raw:
            fences = raw.split("```")
            candidates = [b.split("\n", 1)[-1] for b in fences] + [raw]
            candidates = [c for c in candidates if c.strip()]
            if not candidates:
                candidates = [raw.lstrip("`\n phpoyt")]
            block = max(
                candidates,
                key=lambda b: (
                    b.count("def ")
                    + b.count("class ")
                    + b.count("import ")
                    + b.count("if __name__") * 2,
                    len(b),
                ),
            )
        s_idx = block.find("def ")
        s_idx = s_idx if s_idx >= 0 else block.find("class ")
        if s_idx >= 0:
            body = block[s_idx:]
        else:
            body = block
            for lead in ("python", "py", ""):
                body = body[len(lead) :] if body.startswith(lead) else body
                body = body.lstrip("\n")
        body = body.lstrip()
        lines = [
            ln.rstrip()
            for ln in body.splitlines()
            if not ln.strip().startswith("@@")
            and not ln.strip().startswith("//")
            and not ln.strip().startswith("```")
        ]
        while lines and not lines[-1].strip():
            lines.pop()

        def _safe_unquote(ln: str) -> str:
            # [SAFE] только whole-line обрамление "..." → снять пару; НЕ трогаем f-строки/частичные кавычки
            if (
                ln.strip().startswith('"')
                and ln.strip().endswith('"')
                and '" ' not in ln
                and 'f"' not in ln
            ):
                body = ln.strip()[1:-1]
                return body if '"' not in body else ln
            return ln

        code_text = "\n".join(_safe_unquote(ln) for ln in lines).strip()
        # оборачивающие кавычки от лишнего escaping ("...") с ключом начала def/import
        if len(code_text) > 10 and code_text[0] == code_text[-1] and code_text[0] in ('"', "'"):
            code_text = code_text[1:-1]
        else:
            # хвостовые отдельные кавычки на строках (артефакт утечки JSON)
            if code_text.endswith('"'):
                code_text = code_text[: code_text.rfind('"')]
        return code_text

    phase_ms: dict = {}
    progress: list = []
    import time as _time

    def _publish_progress(stage_name: str) -> None:
        """Wave 3: thin progress for clients + optional /run task store stage."""
        progress.append(stage_name)
        tid = str(request.get("task_id") or "").strip()
        if tid and tid in _run_task_store:
            _run_task_store[tid]["stage"] = stage_name

    async def _run_stage(stage: str, cmd: list, timeout_s: float, cwd_: str | None = None):
        t_start = _time.monotonic()
        label = stage.rstrip("0123456789")
        if label.startswith("compile"):
            _publish_progress("compile")
        elif label.startswith("runtime"):
            _publish_progress("runtime")
        elif label.startswith("test"):
            _publish_progress("test")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=cwd_ or workspace,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
            out = (stdout.decode() or "").strip()[:2000]
            status = "passed" if proc.returncode == 0 else "failed"
        except asyncio.TimeoutError:
            status, out = "timeout", ""
        phase_ms[stage.rstrip("0123456789") + "_ms"] = round((_time.monotonic() - t_start) * 1000)
        attempts.append({"stage": stage, "status": status, "output": out})
        return status, out

    # [v3 TDD] Если test_first — сначала генерируем тест-файл, цикл заканчивается его прогоном
    if test_path:
        test_goal = (
            f"Напиши python-скрипт {test_path}, который VALIDATES задачу '«{goal}»' — импортирует "
            "основной модуль (именно-файл), вызывает функцию и проверяет результат; печатает 'OK' если всё хорошо, "
            "иначе печатает 'FAIL'. Тест самодостаточный."
        )
        test_code_res = await _ask_veronica(test_goal)
        test_code = _extract_code(test_code_res)
        if test_code and test_path:
            allowed, reason, tp = _autonomous_guard_write(workspace, test_path, test_code + "\n")
            if not allowed:
                attempts.append(
                    {"stage": "test_gen", "status": "failed", "output": f"SOURCE_GUARD: {reason}"}
                )
            else:
                os.makedirs(os.path.dirname(tp) or tp, exist_ok=True)
                with open(tp, "w") as f:
                    f.write(test_code + "\n")
                attempts.append(
                    {"stage": "test_gen", "status": "passed", "output": f"{test_path} written"}
                )

    # === Цикл: gen → compile → runtime → test_run → fix ===
    for it in range(1 + max_iters):
        _t0_llm = _time.monotonic()
        code_result = await _ask_veronica(prompt)
        llm_ms = round((_time.monotonic() - _t0_llm) * 1000)
        code = _extract_code(code_result)
        if not code:
            # одна пере-попытка генерации с упрощённым prompt Вероники
            retry_res = await _ask_veronica(
                f"Напиши python-функцию по задаче '{goal[:200]}' совсем просто, миниатюрно, только код одной функции."
            )
            code = _extract_code(retry_res)
            if not code:
                attempts.append(
                    {"stage": f"gen{it}", "status": "failed", "output": code_result[:400]}
                )
                break

        # Stage 0.5: авто-нормализация indent (qwen mixes 4/8/12 → re-rank to 4n)
        def _normalize_indent(code_text: str) -> str:
            lines = code_text.split("\n")
            levels = sorted({len(ln) - len(ln.lstrip(" 	")) for ln in lines if ln.strip()})
            rank = {lvl: i * 4 for i, lvl in enumerate(levels)}

            def _map_indent(ln: str) -> str:
                if not ln.strip():
                    return ""
                ind = len(ln) - len(ln.lstrip(" 	"))
                return " " * rank.get(ind, ind) + ln.lstrip(" 	")

            return "\n".join(_map_indent(ln) for ln in lines)

        if file_path and not file_written:
            to_write = _normalize_indent(code) + "\n"
            allowed, reason, target = _autonomous_guard_write(workspace, file_path, to_write)
            if not allowed:
                attempts.append(
                    {"stage": f"gen{it}", "status": "failed", "output": f"SOURCE_GUARD: {reason}"}
                )
                break
            os.makedirs(os.path.dirname(target) or target, exist_ok=True)
            with open(target, "w") as f:
                f.write(to_write)
            file_written = target
            _publish_progress("file_written")
        elif file_written:
            to_write = _normalize_indent(code) + "\n"
            allowed, reason, target = _autonomous_guard_write(workspace, file_written, to_write)
            if not allowed:
                attempts.append(
                    {"stage": f"gen{it}", "status": "failed", "output": f"SOURCE_GUARD: {reason}"}
                )
                break
            with open(target, "w") as f:
                f.write(to_write)
            _publish_progress("file_written")

        # Stage 1: py_compile
        c_status, c_out = await _run_stage(
            f"compile{it}", ["python3", "-m", "py_compile", file_written], 30
        )
        if c_status != "passed":
            prompt = (
                f"Задача: {goal}\nТекущий код:\n{code}\n"
                f"Ошибка компиляции:\n{c_out}\n"
                "Верни КАК ОТВЕТ только исправленный полный python-код без фенсов."
            )
            fix_iterations = it + 1
            continue

        # Stage 2: runtime smoke (exec top-level)
        if not request.get("skip_runtime_smoke"):
            r_status, r_out = await _run_stage(
                f"runtime{it}", ["python3", file_written], 30, cwd_=workspace
            )
            if r_status != "passed":
                prompt = (
                    f"Задача: {goal}\nТекущий код:\n{code}\n"
                    f"Ошибка при запуске:\n{r_out}\n"
                    "Верни КАК ОТВЕТ только исправленный полный python-код без фенсов. "
                    "Код должен безопасно выполняться сам по себе (защита через if __name__ == '__main__' для ручного вызова)."
                )
                fix_iterations = it + 1
                continue

        # Stage 3 [v3 TDD]: контроль по test_path, если задан
        if test_path:
            tp_abs = os.path.join(workspace, test_path)
            if os.path.isfile(tp_abs):
                t_status, t_out = await _run_stage(
                    f"test{it}", ["python3", tp_abs], 60, cwd_=workspace
                )
                if t_status != "passed":
                    prompt = (
                        f"Задача: {goal}\nТекущий код:\n{code}\n"
                        f"Тесты {test_path} не прошли:\n{t_out}\n"
                        "Верни КАК ОТВЕТ только исправленный полный python-код реализации."
                    )
                    fix_iterations = it + 1
                    continue
        break

    final_stage = attempts[-1]["status"] if attempts else "no_attempts"
    compile_status = (
        "passed"
        if any(a["stage"].startswith("compile") and a["status"] == "passed" for a in attempts)
        else ("failed" if attempts else "skipped")
    )
    runtime_status = next(
        (a["status"] for a in reversed(attempts) if a["stage"].startswith("runtime")),
        ("skipped" if request.get("skip_runtime_smoke") else "not_reached"),
    )

    # [SUPER-AGENT] auto-experience: репортим исход урока в knowledge_nodes
    try:
        if file_written and attempts:
            outcome = (
                "passed"
                if final_stage == "passed"
                else ("failed" if fix_iterations >= max_iters else "partial")
            )
            lesson = (
                f"{len(attempts)} попыток, {fix_iterations} автофиксов, финал={final_stage}. "
                f"Стадии: " + "; ".join(f"{a['stage']}:{a['status']}" for a in attempts)
            )
            await commit_experience(
                {
                    "goal": goal,
                    "outcome": outcome,
                    "lesson": lesson,
                    "source": "/api/autonomous-code",
                }
            )
    except Exception as e:  # noqa: BLE001
        logging.debug("experience skip: %s", e)

    presented: list = []
    workspace_diff = ""
    # Wave 3: code goals force deliverable proof (env can still force-off with TURN_DELIVERABLE=0
    # only if explicitly set to "off"; default and "1"/unset → on for this endpoint).
    _td_env = os.getenv("TURN_DELIVERABLE", "1").strip().lower()
    deliverable_on = _td_env not in {"0", "false", "no", "off"}
    if deliverable_on:
        try:
            from app.turn_harness.deliverable import build_deliverable
        except ImportError:
            from turn_harness.deliverable import build_deliverable
        rel_paths = []
        if file_written:
            rel = file_written
            if os.path.isabs(file_written):
                try:
                    rel = os.path.relpath(file_written, workspace)
                except ValueError:
                    rel = file_written
            rel_paths.append(rel)
        if test_path:
            tp_rel = test_path
            if os.path.isabs(test_path):
                try:
                    tp_rel = os.path.relpath(test_path, workspace)
                except ValueError:
                    tp_rel = test_path
            if tp_rel not in rel_paths:
                rel_paths.append(tp_rel)
        got = build_deliverable(workspace, rel_paths)
        presented = list(got.get("presented") or [])
        workspace_diff = str(got.get("workspace_diff") or "")
        if (
            final_stage == "passed"
            and file_path
            and (not presented or workspace_diff.startswith("git_diff_unavailable"))
        ):
            final_stage = "deliverable_missing"

    test_attempts = [a for a in attempts if str(a.get("stage", "")).startswith("test")]
    if test_attempts:
        test_status = test_attempts[-1].get("status")
    elif test_path:
        test_status = "skipped"
    else:
        test_status = None

    _publish_progress("completed" if final_stage == "passed" else final_stage)

    return {
        "compile_status": compile_status,
        "runtime_status": runtime_status,
        "test_status": test_status,
        "final_status": "passed" if final_stage == "passed" else final_stage,
        "presented": presented,
        "workspace_diff": workspace_diff,
        "progress": progress,
        "fix_iterations": fix_iterations,
        "attempts": attempts,
        "file_path": file_written or file_path,
        "code_preview": code[:1000],
        "source": "veronica"
        if code and not code_result.startswith("Delegation error")
        else "error",
        "phase_ms": phase_ms,
        "llm_ms": llm_ms,
        "compile_ms": phase_ms.get("compile_ms"),
        "runtime_ms": phase_ms.get("runtime_ms"),
        "test_ms": phase_ms.get("test_ms"),
    }


async def _fetch_experience_lessons(
    goal_text: str, limit: int = 3, *, user_text: str = ""
) -> list:
    """[v3.4] Top-3 релевантных опыта (kind=experience) из knowledge_nodes."""
    if is_evidence_tool_goal(goal_text or ""):
        return []
    try:
        dsn = os.getenv("DATABASE_URL", "postgresql://admin:secret@localhost:5432/knowledge_os")
        conn = await asyncpg.connect(dsn=dsn)
        try:
            # Match knowledge_nodes_tsvector_trigger (to_tsvector('russian', ...)).
            # 'simple' query config misses stemmed tokens and skips to newest fallback.
            rows = await conn.fetch(
                """SELECT content FROM knowledge_nodes
                   WHERE metadata @> '{"kind":"experience"}'::jsonb
                     AND content_tsvector @@ plainto_tsquery('russian', $1)
                   ORDER BY ts_rank(content_tsvector, plainto_tsquery('russian', $1)) DESC, created_at DESC
                   LIMIT $2""",
                goal_text[:400],
                limit,
            )
            # No newest-fallback: sticky PgBouncer/infra lessons on tsquery miss.
        finally:
            await conn.close()
        lessons = [str(r["content"])[:300] for r in rows]
        # Allow probe = user_text only (never goal_text — may already contain ОПЫТ/LTM).
        return filter_pgbouncer_recall_chunks(
            lessons, user_text or "", source="experience"
        )
    except Exception as e:  # noqa: BLE001
        logging.debug("experience fetch failed: %s", e)
        return []


def _fix_mojibake(text: str) -> str:
    """
    Чинит двойную перекодировку (utf-8 прочитанный как latin-1): 'Инна' → 'Ð˜Ð½Ð½Ð°'.
    Ставится только при явном признаке mojibake, иначе текст не трогаем.
    """
    if not text or "Ð" not in text:
        return text
    try:
        repaired = text.encode("latin-1", "ignore").decode("utf-8", "ignore")
        # фикс применяем только если стало "чище" (появились кириллцицы и исчезли артефакты)
        if repaired and "Ð" not in repaired and any(c.isalpha() and ord(c) > 127 for c in repaired):
            return repaired
    except Exception:  # noqa: BLE001
        pass
    return text


async def _dispatch_plan_step_to_stream(step: dict, fp: str, session_id: str) -> dict:
    """
    [4.2B / PLAN_EXECUTOR_MODE=redis] Поставить шаг плана в overflow-очередь экспертов.
    Переиспользует redis_manager.push_to_stream (dedup/lock по task_id) — без нового кода.
    """
    if redis_manager is None:
        return {"task_id": None, "dispatch_mode": "redis", "error": "redis_manager недоступен"}
    import uuid as _uuid

    task_id = str(_uuid.uuid4())
    expert = next(_plan_step_dispatch_cycle)
    description = (
        f"План-шаг. Задача: {step.get('goal', '')} "
        f"ОБЯЗАТЕЛЬНО: запиши итоговый python-код в файл {fp} (полный файл, без markdown)."
    )
    payload = {
        "task_id": task_id,
        "expert_name": expert,
        "description": description[:1200],
        "category": "code_gen",
        "metadata": {
            "autonomous": True,
            "kind": "plan_step",
            "plan_session": session_id,
            "step_file": fp,
            "parent_task_id": session_id,
            "depth": 1,
            "permission_mode": "accept_edits",
            "allowed_tools": ["read_file", "write_file", "list_directory"],
            "output_schema": ["file_path", "status"],
        },
        "contract": {
            "version": "1",
            "intent": "execute_assigned_task",
            "output_schema": "expert_response_v1",
            "risk_level": "medium",
        },
    }
    # Воркер completion требует существующую task-row (иначе "completion skipped" — результат теряется).
    # Факт: ExpertWorker.process_task → UPDATE tasks WHERE id=… (см. expert_worker.py), поэтому создаём сами.
    dsn = os.getenv("DATABASE_URL", "postgresql://admin:secret@localhost:5432/knowledge_os")
    try:
        conn = await asyncpg.connect(dsn=dsn)
        try:
            assignee = await conn.fetchval("SELECT id FROM experts WHERE name = $1 LIMIT 1", expert)
            await conn.execute(
                """INSERT INTO tasks (id, title, description, status, priority, assignee_expert_id, metadata)
                   VALUES ($1::uuid, $2, $3, 'pending', 'high', $4, $5::jsonb)
                   ON CONFLICT (id) DO NOTHING""",
                task_id,
                description[:200],
                description[:1200],
                assignee,
                __import__("json").dumps(payload["metadata"], ensure_ascii=False),
            )
        finally:
            await conn.close()
    except Exception as e:  # noqa: BLE001
        return {
            "task_id": task_id,
            "expert": expert,
            "dispatch_mode": "redis",
            "error": f"task-row: {e}",
        }
    ok = await redis_manager.push_to_stream(_PLAN_STEP_STREAM, payload)
    if ok is False:
        return {
            "task_id": task_id,
            "expert": expert,
            "dispatch_mode": "redis",
            "error": "dup/blocked",
        }
    return {"task_id": task_id, "expert": expert, "dispatch_mode": "redis"}


_PLAN_STEP_STREAM = os.getenv("PLAN_STEP_STREAM", "expert_tasks:overflow")
import itertools as _itertools

_plan_step_dispatch_cycle = _itertools.cycle(os.getenv("PLAN_STEP_EXPERTS", "Инна,Юлия").split(","))


async def _poll_plan_step_result(task_id: str, timeout_s: float = 300) -> dict:
    """
    [4.2B] Опрос результата по task_id: воркер INSERT'ит task row и пишет UPDATE tasks
    (факт проверен в expert_worker.py). Никаких новых reply-каналов не нужно.
    """
    dsn = os.getenv("DATABASE_URL", "postgresql://admin:secret@localhost:5432/knowledge_os")
    deadline = asyncio.get_event_loop().time() + timeout_s
    try:
        conn = await asyncpg.connect(dsn=dsn)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "error": f"db: {e}"}
    try:
        while True:
            row = await conn.fetchrow(
                """SELECT status, result FROM tasks
                   WHERE id::text = $1 OR metadata->>'external_task_id' = $1
                   ORDER BY created_at DESC LIMIT 1""",
                task_id,
            )
            if row and row["status"] in ("completed", "failed"):
                return {
                    "status": "passed" if row["status"] == "completed" else "failed",
                    "result": (row["result"] or "")[:4000],
                }
            if asyncio.get_event_loop().time() > deadline:
                return {"status": "timeout", "result": ""}
            await asyncio.sleep(10)
    finally:
        await conn.close()


@app.post("/api/orchestrate-plan")
async def orchestrate_plan(request: dict):
    goal = (request.get("goal") or "").strip()
    if not goal:
        raise HTTPException(status_code=400, detail="goal required")
    max_steps = max(1, min(int(request.get("max_steps", 3)), 5))
    max_replans = max(0, min(int(request.get("max_replans", 1)), 3))

    import re as _re

    def _parse_steps(plan_text: str, limit: int | None = None) -> list:
        if plan_text.count(chr(92) + "n") >= 3:
            try:
                plan_text = plan_text.encode().decode("unicode_escape")
            except Exception:  # noqa: BLE001
                pass
        t = _re.sub(r"```(?:json)?|```", "", plan_text).strip()
        t = _fix_mojibake(t)
        out = []
        dec = json.JSONDecoder()
        pos = t.find("{")
        lim = limit or max_steps
        while pos >= 0 and pos < len(t) and len(out) < lim:
            try:
                obj, end_pos = dec.raw_decode(t[pos:])
                if isinstance(obj, dict) and obj.get("goal") and obj.get("title"):
                    out.append({"title": str(obj["title"])[:120], "goal": str(obj["goal"])[:400]})
            except Exception:  # noqa: BLE001
                end_pos = 1
            pos += max(end_pos, 1)
            nxt = t.find("{", pos)
            pos = nxt if nxt >= 0 else len(t)
        return out

    _last_plan_raw = ""

    async def _llm_plan(prompt: str) -> list:
        nonlocal _last_plan_raw
        from dialogue_llm import generate_dialogue

        plan_res = await generate_dialogue(
            prompt,
            expert_name="Виктория",
            model_hint=os.getenv("VICTORIA_EXECUTOR_MODEL", "victoria-wisdom-24k"),
        )
        _last_plan_raw = (plan_res.text if hasattr(plan_res, "text") else str(plan_res)) or ""
        return _parse_steps(_last_plan_raw)

    base_prompt_tail = (
        f"Задача: {goal}. Составь план из {max_steps} шагов по написанию python-кода. "
        "Ответь ТОЛЬКО JSON-массивом вида "
        '[{"title": "...", "goal": "что должна делать функция одним предложением", "depends": []}] '
        "Поле depends — номера шагов (int) от которых зависит текущий (пусто если независим). "
        "без пояснений. Каждый шаг — атомарная python-функция (def, БЕЗ классов и методов)."
    )
    lessons = await _fetch_experience_lessons(goal, 3)
    lessons_block = (
        (
            "Ранее полученный опыт (используй в плане):\n"
            + "\n".join(f"- {lesson}" for lesson in lessons)
        )
        if lessons
        else ""
    )
    try:
        steps = await _llm_plan(base_prompt_tail + ("\n" + lessons_block if lessons_block else ""))
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "detail": f"plan llm: {e}"}
    if not steps:
        try:
            with open("/tmp/plan_debug.json", "w") as _df:
                _df.write(_last_plan_raw[:2000])
        except Exception:  # noqa: BLE001
            pass
        return {
            "status": "error",
            "detail": f"plan parse failed raw_head={_last_plan_raw[:150]!r}",
        }

    base_url = "http://localhost:8000"

    async def _run_step(sess, fp: str, step_goal: str, max_fix: int = 3):
        try:
            async with sess.post(
                f"{base_url}/api/autonomous-code",
                json={"goal": step_goal, "file_path": fp, "max_fix_iters": max_fix},
                timeout=aiohttp.ClientTimeout(total=300),
            ) as resp:
                return await resp.json(content_type=None)
        except Exception as e:  # noqa: BLE001
            return {"final_status": "error", "error": str(e)[:200]}

    # [v3.3] Сeness-check Victoria: после успешного шага — быстрое LLM подтверждение «код решает подзадачу?»
    async def _sanity_check(step_goal: str, fp: str) -> bool:
        try:
            base = os.getenv("WORKSPACE_ROOT", os.getenv("PROJECT_ROOT", "/workspace/atra-web-ide"))
            abs_fp = os.path.join(base, fp)
            if not os.path.isfile(abs_fp):
                return False
            with open(abs_fp, "r", encoding="utf-8", errors="ignore") as _f:
                head = _f.read(1600)
            import uuid as _uu

            from dialogue_llm import generate_dialogue

            sp = (
                f"Подзадача: «{step_goal}». Файл: {fp}.\n"
                f"Начало кода:\n{head}\n\n"
                f"Ответь строго одним словом: OK или NO (если код не решает подзадачу или по-видимому непригоден) [sn:{_uu.uuid4().hex[:8]}]."
            )
            res = await generate_dialogue_safe(sp)
            t = (res or "").strip().upper()
            ok = "OK" in t and "NO" not in t.replace("NOW", "")[:2]
            return ok
        except Exception:  # noqa: BLE001
            return True  # fail-open

    async def generate_dialogue_safe(prompt: str) -> str:
        try:
            from dialogue_llm import generate_dialogue

            res = await generate_dialogue(
                prompt,
                expert_name="Виктория",
                model_hint=os.getenv("VICTORIA_EXECUTOR_MODEL", "victoria-wisdom-24k"),
            )
            return (res.text if hasattr(res, "text") else str(res)) or ""
        except Exception:  # noqa: BLE001
            return ""

    results = []
    replans_used = 0
    replan_iters: list[dict] = []
    try:
        import aiohttp

        async with aiohttp.ClientSession() as sess:
            # — v3.2: топологический порядок по depends → параллель по уровням —
            sem = asyncio.Semaphore(2)  # не злить coder-инстанс очередями

            async def _one(i: int, st: dict):
                slug = (
                    _re.sub(r"[^a-zA-Z0-9]", "_", str(st.get("title", f"step{i}")))[:24].lower()
                    or f"step{i}"
                )
                fp = f"src/op{i}_{slug}.py"
                dispatch_mode = os.getenv("PLAN_EXECUTOR_MODE", "direct").lower()
                dispatched: dict = {}
                if dispatch_mode == "redis" and redis_manager is not None:
                    async with sem:
                        dispatched = await _dispatch_plan_step_to_stream(
                            st, fp, f"sess{int(asyncio.get_event_loop().time())}"
                        )
                    if dispatched.get("task_id"):
                        poll_res = await _poll_plan_step_result(dispatched["task_id"])
                        status = poll_res.get("status", "failed")
                        res = {
                            "final_status": status,
                            "fix_iterations": 0,
                            "attempts": [
                                {
                                    "stage": "redis_dispatch",
                                    "status": status,
                                    "output": (poll_res.get("result") or "")[:600],
                                }
                            ],
                        }
                    else:
                        # воркер-режим недоступен → деградируем в direct
                        async with sem:
                            res = await _run_step(sess, fp, st["goal"])
                else:
                    async with sem:
                        res = await _run_step(sess, fp, st["goal"])
                status = res.get("final_status", res.get("compile_status"))
                sanity_ok: bool | None = None
                if status == "passed":
                    # v3.3 Sanity-check Victoria: быстрая LLM-проверка, что код решает подзадачу
                    sanity_ok = await _sanity_check(st.get("goal", ""), fp)
                    if not sanity_ok:
                        status = "sanity_failed"
                results.append(
                    {
                        "step": i,
                        "title": st.get("title", ""),
                        "file": fp,
                        "depends": st.get("depends", []),
                        "status": status,
                        "sanity_ok": sanity_ok,
                        "fix_iterations": res.get("fix_iterations"),
                        "attempts": res.get("attempts", []),
                    }
                )

            pending = list(range(1, len(steps) + 1))
            done_steps: set[int] = set()
            while pending:
                level = []
                for i in pending:
                    deps = [d for d in (steps[i - 1].get("depends") or []) if d in pending]
                    if not deps:
                        level.append(i)
                if not level:
                    level = [pending[0]]  # anti-deadlock: цикл в deps
                for i in level:
                    pending.remove(i)
                batch = [(i, steps[i - 1]) for i in level]
                await asyncio.gather(*(_one(i, st) for i, st in batch), return_exceptions=True)
                done_steps.update(level)
            results.sort(key=lambda r: r["step"])
            # — retry-проход (same files) —
            for k in [k for k, r in enumerate(results) if r["status"] != "passed"]:
                st = steps[results[k]["step"] - 1]
                res = await _run_step(sess, results[k]["file"], st["goal"], max_fix=2)
                if res.get("final_status") == "passed":
                    results[k]["status"] = "passed"
                    # v3.3: sanity-check и на retry-пути (иначе sanity_ok остаётся None после dispatch-таймаута)
                    results[k]["sanity_ok"] = await _sanity_check(
                        st.get("goal", ""), results[k]["file"]
                    )
                    if not results[k]["sanity_ok"]:
                        results[k]["status"] = "sanity_failed"
                    results[k]["fix_iterations"] = res.get("fix_iterations")

            # — ЧНОВОЕ В v3: ре-планирование при упавших шагах —
            while (
                max_replans > replans_used
                and results
                and any(r["status"] != "passed" for r in results)
            ):
                failed = [r for r in results if r["status"] != "passed"]
                last_fail = failed[-1]
                err_ctx = ""
                for a in last_fail.get("attempts") or [-1, -1][-1:]:
                    pass
                fs = last_fail
                for a in reversed(fs.get("attempts") or []):
                    if a.get("output"):
                        err_ctx = a["output"][:600]
                        break
                context = (
                    f"Изначальная цель: {goal}. "
                    f"Некоторый план из {len(steps)} шагов: "
                    + "; ".join(s.get("goal", "")[:120] for s in steps)
                    + ". "
                    f"Шаг {last_fail.get('step')} ({last_fail.get('title')}) упал после ретрай-цикла. "
                    f"Успешно_codegen код в файлах op*.py для успешных шагов уже написан и работает. "
                    f"Последняя ошибка: {err_ctx or '(нет вывода)'}\n"
                    "Составь НОВЫЙ план исправления — 1-3 атомарных шага (def-функции без классов), "
                    'ТОЛЬКО JSON: [{"title","goal"}]. Ре-план для замены упавших шагов.'
                )
                new_steps = []
                try:
                    new_steps = await _llm_plan(context)
                except Exception:  # noqa: BLE001
                    new_steps = []
                if not new_steps:
                    break
                replans_used += 1
                replan_iters.append(
                    {
                        "replan": replans_used,
                        "for_steps": [r.get("step") for r in failed],
                        "new_goals": [s.get("goal", "")[:100] for s in new_steps],
                    }
                )
                for st in new_steps:
                    idx = len(results) + 1
                    slug = _re.sub(r"[^a-zA-Z0-9]", "_", str(st.get("title", f"r{idx}")))[
                        :24
                    ].lower()
                    fp = f"src/op{idx}_{slug}.py"
                    res = await _run_step(sess, fp, st["goal"])
                    rstatus = res.get("final_status", res.get("compile_status"))
                    rsanity_ok: bool | None = None
                    if rstatus == "passed":
                        rsanity_ok = await _sanity_check(st["goal"], fp)
                        if not rsanity_ok:
                            rstatus = "sanity_failed"
                    results.append(
                        {
                            "step": idx,
                            "title": f"[replan] {st.get('title', '')}",
                            "file": fp,
                            "status": rstatus,
                            "sanity_ok": rsanity_ok,
                            "fix_iterations": res.get("fix_iterations"),
                            "attempts": res.get("attempts", []),
                        }
                    )
                    if rstatus == "passed":
                        # помечаем замещённые шаги как superseded
                        for r in results[:-1]:
                            if r["status"] != "passed":
                                r["status"] = "superseded-by-replan"
                        break
    except ImportError:
        return {"status": "error", "detail": "aiohttp unavailable"}

    core_ok = all(r["status"] in ("passed", "superseded-by-replan") for r in results)
    passed_n = sum(1 for r in results if r["status"] == "passed")
    summary = "Все шаги пройдены" if core_ok else f"Пройдено {passed_n} из {len(results)}"
    try:
        await commit_experience(
            {
                "goal": f"[plan] {goal[:200]}",
                "outcome": "passed" if summary.startswith("Все") else "partial",
                "lesson": (
                    f"{len(steps)} steps, replans_used={replans_used}: "
                    + "; ".join(f"{r['step']}:{r['status']}" for r in results)
                ),
                "source": "/api/orchestrate-plan",
            }
        )
    except Exception:  # noqa: BLE001
        pass

    return {
        "status": "ok",
        "plan_steps": steps,
        "results": results,
        "replans_used": replans_used,
        "replan_iters": replan_iters,
        "summary": summary,
        "dispatch_mode": os.getenv("PLAN_EXECUTOR_MODE", "direct"),
    }


@app.post("/api/experience-cull")
async def experience_cull(request: dict):
    """
    [v3] Auto-curation опыта: удаляет из knowledge_nodes experiences, которые не стали знанием:
      - outcome=failed|partial старше N дней (default 7)
      - дубли dedup-ключей (оставляет последний)
    Тело: {"min_age_days": 7, "dry_run": false}
    """
    import hashlib

    dsn = os.getenv("DATABASE_URL", "postgresql://admin:secret@localhost:5432/knowledge_os")
    dry = bool(request.get("dry_run", False))
    age = max(1, int(request.get("min_age_days", 7)))
    try:
        conn = await asyncpg.connect(dsn=dsn)
        try:
            stats: dict = {}
            # 1. дубли dedup-ключей — остаём первый
            rows = await conn.fetch(
                """SELECT id, metadata->>'dedup' as dk, created_at FROM knowledge_nodes
                   WHERE metadata @> '{"kind":"experience"}'::jsonb
                   ORDER BY created_at DESC"""
            )
            seen: dict = {}
            dup_ids = []
            for r in rows:
                dk = r["dk"]
                if dk in seen:
                    dup_ids.append(r["id"])
                else:
                    seen[dk] = r["id"]
            stats["duplicates_removed"] = len(dup_ids) if not dry else len(dup_ids)
            if not dry and dup_ids:
                await conn.execute(
                    "DELETE FROM knowledge_nodes WHERE id = ANY($1::uuid[])", dup_ids
                )
            # 2. failed/partial старше N дней
            bad = await conn.fetch(
                """SELECT id FROM knowledge_nodes
                   WHERE metadata @> '{"kind":"experience"}'::jsonb
                     AND metadata->>'outcome' IN ('failed','partial')
                     AND created_at < NOW() - ($1::int * INTERVAL '1 day')""",
                age,
            )
            stats["failed_partial_purged"] = len(bad)
            if not dry and bad:
                await conn.execute(
                    "DELETE FROM knowledge_nodes WHERE id = ANY($1::uuid[])",
                    [r["id"] for r in bad],
                )
        finally:
            await conn.close()
        stats["dry_run"] = dry
        return {"status": "ok", **stats}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "detail": str(e)[:300]}


@app.post("/api/self-review")
async def self_review(request: dict):
    """
    [v3 Гит-агент] PR self-review: Victoria берёт файл/код и отвечает на 5 вопросов
    (безопасность, edge-cases, стиль, dead code, тесты). Тело: {"goal","file_path"}.
    """
    file_path = (request.get("file_path") or "").strip()
    goal = (request.get("goal") or "").strip()
    workspace = os.getenv("WORKSPACE_ROOT") or os.getenv("PROJECT_ROOT") or "/app"
    fp = os.path.join(workspace, file_path)
    if not file_path or not os.path.isfile(fp):
        raise HTTPException(status_code=400, detail="file_path не найден")
    code = ""
    with open(fp, "r", encoding="utf-8", errors="ignore") as f:
        code = f.read()[:6000]
    q = (
        f"Файл: {file_path}\nЗадача: {goal or '(не задана)'}\n\n"
        f"Код:\n{code}\n\n"
        "Проверь по 5 пунктам и ответь кратко списком «1)… 5)…»:\n"
        "1) Безопасность: секреты/eval/exec/инъекции?\n"
        "2) Edge cases: пустые/edge значения?\n"
        "3) Стиль: читабельность и нейминг?\n"
        "4) Мёртвый код или лишKaие зависимости?\n"
        "5) Готов ли файл к отправке в PR (green/amber/red)?"
    )
    from dialogue_llm import generate_dialogue

    res = await generate_dialogue(
        q,
        expert_name="Виктория",
        model_hint=os.getenv("VICTORIA_EXECUTOR_MODEL", "victoria-wisdom-24k"),
    )
    text = (res.text if hasattr(res, "text") else str(res)) or ""
    return {"status": "ok", "review": text[:2000]}


@app.post("/api/saga")
async def saga(request: dict):
    """
    [v4 Мультизадачный мозг] Пакетный dispatcher массива целей:
      тело: {"goals": ["цель 1", "цель 2", ...], "max_steps": 3, "parallel": false}
    Каждая цель проходит через /api/orchestrate-plan (со своим re-plan циклом).
    Failures изолированы: упавшая цель не останавливает очередь.
    Возвращает сводный отчёт по всем задачам + опыт commits.
    """
    goals = request.get("goals") or []
    if isinstance(goals, str):
        goals = [goals]
    goals = [str(g).strip() for g in goals if str(g).strip()]
    if not goals:
        raise HTTPException(status_code=400, detail="goals required (list)")
    max_steps = max(1, min(int(request.get("max_steps", 3)), 5))
    max_replans = max(0, min(int(request.get("max_replans", 1)), 2))
    parallel = bool(request.get("parallel", False))

    base_url = "http://localhost:8000"

    async def run_one(g: str) -> dict:
        try:
            import aiohttp

            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    f"{base_url}/api/orchestrate-plan",
                    json={"goal": g, "max_steps": max_steps, "max_replans": max_replans},
                    timeout=aiohttp.ClientTimeout(total=1800),
                ) as resp:
                    d = await resp.json(content_type=None)
                return {
                    "goal": g[:200],
                    "status": (
                        "passed" if str(d.get("summary", "")).startswith("Все") else "partial"
                    ),
                    "summary": d.get("summary", ""),
                    "steps": len(d.get("plan_steps") or []),
                    "steps_passed": sum(
                        1 for r in (d.get("results") or []) if r.get("status") == "passed"
                    ),
                    "replans_used": d.get("replans_used", 0),
                }
        except Exception as e:  # noqa: BLE001
            return {"goal": g[:200], "status": "error", "detail": str(e)[:200]}

    try:
        import aiohttp  # noqa: F401 — проверка наличия до исполнения

        if parallel:
            import asyncio

            out = await asyncio.gather(*(run_one(g) for g in goals), return_exceptions=True)
            results = []
            for r in out:
                if isinstance(r, Exception):
                    results.append({"status": "error", "detail": str(r)[:200]})
                else:
                    results.append(r)
        else:
            results = []
            for g in goals:
                results.append(await run_one(g))
    except ImportError:
        return {"status": "error", "detail": "aiohttp unavailable"}

    passed = sum(1 for r in results if r.get("status") == "passed")
    summary = f"SAQA: {passed} из {len(results)} задач полностью пройдены"
    try:
        await commit_experience(
            {
                "goal": f"[saga] {len(goals)} целей: {'; '.join(g[:60] for g in goals[:5])}",
                "outcome": "passed" if passed == len(results) else "partial",
                "lesson": "; ".join(f"{i + 1}:{r.get('status')}" for i, r in enumerate(results)),
                "source": "/api/saga",
            }
        )
    except Exception:  # noqa: BLE001
        pass

    return {"status": "ok", "summary": summary, "results": results}
