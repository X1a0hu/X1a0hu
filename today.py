#!/usr/bin/env python3
"""Refresh the neofetch-style profile SVGs with live GitHub stats.

Uses the REST API (the Actions GITHUB_TOKEN cannot read several GraphQL
fields such as stargazers, so GraphQL is avoided entirely). Queries
public followers, repos, stars, authored commits and lines of code, then
rewrites the dynamic <tspan> nodes (by id) in dark_mode.svg /
light_mode.svg, recomputing the dot leaders so values stay right-aligned.

Lines of code are counted per file on non-merge commits, excluding
generated / vendored / bulk-data files (node_modules, dist, lockfiles,
minified bundles, source maps, large data additions or deletions, ...).
Counting raw commit totals made one bulk-imported repository dominate the
card (2.48M of 2.56M lines from 12 commits), which reads as inflated.
Commit file lists are paginated up to GitHub's 3,000-file API cap; any
commit that still hits the cap is logged and recorded in the cache so
subsequent runs still report it. Each run prints a per-repo breakdown
(kept vs filtered) and automatically prunes stale cache files.
Repositories can also be excluded wholesale via EXCLUDED_REPOS below;
that list is intentionally empty.

Environment:
  ACCESS_TOKEN  GitHub token (falls back to GITHUB_TOKEN; optional for
                local runs against public data, at a lower rate limit)
  USER_NAME     GitHub login to profile (default: X1a0hu)
"""

import hashlib
import os
import re
import time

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
CACHE_VERSION = "v3-filtered"
CACHE_FILE_RE = re.compile(r"^[0-9a-f]{64}\.txt$")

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
    "DerivedData", ".gradle", "obj", "bin", "profile-3d-contrib",
}

LOCKFILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock",
    "poetry.lock", "Pipfile.lock", "composer.lock", "Gemfile.lock",
    "go.sum", "flake.lock",
}

# Extensions that are data, not authored code.
DATA_EXTENSIONS = {".csv", ".tsv", ".parquet", ".arrow"}
# Data-ish extensions excluded only when a single commit adds or deletes
# a bulk dump of them (small hand-written JSON/XML/SQL still counts).
BULK_DATA_EXTENSIONS = {".json", ".xml", ".sql", ".yaml", ".yml"}
BULK_DATA_THRESHOLD = 1000

GENERATED_SUFFIXES = (
    ".min.js", ".min.css", ".map", ".snap", ".lock",
    ".generated.py", ".generated.ts", ".generated.js",
    "_pb2.py", ".pb.go", ".g.dart",
)

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRIES = 4
MAX_RETRY_WAIT = 60

COMMIT_FILES_PER_PAGE = 300
COMMIT_FILES_MAX_PAGES = 10  # GitHub REST API caps commit files at 3,000


def is_generated_path(path, additions=0, deletions=0):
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
    if ext in BULK_DATA_EXTENSIONS and max(additions, deletions) > BULK_DATA_THRESHOLD:
        return True
    return False


# Total character width (including the leading ". ") that stat lines are
# padded to. Matches the 56-char "- GitHub Stats ---" header in the SVGs.
STATS_TARGET = 56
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


def _retry_delay(resp, attempt):
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return max(1.0, min(float(retry_after), MAX_RETRY_WAIT))
        except ValueError:
            pass
    return min(2 ** attempt, MAX_RETRY_WAIT)


