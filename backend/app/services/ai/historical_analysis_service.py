"""Historical Intelligence analysis: Hotspots, FP-Growth Co-fix Patterns, and Fix Effectiveness."""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from typing import Any, Sequence

import numpy as np
import pandas as pd
from mlxtend.frequent_patterns import fpgrowth
from mlxtend.preprocessing import TransactionEncoder

from app.services.ai.bug_family_service import parse_timestamp
from app.services.ai.embedding_service import issue_identifier


def calculate_hotspot_score(
    bug_score: float,
    recurrence_score: float,
    recent_activity_score: float,
) -> float:
    """Compute weighted HotspotScore = 0.5*B + 0.3*R + 0.2*F on a 0-100 scale."""
    return round(
        0.5 * float(bug_score)
        + 0.3 * float(recurrence_score)
        + 0.2 * float(recent_activity_score),
        2,
    )


def _normalize_to_100(value: float, maximum: float) -> float:
    if maximum <= 0:
        return 0.0
    return round((value / maximum) * 100.0, 2)


def _activity_level(score: float) -> str:
    if score >= 66.0:
        return "High"
    if score >= 33.0:
        return "Medium"
    return "Low"


def _extract_changed_file_paths(files: Any) -> list[str]:
    paths: list[str] = []
    if not isinstance(files, list):
        return paths
    for item in files:
        if isinstance(item, str) and item.strip():
            paths.append(item.strip())
        elif isinstance(item, dict):
            path = item.get("filename") or item.get("path")
            if isinstance(path, str) and path.strip():
                paths.append(path.strip())
    return sorted(set(paths))


def build_fix_links(
    issues: Sequence[dict[str, Any]],
    pull_requests: Sequence[dict[str, Any]],
    commits: Sequence[dict[str, Any]],
    relationships: Sequence[dict[str, Any]],
    target_repository: str | None = None,
) -> dict[str, Any]:
    """Map issues/bugs to linked PRs, commits, fix dates, and changed files."""
    pr_by_number = {
        pr["number"]: pr
        for pr in pull_requests
        if isinstance(pr, dict) and isinstance(pr.get("number"), int)
    }
    issue_numbers = {
        issue_identifier(issue, idx)
        for idx, issue in enumerate(issues)
    }

    issue_to_fixes: dict[int | str, list[dict[str, Any]]] = defaultdict(list)
    fix_transactions: list[dict[str, Any]] = []

    seen_pr_nums: set[int] = set()
    for rel in relationships:
        if not isinstance(rel, dict):
            continue
        pr_num = rel.get("pull_request_number")
        pr_meta = pr_by_number.get(pr_num, {})
        files = _extract_changed_file_paths(
            rel.get("changed_files") or rel.get("changed_file_details") or []
        )
        # Also gather files from commits nested inside the PR relationship.
        nested_commits = rel.get("commits") or []
        for commit in nested_commits:
            if isinstance(commit, dict):
                files = sorted(set(files) | set(_extract_changed_file_paths(commit.get("changed_files") or [])))

        refs = rel.get("issue_references") or []
        linked_issues = []
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            ref_repo = ref.get("repository")
            if target_repository and isinstance(ref_repo, str) and ref_repo.casefold() != target_repository.casefold():
                continue
            num = ref.get("issue_number")
            if num in issue_numbers:
                linked_issues.append(num)

        fix_date = rel.get("merged_at") or pr_meta.get("merged_at") or pr_meta.get("created_at")
        if pr_num is not None:
            seen_pr_nums.add(pr_num)

        fix_entry = {
            "source_type": "pull_request",
            "pr_number": pr_num,
            "commit_sha": None,
            "fix_date": fix_date,
            "merged": bool(rel.get("merged_at") or pr_meta.get("merged")),
            "files": files,
            "linked_issues": sorted(set(linked_issues), key=str),
        }
        if files:
            fix_transactions.append(fix_entry)
        for issue_num in fix_entry["linked_issues"]:
            issue_to_fixes[issue_num].append(fix_entry)

    for commit in commits:
        if not isinstance(commit, dict):
            continue
        files = _extract_changed_file_paths(commit.get("changed_files") or [])
        refs = commit.get("issue_references") or []
        linked_issues = []
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            ref_repo = ref.get("repository")
            if target_repository and isinstance(ref_repo, str) and ref_repo.casefold() != target_repository.casefold():
                continue
            num = ref.get("issue_number")
            if num in issue_numbers:
                linked_issues.append(num)

        fix_entry = {
            "source_type": "commit",
            "pr_number": None,
            "commit_sha": commit.get("sha"),
            "fix_date": commit.get("date") or commit.get("authored_at"),
            "merged": True,
            "files": files,
            "linked_issues": sorted(set(linked_issues), key=str),
        }
        if files:
            fix_transactions.append(fix_entry)
        for issue_num in fix_entry["linked_issues"]:
            issue_to_fixes[issue_num].append(fix_entry)

    return {
        "issue_to_fixes": dict(issue_to_fixes),
        "fix_transactions": fix_transactions,
    }


