"""Capability-aware reports that do not turn missing provider metrics into zero."""

import datetime as dt
import json
import math
import os
from collections import Counter
from dataclasses import asdict

from .build import MARKER
from .energy import resource_consumption
from .providers import DEFAULT_PROVIDER, METRIC_FIELDS, collect
from .store import StoreError

PROVIDER_TEMPLATE_MARKER = "usage-calc-provider-template:"


def _metrics(records):
    result = {}
    for key in METRIC_FIELDS:
        known = [getattr(row, key) for row in records if getattr(row, key) is not None]
        total = (math.fsum(known) if key in ("cost_usd", "duration_ms") else sum(known)) \
            if known else None
        result[key] = {
            "value": total if len(known) == len(records) else None,
            "known_sum": total,
            "known_records": len(known),
            "records": len(records),
        }
    return result


def build_provider_report(provider=DEFAULT_PROVIDER, source=None, session=None, cwd=None):
    info, records = collect(provider, source)
    if session is not None:
        records = [r for r in records if r.session_id == session]
    if cwd is not None:
        wanted = os.path.normcase(os.path.abspath(cwd))
        records = [r for r in records if r.workspace is not None and
                   os.path.normcase(os.path.abspath(r.workspace)) == wanted]
    if not records:
        raise StoreError("no provider records match the selected session/workspace")
    return summarize_records(info, records)


def summarize_records(info, records):
    """Render adapters and synthetic examples through the same accounting path."""
    models = {}
    for record in records:
        models.setdefault(record.model, []).append(record)
    by_model = [{
        "model": model, "records": len(rows), "metrics": _metrics(rows),
    } for model, rows in sorted(models.items(), key=lambda item: item[0] or "")]
    units = Counter(r.unit for r in records)
    eligible = Counter(r.model for r in records
                       if r.unit in ("model_request", "api_response"))
    resources = resource_consumption([
        {"model": model, "requests": count} for model, count in eligible.items()
    ]) if eligible else None
    times = [r.occurred_at for r in records if r.occurred_at is not None]
    return {
        "schema": "provider-usage/1",
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "provider": info,
        "contains_content": False,
        "totals": {
            "records": len(records), "units": dict(units),
            "sessions": len({r.session_id for r in records if r.session_id is not None}),
            "first_observation": min(times) if times else None,
            "last_observation": max(times) if times else None,
            "metrics": _metrics(records),
            "cost_kinds": sorted({r.cost_kind for r in records if r.cost_kind is not None}),
        },
        "models": by_model,
        "metadata_coverage": {
            key: {"known_records": sum(getattr(r, key) is not None for r in records),
                  "records": len(records)}
            for key in ("model", "occurred_at", "session_id", "workspace", "repository")
        },
        "records": [asdict(r) for r in records],
        "resources": resources,
        "resource_coverage": {
            "eligible_records": sum(eligible.values()),
            "excluded_records": len(records) - sum(eligible.values()),
            "note": "Only identified model requests and API responses receive query-based "
                    "resource proxies. Conversation messages and cumulative usage deltas "
                    "do not establish query counts and are excluded.",
        },
        "interpretation": [
            "Input tokens include cache reads and writes; cache counters are subsets. "
            "Output includes reported reasoning tokens, also shown separately. "
            "Do not add those subset columns to the input/output totals.",
            "A metric's value is null unless every selected record reports it. "
            "known_sum covers only known_records; it is not a complete total.",
            "Recorded duration is summed model work, not wall time or human time. "
            "Message and usage-delta counts are not billable request counts.",
            "Collection behavior is provider-specific. The built-in adapters read "
            "local records only; installed plugins must declare their own source "
            "requirements and limitations.",
            "No prompt, response body, title, API key, or headers are retained. "
            "Session IDs, models, repository names, and workspace paths may be sensitive; "
            "review the embedded JSON before publishing.",
        ],
    }


def render_provider_report(data, output, brand=None):
    from .presentation import branding

    template = os.path.join(os.path.dirname(__file__), "templates", "provider-dashboard.html")
    with open(template, encoding="utf-8") as fh:
        html = fh.read()
    data = dict(data, branding=brand if brand is not None else branding())
    payload = json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    html = html.replace(MARKER + "null" + MARKER, MARKER + payload + MARKER)
    os.makedirs(os.path.dirname(os.path.abspath(output)), exist_ok=True)
    with open(output, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(html)
    return output