def get(path, params=None, allow_statuses=()):
    url = f"{API}{path}"
    last_exc = None
    for attempt in range(MAX_RETRIES):
        try:
            resp = session.get(url, params=params, timeout=60)
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == MAX_RETRIES - 1:
                raise
            time.sleep(min(2 ** attempt, MAX_RETRY_WAIT))
            continue

        if resp.status_code in allow_statuses:
            return resp

        if (
            resp.status_code in (403, 429)
            and resp.headers.get("X-RateLimit-Remaining") == "0"
        ):
            reset = resp.headers.get("X-RateLimit-Reset")
            wait = None
            reset_str = "unknown"
            if reset and reset.isdigit():
                reset_ts = int(reset)
                wait = max(0, reset_ts - int(time.time())) + 1
                reset_str = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(reset_ts))
            if wait is not None and wait <= MAX_RETRY_WAIT and attempt < MAX_RETRIES - 1:
                time.sleep(wait)
                continue
            raise RuntimeError(
                f"GitHub API rate limit exceeded (resets at {reset_str}). "
                "Set ACCESS_TOKEN or GITHUB_TOKEN for a higher limit."
            )

        is_secondary_limit = resp.status_code == 403 and (
            "Retry-After" in resp.headers
            or "secondary rate limit" in resp.text.lower()
        )
        if (
            resp.status_code in RETRY_STATUSES or is_secondary_limit
        ) and attempt < MAX_RETRIES - 1:
            time.sleep(_retry_delay(resp, attempt))
            continue

        resp.raise_for_status()
        return resp

    if last_exc:
        raise last_exc
    raise RuntimeError(f"Failed to fetch {url} after {MAX_RETRIES} attempts")


def paginate(path, params=None):
    params = dict(params or {})
    params["per_page"] = 100
    items = []
    page = 1
    while True:
        params["page"] = page
        resp = get(path, params)
        batch = resp.json()
        items.extend(batch)
        if not batch:
            return items
        if "Link" in resp.headers:
            if "next" not in resp.links:
                return items
        elif len(batch) < 100:
            return items
        page += 1


def user_info():
    return get(f"/users/{USER}").json()


def repos_stars_contributed():
    """Owned non-fork public repo count, stars on them, collaborator/member
    non-fork repo count, and all of those repos for the commits/LOC pass."""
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
    # Bump CACHE_VERSION whenever filtering or aggregation semantics change.
    digest = hashlib.sha256(f"{USER}:{full_name}:{CACHE_VERSION}".encode()).hexdigest()
    return os.path.join(CACHE_DIR, f"{digest}.txt")


def prune_cache(active_paths):
    """Remove stale or orphaned SHA-256 cache files while leaving other files intact."""
    if not os.path.isdir(CACHE_DIR):
        return 0
    active_names = {os.path.basename(p) for p in active_paths}
    removed = 0
    for entry in sorted(os.listdir(CACHE_DIR)):
        if CACHE_FILE_RE.match(entry) and entry not in active_names:
            os.remove(os.path.join(CACHE_DIR, entry))
            removed += 1
    return removed


def _authored_commits_head(full_name):
    """(authored commit count, newest authored SHA) on the default branch,
    via one per_page=1 request and the Link header."""
    resp = get(
        f"/repos/{full_name}/commits",
        params={"author": USER, "per_page": 1},
        allow_statuses=(409,),
    )
    if resp.status_code == 409:  # empty repository
        return 0, ""
    batch = resp.json()
    if not batch:
        return 0, ""
    link = resp.headers.get("Link", "")
    m = re.search(r'[?&]page=(\d+)>; rel="last"', link)
    count = int(m.group(1)) if m else len(batch)
    return count, batch[0]["sha"]


def _fetch_commit_detail(full_name, sha):
    """Fetch commit stats and paginated file entries (up to GitHub's 3,000-file cap)."""
    page = 1
    resp = get(
        f"/repos/{full_name}/commits/{sha}",
        params={"per_page": COMMIT_FILES_PER_PAGE, "page": page},
    )
    detail = resp.json()
    files = detail.get("files")
    if files is None:
        return detail
    all_files = list(files)
    while "next" in resp.links and page < COMMIT_FILES_MAX_PAGES:
        page += 1
        resp = get(
            f"/repos/{full_name}/commits/{sha}",
            params={"per_page": COMMIT_FILES_PER_PAGE, "page": page},
        )
        batch = resp.json().get("files") or []
        if not batch:
            break
        all_files.extend(batch)
    detail["files"] = all_files
    return detail


