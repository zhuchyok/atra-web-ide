# WS3 Behavioral Honesty Gate (wave-1)

**Date:** 2026-12-03  
**Status:** implemented offline (`scripts/cursor_behavioral_gate.py`)

## Goal

Second readiness signal beside keyword `GATE=swarm_ready`: classify canned answers as `hit|refuse|invent|other`. Ready only when invent-negative fixtures stay invent-free and expected classes match.

## Non-goals wave-1

- Do not edit `cursor_pair_gate.py`
- No live Victoria HTTP (`--live` → fail-closed: `live=unimplemented`, `GATE=behavioral_wait`, exit 2)
- No mass DELETE / Victoria runtime changes

## Files

- `scripts/cursor_behavioral_gate.py`
- `configs/evals/behavioral_honesty/fixtures.json`
- `knowledge_os/tests/test_cursor_behavioral_gate.py`

## Acceptance

```bash
python3 scripts/cursor_pair_gate.py          # unchanged
python3 scripts/cursor_behavioral_gate.py    # GATE=behavioral_ready
pytest knowledge_os/tests/test_cursor_behavioral_gate.py -q
```
