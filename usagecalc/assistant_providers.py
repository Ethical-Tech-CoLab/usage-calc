"""Adapters for local assistant transcripts; conversation text is discarded."""

import hashlib
import json
import os
from dataclasses import fields, replace

from .api_providers import anthropic_tokens
from .providers import (METRIC_FIELDS, UsageProvider, UsageRecord, json_documents,
                        number, object_value, optional_object, source_files, text,
                        timestamp)
from .store import StoreError


class ClaudeCodeProvider(UsageProvider):
    name = "claude-code"
    label = "Claude Code local transcripts"
    default_source = os.path.join("~", ".claude", "projects")
    capabilities = ("model requests by message ID", "sessions", "models", "timestamps",
                    "input/output/cache tokens", "workspace")
    limitations = (
        "Transcript JSONL, including subagent files; not aggregate --output-format json results.",
        "Repeated message IDs are cumulative snapshots, merged using maximum counters.",
        "Transcript format is not a stable billing API; cost and duration remain unknown.",
    )

    def read(self, source=None):
        records = {}
        default = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR",
                                             os.path.join("~", ".claude")), "projects")
        for path in source_files(source, default, (".jsonl",)):
            for doc in json_documents(path):
                doc = object_value(doc, "Claude Code transcript row")
                if doc.get("type") != "assistant":
                    continue
                message = object_value(doc.get("message"), "Claude Code message")
                if message.get("model") == "<synthetic>" or doc.get("isApiErrorMessage"):
                    continue
                record = UsageRecord(
                    record_id=message.get("id") or doc.get("requestId"),
                    unit="model_request", session_id=doc.get("sessionId"),
                    model=message.get("model"), occurred_at=doc.get("timestamp"),
                    workspace=doc.get("cwd"),
                    **anthropic_tokens(message.get("usage"))
                )
                previous = records.get(record.record_id)
                if previous is not None:
                    updates = {}
                    for field in fields(record):
                        old, new = getattr(previous, field.name), getattr(record, field.name)
                        if field.name in METRIC_FIELDS:
                            updates[field.name] = max(v for v in (old, new) if v is not None) \
                                if old is not None or new is not None else None
                        elif field.name == "occurred_at":
                            updates[field.name] = min(v for v in (old, new) if v is not None) \
                                if old is not None or new is not None else None
                        elif old is not None and new is not None and old != new:
                            raise StoreError("conflicting Claude Code message %s" % record.record_id)
                        else:
                            updates[field.name] = new if new is not None else old
                    # Native input excludes cache channels; merge those before normalizing.
                    fresh = [r.input_tokens - (r.cache_read_tokens or 0) -
                             (r.cache_write_tokens or 0) for r in (previous, record)
                             if r.input_tokens is not None]
                    updates["input_tokens"] = (
                        max(fresh) + (updates["cache_read_tokens"] or 0) +
                        (updates["cache_write_tokens"] or 0) if fresh else None)
                    updates["total_tokens"] = None
                    record = replace(previous, **updates)
                records[record.record_id] = record
        yield from records.values()


CODEX_COUNTERS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                  "output_tokens", "reasoning_output_tokens", "total_tokens")


def _codex_counts(value):
    usage = object_value(value, "Codex cumulative token usage")
    counts = {key: number(usage.get(key), key, integer=True) for key in CODEX_COUNTERS}
    if any(counts[key] is None for key in ("input_tokens", "output_tokens", "total_tokens")):
        raise StoreError("Codex usage requires cumulative input, output, and total tokens")
    return counts


