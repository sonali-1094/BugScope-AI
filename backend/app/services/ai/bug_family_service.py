"""Bug Family Detection and Bug Evolution Timeline (Screen 4 AI Components 1 & 2)."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Sequence

import numpy as np
from sklearn.cluster import DBSCAN

from app.services.ai.embedding_service import (
    EmbeddingService,
    get_embedding_service,
    issue_identifier,
)

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "when", "after",
    "before", "into", "over", "under", "does", "not", "error", "issue",
    "bug", "fix", "fixed", "fails", "fail", "failing", "unable", "cannot",
    "gets", "getting", "occurs", "occur", "unexpectedly", "unexpected",
    "problem", "problems", "are", "was", "were", "has", "have", "had",
    "its", "but", "can", "will", "should", "could", "would", "page",
})

_WORD_RE = re.compile(r"[a-z0-9]{3,}")


def is_bug_issue(issue: dict[str, Any]) -> bool:
    """Return True if an issue carries a bug-oriented label."""
    labels = issue.get("labels") or []
    return any(
        isinstance(label, str) and label.strip().lower() in {"bug", "type: bug", "kind/bug", "defect"}
        for label in labels
    )


def select_issues_for_clustering(issues: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Prefer bug-labeled issues when available, otherwise analyze all collected issues."""
    bug_labeled = [issue for issue in issues if is_bug_issue(issue)]
    if len(bug_labeled) >= 2:
        return bug_labeled, "bug_labeled"
    return list(issues), "all_issues"


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string or datetime safely as UTC."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _derive_family_name(members: Sequence[dict[str, Any]], index: int) -> str:
    """Derive a concise, human-readable label for a cluster of related bugs."""
    token_counts: Counter[str] = Counter()
    for member in members:
        title = str(member.get("title") or "").lower()
        tokens = {tok for tok in _WORD_RE.findall(title) if tok not in _STOPWORDS}
        token_counts.update(tokens)

    if token_counts:
        top_tokens = [word for word, _ in token_counts.most_common(3)]
        return " ".join(word.capitalize() for word in top_tokens) + " Issues"

    first_title = str(members[0].get("title") or "").strip()
    if first_title:
        return first_title[:50]
    return f"Bug Family {index}"


