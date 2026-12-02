# LTM PgBouncer recall filter (B+)

**Date:** 2026-12-01  
**Status:** wave-1 on `main` (`ecd839fe`); wave-2 twins wired in tree (skill_loop / enhanced LTM / fast-path RAG) — commit when asked

**Scope:** wave-1 filter on recall inject only — no mass DELETE / corpus cull

## 1. Goal

Stop sticky PgBouncer/6432 runbook text from entering Victoria prompts via recall when the user did not ask about PgBouncer/DB pooling.

Root cause (Five Whys): sticky answers appear because recipe text is injected into the prompt (`ОПЫТ` / `РАНЕЕ ОБСУЖДАЛОСЬ` / Omni-RAG) before generation; crystals deny and evidence egress do not cover non-evidence chat inject.

## 2. Locked decisions

| Decision                   | Choice                                                                       |
| -------------------------- | ---------------------------------------------------------------------------- |
| Layer                      | **Recall filter** (not DELETE of ~6k nodes)                                  |
| Policy                     | **B+**: drop recipe-like chunks unless user text allows                      |
| Allow probe                | **`_user_msg_text` only** — never mutated `goal` after ОПЫТ/LTM/RAG          |
| Bare `pool`                | **Forbidden** in allow (blocks `EXPERT_POOL_MODE` free-pass)                 |
| Crystals / evidence egress | **Unchanged** (deny-always crystals; evidence refuse stays)                  |
| Rollback                   | `VICTORIA_LTM_PGBOUNCER_FILTER` default `1`; `0`/`false`/`off` = passthrough |

### Out of scope (wave-1)

- `skill_experience_loop.fetch_experience_lessons` twin
- `victoria_enhanced.solve` LTM recall block
- Changing crystal deny asymmetry
- Corpus cull / `DELETE FROM knowledge_nodes`
- Extra tests in `test_enhanced_search_quality_gate.py`

## 3. Predicate

Drop chunk iff:

```text
looks_like_pgbouncer_recipe(chunk)
AND NOT user_allows_pgbouncer_recall(user_text)
AND filter_env_enabled
```

Non-recipe chunks always kept. Empty user text → not allow.

## 4. Allow regex

`user_allows_pgbouncer_recall(user_text)` matches (case-insensitive):

```text
pgbouncer|pgbounce|default_pool_size|6432|pgbouncer\.ini|\bpool_mode\b|\bpool_size\b
```

No bare `\bpool\b`.

## 5. Helpers

Location: `src/agents/bridge/task_detector.py` next to `looks_like_pgbouncer_recipe`.

| Helper                                                               | Behavior                                       |
| -------------------------------------------------------------------- | ---------------------------------------------- |
| `user_allows_pgbouncer_recall(user_text) -> bool`                    | allow regex on user text                       |
| `filter_pgbouncer_recall_chunks(chunks, user_text) -> list[str]`     | drop recipe when not allow; env off → identity |
| `filter_pgbouncer_recall_joined(text, user_text, sep="\n\n") -> str` | split → filter → rejoin; all-drop → `""`       |

Log at info when drops: `[VICTORIA_BLEED] LTM/recall filtered N` (source tag in message).

## 6. Wire points

1. `victoria_server.chat_completions` — after fetch, **before** inject:
   - experience list (`ОПЫТ`)
   - LTM string from `get_recent_threads` (`РАНЕЕ ОБСУЖДАЛОСЬ`, split `\n\n`)
   - Omni-RAG hit texts before `КОНТЕКСТ ИЗ БАЗЫ ЗНАНИЙ`
   - allow always from `_user_msg_text`
2. `_fetch_experience_lessons(..., *, user_text: str = "")` — filter return with `user_text`, never `goal_text` for allow
3. `_get_long_term_memory_context(..., *, user_text: str = "")` — filter joined ctx before return; callers pass original user string

Chat inline LTM **must** call the joined helper itself (cannot rely only on `_get_long_term_memory_context` — different code path).

If filter empties a block → skip that inject (no empty prefix).

## 7. Tests

File: `knowledge_os/tests/test_first_line_file_reply.py` (extend beside `test_looks_like_pgbouncer_recipe`).

| #   | Input                                              | Expected                      |
| --- | -------------------------------------------------- | ----------------------------- |
| 1   | unrelated user + recipe chunk                      | drop                          |
| 2   | user mentions pgbouncer + recipe                   | keep                          |
| 3   | user says bare `pool` + recipe                     | drop                          |
| 4   | `6432` only in LTM chunk; user silent              | drop                          |
| 5   | user `порт 6432`                                   | keep                          |
| 6   | mutated goal has pgbouncer; clean `_user_msg_text` | not allow → drop              |
| 7   | env=`0`                                            | passthrough (recipe survives) |

## 8. Pre-mortem

1. Wire only `/run` helper → chat LTM still bleeds → **fix:** shared helper on chat inline path too.
2. Allow too wide (`6432` side-mention in user text) keeps some bleed → accept wave-1; tighten only with evidence.
3. Implementation uses mutated `goal` for allow → **fix:** fixture #6 red until fixed.

## 9. Acceptance (measurable)

- All 7 fixtures green
- Env=`1`, non-allow user: filtered output has **0** `looks_like_pgbouncer_recipe` hits
- Env=`0`: same input retains recipe
- Existing evidence-skip / egress / crystals-deny tests stay green
- Experience + LTM + Omni-RAG chat inject each filter once before goal mutation
- No `DELETE FROM knowledge_nodes` in the change set
- Live pulse after deploy: `8010/health=ok`, `pending/in_progress/queued=0`

## 10. Giants

- **First principles:** poison is inject, not corpus size.
- **KISS:** one pure helper + three chat wires + one `/run` LTM helper.
- **Strong opinions, weakly held:** B+ locked; change only with failing fixture evidence.

## 11. Council trail

- Explore inject map + council vote B → adversarial deltas (probe / no bare `pool` / per-chunk) → pin sites → spec self-review.
- Victoria live pairs on this topic returned channel `list_directory` / timeout — **not** used as vote evidence.
