#!/usr/bin/env python3
"""Refresh the neofetch-style profile SVGs with live GitHub stats.

Queries the GitHub GraphQL API for followers, repos, stars, commits and
lines of code, then rewrites the dynamic <tspan> nodes (by id) in
dark_mode.svg / light_mode.svg, recomputing the dot leaders so values
stay right-aligned.

Environment:
  ACCESS_TOKEN  GitHub token (falls back to GITHUB_TOKEN)
  USER_NAME     GitHub login to profile (default: X1a0hu)
"""

import hashlib
import os
from datetime import datetime, timezone

import requests
from lxml import etree

API = "https://api.github.com/graphql"
TOKEN = os.environ.get("ACCESS_TOKEN") or os.environ.get("GITHUB_TOKEN")
USER = os.environ.get("USER_NAME", "X1a0hu")
HEADERS = {"Authorization": f"Bearer {TOKEN}"}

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


def gql(query, variables=None):
    resp = requests.post(
        API,
        json={"query": query, "variables": variables or {}},
        headers=HEADERS,
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    if "errors" in data:
        raise RuntimeError(f"GraphQL errors: {data['errors']}")
    return data["data"]


def user_info():
    data = gql(
        """query($login: String!) {
          user(login: $login) {
            id
            createdAt
            followers { totalCount }
          }
        }""",
        {"login": USER},
    )
    return data["user"]


def _repo_page(affiliations, cursor):
    return gql(
        """query($login: String!, $aff: [RepositoryAffiliation!]!, $cursor: String) {
          user(login: $login) {
            repositories(ownerAffiliations: $aff, isFork: false, first: 100, after: $cursor) {
              totalCount
              nodes {
                nameWithOwner
                stargazers { totalCount }
                defaultBranchRef { name }
              }
              pageInfo { hasNextPage endCursor }
            }
          }
        }""",
        {"login": USER, "aff": affiliations, "cursor": cursor},
    )["user"]["repositories"]


def repos_stars_contributed():
    """Owned repo count, total stars on owned repos, contributed-to count,
    and the full non-fork repo list (all affiliations) for the LOC pass."""
    owned_total = 0
    stars = 0
    cursor = None
    while True:
        page = _repo_page(["OWNER"], cursor)
        owned_total = page["totalCount"]
        stars += sum(n["stargazers"]["totalCount"] for n in page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    all_repos = []
    all_total = 0
    cursor = None
    while True:
        page = _repo_page(["OWNER", "COLLABORATOR", "ORGANIZATION_MEMBER"], cursor)
        all_total = page["totalCount"]
        all_repos.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    contributed = max(all_total - owned_total, 0)
    return owned_total, stars, contributed, all_repos


def commit_count(created_at):
    """Sum commit contributions year by year (contributionsCollection is
    queried per calendar-year window)."""
    start = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    total = 0
    for year in range(start.year, now.year + 1):
        frm = max(datetime(year, 1, 1, tzinfo=timezone.utc), start)
        to = min(datetime(year + 1, 1, 1, tzinfo=timezone.utc), now)
        data = gql(
            """query($login: String!, $from: DateTime!, $to: DateTime!) {
              user(login: $login) {
                contributionsCollection(from: $from, to: $to) {
                  commitContributionsByRepository(maxRepositories: 100) {
                    contributions { totalCount }
                  }
                }
              }
            }""",
            {"login": USER, "from": frm.isoformat(), "to": to.isoformat()},
        )
        total += sum(
            r["contributions"]["totalCount"]
            for r in data["user"]["contributionsCollection"]["commitContributionsByRepository"]
        )
    return total


def _cache_path(name_with_owner):
    digest = hashlib.sha256(f"{USER}:{name_with_owner}".encode()).hexdigest()
    return os.path.join(CACHE_DIR, f"{digest}.txt")


def _history_page(owner, name, user_id, cursor):
    return gql(
        """query($owner: String!, $name: String!, $id: ID!, $cursor: String) {
          repository(owner: $owner, name: $name) {
            defaultBranchRef {
              target {
                ... on Commit {
                  history(first: 100, after: $cursor, author: {id: $id}) {
                    totalCount
                    edges { node { additions deletions } }
                    pageInfo { hasNextPage endCursor }
                  }
                }
              }
            }
          }
        }""",
        {"owner": owner, "name": name, "id": user_id, "cursor": cursor},
    )["repository"]["defaultBranchRef"]["target"]["history"]


def loc_for_repo(name_with_owner, user_id):
    """(additions, deletions) authored by the user on the default branch.

    Cached per repo: if the authored-commit totalCount is unchanged since
    the last run, the cached sums are reused instead of re-walking history.
    """
    owner, name = name_with_owner.split("/", 1)
    cache_file = _cache_path(name_with_owner)

    first = _history_page(owner, name, user_id, None)
    my_commits = first["totalCount"]

    if os.path.exists(cache_file):
        with open(cache_file) as f:
            parts = f.read().split()
        if len(parts) == 3 and int(parts[2]) == my_commits:
            return int(parts[0]), int(parts[1])

    additions = deletions = 0
    page = first
    while True:
        for edge in page["edges"]:
            additions += edge["node"]["additions"]
            deletions += edge["node"]["deletions"]
        if not page["pageInfo"]["hasNextPage"]:
            break
        page = _history_page(owner, name, user_id, page["pageInfo"]["endCursor"])

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_file, "w") as f:
        f.write(f"{additions} {deletions} {my_commits}")
    return additions, deletions


def lines_of_code(repos, user_id):
    total_add = total_del = 0
    for repo in repos:
        if not repo["defaultBranchRef"]:
            continue
        add, dele = loc_for_repo(repo["nameWithOwner"], user_id)
        total_add += add
        total_del += dele
    return total_add - total_del, total_add, total_del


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
    if not TOKEN:
        raise SystemExit("ACCESS_TOKEN / GITHUB_TOKEN is not set")

    info = user_info()
    repos, stars, contributed, all_repos = repos_stars_contributed()
    commits = commit_count(info["createdAt"])
    loc, loc_add, loc_del = lines_of_code(all_repos, info["id"])

    stats = {
        "repos": repos,
        "stars": stars,
        "contributed": contributed,
        "commits": commits,
        "followers": info["followers"]["totalCount"],
        "loc": loc,
        "loc_add": loc_add,
        "loc_del": loc_del,
    }
    print("stats:", stats)

    for name in ("dark_mode.svg", "light_mode.svg"):
        fill_svg(os.path.join(HERE, name), stats)


if __name__ == "__main__":
    main()