def detect_bug_families(
    issues: Sequence[dict[str, Any]],
    *,
    similarity_threshold: float = 0.55,
    top_k_similar: int = 5,
    embedding_service: EmbeddingService | None = None,
) -> dict[str, Any]:
    """Cluster semantically related bugs into bug families using Sentence Transformers + DBSCAN.

    Reuses the centralized EmbeddingService (all-MiniLM-L6-v2 + FAISS).
    """
    service = embedding_service or get_embedding_service()
    selected_issues, scope = select_issues_for_clustering(issues)

    if not selected_issues:
        return {
            "scope": scope,
            "analyzed_count": 0,
            "similarity_threshold": similarity_threshold,
            "bug_families": [],
            "similar_bugs_by_issue": {},
            "unclustered_bugs": [],
            "issue_to_family": {},
            "embeddings": np.zeros((0, 384), dtype=np.float32),
            "similarity_matrix": np.zeros((0, 0), dtype=np.float32),
            "analyzed_issues": [],
        }

    embeddings = service.encode_issues(selected_issues)
    sim_matrix = service.similarity_matrix(embeddings)
    similar_by_issue = service.find_similar_pairs(
        selected_issues,
        top_k=top_k_similar,
        min_similarity=max(0.35, similarity_threshold - 0.15),
        embeddings=embeddings,
    )

    if len(selected_issues) == 1:
        only_id = issue_identifier(selected_issues[0], 0)
        return {
            "scope": scope,
            "analyzed_count": 1,
            "similarity_threshold": similarity_threshold,
            "bug_families": [],
            "similar_bugs_by_issue": similar_by_issue,
            "unclustered_bugs": [
                {
                    "issue_number": only_id,
                    "title": selected_issues[0].get("title") or "Untitled issue",
                    "state": selected_issues[0].get("state"),
                    "created_at": selected_issues[0].get("created_at") or selected_issues[0].get("source_created_at"),
                }
            ],
            "issue_to_family": {},
            "embeddings": embeddings,
            "similarity_matrix": sim_matrix,
            "analyzed_issues": selected_issues,
        }

    # DBSCAN with cosine distance (1 - cosine_similarity) finds natural clusters without fixed k.
    distance_matrix = np.clip(1.0 - sim_matrix, 0.0, 2.0)
    np.fill_diagonal(distance_matrix, 0.0)
    eps = max(0.05, min(1.0, 1.0 - similarity_threshold))
    labels = DBSCAN(eps=eps, min_samples=2, metric="precomputed").fit_predict(distance_matrix)

    clusters: dict[int, list[int]] = {}
    unclustered: list[dict[str, Any]] = []
    for idx, cluster_id in enumerate(labels):
        if cluster_id == -1:
            issue = selected_issues[idx]
            unclustered.append(
                {
                    "issue_number": issue_identifier(issue, idx),
                    "title": issue.get("title") or "Untitled issue",
                    "state": issue.get("state"),
                    "created_at": issue.get("created_at") or issue.get("source_created_at"),
                }
            )
        else:
            clusters.setdefault(int(cluster_id), []).append(idx)

    bug_families: list[dict[str, Any]] = []
    issue_to_family: dict[int | str, dict[str, Any]] = {}

    ordered_clusters = sorted(clusters.values(), key=len, reverse=True)
    for family_idx, member_indices in enumerate(ordered_clusters, start=1):
        members = [selected_issues[i] for i in member_indices]
        name = _derive_family_name(members, family_idx)

        # Compute average pairwise intra-family cosine similarity.
        pair_sims = [
            float(sim_matrix[i, j])
            for pos_a, i in enumerate(member_indices)
            for j in member_indices[pos_a + 1 :]
        ]
        avg_similarity = round(sum(pair_sims) / len(pair_sims), 4) if pair_sims else 1.0

        sorted_members = sorted(
            [
                {
                    "issue_number": issue_identifier(selected_issues[i], i),
                    "title": selected_issues[i].get("title") or "Untitled issue",
                    "state": selected_issues[i].get("state"),
                    "labels": selected_issues[i].get("labels") or [],
                    "created_at": selected_issues[i].get("created_at") or selected_issues[i].get("source_created_at"),
                    "closed_at": selected_issues[i].get("closed_at"),
                    "url": selected_issues[i].get("html_url") or selected_issues[i].get("url") or selected_issues[i].get("source_url"),
                }
                for i in member_indices
            ],
            key=lambda item: (item["created_at"] or "", str(item["issue_number"])),
        )

        family_id = f"family-{family_idx}"
        family_record = {
            "family_id": family_id,
            "name": name,
            "bug_count": len(sorted_members),
            "avg_similarity": avg_similarity,
            "first_seen_at": sorted_members[0]["created_at"],
            "last_seen_at": sorted_members[-1]["created_at"],
            "members": sorted_members,
        }
        bug_families.append(family_record)
        for member in sorted_members:
            issue_to_family[member["issue_number"]] = {
                "family_id": family_id,
                "name": name,
                "bug_count": len(sorted_members),
            }

    return {
        "scope": scope,
        "analyzed_count": len(selected_issues),
        "similarity_threshold": similarity_threshold,
        "bug_families": bug_families,
        "similar_bugs_by_issue": similar_by_issue,
        "unclustered_bugs": unclustered,
        "issue_to_family": issue_to_family,
        "embeddings": embeddings,
        "similarity_matrix": sim_matrix,
        "analyzed_issues": selected_issues,
    }


def build_bug_evolution_timeline(
    issues: Sequence[dict[str, Any]],
    pull_requests: Sequence[dict[str, Any]],
    commits: Sequence[dict[str, Any]],
    issue_to_family: dict[int | str, dict[str, Any]] | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Build a chronological timeline of bug reports, pull requests, and commits."""
    events: list[dict[str, Any]] = []
    families = issue_to_family or {}

    for idx, issue in enumerate(issues):
        timestamp = issue.get("created_at") or issue.get("source_created_at")
        if not timestamp:
            continue
        num = issue_identifier(issue, idx)
        family = families.get(num)
        events.append(
            {
                "event_type": "bug_reported" if is_bug_issue(issue) else "issue_reported",
                "timestamp": timestamp,
                "reference": f"#{num}",
                "title": issue.get("title") or "Untitled issue",
                "state": issue.get("state"),
                "family_name": family["name"] if family else None,
                "url": issue.get("html_url") or issue.get("url") or issue.get("source_url"),
            }
        )

    for pr in pull_requests:
        timestamp = pr.get("merged_at") or pr.get("created_at") or pr.get("source_created_at")
        if not timestamp:
            continue
        events.append(
            {
                "event_type": "pr_merged" if pr.get("merged") or pr.get("merged_at") else "pr_opened",
                "timestamp": timestamp,
                "reference": f"PR #{pr.get('number')}",
                "title": pr.get("title") or "Untitled pull request",
                "state": pr.get("state"),
                "family_name": None,
                "url": pr.get("html_url") or pr.get("source_url"),
            }
        )

    for commit in commits:
        timestamp = commit.get("date") or commit.get("authored_at")
        if not timestamp:
            continue
        sha = str(commit.get("sha") or "")[:8]
        first_line = str(commit.get("message") or "Commit").splitlines()[0][:100]
        events.append(
            {
                "event_type": "commit",
                "timestamp": timestamp,
                "reference": sha or "commit",
                "title": first_line,
                "state": None,
                "family_name": None,
                "url": commit.get("html_url") or commit.get("source_url"),
            }
        )

    events.sort(
        key=lambda item: parse_timestamp(item["timestamp"]) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return events[:limit]
