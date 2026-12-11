"""Provider contract and privacy-limited, nullable usage records."""

import datetime as dt
import json
import math
import os
import re
import shutil
import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple

from .store import (StoreError, list_sessions, load_events, open_snapshot, tok,
                    usd)

DEFAULT_PROVIDER = "copilot"
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens",
                "cache_write_tokens", "reasoning_tokens", "total_tokens")
METRIC_FIELDS = TOKEN_FIELDS + ("cost_usd", "duration_ms")
RECORD_UNITS = ("model_request", "api_response", "usage_delta", "assistant_message")


def number(value, name, integer=False):
    if value is None:
        return None
    valid = (isinstance(value, int) if integer else
             isinstance(value, (int, float)))
    if isinstance(value, bool) or not valid or value < 0:
        raise StoreError("%s must be a non-negative %s" %
                         (name, "integer" if integer else "finite number"))
    if isinstance(value, float) and not math.isfinite(value):
        raise StoreError("%s must be finite" % name)
    return value


def timestamp(value):
    if value is None:
        return None
    try:
        if isinstance(value, bool):
            raise ValueError()
        if isinstance(value, (int, float)):
            parsed = dt.datetime.fromtimestamp(value, dt.timezone.utc)
        else:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(dt.timezone.utc).isoformat(
            timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        raise StoreError("timestamp must be Unix seconds or timezone-aware ISO-8601")


def text(value, name, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise StoreError("%s must be a non-empty string" % name)
    return value


def object_value(value, name):
    if not isinstance(value, dict):
        raise StoreError("%s must be a JSON object" % name)
    return value


def optional_object(value, name):
    return {} if value is None else object_value(value, name)


@dataclass(frozen=True)
class UsageRecord:
    record_id: str
    unit: str
    session_id: Optional[str] = None
    model: Optional[str] = None
    occurred_at: Optional[str] = None
    workspace: Optional[str] = None
    repository: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    cost_usd: Optional[float] = None
    cost_kind: Optional[str] = None
    duration_ms: Optional[float] = None

    def __post_init__(self):
        text(self.record_id, "record_id", required=True)
        if self.unit not in RECORD_UNITS:
            raise StoreError("unsupported record unit %r" % self.unit)
        for name in ("session_id", "model", "workspace", "repository", "cost_kind"):
            text(getattr(self, name), name)
        object.__setattr__(self, "occurred_at", timestamp(self.occurred_at))
        for name in METRIC_FIELDS:
            number(getattr(self, name), name, integer=name in TOKEN_FIELDS)
        if self.cost_usd is not None and self.cost_kind is None:
            raise StoreError("cost_usd requires a cost_kind; recorded cost is not an invoice")
        for name in ("cache_read_tokens", "cache_write_tokens"):
            value = getattr(self, name)
            if value is not None and self.input_tokens is not None and value > self.input_tokens:
                raise StoreError("%s exceeds inclusive input_tokens" % name)
        if (self.input_tokens is not None and self.cache_read_tokens is not None
                and self.cache_write_tokens is not None and
                self.cache_read_tokens + self.cache_write_tokens > self.input_tokens):
            raise StoreError("cache subsets exceed inclusive input_tokens")
        if (self.reasoning_tokens is not None and self.output_tokens is not None
                and self.reasoning_tokens > self.output_tokens):
            raise StoreError("reasoning_tokens exceeds inclusive output_tokens")
        if (self.total_tokens is None and self.input_tokens is not None
                and self.output_tokens is not None):
            object.__setattr__(self, "total_tokens",
                               self.input_tokens + self.output_tokens)
        if (self.total_tokens is not None and self.input_tokens is not None
                and self.output_tokens is not None and
                self.total_tokens < self.input_tokens + self.output_tokens):
            raise StoreError("total_tokens is smaller than inclusive input plus output")


class UsageProvider(ABC):
    """Implement read(); return metadata/counts only, never raw conversations."""

    name = ""
    label = ""
    default_source = None
    capabilities: Tuple[str, ...] = ()
    limitations: Tuple[str, ...] = ()

    @abstractmethod
    def read(self, source: Optional[str] = None) -> Iterable[UsageRecord]:
        raise NotImplementedError

    def describe(self):
        return {
            "name": self.name, "label": self.label,
            "default_source": self.default_source,
            "capabilities": list(self.capabilities),
            "limitations": list(self.limitations),
        }


def source_files(source, default=None, suffixes=(".json", ".jsonl")):
    supplied = source or default
    if not supplied:
        raise StoreError("this provider requires --source pointing to a local export")
    path = Path(os.path.expanduser(supplied))
    if path.is_file():
        paths = [path]
    elif path.is_dir():
        paths = sorted(p for p in path.rglob("*")
                       if p.is_file() and p.suffix.lower() in suffixes)
    else:
        raise StoreError("source does not exist: %s" % path)
    if not paths:
        raise StoreError("no supported source files in %s" % path)
    for item in paths:
        if item.suffix.lower() not in suffixes:
            raise StoreError("unsupported source extension: %s" % item)
    return paths


def json_documents(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            if path.suffix.lower() == ".jsonl":
                for line_number, line in enumerate(fh, 1):
                    if not line.strip():
                        continue
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        raise StoreError("%s:%d: invalid JSON; use a complete log snapshot"
                                         % (path, line_number))
            else:
                try:
                    data = json.load(fh)
                except json.JSONDecodeError:
                    raise StoreError("%s: invalid JSON" % path)
                yield from data if isinstance(data, list) else [data]
    except (OSError, UnicodeError) as exc:
        raise StoreError("cannot read %s: %s" % (path, exc))


class CopilotProvider(UsageProvider):
    name = "copilot"
    label = "GitHub Copilot local ledger"
    default_source = os.path.join("~", ".copilot", "session-store.db") + \
        " (or COPILOT_SESSION_STORE)"
    capabilities = ("model requests", "sessions", "models", "timestamps",
                    "token channels", "list-price equivalent", "model duration",
                    "workspace/repository")
    limitations = ("Local machine only unless exports are merged by the legacy commands.",
                   "Cost is the ledger's list-price equivalent, not subscription billing.")

    def read(self, source=None):
        con, tmp = open_snapshot(source)
        try:
            for session in list_sessions(con):
                if not session["requests"]:
                    continue
                raw = {row["id"]: row for row in con.execute(
                    "SELECT id, reasoning_tokens, duration_ms FROM assistant_usage_events "
                    "WHERE session_id=?", (session["id"],))}
                for event in load_events(con, session["id"]):
                    input_tokens = sum(tok(event, key) for key in
                                       ("input", "cache_read", "cache_write"))
                    yield UsageRecord(
                        record_id="%s:%s" % (session["id"], event["id"]),
                        unit="model_request", session_id=session["id"],
                        model=event["model"], occurred_at=event["at"],
                        workspace=session["cwd"], repository=session["repository"],
                        input_tokens=input_tokens, output_tokens=tok(event, "output"),
                        cache_read_tokens=tok(event, "cache_read"),
                        cache_write_tokens=tok(event, "cache_write"),
                        reasoning_tokens=raw[event["id"]]["reasoning_tokens"],
                        cost_usd=usd(event["nano"]), cost_kind="list_price_equivalent",
                        duration_ms=raw[event["id"]]["duration_ms"],
                    )
        except sqlite3.Error as exc:
            raise StoreError("cannot read Copilot ledger: %s" % exc)
        finally:
            con.close()
            shutil.rmtree(tmp)


_REGISTERED: Dict[str, UsageProvider] = {}


def register_provider(provider):
    """Register an instance in-process; installed plugins use usagecalc.providers."""
    if not isinstance(provider, UsageProvider) or not re.fullmatch(
            r"[a-z][a-z0-9-]*", provider.name):
        raise StoreError("providers must implement UsageProvider with a kebab-case name")
    if (provider.name in _builtin_providers() or provider.name in _REGISTERED
            or any(entry.name == provider.name for entry in _plugins())):
        raise StoreError("provider already registered: %s" % provider.name)
    _REGISTERED[provider.name] = provider


def _builtin_providers():
    from .api_providers import AnthropicAPIProvider, GeminiAPIProvider, OpenAIAPIProvider
    from .assistant_providers import (ChatGPTProvider, ClaudeCodeProvider,
                                     ClaudeExportProvider, CodexProvider)

    return {p.name: p for p in (
        CopilotProvider, ClaudeCodeProvider, CodexProvider, ChatGPTProvider,
        ClaudeExportProvider, OpenAIAPIProvider, AnthropicAPIProvider, GeminiAPIProvider)}


def _plugins():
    entries = metadata.entry_points()
    return (entries.select(group="usagecalc.providers") if hasattr(entries, "select")
            else entries.get("usagecalc.providers", ()))


def provider_names():
    names = set(_builtin_providers()) | set(_REGISTERED)
    for entry in _plugins():
        if entry.name in names:
            raise StoreError("duplicate provider plugin: %s" % entry.name)
        names.add(entry.name)
    return sorted(names)


def get_provider(name=DEFAULT_PROVIDER):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
        raise StoreError("provider names must be kebab-case identifiers")
    if name in _REGISTERED:
        return _REGISTERED[name]
    builtins = _builtin_providers()
    if name in builtins:
        return builtins[name]()
    matches = [e for e in _plugins() if e.name == name]
    if len(matches) > 1:
        raise StoreError("duplicate provider plugin: %s" % name)
    if matches:
        try:
            factory = matches[0].load()
        except ImportError as exc:
            raise StoreError("cannot load provider plugin %s: %s" % (name, exc))
        if not callable(factory):
            raise StoreError("provider plugin %s must export a callable factory" % name)
        provider = factory()
        if not isinstance(provider, UsageProvider) or provider.name != name:
            raise StoreError("provider plugin must return a matching UsageProvider")
        return provider
    raise StoreError("unknown provider %r; run usage-calc providers" % name)


def collect(provider=DEFAULT_PROVIDER, source=None):
    adapter = get_provider(provider)
    records = {}
    for record in adapter.read(source):
        if not isinstance(record, UsageRecord):
            raise StoreError("%s returned a non-UsageRecord" % provider)
        old = records.get(record.record_id)
        if old is not None and old != record:
            raise StoreError("conflicting duplicate record %s from %s" %
                             (record.record_id, provider))
        records[record.record_id] = record
    if not records:
        raise StoreError("no supported records found for %s" % provider)
    return adapter.describe(), sorted(records.values(),
                                     key=lambda r: (r.occurred_at or "", r.record_id))
