"""Groq LLM service for natural-language Historical Insights (Screen 4 AI Component 6).

Grounded strictly in the structured results computed by Python analytics.
Falls back to a deterministic evidence-only summary when GROQ_API_KEY is unset.
"""

from __future__ import annotations

import json
import os
from typing import Any

from app.core.logger import get_logger

logger = get_logger(__name__)

DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"

HISTORICAL_INSIGHTS_PROMPT = """You are a software maintenance analysis assistant.

Analyze the supplied historical repository data.

Explain:

1. Important historical bug patterns.
2. Frequently associated files.
3. Previous fix patterns.
4. Possible recurrence observations.
5. Suggested investigation starting points.

Rules:
- Use only the supplied evidence.
- Do not invent bug causes.
- Do not claim a fix failed without evidence.
- Clearly distinguish facts from observations.
- Keep the explanation concise and understandable.

Historical Data:
{historical_data}
"""


def build_groq_evidence_payload(
    repository: str,
    bug_families: list[dict[str, Any]],
    hotspots: list[dict[str, Any]],
    cofix_patterns: list[dict[str, Any]],
    recurrence_observations: list[dict[str, Any]],
    fix_summary: dict[str, Any],
) -> dict[str, Any]:
    """Compact, structured historical evidence payload for Groq summarization."""
    return {
        "repository": repository,
        "bug_families": [
            {
                "name": family["name"],
                "bug_count": family["bug_count"],
                "avg_similarity": family["avg_similarity"],
                "sample_bugs": [
                    f"#{m['issue_number']}: {m['title']}"
                    for m in (family.get("members") or [])[:4]
                ],
            }
            for family in bug_families[:5]
        ],
        "hotspot_files": [
            {
                "file": row["file"],
                "hotspot_score": row["hotspot_score"],
                "bug_associations": row["bug_associations"],
                "recurrence_signals": row["recurrence_signals"],
                "recent_activity_level": row["recent_activity_level"],
            }
            for row in hotspots[:6]
        ],
        "cofix_patterns": [
            {
                "files": pattern["files"],
                "count": pattern["count"],
                "support": pattern["support"],
            }
            for pattern in cofix_patterns[:5]
        ],
        "recurrence_observations": [
            {
                "original_bug": f"#{obs['original_bug_number']}",
                "historical_pr": f"#{obs['historical_pr_number']}" if obs.get("historical_pr_number") else None,
                "later_similar_bug": f"#{obs['later_similar_bug_number']}",
                "similarity_score": obs["similarity_score"],
                "common_files": obs["common_files"],
                "indicator": obs["indicator"],
            }
            for obs in recurrence_observations[:5]
        ],
        "fix_effectiveness_summary": fix_summary,
    }


def _deterministic_fallback_insights(evidence: dict[str, Any], note: str | None = None) -> dict[str, Any]:
    """Generate a concise, evidence-only summary when Groq is unconfigured or unavailable."""
    repo = evidence.get("repository") or "this repository"
    families = evidence.get("bug_families") or []
    hotspots = evidence.get("hotspot_files") or []
    cofix = evidence.get("cofix_patterns") or []
    recurrences = evidence.get("recurrence_observations") or []

    sections: list[str] = []

    if families:
        top_family = families[0]
        sections.append(
            f"Bug Patterns (Fact): Detected {len(families)} bug family cluster(s) in {repo}. "
            f"The largest group is '{top_family['name']}' with {top_family['bug_count']} related issues "
            f"(average cosine similarity {top_family['avg_similarity']})."
        )
    else:
        sections.append(
            f"Bug Patterns (Fact): No multi-bug clusters exceeded the similarity threshold for {repo} "
            "in the collected issues."
        )

    if hotspots:
        top_files = ", ".join(
            f"{row['file']} (score {row['hotspot_score']})"
            for row in hotspots[:3]
        )
        sections.append(f"Hotspot Files (Fact): Highest-ranked maintenance files are {top_files}.")
    else:
        sections.append("Hotspot Files (Fact): No changed-file observations were linked to fixes yet.")

    if cofix:
        pair = cofix[0]
        sections.append(
            f"Co-fix Patterns (Observation): {', '.join(pair['files'])} were modified together in "
            f"{pair['count']} historical fix transaction(s) (support {pair['support']})."
        )

    if recurrences:
        first_rec = recurrences[0]
        pr_text = f" after PR {first_rec['historical_pr']}" if first_rec.get("historical_pr") else ""
        sections.append(
            f"Recurrence Observation: Issue {first_rec['later_similar_bug']} appeared after "
            f"{first_rec['original_bug']}{pr_text} with similarity {first_rec['similarity_score']} "
            f"({first_rec['indicator']})."
        )
    else:
        sections.append(
            "Recurrence Observation: No post-fix semantically similar issues were detected within the analyzed history."
        )

    starting_points = [row["file"] for row in hotspots[:3]]
    if starting_points:
        sections.append(
            "Investigation Starting Points (Suggestion): Review historical pull requests touching "
            + ", ".join(starting_points)
            + " before modifying related behavior."
        )

    return {
        "summary": "\n\n".join(sections),
        "source": "deterministic_fallback",
        "model": None,
        "groq_configured": bool(os.getenv("GROQ_API_KEY", "").strip()),
        "note": note or "GROQ_API_KEY is not set; showing deterministic evidence-only summary.",
    }


def generate_historical_insights(evidence: dict[str, Any]) -> dict[str, Any]:
    """Generate natural-language historical insights using Groq if configured."""
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return _deterministic_fallback_insights(evidence)

    model_name = os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL
    prompt = HISTORICAL_INSIGHTS_PROMPT.format(
        historical_data=json.dumps(evidence, indent=2, default=str)
    )

    try:
        from groq import Groq

        client = Groq(api_key=api_key)
        completion = client.chat.completions.create(
            model=model_name,
            messages=[
                {
                    "role": "system",
                    "content": "You explain historical software maintenance analytics using only provided facts.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=600,
        )
        content = (completion.choices[0].message.content or "").strip()
        if not content:
            return _deterministic_fallback_insights(
                evidence,
                note="Groq returned an empty response; showing deterministic evidence-only summary.",
            )
        return {
            "summary": content,
            "source": "groq",
            "model": model_name,
            "groq_configured": True,
            "note": None,
        }
    except Exception as exc:
        logger.warning("Groq insight generation failed (%s); falling back to evidence summary", type(exc).__name__)
        return _deterministic_fallback_insights(
            evidence,
            note=f"Groq request unavailable ({type(exc).__name__}); showing deterministic evidence-only summary.",
        )
