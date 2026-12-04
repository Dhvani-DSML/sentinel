"""Structured JSONL trace of everything a run does."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _clip(value: Any, limit: int = 4000) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"…(+{len(value) - limit} chars)"
    if isinstance(value, dict):
        return {k: _clip(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_clip(v, limit) for v in value[:200]]
    return value


class Tracer:
    def __init__(self, run_dir: Path):
        self.run_dir = run_dir
        run_dir.mkdir(parents=True, exist_ok=True)
        self.path = run_dir / "trace.jsonl"
        self._fh = self.path.open("a", encoding="utf-8")
        self.t0 = time.monotonic()
        self.counts: dict[str, int] = {}

    def event(self, _event: str, /, **data: Any) -> None:
        self.counts[_event] = self.counts.get(_event, 0) + 1
        record = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                  "elapsed_s": round(time.monotonic() - self.t0, 3), "event": _event, **_clip(data)}
        self._fh.write(json.dumps(record, default=str) + "\n")
        self._fh.flush()

    def elapsed(self) -> float:
        return round(time.monotonic() - self.t0, 2)

    def close(self) -> None:
        self._fh.close()
