"""What the API server knows about: databases, models, the app store.

Everything that changes between setups (laptop, college GPU, demo day) comes
from environment variables, so the same code runs everywhere:

    VERDICT_APP_DB          path of data/app.db
    VERDICT_OLIST_PATH      path of the Olist SQLite file
    VERDICT_DATABASES       databases offered, comma-separated ids (see KNOWN_DATABASES)
    VERDICT_QWEN_URL        OpenAI-compatible server, e.g. http://127.0.0.1:11434/v1
    VERDICT_QWEN_MODEL      model name on that server, e.g. verdict-qwen (old engine, SQL-only)
    VERDICT_AGENT_QWEN_MODEL
                            pinned Ollama tag of the 7B agent model (model id "qwen-coder-7b",
                            default qwen2.5-coder:7b-instruct-q4_K_M)
    VERDICT_AGENT_QWEN_JSON_MODE
                            how the agents ask it for JSON: object | schema | none (default schema)
    VERDICT_AGENT_LLAMA_MODEL
                            pinned Ollama tag of Llama 3.1 8B (model id "llama31-8b"); empty
                            (default) leaves it out. The server roster's challenger.
    VERDICT_AGENT_LLAMA_JSON_MODE
                            object | schema | none (default schema)
    VERDICT_AGENT_MISTRAL_MODEL
                            pinned Ollama tag of Mistral NeMo 12B (model id "mistral-nemo-12b");
                            empty (default) leaves it out. VERDICT_AGENT_MISTRAL_JSON_MODE likewise.
    VERDICT_AGENT_OLLAMA_URL
                            Ollama server of the agent models (default VERDICT_QWEN_URL); per model:
                            VERDICT_AGENT_QWEN_URL, VERDICT_AGENT_LLAMA_URL,
                            VERDICT_AGENT_MISTRAL_URL
    VERDICT_MODELS_FILE     optional JSON file listing models (replaces the defaults)
    VERDICT_ATTEMPTS        Arena: attempts per question for the own models (default 8)
    VERDICT_CORS_ORIGINS    comma-separated website addresses allowed to call the API
    GEMINI_API_KEY          only if Gemini is used

Accounts and credits:

    VERDICT_ADMIN_EMAIL, VERDICT_ADMIN_PASSWORD
                            the provider account, created on startup if missing
    VERDICT_SIGNUP_CREDITS  starting credits for a new account (default 20)
    VERDICT_PRICE_ASK       credits for one question (default 1)
    VERDICT_PRICE_ARENA_OUTSIDE_MODEL
                            credits per outside model in a live Arena run (default 1)
    VERDICT_AUTH_RATE       login and signup tries per minute per IP (default 10)
    VERDICT_CACHE           "off" answers every question fresh (default on)

Limits for a public server:

    VERDICT_UPLOADS         "off" turns file uploads off (default on)
    VERDICT_UPLOAD_TTL_HOURS
                            delete uploads older than this (default 0: keep)
    VERDICT_ASK_TIMEOUT_S   stop an ask after this many seconds (default 180)
    VERDICT_ASK_RATE        questions per user per minute (default 10)
    VERDICT_MAX_CONCURRENT_ASKS
                            fresh asks running at once (default 2)
    VERDICT_QUEUE_WAIT_S    how long an ask waits for a free slot (default 60)

Live Model Arena:

    VERDICT_ARENA_OUTSIDE   "on" lets the Arena call outside models such as Gemini
                            (default off, so no outside API quota is used)
    VERDICT_ARENA_OUTSIDE_ATTEMPTS
                            attempts asked of an outside model (default 8)
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any

from verdict.agents.budget import StageShares
from verdict.agents.provider import JSON_MODES
from verdict.agents.roster import ROLES, AgentDecoding, RosterPolicy, parse_vendors
from verdict.config import REPO_ROOT, data_root, db_path, results_root
from verdict.connectors.registry import SchemaCache
from verdict.engine.llm import FixedWriter, GeminiWriter, OpenAICompatWriter, SQLWriter
from verdict.engine.prompts import get_version
from verdict.engine.serving import PRODUCTION_DECODING, qwen_prompt_version
from verdict.secretbox import SecretBox, secretbox_from_env
from verdict.store.db import Store, open_store
from verdict.store.scope import SYSTEM, use_scope
from verdict.verifier.safety import read_only_uri

DEFAULT_ATTEMPTS = 8
DEFAULT_SIGNUP_CREDITS = 20
DEFAULT_PRICE_ASK = 1
DEFAULT_PRICE_ARENA = 1
DEFAULT_AUTH_RATE = 10
#: A whole ask (all attempts and queries) past this many seconds is stopped
#: and not charged.
DEFAULT_ASK_TIMEOUT_S = 180
#: Questions per user per minute.
DEFAULT_ASK_RATE = 10
#: Fresh asks running at the same time. A CPU model slows down for everyone
#: when more run at once, so the rest wait, up to DEFAULT_QUEUE_WAIT_S.
DEFAULT_MAX_CONCURRENT_ASKS = 2
DEFAULT_QUEUE_WAIT_S = 60
#: Uploads expire after a week unless VERDICT_UPLOAD_TTL_HOURS says otherwise (0 keeps them).
DEFAULT_UPLOAD_TTL_HOURS = 168
#: Per-user upload quota (the provider has none).
DEFAULT_UPLOAD_MAX_FILES = 20
DEFAULT_UPLOAD_MAX_TOTAL_MB = 500


def _on(value: str) -> bool:
    return value.strip().lower() not in ("off", "0", "false", "no")


# -- databases ---------------------------------------------------------------

@dataclass(frozen=True)
class Database:
    id: str
    name: str
    path: Path
    source: str  # "preloaded" or "upload"
    #: who uploaded it; None for preloaded databases (everyone may use those)
    owner: str | None = None
    #: one line about the data, shown in the database picker
    description: str = ""
    engine: str = "sqlite"
    dsn: str = ""
    #: when it was uploaded (ISO time); empty for preloaded databases
    created_at: str = ""
    #: the org (tenant) an upload belongs to; None for preloaded databases
    org_id: str | None = None
    #: tenant connections (source "connection"): builds the read-only connector, decrypting
    #: the settings just in time, and reads the cached schema profile
    connector_factory: Callable[[], Any] | None = field(default=None, repr=False, compare=False)
    profile_loader: Callable[[], dict] | None = field(default=None, repr=False, compare=False)

    def visible_to(self, user: dict | None) -> bool:
        """Preloaded SQLite databases are for everyone; an upload for the
        members of its org and the provider. A database on another engine
        (Postgres) only for the provider: it has no SQLite authorizer, so its
        safety rests on the filter and the database role. ``user`` None means
        a trusted internal caller."""
        if user is None:
            return True
        if self.source == "connection":
            # An org's own data source, with its credentials: its members only. Not even the
            # platform admin uses another org's connection.
            return self.org_id is not None and user.get("org_id") == self.org_id
        if user.get("role") == "admin":
            return True
        if self.engine != "sqlite":
            return False
        if self.source != "upload":
            return True
        return self._same_org(user)

    def _same_org(self, user: dict) -> bool:
        """True if ``user`` is in this upload's org. An upload made before orgs
        and never backfilled (org_id None) falls back to its uploader only."""
        if self.org_id is None:
            return user.get("id") == self.owner
        return user.get("org_id") == self.org_id

    def knowledge_editable_by(self, user: dict | None) -> bool:
        """Who may add meanings, approved examples and known numbers.

        Knowledge goes into the prompt of every user of the database, so on a
        shared (preloaded) database only the provider may write it. Otherwise
        one account could steer everyone's answers and make all 8 attempts
        agree on a wrong one. On an upload, its uploader or the owner of its
        org may write it. ``user`` None means a trusted internal caller.
        """
        if user is None or user.get("role") == "admin":
            return True
        if self.source != "upload" or not self._same_org(user):
            return False
        return user.get("id") == self.owner or user.get("org_role") == "owner"

    @property
    def available(self) -> bool:
        if self.source == "connection":            # reachable or not shows on first use / the connection test
            return True
        if self.engine == "postgres":
            return bool(self.dsn)
        return self.path.is_file()


#: Databases the server can offer: id -> (name, one line about it).
#: DemoShop is the built-in demo (verdict/demo_shop.py, examples/demo_shop/): it is
#: generated locally, so it works on a fresh clone. Olist and the BIRD dev databases
#: are optional downloads (BIRD dev was not used in training, which used BIRD train).
KNOWN_DATABASES: dict[str, tuple[str, str]] = {
    "demo_shop": ("DemoShop", "Demo online shop: customers, products, orders, items and refunds, 2024-2025."),
    "olist": ("Olist e-commerce", "Brazilian online shop: orders, items, payments, customers, sellers, reviews."),
    "financial": ("Czech bank", "Accounts, clients, loans, cards and transactions of a Czech bank. Coded values."),
    "formula_1": ("Formula 1", "Races, drivers, constructors, results, lap times and pit stops, 1950 onwards."),
    "european_football_2": ("European football", "Matches, teams, players and player ratings from European leagues."),
    "card_games": ("Magic: The Gathering cards", "Cards, sets, rulings, legalities and foreign names. Messy columns."),
    "california_schools": ("California schools", "Schools, SAT scores and free-meal numbers."),
    "codebase_community": ("Stats Q&A site", "Posts, users, comments, votes and badges of a Q&A site."),
    "debit_card_specializing": ("Fuel cards", "Customers, gas stations, products and monthly fuel spending."),
    "student_club": ("Student club", "Members, events, attendance, budget and expenses."),
    "superhero": ("Superheroes", "Superheroes, their powers, attributes and publishers."),
    "thrombosis_prediction": ("Thrombosis patients", "Patients, lab tests and examinations."),
    "toxicology": ("Toxicology molecules", "Molecules, atoms and bonds, with a carcinogenic label."),
}

#: Offered when VERDICT_DATABASES is not set: DemoShop first (the default), then
#: Olist and four hard BIRD databases, which show as unavailable until downloaded.
DEFAULT_DATABASES = "demo_shop,olist,financial,formula_1,european_football_2,card_games"


def _demo_shop_path(build: bool) -> Path:
    """DemoShop's file; with ``build``, generated first when missing or out of date
    (about 1-2 s, no network). A failed build leaves it unavailable, with a hint to
    run ``make demo``, instead of stopping the server."""
    import logging

    from verdict import demo_shop

    log = logging.getLogger(__name__)
    path = demo_shop.default_path()
    if build:
        try:
            if demo_shop.build_database(path)["built"]:
                log.info("DemoShop database built at %s", path)
        except Exception as e:  # noqa: BLE001  (a read-only disk must not stop the server)
            log.warning("DemoShop database could not be built (%s); run `make demo`", type(e).__name__)
    return path


def preloaded_databases(build_demo: bool = False) -> list[Database]:
    """The databases from VERDICT_DATABASES (comma-separated ids from KNOWN_DATABASES).

    ``build_demo``: generate the DemoShop file if it is missing (the server does this
    on startup; tests and listings do not write files).
    """
    ids = [i.strip() for i in os.environ.get("VERDICT_DATABASES", DEFAULT_DATABASES).split(",") if i.strip()]
    out = []
    for db_id in dict.fromkeys(ids):
        if db_id not in KNOWN_DATABASES:
            continue  # unknown ids are skipped; /api/health shows which are offered
        name, about = KNOWN_DATABASES[db_id]
        if db_id == "demo_shop":
            path = _demo_shop_path(build_demo)
        elif db_id == "olist":
            olist = os.environ.get("VERDICT_OLIST_PATH")
            path = Path(olist) if olist else data_root() / "olist" / "olist.sqlite"
        else:
            path = db_path(db_id)
        out.append(Database(db_id, name, path, "preloaded", description=about))
    pg_dsn = os.environ.get("VERDICT_POSTGRES_DSN", "").strip()
    if pg_dsn:
        out.append(Database(
            "postgres",
            "PostgreSQL warehouse",
            Path("postgres"),
            "preloaded",
            description="External PostgreSQL database configured via VERDICT_POSTGRES_DSN.",
            engine="postgres",
            dsn=pg_dsn,
        ))
    return out


def table_counts(path: Path) -> dict[str, int]:
    """Table name -> row count, read-only."""
    with closing(sqlite3.connect(read_only_uri(path), uri=True)) as con:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        return {n: con.execute(f'SELECT COUNT(*) FROM "{n.replace(chr(34), chr(34) * 2)}"').fetchone()[0]
                for n in names}


# -- models ------------------------------------------------------------------

@dataclass(frozen=True)
class ModelEntry:
    id: str
    label: str
    kind: str              # "openai" (vLLM / Ollama), "gemini", or "fixed" (tests)
    private: bool          # True when the data never leaves this machine or network
    base_url: str = ""
    model: str = ""
    replies: tuple[str, ...] = ()   # only for kind "fixed"
    #: True for the user's own model (Qwen, any version). False for outside
    #: models (Gemini and the like), which are only for the Model Arena.
    own: bool = True
    #: True for a model shown only in the Model Arena, never used for Ask
    #: (the base Qwen, kept to show what training changed).
    arena_only: bool = False
    #: name of the environment variable holding this model's API key, if any
    api_key_env: str = ""
    #: who runs it ("openai", "google", "self-hosted", ...); empty: read from kind and base_url
    vendor: str = ""
    #: max concurrent requests sent to this model (1-2 for local Ollama, higher for vLLM/cloud)
    max_parallel: int | None = None
    #: prompt version from verdict.engine.prompts ("qwen_v1", "standard_v1")
    prompt_version: str = "standard_v1"
    #: how the agents ask this model for JSON (kind "openai" only): "object"
    #: (response_format json_object), "schema" (the reply's JSON schema) or "none"
    json_mode: str = "object"
    #: True for a model that only writes SQL (the fine-tuned verdict-qwen 1.5B of the old
    #: engine): it cannot fill in the agents' JSON forms, so no agent role may use it
    #: (verdict/agents/roster.py refuses it).
    sql_only: bool = False

    @property
    def prompt_style(self) -> str:
        """Old name of ``prompt_version``, still read by the ask route."""
        return self.prompt_version

    @property
    def role(self) -> str:
        """"own" (answers analysts), "base" (untrained Qwen, Arena only) or "outside"."""
        if not self.own:
            return "outside"
        return "base" if self.arena_only else "own"


#: Outside models reached through an OpenAI-style API. Each one is offered in
#: the Model Arena only when its API key is set.
#: id -> (label, key variable, model variable, default model, base url)
OUTSIDE_OPENAI_MODELS = {
    "chatgpt": ("ChatGPT (cloud)", "OPENAI_API_KEY", "OPENAI_MODEL", "gpt-4o-mini",
                "https://api.openai.com/v1"),
    "groq": ("GPT-OSS 120B (OpenAI, via Groq)", "GROQ_API_KEY", "GROQ_MODEL",
             "openai/gpt-oss-120b", "https://api.groq.com/openai/v1"),
}


def _local_max_parallel() -> int:
    """Requests sent to a local model at once (VERDICT_QWEN_MAX_PARALLEL, default 8).

    8 is what the laptop runs were measured with; set 1 or 2 on a machine where
    Ollama runs out of memory."""
    try:
        return max(1, int(os.environ.get("VERDICT_QWEN_MAX_PARALLEL", "8")))
    except ValueError:
        return 8


def _qwen_prompt_style() -> str:
    """Prompt version for the local Qwen models.

    Set in verdict.engine.serving (PRODUCTION_PROMPT_VERSION), the same value
    the evaluation reads; VERDICT_QWEN_PROMPT_VERSION overrides it."""
    return qwen_prompt_version()


#: Open-weight agent models served by Ollama: id -> (label, variable prefix, default tag).
#: <prefix>_MODEL is the tag, <prefix>_JSON_MODE the JSON mode, <prefix>_URL the server
#: (else VERDICT_AGENT_OLLAMA_URL, else VERDICT_QWEN_URL), e.g. an SSH tunnel to a GPU server. Tags are pinned to a quantization (``ollama show`` gives the digest,
#: recorded in docs/DEPLOYMENT.md); a "latest" alias would change under a running deployment.
#: An empty default tag leaves the model out unless its variable is set.
AGENT_OLLAMA_MODELS = {
    "qwen-coder-7b": ("Qwen2.5-Coder 7B (agents), private", "VERDICT_AGENT_QWEN",
                      "qwen2.5-coder:7b-instruct-q4_K_M"),
    "llama31-8b": ("Llama 3.1 8B (agents), private", "VERDICT_AGENT_LLAMA", ""),
    "mistral-nemo-12b": ("Mistral NeMo 12B (agents), private", "VERDICT_AGENT_MISTRAL", ""),
}
#: JSON mode verified on Ollama for these models (docs/DEPLOYMENT.md, "Agent models").
DEFAULT_AGENT_JSON_MODE = "schema"


def agent_models(base_url: str) -> list[ModelEntry]:
    """The open-weight models that play agent roles (one request at a time: Ollama on a
    laptop or a single-GPU server runs one generation per model at once anyway)."""
    out = []
    shared_url = os.environ.get("VERDICT_AGENT_OLLAMA_URL", "").strip() or base_url
    for mid, (label, prefix, default_tag) in AGENT_OLLAMA_MODELS.items():
        tag_env, json_env = f"{prefix}_MODEL", f"{prefix}_JSON_MODE"
        url = os.environ.get(f"{prefix}_URL", "").strip() or shared_url
        tag = os.environ.get(tag_env, default_tag).strip()
        if not tag or tag.lower() == "off":
            continue
        json_mode = os.environ.get(json_env, DEFAULT_AGENT_JSON_MODE).strip().lower()
        if json_mode not in JSON_MODES:
            raise ValueError(f"{json_env} must be one of {', '.join(JSON_MODES)}, not {json_mode!r}")
        out.append(ModelEntry(
            mid, label, "openai", True, base_url=url, model=tag,
            max_parallel=max(1, int(os.environ.get("VERDICT_AGENT_MAX_PARALLEL", "1"))),
            json_mode=json_mode,
        ))
    return out


def default_models() -> list[ModelEntry]:
    """The trained Qwen (answers analysts), the base Qwen and outside models (Arena only)."""
    qwen_url = os.environ.get("VERDICT_QWEN_URL", "http://127.0.0.1:11434/v1")
    local_parallel = _local_max_parallel()
    qwen_style = _qwen_prompt_style()
    out = [
        ModelEntry(
            "qwen", "Qwen 1.5B (trained), private", "openai", True,
            base_url=qwen_url, model=os.environ.get("VERDICT_QWEN_MODEL", "verdict-qwen"),
            max_parallel=local_parallel, prompt_version=qwen_style, sql_only=True,
        ),
    ]
    out += agent_models(qwen_url)
    base = os.environ.get("VERDICT_QWEN_BASE_MODEL", "qwen2.5-coder:1.5b")
    if base.lower() != "off":
        out.append(ModelEntry(
            "qwen-base", "Qwen 1.5B base (not trained)", "openai", True,
            base_url=qwen_url, model=base, arena_only=True,
            max_parallel=local_parallel, prompt_version=qwen_style,
        ))
    out.append(ModelEntry(
        "gemini", "Gemini (cloud)", "gemini", False,
        model=os.environ.get("GEMINI_MODEL", ""), own=False,
    ))
    for mid, (label, key_env, model_env, default_model, url) in OUTSIDE_OPENAI_MODELS.items():
        if os.environ.get(key_env):
            out.append(ModelEntry(
                mid, label, "openai", False, base_url=url,
                model=os.environ.get(model_env, default_model), own=False, api_key_env=key_env,
                max_parallel=8, prompt_version="standard_v1",
            ))
    return out


def load_models() -> list[ModelEntry]:
    """Models from VERDICT_MODELS_FILE if set, else the two defaults.

    File format: a JSON list of {"id", "label", "kind", "private", "base_url", "model", "own",
    "arena_only", "api_key_env", "max_parallel", "prompt_version", "json_mode", "sql_only"} ("prompt_style" is
    read as an old name for "prompt_version"; "json_mode" is object, schema or none, default object). "own" defaults to true for
    kind "openai" (vLLM or Ollama serving Qwen) and false for kind "gemini".
    """
    path = os.environ.get("VERDICT_MODELS_FILE")
    if not path:
        return default_models()
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    out = []
    for m in raw:
        json_mode = str(m.get("json_mode") or "object").strip().lower()
        if json_mode not in JSON_MODES:
            raise ValueError(f"model {m.get('id')!r}: json_mode must be one of {', '.join(JSON_MODES)}, "
                             f"not {json_mode!r}")
        private = bool(m.get("private", m["kind"] != "gemini"))
        default_mp = _local_max_parallel() if private else 8
        default_style = _qwen_prompt_style() if (m["kind"] == "openai" and private) else "standard_v1"
        out.append(ModelEntry(
            m["id"], m.get("label", m["id"]), m["kind"], private,
            base_url=m.get("base_url", ""), model=m.get("model", ""),
            own=bool(m.get("own", m["kind"] != "gemini")),
            arena_only=bool(m.get("arena_only", False)), api_key_env=m.get("api_key_env", ""),
            max_parallel=int(m["max_parallel"]) if m.get("max_parallel") is not None else default_mp,
            prompt_version=get_version(m.get("prompt_version") or m.get("prompt_style") or default_style).name,
            json_mode=json_mode, sql_only=bool(m.get("sql_only", False)),
        ))
    return out


def make_writer(m: ModelEntry) -> SQLWriter:
    if m.kind == "openai":
        key = os.environ.get(m.api_key_env) if m.api_key_env else None
        # The system message belongs to the prompt version, so the writer and
        # the user message can never come from two different versions.
        sys_prompt = get_version(m.prompt_version).system
        max_parallel = m.max_parallel if m.max_parallel is not None else (
            _local_max_parallel() if m.private else 8
        )
        # The user's own models get the product's decoding settings, top_p
        # included. Outside APIs keep their own top_p default.
        top_p = PRODUCTION_DECODING.top_p if m.own else None
        return OpenAICompatWriter(
            m.base_url, m.model, api_key=key, system_prompt=sys_prompt, max_parallel=max_parallel,
            temperature=PRODUCTION_DECODING.temperature, max_tokens=PRODUCTION_DECODING.max_tokens,
            top_p=top_p,
        )
    if m.kind == "gemini":
        return GeminiWriter(model=m.model or None)
    if m.kind == "fixed":
        return FixedWriter(list(m.replies))
    raise ValueError(f"unknown model kind: {m.kind}")


def model_reachable(m: ModelEntry) -> bool:
    if m.kind == "openai":
        w = make_writer(m)
        return isinstance(w, OpenAICompatWriter) and w.reachable()
    if m.kind == "gemini":
        from dotenv import load_dotenv

        load_dotenv(REPO_ROOT / ".env")
        return bool(os.environ.get("GEMINI_API_KEY"))
    return True


# -- the whole server state ----------------------------------------------------

@dataclass
class AppState:
    store: Store
    models: list[ModelEntry]
    preloaded: list[Database]
    results_dir: Path = field(default_factory=results_root)
    attempts: int = DEFAULT_ATTEMPTS
    writer_factory: Callable[[ModelEntry], SQLWriter] = make_writer
    reachable: Callable[[ModelEntry], bool] = model_reachable
    # accounts and credits
    signup_credits: int = DEFAULT_SIGNUP_CREDITS
    price_ask: int = DEFAULT_PRICE_ASK
    price_arena_outside_model: int = DEFAULT_PRICE_ARENA
    admin_email: str | None = None
    admin_password: str | None = None
    auth_rate_per_minute: int = DEFAULT_AUTH_RATE
    #: repeated questions answered from the cache (VERDICT_CACHE=off turns it off)
    cache_enabled: bool = True
    # limits for a public server
    uploads_enabled: bool = True
    #: uploads (and everything made from them) are deleted after this many
    #: hours; 0 keeps them. Default one week.
    upload_ttl_hours: float = DEFAULT_UPLOAD_TTL_HOURS
    #: per-user upload quota; the provider has none
    upload_max_files: int = DEFAULT_UPLOAD_MAX_FILES
    upload_max_total_mb: int = DEFAULT_UPLOAD_MAX_TOTAL_MB
    #: parse uploads in a separate, killable process (tests may turn it off)
    ingest_in_subprocess: bool = True
    ask_timeout_s: float = DEFAULT_ASK_TIMEOUT_S
    ask_rate_per_minute: int = DEFAULT_ASK_RATE
    max_concurrent_asks: int = DEFAULT_MAX_CONCURRENT_ASKS
    queue_wait_s: float = DEFAULT_QUEUE_WAIT_S
    # live Model Arena
    arena_outside_enabled: bool = True
    arena_outside_attempts: int = DEFAULT_ATTEMPTS
    # scheduled monitoring background thread
    monitor_loop_enabled: bool = False
    # inspect-plan-repair loop after a failed or empty answer (extra model calls)
    auto_repair: bool = False
    #: deployment default model per agent role ({"analyst": id, ...}); an org's active
    #: profile overrides it, and a role left out uses the model the request asked for
    agent_models: dict[str, str] = field(default_factory=dict)
    #: deployment default agent policy (independence, vendors, row privacy)
    agent_policy: RosterPolicy = field(default_factory=RosterPolicy)
    #: the agents' decoding: per-role max_tokens and temperature (verdict/agents/roster.py)
    agent_decoding: AgentDecoding = field(default_factory=AgentDecoding)
    #: the ask's time budget per pipeline stage (verdict/agents/budget.py)
    agent_stage_shares: StageShares = field(default_factory=StageShares)
    #: encrypts tenant connection settings (VERDICT_SECRET_KEY); None: connections cannot be stored
    secretbox: SecretBox | None = None
    #: tenant connections' schema profiles, per (org, connection), a few minutes
    schema_cache: SchemaCache = field(default_factory=SchemaCache)
    #: per-query limit on tenant connections (warehouses), seconds
    connection_query_timeout_s: float = 30.0

    def __post_init__(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        from verdict.api.auth import RateLimiter

        self.ask_limiter = RateLimiter(
            self.ask_rate_per_minute,
            message="You are asking questions faster than this server allows. Wait a minute.",
        )
        self.ask_slots = threading.BoundedSemaphore(max(1, self.max_concurrent_asks))
        # Enough threads for running asks plus ones stopped by the time limit
        # that are still finishing.
        self.ask_pool = ThreadPoolExecutor(max_workers=max(1, self.max_concurrent_asks) * 4)
    # Credits held by asks that are still running, per user. See reserve_credits.
    _reserved: dict[str, int] = field(default_factory=dict)
    _reserve_lock: threading.Lock = field(default_factory=threading.Lock)

    @classmethod
    def from_env(cls) -> AppState:
        try:
            from dotenv import load_dotenv

            load_dotenv(REPO_ROOT / ".env")   # values already in the shell win
        except ImportError:
            pass
        env = os.environ.get
        return cls(
            store=open_store(),
            models=load_models(),
            preloaded=preloaded_databases(build_demo=True),
            attempts=int(env("VERDICT_ATTEMPTS", DEFAULT_ATTEMPTS)),
            signup_credits=int(env("VERDICT_SIGNUP_CREDITS", DEFAULT_SIGNUP_CREDITS)),
            price_ask=int(env("VERDICT_PRICE_ASK", DEFAULT_PRICE_ASK)),
            price_arena_outside_model=int(env("VERDICT_PRICE_ARENA_OUTSIDE_MODEL", DEFAULT_PRICE_ARENA)),
            admin_email=env("VERDICT_ADMIN_EMAIL") or None,
            admin_password=env("VERDICT_ADMIN_PASSWORD") or None,
            auth_rate_per_minute=int(env("VERDICT_AUTH_RATE", DEFAULT_AUTH_RATE)),
            cache_enabled=_on(env("VERDICT_CACHE", "on")),
            uploads_enabled=_on(env("VERDICT_UPLOADS", "on")),
            upload_ttl_hours=float(env("VERDICT_UPLOAD_TTL_HOURS", DEFAULT_UPLOAD_TTL_HOURS)),
            upload_max_files=int(env("VERDICT_UPLOAD_MAX_FILES", DEFAULT_UPLOAD_MAX_FILES)),
            upload_max_total_mb=int(env("VERDICT_UPLOAD_MAX_TOTAL_MB", DEFAULT_UPLOAD_MAX_TOTAL_MB)),
            ask_timeout_s=float(env("VERDICT_ASK_TIMEOUT_S", DEFAULT_ASK_TIMEOUT_S)),
            ask_rate_per_minute=int(env("VERDICT_ASK_RATE", DEFAULT_ASK_RATE)),
            max_concurrent_asks=int(env("VERDICT_MAX_CONCURRENT_ASKS", DEFAULT_MAX_CONCURRENT_ASKS)),
            queue_wait_s=float(env("VERDICT_QUEUE_WAIT_S", DEFAULT_QUEUE_WAIT_S)),
            arena_outside_enabled=_on(env("VERDICT_ARENA_OUTSIDE", "on")),
            arena_outside_attempts=int(env("VERDICT_ARENA_OUTSIDE_ATTEMPTS", DEFAULT_ATTEMPTS)),
            # Off by default: a running loop asks saved questions on its own,
            # which costs model calls. "Check due" in Saved runs them on demand.
            monitor_loop_enabled=_on(env("VERDICT_MONITOR_LOOP", "off")),
            auto_repair=_on(env("VERDICT_AUTO_REPAIR", "off")),
            agent_models={r: env(f"VERDICT_AGENT_{r.upper()}_MODEL", "").strip() for r in ROLES
                          if env(f"VERDICT_AGENT_{r.upper()}_MODEL", "").strip()},
            agent_policy=_agent_policy(env),
            # Both refuse to start on a bad value (shares not summing to 1, a negative limit).
            agent_decoding=AgentDecoding.from_env(env),
            agent_stage_shares=StageShares.from_env(env),
            secretbox=secretbox_from_env(env),
            connection_query_timeout_s=float(env("VERDICT_CONNECTION_QUERY_TIMEOUT_S", "30")),
        )

    def prices(self) -> dict[str, int]:
        return {"ask": self.price_ask, "arena_outside_model": self.price_arena_outside_model}

    # credits held while an ask runs

    def reserve_credits(self, user_id: str, amount: int) -> bool:
        """Hold ``amount`` credits for a running ask. False if the balance is too low.

        The charge itself happens when the ask is saved (Store.save_ask_and_charge,
        which also refuses to go below 0). Holding the credits first means two
        asks sent at the same time cannot both start on a balance that only
        pays for one. The hold is in memory, which is right for the single
        server process Verdict runs as.
        """
        if amount <= 0:
            return True
        with self._reserve_lock:
            held = self._reserved.get(user_id, 0)
            if self.store.balance(user_id) - held < amount:
                return False
            self._reserved[user_id] = held + amount
            return True

    def release_credits(self, user_id: str, amount: int) -> None:
        if amount <= 0:
            return
        with self._reserve_lock:
            left = self._reserved.get(user_id, 0) - amount
            if left > 0:
                self._reserved[user_id] = left
            else:
                self._reserved.pop(user_id, None)

    # databases

    def databases(self, user: dict | None = None) -> list[Database]:
        """Preloaded databases, the uploads ``user`` may see, and their org's connections."""
        self.remove_old_uploads()
        ups = [
            Database(d["id"], d["name"], Path(d["path"]), d["source"], d.get("user_id"),
                     created_at=d.get("created_at") or "", org_id=d.get("org_id"))
            for d in self.store.list_databases()
        ]
        if user is None:                      # trusted internal caller (monitors): every org's
            with use_scope(SYSTEM):
                conn_rows = self.store.all_connections()
        else:                                 # anyone else, the admin included: their own org's only
            conn_rows = self.store.list_connections(user["org_id"]) if user.get("org_id") else []
        conns = [self._connection_database(r) for r in conn_rows]
        return [d for d in self.preloaded + ups + conns if d.visible_to(user)]

    def _connection_database(self, row: dict) -> Database:
        org, cid, engine = row["org_id"], row["id"], row["engine"]

        def connector() -> Any:
            return self.connector_for(org, cid, engine)

        def profile() -> dict:
            return self.schema_cache.get(org, cid, lambda: connector().profile())

        return Database(cid, row["name"], Path(""), "connection", None, description=f"{engine} connection",
                        engine=engine, created_at=row.get("created_at") or "", org_id=org,
                        connector_factory=connector, profile_loader=profile)

    def connector_for(self, org_id: str, connection_id: str, engine: str) -> Any:
        """The read-only connector for a tenant connection; settings decrypted just now."""
        from verdict.connectors.registry import build_connector
        from verdict.secretbox import SecretBoxError

        if self.secretbox is None:
            raise SecretBoxError("VERDICT_SECRET_KEY is not set, so stored connection settings cannot be read")
        secret = self.store.connection_secret(connection_id, org_id)
        if secret is None:
            raise LookupError("unknown connection")
        return build_connector(engine, self.secretbox.decrypt(secret[0]))

    def database(self, db_id: str, user: dict | None = None) -> Database | None:
        return next((d for d in self.databases(user) if d.id == db_id), None)

    def remove_old_uploads(self) -> None:
        """Delete uploads older than upload_ttl_hours (0 keeps them)."""
        if self.upload_ttl_hours <= 0:
            return
        from datetime import datetime, timedelta

        cutoff = (datetime.now(UTC) - timedelta(hours=self.upload_ttl_hours)).isoformat(
            timespec="seconds")
        with use_scope(SYSTEM):   # expiry covers every org's uploads
            for d in self.store.uploads_older_than(cutoff):
                try:
                    Path(d["path"]).unlink(missing_ok=True)
                except OSError:
                    continue  # still open somewhere; try again next time
                self.store.delete_database(d["id"])

    # models

    def model(self, model_id: str) -> ModelEntry | None:
        return next((m for m in self.models if m.id == model_id), None)

    # settings, with defaults filled in

    def settings(self) -> dict:
        s = self.store.get_settings()
        fallback_db = self.preloaded[0].id if self.preloaded else ""
        first_db = next((d.id for d in self.preloaded if d.available), fallback_db)
        s.setdefault("database_id", first_db)
        # The default for Ask: the first model that can play every agent role (not Arena-only,
        # not SQL-only), else the first model.
        usable = [m for m in self.models if not m.arena_only and not getattr(m, "sql_only", False)]
        s.setdefault("model", (usable or self.models)[0].id if self.models else "")
        s.setdefault("second_model", False)
        s.setdefault("second_model_id", next((m.id for m in self.models if m.kind == "gemini"), ""))
        return s

    # precomputed proof files from the evaluation step

    def results_file(self, name: str) -> dict | None:
        p = self.results_dir / name
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))


def _agent_policy(env) -> RosterPolicy:
    """VERDICT_AGENT_INDEPENDENCE (off | challenger | all), VERDICT_AGENT_ALLOWED_VENDORS
    (comma-separated; empty allows any), VERDICT_AGENT_ROWS_PRIVATE_ONLY (on | off)."""
    mode = env("VERDICT_AGENT_INDEPENDENCE", "off").strip().lower()
    if mode not in ("off", "challenger", "all"):
        raise ValueError(f"VERDICT_AGENT_INDEPENDENCE must be off, challenger or all, not {mode!r}")
    return RosterPolicy(independence=mode, allowed_vendors=parse_vendors(env("VERDICT_AGENT_ALLOWED_VENDORS", "")),
                        rows_to_private_only=_on(env("VERDICT_AGENT_ROWS_PRIVATE_ONLY", "off")))

