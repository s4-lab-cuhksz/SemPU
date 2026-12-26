"""Live-content admission for literal whole-file writes, shared by all turns.

No request/history/prompt changes. Chunks, edits and shell commands retain their
existing execution semantics. Permission and ownership checks run before this.
"""
from contextlib import contextmanager
import hashlib
import os
import time

VERSION = 'literal-write-preflight-v1'


class WritePreflightMixin:
    @contextmanager
    def _write_preflight_lock(self, call):
        # Reuse the registry's RLock, including during the actual write. A check
        # outside it would race with another Runtime using the same tools.
        lock = None
        if call.name == 'write_file':
            with self.tools._condition:
                tool = self.tools._tools.get(call.name)
                if tool is not None:
                    lock = self.tools._lock_for(self.tools._metadata_for_tool(tool, call.arguments))
                    if not hasattr(self.tools, '_literal_write_records'):
                        self.tools._literal_write_records = {}
        if lock is None:
            yield
        else:
            with lock:
                yield

    def _write_preflight(self, state, call):
        if not self.output_guard_enabled or call.name != 'write_file':
            return None
        from .tools.workspace import WriteFileTool, MAX_DIRECT_WRITE_CHARS, is_frontier_report_path
        tool = self.tools._tools.get(call.name)
        # A plugin with this name may have additional effects: never memoize it.
        if type(tool) is not WriteFileTool:
            return None
        args = call.arguments
        content, path = args.get('content'), args.get('path')
        if (args.get('overwrite') is not True or not isinstance(content, str)
                or len(content) > MAX_DIRECT_WRITE_CHARS or not isinstance(path, str)
                or is_frontier_report_path(path)):
            return None
        started = time.perf_counter()
        try:
            target = tool.workspace.resolve(path, must_exist=False)
            if not target.is_file():
                return None
            # Path.write_text(newline=None) uses the platform newline. Preserve
            # exact bytes: do not strip whitespace or normalize existing files.
            expected = content.replace('\n', os.linesep).encode('utf-8')
            if target.stat().st_size != len(expected):
                return None
            current = target.read_bytes()
            current_sha = hashlib.sha256(current).hexdigest()
            expected_sha = hashlib.sha256(expected).hexdigest()
            if current_sha != expected_sha:
                return None
            content_sha = hashlib.sha256(content.encode('utf-8')).hexdigest()
        except (OSError, ValueError, UnicodeError):
            # An optimization must not turn a valid write-only permission into
            # failure or bypass the original tool's errors.
            return None
        canonical = os.path.normcase(str(target))
        signature = (content_sha, current_sha)
        records = self.tools._literal_write_records
        old = records.get(canonical)
        suppressed = old['suppressed_count'] + 1 if old and old['signature'] == signature else 1
        records[canonical] = {'signature': signature, 'suppressed_count': suppressed}
        repeat_count = suppressed + 1  # persisted bytes are the original result
        breaker = repeat_count >= 3
        result = {
            'ok': False, 'status': 'duplicate_write_suppressed',
            'not_executed': True, 'write_performed': False, 'chars_written': 0,
            'path': tool.workspace.relative(target), 'content_present': True,
            'completed': True, 'rerun_required': False,
            'duplicate_write_suppressed': True, 'repeat_count': repeat_count,
            'choose_new_action': repeat_count < 4, 'terminate_scope': repeat_count >= 4,
            'content_sha256': content_sha, 'expected_file_sha256': expected_sha,
            'current_file_sha256': current_sha,
            'error': ('The target already contains exactly this write. No write was executed. '
                      'Do not resubmit identical content to this path. Implement a real content '
                      'change, run the required check, work on an unfinished file, or report blocked.'),
        }
        if breaker:
            result['duplicate_tool_circuit_breaker'] = True
        self.tracer.emit('literal_write_preflight_suppressed', scope_id=self.scope_id,
                         step=state.step, request_id=state.inference_request_id,
                         call_id=call.id, path=result['path'], repeat_count=repeat_count,
                         content_sha256=content_sha, current_file_sha256=current_sha,
                         expected_file_sha256=expected_sha, executed=False,
                         seconds=time.perf_counter()-started)
        return result

    def _write_preflight_observe(self, call, result):
        # A changed or restored file starts a fresh sequence. Other paths never
        # reset a target's sequence; global workspace epochs are not consulted.
        if (call.name == 'write_file' and result.get('ok') is True
                and not result.get('duplicate_write_suppressed')):
            tool = self.tools._tools.get(call.name)
            try:
                target = tool.workspace.resolve(call.arguments.get('path'), must_exist=False)
                self.tools._literal_write_records.pop(os.path.normcase(str(target)), None)
            except (AttributeError, OSError, ValueError):
                pass
