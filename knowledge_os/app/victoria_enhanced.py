import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

# Настройка логирования
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Заглушки для импортов, если они недоступны
REACT_AVAILABLE = True
EXTENDED_THINKING_AVAILABLE = True
SWARM_AVAILABLE = True
CONSENSUS_AVAILABLE = True
COLLECTIVE_MEMORY_AVAILABLE = True
HIERARCHICAL_AVAILABLE = True
RECAP_AVAILABLE = True
TOT_AVAILABLE = True
METACOGNITIVE_AVAILABLE = True
LIFECYCLE_AVAILABLE = True
EVOLVER_AVAILABLE = True
OBSERVABILITY_AVAILABLE = False
ENHANCED_CACHE_AVAILABLE = False
STATE_MACHINE_AVAILABLE = False

try:
    from app.config import ORCHESTRATION_V2_ENABLED
except ImportError:
    ORCHESTRATION_V2_ENABLED = False

try:
    from app.ai_core import run_smart_agent_async
except ImportError:
    try:
        from ai_core import run_smart_agent_async
    except ImportError:
        run_smart_agent_async = None


# Lazy imports for optional components - no stubs, real implementations only
# These are imported on demand in _safe_init_status_components() and _init_extended_thinking()
ReActAgent = None
ExtendedThinkingEngine = None
SwarmIntelligence = None
ConsensusAgent = None
CollectiveMemorySystem = None
HierarchicalOrchestrator = None
ReCAPFramework = None
TreeOfThoughts = None
MetacognitiveLearner = None
AgentLifecycleManager = None
AgentEvolver = None


class EventType(Enum):
    FILE_CREATED = "file_created"
    LOG_ERROR_DETECTED = "log_error_detected"
    PERFORMANCE_DEGRADED = "performance_degraded"
    SERVICE_DOWN = "service_down"
    DIALOGUE_REQUEST = "dialogue_request"
    EXPERT_RESPONSE = "expert_response"
    DIALOGUE_CONSENSUS = "dialogue_consensus"


def _extract_audit_file_path(goal: str) -> Optional[str]:
    if not goal:
        return None
    patterns = (
        r"(/app/[^\s,;:]+\.py)",
        r"(/Users/[^\s,;:]+\.py)",
        r"(knowledge_os/[^\s,;:]+\.py)",
    )
    for pattern in patterns:
        match = re.search(pattern, goal)
        if match:
            return match.group(1).rstrip(".,:;)")
    return None


def _resolve_existing_python_path(raw_path: str) -> Optional[str]:
    if not raw_path:
        return None
    clean = raw_path.strip()
    candidates = [clean]
    norm = clean.lstrip("./")
    candidates.extend(
        [
            f"/app/{norm}",
            f"/app/knowledge_os/{norm}",
        ]
    )
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


_MEMBERSHIP_NEEDLE_RE = re.compile(
    r"""(?P<q>['"])(?P<body>(?:(?!(?P=q)).)*)(?P=q)\s+(?:not\s+)?in\b""",
    re.IGNORECASE,
)


def _line_has_runtime_pip_install(line: str) -> bool:
    lowered = (line or "").lower()
    if "pip" not in lowered or "install" not in lowered:
        return False
    for m in _MEMBERSHIP_NEEDLE_RE.finditer(line or ""):
        body = m.group("body").lower()
        if "pip" in body and "install" in body:
            return False
    if "not in text" in lowered or "not in normalized" in lowered:
        return False
    if "subprocess." in lowered:
        return True
    if "os.system(" in lowered:
        return True
    return False