def analyze_hotspots(
    fix_transactions: Sequence[dict[str, Any]],
    issue_to_family: dict[int | str, dict[str, Any]],
    similar_bugs_by_issue: dict[int | str, list[dict[str, Any]]],
    top_n: int = 15,
) -> list[dict[str, Any]]:
    """Rank modified files using B (bug associations), R (recurrence signals), and F (recent activity)."""
    if not fix_transactions:
        return []

    dated_points = [
        parsed
        for tx in fix_transactions
        if (parsed := parse_timestamp(tx.get("fix_date"))) is not None
    ]
    reference_now = max(dated_points) if dated_points else None
    recent_cutoff = (reference_now - timedelta(days=90)) if reference_now else None

    file_stats: dict[str, dict[str, Any]] = {}
    has_any_explicit_bug_links = any(tx.get("linked_issues") for tx in fix_transactions)

    for tx in fix_transactions:
        linked_issues = tx.get("linked_issues") or []
        tx_date = parse_timestamp(tx.get("fix_date"))
        is_recent = bool(recent_cutoff and tx_date and tx_date >= recent_cutoff)

        recurring_families = set()
        similar_hits = 0
        for issue_num in linked_issues:
            if issue_num in issue_to_family:
                recurring_families.add(issue_to_family[issue_num]["family_id"])
            if similar_bugs_by_issue.get(issue_num):
                similar_hits += 1

        for path in tx.get("files") or []:
            stat = file_stats.setdefault(
                path,
                {
                    "file": path,
                    "bug_associations": 0,
                    "total_touches": 0,
                    "recent_touches": 0,
                    "linked_bugs": set(),
                    "linked_prs": set(),
                    "recurring_families": set(),
                    "similar_bug_links": 0,
                    "last_modified_at": None,
                },
            )
            stat["total_touches"] += 1
            stat["bug_associations"] += len(linked_issues) if has_any_explicit_bug_links else 1
            if is_recent:
                stat["recent_touches"] += 1
            stat["linked_bugs"].update(linked_issues)
            if tx.get("pr_number") is not None:
                stat["linked_prs"].add(tx["pr_number"])
            stat["recurring_families"].update(recurring_families)
            stat["similar_bug_links"] += similar_hits
            if tx.get("fix_date") and (
                stat["last_modified_at"] is None or str(tx["fix_date"]) > str(stat["last_modified_at"])
            ):
                stat["last_modified_at"] = tx["fix_date"]

    if not file_stats:
        return []

    raw_rows = []
    for stat in file_stats.values():
        recurrence_raw = len(stat["recurring_families"]) + stat["similar_bug_links"]
        bug_raw = stat["bug_associations"] if stat["bug_associations"] > 0 else stat["total_touches"]
        raw_rows.append((stat, bug_raw, recurrence_raw, stat["recent_touches"]))

    max_bug = max(row[1] for row in raw_rows) or 1
    max_rec = max(row[2] for row in raw_rows)
    max_recent = max(row[3] for row in raw_rows)

    ranked: list[dict[str, Any]] = []
    for stat, bug_raw, rec_raw, recent_raw in raw_rows:
        b_score = _normalize_to_100(bug_raw, max_bug)
        r_score = _normalize_to_100(rec_raw, max_rec)
        f_score = _normalize_to_100(recent_raw, max_recent)
        hotspot_score = calculate_hotspot_score(b_score, r_score, f_score)

        ranked.append(
            {
                "file": stat["file"],
                "hotspot_score": hotspot_score,
                "bug_score": b_score,
                "recurrence_score": r_score,
                "recent_activity_score": f_score,
                "bug_associations": stat["bug_associations"],
                "total_touches": stat["total_touches"],
                "recurrence_signals": rec_raw,
                "recent_touches": recent_raw,
                "recent_activity_level": _activity_level(f_score),
                "linked_bugs": sorted(stat["linked_bugs"], key=str),
                "linked_prs": sorted(stat["linked_prs"]),
                "last_modified_at": stat["last_modified_at"],
                "signal_basis": "explicit_bug_links" if has_any_explicit_bug_links else "fix_history_proxy",
            }
        )

    ranked.sort(
        key=lambda row: (row["hotspot_score"], row["bug_associations"], row["total_touches"], row["file"]),
        reverse=True,
    )
    return ranked[:top_n]


