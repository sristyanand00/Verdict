"""Model providers for the agents, and strict structured output.

    provider = WriterProvider(make_writer(model), name="qwen")
    plan = structured(provider, prompt, AnalystPlan).value

``Provider`` is the one interface the agents use: ``complete(prompt) -> text``.
``WriterProvider`` adapts every existing ``SQLWriter`` (Gemini, OpenAI-style
APIs such as vLLM/Ollama, ``FixedWriter``), so a model configured for Ask works
for the agents unchanged. A new vendor needs only a class with ``complete``.

``structured`` turns a reply into a validated Pydantic object: it takes the
JSON object out of the reply, validates it strictly (unknown fields, wrong
types and missing fields are refused), and on failure asks once more with the
validation errors. If that fails too it raises StructuredOutputError; an
agent's output is never guessed or repaired.
"""

from __future__ import annotations

import inspect
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from verdict.engine.llm import LLMError, SQLWriter

T = TypeVar("T", bound=BaseModel)

#: Longest reply accepted, in characters. A longer one is refused unread.
MAX_REPLY_CHARS = 60_000


class Provider(Protocol):
    name: str

    def complete(
        self, prompt: str, *, deadline: float | None = None, cancel_event: threading.Event | None = None,
    ) -> str:
        """One reply to ``prompt``. Raises LLMError when the model gives none.

        ``deadline`` (time.monotonic()) and ``cancel_event``: stop waiting and
        give up when either is reached, so a timed-out call does not keep
        working in the background.
        """
        ...


class WriterProvider:
    """Any SQLWriter (``write(prompt, n) -> list[str]``) as a Provider."""

    def __init__(self, writer: SQLWriter, name: str = "writer"):
        self.writer = writer
        self.name = name

    def complete(
        self, prompt: str, *, deadline: float | None = None, cancel_event: threading.Event | None = None,
    ) -> str:
        if cancel_event is not None and cancel_event.is_set():
            raise LLMError(f"{self.name}: cancelled")
        params = inspect.signature(self.writer.write).parameters
        kwargs = {k: v for k, v in (("deadline", deadline), ("cancel_event", cancel_event)) if k in params}
        replies = self.writer.write(prompt, 1, **kwargs)
        text = replies[0] if replies else ""
        if not text or not text.strip():
            raise LLMError(f"{self.name} gave no reply")
        return text


#: Provider failures worth one more try: rate limits, server errors, timeouts, dropped connections.
_TRANSIENT = re.compile(
    r"\b(429|50[0-4]|rate.?limit|timed? ?out|timeout|temporar\w*|unavailable|overloaded|"
    r"connection (?:refused|reset|aborted)|connectionerror|remote ?disconnected)\b", re.IGNORECASE)


def is_transient(error: BaseException) -> bool:
    return isinstance(error, (LLMError, OSError)) and bool(_TRANSIENT.search(str(error)))


class RetryingProvider:
    """Retries a provider on transient failures, with backoff, within the call's deadline.

    Invalid output is not retried here (``structured`` re-asks with the problems);
    a cancelled or past-deadline call is never retried. ``retries`` counts the extra tries made."""

    def __init__(self, inner: Provider, retries: int = 1, backoff_s: float = 0.5):
        self.inner = inner
        self.name = inner.name
        self.max_retries = max(0, retries)
        self.backoff_s = backoff_s
        self.retries = 0

    def complete(
        self, prompt: str, *, deadline: float | None = None, cancel_event: threading.Event | None = None,
    ) -> str:
        attempt = 0
        while True:
            try:
                return self.inner.complete(prompt, deadline=deadline, cancel_event=cancel_event)
            except (LLMError, OSError) as e:
                wait = self.backoff_s * (2 ** attempt)
                out_of_time = deadline is not None and time.monotonic() + wait >= deadline
                cancelled = cancel_event is not None and cancel_event.is_set()
                if attempt >= self.max_retries or not is_transient(e) or out_of_time or cancelled:
                    raise
                attempt += 1
                self.retries += 1
                if cancel_event is not None:
                    if cancel_event.wait(wait):
                        raise
                else:
                    time.sleep(wait)


class ScriptedProvider:
    """Replies chosen by a function of the prompt. Records every prompt.

    For tests and offline demos. Thread-safe: the agents call it concurrently.
    """

    def __init__(self, reply: Callable[[str], str], name: str = "scripted"):
        self._reply = reply
        self.name = name
        self.prompts: list[str] = []
        #: the cancel_event of each call, in order (tests check timeouts cancel)
        self.cancel_events: list[threading.Event | None] = []
        self._lock = threading.Lock()

    def complete(
        self, prompt: str, *, deadline: float | None = None, cancel_event: threading.Event | None = None,
    ) -> str:
        with self._lock:
            self.prompts.append(prompt)
            self.cancel_events.append(cancel_event)
        return self._reply(prompt)


class StructuredOutputError(LLMError):
    """The model's replies did not validate. ``problems``: from the last reply."""

    def __init__(self, message: str, problems: list[str]):
        super().__init__(message)
        self.problems = problems


@dataclass(frozen=True)
class Structured(Generic[T]):
    value: T
    raw: str          # the reply that validated
    attempts: int     # 1, or 2 after a retry


def extract_json(text: str) -> dict:
    """The one JSON object in a reply (fences and prose around it are ignored).

    Every top-level ``{...}`` that parses as JSON counts; a reply with none, or
    with more than one (an example followed by the answer, say), is refused
    rather than guessed at. Raises ValueError.
    """
    if len(text) > MAX_REPLY_CHARS:
        raise ValueError(f"the reply is longer than {MAX_REPLY_CHARS} characters")
    decoder, found, i = json.JSONDecoder(), [], 0
    while (i := text.find("{", i)) != -1:
        try:
            obj, end = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            i += 1
            continue
        found.append(obj)
        i = end
    if not found:
        raise ValueError("the reply has no JSON object")
    if len(found) > 1:
        raise ValueError(f"the reply has {len(found)} JSON objects; send exactly one")
    return found[0]


def _problems(e: ValidationError) -> list[str]:
    return [f"{'.'.join(str(p) for p in err['loc']) or '(object)'}: {err['msg']}" for err in e.errors()]


def structured(
    provider: Provider, prompt: str, model: type[T], *, retries: int = 1,
    deadline: float | None = None, cancel_event: threading.Event | None = None,
) -> Structured[T]:
    """Ask ``provider`` and validate the reply as ``model`` (see the module docstring)."""
    ask = prompt
    problems: list[str] = []
    for attempt in range(1, retries + 2):
        text = provider.complete(ask, deadline=deadline, cancel_event=cancel_event)
        try:
            return Structured(model.model_validate_json(json.dumps(extract_json(text))), text, attempt)
        except ValueError as e:              # ValidationError is a ValueError
            problems = _problems(e) if isinstance(e, ValidationError) else [str(e)]
        ask = (
            f"{prompt}\n\nYOUR PREVIOUS REPLY WAS REJECTED. Problems:\n"
            + "\n".join(f"- {p}" for p in problems[:20])
            + "\nReply again with one JSON object that follows the schema exactly, and nothing else."
        )
    raise StructuredOutputError(
        f"{provider.name} did not return a valid {model.__name__} after {retries + 1} tries", problems,
    )
