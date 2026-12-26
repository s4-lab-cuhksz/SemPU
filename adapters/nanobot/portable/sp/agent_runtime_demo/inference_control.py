from __future__ import annotations

import json
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ControlEventHandler = Callable[[str, dict[str, Any]], None]


class SGLangInferenceControl:
    """Best-effort cancellation and session-KV release for SGLang workers.

    A request id is globally unique, so sending abort/close to every worker in a
    small gateway pool is safe: only the worker that owns the request/session
    has anything to abort or release.  This avoids guessing gateway placement.
    """

    def __init__(
        self,
        worker_urls: list[str],
        *,
        gateway_url: str = "",
        gateway_model: str = "",
        worker_model_map: dict[str, str] | None = None,
        timeout_seconds: float = 5.0,
        abort_settle_seconds: float = 0.5,
        close_retry_count: int = 1,
        event_handler: ControlEventHandler | None = None,
    ) -> None:
        self.worker_urls = tuple(dict.fromkeys(url.rstrip("/") for url in worker_urls))
        self.gateway_url = gateway_url.rstrip("/")
        self.gateway_model = gateway_model
        self.worker_model_map = {
            url.rstrip("/"): model
            for url, model in (worker_model_map or {}).items()
            if url and model
        }
        unknown_model_workers = set(self.worker_model_map) - set(self.worker_urls)
        if unknown_model_workers:
            raise ValueError(
                "worker_model_map contains unknown workers: "
                + ", ".join(sorted(unknown_model_workers))
            )
        self.timeout_seconds = timeout_seconds
        self.abort_settle_seconds = max(0.0, abort_settle_seconds)
        self.close_retry_count = max(1, close_retry_count)
        self.event_handler = event_handler
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, min(8, len(self.worker_urls) * 2)),
            thread_name_prefix="sglang-control",
        )
        self._lock = threading.Lock()
        self._released_sessions: set[str] = set()
        self._session_workers: dict[str, str] = {}
        self._futures: list[Future] = []
        self._closed = False

    def model_for_worker(self, worker_url: str) -> str:
        """Resolve the physical backend model selected behind a logical VSR alias."""

        return self.worker_model_map.get(worker_url.rstrip("/"), "")

    def register_session_worker(self, session_id: str, worker_url: str) -> None:
        """Remember the authoritative Gateway placement for a live session."""
        normalized = worker_url.rstrip("/")
        if normalized not in self.worker_urls:
            raise ValueError(f"gateway selected an unknown worker: {normalized}")
        with self._lock:
            existing = self._session_workers.get(session_id)
            if existing is not None and existing != normalized:
                raise ValueError(
                    f"session {session_id} changed workers: {existing} -> {normalized}"
                )
            self._session_workers[session_id] = normalized

    def cancel_attempt_async(
        self,
        *,
        rid: str,
        session_id: str,
        branch_id: str,
        attempt_id: str,
        reason: str,
    ) -> Future | None:
        if not self.worker_urls or not session_id:
            return None
        with self._lock:
            if session_id in self._released_sessions:
                return None
            self._released_sessions.add(session_id)
            future = self._executor.submit(
                self._cancel_and_release,
                rid,
                session_id,
                branch_id,
                attempt_id,
                reason,
            )
            self._futures.append(future)
            return future

    def release_timeout_seconds(self) -> float:
        return (
            self.timeout_seconds
            * max(1, len(self.worker_urls))
            * (1 + self.close_retry_count)
            + self.abort_settle_seconds * self.close_retry_count
            + 1.0
        )

    def _cancel_and_release(
        self,
        rid: str,
        session_id: str,
        branch_id: str,
        attempt_id: str,
        reason: str,
    ) -> dict[str, Any]:
        started = time.monotonic()
        with self._lock:
            owner = self._session_workers.get(session_id)
        placement_lookup = {"ok": True, "skipped": True}
        if owner is None and self.gateway_url and rid:
            placement_lookup = self._lookup_gateway_worker(rid)
            candidate = placement_lookup.get("worker_url")
            if candidate in self.worker_urls:
                owner = candidate
        targets = (owner,) if owner else self.worker_urls
        results = []
        for worker_url in targets:
            abort = self._post(worker_url, "/abort_request", {"rid": rid}) if rid else {
                "ok": True,
                "skipped": True,
            }
            results.append({"worker_url": worker_url, "abort": abort})
        # /abort_request acknowledges scheduler receipt, not completion.  Give
        # the running request time to pass its next safe point and release its
        # lock_ref before close_session walks and frees the tagged radix leaf.
        if rid and self.abort_settle_seconds:
            time.sleep(self.abort_settle_seconds)
        for attempt in range(self.close_retry_count):
            if attempt and self.abort_settle_seconds:
                time.sleep(self.abort_settle_seconds)
            for item in results:
                close = self._post(
                    item["worker_url"],
                    "/close_session",
                    {"session_id": session_id},
                )
                item.setdefault("close_attempts", []).append(close)
                item["close"] = close
        # The gateway's cache-aware tree is only an approximate shadow index.
        # Worker /close_session does not update it, so explicitly invalidate
        # this request id after the worker has released its session KV.
        gateway_invalidation = {"ok": True, "skipped": True}
        if self.gateway_url and rid:
            gateway_body = {"rid": rid}
            if self.gateway_model:
                gateway_body["model"] = self.gateway_model
            gateway_invalidation = self._post(
                self.gateway_url,
                "/internal/cache-aware/invalidate",
                gateway_body,
            )
            if gateway_invalidation.get("status") in {404, 405}:
                gateway_invalidation["unavailable"] = True
                gateway_invalidation["skipped"] = True
        worker_release_ok = all(
            item["abort"].get("ok") and item["close"].get("ok")
            for item in results
        )
        metadata_cleanup_ok = bool(
            gateway_invalidation.get("ok")
            or gateway_invalidation.get("skipped")
        )
        payload = {
            "branch_id": branch_id,
            "attempt_id": attempt_id,
            "rid": rid,
            "session_id": session_id,
            "reason": reason,
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
            "abort_settle_ms": round(self.abort_settle_seconds * 1000, 3),
            "close_retry_count": self.close_retry_count,
            "workers": results,
            "targeting": "mapped_worker" if owner else "pool_fanout",
            "placement_lookup": placement_lookup,
            "gateway_invalidation": gateway_invalidation,
            "worker_release_ok": worker_release_ok,
            "metadata_cleanup_ok": metadata_cleanup_ok,
            "ok": worker_release_ok,
        }
        if self.event_handler is not None:
            self.event_handler("inference_session_released", payload)
        return payload

    def _lookup_gateway_worker(self, rid: str) -> dict[str, Any]:
        query: dict[str, str] = {"rid": rid}
        if self.gateway_model:
            query["model"] = self.gateway_model
        request = Request(
            self.gateway_url
            + "/internal/cache-aware/assignments?"
            + urlencode(query),
            method="GET",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                body = json.loads(response.read().decode("utf-8"))
            workers = {
                item.get("worker_url", "").rstrip("/")
                for item in body.get("assignments", [])
                if isinstance(item, dict)
            }
            if len(workers) == 1:
                return {
                    "ok": True,
                    "status": response.status,
                    "worker_url": workers.pop(),
                    "count": body.get("count", 0),
                }
            return {
                "ok": False,
                "status": response.status,
                "error": "request id does not map to exactly one worker",
                "count": body.get("count", 0),
            }
        except (HTTPError, URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": str(exc)}

    def _post(self, base_url: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        request = Request(
            base_url + path,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
                result = {"ok": 200 <= response.status < 300, "status": response.status}
                if raw:
                    try:
                        result["body"] = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        result["body"] = raw.decode("utf-8", errors="replace")[:1000]
                return result
        except HTTPError as exc:
            return {
                "ok": False,
                "status": exc.code,
                "error": exc.read().decode("utf-8", errors="replace")[:1000],
            }
        except (URLError, OSError, TimeoutError) as exc:
            return {"ok": False, "error": str(exc)}

    def wait_for_pending(self) -> list[dict[str, Any]]:
        """Wait for already-submitted release jobs without accepting new work."""

        with self._lock:
            futures = list(self._futures)
            self._futures.clear()
        results = []
        wait_timeout = self.release_timeout_seconds()
        for future in futures:
            try:
                results.append(future.result(timeout=wait_timeout))
            except BaseException as exc:
                results.append({"ok": False, "error": str(exc)})
        return results

    def close(self, *, wait: bool = True) -> list[dict[str, Any]]:
        """Stop accepting cleanup jobs.

        ``wait=False`` is the response fast path: all release jobs keep running
        concurrently in the control pool, while the accepted winner can be
        returned immediately.  Call :meth:`wait_for_pending` later when a test,
        process shutdown hook, or observability pipeline needs final receipts.
        """

        with self._lock:
            first_close = not self._closed
            self._closed = True
        if first_close:
            self._executor.shutdown(wait=False, cancel_futures=False)
        if not wait:
            return []
        results = self.wait_for_pending()
        # A second shutdown is harmless and gives callers the traditional
        # synchronous close guarantee when they explicitly request it.
        self._executor.shutdown(wait=True, cancel_futures=False)
        return results
