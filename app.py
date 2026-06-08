#!/usr/bin/env python3
"""
GitHub Issues dashboard with optional Linear sync.

Usage
-----
  python app.py                  Dashboard + background sync (GitHub + Linear) every REFRESH_INTERVAL_MINUTES
  python app.py --github-only    Dashboard + GitHub sync only, no Linear connectivity required
  python app.py --once           Run a single sync and exit (batch / CI mode)
  python app.py --no-schedule    Dashboard only, no automatic refresh (manual trigger via UI)
  python app.py --port 8080      Use a custom port (default: 5000)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template

load_dotenv()

# ─── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger(__name__)

# ─── Config ───────────────────────────────────────────────────────────────────
LINEAR_API_KEY: str = os.getenv("LINEAR_API_KEY", "")
LINEAR_TEAM_KEY: str = os.getenv("LINEAR_TEAM_KEY", "")
GITHUB_ORG: str = os.getenv("GITHUB_ORG", "phantomlabsuas")
GITHUB_PROJECT_NUMBER: int = int(os.getenv("GITHUB_PROJECT_NUMBER", "1"))
GITHUB_MILESTONE: str = os.getenv("GITHUB_MILESTONE", "Germany Campaign")
REFRESH_INTERVAL: int = int(os.getenv("REFRESH_INTERVAL_MINUTES", "15"))
SYNC_LABEL: str = os.getenv("SYNC_LABEL", "gh-synced")

_LINEAR_GQL_URL = "https://api.linear.app/graphql"
_GH_TITLE_PREFIX = "[GH#"
_CACHE_PATH = Path("issues_cache.json")

# ─── Shared in-memory state (protected by _lock) ──────────────────────────────
_lock = threading.Lock()        # protects _issues, _last_sync
_sync_lock = threading.Lock()   # serialises concurrent sync calls
_github_only: bool = False      # set by --github-only flag
_issues: list[dict] = []
_last_sync: datetime | None = None


# ─── GitHub ───────────────────────────────────────────────────────────────────

# GraphQL query for GitHub Projects v2 — fetches items with their custom Status field.
_GH_PROJECT_QUERY = """
query($org: String!, $projectNumber: Int!, $cursor: String) {
  organization(login: $org) {
    projectV2(number: $projectNumber) {
      items(first: 100, after: $cursor) {
        nodes {
          fieldValues(first: 20) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field { ... on ProjectV2SingleSelectField { name } }
              }
            }
          }
          content {
            ... on Issue {
              number
              title
              state
              url
              body
              labels(first: 10) { nodes { name } }
              assignees(first: 5) { nodes { login } }
              milestone { title }
              createdAt
              updatedAt
            }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def _gh_graphql(query: str, variables: dict) -> dict:
    """
    Execute a GitHub GraphQL query via the gh CLI.
    Uses -f / -F argument flags instead of stdin to avoid Windows pipe issues.
    UTF-8 encoding is set explicitly to prevent cp1252 decode errors on Windows.
    """
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is None:
            continue  # nullable variable — GraphQL treats missing args as null
        if isinstance(value, bool):
            cmd += ["-F", f"{key}={'true' if value else 'false'}"]
        elif isinstance(value, (int, float)):
            cmd += ["-F", f"{key}={value}"]
        else:
            cmd += ["-f", f"{key}={value}"]

    proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh CLI exited {proc.returncode}: {proc.stderr or proc.stdout}"
        )
    data = json.loads(proc.stdout)
    if "errors" in data:
        raise RuntimeError(f"GitHub GraphQL errors: {data['errors']}")
    return data["data"]


def github_fetch_issues() -> list[dict]:
    """
    Fetch project items from GitHub Projects v2 via GraphQL.
    Returns issues that belong to the configured milestone, each carrying a
    `status` field populated from the project's custom Status single-select field.
    """
    log.info(
        "Fetching project items: org=%s project=%d milestone=%r",
        GITHUB_ORG, GITHUB_PROJECT_NUMBER, GITHUB_MILESTONE,
    )
    issues: list[dict] = []
    cursor: str | None = None

    while True:
        data = _gh_graphql(
            _GH_PROJECT_QUERY,
            {"org": GITHUB_ORG, "projectNumber": GITHUB_PROJECT_NUMBER, "cursor": cursor},
        )
        project = data["organization"]["projectV2"]
        nodes = project["items"]["nodes"]
        page_info = project["items"]["pageInfo"]

        for item in nodes:
            content = item.get("content")
            if not content:
                continue  # draft item — skip

            milestone = content.get("milestone")
            if not milestone or milestone.get("title") != GITHUB_MILESTONE:
                continue

            # Extract the "Status" single-select field from project custom fields
            status: str | None = None
            for fv in item.get("fieldValues", {}).get("nodes", []):
                if fv and fv.get("field", {}).get("name") == "Status":
                    status = fv.get("name")
                    break

            issues.append({
                "number":             content["number"],
                "title":              content["title"],
                "state":              content["state"].lower(),
                "status":             status or content["state"].lower(),
                "has_project_status": status is not None,
                "url":                content["url"],
                "body":               content.get("body") or "",
                "labels":             [{"name": n["name"]} for n in content.get("labels", {}).get("nodes", [])],
                "assignees":          [{"login": n["login"]} for n in content.get("assignees", {}).get("nodes", [])],
                "createdAt":          content.get("createdAt"),
                "updatedAt":          content.get("updatedAt"),
                "milestone":          milestone["title"],
            })

        if not page_info["hasNextPage"]:
            break
        cursor = page_info["endCursor"]

    log.info("Fetched %d issues matching milestone '%s'", len(issues), GITHUB_MILESTONE)
    return issues


# ─── Linear GraphQL helpers ───────────────────────────────────────────────────

def _gql(query: str, variables: dict | None = None) -> dict:
    """Execute a Linear GraphQL request and return the data payload."""
    if not LINEAR_API_KEY:
        raise RuntimeError(
            "LINEAR_API_KEY is not set. Copy .env.example → .env and add your key."
        )
    resp = requests.post(
        _LINEAR_GQL_URL,
        headers={
            "Authorization": LINEAR_API_KEY,
            "Content-Type": "application/json",
        },
        json={"query": query, "variables": variables or {}},
        timeout=30,
    )
    resp.raise_for_status()
    body = resp.json()
    if "errors" in body:
        raise RuntimeError(f"Linear GraphQL error: {body['errors']}")
    return body["data"]


def linear_get_team() -> dict:
    """Return the target Linear team, auto-detecting if LINEAR_TEAM_KEY is unset."""
    data = _gql("{ teams { nodes { id name key } } }")
    teams: list[dict] = data["teams"]["nodes"]
    if not teams:
        raise RuntimeError("No Linear teams found for this API key.")
    if LINEAR_TEAM_KEY:
        for t in teams:
            if (
                t["key"].upper() == LINEAR_TEAM_KEY.upper()
                or t["name"].lower() == LINEAR_TEAM_KEY.lower()
            ):
                return t
        available = [t["key"] for t in teams]
        raise RuntimeError(
            f"LINEAR_TEAM_KEY='{LINEAR_TEAM_KEY}' not found. Available: {available}"
        )
    log.info(
        "Auto-selected Linear team '%s' (%s). Set LINEAR_TEAM_KEY in .env to override.",
        teams[0]["name"],
        teams[0]["key"],
    )
    return teams[0]


def linear_get_states(team_id: str) -> dict[str, dict]:
    """Return {lower_name: {id, name, type}} for the team's workflow states."""
    data = _gql(
        "query($id: String!) { team(id: $id) { states { nodes { id name type } } } }",
        {"id": team_id},
    )
    return {s["name"].lower(): s for s in data["team"]["states"]["nodes"]}


def linear_ensure_label(team_id: str) -> str:
    """Get or create the SYNC_LABEL on the team; return its ID."""
    data = _gql(
        "query($id: String!) { team(id: $id) { labels { nodes { id name } } } }",
        {"id": team_id},
    )
    for label in data["team"]["labels"]["nodes"]:
        if label["name"] == SYNC_LABEL:
            return label["id"]
    res = _gql(
        """mutation($input: IssueLabelCreateInput!) {
             issueLabelCreate(input: $input) { issueLabel { id } success }
           }""",
        {"input": {"teamId": team_id, "name": SYNC_LABEL, "color": "#6366F1"}},
    )
    if not res["issueLabelCreate"]["success"]:
        raise RuntimeError("Failed to create Linear sync label.")
    return res["issueLabelCreate"]["issueLabel"]["id"]


def linear_load_synced(team_id: str) -> dict[int, dict]:
    """Return {gh_number: linear_issue} for all previously synced issues."""
    q = """
    query($teamId: String!, $after: String) {
      team(id: $teamId) {
        issues(
          filter: { title: { contains: "[GH#" } }
          first: 250
          after: $after
        ) {
          nodes { id title state { id name } }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
    """
    synced: dict[int, dict] = {}
    cursor: str | None = None
    while True:
        data = _gql(q, {"teamId": team_id, "after": cursor})
        page = data["team"]["issues"]
        for issue in page["nodes"]:
            t = issue["title"]
            if t.startswith(_GH_TITLE_PREFIX):
                try:
                    gh_num = int(t.split("]")[0][len(_GH_TITLE_PREFIX):])
                    synced[gh_num] = issue
                except ValueError:
                    pass
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    return synced


def _resolve_linear_state(gh_issue: dict, states: dict[str, dict]) -> str | None:
    """
    Map a GitHub issue to a Linear state ID.
    Tries a direct match on the project Status field first (e.g. 'In Progress' → 'in progress'),
    then falls back to mapping open/closed to sensible defaults.
    """
    # Direct match on project Status (most accurate)
    status = (gh_issue.get("status") or "").lower()
    if status and status in states:
        return states[status]["id"]

    # Fallback: map open/closed
    candidates = (
        ["in progress", "started", "todo", "backlog"]
        if gh_issue.get("state") == "open"
        else ["done", "completed", "closed", "cancelled"]
    )
    for name in candidates:
        if name in states:
            return states[name]["id"]
    return None


def _make_linear_title(gh: dict) -> str:
    return f"{_GH_TITLE_PREFIX}{gh['number']}] {gh['title']}"


def _make_linear_description(gh: dict) -> str:
    parts = [
        f"**GitHub**: [{gh['url']}]({gh['url']})",
        f"**State**: `{gh['state']}`",
        f"**Project Status**: `{gh.get('status') or gh['state']}`",
    ]
    if gh.get("labels"):
        parts.append("**Labels**: " + ", ".join(f"`{l['name']}`" for l in gh["labels"]))
    if gh.get("assignees"):
        parts.append("**Assignees**: " + ", ".join(a["login"] for a in gh["assignees"]))
    body = (gh.get("body") or "").strip()
    if body:
        parts += ["", "---", "", body]
    return "\n".join(parts)


# ─── Core sync logic ──────────────────────────────────────────────────────────

def _write_cache(gh_issues: list[dict], synced_at: datetime) -> None:
    """Persist issues to the local JSON cache."""
    try:
        _CACHE_PATH.write_text(
            json.dumps(
                {"synced_at": synced_at.isoformat(), "issues": gh_issues},
                indent=2,
                ensure_ascii=False,
            )
        )
    except OSError as exc:
        log.warning("Cache write failed: %s", exc)


def _run_github_only() -> dict[str, Any]:
    """Fetch GitHub issues and update local state. No Linear connectivity required."""
    global _issues, _last_sync

    if not _sync_lock.acquire(blocking=False):
        return {"ok": False, "error": "Sync already in progress."}
    try:
        log.info("── GitHub-only sync started ──────────────────────────────")
        try:
            gh_issues = github_fetch_issues()
        except subprocess.CalledProcessError as exc:
            log.error("gh CLI failed:\n%s", exc.stderr)
            return {"ok": False, "error": exc.stderr.strip()}
        except Exception as exc:
            log.exception("Unexpected error fetching GitHub issues")
            return {"ok": False, "error": str(exc)}

        now = datetime.now(timezone.utc)
        with _lock:
            _issues = gh_issues
            _last_sync = now
        _write_cache(gh_issues, now)

        summary = {"ok": True, "synced_at": now.isoformat(), "total": len(gh_issues)}
        log.info("── GitHub sync done: %s", summary)
        return summary
    finally:
        _sync_lock.release()


def _run_full_sync() -> dict[str, Any]:
    """Fetch GitHub issues and mirror them to Linear (create / update)."""
    global _issues, _last_sync

    if not LINEAR_API_KEY:
        msg = "LINEAR_API_KEY is not configured. See .env.example."
        log.error(msg)
        return {"ok": False, "error": msg}

    if not _sync_lock.acquire(blocking=False):
        return {"ok": False, "error": "Sync already in progress."}
    try:
        log.info("── Full sync started ─────────────────────────────────────")

        # 1. Fetch from GitHub
        try:
            gh_issues = github_fetch_issues()
        except subprocess.CalledProcessError as exc:
            log.error("gh CLI failed:\n%s", exc.stderr)
            return {"ok": False, "error": exc.stderr.strip()}
        except Exception as exc:
            log.exception("Unexpected error fetching GitHub issues")
            return {"ok": False, "error": str(exc)}

        # 2. Linear setup
        try:
            team = linear_get_team()
            team_id: str = team["id"]
            states = linear_get_states(team_id)
            label_id = linear_ensure_label(team_id)
            synced = linear_load_synced(team_id)
        except Exception as exc:
            log.exception("Linear setup failed")
            return {"ok": False, "error": str(exc)}

        log.info(
            "Linear team: %s | states: %s | already synced: %d",
            team["name"],
            list(states.keys()),
            len(synced),
        )

        # 3. Upsert issues into Linear
        created = updated = skipped = errors = 0
        for gh in gh_issues:
            gh_num: int = gh["number"]
            title = _make_linear_title(gh)
            description = _make_linear_description(gh)
            state_id = _resolve_linear_state(gh, states)

            try:
                if gh_num in synced:
                    existing = synced[gh_num]
                    if state_id and existing["state"]["id"] != state_id:
                        _gql(
                            """mutation($id: String!, $input: IssueUpdateInput!) {
                                 issueUpdate(id: $id, input: $input) { success }
                               }""",
                            {
                                "id": existing["id"],
                                "input": {
                                    "stateId": state_id,
                                    "description": description,
                                },
                            },
                        )
                        log.info("  Updated  GH#%d → %s", gh_num, existing["state"]["name"])
                        updated += 1
                    else:
                        skipped += 1
                else:
                    payload: dict[str, Any] = {
                        "teamId": team_id,
                        "title": title,
                        "description": description,
                        "labelIds": [label_id],
                    }
                    if state_id:
                        payload["stateId"] = state_id
                    res = _gql(
                        """mutation($input: IssueCreateInput!) {
                               issueCreate(input: $input) {
                                 success
                                 issue { identifier }
                               }
                             }""",
                        {"input": payload},
                    )
                    if res["issueCreate"]["success"]:
                        log.info(
                            "  Created  %s ← GH#%d",
                            res["issueCreate"]["issue"]["identifier"],
                            gh_num,
                        )
                        created += 1
                    else:
                        log.warning("  issueCreate returned false for GH#%d", gh_num)
                        errors += 1
            except Exception as exc:
                log.warning("  Error syncing GH#%d: %s", gh_num, exc)
                errors += 1

        now = datetime.now(timezone.utc)
        with _lock:
            _issues = gh_issues
            _last_sync = now
        _write_cache(gh_issues, now)

        summary = {
            "ok": True,
            "synced_at": now.isoformat(),
            "total": len(gh_issues),
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
        }
        log.info("── Sync done: %s", summary)
        return summary
    finally:
        _sync_lock.release()


def run_sync() -> dict[str, Any]:
    """Dispatch to GitHub-only or full Linear sync based on startup mode."""
    if _github_only:
        return _run_github_only()
    return _run_full_sync()


# ─── Flask app ────────────────────────────────────────────────────────────────

flask_app = Flask(__name__)


@flask_app.get("/")
def page_index():
    return render_template(
        "index.html",
        refresh_interval=REFRESH_INTERVAL,
        github_org=GITHUB_ORG,
        github_milestone=GITHUB_MILESTONE,
        github_only=_github_only,
    )


@flask_app.get("/api/data")
def api_data():
    """Return issue counts by status/state for the dashboard charts."""
    with _lock:
        issues = list(_issues)
        last_sync_snap = _last_sync

    if not issues and _CACHE_PATH.exists():
        try:
            raw = json.loads(_CACHE_PATH.read_text())
            issues = raw.get("issues", [])
        except (OSError, json.JSONDecodeError):
            pass

    by_status: dict[str, int] = {}
    by_state: dict[str, int] = {}
    for issue in issues:
        # Project-level status (e.g. "In Progress", "Todo", "Done")
        status = issue.get("status") or (issue.get("state") or "unknown").lower()
        by_status[status] = by_status.get(status, 0) + 1
        # Raw GitHub state (open / closed) — used for the stat cards
        state = (issue.get("state") or "unknown").lower()
        by_state[state] = by_state.get(state, 0) + 1

    # ── Health checks: flag issues with missing critical fields ───────────────
    # has_project_status may be absent in older cache entries; fall back to
    # comparing status vs state as a heuristic.
    _HEALTH_CHECKS: list[tuple[str, str]] = [
        ("no_status",   "No project status"),
        ("no_assignee", "No assignee"),
        ("no_labels",   "No labels"),
        ("empty_body",  "Empty description"),
    ]
    health_counts = {k: 0 for k, _ in _HEALTH_CHECKS}
    broken_issues: list[dict] = []

    for issue in issues:
        problems: list[str] = []
        has_status = issue.get("has_project_status",
                               issue.get("status") != issue.get("state"))
        if not has_status:
            problems.append("no_status")
        if not issue.get("assignees"):
            problems.append("no_assignee")
        if not issue.get("labels"):
            problems.append("no_labels")
        if not (issue.get("body") or "").strip():
            problems.append("empty_body")
        for p in problems:
            health_counts[p] += 1
        if problems:
            broken_issues.append({
                "number":   issue["number"],
                "title":    issue["title"],
                "url":      issue["url"],
                "status":   issue.get("status"),
                "problems": problems,
            })

    return jsonify(
        {
            "by_status":     by_status,
            "by_state":      by_state,
            "total":         len(issues),
            "last_sync":     last_sync_snap.isoformat() if last_sync_snap else None,
            "github_only":   _github_only,
            "broken_issues": broken_issues,
            "health_counts": health_counts,
            "health_labels": dict(_HEALTH_CHECKS),
        }
    )


@flask_app.post("/api/sync")
def api_sync():
    """Manually trigger a full sync from the dashboard."""
    result = run_sync()
    return jsonify(result), 200 if result["ok"] else 500


# ─── Entry point ──────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="GitHub Issues dashboard with optional Linear sync",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python app.py                  Dashboard + auto-sync (GitHub + Linear) every 15 min\n"
            "  python app.py --github-only    Dashboard + GitHub-only sync, no Linear required\n"
            "  python app.py --once           One-shot sync and exit\n"
            "  python app.py --no-schedule    Dashboard only, manual sync via UI\n"
            "  python app.py --port 8080      Custom port\n"
        ),
    )
    parser.add_argument(
        "--once", action="store_true", help="Run one sync and exit (batch mode)."
    )
    parser.add_argument(
        "--port", type=int, default=5000, help="Dashboard port (default: 5000)."
    )
    parser.add_argument(
        "--no-schedule",
        action="store_true",
        help="Disable automatic background sync; use the dashboard's Sync Now button.",
    )
    parser.add_argument(
        "--github-only",
        action="store_true",
        help="Fetch GitHub data only — no Linear API key required.",
    )
    args = parser.parse_args()

    global _github_only
    _github_only = args.github_only

    if args.once:
        result = run_sync()
        sys.exit(0 if result["ok"] else 1)

    scheduler: BackgroundScheduler | None = None
    if not args.no_schedule:
        scheduler = BackgroundScheduler(timezone="UTC")
        scheduler.add_job(
            run_sync, "interval", minutes=REFRESH_INTERVAL, id="sync_job"
        )
        scheduler.start()
        log.info("Scheduler active — syncing every %d min.", REFRESH_INTERVAL)

    # First sync in a background thread so the web server is immediately available
    threading.Thread(target=run_sync, daemon=True, name="initial-sync").start()

    log.info("Dashboard → http://localhost:%d", args.port)
    try:
        flask_app.run(
            host="0.0.0.0",
            port=args.port,
            debug=False,
            use_reloader=False,
        )
    finally:
        if scheduler and scheduler.running:
            scheduler.shutdown(wait=False)


if __name__ == "__main__":
    main()