class CodexProvider(UsageProvider):
    name = "codex"
    label = "Codex CLI rollout logs"
    default_source = os.path.join("~", ".codex", "sessions")
    capabilities = ("session usage deltas", "input/output/cache/reasoning tokens",
                    "snapshot timestamps", "workspace", "model when attributable")
    limitations = (
        "Reads session_meta, turn_context, and event_msg/token_count JSONL records.",
        "Cumulative totals are differenced; repeated snapshots are not additional requests.",
        "Usage deltas are not request counts, so query-based resources are not estimated.",
        "A first cumulative prefix or mixed delta may not have an attributable model.",
        "Cost, duration, and real request counts are unavailable; decreasing totals are refused.",
        "Archived sessions require selecting the archived_sessions directory explicitly.",
    )

    def read(self, source=None):
        snapshots = {}
        default = os.path.join(os.environ.get("CODEX_HOME",
                                             os.path.join("~", ".codex")), "sessions")
        for path in source_files(source, default, (".jsonl",)):
            session = None
            model = None
            workspace = None
            for doc in json_documents(path):
                doc = object_value(doc, "Codex rollout row")
                kind = doc.get("type")
                if kind not in ("session_meta", "turn_context", "event_msg"):
                    continue
                payload = object_value(doc.get("payload"), "Codex payload")
                if kind == "session_meta":
                    session = text(payload.get("id"), "Codex session ID", required=True)
                    workspace = payload.get("cwd")
                elif kind == "turn_context":
                    model = text(payload.get("model"), "Codex model", required=True)
                    workspace = payload.get("cwd", workspace)
                elif payload.get("type") == "token_count" and payload.get("info") is not None:
                    if session is None:
                        raise StoreError("Codex token usage precedes session_meta")
                    info = object_value(payload["info"], "Codex token count info")
                    total = _codex_counts(info.get("total_token_usage"))
                    last = (_codex_counts(info["last_token_usage"])
                            if info.get("last_token_usage") is not None else {})
                    when = timestamp(doc.get("timestamp"))
                    if when is None:
                        raise StoreError("Codex cumulative snapshots require timestamps")
                    snapshots.setdefault(session, []).append(
                        (when, total, last, model, workspace))
        for session, rows in snapshots.items():
            previous = {key: 0 for key in CODEX_COUNTERS}
            seen = set()
            for when, total, last, model, workspace in sorted(rows, key=lambda r: r[0]):
                fingerprint = json.dumps(total, sort_keys=True)
                if fingerprint in seen:
                    continue
                seen.add(fingerprint)
                delta = {}
                for key in CODEX_COUNTERS:
                    before, after = previous[key], total[key]
                    delta[key] = after - before if after is not None and before is not None else None
                    if delta[key] is not None and delta[key] < 0:
                        raise StoreError("Codex cumulative usage decreased in session %s" % session)
                previous = total
                if not any(value for value in delta.values() if value is not None):
                    continue
                attributable = all(last.get(key) == delta[key] for key in
                                   ("input_tokens", "output_tokens", "total_tokens"))
                digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
                yield UsageRecord(
                    record_id="%s:%s" % (session, digest), unit="usage_delta",
                    session_id=session, model=model if attributable else None,
                    occurred_at=when, workspace=workspace,
                    input_tokens=delta["input_tokens"], output_tokens=delta["output_tokens"],
                    cache_read_tokens=delta["cached_input_tokens"],
                    cache_write_tokens=delta["cache_write_input_tokens"],
                    reasoning_tokens=delta["reasoning_output_tokens"],
                    total_tokens=delta["total_tokens"],
                )


class ChatGPTProvider(UsageProvider):
    name = "chatgpt"
    label = "ChatGPT conversations.json export"
    capabilities = ("exported assistant-message count", "conversation IDs",
                    "message timestamps when present", "model slug when present")
    limitations = (
        "All exported assistant messages, including branches/tool-directed messages, are counted.",
        "Assistant messages are not billable requests or necessarily complete user queries.",
        "Token counts, cost, duration, and query-based resources are unavailable.",
        "Select conversations.json, not the entire account export directory or ZIP.",
    )

    def read(self, source=None):
        for path in source_files(source, suffixes=(".json",)):
            for doc in json_documents(path):
                doc = object_value(doc, "ChatGPT conversation")
                mapping = object_value(doc.get("mapping"), "ChatGPT conversation mapping")
                session = text(doc.get("id") or doc.get("conversation_id"),
                               "ChatGPT conversation ID", required=True)
                for node_id, node in mapping.items():
                    node = object_value(node, "ChatGPT conversation node")
                    message = node.get("message")
                    if message is None:
                        continue
                    message = object_value(message, "ChatGPT message")
                    author = object_value(message.get("author"), "ChatGPT message author")
                    if author.get("role") != "assistant":
                        continue
                    meta = optional_object(message.get("metadata"), "ChatGPT message metadata")
                    yield UsageRecord(
                        record_id="%s:%s" % (session, message.get("id") or node_id),
                        unit="assistant_message", session_id=session,
                        model=meta.get("model_slug"), occurred_at=message.get("create_time"),
                    )


class ClaudeExportProvider(UsageProvider):
    name = "claude"
    label = "Claude web conversations.json export"
    capabilities = ("exported assistant-message count", "conversation IDs",
                    "message timestamps when present")
    limitations = (
        "Reads Claude web conversations with uuid and chat_messages, not Claude Code transcripts.",
        "Tokens, model identity, cost, duration, request counts, and resources are unavailable.",
        "Select conversations.json, not the entire account export directory or ZIP.",
    )

    def read(self, source=None):
        for path in source_files(source, suffixes=(".json",)):
            for doc in json_documents(path):
                doc = object_value(doc, "Claude conversation")
                session = text(doc.get("uuid"), "Claude conversation UUID", required=True)
                messages = doc.get("chat_messages")
                if not isinstance(messages, list):
                    raise StoreError("Claude export requires a chat_messages array")
                for message in messages:
                    message = object_value(message, "Claude exported message")
                    if message.get("sender") != "assistant":
                        continue
                    message_id = text(message.get("uuid"), "Claude message UUID", required=True)
                    yield UsageRecord(
                        record_id="%s:%s" % (session, message_id),
                        unit="assistant_message", session_id=session,
                        occurred_at=message.get("created_at"),
                    )
