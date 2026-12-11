"""Build a person-wide dashboard from local Copilot and visible GitHub history."""

import datetime as dt
import json
import os
import re
import shutil
import subprocess

from .build import MARKER
from .contrib import read_contributions
from .energy import resource_consumption
from .github_history import fetch_history
from .intervals import busy_union
from .metrics import (CHANNELS, active_time, daily, group, local_zone,
                      merged_turns)
from .store import (NANO_PER_AIU, StoreError, list_sessions, load_events,
                    open_snapshot, tok, usd)


GITHUB_REMOTE = re.compile(
    r"^(?:https?://github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"(?P<repo>[^/]+/[^/]+?)(?:\.git)?/?$", re.I)
SKIP_DIRS = {
    ".git", ".venv", "node_modules", "vendor", "dist", "build", "target",
    "__pycache__", ".next", ".cache",
}

PERSONAL_NOT_MEASURED = [
    ["Other machines", "The Copilot ledger is local to each machine. Work from "
     "another laptop, a cloud workstation, Codespaces, or a replaced machine is "
     "absent unless its session exports are supplied with --contrib-dir."],
    ["Other AI tools", "Only the GitHub Copilot session store is measured. Web "
     "chat, API calls, model playgrounds, and other coding assistants are absent."],
    ["All work", "A repository can contain manual work with no Copilot request, "
     "and local work can remain uncommitted. GitHub activity and Copilot usage "
     "are two overlapping observations, not a complete timesheet."],
    ["Actual bill", "Dollar values are list-price equivalents derived from the "
     "client ledger, not subscription charges or an invoice."],
    ["Resource consumption", "Electricity and water are not measured by the "
     "ledger. OpenAI query statistics are applied as conditional proxies, "
     "not provider-specific or lifecycle measurements."],
    ["Value and authorship", "Requests, tokens, commits, issues, pull requests, "
     "and reviews are volume signals. They do not establish quality, value, or "
     "how much of a resulting artifact was authored by a person or a model."],
]


def normalize_github_remote(remote):
    if not remote:
        return None
    match = GITHUB_REMOTE.match(remote.strip())
    return match.group("repo") if match else None


def _git(path, *args):
    try:
        out = subprocess.run(["git", "-C", path] + list(args),
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def scan_checkouts(roots, max_depth=4):
    """Find local Git worktrees without treating their presence as contribution."""
    found = []
    for supplied in roots:
        root = os.path.abspath(os.path.expanduser(supplied))
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip("\\/").count(os.sep)
        for current, dirs, files in os.walk(root):
            depth = current.rstrip("\\/").count(os.sep) - base_depth
            is_repo = ".git" in dirs or ".git" in files
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and
                       not d.startswith(".")]
            if is_repo:
                remote = _git(current, "config", "--get", "remote.origin.url")
                found.append({
                    "root": os.path.normcase(os.path.abspath(current)),
                    "name": os.path.basename(current),
                    "remote": remote or None,
                    "github": normalize_github_remote(remote),
                    "head": _git(current, "rev-parse", "--abbrev-ref", "HEAD") or None,
                })
                dirs[:] = []
            elif depth >= max_depth:
                dirs[:] = []
    unique = {}
    for row in found:
        unique[row["root"]] = row
    return sorted(unique.values(), key=lambda r: r["root"])


def _checkout_for(cwd, checkouts):
    if not cwd:
        return None
    path = os.path.normcase(os.path.abspath(cwd))
    hits = [c for c in checkouts
            if path == c["root"] or path.startswith(c["root"] + os.sep)]
    return max(hits, key=lambda c: len(c["root"])) if hits else None


def _session_identity(session, checkouts):
    checkout = _checkout_for(session.get("cwd"), checkouts)
    if checkout and checkout.get("github"):
        return "github", checkout["github"], checkout
    repo = session.get("repository")
    if repo and re.match(r"^[^/\\]+/[^/\\]+$", repo):
        return "github", repo, checkout
    if checkout:
        return "other_git", checkout.get("remote") or checkout["name"], checkout
    cwd = session.get("cwd") or "unknown workspace"
    if "\\.copilot\\chats\\" in cwd.lower() or "/.copilot/chats/" in cwd.lower():
        return "copilot_chat", "Copilot chat workspace", None
    return "local", os.path.basename(cwd.rstrip("\\/")) or cwd, None


def _workspace_row(kind, name):
    return {
        "key": ("%s:%s" % (kind, name)).lower(),
        "kind": kind,
        "name": name,
        "sessions": 0,
        "sessions_without_usage": 0,
        "requests": 0,
        "turns": 0,
        "tokens": 0,
        "nano_aiu": 0,
        "usd": 0,
        "first_session": None,
        "last_session": None,
        "first_usage": None,
        "last_usage": None,
        "local_checkout": False,
        "_events": [],
    }


def _min_value(old, new):
    return min(old, new) if old and new else old or new


def _max_value(old, new):
    return max(old, new) if old and new else old or new


def local_history(db=None, scan_roots=None, contrib_dirs=None):
    """Aggregate every session, resolving missing repository IDs from worktrees."""
    checkouts = scan_checkouts(scan_roots or [])
    con, tmp = open_snapshot(db)
    try:
        sessions = list_sessions(con)
        session_ids = {s["id"] for s in sessions}
        workspaces = {}
        all_events = []
        for session in sessions:
            kind, name, checkout = _session_identity(session, checkouts)
            key = ("%s:%s" % (kind, name)).lower()
            row = workspaces.setdefault(key, _workspace_row(kind, name))
            row["sessions"] += 1
            row["first_session"] = _min_value(row["first_session"],
                                               session.get("created_at"))
            row["last_session"] = _max_value(row["last_session"],
                                              session.get("updated_at"))
            row["local_checkout"] = row["local_checkout"] or bool(checkout)
            events = load_events(con, session["id"], strict=True) \
                if session["requests"] else []
            if not events:
                row["sessions_without_usage"] += 1
                continue
            for event in events:
                event = dict(event)
                event["turn"] = "%s:%s" % (session["id"], event["turn"])
                row["_events"].append(event)
                all_events.append(event)
    finally:
        con.close()
        shutil.rmtree(tmp, ignore_errors=True)

    seen_contributions = set(session_ids)
    contribution_sessions = 0
    for directory in contrib_dirs or []:
        for contribution in read_contributions(directory, quiet=True):
            meta = contribution["meta"]
            sid = meta.get("session_id")
            if sid in seen_contributions:
                continue
            seen_contributions.add(sid)
            contribution_sessions += 1
            synthetic = {
                "repository": meta.get("repository"),
                "cwd": None,
            }
            kind, name, _ = _session_identity(synthetic, checkouts)
            if kind == "local" and meta.get("project"):
                name = meta["project"]
            key = ("%s:%s" % (kind, name)).lower()
            row = workspaces.setdefault(key, _workspace_row(kind, name))
            row["sessions"] += 1
            events = contribution["events"]
            totals = meta.get("totals") or {}
            row["first_session"] = _min_value(
                row["first_session"], totals.get("first"))
            row["last_session"] = _max_value(
                row["last_session"], totals.get("last"))
            row["_events"].extend(events)
            all_events.extend(events)

    all_events.sort(key=lambda e: e["ts"])
    for row in workspaces.values():
        events = sorted(row.pop("_events"), key=lambda e: e["ts"])
        row["requests"] = len(events)
        row["turns"] = len({e["turn"] for e in events})
        row["tokens"] = sum(tok(e, k) for e in events for k in CHANNELS)
        row["nano_aiu"] = sum(e["nano"] for e in events)
        row["usd"] = round(usd(row["nano_aiu"]), 2)
        if events:
            row["first_usage"] = events[0]["at"]
            row["last_usage"] = events[-1]["at"]

    first_session = min((r["first_session"] for r in workspaces.values()
                         if r["first_session"]), default=None)
    last_session = max((r["last_session"] for r in workspaces.values()
                        if r["last_session"]), default=None)
    total_nano = sum(e["nano"] for e in all_events)
    union_s, _ = busy_union(all_events) if all_events else (0, [])
    day_rows = daily(all_events, merged_turns(all_events)) if all_events else []
    return {
        "sessions": len(sessions) + contribution_sessions,
        "sessions_with_usage": (sum(1 for s in sessions if s["requests"]) +
                                contribution_sessions),
        "first_session": first_session,
        "last_session": last_session,
        "first_usage": all_events[0]["at"] if all_events else None,
        "last_usage": all_events[-1]["at"] if all_events else None,
        "workspaces": sorted(workspaces.values(),
                             key=lambda r: (-r["nano_aiu"], r["name"].lower())),
        "checkouts": {
            "scanned_roots": len(scan_roots or []),
            "found": len(checkouts),
            "github": sum(1 for c in checkouts if c["github"]),
            "other_git": sum(1 for c in checkouts if not c["github"]),
            "rows": [{
                "kind": "github" if c["github"] else "other_git",
                "name": c["github"] or c["remote"] or c["name"],
                "head": c["head"],
            } for c in checkouts],
        },
        "contributions": {
            "directories": len(contrib_dirs or []),
            "sessions_added": contribution_sessions,
        },
        "totals": {
            "requests": len(all_events),
            "turns": len({e["turn"] for e in all_events}),
            "nano_aiu": total_nano,
            "aiu": round(total_nano / NANO_PER_AIU, 3),
            "usd": round(usd(total_nano), 2),
            "tokens": dict(
                {k: sum(tok(e, k) for e in all_events) for k in CHANNELS},
                reasoning=sum(e["reasoning"] for e in all_events)),
            "models": len({e["model"] for e in all_events}),
            "model_union_s": round(union_s, 1),
        },
        "models": group(all_events, "model", "model") if all_events else [],
        "days": {
            "zone": local_zone(),
            "rows": day_rows,
            "active": active_time(all_events) if all_events else [],
        },
    }


def merge_portfolio(local, github):
    """Join GitHub-visible repositories, local usage, and observed checkouts."""
    repos = {}
    accounts = {a["login"].lower() for a in github["accounts"]}
    for account in github["accounts"]:
        for source in account["repositories"]:
            key = source["nameWithOwner"].lower()
            row = repos.setdefault(key, {
                "name": source["nameWithOwner"],
                "url": source.get("url"),
                "private": source.get("isPrivate"),
                "scope": source.get("scope"),
                "accounts": [],
                "commits": 0, "issues": 0, "pull_requests": 0, "reviews": 0,
                "first_contribution": None, "last_contribution": None,
                "copilot_requests": 0, "copilot_tokens": 0, "copilot_usd": 0,
                "copilot_sessions": 0, "first_usage": None, "last_usage": None,
                "local_checkout": False, "github_visible": True,
            })
            row["accounts"].append(source["account"])
            for field in ("commits", "issues", "pull_requests", "reviews"):
                row[field] += source.get(field, 0)
            row["first_contribution"] = _min_value(
                row["first_contribution"], source.get("first_contribution"))
            row["last_contribution"] = _max_value(
                row["last_contribution"], source.get("last_contribution"))

    for source in local["workspaces"]:
        if source["kind"] != "github":
            continue
        key = source["name"].lower()
        owner = source["name"].split("/", 1)[0]
        row = repos.setdefault(key, {
            "name": source["name"],
            "url": "https://github.com/" + source["name"],
            "private": None,
            "scope": "personal" if owner.lower() in accounts else "unclassified",
            "accounts": [],
            "commits": 0, "issues": 0, "pull_requests": 0, "reviews": 0,
            "first_contribution": None, "last_contribution": None,
            "copilot_requests": 0, "copilot_tokens": 0, "copilot_usd": 0,
            "copilot_sessions": 0, "first_usage": None, "last_usage": None,
            "local_checkout": False, "github_visible": False,
        })
        row["copilot_requests"] += source["requests"]
        row["copilot_tokens"] += source["tokens"]
        row["copilot_usd"] = round(row["copilot_usd"] + source["usd"], 2)
        row["copilot_sessions"] += source["sessions"]
        row["first_usage"] = _min_value(row["first_usage"], source["first_usage"])
        row["last_usage"] = _max_value(row["last_usage"], source["last_usage"])
        row["local_checkout"] = row["local_checkout"] or source["local_checkout"]

    for checkout in local["checkouts"]["rows"]:
        if checkout["kind"] != "github":
            continue
        key = checkout["name"].lower()
        owner = checkout["name"].split("/", 1)[0]
        row = repos.setdefault(key, {
            "name": checkout["name"],
            "url": "https://github.com/" + checkout["name"],
            "private": None,
            "scope": "personal" if owner.lower() in accounts else "unclassified",
            "accounts": [],
            "commits": 0, "issues": 0, "pull_requests": 0, "reviews": 0,
            "first_contribution": None, "last_contribution": None,
            "copilot_requests": 0, "copilot_tokens": 0, "copilot_usd": 0,
            "copilot_sessions": 0, "first_usage": None, "last_usage": None,
            "local_checkout": True, "github_visible": False,
        })
        row["local_checkout"] = True
    return sorted(repos.values(),
                  key=lambda r: (-(r["copilot_usd"]), -(r["commits"] +
                                      r["issues"] + r["pull_requests"] + r["reviews"]),
                                 r["name"].lower()))


def build_personal(db=None, scan_roots=None, contrib_dirs=None,
                   github_users=None, github=True):
    local = local_history(db=db, scan_roots=scan_roots,
                          contrib_dirs=contrib_dirs)
    gh = fetch_history(logins=github_users) if github else {
        "accounts": [], "unavailable_accounts": [], "errors": [],
        "auth_error": "GitHub lookup disabled",
    }
    portfolio = merge_portfolio(local, gh)
    non_github = [r for r in local["workspaces"] if r["kind"] != "github"]
    github_years = {}
    for account in gh["accounts"]:
        for year in account["years"]:
            row = github_years.setdefault(year["year"], {
                "year": year["year"], "commits": 0, "issues": 0,
                "pull_requests": 0, "reviews": 0, "restricted": 0,
                "repository_cap_possible": False,
            })
            for field in ("commits", "issues", "pull_requests", "reviews",
                          "restricted"):
                row[field] += year[field]
            row["repository_cap_possible"] |= year["repository_cap_possible"]

    limitations = list(PERSONAL_NOT_MEASURED)
    if gh["unavailable_accounts"]:
        names = ", ".join(a.get("login") or "unknown"
                          for a in gh["unavailable_accounts"])
        limitations.append([
            "Unavailable GitHub identities",
            "The local GitHub CLI knows about %s, but authentication is invalid. "
            "Private and organization activity visible only to those identities "
            "is not in this build." % names,
        ])
    if any(y["repository_cap_possible"] for y in github_years.values()):
        limitations.append([
            "GitHub repository cap",
            "At least one annual contribution query returned the API maximum "
            "of 100 repositories for a contribution type. Its totals remain "
            "GitHub's totals, but some repository-level attribution may be absent.",
        ])
    limitations.extend([
        ["GitHub visibility", "GitHub rows include only contributions attributed "
         "to the selected login(s) and visible to the current token. Private "
         "contributions may be counted without revealing a repository; SSO, "
         "email attribution, deleted repositories, and revoked access can all "
         "create gaps."],
        ["Repository-list semantics", "A local checkout proves only that a worktree "
         "exists. It does not prove contribution. A GitHub contribution can also "
         "exist with no local checkout on this machine."],
        ["Retention", "The oldest session can predate the oldest usage event. That "
         "shows when the usage table began recording on this machine; it does not "
         "establish a permanent retention policy. Export periodically."],
        ["Publishing privacy", "This personal build can name private repositories "
         "and non-GitHub workspaces. The HTML is self-contained and embeds the "
         "data, so redacting the visible table does not remove it from the file. "
         "Review before sharing or publishing."],
    ])
    return {
        "schema": "copilot-personal-usage/1",
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
                          .isoformat().replace("+00:00", "Z"),
        "generator": "usage-calc personal",
        "local": local,
        "resources": resource_consumption(local["models"]),
        "github": {
            "accounts": [{
                "login": a["login"], "name": a["name"],
                "created_at": a["created_at"],
                "organizations": a["organizations"],
                "repositories_total": a["repositories_total"],
            } for a in gh["accounts"]],
            "unavailable_accounts": gh["unavailable_accounts"],
            "errors": gh["errors"],
            "auth_error": gh["auth_error"],
            "years": sorted(github_years.values(), key=lambda r: r["year"]),
            "restricted_total": sum(r["restricted"] for r in github_years.values()),
        },
        "portfolio": portfolio,
        "non_github": non_github,
        "limitations": limitations,
    }


def personal_template_path():
    return os.path.join(os.path.dirname(__file__), "templates",
                        "personal-dashboard.html")


def render_personal(data, output, template=None):
    src = template or personal_template_path()
    with open(src, encoding="utf-8") as fh:
        html = fh.read()
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    if html.count(MARKER) != 2:
        raise StoreError("%s must contain exactly two %s markers" % (src, MARKER))
    html = html.replace(MARKER + "null" + MARKER,
                        MARKER + payload + MARKER)
    directory = os.path.dirname(os.path.abspath(output))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory)
    with open(output, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(html)
    return output
