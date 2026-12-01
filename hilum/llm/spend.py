"""Process-local live LLM call counter with an optional hard budget and JSONL ledger.

Call ``record()`` immediately before every live provider request.

- ``LIVE_CALL_BUDGET``: positive int caps calls per process. Unset or empty means
  unlimited. Zero, negative, or non-integer values fail closed (every call raises).
- ``LLM_SPEND_LOG``: when set and non-empty, each recorded call appends one compact
  JSONL line to this path (parent directories are created as needed).
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path


class LiveBudgetExceeded(RuntimeError):
    pass


_lock = threading.Lock()
_count = 0


def _budget() -> int | None:
    raw = os.getenv("LIVE_CALL_BUDGET", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise LiveBudgetExceeded(f"invalid LIVE_CALL_BUDGET={raw!r}; refusing live call") from None


def record(provider: str, model: str, caller: str = "llm_router") -> int:
    """Count one live call and return its 1-based sequence number, or raise if over budget."""
    global _count
    with _lock:
        budget = _budget()
        seq = _count + 1
        if budget is not None and seq > budget:
            raise LiveBudgetExceeded(f"live call budget {budget} exhausted ({provider}/{model}, caller={caller})")
        log_path = os.getenv("LLM_SPEND_LOG", "").strip()
        if log_path:
            ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            line = json.dumps(
                {"ts": ts, "provider": provider, "model": model, "caller": caller, "seq": seq},
                separators=(",", ":"),
            )
            path = Path(log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        _count = seq
        return seq


def current_count() -> int:
    with _lock:
        return _count


def reset_for_tests() -> None:
    global _count
    with _lock:
        _count = 0