def _filtered_commit_stats(detail):
    """(additions, deletions, filtered_lines, truncated) for one commit detail,
    summing per-file stats and skipping generated/vendored/bulk-data files.

    Distinguishes a missing file list (files is None) from an empty commit
    (files == []). When the API caps the file list (3,000 files max),
    truncated=True is returned so callers can log and persist the warning.
    """
    stats = detail.get("stats") or {}
    raw_add = stats.get("additions", 0)
    raw_del = stats.get("deletions", 0)
    files = detail.get("files")
    if files is None:
        if raw_add or raw_del:
            print(
                f"  warning: commit {detail.get('sha', '')[:7]} omitted file list "
                f"({raw_add:,} additions, {raw_del:,} deletions); skipping unverified totals"
            )
        return 0, 0, raw_add + raw_del, bool(raw_add or raw_del)
    if not files:
        return 0, 0, 0, False

    additions = deletions = filtered_add = filtered_del = 0
    for f in files:
        f_add = f.get("additions", 0)
        f_del = f.get("deletions", 0)
        if is_generated_path(f.get("filename", ""), f_add, f_del):
            filtered_add += f_add
            filtered_del += f_del
        else:
            additions += f_add
            deletions += f_del

    accounted_add = additions + filtered_add
    accounted_del = deletions + filtered_del
    truncated = len(files) >= COMMIT_FILES_PER_PAGE and (
        raw_add > accounted_add or raw_del > accounted_del
    )
    if truncated:
        print(
            f"  warning: commit {detail.get('sha', '')[:7]} file list "
            f"truncated ({len(files):,} files, {accounted_add:,}/{raw_add:,} additions, "
            f"{accounted_del:,}/{raw_del:,} deletions listed); "
            f"counting listed files only"
        )
    return additions, deletions, filtered_add + filtered_del, truncated


def loc_for_repo(full_name):
    """(additions, deletions, authored_commits, filtered_lines, truncated_commits, cache_file)
    on the default branch, with generated/vendored files and merge diffs excluded.

    Cached per repo: if the authored-commit count and newest SHA are
    unchanged since the last run, cached sums are reused.
    """
    count, head = _authored_commits_head(full_name)
    if count == 0:
        return 0, 0, 0, 0, 0, None

    cache_file = _cache_path(full_name)
    if os.path.exists(cache_file):
        with open(cache_file) as f:
            parts = f.read().split()
        if len(parts) == 6 and int(parts[2]) == count and parts[3] == head:
            return int(parts[0]), int(parts[1]), count, int(parts[4]), int(parts[5]), cache_file

    commits = paginate(f"/repos/{full_name}/commits", {"author": USER})
    additions = deletions = filtered = truncated_commits = 0
    for c in commits:
        # Skip merge commits so merged branch diffs are not double-counted
        # or attributed across authors.
        if len(c.get("parents") or []) > 1:
            continue
        detail = _fetch_commit_detail(full_name, c["sha"])
        add, dele, filt, truncated = _filtered_commit_stats(detail)
        additions += add
        deletions += dele
        filtered += filt
        if truncated:
            truncated_commits += 1

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_file, "w") as f:
        f.write(f"{additions} {deletions} {count} {head} {filtered} {truncated_commits}\n")
    return additions, deletions, count, filtered, truncated_commits, cache_file


def commits_and_loc(repos):
    total_commits = total_add = total_del = total_filtered = 0
    active_caches = set()
    for repo in repos:
        name = repo["full_name"]
        if name in EXCLUDED_REPOS:
            print(f"{name}: excluded via EXCLUDED_REPOS")
            continue
        add, dele, count, filtered, truncated_commits, cache_file = loc_for_repo(name)
        if cache_file:
            active_caches.add(cache_file)
        note = f" truncated_commits={truncated_commits}" if truncated_commits else ""
        print(
            f"{name}: commits={count} add={add:,} del={dele:,} "
            f"net={add - dele:,} filtered_out={filtered:,}{note}"
        )
        total_add += add
        total_del += dele
        total_filtered += filtered
        total_commits += count
    pruned = prune_cache(active_caches)
    if pruned:
        print(f"pruned {pruned} stale cache file(s)")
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
