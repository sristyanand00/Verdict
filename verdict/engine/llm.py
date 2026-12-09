"""The SQL writer: the only part of the engine that talks to an AI model.

    writer = GeminiWriter()
    writer.write(prompt, n=8) -> list of 8 reply texts

Everything else in the engine works with any object that has a
``write(prompt, n)`` method (the SQLWriter protocol). That is what lets Gemini
be swapped for base Qwen or trained Qwen without touching the rest of the
engine. Qwen is reached through OpenAICompatWriter (vLLM or Ollama).

The writer only writes. It never decides whether an answer is right; the
verifier and trust.py do that, whichever model wrote the SQL.

Caching: pass ``cache_dir`` and every reply is saved to disk, keyed by model,
temperature, prompt and attempt number. Running the same evaluation twice
then costs nothing and is not slowed by API rate limits. The product leaves
the cache off, so users always get fresh attempts.
"""

from __future__ import annotations

import hashlib
import http.client
import inspect
import json
import os
import threading
import time
import urllib.parse
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from pathlib import Path
from typing import Protocol

from verdict.config import REPO_ROOT
from verdict.engine.serving import PRODUCTION_DECODING

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"

#: Seconds to wait before each retry when the API says "too many requests"
#: (free-tier limits are per minute) or "busy". Then the call counts as failed.
RETRY_WAITS_S = (5, 20, 40)

#: Above 0 so the 8 attempts can differ. If every attempt were identical,
#: agreement would always be 8/8 and would say nothing about trust.
#: Set in verdict.engine.serving with the other decoding settings.
DEFAULT_TEMPERATURE = PRODUCTION_DECODING.temperature


class LLMError(RuntimeError):
    """Every attempt failed, e.g. a missing API key or no network."""


class SQLWriter(Protocol):
    def write(self, prompt: str, n: int) -> list[str]:
        """Return ``n`` independent replies to ``prompt``. A failed reply is ""."""
        ...


class _CountsTokens:
    """Adds up the tokens the API reports for the calls of the last write().

    ``last_usage`` is {"prompt_tokens", "completion_tokens"}; a count the API
    did not report stays 0. Used only for the provider's usage statistics.
    """

    def _reset_usage(self) -> None:
        self._usage_lock = threading.Lock()
        self._usage = [0, 0]

    def _add_usage(self, prompt_tokens, completion_tokens) -> None:
        lock = getattr(self, "_usage_lock", None)
        if lock is None:
            return
        with lock:
            self._usage[0] += int(prompt_tokens or 0)
            self._usage[1] += int(completion_tokens or 0)

    @property
    def last_usage(self) -> dict[str, int]:
        p, c = getattr(self, "_usage", (0, 0))
        return {"prompt_tokens": p, "completion_tokens": c}


