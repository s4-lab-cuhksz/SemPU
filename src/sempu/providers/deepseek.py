"""Official DeepSeek transport; credentials never enter audit records."""
import http.client
import io
import json
import time
import sys
import urllib.error
import uuid
import socket
import threading


class OfficialStreamResponse:
    """Pass SSE through without buffering it; retain deadline and honest usage logs."""
    def __init__(self, response, deadline_api, record, info):
        self.response, self.deadline_api, self.record, self.info = response, deadline_api, record, info
        self.headers, self.status = response.headers, response.status
        self.usage = None
        self.finish_reason = None
        self.returned_model = None
        self.reasoning_present = False
        self.done = False
        self.closed = False
        self.expired = threading.Event()
        self.timer = None
        deadline = deadline_api.current_deadline() if deadline_api else None
        if deadline is not None:
            self.timer = threading.Timer(max(0, deadline-time.monotonic()), self.interrupt)
            self.timer.daemon = True
            self.timer.start()

    def interrupt(self):
        self.expired.set()
        sock = getattr(getattr(getattr(self.response, 'fp', None), 'raw', None), '_sock', None)
        try:
            if sock is not None:sock.shutdown(socket.SHUT_RDWR)
            else:self.response.close()
        except (OSError, ValueError):pass

    def __enter__(self):return self
    def __exit__(self, *exc):self.close()
    def __iter__(self):return self
    def __next__(self):
        if self.deadline_api is not None:self.deadline_api.bounded_timeout(600)
        try:line = self.response.readline()
        except Exception:
            if self.expired.is_set():
                raise self.deadline_api.SelfcheckDeadlineExceeded('selfcheck_budget_exhausted: stream read interrupted') from None
            raise
        if self.expired.is_set():
            raise self.deadline_api.SelfcheckDeadlineExceeded('selfcheck_budget_exhausted: stream exceeded shared review deadline')
        if not line:raise StopIteration
        text = line.decode('utf8').strip()
        if text.startswith('data:'):
            text = text[5:].strip()
            if text == '[DONE]':self.done = True
            else:
                try:
                    item = json.loads(text)
                    if item.get('usage') is not None:self.usage = item['usage']
                    if item.get('model'):self.returned_model = item['model']
                    for choice in item.get('choices', []):
                        if choice.get('finish_reason') is not None:self.finish_reason = choice['finish_reason']
                        self.reasoning_present |= bool((choice.get('delta') or {}).get('reasoning_content'))
                except (ValueError, TypeError, AttributeError):pass  # Provider parser reports malformed frames.
        return line

    def close(self):
        if self.closed:return
        self.closed = True
        if self.timer:self.timer.cancel()
        self.response.close()
        self.record('api_events.jsonl', {**self.info, 'end':time.time(), 'http_status':self.status,
            'returned_model':self.returned_model, 'usage':self.usage, 'finish_reason':self.finish_reason,
            'reasoning_field_present':self.reasoning_present, 'stream':True,
            'stream_completed':self.done, 'client_closed_early':not self.done,
            'usage_complete':self.done and self.usage is not None,
            'deadline_expired':self.expired.is_set(), 'server_abort_confirmed':False})


def read_with_review_deadline(response, deadline_api):
    deadline=deadline_api.current_deadline() if deadline_api is not None else None
    if deadline is None:
        return response.read()
    remaining=deadline-time.monotonic()
    if remaining<=0:
        raise deadline_api.SelfcheckDeadlineExceeded('selfcheck_budget_exhausted: response deadline expired')
    expired=threading.Event()
    def interrupt():
        expired.set()
        # Shutdown the socket before close; close alone can wait on a blocked
        # buffered read. This is client-side cleanup, not a server billing claim.
        sock=getattr(getattr(getattr(response,'fp',None),'raw',None),'_sock',None)
        try:
            if sock is not None:sock.shutdown(socket.SHUT_RDWR)
            else:response.close()
        except (OSError,ValueError):pass
    timer=threading.Timer(remaining,interrupt);timer.daemon=True;timer.start()
    try:
        try:raw=response.read()
        except Exception:
            if expired.is_set():raise deadline_api.SelfcheckDeadlineExceeded('selfcheck_budget_exhausted: response read interrupted') from None
            raise
        if expired.is_set() or time.monotonic()>=deadline:
            raise deadline_api.SelfcheckDeadlineExceeded('selfcheck_budget_exhausted: response exceeded shared review deadline')
        return raw
    finally:timer.cancel()


