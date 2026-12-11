"""Synthetic, explicitly labeled teaching receipts; no local usage is read."""

import datetime as dt
import json
import os

from .presentation import branding
from .provider_report import render_provider_report, summarize_records
from .providers import DEFAULT_PROVIDER, UsageRecord, get_provider
from .store import StoreError

SAMPLE_PROVIDERS = (
    "copilot", "claude-code", "codex", "chatgpt", "claude",
    "openai-api", "anthropic-api", "gemini-api",
)


def sample_report(provider=DEFAULT_PROVIDER):
    if provider not in SAMPLE_PROVIDERS:
        raise StoreError("sample fixtures are available for built-in providers only")
    adapter = get_provider(provider)
    messages = provider in ("chatgpt", "claude")
    unit = ("assistant_message" if messages else
            "usage_delta" if provider == "codex" else
            "model_request" if provider in ("copilot", "claude-code") else "api_response")
    models = {
        "copilot": ("gpt-5.3-codex", "claude-sonnet-4-6", "gemini-2.5-pro"),
        "claude-code": ("claude-sonnet-4-6", "claude-opus-4-6"),
        "anthropic-api": ("claude-sonnet-4-6", "claude-opus-4-6"),
        "gemini-api": ("gemini-2.5-pro", "gemini-2.5-flash"),
        "claude": (None,),
    }.get(provider, ("gpt-5.3-codex", "gpt-5"))
    records = []
    for i in range(12):
        count = i + 1
        copilot = provider == "copilot"
        api = provider.endswith("-api")
        recorded = copilot or (api and i < 8)
        when = dt.datetime(2026, 12, 1 + i // 4, 12 + i % 4, tzinfo=dt.timezone.utc)
        records.append(UsageRecord(
            record_id="sample-%s-%02d" % (provider, count),
            session_id="sample-session-%d" % (1 + i // 4), unit=unit,
            model=models[i % len(models)], occurred_at=when.isoformat(),
            input_tokens=None if messages else 12000 * count,
            output_tokens=None if messages else 800 * count,
            cache_read_tokens=None if messages else 9000 * count,
            cache_write_tokens=1000 * count if provider in (
                "copilot", "claude-code", "anthropic-api") else None,
            reasoning_tokens=200 * count if provider in (
                "copilot", "codex", "openai-api", "gemini-api") else None,
            cost_usd=0.25 * count if recorded else None,
            cost_kind=("list_price_equivalent" if copilot else "caller_recorded")
            if recorded else None,
            duration_ms=1500 * count if recorded else None,
        ))
    data = summarize_records(adapter.describe(), records)
    data["generated_at"] = "2026-12-04T00:00:00Z"
    data["sample"] = True
    data["provider"]["limitations"] = [
        "SYNTHETIC SAMPLE. These are invented teaching fixtures, not usage "
        "from Silencing the Span, Earth Titans, or any account.",
    ] + data["provider"]["limitations"]
    return data


def sample_dashboard(provider=DEFAULT_PROVIDER):
    data = sample_report(provider)
    data["sample_reports"] = {name: sample_report(name) for name in SAMPLE_PROVIDERS}
    return data


def create_sample(output, provider=DEFAULT_PROVIDER, preset="colab", theme="system"):
    config = {
        "provider": provider, "source": None, "sample": True,
        "out": "dashboard-data.json", "dashboard": "dashboard.html",
        "branding": {
            "preset": preset, "theme": theme, "organization": "Ethical Tech CoLab",
            "project": "Your project", "title": "What did it take to build this?",
            "subtitle": "A copyable receipt for model use, cost, and resource assumptions.",
            "mark": "ETC", "home_url": None, "logo": None,
            "accent_light": None, "accent_dark": None,
        },
    }
    data = sample_dashboard(provider)
    brand = branding(config["branding"])
    paths = [os.path.join(output, name) for name in ("dashboard-config.json", "dashboard.html")]
    if any(os.path.exists(path) for path in paths):
        raise StoreError("sample files already exist; choose an empty output directory")
    os.makedirs(output, exist_ok=True)
    with open(paths[0], "w", encoding="utf-8", newline="\n") as fh:
        json.dump(config, fh, indent=2)
        fh.write("\n")
    render_provider_report(data, paths[1], brand=brand)
    return paths
