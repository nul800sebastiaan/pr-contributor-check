#!/usr/bin/env python3
"""
PR Contributor Quality Checker

Checks if a PR contributor shows signs of being a crypto mining bot
(e.g., gittensor) by analyzing their GitHub activity and cross-referencing
with the gittensor miner registry.

Usage:
    python3 check-contributor.py --repo owner/repo <pr-number> [...]
    python3 check-contributor.py --repo owner/repo --open
    python3 check-contributor.py --user <username> [...]

Requires: gh CLI (authenticated), python3 3.8+
"""

import argparse
import json
import shutil
import subprocess
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Optional

GITTENSOR_API = "https://api.gittensor.io"

# Cache for pre-fetched data
_gh_cache: dict = {}
_gittensor_miners: Optional[dict] = None

# API call counters (only counts actual requests, not cache hits)
_api_calls = {"graphql": 0}

# Cache for user-level analysis results (username -> list[Signal])
_analyzed_users: dict = {}


# ── GitHub GraphQL helpers ────────────────────────────────────────

USER_QUERY = """
query($login: String!) {
  user(login: $login) {
    databaseId
    login
    followers { totalCount }
    following { totalCount }
    starredRepositories { totalCount }
    bio
    company
    createdAt
    repositories(first: 100, ownerAffiliations: OWNER, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { isFork createdAt }
    }
    pullRequests(first: 100, orderBy: {field: CREATED_AT, direction: DESC}) {
      totalCount
      nodes {
        createdAt
        state
        repository { nameWithOwner }
      }
    }
    mergedPrs: pullRequests(states: MERGED, first: 1) { totalCount }
    closedUnmergedPrs: pullRequests(states: CLOSED, first: 1) { totalCount }
  }
}
"""

PR_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $prSearch: String!, $issueSearch: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      author {
        login
        ... on User { databaseId }
      }
      commits(first: 100) {
        totalCount
        nodes {
          commit {
            author { name email }
            message
          }
        }
      }
    }
  }
  priorPrs: search(query: $prSearch, type: ISSUE, first: 10) {
    issueCount
    nodes {
      ... on PullRequest { number }
    }
  }
  issueEngagement: search(query: $issueSearch, type: ISSUE, first: 1) {
    issueCount
  }
}
"""

PR_AUTHOR_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      author {
        login
        ... on User { databaseId }
      }
    }
  }
}
"""


