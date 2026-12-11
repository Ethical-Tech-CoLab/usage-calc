"""The command line: build, export, query, report, verify, sessions, init.

Every subcommand is a thin wrapper. The reasoning lives in the modules; this
file only decides what to call and what to print.
"""

import argparse
import json
import os
import runpy
import subprocess
import sys

from . import __version__
from .build import build as build_payload, inject, render, template_path
from .project import CONFIG_NAME, DEFAULTS, find_root, load_config
from .providers import DEFAULT_PROVIDER
from .store import StoreError, list_sessions, open_snapshot

TOOLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools")

# Subcommands that are pure pass-throughs to a bundled script. Kept as one
# mapping so main() and the subparsers cannot drift apart.
TOOL_CMDS = {
    "export": "export_session.py",
    "query": "query_sessions.py",
    "report": "report_fleet.py",
}


def cmd_init(args):
    root = find_root(args.root)
    path = os.path.join(root, CONFIG_NAME)
    if os.path.exists(path) and not args.force:
        print("%s already exists; pass --force to overwrite" % path)
        return 1
    # Derive what can be derived, so the file a user opens is already true
    # rather than a form of nulls they have to work out how to fill.
    derived = load_config(root)
    cfg = {k: v for k, v in DEFAULTS.items()}
    cfg["title"] = derived["title"]
    cfg["owner"] = derived["owner"]
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    print("wrote %s" % path)
    if cfg["owner"]:
        print("  owner  %s (from remote.origin.url)" % cfg["owner"])
    print("Edit `siblings` if other repositories are part of the same project "
          "but were worked on from another machine. Their usage cannot be seen "
          "from here, and naming them is what stops the total looking complete "
          "when it is a floor.")
    return 0


def cmd_sessions(args):
    con, tmp = open_snapshot(args.db)
    try:
        rows = list_sessions(con)
    finally:
        con.close()
    print("%-38s %7s  %-30s %s" % ("session", "reqs", "repository", "cwd"))
    for r in rows:
        print("%-38s %7d  %-30s %s"
              % (r["id"], r["requests"], r["repository"] or "-", r["cwd"] or "-"))
    return 0


def cmd_build(args):
    if args.provider != DEFAULT_PROVIDER:
        if args.db is not None:
            raise StoreError("--db is Copilot-only; use --source with other providers")
        return cmd_collect(args)
    if args.source is not None:
        if args.db is not None:
            raise StoreError("choose either --db or --source, not both")
        args.db = args.source
    root = find_root(args.root)
    cfg = load_config(root)
    data = build_payload(root=root, db=args.db, session=args.session,
                         cwd=args.cwd, config=cfg)

    out_json = args.out or os.path.join(root, cfg["out_json"])
    d = os.path.dirname(os.path.abspath(out_json))
    if d and not os.path.isdir(d):
        os.makedirs(d)
    with open(out_json, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=1)
        fh.write("\n")

    t = data["totals"]
    print("session %s" % data["session"]["id"])
    print("  %d requests over %d turns, %d models, %d sub-agents"
          % (t["requests"], t["turns"], t["models"], t["subagents"]))
    print("  %s AIU = $%s at list price" % (t["aiu"], t["usd"]))
    print("  tokens: %d cache-read, %d cache-write, %d output, %d fresh input"
          % (t["tokens"]["cache_read"], t["tokens"]["cache_write"],
             t["tokens"]["output"], t["tokens"]["input"]))
    print("  inference %.2f h summed, %.2f h union; wall span %.2f h"
          % (data["time"]["inference_sum_s"] / 3600,
             data["time"]["inference_union_s"] / 3600,
             data["time"]["wall_span_s"] / 3600))
    if data["fleet"]:
        f = data["fleet"]["totals"]
        print("  merged across %d projects on %d machines: %d requests, $%s"
              % (f["projects"], f["machines"], f["requests"], f["usd"]))
    print("  wrote %s" % out_json)

    if args.no_html:
        return 0
    out_html = args.dashboard or os.path.join(root, cfg["out_html"])
    if os.path.exists(out_html) and not args.fresh:
        # The project may have restyled its copy. Regenerating the numbers must
        # not throw that away, so an existing page is spliced, not replaced.
        inject(out_html, data)
        print("  injected into %s" % out_html)
    else:
        render(data, out_html)
        print("  rendered %s from %s" % (out_html, template_path()))
    return 0


