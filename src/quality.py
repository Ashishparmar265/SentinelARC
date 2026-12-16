"""Pure report quality verification helpers reusable in tests and production checks."""

import re
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse

DOI_REGEX = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")
MARKDOWN_LINK_REGEX = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)]*)\)")
FALLBACK_MARKER_REGEX = re.compile(
    r"(fallback|⚠️\s*\*\*Notice:\*\*|deterministic academic survey)",
    re.IGNORECASE,
)


def _normalize_doi(raw: str) -> str:
    cleaned = raw.strip().lower()
    cleaned = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", cleaned)
    return cleaned.rstrip(".,;:)]")


def _extract_source_dois(sources: List[Dict[str, Any]]) -> Set[str]:
    dois: Set[str] = set()
    for src in sources or []:
        if not isinstance(src, dict):
            continue
        for field in ("doi", "url", "paperId"):
            val = src.get(field)
            if isinstance(val, str) and val.strip():
                for m in DOI_REGEX.finditer(val):
                    dois.add(_normalize_doi(m.group(0)))
                if field == "doi" and val.strip().lower().startswith("10."):
                    dois.add(_normalize_doi(val))
    return dois


def _is_valid_http_url(url: str) -> bool:
    u = (url or "").strip()
    if not u or any(ch.isspace() for ch in u):
        return False
    parsed = urlparse(u)
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def validate_report_quality(
    report_markdown: str,
    sources: List[Dict[str, Any]],
    fact_check_results: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Pure validation check for generated SentinelARC research reports.

    Verifies:
      1. Required 5-part survey sections (`## 1.` .. `## 5.`).
      2. Every markdown citation link is a well-formed http(s) URL.
      3. Every cited DOI in the report exists in `sources`.
      4. Either `len(sources) >= 1` or the report is clearly marked as a fallback.
      5. The confidence banner matches `fact_check_results` (including Unverified when None/empty).
    """
    errors: List[str] = []
    text = report_markdown or ""
    sources = sources or []

    # 1. Required sections
    missing_sections = [
        i for i in range(1, 6)
        if not re.search(rf"(?m)^##\s+{i}\.", text)
    ]
    sections_ok = len(missing_sections) == 0
    if not sections_ok:
        errors.append(f"Missing required report sections: {missing_sections}")

    # 2. Well-formed citation URLs
    bad_urls: List[str] = []
    for m in MARKDOWN_LINK_REGEX.finditer(text):
        label, target = m.group(1), m.group(2)
        if not _is_valid_http_url(target):
            bad_urls.append(f"{label} -> {target!r}")
    urls_ok = len(bad_urls) == 0
    if not urls_ok:
        errors.append(f"Malformed citation URL(s): {', '.join(bad_urls)}")

    # 3. Cited DOIs exist in source list
    known_dois = _extract_source_dois(sources)
    missing_dois: List[str] = []
    for m in DOI_REGEX.finditer(text):
        cited = _normalize_doi(m.group(0))
        if cited and cited not in known_dois:
            missing_dois.append(cited)
    dois_ok = len(missing_dois) == 0
    if not dois_ok:
        errors.append(f"Cited DOI(s) absent from sources: {sorted(set(missing_dois))}")

    # 4. Sources >= 1 or fallback marker
    is_fallback = bool(FALLBACK_MARKER_REGEX.search(text))
    sources_ok = len(sources) >= 1 or is_fallback
    if not sources_ok:
        errors.append("Report has 0 sources and is not marked as a fallback report.")

    # 5. Grounding banner matches grounding/fact-check data
    banner_ok = True
    conf_match = re.search(
        r"\*\*(?:Grounding Confidence|Epistemic Confidence):\*\*\s*\*\*([^*]+)\*\*",
        text,
        re.IGNORECASE,
    )
    status_match = re.search(
        r"\*\*(?:Grounding Status|Scientific Status):\*\*.*?\*\*([^*]+)\*\*",
        text,
        re.IGNORECASE,
    )

    summary = (fact_check_results or {}).get("summary", {}) if isinstance(fact_check_results, dict) else {}
    consensus = (fact_check_results or {}).get("consensus", {}) if isinstance(fact_check_results, dict) else {}
    expected_conf = summary.get("overall_confidence")
    expected_status = summary.get("grounding_status") or consensus.get("status") or summary.get("consensus_status")

    if not conf_match:
        banner_ok = False
        errors.append("Missing Grounding Confidence banner.")
    else:
        conf_val_str = conf_match.group(1).strip()
        if not fact_check_results or expected_conf is None:
            if "unverified" not in conf_val_str.lower():
                banner_ok = False
                errors.append(
                    f"Confidence banner '{conf_val_str}' should be 'Unverified' when grounding confidence is None."
                )
            if status_match and "unverified" not in status_match.group(1).lower():
                banner_ok = False
                errors.append(
                    f"Grounding Status '{status_match.group(1)}' does not match UNVERIFIED state."
                )
        else:
            expected_pct = int(round(expected_conf * 100)) if expected_conf <= 1.0 else int(round(expected_conf))
            pct_match = re.search(r"(\d+)\s*%", conf_val_str)
            if not pct_match:
                banner_ok = False
                errors.append(f"Expected percentage in confidence banner, found '{conf_val_str}'.")
            else:
                actual_pct = int(pct_match.group(1))
                if abs(actual_pct - expected_pct) > 1:
                    banner_ok = False
                    errors.append(
                        f"Confidence banner {actual_pct}% does not match grounding score {expected_pct}%."
                    )
            if expected_status and status_match:
                if expected_status.strip().lower() != status_match.group(1).strip().lower():
                    banner_ok = False
                    errors.append(
                        f"Grounding Status '{status_match.group(1)}' does not match '{expected_status}'."
                    )

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "is_fallback": is_fallback,
        "checks": {
            "required_sections": sections_ok,
            "well_formed_urls": urls_ok,
            "cited_dois_in_sources": dois_ok,
            "sources_or_fallback": sources_ok,
            "confidence_banner_matches": banner_ok,
        },
    }
