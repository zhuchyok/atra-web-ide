# WS2 Memory Write Gate

**Date:** 2026-12-03  
**Status:** implemented in tree

## Goal

Stop NEW landfill (PgBouncer recipes, bare «готово», Symbol-find Error stubs) from entering `knowledge_nodes` via LTM/experience INSERT. No mass DELETE.

## Choke points

1. `cursor_method.should_reject_memory_write`
2. `LongTermMemory.save_thread` — gate `assistant_message`
3. `skill_experience_loop.commit_experience_lesson` — gate `lesson`
4. `victoria_server.commit_experience` — gate `lesson`

## Kill-switch

`VICTORIA_MEMORY_WRITE_GATE` default `1`; `0`/`false`/`off` = passthrough.