def cmd_personal(args):
    from .personal import build_personal, render_personal

    if args.provider != DEFAULT_PROVIDER:
        if args.db is not None or args.contrib_dir or args.github_user or args.scan_root:
            raise StoreError("--db, --contrib-dir, --github-user, and --scan-root "
                             "are Copilot-personal options; other providers use --source")
        return cmd_collect(args)
    if args.source is not None:
        if args.db is not None:
            raise StoreError("choose either --db or --source, not both")
        args.db = args.source
    root = find_root(args.root)
    scan_roots = args.scan_root or [os.path.dirname(root)]
    data = build_personal(
        db=args.db,
        scan_roots=scan_roots,
        contrib_dirs=args.contrib_dir,
        github_users=args.github_user,
        github=not args.no_github,
    )
    out_json = args.out or os.path.join(root, "usage", "personal-data.json")
    out_html = args.dashboard or os.path.join(
        root, "usage", "personal-dashboard.html")
    directory = os.path.dirname(os.path.abspath(out_json))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory)
    with open(out_json, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=1)
        fh.write("\n")
    render_personal(data, out_html)
    print("personal history")
    print("  %d repositories observed; %d with local Copilot usage"
          % (len(data["portfolio"]),
             sum(1 for r in data["portfolio"] if r["copilot_requests"])))
    print("  %d sessions, %d requests, $%s list-price equivalent"
          % (data["local"]["sessions"], data["local"]["totals"]["requests"],
             data["local"]["totals"]["usd"]))
    print("  %d non-GitHub or unresolved workspaces"
          % len(data["non_github"]))
    print("  wrote %s" % out_json)
    print("  rendered %s" % out_html)
    return 0


def cmd_providers(args):
    from .providers import get_provider, provider_names

    descriptions = [get_provider(name).describe() for name in provider_names()]
    if args.json:
        print(json.dumps(descriptions, indent=2))
    else:
        for info in descriptions:
            print("%s%s: %s" % (
                info["name"], " (default)" if info["name"] == DEFAULT_PROVIDER else "",
                info["label"]))
            print("  available: " + "; ".join(info["capabilities"]))
            for note in info["limitations"]:
                print("  limitation: " + note)
    return 0


def cmd_collect(args):
    from .presentation import read_dashboard_config
    from .provider_report import (PROVIDER_TEMPLATE_MARKER, build_provider_report,
                                  render_provider_report)

    config_path = getattr(args, "config", None)
    config = read_dashboard_config(config_path) if config_path else {}
    provider = args.provider or config.get("provider") or DEFAULT_PROVIDER
    source = args.source if args.source is not None else config.get("source")
    root = find_root(args.root)
    if config.get("sample", False):
        from .sample import sample_dashboard

        if (source is not None or getattr(args, "session", None) or
                getattr(args, "cwd", None) or config.get("session") or config.get("cwd")):
            raise StoreError("sample mode cannot read or filter local usage; set sample=false first")
        data = sample_dashboard(provider)
    else:
        data = build_provider_report(
            provider=provider, source=source,
            session=getattr(args, "session", None) or config.get("session"),
            cwd=getattr(args, "cwd", None) or config.get("cwd"))
    out_json = args.out or config.get("out") or os.path.join(root, "usage", provider + "-data.json")
    out_html = args.dashboard or config.get("dashboard") or os.path.join(
        root, "usage", provider + "-dashboard.html")
    if (not getattr(args, "no_html", False) and os.path.exists(out_html)
            and not getattr(args, "fresh", False)):
        with open(out_html, encoding="utf-8") as fh:
            if PROVIDER_TEMPLATE_MARKER not in fh.read(512):
                raise StoreError("refusing to overwrite a non-provider dashboard; "
                                 "choose another --dashboard or explicitly use "
                                 "collect/build --fresh")
    os.makedirs(os.path.dirname(os.path.abspath(out_json)), exist_ok=True)
    with open(out_json, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=1, allow_nan=False)
        fh.write("\n")
    print("%s: %d records; no GitHub contribution lookup" %
          (data["provider"]["label"], data["totals"]["records"]))
    print("  units: " + ", ".join("%s %s" % (v, k)
                                   for k, v in data["totals"]["units"].items()))
    print("  wrote %s" % out_json)
    if not getattr(args, "no_html", False):
        render_provider_report(data, out_html, brand=config.get("branding"))
        print("  rendered %s" % out_html)
    return 0


