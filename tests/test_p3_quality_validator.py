"""Part 3: Unit tests for src/quality.py pure report quality validator."""

from src.fallback import build_fallback_report
from src.quality import validate_report_quality


GOOD_SOURCES = [
    {
        "title": "Attention Is All You Need",
        "url": "https://arxiv.org/abs/1706.03762",
        "doi": "10.5555/3295222.3295349",
    }
]

GOOD_FACT_CHECK = {
    "consensus": {"status": "CONSENSUS", "notes": "Corroborated."},
    "summary": {"overall_confidence": 0.87, "entailed_claims": 2, "total_claims": 2},
}

GOOD_REPORT = """# Research Synthesis: Transformers

> [!NOTE]
> ### 🛡️ Scholarly Verification & Scientific Consensus Banner
> - **Scientific Status:** 🟢 **CONSENSUS** — *Corroborated.*
> - **Epistemic Confidence:** **87%** (Calibrated via Crossref DOI registry & Grounded NLI Entailment)
> - **Empirical Verification:** **2/2 assertions entailed**

## 1. 📌 Executive Summary & Key Takeaways
Summary citing [Attention Is All You Need](https://arxiv.org/abs/1706.03762) (DOI: 10.5555/3295222.3295349).

## 2. 🏆 Landmark Papers & Core Foundations
Foundations.

## 3. 📊 Methods Comparison & Proven Benchmarks
Benchmarks.

## 4. ⚖️ Key Debates, Trade-Offs & Disagreements
Debates.

## 5. 🚀 Future Directions & Real-World Challenges
Future.
"""


def test_quality_validator_passes_on_valid_report():
    res = validate_report_quality(GOOD_REPORT, GOOD_SOURCES, GOOD_FACT_CHECK)
    assert res["valid"] is True
    assert res["errors"] == []
    assert all(res["checks"].values())


def test_quality_validator_passes_on_zero_source_fallback_report():
    fb = build_fallback_report("empty topic", [], reason="Search timed out")
    res = validate_report_quality(fb, [], fact_check_results=None)
    assert res["valid"] is True
    assert res["is_fallback"] is True


def test_quality_validator_rejects_missing_sections():
    bad = GOOD_REPORT.replace("## 4. ⚖️ Key Debates, Trade-Offs & Disagreements", "Debates without heading")
    res = validate_report_quality(bad, GOOD_SOURCES, GOOD_FACT_CHECK)
    assert res["valid"] is False
    assert res["checks"]["required_sections"] is False


def test_quality_validator_rejects_malformed_citation_urls():
    bad = GOOD_REPORT.replace("https://arxiv.org/abs/1706.03762", "javascript:alert(1)")
    res = validate_report_quality(bad, GOOD_SOURCES, GOOD_FACT_CHECK)
    assert res["valid"] is False
    assert res["checks"]["well_formed_urls"] is False

    bad_hash = GOOD_REPORT.replace("https://arxiv.org/abs/1706.03762", "#")
    res2 = validate_report_quality(bad_hash, GOOD_SOURCES, GOOD_FACT_CHECK)
    assert res2["valid"] is False
    assert res2["checks"]["well_formed_urls"] is False


def test_quality_validator_rejects_hallucinated_doi():
    bad = GOOD_REPORT.replace("10.5555/3295222.3295349", "10.9999/invented.doi.42")
    res = validate_report_quality(bad, GOOD_SOURCES, GOOD_FACT_CHECK)
    assert res["valid"] is False
    assert res["checks"]["cited_dois_in_sources"] is False


def test_quality_validator_rejects_zero_sources_without_fallback_marker():
    res = validate_report_quality(
        GOOD_REPORT.replace(" (DOI: 10.5555/3295222.3295349)", ""),
        sources=[],
        fact_check_results=GOOD_FACT_CHECK,
    )
    assert res["valid"] is False
    assert res["checks"]["sources_or_fallback"] is False


def test_quality_validator_rejects_mismatched_confidence_banner():
    # Fact-check says 0.42 but banner claims 87%
    low_fc = {
        "consensus": {"status": "CONSENSUS"},
        "summary": {"overall_confidence": 0.42},
    }
    res = validate_report_quality(GOOD_REPORT, GOOD_SOURCES, low_fc)
    assert res["valid"] is False
    assert res["checks"]["confidence_banner_matches"] is False

    # Fact-check is unverified (None) but banner claims 87%
    unverified_fc = {
        "consensus": {"status": "UNVERIFIED"},
        "summary": {"overall_confidence": None},
    }
    res2 = validate_report_quality(GOOD_REPORT, GOOD_SOURCES, unverified_fc)
    assert res2["valid"] is False
    assert res2["checks"]["confidence_banner_matches"] is False
