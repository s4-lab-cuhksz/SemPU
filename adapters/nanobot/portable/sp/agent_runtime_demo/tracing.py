import json
import sys
import threading
import time
from pathlib import Path
from typing import Any


class JsonlTracer:
    def __init__(self, path: Path | None = None, echo: bool = True):
        self.path = path
        self.echo = echo
        self._lock = threading.Lock()
        self._sequence = 0
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event: str, **data: Any) -> dict[str, Any]:
        with self._lock:
            self._sequence += 1
            record = {
                "sequence": self._sequence,
                "timestamp": time.time(),
                "monotonic_ns": time.monotonic_ns(),
                "event": event,
                **data,
            }
            line = json.dumps(record, ensure_ascii=False, sort_keys=True)
            if self.echo:
                print(line, file=sys.stderr)
            if self.path is not None:
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            return record
