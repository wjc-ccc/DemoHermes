"""Capture the input at the actual model/provider call, without credentials or reconstruction."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import logging
import threading
import time

logger = logging.getLogger(__name__)
_active_capture: ContextVar[dict | None] = ContextVar('model_request_context', default=None)


def record_provider_request(payload: dict, *, format: str) -> None:
    """Providers call this immediately before sending their prepared request body."""
    capture = _active_capture.get()
    if capture is not None:
        capture.update(format=format, payload=deepcopy(payload))


class RequestContextRecorder:
    def __init__(self, store=None, *, window: int = 100):
        self.store = store
        self.window = window
        self._lock = threading.RLock()
        self._turns: OrderedDict[str, dict[tuple[int, str, int], dict]] = OrderedDict()

    @contextmanager
    def capture(self, *, turn_id, iteration, attempt, provider, model, messages, tools, options):
        capture = dict(turn_id=turn_id, iteration=iteration or 1, purpose='main', attempt=attempt,
            provider=provider, model=model, started_at=int(time.time() * 1000), finished_at=None,
            status='attempted', error_text=None, format='model_input',
            payload=deepcopy(dict(messages=messages, tools=tools, **options)))
        token = _active_capture.set(capture)
        try:
            yield
        except BaseException as error:
            capture.update(status='failed', error_text=str(error))
            raise
        else:
            capture['status'] = 'succeeded'
        finally:
            _active_capture.reset(token)
            capture['finished_at'] = int(time.time() * 1000)
            if turn_id:
                with self._lock:
                    self._turns.setdefault(turn_id, {})[(capture['iteration'], 'main', attempt)] = capture
                    self._turns.move_to_end(turn_id)
                    while len(self._turns) > self.window:
                        self._turns.popitem(last=False)
                if self.store is not None:
                    try:
                        self.store.put(capture)
                    except Exception:
                        logger.exception('Failed to persist request context turn=%s iteration=%s attempt=%s', turn_id, iteration, attempt)

    def get(self, turn_id: str, iteration: int, purpose: str, attempt: int):
        if self.store is not None:
            result = self.store.get(turn_id, iteration, purpose, attempt)
            if result is not None:
                return result
        with self._lock:
            return deepcopy(self._turns.get(turn_id, {}).get((iteration, purpose, attempt)))
