#!/usr/bin/env python3
"""Refresh the neofetch-style profile SVGs with live GitHub stats.

Uses the REST API (the Actions GITHUB_TOKEN cannot read several GraphQL
fields such as stargazers, so GraphQL is avoided entirely). Queries
followers, repos, stars, authored commits and lines of code, then
rewrites the dynamic <tspan> nodes (by id) in dark_mode.svg /
light_mode.svg, recomputing the dot leaders so values stay right-aligned.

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
    digest = hashlib.sha256(f"{USER}:{full_name}".encode()).hexdigest()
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


def loc_for_repo(full_name):
    """(additions, deletions, authored_commits) on the default branch.

    Cached per repo: if the authored-commit count and newest SHA are
    unchanged since the last run, cached sums are reused.
    """
    count, head = _authored_commits_head(full_name)
    if count == 0:
        return 0, 0, 0

    cache_file = _cache_path(full_name)
    if os.path.exists(cache_file):
        with open(cache_file) as f:
            parts = f.read().split()
        if len(parts) == 4 and int(parts[2]) == count and parts[3] == head:
            return int(parts[0]), int(parts[1]), count

    commits = paginate(f"/repos/{full_name}/commits", {"author": USER})
    additions = deletions = 0
    for c in commits:
        detail = get(f"/repos/{full_name}/commits/{c['sha']}").json()
        stats = detail.get("stats") or {}
        additions += stats.get("additions", 0)
        deletions += stats.get("deletions", 0)

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_file, "w") as f:
        f.write(f"{additions} {deletions} {count} {head}")
    return additions, deletions, count


def commits_and_loc(repos):
    total_commits = total_add = total_del = 0
    for repo in repos:
        add, dele, count = loc_for_repo(repo["full_name"])
        total_add += add
        total_del += dele
        total_commits += count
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