def cmd_sample(args):
    from .sample import create_sample

    paths = create_sample(args.output, provider=args.provider, preset=args.brand,
                          theme=args.theme)
    print("SYNTHETIC SAMPLE: no local accounts or usage stores were read.")
    for path in paths:
        print("  wrote %s" % path)
    print("Copy this directory. Edit dashboard-config.json, then run:")
    print('  usage-calc collect --config "%s"' % paths[0])
    return 0


def cmd_plan(args):
    from .metrics import daily
    from .store import load_events, pick_session
    from .todos import sessions_with_todos, summary as todo_summary
    import shutil as _shutil

    if args.all:
        rows = sessions_with_todos()
        if not rows:
            print("no session on this machine has kept a todo list")
            return 0
        print("%-38s %6s  %s" % ("session", "todos", "last touched"))
        for r in rows:
            print("%-38s %6d  %s" % (r["session"], r["todos"], r["last"] or ""))
        return 0

    root = find_root(args.root)
    cfg = load_config(root)
    con, tmp = open_snapshot(args.db)
    try:
        sess = pick_session(con, cwd=args.cwd or root, session=args.session)
        sid = sess["id"]
        events = load_events(con, sid)
    finally:
        con.close()
        _shutil.rmtree(tmp, ignore_errors=True)

    day_rows = daily(events, _turnless(events))
    work = {r["date"]: r["requests"] for r in day_rows}
    s = todo_summary(sid, work_days=work)
    if not s:
        print("session %s kept no todo list" % sid)
        return 0
    if args.json:
        print(json.dumps(s, indent=2))
        return 0

    print("session %s" % sid)
    print("  %d todos, %d dependency edges over %d of them"
          % (s["total"], s["deps"]["edges"], s["deps"]["todos"]))
    print("  by status: " + ", ".join("%s %d" % (k, v)
                                      for k, v in s["by_status"].items() if v))
    lt = s["lifetime"]
    if lt["median_s"] is not None:
        print("  time open: median %.0f s, max %.0f s - over the %d rows where it "
              "is measurable" % (lt["median_s"], lt["max_s"], lt["measurable"]))
    print("  %d rows were never observed in progress, so their duration is "
          "missing, not zero" % lt["same_second"])
    c = s.get("coverage")
    if c:
        print()
        print("  planning covered %d of %d working days" %
              (c["planned_days"], c["work_days"]))
        print("  %s of billed requests (%d of %d) happened on a day with a plan"
              % (("%.0f%%" % c["pct"]) if c["pct"] is not None else "n/a",
                 c["requests_planned"], c["requests_total"]))
        if c["unplanned_days"]:
            print("  no plan written on: " + ", ".join(c["unplanned_days"]))
    print()
    print("  completion rate is not reported: a session closes its list as it")
    print("  goes, so the rate measures tidying and reads 100% for everyone.")
    return 0


def _turnless(events):
    """daily() needs turn starts only to count them; plan output ignores that."""
    return []


def cmd_export(args):
    return _run_tool("export_session.py", args.rest)


def cmd_query(args):
    return _run_tool("query_sessions.py", args.rest)


def cmd_report(args):
    return _run_tool("report_fleet.py", args.rest)


def cmd_verify(args):
    root = find_root(args.root)
    cfg = load_config(root)
    page = args.page or os.path.join(root, cfg["out_html"])
    js = os.path.join(TOOLS, "verify_usage.js")
    try:
        return subprocess.call(["node", js, page])
    except FileNotFoundError:
        print("node was not found on PATH. The verifier drives a real browser "
              "through Playwright; the Python side of the package needs "
              "neither.")
        return 2


def _run_tool(name, rest):
    path = os.path.join(TOOLS, name)
    sys.argv = [path] + list(rest)
    try:
        runpy.run_path(path, run_name="__main__")
    except SystemExit as e:
        return e.code or 0
    return 0