def detect_cofix_patterns(
    fix_transactions: Sequence[dict[str, Any]],
    min_support: float | None = None,
    max_patterns: int = 15,
) -> list[dict[str, Any]]:
    """Mine frequent multi-file co-fix combinations using FP-Growth."""
    transactions = [
        sorted(set(tx.get("files") or []))
        for tx in fix_transactions
        if len(set(tx.get("files") or [])) >= 2
    ]
    if len(transactions) < 2:
        return []

    total_tx = len(transactions)
    effective_min_support = (
        min_support
        if min_support is not None
        else max(2.0 / total_tx, min(0.5, 2.0 / total_tx))
    )
    effective_min_support = max(0.05, min(1.0, effective_min_support))

    encoder = TransactionEncoder()
    encoded = encoder.fit(transactions).transform(transactions)
    df = pd.DataFrame(encoded, columns=encoder.columns_)

    patterns_df = fpgrowth(
        df,
        min_support=effective_min_support,
        use_colnames=True,
        max_len=4,
    )
    if patterns_df.empty:
        return []

    results: list[dict[str, Any]] = []
    for _, row in patterns_df.iterrows():
        files = sorted(str(item) for item in row["itemsets"])
        if len(files) < 2:
            continue
        support = float(row["support"])
        count = int(round(support * total_tx))
        if count < 2:
            continue
        results.append(
            {
                "files": files,
                "count": count,
                "support": round(support, 4),
                "transaction_total": total_tx,
            }
        )

    results.sort(key=lambda item: (item["count"], len(item["files"]), item["support"]), reverse=True)
    return results[:max_patterns]