def gh_graphql(query: str, variables: dict | None = None) -> dict | None:
    """Call GitHub GraphQL API via gh CLI. Returns the 'data' portion of the response."""
    payload = {"query": query}
    if variables:
        payload["variables"] = variables
    _api_calls["graphql"] += 1
    try:
        result = subprocess.run(
            ["gh", "api", "graphql", "--input", "-"],
            input=json.dumps(payload),
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            print(f"  GraphQL error: {result.stderr.strip()}", file=sys.stderr)
            return None
        data = json.loads(result.stdout)
        if "errors" in data:
            errors = "; ".join(e.get("message", "?") for e in data["errors"])
            print(f"  GraphQL errors: {errors}", file=sys.stderr)
            if "data" not in data:
                return None
        return data.get("data")
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        return None


def fetch_user_data(login: str) -> dict | None:
    """Fetch all user data in a single GraphQL call. Returns normalized dict."""
    cache_key = f"user_data:{login}"
    if cache_key in _gh_cache:
        return _gh_cache[cache_key]

    data = gh_graphql(USER_QUERY, {"login": login})
    if not data or not data.get("user"):
        return None

    u = data["user"]
    result = {
        "login": u["login"],
        "database_id": str(u["databaseId"]),
        "followers": u["followers"]["totalCount"],
        "following": u["following"]["totalCount"],
        "stars": u["starredRepositories"]["totalCount"],
        "bio": u.get("bio"),
        "company": u.get("company"),
        "created_at": u["createdAt"],
        "repos": [
            {"is_fork": r["isFork"], "created_at": r["createdAt"]}
            for r in (u.get("repositories", {}).get("nodes") or [])
        ],
        "prs": [
            {
                "created_at": pr["createdAt"],
                "state": pr["state"],  # OPEN, CLOSED, or MERGED
                "repo": (pr.get("repository") or {}).get("nameWithOwner", ""),
            }
            for pr in (u.get("pullRequests", {}).get("nodes") or [])
        ],
        "total_prs": u.get("pullRequests", {}).get("totalCount", 0),
        "merged_count": u.get("mergedPrs", {}).get("totalCount", 0),
        "closed_unmerged_count": u.get("closedUnmergedPrs", {}).get("totalCount", 0),
    }
    _gh_cache[cache_key] = result
    return result


def fetch_pr_data(owner: str, name: str, number: int, author_login: str | None = None) -> dict | None:
    """Fetch PR data + prior engagement in a single GraphQL call."""
    cache_key = f"pr_data:{owner}/{name}#{number}"
    if cache_key in _gh_cache:
        return _gh_cache[cache_key]

    # If we don't know the author, fetch it first (needed for search queries)
    if not author_login:
        data = gh_graphql(PR_AUTHOR_QUERY, {"owner": owner, "name": name, "number": number})
        if not data:
            return None
        pr = (data.get("repository") or {}).get("pullRequest")
        if not pr or not pr.get("author"):
            return None
        author_login = pr["author"]["login"]

    repo_full = f"{owner}/{name}"
    data = gh_graphql(PR_QUERY, {
        "owner": owner,
        "name": name,
        "number": number,
        "prSearch": f"author:{author_login} type:pr repo:{repo_full}",
        "issueSearch": f"commenter:{author_login} repo:{repo_full} type:issue",
    })
    if not data:
        return None

    pr = (data.get("repository") or {}).get("pullRequest")
    if not pr:
        return None

    author = pr.get("author") or {}
    commits_data = pr.get("commits") or {}
    prior_prs = data.get("priorPrs") or {}
    issue_engagement = data.get("issueEngagement") or {}

    prior_pr_numbers = [
        n.get("number") for n in (prior_prs.get("nodes") or [])
        if n.get("number") and n["number"] != number
    ]

    result = {
        "author_login": author.get("login", author_login),
        "author_id": str(author.get("databaseId", "")),
        "commits": [
            {
                "author_name": (node.get("commit") or {}).get("author", {}).get("name", ""),
                "author_email": (node.get("commit") or {}).get("author", {}).get("email", ""),
                "message": (node.get("commit") or {}).get("message", ""),
            }
            for node in (commits_data.get("nodes") or [])
        ],
        "commit_count": commits_data.get("totalCount", 0),
        "prior_pr_count": len(prior_pr_numbers),
        "prior_pr_numbers": prior_pr_numbers,
        "issue_comment_count": issue_engagement.get("issueCount", 0),
    }
    _gh_cache[cache_key] = result
    return result


def get_rate_limits() -> dict:
    """Fetch current GitHub API rate limit status."""
    try:
        result = subprocess.run(
            ["gh", "api", "rate_limit"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return {}
        return json.loads(result.stdout).get("resources", {})
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        return {}


def format_rate_limits() -> str:
    """Format rate limit status for display."""
    limits = get_rate_limits()
    if not limits:
        return f"  {DIM}Could not fetch rate limits{RESET}"

    lines = [
        "",
        f"{BOLD}{'─' * 70}",
        f"  GITHUB API USAGE",
        f"{'─' * 70}{RESET}",
    ]

    for key, label in [("graphql", "GraphQL API")]:
        info = limits.get(key, {})
        remaining = info.get("remaining", "?")
        limit = info.get("limit", "?")
        reset_ts = info.get("reset", 0)

        made = _api_calls.get(key, 0)

        if isinstance(remaining, int) and isinstance(limit, int):
            used_pct = (limit - remaining) / limit * 100
            reset_dt = datetime.fromtimestamp(reset_ts, tz=timezone.utc)
            reset_in = reset_dt - datetime.now(timezone.utc)
            reset_min = max(0, int(reset_in.total_seconds() / 60))
            reset_sec = max(0, int(reset_in.total_seconds() % 60))

            # Color based on remaining percentage
            if remaining / limit < 0.1:
                color = "\033[91m"  # red
            elif remaining / limit < 0.3:
                color = "\033[93m"  # yellow
            else:
                color = "\033[92m"  # green

            bar_width = 20
            used_filled = int(used_pct / 100 * bar_width)
            bar = "█" * used_filled + "░" * (bar_width - used_filled)

            lines.append(
                f"  {label:<12} {color}{bar} {remaining}/{limit} remaining{RESET} "
                f"{DIM}(used {made} this run, resets in {reset_min}m{reset_sec:02d}s){RESET}"
            )
        else:
            lines.append(f"  {label:<12} {DIM}unknown{RESET}")

    return "\n".join(lines)


def snapshot_rate_limits() -> dict:
    """Capture a snapshot of remaining counts and call counters."""
    limits = get_rate_limits()
    return {
        "graphql_remaining": limits.get("graphql", {}).get("remaining"),
        "graphql_reset": limits.get("graphql", {}).get("reset", 0),
        "graphql_limit": limits.get("graphql", {}).get("limit"),
        "graphql_calls": _api_calls.get("graphql", 0),
    }


def format_rate_cost(before: dict, after: dict) -> str:
    """Format a single-line rate limit cost summary: before -> after, cost, reset."""
    parts = []
    for key, label in [("graphql", "GraphQL")]:
        rem_before = before.get(f"{key}_remaining")
        rem_after = after.get(f"{key}_remaining")
        limit = after.get(f"{key}_limit")
        calls_before = before.get(f"{key}_calls", 0)
        calls_after = after.get(f"{key}_calls", 0)
        cost = calls_after - calls_before
        reset_ts = after.get(f"{key}_reset", 0)

        if cost == 0:
            continue

        if isinstance(rem_after, int) and isinstance(limit, int) and limit > 0:
            if rem_after / limit < 0.1:
                color = "\033[91m"
            elif rem_after / limit < 0.3:
                color = "\033[93m"
            else:
                color = "\033[92m"

            reset_dt = datetime.fromtimestamp(reset_ts, tz=timezone.utc)
            reset_in = reset_dt - datetime.now(timezone.utc)
            reset_min = max(0, int(reset_in.total_seconds() / 60))
            reset_sec = max(0, int(reset_in.total_seconds() % 60))

            parts.append(
                f"{label}: {rem_before}\u2192{color}{rem_after}{RESET} "
                f"(-{cost}, resets {reset_min}m{reset_sec:02d}s)"
            )

    if not parts:
        return f"  {DIM}No API calls made{RESET}"
    return f"  {DIM}{' \u2502 '.join(parts)}{RESET}"


# ── Gittensor API helpers ──────────────────────────────────────────


def fetch_gittensor_miners() -> dict:
    """Fetch all gittensor miners, returns dict keyed by github_id (str)."""
    global _gittensor_miners
    if _gittensor_miners is not None:
        return _gittensor_miners

    try:
        req = urllib.request.Request(
            f"{GITTENSOR_API}/miners",
            headers={"User-Agent": "PRContributorChecker/1.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            miners = json.loads(resp.read())
            _gittensor_miners = {str(m["githubId"]): m for m in miners}
            return _gittensor_miners
    except (urllib.error.URLError, json.JSONDecodeError, KeyError):
        _gittensor_miners = {}
        return _gittensor_miners


def fetch_gittensor_miner_prs(github_id: str) -> list:
    """Fetch PRs for a specific gittensor miner."""
    try:
        req = urllib.request.Request(
            f"{GITTENSOR_API}/miners/{github_id}/prs",
            headers={"User-Agent": "PRContributorChecker/1.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read()
            if not body:
                return []
            return json.loads(body)
    except (urllib.error.URLError, json.JSONDecodeError):
        return []


# ── Data structures ────────────────────────────────────────────────


@dataclass
class Signal:
    name: str
    score: int  # 0-100 contribution to suspicion
    detail: str
    severity: str  # "critical", "high", "medium", "low"


@dataclass
class ContributorReport:
    pr_number: int
    username: str
    github_id: str
    repo: str
    signals: list[Signal] = field(default_factory=list)

    @property
    def total_score(self) -> int:
        return min(100, sum(s.score for s in self.signals))

    @property
    def risk_level(self) -> str:
        score = self.total_score
        if score >= 70:
            return "HIGH"
        elif score >= 40:
            return "MEDIUM"
        elif score >= 20:
            return "LOW"
        return "MINIMAL"


# ── Analysis functions ─────────────────────────────────────────────


def check_gittensor_registered(github_id: str, username: str) -> Optional[Signal]:
    """Check if user is a registered gittensor miner."""
    miners = fetch_gittensor_miners()
    miner = miners.get(str(github_id))
    if miner:
        tier = miner.get("currentTier") or "unranked"
        total_prs = miner.get("totalPrs", 0)
        merged = miner.get("totalMergedPrs", 0)
        credibility = float(miner.get("credibility", 0))
        return Signal(
            "Registered gittensor miner",
            40,
            f"Tier: {tier}, PRs: {total_prs} (merged: {merged}), "
            f"credibility: {credibility:.0%}",
            "critical",
        )
    return None


def check_gittensor_pr_targets(github_id: str, username: str) -> Optional[Signal]:
    """Check if the miner has PRs across many gittensor-tracked repos."""
    prs = fetch_gittensor_miner_prs(str(github_id))
    if not prs:
        return None
    repos = set(pr.get("repository", "") for pr in prs)
    if len(repos) >= 3:
        repo_list = ", ".join(sorted(repos)[:8])
        return Signal(
            "Gittensor PR spray across repos",
            15,
            f"{len(prs)} tracked PRs across {len(repos)} repos: {repo_list}",
            "high",
        )
    return None


def check_profile_emptiness(user_data: dict) -> Optional[Signal]:
    """Check for empty/minimal profile (zero social engagement)."""
    followers = user_data["followers"]
    following = user_data["following"]
    star_count = user_data["stars"]

    empty_fields = 0
    if followers == 0:
        empty_fields += 1
    if following == 0:
        empty_fields += 1
    if star_count == 0:
        empty_fields += 1
    if not user_data.get("bio"):
        empty_fields += 1
    if not user_data.get("company"):
        empty_fields += 1

    if empty_fields >= 4:
        return Signal(
            "Nearly empty GitHub profile",
            10,
            f"Followers: {followers}, following: {following}, "
            f"stars: {star_count}, bio: {'yes' if user_data.get('bio') else 'no'}, "
            f"company: {'yes' if user_data.get('company') else 'no'}",
            "medium",
        )
    return None


def check_account_age(user_data: dict) -> Optional[Signal]:
    """Check account age vs activity pattern."""
    created = datetime.fromisoformat(user_data["created_at"].replace("Z", "+00:00"))
    age_days = (datetime.now(timezone.utc) - created).days

    if age_days < 90:
        return Signal(
            "Very new account",
            10,
            f"Account created {age_days} days ago ({created.strftime('%Y-%m-%d')})",
            "medium",
        )
    return None


def check_fork_ratio(user_data: dict) -> Optional[Signal]:
    """Check ratio of forked repos to original repos."""
    repos = user_data["repos"]
    if not repos:
        return None

    forks = [r for r in repos if r["is_fork"]]
    originals = [r for r in repos if not r["is_fork"]]

    fork_ratio = len(forks) / len(repos)

    if fork_ratio >= 0.8 and len(originals) <= 1:
        return Signal(
            "Almost all repos are forks",
            10,
            f"{len(forks)} forks vs {len(originals)} original "
            f"out of {len(repos)} total repos ({fork_ratio:.0%} forks)",
            "medium",
        )
    return None


def check_fork_creation_clustering(user_data: dict) -> Optional[Signal]:
    """Check if forks were all created in a tight time window."""
    repos = user_data["repos"]
    if not repos:
        return None

    forks = [r for r in repos if r["is_fork"]]
    if len(forks) < 3:
        return None

    dates = sorted(
        datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
        for r in forks
    )
    span_days = (dates[-1] - dates[0]).days

    if span_days <= 7 and len(forks) >= 3:
        return Signal(
            "Fork creation clustering",
            10,
            f"{len(forks)} forks all created within {span_days} day(s) "
            f"({dates[0].strftime('%Y-%m-%d')} to {dates[-1].strftime('%Y-%m-%d')})",
            "high",
        )
    return None


def check_cross_tech_spray(user_data: dict) -> Optional[Signal]:
    """Check if user has PRs across many unrelated repositories."""
    prs = user_data["prs"]
    if not prs:
        return None

    # Extract unique repos
    repos = set(pr["repo"] for pr in prs if pr["repo"])

    # Check date clustering
    dates = []
    for pr in prs:
        if pr.get("created_at"):
            dates.append(
                datetime.fromisoformat(
                    pr["created_at"].replace("Z", "+00:00")
                )
            )

    if not dates:
        return None

    dates.sort()
    span_days = (dates[-1] - dates[0]).days + 1

    # Many different repos in a short time is suspicious
    if len(repos) >= 4 and span_days <= 30:
        repo_list = ", ".join(sorted(repos)[:10])
        return Signal(
            "PR spray across many repos",
            15,
            f"{len(prs)} PRs across {len(repos)} repos in {span_days} days: "
            f"{repo_list}",
            "high",
        )
    elif len(repos) >= 3 and span_days <= 14:
        repo_list = ", ".join(sorted(repos)[:10])
        return Signal(
            "PR spray across repos",
            10,
            f"{len(prs)} PRs across {len(repos)} repos in {span_days} days: "
            f"{repo_list}",
            "medium",
        )
    return None


def check_commit_metadata(pr_data: dict) -> Optional[Signal]:
    """Check commit author names/emails for suspicious patterns."""
    commits = pr_data["commits"]
    if not commits:
        return None

    suspicious_authors = []
    fix_on_fix_count = 0
    prev_was_fix = False

    for commit in commits:
        name = commit["author_name"]
        email = commit["author_email"]
        message = commit["message"]

        # Check for gittensor-specific indicators
        lower_name = name.lower()
        lower_email = email.lower()
        if "gittensor" in lower_name or "gittensor" in lower_email:
            suspicious_authors.append(f"'{name}' <{email}> (explicit gittensor)")
        elif name == "root" or lower_name in ("user", "ubuntu", "admin"):
            suspicious_authors.append(f"'{name}' <{email}> (generic/system user)")
        elif email.endswith("@example.com") or email.endswith("@localhost"):
            suspicious_authors.append(f"'{name}' <{email}> (placeholder email)")

        # Check fix-on-fix pattern (iterative compilation fixes)
        msg_lower = message.lower()
        is_fix = msg_lower.startswith("fix") or "fix:" in msg_lower
        if is_fix and prev_was_fix:
            fix_on_fix_count += 1
        prev_was_fix = is_fix

    if suspicious_authors:
        unique = list(set(suspicious_authors))
        return Signal(
            "Suspicious commit author identity",
            15,
            "; ".join(unique),
            "high",
        )

    if fix_on_fix_count >= 3:
        return Signal(
            "Excessive fix-on-fix commits",
            10,
            f"{fix_on_fix_count} consecutive fix commits suggest iterative "
            f"compilation fixes (AI-generated code that didn't compile)",
            "medium",
        )

    return None


def check_pr_velocity(user_data: dict) -> Optional[Signal]:
    """Check if user submitted many PRs in a very short window."""
    prs = user_data["prs"]
    if len(prs) < 3:
        return None

    dates = []
    for pr in prs:
        if pr.get("created_at"):
            dates.append(
                datetime.fromisoformat(
                    pr["created_at"].replace("Z", "+00:00")
                )
            )
    dates.sort()

    # Check for bursts: 3+ PRs within 48 hours
    for i in range(len(dates) - 2):
        window = (dates[i + 2] - dates[i]).total_seconds() / 3600
        if window <= 48:
            return Signal(
                "High-velocity PR submission",
                10,
                f"3+ PRs submitted within {window:.0f} hours "
                f"(total: {len(prs)} PRs found)",
                "medium",
            )
    return None


def check_pr_volume(user_data: dict) -> list[Signal]:
    """Check for extreme PR volume and poor merge ratio."""
    signals = []
    prs = user_data["prs"]
    total_prs = user_data["total_prs"]

    if total_prs < 10:
        return signals

    # Calculate time span from the returned items (up to 100 most recent)
    dates = []
    repos = set()
    for pr in prs:
        if pr.get("created_at"):
            dates.append(
                datetime.fromisoformat(
                    pr["created_at"].replace("Z", "+00:00")
                )
            )
        if pr["repo"]:
            repos.add(pr["repo"])

    if not dates:
        return signals

    dates.sort()
    span_days = max(1, (dates[-1] - dates[0]).days + 1)
    prs_per_day = len(prs) / span_days

    # Extreme volume: 10+ PRs/day across many repos
    if prs_per_day >= 10 and len(repos) >= 5:
        signals.append(Signal(
            "Extreme PR volume",
            20,
            f"{total_prs} total PRs, ~{prs_per_day:.0f}/day over {span_days} days "
            f"across {len(repos)} repos",
            "high",
        ))
    # High volume: 5+ PRs/day across several repos
    elif prs_per_day >= 5 and len(repos) >= 3:
        signals.append(Signal(
            "High PR volume",
            10,
            f"{total_prs} total PRs, ~{prs_per_day:.0f}/day over {span_days} days "
            f"across {len(repos)} repos",
            "medium",
        ))

    # Check merge ratio
    merged_count = user_data["merged_count"]
    closed_unmerged = user_data["closed_unmerged_count"]
    closed_total = merged_count + closed_unmerged

    if closed_total >= 5:
        reject_ratio = closed_unmerged / closed_total
        if reject_ratio >= 0.6:
            signals.append(Signal(
                "High PR rejection rate",
                15,
                f"{closed_unmerged}/{closed_total} closed PRs were rejected "
                f"({reject_ratio:.0%} rejection rate), "
                f"only {merged_count} merged",
                "high",
            ))
        elif reject_ratio >= 0.35:
            signals.append(Signal(
                "Elevated PR rejection rate",
                10,
                f"{closed_unmerged}/{closed_total} closed PRs were rejected "
                f"({reject_ratio:.0%} rejection rate), "
                f"{merged_count} merged",
                "medium",
            ))

    return signals


def check_commit_count(pr_data: dict) -> Optional[Signal]:
    """Check for excessive commits on a single PR (fix-on-fix pattern)."""
    count = pr_data["commit_count"]
    if count >= 10:
        messages = [
            c["message"].split("\n")[0]
            for c in pr_data["commits"][:5]
        ]
        return Signal(
            "Excessive commits on single PR",
            5,
            f"{count} commits. First 5: {'; '.join(messages)}",
            "low",
        )
    return None


def check_no_prior_engagement(pr_data: dict, repo: str, pr_number: int) -> Optional[Signal]:
    """Check if user has any prior engagement with this repo (issues, comments, PRs)."""
    prior_prs = pr_data["prior_pr_count"]
    issue_count = pr_data["issue_comment_count"]

    if prior_prs == 0 and issue_count == 0:
        return Signal(
            "No prior engagement with this repo",
            5,
            f"First PR to {repo}, no issue comments found",
            "low",
        )
    return None


# ── Main analysis ──────────────────────────────────────────────────


def _run_user_checks(user_data: dict) -> list[Signal]:
    """Run all user-level checks (not tied to a specific PR)."""
    signals = []
    user_id = user_data["database_id"]
    user_login = user_data["login"]

    checks = [
        check_gittensor_registered(user_id, user_login),
        check_gittensor_pr_targets(user_id, user_login),
        check_profile_emptiness(user_data),
        check_account_age(user_data),
        check_fork_ratio(user_data),
        check_fork_creation_clustering(user_data),
        check_cross_tech_spray(user_data),
        check_pr_velocity(user_data),
    ]

    for signal in checks:
        if signal is not None:
            signals.append(signal)

    signals.extend(check_pr_volume(user_data))
    return signals


def analyze_pr(repo: str, pr_number: int) -> Optional[ContributorReport]:
    """Run all checks on a PR's contributor. Returns None if PR not found."""
    owner, name = repo.split("/")
    pr_data = fetch_pr_data(owner, name, pr_number)
    if not pr_data:
        return None

    user_login = pr_data["author_login"]
    user_id = pr_data["author_id"]

    report = ContributorReport(pr_number, user_login, user_id, repo)

    # Reuse cached user-level signals if this user was already analyzed
    if user_login in _analyzed_users:
        report.signals.extend(_analyzed_users[user_login])
        print(f"  {DIM}@{user_login} already analyzed, reusing cached results{RESET}")
    else:
        user_data = fetch_user_data(user_login)
        if not user_data:
            print(f"  Could not fetch user profile for {user_login}", file=sys.stderr)
            return report

        # User-level checks
        user_signals = _run_user_checks(user_data)
        _analyzed_users[user_login] = user_signals
        report.signals.extend(user_signals)

    # PR-specific checks (always run, they're per-PR)
    pr_checks = [
        check_commit_metadata(pr_data),
        check_commit_count(pr_data),
        check_no_prior_engagement(pr_data, repo, pr_number),
    ]
    for signal in pr_checks:
        if signal is not None:
            report.signals.append(signal)

    return report


def analyze_user(username: str) -> Optional[ContributorReport]:
    """Run all user-level checks on a GitHub username (no specific PR)."""
    if username in _analyzed_users:
        user_data = fetch_user_data(username)
        user_id = user_data["database_id"] if user_data else "?"
        report = ContributorReport(0, username, user_id, "")
        report.signals.extend(_analyzed_users[username])
        print(f"  {DIM}@{username} already analyzed, reusing cached results{RESET}")
        return report

    user_data = fetch_user_data(username)
    if not user_data:
        return None

    user_id = user_data["database_id"]
    report = ContributorReport(0, username, user_id, "")
    user_signals = _run_user_checks(user_data)
    _analyzed_users[username] = user_signals
    report.signals.extend(user_signals)
    return report


# ── Open PR listing ────────────────────────────────────────────────


def list_open_prs(repo: str) -> list[int]:
    """Get all open PR numbers for a repo via gh CLI."""
    try:
        result = subprocess.run(
            ["gh", "pr", "list", "--repo", repo, "--state", "open",
             "--json", "number", "--jq", ".[].number"],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            print(f"  Could not list open PRs for {repo}", file=sys.stderr)
            return []
        return [int(n) for n in result.stdout.strip().split("\n") if n.strip()]
    except (subprocess.TimeoutExpired, ValueError):
        return []


# ── Output formatting ──────────────────────────────────────────────

SEVERITY_ICONS = {
    "critical": "\033[91m\u25cf\033[0m",  # red
    "high": "\033[93m\u25cf\033[0m",      # yellow
    "medium": "\033[33m\u25cf\033[0m",    # dark yellow
    "low": "\033[90m\u25cf\033[0m",       # gray
}

RISK_COLORS = {
    "HIGH": "\033[91m",     # red
    "MEDIUM": "\033[93m",   # yellow
    "LOW": "\033[33m",      # dark yellow
    "MINIMAL": "\033[92m",  # green
}

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"


def format_report(report: ContributorReport) -> str:
    lines = []
    risk = report.risk_level
    color = RISK_COLORS.get(risk, "")
    score = report.total_score

    if report.pr_number:
        lines.append(
            f"{BOLD}PR #{report.pr_number}{RESET} — "
            f"@{report.username} (ID: {report.github_id})"
        )
    else:
        lines.append(
            f"{BOLD}@{report.username}{RESET} (ID: {report.github_id})"
        )

    # Score bar
    bar_width = 30
    filled = int(score / 100 * bar_width)
    bar = "\u2588" * filled + "\u2591" * (bar_width - filled)
    lines.append(f"  Score: {color}{bar} {score}/100 {risk}{RESET}")

    if not report.signals:
        lines.append(f"  {DIM}No suspicious signals detected.{RESET}")
    else:
        # Sort by severity
        severity_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        sorted_signals = sorted(
            report.signals, key=lambda s: severity_order.get(s.severity, 9)
        )
        for signal in sorted_signals:
            icon = SEVERITY_ICONS.get(signal.severity, "\u25cf")
            lines.append(
                f"  {icon} {BOLD}{signal.name}{RESET} (+{signal.score})"
            )
            lines.append(f"    {DIM}{signal.detail}{RESET}")

    return "\n".join(lines)


def format_summary_table(reports: list[ContributorReport]) -> str:
    """Format a summary table grouped by user."""
    if len(reports) <= 1:
        return ""

    # Group reports by username, taking the highest score per user
    users: dict[str, dict] = {}
    for report in reports:
        username = report.username
        if username not in users:
            users[username] = {
                "score": report.total_score,
                "risk": report.risk_level,
                "pr_numbers": [],
                "is_miner": any(
                    "gittensor miner" in s.name.lower() for s in report.signals
                ),
            }
        else:
            # Keep the highest score across PRs for this user
            if report.total_score > users[username]["score"]:
                users[username]["score"] = report.total_score
                users[username]["risk"] = report.risk_level
            users[username]["is_miner"] = users[username]["is_miner"] or any(
                "gittensor miner" in s.name.lower() for s in report.signals
            )
        if report.pr_number:
            users[username]["pr_numbers"].append(report.pr_number)

    lines = [
        "",
        f"{BOLD}{'─' * 70}",
        f"  SUMMARY",
        f"{'─' * 70}{RESET}",
    ]

    # Sort by score descending
    sorted_users = sorted(users.items(), key=lambda kv: kv[1]["score"], reverse=True)

    for username, info in sorted_users:
        color = RISK_COLORS.get(info["risk"], "")
        miner = "\u26cf" if info["is_miner"] else " "
        pr_list = ", ".join(f"#{n}" for n in sorted(info["pr_numbers"]))
        lines.append(
            f"  {miner} {color}{info['score']:>3}/100 {info['risk']:<8}{RESET} "
            f"@{username:<20} {DIM}{pr_list}{RESET}"
        )

    miner_count = sum(1 for info in users.values() if info["is_miner"])
    unique_count = len(users)
    lines.append(f"\n  {BOLD}Confirmed gittensor miners: {miner_count}/{unique_count} users{RESET}")

    return "\n".join(lines)


# ── Entry point ────────────────────────────────────────────────────


def check_prerequisites():
    """Verify gh CLI is installed and authenticated before running."""
    if shutil.which("gh") is None:
        print(
            f"{BOLD}Error:{RESET} gh CLI is not installed or not on PATH.\n"
            f"Install it from {DIM}https://cli.github.com{RESET} and then run "
            f"{BOLD}gh auth login{RESET} to authenticate."
        )
        sys.exit(1)

    result = subprocess.run(["gh", "auth", "status"], capture_output=True)
    if result.returncode != 0:
        print(
            f"{BOLD}Error:{RESET} gh CLI is not authenticated.\n"
            f"Run {BOLD}gh auth login{RESET} to authenticate "
            f"{DIM}(opens a browser for OAuth — no PAT needed){RESET}."
        )
        sys.exit(1)


def main():
    check_prerequisites()
    parser = argparse.ArgumentParser(
        description="Check PR contributors for crypto mining bot signals",
        epilog="Examples:\n"
               "  %(prog)s --repo umbraco/Umbraco-CMS 21706 21578\n"
               "  %(prog)s --repo sveltejs/svelte --open\n"
               "  %(prog)s --user kiannidev veeceey calm329\n"
               "  %(prog)s --user kiannidev --repo umbraco/Umbraco-CMS --open\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "positional", nargs="*", metavar="PR_OR_USER",
        help="PR numbers (with --repo) or usernames (with --user)",
    )
    parser.add_argument(
        "--repo", "-r",
        help="GitHub repo as owner/name (required for PR checks)",
    )
    parser.add_argument(
        "--open", action="store_true", dest="check_open",
        help="Check all currently open PRs on the repo (requires --repo)",
    )
    parser.add_argument(
        "--user", "-u", action="store_true",
        help="Treat positional arguments as GitHub usernames instead of PR numbers",
    )

    args = parser.parse_args()

    # Validate argument combinations
    if args.check_open and not args.repo:
        parser.error("--open requires --repo")
    if not args.user and not args.repo:
        parser.error("--repo is required when checking PRs (or use --user for username checks)")
    if not args.positional and not args.check_open:
        parser.error("provide PR numbers, usernames, or use --open")

    print(f"{BOLD}Fetching gittensor miner registry...{RESET}")
    miners = fetch_gittensor_miners()
    print(f"  Found {len(miners)} registered miners")

    if args.user:
        # ── User mode: check GitHub usernames directly ──
        usernames = list(args.positional or [])
        print()

        reports = []
        for i, username in enumerate(usernames):
            if i > 0:
                print()
            print(f"{DIM}Analyzing @{username}...{RESET}")
            before = snapshot_rate_limits()
            report = analyze_user(username)
            after = snapshot_rate_limits()
            if report is None:
                print(f"  {DIM}User @{username} not found{RESET}")
                continue
            reports.append(report)
            print(format_report(report))
            print(format_rate_cost(before, after))

        print(format_summary_table(reports))
    else:
        # ── PR mode: check PRs on a repo ──
        repo = args.repo
        print(f"{BOLD}Repo: {repo}{RESET}")

        pr_numbers = []
        for arg in (args.positional or []):
            try:
                pr_numbers.append(int(arg))
            except ValueError:
                parser.error(f"invalid PR number: {arg} (use --user for usernames)")

        if args.check_open:
            print(f"{BOLD}Fetching open PRs...{RESET}")
            open_prs = list_open_prs(repo)
            print(f"  Found {len(open_prs)} open PRs")
            seen = set(pr_numbers)
            for pr in open_prs:
                if pr not in seen:
                    pr_numbers.append(pr)
                    seen.add(pr)

        print()

        reports = []
        for i, pr_num in enumerate(pr_numbers):
            if i > 0:
                print()
            print(f"{DIM}Analyzing PR #{pr_num}...{RESET}")
            before = snapshot_rate_limits()
            report = analyze_pr(repo, pr_num)
            after = snapshot_rate_limits()
            if report is None:
                print(f"  {DIM}PR #{pr_num} not found (deleted or invalid number){RESET}")
                continue
            reports.append(report)
            print(format_report(report))
            print(format_rate_cost(before, after))

        print(format_summary_table(reports))

    print(format_rate_limits())


if __name__ == "__main__":
    main()
