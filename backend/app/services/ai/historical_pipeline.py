"""End-to-end orchestrator for Screen 4 Historical Intelligence & Screen 3 Semantic Similarity."""

from __future__ import annotations

import os
from typing import Any

import requests

from app.core.logger import get_logger
from app.services.ai.bug_family_service import (
    build_bug_evolution_timeline,
    detect_bug_families,
)
from app.services.ai.embedding_service import (
    EmbeddingService,
    get_embedding_service,
    issue_identifier,
    vector_index_backend,
)
from app.services.ai.groq_insights_service import (
    build_groq_evidence_payload,
    generate_historical_insights,
)
from app.services.ai.historical_analysis_service import (
    analyze_fix_effectiveness_and_recurrence,
    analyze_hotspots,
    build_fix_links,
    detect_cofix_patterns,
)
from app.services.github.relationship_service import extract_issue_references

logger = get_logger(__name__)


def fetch_persisted_history(repository: str) -> tuple[dict[str, Any] | None, str | None]:
    """Fetch persisted repository history from Express PostgreSQL read API if available."""
    base_url = os.getenv("BUGSCOPE_EXPRESS_URL", "http://127.0.0.1:5000").rstrip("/")
    url = f"{base_url}/api/history"
    try:
        response = requests.get(url, params={"repo": repository}, timeout=(2, 10))
        if response.status_code == 404:
            return None, "No persisted PostgreSQL history found for this repository yet."
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            return None, "Express history endpoint returned an unexpected format."
        return payload, None
    except requests.RequestException as exc:
        logger.info("Express PostgreSQL history unavailable (%s); using active analysis if supplied", type(exc).__name__)
        return None, "PostgreSQL history service is currently unavailable; using active session records."


def _merge_by_key(primary: list[dict[str, Any]], secondary: list[dict[str, Any]], key_fn) -> list[dict[str, Any]]:
    merged: dict[Any, dict[str, Any]] = {}
    for item in secondary:
        if isinstance(item, dict):
            key = key_fn(item)
            if key is not None:
                merged[key] = item
    for item in primary:
        if isinstance(item, dict):
            key = key_fn(item)
            if key is not None:
                existing = merged.get(key, {})
                combined = {**existing, **item}
                if not combined.get("embedding") and existing.get("embedding"):
                    combined["embedding"] = existing["embedding"]
                merged[key] = combined
    return list(merged.values())


def resolve_historical_dataset(
    repository: str,
    active_analysis: dict[str, Any] | None = None,
    *,
    use_postgres: bool = True,
) -> dict[str, Any]:
    """Combine persisted PostgreSQL history and active analysis records cleanly."""
    persisted = None
    source_note = None
    if use_postgres:
        persisted, source_note = fetch_persisted_history(repository)

    if persisted and active_analysis:
        issues = _merge_by_key(
            active_analysis.get("issues") or [],
            persisted.get("issues") or [],
            lambda item: item.get("issue_number") or item.get("number"),
        )
        pull_requests = _merge_by_key(
            active_analysis.get("pull_requests") or [],
            persisted.get("pull_requests") or [],
            lambda item: item.get("number"),
        )
        commits = _merge_by_key(
            active_analysis.get("commits") or [],
            persisted.get("commits") or [],
            lambda item: (item.get("sha") or "").lower() or None,
        )
        relationships = _merge_by_key(
            active_analysis.get("relationships") or [],
            persisted.get("relationships") or [],
            lambda item: item.get("pull_request_number"),
        )
        data_source = "postgresql_and_active"
    elif persisted:
        issues = list(persisted.get("issues") or [])
        pull_requests = list(persisted.get("pull_requests") or [])
        commits = list(persisted.get("commits") or [])
        relationships = list(persisted.get("relationships") or [])
        data_source = "postgresql"
    elif active_analysis:
        issues = list(active_analysis.get("issues") or [])
        pull_requests = list(active_analysis.get("pull_requests") or [])
        commits = list(active_analysis.get("commits") or [])
        relationships = list(active_analysis.get("relationships") or [])
        data_source = "active_analysis"
    else:
        raise ValueError(source_note or "No active analysis or persisted history available for this repository.")

    # Ensure explicit closing references are populated on PRs/commits when missing.
    pr_by_num = {
        pr["number"]: pr
        for pr in pull_requests
        if isinstance(pr, dict) and isinstance(pr.get("number"), int)
    }
    for rel in relationships:
        if isinstance(rel, dict) and not rel.get("issue_references"):
            pr_meta = pr_by_num.get(rel.get("pull_request_number"), {})
            refs = extract_issue_references(
                pr_meta.get("description") or pr_meta.get("body"),
                repository,
                "pull_request_description",
            )
            for commit in rel.get("commits") or []:
                if isinstance(commit, dict):
                    refs.extend(
                        extract_issue_references(
                            commit.get("message"),
                            repository,
                            "commit_message",
                            commit.get("commit_sha") or commit.get("sha"),
                        )
                    )
            rel["issue_references"] = refs

    for commit in commits:
        if isinstance(commit, dict) and not commit.get("issue_references"):
            commit["issue_references"] = extract_issue_references(
                commit.get("message"),
                repository,
                "commit_message",
                commit.get("sha"),
            )

    return {
        "repository": repository,
        "data_source": data_source,
        "data_source_note": source_note,
        "issues": issues,
        "pull_requests": pull_requests,
        "commits": commits,
        "relationships": relationships,
    }


