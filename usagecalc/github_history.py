"""GitHub contribution history visible to the currently authenticated CLI."""

import datetime as dt
import json
import subprocess

from .store import StoreError


PROFILE_QUERY = """
query($login:String!,$after:String) {
  user(login:$login) {
    login name createdAt
    organizations(first:100) { nodes { login } }
    repositoriesContributedTo(
      first:100, after:$after, includeUserRepositories:true,
      contributionTypes:[COMMIT,ISSUE,PULL_REQUEST,PULL_REQUEST_REVIEW,REPOSITORY]
    ) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes { nameWithOwner url isPrivate owner { login } }
    }
  }
}
"""

CONTRIBUTIONS_QUERY = """
query($login:String!,$from:DateTime!,$to:DateTime!) {
  user(login:$login) {
    contributionsCollection(from:$from,to:$to) {
      startedAt endedAt restrictedContributionsCount
      totalCommitContributions totalIssueContributions
      totalPullRequestContributions totalPullRequestReviewContributions
      commitContributionsByRepository(maxRepositories:100) {
        repository { nameWithOwner url isPrivate owner { login } }
        contributions(first:1) { totalCount nodes { occurredAt } }
        last: contributions(last:1) { nodes { occurredAt } }
      }
      issueContributionsByRepository(maxRepositories:100) {
        repository { nameWithOwner url isPrivate owner { login } }
        contributions(first:1) { totalCount nodes { occurredAt } }
        last: contributions(last:1) { nodes { occurredAt } }
      }
      pullRequestContributionsByRepository(maxRepositories:100) {
        repository { nameWithOwner url isPrivate owner { login } }
        contributions(first:1) { totalCount nodes { occurredAt } }
        last: contributions(last:1) { nodes { occurredAt } }
      }
      pullRequestReviewContributionsByRepository(maxRepositories:100) {
        repository { nameWithOwner url isPrivate owner { login } }
        contributions(first:1) { totalCount nodes { occurredAt } }
        last: contributions(last:1) { nodes { occurredAt } }
      }
    }
  }
}
"""


def auth_accounts():
    """Return usable and unusable GitHub identities known to `gh`."""
    raw = subprocess.run(
        ["gh", "auth", "status", "--json", "hosts"],
        capture_output=True, text=True, timeout=30)
    if not raw.stdout.strip():
        return {"available": [], "unavailable": [], "error": raw.stderr.strip()}
    try:
        hosts = json.loads(raw.stdout).get("hosts", {})
    except json.JSONDecodeError as exc:
        raise StoreError("gh auth status returned invalid JSON: %s" % exc)
    available, unavailable = [], []
    for host, rows in hosts.items():
        for row in rows:
            item = {
                "host": host,
                "login": row.get("login"),
                "active": bool(row.get("active")),
                "state": row.get("state"),
                "error": row.get("error"),
            }
            (available if row.get("state") == "success" else unavailable).append(item)
    return {"available": available, "unavailable": unavailable, "error": None}


def _graphql(query, variables):
    raw = subprocess.run(
        ["gh", "api", "graphql", "--input", "-"],
        input=json.dumps({"query": query, "variables": variables}),
        capture_output=True, text=True, timeout=120)
    if raw.returncode != 0:
        raise StoreError("GitHub GraphQL query failed: %s" %
                         (raw.stderr.strip() or "unknown gh error"))
    try:
        doc = json.loads(raw.stdout)
    except json.JSONDecodeError as exc:
        raise StoreError("GitHub GraphQL returned invalid JSON: %s" % exc)
    if doc.get("errors"):
        raise StoreError("GitHub GraphQL query failed: %s" %
                         "; ".join(e.get("message", "unknown error")
                                   for e in doc["errors"]))
    return doc["data"]


def _year_windows(created_at, now=None):
    """Calendar-year windows, each safely within GitHub's one-year maximum."""
    start = dt.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    end = now or dt.datetime.now(dt.timezone.utc)
    cursor = start
    while cursor < end:
        year_end = dt.datetime(cursor.year + 1, 1, 1, tzinfo=dt.timezone.utc)
        stop = min(end, year_end - dt.timedelta(seconds=1))
        yield cursor, stop
        cursor = year_end


def _edge_date(row, which):
    nodes = (row.get(which) or {}).get("nodes") or []
    return nodes[0].get("occurredAt") if nodes else None