def analyze_fix_effectiveness_and_recurrence(
    analyzed_issues: Sequence[dict[str, Any]],
    similarity_matrix: np.ndarray,
    issue_to_fixes: dict[int | str, list[dict[str, Any]]],
    issue_to_family: dict[int | str, dict[str, Any]],
    *,
    similarity_threshold: float = 0.55,
) -> dict[str, Any]:
    """Check whether semantically similar bugs appeared after historical fixes."""
    if not analyzed_issues or similarity_matrix.size == 0:
        return {
            "recurrence_observations": [],
            "fix_effectiveness_indicators": [],
            "summary": {
                "analyzed_fixes": 0,
                "possible_recurrences": 0,
                "average_indicator_score": None,
            },
        }

    recurrence_observations: list[dict[str, Any]] = []
    fix_indicators: list[dict[str, Any]] = []

    for idx, issue in enumerate(analyzed_issues):
        issue_num = issue_identifier(issue, idx)
        fixes = issue_to_fixes.get(issue_num) or []
        closed_at = issue.get("closed_at")

        # Determine earliest reliable fix event for this bug.
        dated_fixes = [
            (parse_timestamp(f.get("fix_date")), f)
            for f in fixes
            if parse_timestamp(f.get("fix_date")) is not None
        ]
        if dated_fixes:
            dated_fixes.sort(key=lambda item: item[0])
            fix_dt, primary_fix = dated_fixes[0]
            fix_date_str = primary_fix.get("fix_date")
            pr_number = primary_fix.get("pr_number")
            commit_sha = primary_fix.get("commit_sha")
            fix_files = set(primary_fix.get("files") or [])
        elif closed_at and (parsed_closed := parse_timestamp(closed_at)) is not None:
            fix_dt = parsed_closed
            fix_date_str = closed_at
            pr_number = None
            commit_sha = None
            fix_files = set()
        else:
            continue

        orig_family = issue_to_family.get(issue_num)
        post_fix_matches: list[dict[str, Any]] = []

        for later_idx, later_issue in enumerate(analyzed_issues):
            if later_idx == idx:
                continue
            later_created_str = later_issue.get("created_at") or later_issue.get("source_created_at")
            later_dt = parse_timestamp(later_created_str)
            if later_dt is None or later_dt <= fix_dt:
                continue

            later_num = issue_identifier(later_issue, later_idx)
            sim_score = float(similarity_matrix[idx, later_idx])
            later_family = issue_to_family.get(later_num)
            same_family = bool(
                orig_family and later_family and orig_family["family_id"] == later_family["family_id"]
            )

            if sim_score < similarity_threshold and not same_family:
                continue

            later_files = {
                path
                for lf in (issue_to_fixes.get(later_num) or [])
                for path in (lf.get("files") or [])
            }
            common_files = sorted(fix_files & later_files)

            indicator = (
                "Possible recurrence"
                if (sim_score >= max(0.65, similarity_threshold) or same_family or common_files)
                else "Related follow-up"
            )
            observation = {
                "original_bug_number": issue_num,
                "original_bug_title": issue.get("title") or "Untitled issue",
                "historical_pr_number": pr_number,
                "historical_commit_sha": commit_sha,
                "fix_date": fix_date_str,
                "modified_files": sorted(fix_files),
                "later_similar_bug_number": later_num,
                "later_similar_bug_title": later_issue.get("title") or "Untitled issue",
                "later_reported_date": later_created_str,
                "similarity_score": round(sim_score, 4),
                "same_bug_family": same_family,
                "common_files": common_files,
                "indicator": indicator,
                "observation": (
                    f"A semantically similar issue (#{later_num}) was reported after the historical fix."
                ),
            }
            post_fix_matches.append(observation)
            recurrence_observations.append(observation)

        # Rule-based post-fix indicator (0-100), not a trained ML classifier.
        penalty = sum(
            30 if match["indicator"] == "Possible recurrence" else 15
            for match in post_fix_matches
        )
        indicator_score = max(10.0, float(100 - min(90, penalty)))
        fix_indicators.append(
            {
                "bug_number": issue_num,
                "bug_title": issue.get("title") or "Untitled issue",
                "historical_pr_number": pr_number,
                "fix_date": fix_date_str,
                "modified_files": sorted(fix_files),
                "post_fix_similar_count": len(post_fix_matches),
                "fix_effectiveness_score": round(indicator_score, 1),
                "status": "Possible recurrence observed" if post_fix_matches else "No similar post-fix issues observed",
                "methodology": "rule_based_historical_indicator",
            }
        )

    recurrence_observations.sort(
        key=lambda item: (item["similarity_score"], item["later_reported_date"] or ""),
        reverse=True,
    )
    scores = [item["fix_effectiveness_score"] for item in fix_indicators]
    avg_score = round(sum(scores) / len(scores), 1) if scores else None

    return {
        "recurrence_observations": recurrence_observations,
        "fix_effectiveness_indicators": fix_indicators,
        "summary": {
            "analyzed_fixes": len(fix_indicators),
            "possible_recurrences": sum(
                1 for item in recurrence_observations if item["indicator"] == "Possible recurrence"
            ),
            "average_indicator_score": avg_score,
        },
    }
