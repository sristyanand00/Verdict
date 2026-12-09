"""Model providers for the agents, and strict structured output.

    provider = WriterProvider(make_writer(model), name="qwen")
    plan = structured(provider, prompt, AnalystPlan).value

``Provider`` is the one interface the agents use: ``complete(prompt) -> text``.
``ChatProvider`` is the agents' own line to any OpenAI-compatible chat API
(OpenAI, Ollama, Groq, vLLM): one user message and no system prompt, temperature
0, a per-role token limit and JSON mode. ``WriterProvider`` adapts every other
``SQLWriter`` (Gemini, ``FixedWriter``, test writers). A new vendor needs only a
class with ``complete``.

``structured`` turns a reply into a validated Pydantic object: it takes the
JSON object out of the reply, validates it strictly (unknown fields, wrong
types and missing fields are refused), and on failure asks once more with the
validation errors. If that fails too it raises StructuredOutputError; an
agent's output is never guessed or repaired.
"""

from __future__ import annotations

import contextlib
import http.client
import inspect
import json
import re
import socket
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, Literal, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from verdict.engine.llm import LLMError, SQLWriter

T = TypeVar("T", bound=BaseModel)

#: Longest reply accepted, in characters. A longer one is refused unread.
MAX_REPLY_CHARS = 60_000


class Provider(Protocol):
    name: str

    def complete(
        self, prompt: str, *, deadline: float | None = None, cancel_event: threading.Event | None = None,
        schema: type[BaseModel] | None = None,
    ) -> str:
        """One reply to ``prompt``. Raises LLMError when the model gives none.

        ``deadline`` (time.monotonic()) and ``cancel_event``: stop waiting and
        give up when either is reached, so a timed-out call does not keep
        working in the background. ``schema``: the Pydantic model the reply
        must match; a provider may pass it to the model (JSON-schema mode) or
        ignore it. The reply is validated by ``structured`` either way.
        """
        ...


class WriterProvider:
    """Any SQLWriter (``write(prompt, n) -> list[str]``) as a Provider."""

    def __init__(self, writer: SQLWriter, name: str = "writer"):
        self.writer = writer
        self.name = name

    def complete(
        self, prompt: str, *, deadline: float | None = None, cancel_event: threading.Event | None = None,
        schema: type[BaseModel] | None = None,
    ) -> str:
        """``schema`` is ignored: a writer has no JSON mode."""
        if cancel_event is not None and cancel_event.is_set():
            raise LLMError(f"{self.name}: cancelled")
        params = inspect.signature(self.writer.write).parameters
        kwargs = {k: v for k, v in (("deadline", deadline), ("cancel_event", cancel_event)) if k in params}
        replies = self.writer.write(prompt, 1, **kwargs)
        text = replies[0] if replies else ""
        if not text or not text.strip():
            raise LLMError(f"{self.name} gave no reply")
        return text


JsonMode = Literal["object", "schema", "none"]
JSON_MODES: tuple[str, ...] = ("object", "schema", "none")