def official_wire(request, original, record, scope, *args, **kwargs):
    body = json.loads(request.data)
    for name in ("chat_template_kwargs", "rid", "session_id", "session_params", "seed"):
        body.pop(name, None)
    request.data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last_error = None
    deadline_api = sys.modules.get("sempu.verification.selfcheck_deadline")
    for attempt in range(1, 4):
        call_kwargs = kwargs
        if deadline_api is not None and deadline_api.current_deadline() is not None:
            call_kwargs = dict(kwargs)
            call_kwargs["timeout"] = deadline_api.bounded_timeout(kwargs.get("timeout", 600))
        request_id, started = uuid.uuid4().hex, time.time()
        record("wire_requests.jsonl", {"id": request_id, "scope": scope, "start": started,
               "attempt": attempt, "model": body.get("model"), "message_count": len(body.get("messages", [])),
               "tool_count": len(body.get("tools", [])), "request_chars": len(request.data.decode("utf-8")),
               "endpoint_host": "api.deepseek.com", "requested_thinking": body.get("thinking")})
        try:
            if body.get('stream') is True:
                response = original(request, *args, **call_kwargs)
                return OfficialStreamResponse(response, deadline_api, record,
                    dict(id=request_id, scope=scope, start=started, attempt=attempt,
                         requested_model=body.get('model'), endpoint_host='api.deepseek.com'))
            with original(request, *args, **call_kwargs) as response:
                raw, headers, status = read_with_review_deadline(response,deadline_api), response.headers, response.status
            parsed = json.loads(raw)
            message = parsed.get("choices", [{}])[0].get("message") or {}
            content = message.get("content") or ""
            record("api_events.jsonl", {"id": request_id, "scope": scope, "start": started, "end": time.time(),
                   "attempt": attempt, "http_status": status, "requested_model": body.get("model"),
                   "returned_model": parsed.get("model"), "usage": parsed.get("usage"),
                   "finish_reason": parsed.get("choices", [{}])[0].get("finish_reason"),
                   "endpoint_host": "api.deepseek.com", "reasoning_field_present": bool(message.get("reasoning_content")),
                   "ordinary_content_thinking_marker": any(t in content for t in ("<think>", "</think>"))})
            output = io.BytesIO(raw)
            output.headers, output.status = headers, status
            return output
        except Exception as exc:
            last_error = exc
            code = getattr(exc, "code", None)
            transient = code in {408, 409, 429, 500, 502, 503, 504} or isinstance(
                exc, (urllib.error.URLError, TimeoutError, ConnectionError, http.client.RemoteDisconnected))
            # Do not store arbitrary HTTP bodies that could echo credentials.
            record("api_events.jsonl", {"id": request_id, "scope": scope, "start": started, "end": time.time(),
                   "attempt": attempt, "http_status": code, "requested_model": body.get("model"),
                   "error_type": type(exc).__name__, "transient": transient, "endpoint_host": "api.deepseek.com"})
            if deadline_api is not None and isinstance(exc,deadline_api.SelfcheckDeadlineExceeded):
                raise
            if transient and attempt < 3:
                delay = (2, 5)[attempt-1]
                if deadline_api is not None and deadline_api.current_deadline() is not None:
                    delay = min(delay, deadline_api.bounded_timeout(delay))
                time.sleep(delay)
                continue
            break
    raise RuntimeError(f"Official DeepSeek request failed: {type(last_error).__name__}") from None
