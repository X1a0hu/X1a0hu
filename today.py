#!/usr/bin/env python3
"""Refresh the neofetch-style profile SVGs with live GitHub stats.

Uses the REST API (the Actions GITHUB_TOKEN cannot read several GraphQL
fields such as stargazers, so GraphQL is avoided entirely). Queries
followers, repos, stars, authored commits and lines of code, then
rewrites the dynamic <tspan> nodes (by id) in dark_mode.svg /
light_mode.svg, recomputing the dot leaders so values stay right-aligned.

Lines of code are counted per file, excluding generated / vendored /
bulk-data files (node_modules, dist, lockfiles, minified bundles,
source maps, large data dumps, ...). Counting raw commit totals made
one bulk-imported repository dominate the card (2.48M of 2.56M lines
from 12 commits), which reads as inflated. The per-file filter keeps
authored code from every repository, and each run prints a per-repo
breakdown (kept vs filtered) so the Actions log shows exactly what
was excluded. Repositories can also be excluded wholesale via
EXCLUDED_REPOS below; that list is intentionally empty.

Environment:
  ACCESS_TOKEN  GitHub token (falls back to GITHUB_TOKEN; optional for
                local runs against public data, at a lower rate limit)
  USER_NAME     GitHub login to profile (default: X1a0hu)
"""

import hashlib
import os
import re

import requests
from lxml import etree

API = "https://api.github.com"
TOKEN = os.environ.get("ACCESS_TOKEN") or os.environ.get("GITHUB_TOKEN")
USER = os.environ.get("USER_NAME", "X1a0hu")

HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
if TOKEN:
    HEADERS["Authorization"] = f"Bearer {TOKEN}"

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(HERE, "cache")

# Repositories excluded from the commits/LOC pass entirely.
# Empty on purpose: the per-file filter below handles bulk imports
# without hiding a repository's authored code. Add "owner/repo"
# strings here only for a repo that should not count at all.
EXCLUDED_REPOS = set()

# Path segments that mark vendored / generated / build output.
GENERATED_SEGMENTS = {
    "node_modules", "bower_components", "vendor", "third_party",
    "external", "dist", "build", "out", "target", ".next", "coverage",
    "__pycache__", ".venv", "venv", "site-packages", "Pods",
    "DerivedData", ".gradle", "obj", "bin",
}

LOCKFILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock",
    "poetry.lock", "Pipfile.lock", "composer.lock", "Gemfile.lock",
    "go.sum", "flake.lock",
}

# Extensions that are data, not authored code.
DATA_EXTENSIONS = {".csv", ".tsv", ".parquet", ".arrow"}
# Data-ish extensions excluded only when a single commit adds a bulk
# dump of them (small hand-written JSON/XML/SQL still counts).
BULK_DATA_EXTENSIONS = {".json", ".xml", ".sql", ".yaml", ".yml"}
BULK_DATA_THRESHOLD = 1000

GENERATED_SUFFIXES = (
    ".min.js", ".min.css", ".map", ".snap", ".lock",
    ".generated.py", ".generated.ts", ".generated.js",
    "_pb2.py", ".pb.go", ".g.dart",
)


def is_generated_path(path, additions=0):
    """True when a changed file should not count toward lines of code."""
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    if any(p in GENERATED_SEGMENTS for p in parts[:-1]):
        return True
    name = parts[-1] if parts else ""
    if name in LOCKFILES:
        return True
    lower = name.lower()
    if lower.endswith(GENERATED_SUFFIXES):
        return True
    _, ext = os.path.splitext(lower)
    if ext in DATA_EXTENSIONS:
        return True
    if ext in BULK_DATA_EXTENSIONS and additions > BULK_DATA_THRESHOLD:
        return True
    return False


# Total character width (including the leading ". ") that stat lines are
# padded to. Keep in sync with the SVG templates.
STATS_TARGET = 54
LOC_TARGET = 56

PREFIXES = {
    "repo": "Repos: ",
    "star": "Stars: ",
    "commit": "Commits: ",
    "follower": "Followers: ",
    "loc": "Lines of Code: ",
}

session = requests.Session()
session.headers.update(HEADERS)


def get(path, params=None):
    resp = session.get(f"{API}{path}", params=params, timeout=60)
    resp.raise_for_status()
    return resp


def paginate(path, params=None):
    params = dict(params or {})
    params["per_page"] = 100
    items = []
    page = 1
    while True:
        params["page"] = page
        batch = get(path, params).json()
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


def user_info():
    return get(f"/users/{USER}").json()


def repos_stars_contributed():
    """Owned non-fork repo count, stars on them, contributed-to count,
    and every non-fork repo (owned + member) for the commits/LOC pass."""
    owned = [r for r in paginate(f"/users/{USER}/repos", {"type": "owner"}) if not r["fork"]]
    stars = sum(r["stargazers_count"] for r in owned)

    owned_names = {r["full_name"] for r in owned}
    member = [
        r
        for r in paginate(f"/users/{USER}/repos", {"type": "member"})
        if not r["fork"] and r["full_name"] not in owned_names
    ]
    return len(owned), stars, len(member), owned + member


def _cache_path(full_name):
    # "v2" invalidates caches written by the raw-totals version.
    digest = hashlib.sha256(f"{USER}:{full_name}:v2-filtered".encode()).hexdigest()
    return os.path.join(CACHE_DIR, f"{digest}.txt")