def _run_fast_security_audit(goal: str) -> Optional[str]:
    text = (goal or "").lower()
    is_file_check = "проверь файл" in text or "check file" in text
    if not is_file_check:
        return None
    if "pip install" not in text and "hardcoded" not in text and "секрет" not in text:
        return None

    raw_path = _extract_audit_file_path(goal or "")
    resolved_path = _resolve_existing_python_path(raw_path or "")
    if not raw_path:
        return "НЕ МОГУ ПРОВЕРИТЬ: путь к файлу не распознан в задаче."
    if not resolved_path:
        return f"ФАЙЛ НЕ НАЙДЕН: {raw_path}"

    try:
        with open(resolved_path, encoding="utf-8", errors="ignore") as handle:
            lines = list(handle.readlines())
    except Exception as err:
        return f"ПРОБЛЕМА\nФайл: {resolved_path}\nНе удалось прочитать файл: {err}"

    # INVARIANT (#65): scan ONLY ``lines`` from resolved_path — never goal/prompt text.
    if "pip install" in text:
        findings = []
        for idx, line in enumerate(lines, 1):
            if _line_has_runtime_pip_install(line):
                findings.append(f"{resolved_path}:{idx}: {line.strip()[:220]}")
        if findings:
            return (
                "ПРОБЛЕМА\n"
                f"Файл: {resolved_path}\n"
                "Найдены признаки runtime pip install:\n"
                + "\n".join(f"- {entry}" for entry in findings[:5])
            )
        return (
            "ОК\n"
            f"Файл: {resolved_path}\n"
            "Runtime вызовов pip install через subprocess/os.system/python -m pip install не обнаружено."
        )

    if "hardcoded" in text or "секрет" in text or "парол" in text:
        suspicious = []
        for idx, line in enumerate(lines[:30], 1):
            stripped = line.strip()
            lowered = stripped.lower()
            if not stripped or stripped.startswith("#"):
                continue
            if "=" not in stripped:
                continue
            if any(k in lowered for k in ("password", "passwd", "secret", "token", "api_key")):
                if any(
                    safe in lowered
                    for safe in ("os.getenv", "environ.get", "changeme", "example", "<secret>")
                ):
                    continue
                if re.search(r"=\s*[\"'][^\"']{3,}[\"']", stripped):
                    suspicious.append(f"{resolved_path}:{idx}: {stripped[:220]}")
        if suspicious:
            return (
                "ПРОБЛЕМА\n"
                f"Файл: {resolved_path}\n"
                "В первых 30 строках найдены потенциально hardcoded секреты/пароли:\n"
                + "\n".join(f"- {entry}" for entry in suspicious[:5])
            )
        return (
            "ОК\n"
            f"Файл: {resolved_path}\n"
            "В первых 30 строках hardcoded секреты/пароли не обнаружены."
        )

    return None