class GeminiWriter(_CountsTokens):
    """Writes SQL with Google's Gemini API.

    The key and model come from the environment (GEMINI_API_KEY,
    GEMINI_MODEL), read from the repo's .env file if not already set.
    """

    def __init__(
        self,
        model: str | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        cache_dir: str | Path | None = None,
        max_parallel: int = 8,
    ):
        from dotenv import load_dotenv

        load_dotenv(REPO_ROOT / ".env")
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise LLMError("GEMINI_API_KEY is not set. Add it to the .env file.")

        from google import genai  # imported here so tests never need the SDK
        from google.genai import types

        # A call that hangs (free tier under load) fails after a minute instead
        # of holding the whole question until its time limit.
        self._client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=60_000))
        self.model = model or os.environ.get("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
        self.temperature = temperature
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.max_parallel = max_parallel

    # -- cache -------------------------------------------------------------

    def _cache_file(self, prompt: str, i: int) -> Path | None:
        if self.cache_dir is None:
            return None
        key = f"{self.model}|{self.temperature}|{i}|{prompt}"
        return self.cache_dir / f"{hashlib.sha256(key.encode()).hexdigest()[:24]}.json"

    # -- one call ----------------------------------------------------------

    def _one(
        self, prompt: str, i: int,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> tuple[str, str | None]:
        """Return (reply, error). Never raises."""
        if _is_cancelled(cancel_event, deadline):
            return "", "cancelled"
        cache = self._cache_file(prompt, i)
        if cache is not None and cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))["reply"], None

        from google.genai import types

        for wait_s in (*RETRY_WAITS_S, None):
            if _is_cancelled(cancel_event, deadline):
                return "", "cancelled"
            try:
                resp = self._client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=self.temperature),
                )
                reply = resp.text or ""
                meta = getattr(resp, "usage_metadata", None)
                if meta is not None:
                    self._add_usage(getattr(meta, "prompt_token_count", 0),
                                    getattr(meta, "candidates_token_count", 0))
                break
            except Exception as e:  # noqa: BLE001  (the Gemini SDK raises network, quota and safety types; classified below)
                err = f"{type(e).__name__}: {e}"
                # Only "too many requests" and "server busy" are worth waiting for.
                if wait_s is None or not any(code in err for code in ("429", "503")):
                    return "", err
                sleep_s = float(wait_s)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return "", "timed out"
                    sleep_s = min(sleep_s, remaining)
                if cancel_event is not None:
                    if cancel_event.wait(sleep_s):
                        return "", "cancelled"
                else:
                    time.sleep(sleep_s)

        if cache is not None:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"model": self.model, "reply": reply}), encoding="utf-8")
        return reply, None

    def write(
        self,
        prompt: str,
        n: int,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> list[str]:
        return self.write_batch([prompt] * n, cancel_event=cancel_event, deadline=deadline)

    def write_batch(
        self,
        prompts: list[str],
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> list[str]:
        self._reset_usage()
        n = len(prompts)
        results = _run_parallel_attempts(
            n, self.max_parallel,
            lambda i: _call_one(self._one, prompts[i], i, cancel_event=cancel_event, deadline=deadline),
            cancel_event=cancel_event, deadline=deadline,
        )
        errors = [err for _, err in results if err]
        # A failed call counts against agreement. If most calls failed, the
        # trust level would describe the API outage, not the answer, so stop.
        if len(errors) > n // 2:
            raise LLMError(f"{len(errors)} of {n} Gemini calls failed; first error: {errors[0][:300]}")
        return [reply for reply, _ in results]


def _is_cancelled(cancel_event: threading.Event | None, deadline: float | None) -> bool:
    if cancel_event is not None and cancel_event.is_set():
        return True
    return bool(deadline is not None and time.monotonic() >= deadline)


def _call_one(one_fn, *args, cancel_event: threading.Event | None, deadline: float | None):
    """Invoke ``_one`` passing cancel/deadline only when supported (test fakes may omit them)."""
    params = inspect.signature(one_fn).parameters
    kwargs: dict[str, object] = {}
    if "cancel_event" in params:
        kwargs["cancel_event"] = cancel_event
    if "deadline" in params:
        kwargs["deadline"] = deadline
    return one_fn(*args, **kwargs)


def _run_parallel_attempts(
    n: int,
    max_parallel: int,
    fn,
    cancel_event: threading.Event | None = None,
    deadline: float | None = None,
) -> list[tuple[str, str | None]]:
    """Run ``n`` attempts up to ``max_parallel`` at a time, stopping early on cancel/deadline."""
    if n <= 0:
        return []
    workers = max(1, min(n, max_parallel))
    if workers == 1:
        out: list[tuple[str, str | None]] = []
        for i in range(n):
            if _is_cancelled(cancel_event, deadline):
                raise LLMError("Request cancelled or timed out before completing attempts.")
            out.append(fn(i))
        return out

    pool = ThreadPoolExecutor(max_workers=workers)
    results: list[tuple[str, str | None]] = [("", "not started")] * n
    next_idx = 0
    in_flight: dict = {}
    try:
        while next_idx < n or in_flight:
            if _is_cancelled(cancel_event, deadline):
                for fut in in_flight:
                    fut.cancel()
                raise LLMError("Request cancelled or timed out before completing attempts.")
            while next_idx < n and len(in_flight) < workers:
                if _is_cancelled(cancel_event, deadline):
                    for fut in in_flight:
                        fut.cancel()
                    raise LLMError("Request cancelled or timed out before completing attempts.")
                fut = pool.submit(fn, next_idx)
                in_flight[fut] = next_idx
                next_idx += 1
            if in_flight:
                done, _ = wait_futures(in_flight.keys(), timeout=0.25, return_when=FIRST_COMPLETED)
                for fut in done:
                    idx = in_flight.pop(fut)
                    results[idx] = fut.result()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results


class OpenAICompatWriter(_CountsTokens):
    """Writes SQL with any server that speaks the OpenAI chat API.

    One class covers both places Qwen runs:

        vLLM on the college GPU   OpenAICompatWriter("http://gpu-pc:8000/v1", "verdict-qwen")
        Ollama on the laptop      OpenAICompatWriter("http://127.0.0.1:11434/v1", "verdict-qwen")

    The n attempts are n separate requests sent at the same time. vLLM batches
    them on the GPU. Ollama ignores the API's ``n`` option, so one request per
    attempt is the only way that works on both.

    Uses only the standard library, so the laptop needs no extra package to
    talk to Ollama.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        temperature: float = DEFAULT_TEMPERATURE,
        max_tokens: int = PRODUCTION_DECODING.max_tokens,
        timeout_s: float = 120.0,
        max_parallel: int = 8,
        system_prompt: str | None = None,
        api_key: str | None = None,
        top_p: float | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        # Checked here, refused where requests are made (a bad URL reads as "unreachable",
        # as before); only http and https URLs are ever opened.
        self._url_ok = urllib.parse.urlsplit(self.base_url).scheme in ("http", "https")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        #: None leaves top_p out of the request, so the server's default applies
        self.top_p = top_p
        self.timeout_s = timeout_s
        self.max_parallel = max_parallel
        self.system_prompt = system_prompt
        self.api_key = api_key

    def _headers(self) -> dict[str, str]:
        # Cloud APIs behind Cloudflare (Groq) refuse Python's default User-Agent.
        h = {"Content-Type": "application/json", "User-Agent": "verdict/1.0"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _one(
        self,
        prompt: str,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> tuple[str, str | None]:
        """Return (reply, error). Never raises."""
        import urllib.error
        import urllib.request

        if _is_cancelled(cancel_event, deadline):
            return "", "cancelled"

        timeout = self.timeout_s
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "", "timed out"
            timeout = min(timeout, max(0.2, remaining))

        messages = [{"role": "user", "content": prompt}]
        if self.system_prompt:
            messages.insert(0, {"role": "system", "content": self.system_prompt})
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if self.top_p is not None:
            payload["top_p"] = self.top_p
        body = json.dumps(payload).encode("utf-8")
        if not self._url_ok:
            return "", f"model server URL must be http or https: {self.base_url!r}"
        req = urllib.request.Request(  # noqa: S310  (http/https only: checked just above)
            f"{self.base_url}/chat/completions", data=body, headers=self._headers(), method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  (http/https only)
                data = json.loads(resp.read().decode("utf-8"))
            usage = data.get("usage") or {}
            self._add_usage(usage.get("prompt_tokens"), usage.get("completion_tokens"))
            return data["choices"][0]["message"]["content"] or "", None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            return "", f"HTTP {e.code}: {detail}"
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError,
                http.client.HTTPException) as e:
            # connection refused, timeout, bad JSON, or a reply that is not the expected object
            return "", f"{type(e).__name__}: {e}"

    def write(
        self,
        prompt: str,
        n: int,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> list[str]:
        return self.write_batch([prompt] * n, cancel_event=cancel_event, deadline=deadline)

    def write_batch(
        self,
        prompts: list[str],
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> list[str]:
        self._reset_usage()
        n = len(prompts)
        results = _run_parallel_attempts(
            n, self.max_parallel,
            lambda i: _call_one(self._one, prompts[i], cancel_event=cancel_event, deadline=deadline),
            cancel_event=cancel_event, deadline=deadline,
        )

        errors = [err for _, err in results if err]
        # Same rule as GeminiWriter: if most calls failed, the problem is the
        # server, not the question, so say so instead of returning a verdict.
        if len(errors) > n // 2:
            raise LLMError(
                f"{len(errors)} of {n} calls to {self.base_url} failed; first error: {errors[0][:300]}"
            )
        return [reply for reply, _ in results]

    def reachable(self, timeout_s: float = 2.0) -> bool:
        """True if the server answers GET /models. Used by /api/health."""
        import urllib.request

        if not self._url_ok:
            return False
        req = urllib.request.Request(f"{self.base_url}/models", headers=self._headers())  # noqa: S310  (http/https only)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310  (http/https only)
                return 200 <= resp.status < 300
        except (OSError, ValueError, http.client.HTTPException):
            return False


class FixedWriter:
    """Returns pre-written replies. Used by tests and offline demos.

    With fewer replies than ``n`` it cycles through them.
    """

    def __init__(self, replies: list[str]):
        if not replies:
            raise ValueError("FixedWriter needs at least one reply")
        self.replies = list(replies)
        self.prompts: list[str] = []

    def write(self, prompt: str, n: int) -> list[str]:
        self.prompts.append(prompt)
        return [self.replies[i % len(self.replies)] for i in range(n)]


class EmbeddingError(RuntimeError):
    """The embedding server could not embed the texts (unreachable, refused, or a bad reply)."""


class OpenAICompatEmbedder:
    """Texts to vectors with any server that speaks the OpenAI ``/embeddings`` API
    (OpenAI, Ollama, vLLM, LiteLLM). The ``Embedder`` of verdict/store/vectors.py.

        OpenAICompatEmbedder("http://127.0.0.1:11434/v1", "nomic-embed-text")
        OpenAICompatEmbedder("https://api.openai.com/v1", "text-embedding-3-small", api_key=...)

    ``dim`` is learnt from the first reply (or given). Standard library only.
    Raises EmbeddingError instead of returning a partial result.
    """

    def __init__(self, base_url: str, model: str, *, api_key: str | None = None, dim: int | None = None,
                 timeout_s: float = 60.0, batch_size: int = 64):
        self.base_url = base_url.rstrip("/")
        self._url_ok = urllib.parse.urlsplit(self.base_url).scheme in ("http", "https")
        self.model = model
        self.api_key = api_key
        self._dim = dim
        self.timeout_s = timeout_s
        self.batch_size = max(1, batch_size)

    @property
    def dim(self) -> int:
        if self._dim is None:
            self._dim = len(self.embed(["dimension probe"])[0])
        return self._dim

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "User-Agent": "verdict/1.0"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def _batch(self, texts: list[str]) -> list[list[float]]:
        import urllib.error
        import urllib.request

        if not self._url_ok:
            raise EmbeddingError(f"embedding server URL must be http or https: {self.base_url!r}")
        body = json.dumps({"model": self.model, "input": texts}).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310  (http/https only: checked just above)
            f"{self.base_url}/embeddings", data=body, headers=self._headers(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:  # noqa: S310  (http/https only)
                data = json.loads(resp.read().decode("utf-8"))
            items = sorted(data["data"], key=lambda d: d.get("index", 0))
            vectors = [[float(x) for x in d["embedding"]] for d in items]
        except urllib.error.HTTPError as e:
            raise EmbeddingError(f"HTTP {e.code} from the embedding server") from None
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as e:
            raise EmbeddingError(f"{type(e).__name__} from the embedding server") from None
        if len(vectors) != len(texts) or not vectors or any(len(v) != len(vectors[0]) for v in vectors):
            raise EmbeddingError("the embedding server returned the wrong number or size of vectors")
        if self._dim is not None and len(vectors[0]) != self._dim:
            raise EmbeddingError(f"expected {self._dim}-dimensional vectors, got {len(vectors[0])}")
        return vectors

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out: list[list[float]] = []
        items = list(texts)
        for i in range(0, len(items), self.batch_size):
            out += self._batch(items[i:i + self.batch_size])
        if out and self._dim is None:
            self._dim = len(out[0])
        return out
