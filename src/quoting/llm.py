"""Pluggable language-model backends.

Every model call in the system goes through `LLMBackend.generate`, tagged with
the customer request it belongs to and the task it performs. That makes it
possible to swap a live model for recorded responses without touching any
other code.

  ReplayLLM      returns recorded responses in order, per (request, task).
                 Used by the demo and the tests. No network, no key.
  SmolagentsLLM  calls an OpenAI-compatible endpoint through smolagents.
                 Reads the API key from the environment at runtime.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol, runtime_checkable

# Task names used as replay keys. Tool routing uses "route:<agent name>".
TASK_PARSE = "parse_request"
TASK_MOOD = "classify_mood"
TASK_DISCOUNT = "classify_discount"
TASK_QUOTE = "write_quote"


def route_task(agent_name: str) -> str:
    return f"route:{agent_name}"


@runtime_checkable
class LLMBackend(Protocol):
    def generate(self, prompt: str, *, task: str, request_id: str) -> str:
        """Return the model's text response to a single user prompt."""


class ReplayExhaustedError(RuntimeError):
    """The code asked for a response that was not recorded."""


class MissingAPIKeyError(RuntimeError):
    """Live mode was requested without an API key in the environment."""


@dataclass(frozen=True)
class LLMCall:
    request_id: str
    task: str
    prompt: str
    response: str


class ReplayLLM:
    """Serve recorded responses: responses[request_id][task] is a list used in order.

    Calls are logged in `calls` (prompt included) so tests can check what the
    system asked, and `unused()` reports recordings that were never requested,
    which means the call sequence drifted from the recording.
    """

    def __init__(self, responses: Mapping[str, Mapping[str, list[str]]]) -> None:
        self._responses = {rid: {task: list(items) for task, items in tasks.items()}
                           for rid, tasks in responses.items()}
        self._cursor: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()
        self.calls: list[LLMCall] = []

    @classmethod
    def from_file(cls, path: str | Path) -> "ReplayLLM":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(raw["responses"])

    def generate(self, prompt: str, *, task: str, request_id: str) -> str:
        with self._lock:
            key = (request_id, task)
            recorded = self._responses.get(request_id, {}).get(task, [])
            index = self._cursor.get(key, 0)
            if index >= len(recorded):
                raise ReplayExhaustedError(
                    f"no recorded response #{index + 1} for request {request_id!r}, task {task!r}")
            self._cursor[key] = index + 1
            response = recorded[index]
            self.calls.append(LLMCall(request_id, task, prompt, response))
            return response

    def unused(self) -> dict[tuple[str, str], list[str]]:
        with self._lock:
            leftover = {}
            for rid, tasks in self._responses.items():
                for task, items in tasks.items():
                    used = self._cursor.get((rid, task), 0)
                    if used < len(items):
                        leftover[(rid, task)] = items[used:]
            return leftover


class SmolagentsLLM:
    """Live backend: an OpenAI-compatible chat model through smolagents.

    Environment variables (read when `from_env` is called, never at import):
      OPENAI_API_KEY   required
      OPENAI_MODEL     optional, default "gpt-4o-mini"
      OPENAI_BASE_URL  optional, for OpenAI-compatible proxies
    """

    DEFAULT_MODEL = "gpt-4o-mini"

    def __init__(self, *, model_id: str, api_key: str, api_base: str | None = None) -> None:
        try:
            import smolagents
        except ImportError as exc:  # pragma: no cover - depends on optional install
            raise ImportError(
                "Live mode needs smolagents. Install it with: pip install -r requirements-live.txt"
            ) from exc
        model_class = getattr(smolagents, "OpenAIServerModel", None) or smolagents.OpenAIModel
        self.model_id = model_id
        self._model = model_class(model_id=model_id, api_base=api_base, api_key=api_key)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "SmolagentsLLM":
        env = os.environ if environ is None else environ
        api_key = env.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            raise MissingAPIKeyError(
                "Set OPENAI_API_KEY in your environment to use live mode. "
                "The replay demo needs no key.")
        return cls(model_id=env.get("OPENAI_MODEL") or cls.DEFAULT_MODEL, api_key=api_key,
                   api_base=env.get("OPENAI_BASE_URL") or None)

    def generate(self, prompt: str, *, task: str, request_id: str) -> str:  # pragma: no cover
        message = self._model.generate(
            [{"role": "user", "content": [{"type": "text", "text": prompt}]}])
        return (message.content or "").strip()
