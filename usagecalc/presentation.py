"""Validated branding and portable, file-relative dashboard configuration."""

import base64
import json
import os
import re
from urllib.parse import urlsplit

from .providers import object_value, text
from .store import StoreError

BRAND_PRESETS = ("colab", "silencing-the-span", "earth-titans")
THEMES = ("system", "light", "dark")
BRAND_DEFAULTS = {
    "preset": "colab",
    "theme": "system",
    "organization": "Ethical Tech CoLab",
    "project": "Your project",
    "title": "What did it take to build this?",
    "subtitle": "A transparent account of model use, cost, and resource assumptions.",
    "mark": "ETC",
    "home_url": None,
    "logo": None,
    "accent_light": None,
    "accent_dark": None,
}
CONFIG_KEYS = {
    "provider", "source", "session", "cwd", "out", "dashboard", "sample", "branding",
}


def branding(options=None, base=None):
    supplied = object_value(options if options is not None else {}, "branding")
    unknown = set(supplied) - set(BRAND_DEFAULTS)
    if unknown:
        raise StoreError("unknown branding settings: %s" % ", ".join(sorted(unknown)))
    result = dict(BRAND_DEFAULTS, **supplied)
    if result["preset"] not in BRAND_PRESETS:
        raise StoreError("branding preset must be one of: %s" % ", ".join(BRAND_PRESETS))
    if result["theme"] not in THEMES:
        raise StoreError("branding theme must be system, light, or dark")
    for key in ("organization", "project", "title", "subtitle", "mark"):
        text(result[key], "branding." + key, required=True)
    for key in ("accent_light", "accent_dark"):
        value = result[key]
        if value is not None and (not isinstance(value, str) or
                                  not re.fullmatch(r"#[0-9a-fA-F]{6}", value)):
            raise StoreError("branding.%s must be a six-digit hex color" % key)
    if result["home_url"] is not None:
        url = text(result["home_url"], "branding.home_url", required=True)
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise StoreError("branding.home_url must be an absolute HTTP(S) URL")
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise StoreError("branding.home_url must be an absolute HTTP(S) URL")
    logo = result["logo"]
    result["logo_data"] = None
    if logo is not None:
        text(logo, "branding.logo", required=True)
        path = os.path.join(base or os.getcwd(), os.path.expanduser(logo))
        formats = {".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
                   ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
                   ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
                   ".webp": ("image/webp", b"RIFF")}
        ext = os.path.splitext(path)[1].lower()
        if ext not in formats:
            raise StoreError("branding.logo supports local PNG, JPEG, or WebP files")
        try:
            with open(path, "rb") as fh:
                data = fh.read(2_000_001)
        except OSError as exc:
            raise StoreError("cannot read branding logo: %s" % exc)
        mime, signature = formats[ext]
        if len(data) > 2_000_000 or not data.startswith(signature) or (
                ext == ".webp" and data[8:12] != b"WEBP"):
            raise StoreError("branding.logo must be a matching image no larger than 2 MB")
        result["logo_data"] = "data:%s;base64,%s" % (
            mime, base64.b64encode(data).decode("ascii"))
    return result


def read_dashboard_config(path):
    path = os.path.abspath(path)
    try:
        with open(path, encoding="utf-8-sig") as fh:
            cfg = json.load(fh)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StoreError("cannot read dashboard configuration: %s" % exc)
    cfg = object_value(cfg, "dashboard configuration")
    unknown = set(cfg) - CONFIG_KEYS
    if unknown:
        raise StoreError("unknown dashboard settings: %s" % ", ".join(sorted(unknown)))
    if "sample" in cfg and not isinstance(cfg["sample"], bool):
        raise StoreError("sample must be true or false")
    base = os.path.dirname(path)
    for key in ("source", "cwd", "out", "dashboard"):
        value = cfg.get(key)
        if value is not None:
            text(value, key, required=True)
            cfg[key] = os.path.abspath(os.path.join(base, os.path.expanduser(value)))
    for key in ("provider", "session"):
        text(cfg.get(key), key)
    cfg["branding"] = branding(cfg.get("branding"), base=base)
    return cfg