class ChatProvider:
    """The agents' own line to an OpenAI-compatible chat API (``POST {base_url}/chat/completions``).

    OpenAI, Ollama, Groq and vLLM all accept the request. Only the standard
    library is used, like ``OpenAICompatWriter``. Unlike that writer:

    * one ``user`` message and **never a system prompt**: the agent prompt is
      the whole instruction (the SQL engine's prompts ask for a ```sql block,
      which contradicts the JSON the agents must return);
    * temperature 0 by default and a per-role ``max_tokens``;
    * JSON mode. ``json_mode``:
        "object"  ``response_format={"type": "json_object"}``
        "schema"  ``{"type": "json_schema", "json_schema": {name, schema, strict: false}}``
                  when ``complete`` gets a ``schema``, else as "object". Sent
                  non-strict: OpenAI's strict mode needs every property in
                  ``required`` and refuses keywords such as ``pattern`` and
                  ``maxLength``, while the agent schemas have optional fields
                  (``clarification_question``) and bounds. The schema guides the
                  model; ``structured`` still validates the reply strictly.
        "none"    no ``response_format`` (servers that refuse it)

    Raises LLMError on no reply, an HTTP error, a cancelled call or a passed
    deadline. ``last_usage`` holds the tokens the server reported for the
    last call, like the writers, for usage metering.
    """

    def __init__(
        self, base_url: str, model: str, *, api_key: str | None = None, json_mode: str = "object",
        max_tokens: int = 1000, temperature: float = 0.0, name: str = "chat", timeout_s: float = 120.0,
    ):
        if json_mode not in JSON_MODES:
            raise ValueError(f"json_mode must be one of {', '.join(JSON_MODES)}, not {json_mode!r}")
        self.base_url = base_url.rstrip("/")
        # Only http and https URLs are ever opened (checked here, refused per call).
        self._url_ok = urllib.parse.urlsplit(self.base_url).scheme in ("http", "https")
        self.model = model
        self.api_key = api_key
        self.json_mode = json_mode
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.name = name
        self.timeout_s = timeout_s
        self._usage = (0, 0)

    @property
    def last_usage(self) -> dict[str, int]:
        return {"prompt_tokens": self._usage[0], "completion_tokens": self._usage[1]}

    def _headers(self) -> dict[str, str]:
        # Cloud APIs behind Cloudflare (Groq) refuse Python's default User-Agent.
        h = {"Content-Type": "application/json", "User-Agent": "verdict/1.0"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def response_format(self, schema: type[BaseModel] | None) -> dict[str, Any] | None:
        if self.json_mode == "none":
            return None
        if self.json_mode == "schema" and schema is not None:
            return {"type": "json_schema", "json_schema": {
                "name": schema.__name__, "schema": schema.model_json_schema(), "strict": False}}
        return {"type": "json_object"}

    def payload(self, prompt: str, schema: type[BaseModel] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        fmt = self.response_format(schema)
        if fmt is not None:
            body["response_format"] = fmt
        return body

    def complete(
        self, prompt: str, *, deadline: float | None = None, cancel_event: threading.Event | None = None,
        schema: type[BaseModel] | None = None,
    ) -> str:
        import urllib.error
        import urllib.request

        self._usage = (0, 0)
        if cancel_event is not None and cancel_event.is_set():
            raise LLMError(f"{self.name}: cancelled")
        timeout = self.timeout_s
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LLMError(f"{self.name}: timed out before the request was sent")
            timeout = min(timeout, max(0.2, remaining))
        if not self._url_ok:
            raise LLMError(f"{self.name}: model server URL must be http or https: {self.base_url!r}")
        req = urllib.request.Request(  # noqa: S310  (http/https only: checked just above)
            f"{self.base_url}/chat/completions", data=json.dumps(self.payload(prompt, schema)).encode("utf-8"),
            headers=self._headers(), method="POST",
        )
        try:
            data = json.loads(_fetch(req, timeout, cancel_event).decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise LLMError(f"{self.name}: HTTP {e.code}: {detail}") from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            if cancel_event is not None and cancel_event.is_set():
                raise LLMError(f"{self.name}: cancelled") from None     # aborted mid-request
            # connection refused, timed out, a reply that is not JSON
            raise LLMError(f"{self.name}: {type(e).__name__}: {e}") from None
        # The answer may have arrived after the caller gave up: do not hand it back.
        if cancel_event is not None and cancel_event.is_set():
            raise LLMError(f"{self.name}: cancelled")
        try:
            usage = data.get("usage") or {}
            self._usage = (int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0))
            text = data["choices"][0]["message"]["content"] or ""
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as e:
            raise LLMError(f"{self.name}: unexpected reply shape ({type(e).__name__})") from None
        if not isinstance(text, str) or not text.strip():
            raise LLMError(f"{self.name} gave no reply")
        return text


#: How often a request in flight checks its cancel event, in seconds.
_CANCEL_POLL_S = 0.05


def _fetch(req: urllib.request.Request, timeout: float, cancel_event: threading.Event | None) -> bytes:
    """The response body of ``req``; with ``cancel_event``, abortable while it waits.

    The request runs in a helper thread and this call returns (``ConnectionAbortedError``)
    within ``_CANCEL_POLL_S`` of the cancel. The request's socket is shut down, so the
    server sees the client leave (OpenAI-compatible servers then stop generating) and,
    on Linux and macOS, the helper's blocked read ends at once; elsewhere it ends at the
    socket timeout, which the deadline bounds. Proxies and TLS work as with ``urlopen``:
    only the connection classes are wrapped, to keep a handle on the socket."""
    if cancel_event is None:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  (http/https: checked by the caller)
            return resp.read()
    conns: list[http.client.HTTPConnection] = []

    def tracked(cls):
        def make(host, **kw):
            conn = cls(host, **kw)
            conns.append(conn)
            return conn
        return make

    class _HTTP(urllib.request.HTTPHandler):
        def http_open(self, r):
            return self.do_open(tracked(http.client.HTTPConnection), r)

    class _HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, r):
            kw: dict[str, Any] = {"context": getattr(self, "_context", None)}
            if hasattr(self, "_check_hostname"):          # Python < 3.12
                kw["check_hostname"] = self._check_hostname
            return self.do_open(tracked(http.client.HTTPSConnection), r, **kw)

    out: dict[str, Any] = {}
    done = threading.Event()

    def run() -> None:
        try:
            with urllib.request.build_opener(_HTTP, _HTTPS).open(req, timeout=timeout) as resp:
                out["body"] = resp.read()
        except BaseException as e:  # noqa: BLE001  (handed to the caller below)
            out["error"] = e
        finally:
            done.set()

    threading.Thread(target=run, daemon=True, name="chat-request").start()
    while not done.wait(_CANCEL_POLL_S):
        if cancel_event.is_set():
            for c in conns:
                sock = getattr(c, "sock", None)
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.shutdown(socket.SHUT_RDWR)
            raise ConnectionAbortedError("cancelled")
    if "error" in out:
        raise out["error"]
    return out["body"]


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
        schema: type[BaseModel] | None = None,
    ) -> str:
        attempt = 0
        while True:
            try:
                return _complete(self.inner, prompt, deadline=deadline, cancel_event=cancel_event, schema=schema)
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
        #: the schema each call asked for (None when the caller gave none)
        self.schemas: list[type[BaseModel] | None] = []
        self._lock = threading.Lock()

    def complete(
        self, prompt: str, *, deadline: float | None = None, cancel_event: threading.Event | None = None,
        schema: type[BaseModel] | None = None,
    ) -> str:
        with self._lock:
            self.prompts.append(prompt)
            self.cancel_events.append(cancel_event)
            self.schemas.append(schema)
        return self._reply(prompt)


def _complete(provider: Any, prompt: str, *, deadline: float | None, cancel_event: threading.Event | None,
              schema: type[BaseModel] | None) -> str:
    """``provider.complete``, passing ``schema`` only to a provider that takes it, so a
    provider written before schemas existed (an outside wrapper, a test double) keeps working."""
    try:
        takes_schema = "schema" in inspect.signature(provider.complete).parameters
    except (TypeError, ValueError):
        takes_schema = False
    if takes_schema:
        return str(provider.complete(prompt, deadline=deadline, cancel_event=cancel_event, schema=schema))
    return str(provider.complete(prompt, deadline=deadline, cancel_event=cancel_event))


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
        text = _complete(provider, ask, deadline=deadline, cancel_event=cancel_event, schema=model)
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