def _merge_contribution_rows(repos, rows, kind):
    for row in rows:
        meta = row["repository"]
        name = meta["nameWithOwner"]
        dest = repos.setdefault(name.lower(), dict(meta))
        dest.setdefault("nameWithOwner", name)
        dest.setdefault("commits", 0)
        dest.setdefault("issues", 0)
        dest.setdefault("pull_requests", 0)
        dest.setdefault("reviews", 0)
        count = row["contributions"]["totalCount"]
        dest[kind] += count
        dates = [_edge_date(row, "contributions"), _edge_date(row, "last")]
        dates = [d for d in dates if d]
        if dates:
            lo, hi = min(dates), max(dates)
            dest["first_contribution"] = min(
                [lo, dest.get("first_contribution")] if dest.get("first_contribution")
                else [lo])
            dest["last_contribution"] = max(
                [hi, dest.get("last_contribution")] if dest.get("last_contribution")
                else [hi])


def fetch_account(login, now=None):
    """Fetch all repository names and year-bounded contribution counts."""
    after = None
    profile = None
    listed = {}
    while True:
        data = _graphql(PROFILE_QUERY, {"login": login, "after": after})
        user = data.get("user")
        if not user:
            raise StoreError("GitHub user %s was not found or is not visible" % login)
        profile = profile or user
        conn = user["repositoriesContributedTo"]
        for repo in conn["nodes"]:
            listed[repo["nameWithOwner"].lower()] = dict(repo)
        if not conn["pageInfo"]["hasNextPage"]:
            total = conn["totalCount"]
            break
        after = conn["pageInfo"]["endCursor"]

    repos = dict(listed)
    years = []
    for start, stop in _year_windows(profile["createdAt"], now=now):
        variables = {
            "login": login,
            "from": start.isoformat().replace("+00:00", "Z"),
            "to": stop.isoformat().replace("+00:00", "Z"),
        }
        coll = _graphql(CONTRIBUTIONS_QUERY, variables)["user"]["contributionsCollection"]
        mapping = (
            ("commitContributionsByRepository", "commits"),
            ("issueContributionsByRepository", "issues"),
            ("pullRequestContributionsByRepository", "pull_requests"),
            ("pullRequestReviewContributionsByRepository", "reviews"),
        )
        for source, kind in mapping:
            _merge_contribution_rows(repos, coll[source], kind)
        years.append({
            "year": start.year,
            "from": coll["startedAt"],
            "to": coll["endedAt"],
            "commits": coll["totalCommitContributions"],
            "issues": coll["totalIssueContributions"],
            "pull_requests": coll["totalPullRequestContributions"],
            "reviews": coll["totalPullRequestReviewContributions"],
            "restricted": coll["restrictedContributionsCount"],
            "repository_cap_possible": any(len(coll[source]) == 100
                                           for source, _ in mapping),
        })

    orgs = {o["login"].lower() for o in profile["organizations"]["nodes"]}
    rows = []
    for repo in repos.values():
        owner = repo["owner"]["login"]
        repo.update({
            "commits": repo.get("commits", 0),
            "issues": repo.get("issues", 0),
            "pull_requests": repo.get("pull_requests", 0),
            "reviews": repo.get("reviews", 0),
            "scope": ("personal" if owner.lower() == login.lower()
                      else "organization" if owner.lower() in orgs else "external"),
            "account": login,
        })
        rows.append(repo)
    return {
        "login": login,
        "name": profile.get("name"),
        "created_at": profile["createdAt"],
        "organizations": sorted(orgs),
        "repositories_total": total,
        "repositories": sorted(rows, key=lambda r: r["nameWithOwner"].lower()),
        "years": years,
    }


def fetch_history(logins=None, now=None):
    """Fetch history for usable identities, retaining unusable identities as gaps."""
    auth = auth_accounts()
    selected = list(logins or [a["login"] for a in auth["available"] if a["active"]])
    accounts, errors = [], []
    for login in dict.fromkeys(selected):
        try:
            accounts.append(fetch_account(login, now=now))
        except StoreError as exc:
            errors.append({"login": login, "error": str(exc)})
    return {
        "accounts": accounts,
        "unavailable_accounts": auth["unavailable"],
        "errors": errors,
        "auth_error": auth["error"],
    }