def _authored_commits_head(full_name):
    """(authored commit count, newest authored SHA) on the default branch,
    via one per_page=1 request and the Link header."""
    resp = session.get(
        f"{API}/repos/{full_name}/commits",
        params={"author": USER, "per_page": 1},
        timeout=60,
    )
    if resp.status_code == 409:  # empty repository
        return 0, ""
    resp.raise_for_status()
    batch = resp.json()
    if not batch:
        return 0, ""
    link = resp.headers.get("Link", "")
    m = re.search(r'[?&]page=(\d+)>; rel="last"', link)
    count = int(m.group(1)) if m else len(batch)
    return count, batch[0]["sha"]


def _filtered_commit_stats(detail):
    """(additions, deletions, filtered_additions) for one commit detail,
    summing per-file stats and skipping generated/vendored files.

    Falls back to the commit's raw totals when the file list is absent
    (the API caps it at 300 files; a truncated list is detected by
    comparing against the raw totals and reported in the log)."""
    stats = detail.get("stats") or {}
    files = detail.get("files")
    if not files:
        return stats.get("additions", 0), stats.get("deletions", 0), 0
    additions = deletions = filtered = 0
    for f in files:
        f_add = f.get("additions", 0)
        f_del = f.get("deletions", 0)
        if is_generated_path(f.get("filename", ""), f_add):
            filtered += f_add
        else:
            additions += f_add
            deletions += f_del
    raw_add = stats.get("additions", 0)
    accounted = additions + filtered
    if len(files) >= 300 and raw_add > accounted:
        print(
            f"  warning: commit {detail.get('sha', '')[:7]} file list "
            f"truncated ({accounted} of {raw_add} additions listed); "
            f"counting listed files only"
        )
    return additions, deletions, filtered


def loc_for_repo(full_name):
    """(additions, deletions, authored_commits, filtered_additions)
    on the default branch, with generated/vendored files excluded.

    Cached per repo: if the authored-commit count and newest SHA are
    unchanged since the last run, cached sums are reused.
    """
    count, head = _authored_commits_head(full_name)
    if count == 0:
        return 0, 0, 0, 0

    cache_file = _cache_path(full_name)
    if os.path.exists(cache_file):
        with open(cache_file) as f:
            parts = f.read().split()
        if len(parts) == 5 and int(parts[2]) == count and parts[3] == head:
            return int(parts[0]), int(parts[1]), count, int(parts[4])

    commits = paginate(f"/repos/{full_name}/commits", {"author": USER})
    additions = deletions = filtered = 0
    for c in commits:
        detail = get(f"/repos/{full_name}/commits/{c['sha']}").json()
        add, dele, filt = _filtered_commit_stats(detail)
        additions += add
        deletions += dele
        filtered += filt

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_file, "w") as f:
        f.write(f"{additions} {deletions} {count} {head} {filtered}")
    return additions, deletions, count, filtered


def commits_and_loc(repos):
    total_commits = total_add = total_del = total_filtered = 0
    for repo in repos:
        name = repo["full_name"]
        if name in EXCLUDED_REPOS:
            print(f"{name}: excluded via EXCLUDED_REPOS")
            continue
        add, dele, count, filtered = loc_for_repo(name)
        print(
            f"{name}: commits={count} add={add:,} del={dele:,} "
            f"net={add - dele:,} filtered_out={filtered:,}"
        )
        total_add += add
        total_del += dele
        total_filtered += filtered
        total_commits += count
    print(f"total filtered out (generated/vendored): {total_filtered:,}")
    return total_commits, total_add - total_del, total_add, total_del


def _set(root, elem_id, text):
    el = root.find(f".//*[@id='{elem_id}']")
    if el is None:
        raise KeyError(f"SVG element id not found: {elem_id}")
    el.text = text


def _dots(prefix_key, value_str, target):
    n = target - len(". ") - len(PREFIXES[prefix_key]) - 1 - len(value_str)
    return "." * max(n, 1)


def fill_svg(path, stats):
    tree = etree.parse(path)
    root = tree.getroot()

    simple = [
        ("repo", stats["repos"]),
        ("star", stats["stars"]),
        ("commit", stats["commits"]),
        ("follower", stats["followers"]),
    ]
    for key, value in simple:
        value_str = f"{value:,}"
        _set(root, f"{key}_data", value_str)
        if key == "repo":
            # The trailing " {Contributed: N}" counts toward the line width.
            composed = f"{value_str} {{Contributed: {stats['contributed']:,}}}"
            _set(root, "repo_dots", _dots(key, composed, STATS_TARGET))
        else:
            _set(root, f"{key}_dots", _dots(key, value_str, STATS_TARGET))

    _set(root, "contrib_data", f"{stats['contributed']:,}")

    loc_str = f"{stats['loc']:,}"
    add_str = f"{stats['loc_add']:,}"
    del_str = f"{stats['loc_del']:,}"
    composed = f"{loc_str} ( {add_str}++, {del_str}-- )"
    _set(root, "loc_data", loc_str)
    _set(root, "loc_add", add_str)
    _set(root, "loc_del", del_str)
    _set(root, "loc_dots", _dots("loc", composed, LOC_TARGET))

    tree.write(path, xml_declaration=True, encoding="UTF-8")


def main():
    info = user_info()
    repos, stars, contributed, all_repos = repos_stars_contributed()
    commits, loc, loc_add, loc_del = commits_and_loc(all_repos)

    stats = {
        "repos": repos,
        "stars": stars,
        "contributed": contributed,
        "commits": commits,
        "followers": info["followers"],
        "loc": loc,
        "loc_add": loc_add,
        "loc_del": loc_del,
    }
    print("stats:", stats)

    for name in ("dark_mode.svg", "light_mode.svg"):
        fill_svg(os.path.join(HERE, name), stats)


if __name__ == "__main__":
    main()
