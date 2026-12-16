"""Shared fallback report builder reused by SynthesisAgent and Orchestrator."""

from typing import Any, Dict, List, Optional


def _is_http_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    lower = url.strip().lower()
    return lower.startswith("http://") or lower.startswith("https://")


def build_fallback_report(
    query: str,
    sources: List[Dict[str, Any]],
    reason: Optional[str] = None,
) -> str:
    """Build a deterministic 5-part fallback literature survey from available sources."""
    notice = reason or "LLM synthesis endpoints temporarily reached capacity."
    lines = [
        f"# Research Synthesis: {query}\n\n",
        f"> ⚠️ **Notice:** {notice} Generated via SentinelARC Deterministic Academic Survey Fallback.\n",
        "> - **Grounding Status:** ⚪ **UNVERIFIED** — *Fallback report compiled without synthesis or grounding check.*\n",
        "> - **Grounding Confidence:** **Unverified**\n",
        "> - **Claim Verdicts:** **0 supported** | **0 unsupported** | **0 contradicted**\n\n",
        "## 1. 📌 Executive Summary & Key Takeaways\n",
        f"This fallback report compiles available evidence collected for **{query}** across indexed scholarly databases.\n\n",
        "## 2. 🏆 Landmark Papers & Core Foundations\n",
    ]
    anchors = [s for s in sources if s.get("is_anchor")]
    if anchors:
        for a in anchors:
            title = a.get("title", "Seminal Paper")
            url = a.get("url", "")
            cite = f"[{title}]({url})" if _is_http_url(url) else f"**{title}**"
            lines.append(f"- **{cite}** [🏆 SEMINAL ANCHOR]: {(a.get('abstract') or '')[:400]}...\n\n")
    else:
        lines.append("Foundational paradigms established in the collected literature below.\n\n")

    lines.append("## 3. 📊 Methods Comparison & Proven Benchmarks\n")
    if sources:
        for idx, s in enumerate(sources):
            title = s.get("title", f"Source {idx+1}")
            url = s.get("url", "")
            cite = f"[{title}]({url})" if _is_http_url(url) else title
            text = (s.get("content") or s.get("abstract") or "No abstract/content available.")[:600]
            lines.append(f"### {idx+1}. {cite}\n{text}\n\n")
    else:
        lines.append("No sources were collected before the workflow terminated.\n\n")

    lines.append("## 4. ⚖️ Key Debates, Trade-Offs & Disagreements\n")
    lines.append("Automated cross-paper debate analysis was not completed for this fallback report.\n\n")
    lines.append("## 5. 🚀 Future Directions & Real-World Challenges\n")
    lines.append("Re-run the query when upstream services are healthy for full multi-source synthesis.\n\n")
    return "".join(lines)