def main(argv=None):
    # The three pass-through subcommands are split off BEFORE argparse sees
    # them. argparse.REMAINDER looks like it does this and does not: a leading
    # option (`usage-calc export --list`) is matched against the parser's own
    # optionals first and reported as unrecognised, so every flag the wrapped
    # tool documents would have been rejected at the door.
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in TOOL_CMDS:
        return _run_tool(TOOL_CMDS[argv[0]], argv[1:])

    ap = argparse.ArgumentParser(
        prog="usage-calc",
        description="What a Copilot CLI project actually cost, measured not guessed.")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="write a usage-calc.json into a project")
    p.add_argument("--root")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("sessions", help="list what the local store holds")
    p.add_argument("--db", default=None)
    p.set_defaults(fn=cmd_sessions)

    p = sub.add_parser("providers", help="list provider capabilities and limitations")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_providers)

    p = sub.add_parser("collect", help="build a capability-aware provider usage report")
    p.add_argument("--root")
    p.add_argument("--config", help="portable dashboard JSON; paths resolve relative to this file")
    p.add_argument("--provider", help="override configured provider (default: copilot)")
    p.add_argument("--source", help="local file or directory; Copilot uses its local DB by default")
    p.add_argument("--session")
    p.add_argument("--cwd")
    p.add_argument("--out")
    p.add_argument("--dashboard")
    p.add_argument("--no-html", action="store_true")
    p.add_argument("--fresh", action="store_true",
                   help="allow replacing an existing non-provider dashboard")
    p.set_defaults(fn=cmd_collect)

    from .presentation import BRAND_PRESETS, THEMES

    p = sub.add_parser("sample", help="create a copyable, brandable sample dashboard")
    p.add_argument("--output", default=os.path.join("usage", "starter"))
    p.add_argument("--provider", default=DEFAULT_PROVIDER)
    p.add_argument("--brand", choices=BRAND_PRESETS, default="colab")
    p.add_argument("--theme", choices=THEMES, default="system")
    p.set_defaults(fn=cmd_sample)

    p = sub.add_parser("build", help="generate the data and the dashboard")
    p.add_argument("--root")
    p.add_argument("--provider", default=DEFAULT_PROVIDER)
    p.add_argument("--source", help="provider source file/directory; --db remains Copilot-only")
    p.add_argument("--db", default=None)
    p.add_argument("--session", help="read a specific session id")
    p.add_argument("--cwd", help="read the session recorded for this directory")
    p.add_argument("--out", help="where to write the JSON payload")
    p.add_argument("--dashboard", help="where to write or update the HTML")
    p.add_argument("--fresh", action="store_true",
                   help="overwrite the dashboard from the packaged template, "
                        "discarding any local styling")
    p.add_argument("--no-html", action="store_true", help="JSON only")
    p.set_defaults(fn=cmd_build)

    p = sub.add_parser(
        "personal",
        help="build an all-repository dashboard for the current user")
    p.add_argument("--root")
    p.add_argument("--provider", default=DEFAULT_PROVIDER)
    p.add_argument("--source", help="provider source file/directory; --db remains Copilot-only")
    p.add_argument("--db", default=None)
    p.add_argument("--scan-root", action="append",
                   help="local root to scan for Git worktrees; repeatable")
    p.add_argument("--contrib-dir", action="append",
                   help="directory of exports from another machine; repeatable")
    p.add_argument("--github-user", action="append",
                   help="GitHub login to include; repeatable")
    p.add_argument("--no-github", action="store_true",
                   help="build from local history without querying GitHub")
    p.add_argument("--out", help="where to write the JSON payload")
    p.add_argument("--dashboard", help="where to write the HTML dashboard")
    p.set_defaults(fn=cmd_personal)

    p = sub.add_parser("export", help="export this machine's usage for another to merge")
    p.add_argument("rest", nargs="*")
    p.set_defaults(fn=cmd_export)

    p = sub.add_parser("query", help="what has this machine been doing lately")
    p.add_argument("rest", nargs="*")
    p.set_defaults(fn=cmd_query)

    p = sub.add_parser("report", help="print merged contributions without building a page")
    p.add_argument("rest", nargs="*")
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("verify", help="drive the dashboard in a browser and check it")
    p.add_argument("--root")
    p.add_argument("--page")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("plan", help="how much of the billed work was planned")
    p.add_argument("--root")
    p.add_argument("--db", default=None)
    p.add_argument("--session")
    p.add_argument("--cwd")
    p.add_argument("--all", action="store_true",
                   help="list every session on this machine that kept a list")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_plan)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except StoreError as e:
        print("usage-calc: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