class VictoriaEnhanced:
    """
    Victoria Enhanced - Victoria с интеграцией всех новых компонентов
    """

    _run_smart_agent_async = run_smart_agent_async
    _local_router = None

    def __init__(
        self,
        model_name: str = "phi3.5:3.8b",
        use_react: bool = True,
        use_extended_thinking: bool = True,
        use_swarm: bool = True,
        use_consensus: bool = True,
        use_collective_memory: bool = True,
        use_metacognitive: bool = True,
        use_lifecycle: bool = True,
        use_evolver: bool = True,
    ):
        self.model_name = model_name
        self.use_react = use_react and REACT_AVAILABLE
        self.use_extended_thinking = use_extended_thinking and EXTENDED_THINKING_AVAILABLE
        self.use_swarm = use_swarm and SWARM_AVAILABLE
        self.use_consensus = use_consensus and CONSENSUS_AVAILABLE
        self.use_collective_memory = use_collective_memory and COLLECTIVE_MEMORY_AVAILABLE
        self.use_metacognitive = use_metacognitive and METACOGNITIVE_AVAILABLE
        self.use_lifecycle = use_lifecycle and LIFECYCLE_AVAILABLE
        self.use_evolver = use_evolver and EVOLVER_AVAILABLE

        # Инициализируем компоненты
        self.react_agent = None
        self.extended_thinking = None
        self.swarm = None
        self.consensus = None
        self.collective_memory = None
        self.hierarchical_orch = None
        self.task_delegator = None
        self.recap = None
        self.tot = None
        self.metacognitive = None
        self.lifecycle_manager = None
        self.evolver = None

        self.observability = None
        self.cache = None
        self.use_cache = False

        # Инициализация Event-Driven Architecture и Skill Registry
        self.event_bus = None
        self.file_watcher = None
        self.service_monitor = None
        self.deadline_tracker = None
        self.skill_registry = None
        self.skill_loader = None
        self.event_handlers = None
        self.monitoring_started = False

        # [SINGULARITY 24.7] Auto-start Event Bus and Sentinel
        if os.getenv("ENABLE_EVENT_MONITORING", "true").lower() == "true":
            try:
                from app.autonomous_sentinel import get_autonomous_sentinel
                from app.event_bus import EventType as BusEventType
                from app.event_bus import get_event_bus
                from app.victoria_event_handlers import VictoriaEventHandlers

                self.event_bus = get_event_bus()
                self.event_handlers = VictoriaEventHandlers(self)

                # Регистрация обработчиков
                self.event_bus.subscribe(
                    BusEventType.FILE_CREATED, self.event_handlers.handle_file_created
                )
                self.event_bus.subscribe(
                    BusEventType.LOG_ERROR_DETECTED, self.event_handlers.handle_log_error_detected
                )
                self.event_bus.subscribe(
                    BusEventType.PERFORMANCE_DEGRADED,
                    self.event_handlers.handle_performance_degraded,
                )
                self.event_bus.subscribe(
                    BusEventType.SERVICE_DOWN, self.event_handlers.handle_service_down
                )
                # Dialogue pipeline: route expert-specific requests into expert task queue
                # and accept expert responses / final consensus events.
                self.event_bus.subscribe(
                    BusEventType.DIALOGUE_REQUEST, self.event_handlers.handle_dialogue_request
                )
                self.event_bus.subscribe(
                    BusEventType.EXPERT_RESPONSE, self.event_handlers.handle_expert_response
                )
                self.event_bus.subscribe(
                    BusEventType.DIALOGUE_CONSENSUS,
                    self.event_handlers.handle_dialogue_consensus,
                )

                # Запуск шины и стража
                scheduled = False
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self.event_bus.start())
                    sentinel = get_autonomous_sentinel()
                    loop.create_task(sentinel.start())
                    scheduled = True
                except RuntimeError:
                    logger.warning(
                        "⚠️ [AUTO-START] No running event loop; defer Event Bus/Sentinel startup"
                    )
                except Exception:
                    # Keep startup robust in mixed runtime/test contexts.
                    logger.warning(
                        "⚠️ [AUTO-START] Failed to schedule Event Bus/Sentinel startup",
                        exc_info=True,
                    )

                self.monitoring_started = scheduled
                if scheduled:
                    logger.info("🚀 [AUTO-START] Event Bus and Autonomous Sentinel started")
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.warning(f"⚠️ [AUTO-START] Failed to start Event Bus/Sentinel: {e}")

        self._initialize_components()

    def _safe_init_status_components(self):
        """Ленивая инициализация lightweight-компонентов только для честного /status."""
        if self.skill_registry is None:
            try:
                from app.skill_registry import get_skill_registry
            except ImportError:
                from skill_registry import get_skill_registry
            try:
                self.skill_registry = get_skill_registry()
            except Exception:
                self.skill_registry = None
        if self.event_bus is None:
            try:
                from app.event_bus import get_event_bus
            except ImportError:
                try:
                    from event_bus import get_event_bus
                except ImportError:
                    get_event_bus = None
            try:
                if get_event_bus is not None:
                    self.event_bus = get_event_bus()
            except Exception:
                self.event_bus = None

    def _initialize_components(self):
        """Инициализировать доступные компоненты через lazy imports"""
        if self.use_react:
            try:
                from agents.react_agent import ReActAgent

                self.react_agent = ReActAgent(agent_name="Виктория", model_name=self.model_name)
                logger.info("✅ ReActAgent инициализирован")
            except ImportError:
                logger.debug("ℹ️ ReActAgent недоступен (модуль не найден)")
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.warning(f"⚠️ Ошибка инициализации ReActAgent: {e}")

        if self.use_extended_thinking:
            try:
                from extended_thinking import ExtendedThinkingEngine

                self.extended_thinking = ExtendedThinkingEngine(
                    model_name=self.model_name,
                    thinking_budget=15000,
                    max_steps=int(os.getenv("EXTENDED_THINKING_MAX_STEPS", "8")),  # [v150.20]
                    use_intelligent_routing=True,
                    dual_channel=True,
                )
                logger.info("✅ ExtendedThinkingEngine инициализирован")
            except ImportError:
                logger.debug("ℹ️ ExtendedThinkingEngine недоступен (модуль не найден)")
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.warning(f"⚠️ Ошибка инициализации ExtendedThinkingEngine: {e}")

        if self.use_swarm:
            try:
                from swarm_intelligence import SwarmIntelligence

                self.swarm = SwarmIntelligence(swarm_size=16, model_name=self.model_name)
                logger.info("✅ SwarmIntelligence инициализирован")
            except ImportError:
                logger.debug("ℹ️ SwarmIntelligence недоступен (модуль не найден)")
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.warning(f"⚠️ Ошибка инициализации SwarmIntelligence: {e}")

        if self.use_consensus:
            try:
                from consensus_agent import ConsensusAgent

                self.consensus = ConsensusAgent(model_name=self.model_name)
                logger.info("✅ ConsensusAgent инициализирован")
            except ImportError:
                logger.debug("ℹ️ ConsensusAgent недоступен (модуль не найден)")
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.warning(f"⚠️ Ошибка инициализации ConsensusAgent: {e}")

        if self.use_collective_memory:
            try:
                from collective_memory import CollectiveMemorySystem

                self.collective_memory = CollectiveMemorySystem()
                logger.info("✅ CollectiveMemorySystem инициализирован")
            except ImportError:
                logger.debug("ℹ️ CollectiveMemorySystem недоступен (модуль не найден)")
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.debug(f"ℹ️ Ошибка инициализации CollectiveMemorySystem: {e}")

    async def start(self):
        """Запуск фоновых компонентов мониторинга (вызывается при lifespan startup)."""
        self._safe_init_status_components()
        logger.info(
            "✅ [VictoriaEnhanced] start() вызван — мониторинг уже инициализирован в __init__"
        )

    async def stop(self):
        """Graceful stop hook for lifespan shutdown."""
        try:
            self.monitoring_started = False
        except Exception:
            pass

    async def _init_extended_thinking(self):
        """Ленивая инициализация Extended Thinking Engine."""
        if self.extended_thinking is None and EXTENDED_THINKING_AVAILABLE:
            try:
                from extended_thinking import ExtendedThinkingEngine

                self.extended_thinking = ExtendedThinkingEngine(
                    model_name=self.model_name,
                    thinking_budget=15000,
                    max_steps=int(os.getenv("EXTENDED_THINKING_MAX_STEPS", "8")),  # [v150.20]
                    use_intelligent_routing=True,
                    dual_channel=True,
                )
                logger.info("✅ [VICTORIA] ExtendedThinkingEngine инициализирован")
            except ImportError as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.warning(f"⚠️ ExtendedThinkingEngine недоступен: {e}")
                self.extended_thinking = None

    async def solve(self, goal: str, **kwargs):
        """
        Основной метод решения задач.
        [SINGULARITY 24.7] Added support for 'method' argument and proper LLM routing.
        [SINGULARITY 26.4] Extended Thinking полностью интегрирован.
        [SINGULARITY 28.0] LTM Integration: Recall memories before solving.
        [v149] expert_name: персона эксперта прокидывается во все LLM-вызовы
        (раньше жёстко "Виктория" — специалисты не использовали свои промпты).
        """
        method = kwargs.get("method", "auto")
        expert_name = kwargs.get("expert_name") or "Виктория"
        self._current_expert = expert_name
        category = kwargs.get("category") or self._categorize_task(goal)
        session_id = kwargs.get("session_id", "default")

        # Operational audits should avoid reasoning loops and use direct general execution path.
        g_low = (goal or "").lower()
        if ("аудит" in g_low or "deep-analysis" in g_low or "deep analysis" in g_low) and (
            "дашборд" in g_low or "dashboard" in g_low
        ):
            category = "general"

        # [SINGULARITY 28.0] Long-term Memory Recall
        ltm_context = ""
        try:
            from long_term_memory import get_ltm

            ltm = get_ltm()
            memories = await ltm.recall_memories(goal)
            if memories:
                contents = [str(m.get("content") or "")[:500] for m in memories]
                try:
                    from src.agents.bridge.task_detector import (
                        filter_pgbouncer_recall_chunks,
                    )

                    # Allow probe = solve goal (not post-LTM context). Prefer
                    # kwargs user_text when callers pass original utterance.
                    _allow = str(kwargs.get("user_text") or goal or "")
                    contents = filter_pgbouncer_recall_chunks(
                        contents, _allow, source="ltm_enhanced"
                    )
                except Exception as filt_err:  # noqa: BLE001
                    logger.debug("LTM pgbouncer filter skipped: %s", filt_err)
                if contents:
                    ltm_context = "\n📜 [LONG-TERM MEMORY]:\n"
                    for c in contents:
                        ltm_context += f"- {c}\n"
                    logger.info(
                        "🧠 [VICTORIA] Recalled %s memories for goal.",
                        len(contents),
                    )
        except Exception as ltm_err:
            # TODO: Convert f-string to %s formatting for performance
            logger.debug(f"LTM recall failed: {ltm_err}")

        # Inject LTM into context
        if ltm_context:
            kwargs["context"] = (kwargs.get("context") or "") + ltm_context

        logger.info(
            f"🧠 [VICTORIA] Solving goal: {goal[:50]}... (Method: {method}, Category: {category})"
        )

        # Operational goals (аудит дашборда): Department Heads + парсинг Veronica — лишняя задержка.
        skip_dept_heads = False
        try:
            from src.agents.bridge.task_detector import (
                is_operational_execution_goal as _is_op_goal,
            )

            skip_dept_heads = _is_op_goal(goal)
        except Exception:
            g = (goal or "").lower()
            skip_dept_heads = "аудит" in g and ("дашборд" in g or "dashboard" in g)

        # Backward-compatible Department Heads chain (used by tests and legacy flow).
        should_use_department_heads, dept_info = False, {}
        if not skip_dept_heads:
            try:
                should_use_department_heads, dept_info = await self._should_use_department_heads(
                    goal, category=category
                )
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.debug(f"Department heads pre-check failed: {e}")
                should_use_department_heads, dept_info = False, {}

        if should_use_department_heads:
            try:
                dept_result = await self._execute_with_task_distribution(
                    goal=goal,
                    veronica_prompt=dept_info.get("veronica_prompt", goal),
                    organizational_structure=dept_info.get("organizational_structure", {}),
                    department=dept_info.get("department", "Strategy/Data"),
                )
                if dept_result and dept_result.get("result"):
                    return dept_result
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                logger.warning(f"⚠️ Department heads flow failed, fallback to default solve: {e}")

        if method == "extended_thinking" and self.use_extended_thinking:
            await self._init_extended_thinking()
            if self.extended_thinking:
                try:
                    context = {
                        "kb_context": kwargs.get("context", ""),
                        "session_id": kwargs.get("session_id", "default"),
                    }
                    result = await self.extended_thinking.think(goal, context, category=category)
                    return {
                        "result": result.final_answer,
                        "thinking_steps": [
                            {
                                "step": s.step_number,
                                "thought": s.thought,
                                "conclusion": s.conclusion,
                            }
                            for s in result.thinking_steps
                        ],
                        "confidence": result.confidence,
                        "thinking_time": result.thinking_time_seconds,
                    }
                except Exception as e:
                    # TODO: Convert f-string to %s formatting for performance
                    logger.error(f"❌ Extended Thinking failed: {e}")
                    method = "auto"

        if VictoriaEnhanced._run_smart_agent_async is None:
            try:
                from ai_core import run_smart_agent_async

                VictoriaEnhanced._run_smart_agent_async = run_smart_agent_async
            except ImportError:
                try:
                    from app.ai_core import run_smart_agent_async

                    VictoriaEnhanced._run_smart_agent_async = run_smart_agent_async
                except ImportError:
                    pass

        if VictoriaEnhanced._run_smart_agent_async is not None:
            fast_audit_result = _run_fast_security_audit(goal)
            if fast_audit_result:
                return {"result": fast_audit_result, "method": "enhanced_fast_audit"}
            _default_llm_timeout = float(os.getenv("VICTORIA_ENHANCED_LLM_TIMEOUT_SEC", "1200"))
            _operational_llm_timeout = float(
                os.getenv("VICTORIA_ENHANCED_LLM_TIMEOUT_OPERATIONAL_SEC", "240")
            )
            llm_timeout = _operational_llm_timeout if skip_dept_heads else _default_llm_timeout
            try:
                llm_task = asyncio.create_task(
                    VictoriaEnhanced._run_smart_agent_async(
                        goal,
                        expert_name=getattr(self, "_current_expert", None) or "Виктория",
                        category=category,
                        local_router=VictoriaEnhanced._local_router,
                    )
                )
                done, _ = await asyncio.wait({llm_task}, timeout=llm_timeout)
                if not done:
                    logger.error(
                        "❌ [VICTORIA] LLM soft-timeout after %ss (goal_preview=%s)",
                        int(llm_timeout),
                        (goal or "")[:80],
                    )
                    # Не делаем task.cancel(): в этом стеке cancel может вызывать RecursionError.
                    return {
                        "result": f"Таймаут Enhanced LLM ({int(llm_timeout)}s). Сократите задачу.",
                        "method": "enhanced_llm_timeout",
                        "status": "failed",
                    }
                result = llm_task.result()
                return {"result": result}
            except Exception as e:
                # TODO: Convert f-string to %s formatting for performance
                import traceback as _tb

                logger.error(f"❌ [VICTORIA] LLM call failed: {e}\n{_tb.format_exc()[-1500:]}")
                return {"result": f"Ошибка вызова LLM: {e}"}

        return {"result": f"Solved: {goal}"}

    def _is_casual_chat(self, text: str) -> bool:
        """Detect short conversational messages that should not trigger orchestration."""
        t = (text or "").strip().lower()
        if not t:
            return False
        casual_markers = (
            "привет",
            "здравств",
            "как дела",
            "поболтать",
            "расскажи о себе",
            "что умеешь",
            "hello",
            "hi",
            "thanks",
            "спасибо",
            "пока",
            "ок",
            "okay",
        )
        if any(m in t for m in casual_markers):
            return True
        # Very short non-imperative phrases are likely chat.
        if len(t.split()) <= 2 and not any(
            verb in t for verb in ("сделай", "напиши", "создай", "проанализируй", "покажи")
        ):
            return True
        return False

    def _is_simple_veronica_request(self, text: str) -> bool:
        """Detect simple one-step local assistant requests."""
        t = (text or "").strip().lower()
        if not t:
            return False
        simple_patterns = (
            "покажи файл",
            "покажи файлы",
            "список файлов",
            "выведи список",
            "прочитай файл",
            "покажи список",
            "list files",
            "show file",
            "read file",
        )
        complex_patterns = (
            "сделай",
            "напиши код",
            "реализуй",
            "архитектур",
            "отч",
            "analyze",
            "refactor",
        )
        if any(p in t for p in complex_patterns):
            return False
        return any(p in t for p in simple_patterns)

    async def _should_delegate_task(self, goal: str) -> Tuple[bool, Dict[str, Any]]:
        """Legacy delegation guard used by tests with PREFER_EXPERTS_FIRST."""
        prefer_experts_first = os.getenv("PREFER_EXPERTS_FIRST", "false").lower() == "true"
        if prefer_experts_first and self._is_simple_veronica_request(goal):
            return True, {"agent": "Вероника", "reason": "simple_veronica_request"}
        return False, {}

    async def _should_use_department_heads(
        self, goal: str, category: Optional[str] = None
    ) -> Tuple[bool, Dict[str, Any]]:
        """Decide whether to route request through Department Heads orchestration."""
        if self._is_casual_chat(goal):
            return False, {}

        try:
            from app.department_heads_system import get_department_heads_system
        except ImportError:
            return False, {}

        system = get_department_heads_system(os.getenv("DATABASE_URL"))
        department = system.determine_department(goal)
        if not department:
            return False, {}

        dept_struct = {
            "departments": [
                {
                    "id": department,
                    "name": department,
                    "manager": {"id": 1, "name": "Department Head"},
                    "employees": [],
                    "employee_count": 1,
                }
            ],
            "total_departments": 1,
            "total_employees": 1,
        }
        veronica_prompt = (
            f"ЗАДАЧА: {goal}\nОТДЕЛ: {department}\nРазбей на подзадачи и распредели исполнителям."
        )
        return True, {
            "department": department,
            "veronica_prompt": veronica_prompt,
            "organizational_structure": dept_struct,
        }

    async def _synthesize_collected_results(
        self, goal: str, department: str, task_collection: Any
    ) -> str:
        """Synthesize department collection into final answer."""
        if task_collection is None:
            return ""
        if isinstance(task_collection, dict):
            return str(task_collection.get("aggregated_result", "") or "")
        aggregated = getattr(task_collection, "aggregated_result", "")
        if aggregated:
            return str(aggregated)
        return str(getattr(task_collection, "result", "") or "")

    async def _execute_with_task_distribution(
        self,
        goal: str,
        veronica_prompt: str,
        organizational_structure: Dict[str, Any],
        department: str,
    ) -> Dict[str, Any]:
        """Execute Department Heads task distribution chain."""
        from app.task_distribution_system import get_task_distribution_system

        task_dist = get_task_distribution_system(os.getenv("DATABASE_URL", ""))
        assignments = await task_dist.distribute_tasks_from_veronica_prompt(
            veronica_prompt,
            organizational_structure=organizational_structure,
            department=department,
            goal=goal,
        )
        reviewed_assignments = []
        for assignment in assignments or []:
            executed = await task_dist.execute_task_assignment(assignment)
            reviewed = await task_dist.manager_review_task(executed, goal)
            reviewed_assignments.append(reviewed)

        collection = await task_dist.department_head_collect_tasks(department, reviewed_assignments)
        synthesized = await self._synthesize_collected_results(goal, department, collection)
        return {
            "method": "task_distribution",
            "department": department,
            "result": synthesized,
            "collection": collection,
        }

    def _categorize_task(self, goal: str) -> str:
        if any(k in goal.lower() for k in ["код", "напиши", "создай", "write", "code"]):
            return "coding"
        if any(k in goal.lower() for k in ["анализ", "анализируй", "analysis", "analyze"]):
            return "reasoning"
        if any(k in goal.lower() for k in ["найди", "поиск", "search", "find"]):
            return "search"
        return "general"

    async def get_status(self) -> Dict[str, Any]:
        """
        [SINGULARITY 28.5] Detailed health status for gRPC Heartbeat.
        """
        import psutil

        try:
            process = psutil.Process(os.getpid())
            stats = {
                "cpu_usage": process.cpu_percent(),
                "memory_usage_mb": process.memory_info().rss / (1024 * 1024),
                "active_tasks": len(asyncio.all_tasks()),
            }
        except Exception:
            stats = {}

        self._safe_init_status_components()
        skills_count = 0
        if self.skill_registry is not None:
            try:
                skills_count = len(getattr(self.skill_registry, "skills", {}) or {})
            except Exception:
                skills_count = 0

        service_monitor_available = self.service_monitor is not None
        if not service_monitor_available:
            try:
                from app.service_monitor import ServiceMonitor as _ServiceMonitor  # noqa: F401

                service_monitor_available = True
            except Exception:
                service_monitor_available = False

        return {
            "monitoring_started": self.monitoring_started,
            "event_bus_available": self.event_bus is not None,
            "skill_registry_available": self.skill_registry is not None,
            "skills_count": skills_count,
            "file_watcher_available": self.file_watcher is not None,
            "service_monitor_available": service_monitor_available,
            "system_stats": stats,
        }