def run_similar_bug_search(
    repository: str,
    query_text: str,
    *,
    active_analysis: dict[str, Any] | None = None,
    use_postgres: bool = True,
    top_k: int = 5,
    min_similarity: float = 0.35,
    embedding_service: EmbeddingService | None = None,
) -> dict[str, Any]:
    """Run centralized SentenceTransformer + FAISS semantic similarity search."""
    dataset = resolve_historical_dataset(
        repository,
        active_analysis,
        use_postgres=use_postgres,
    )
    service = embedding_service or get_embedding_service()
    matches = service.find_similar_for_query(
        query_text,
        dataset["issues"],
        top_k=top_k,
        min_similarity=min_similarity,
    )
    return {
        "repository": repository,
        "query": query_text,
        "model": service.model_name,
        "data_source": dataset["data_source"],
        "total_issues_indexed": len(dataset["issues"]),
        "matches": matches,
    }


def run_historical_intelligence(
    repository: str,
    *,
    active_analysis: dict[str, Any] | None = None,
    use_postgres: bool = True,
    similarity_threshold: float = 0.55,
    top_k_similar: int = 5,
    embedding_service: EmbeddingService | None = None,
) -> dict[str, Any]:
    """Execute the full Screen 4 Historical Intelligence pipeline."""
    dataset = resolve_historical_dataset(
        repository,
        active_analysis,
        use_postgres=use_postgres,
    )
    issues = dataset["issues"]
    pull_requests = dataset["pull_requests"]
    commits = dataset["commits"]
    relationships = dataset["relationships"]

    family_result = detect_bug_families(
        issues,
        similarity_threshold=similarity_threshold,
        top_k_similar=top_k_similar,
        embedding_service=embedding_service,
    )

    timeline = build_bug_evolution_timeline(
        issues,
        pull_requests,
        commits,
        issue_to_family=family_result["issue_to_family"],
    )

    fix_links = build_fix_links(
        issues,
        pull_requests,
        commits,
        relationships,
        target_repository=repository,
    )

    hotspots = analyze_hotspots(
        fix_links["fix_transactions"],
        family_result["issue_to_family"],
        family_result["similar_bugs_by_issue"],
    )

    cofix_patterns = detect_cofix_patterns(fix_links["fix_transactions"])

    effectiveness = analyze_fix_effectiveness_and_recurrence(
        family_result["analyzed_issues"],
        family_result["similarity_matrix"],
        fix_links["issue_to_fixes"],
        family_result["issue_to_family"],
        similarity_threshold=similarity_threshold,
    )

    evidence_payload = build_groq_evidence_payload(
        repository=repository,
        bug_families=family_result["bug_families"],
        hotspots=hotspots,
        cofix_patterns=cofix_patterns,
        recurrence_observations=effectiveness["recurrence_observations"],
        fix_summary=effectiveness["summary"],
    )
    ai_insights = generate_historical_insights(evidence_payload)

    analyzed_issues = family_result["analyzed_issues"]
    similar_preview = [
        {
            "issue_number": issue_identifier(issue, idx),
            "title": issue.get("title") or "Untitled issue",
            "state": issue.get("state"),
            "family": family_result["issue_to_family"].get(issue_identifier(issue, idx)),
            "similar_bugs": family_result["similar_bugs_by_issue"].get(issue_identifier(issue, idx), []),
        }
        for idx, issue in enumerate(analyzed_issues)
        if family_result["similar_bugs_by_issue"].get(issue_identifier(issue, idx))
    ][:20]

    return {
        "repository": repository,
        "data_source": dataset["data_source"],
        "data_source_note": dataset["data_source_note"],
        "summary": {
            "issues_analyzed": family_result["analyzed_count"],
            "clustering_scope": family_result["scope"],
            "bug_families_count": len(family_result["bug_families"]),
            "hotspot_files_count": len(hotspots),
            "cofix_patterns_count": len(cofix_patterns),
            "recurrence_observations_count": len(effectiveness["recurrence_observations"]),
            "possible_recurrences_count": effectiveness["summary"]["possible_recurrences"],
            "average_fix_indicator": effectiveness["summary"]["average_indicator_score"],
            "timeline_events_count": len(timeline),
        },
        "ai_insights": ai_insights,
        "bug_families": family_result["bug_families"],
        "unclustered_bugs": family_result["unclustered_bugs"],
        "similar_bug_links": similar_preview,
        "hotspots": hotspots,
        "cofix_patterns": cofix_patterns,
        "recurrence_observations": effectiveness["recurrence_observations"],
        "fix_effectiveness_indicators": effectiveness["fix_effectiveness_indicators"],
        "timeline": timeline,
        "technology_metadata": {
            "embedding_model": (embedding_service or get_embedding_service()).model_name,
            "vector_index": vector_index_backend(),
            "clustering_algorithm": "DBSCAN (cosine metric)",
            "cofix_algorithm": "FP-Growth (mlxtend)",
            "hotspot_weights": {"bug_associations": 0.5, "recurrence_signals": 0.3, "recent_activity": 0.2},
            "insights_provider": ai_insights["source"],
        },
    }
