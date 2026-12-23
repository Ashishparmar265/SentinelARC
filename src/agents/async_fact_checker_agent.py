"""
Async Grounding Check Agent (formerly Fact Checker Agent)

Performs a post-synthesis Report Grounding Check:
1. Splits the synthesized report into individual claim sentences.
2. Identifies inline markdown citations [Title](URL) vs uncited claims (status "unsupported", shown as
   "uncited" in the banner: no evidence was linked, so nothing could be checked). Cited claims that
   could not be checked (source text unavailable, or beyond the per-report NLI budget) are "unchecked",
   never "unsupported", so the banner does not penalise a citation nobody looked at.
3. Checks each cited claim via Natural Language Inference (ENTAILMENT / NEUTRAL / CONTRADICTION)
   against ONLY the text of the source it cites, plus quantitative number anchoring.
4. Produces per-claim verdicts, an honest summary (supported / unsupported / contradicted counts,
   with confidence=None when nothing could be checked), and inserts the Report Grounding Check
   banner into the report.
"""

import asyncio
import hashlib
import logging
import os
import re
import sqlite3
from contextlib import closing
from typing import Any

import requests

from ..database import get_cache_ttl_hours, get_sqlite_path, is_cache_fresh, utc_timestamp_str
from ..protocols.acp_schema import (
    ACPMessage,
    ACPMsgType,
    DataSubmitPayload,
    StatusUpdatePayload,
    TaskAssignPayload,
    ValidationRequestPayload,
    ValidationResponsePayload,
)
from .async_base_agent import AsyncBaseAgent, get_scholarly_user_agent

logger = logging.getLogger(__name__)

INLINE_CITATION_RE = re.compile(r"(?<!!)\[([^\]]+)\]\((https?://[^)\s]+)\)")
MAX_NLI_CHECKS_PER_REPORT = 12
PREMISE_MAX_CHARS = 1500  # matches the CITED SOURCE TEXT budget in the NLI prompt
PREMISE_WINDOW_CHARS = 600
PREMISE_TOP_WINDOWS = 3
_STOPWORDS = frozenset(
    "a an and are as at be been by can for from has have in into is it its of on or that the their this "
    "to was were which with while these those than such also more most other over under between both".split()
)


def _content_tokens(text: str) -> set[str]:
    """Lower-cased content words (len >= 3, no stopwords) and numbers, for passage relevance scoring."""
    tokens = re.findall(r"[a-z][a-z0-9\-]{2,}|\d+(?:\.\d+)?", (text or "").lower())
    return {t for t in tokens if t not in _STOPWORDS}


def _normalize_url(url: Any) -> str:
    if not url or not isinstance(url, str):
        return ""
    cleaned = url.strip().rstrip("/")
    cleaned = re.sub(r"^https?://", "", cleaned, flags=re.IGNORECASE)
    return cleaned.lower()


def _normalize_title_key(title: Any) -> str:
    if not title or not isinstance(title, str):
        return ""
    return " ".join(re.sub(r"[^\w\s]", "", title.lower()).split())


def extract_report_claims(report_content: str) -> list[dict[str, Any]]:
    """
    Split a synthesized markdown report into candidate claim sentences,
    identifying inline [Title](URL) citations on each sentence.
    """
    if not report_content or not report_content.strip():
        return []

    claims: list[dict[str, Any]] = []
    in_code_block = False

    # Protect markdown links from sentence splitting inside URLs or titles containing punctuation
    link_placeholders: dict[str, tuple[str, str]] = {}

    def _protect_links(line: str) -> str:
        def _repl(match: re.Match) -> str:
            token = f"__CITE_LINK_{len(link_placeholders)}__"
            link_placeholders[token] = (match.group(1).strip(), match.group(2).strip())
            return token

        return INLINE_CITATION_RE.sub(_repl, line)

    def _restore_links(text: str) -> str:
        restored = text
        for token, (title, url) in link_placeholders.items():
            restored = restored.replace(token, f"[{title}]({url})")
        return restored

    prose_lines: list[str] = []
    for raw_line in report_content.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block or not stripped:
            continue
        # Skip markdown headings, blockquote banners, table rows, horizontal rules
        if (
            stripped.startswith("#")
            or stripped.startswith(">")
            or stripped.startswith("|")
            or re.fullmatch(r"[-*_]{3,}", stripped)
        ):
            continue
        # Strip leading list bullets/numbers
        cleaned_line = re.sub(r"^(?:[-*•]+|\d+\.)\s+", "", stripped)
        if cleaned_line:
            prose_lines.append(_protect_links(cleaned_line))

    for block in prose_lines:
        # Protect common scholarly abbreviations from naive period splitting
        protected = block
        for abbr in ("et al.", "e.g.", "i.e.", "Fig.", "vs.", "Dr.", "Prof."):
            protected = protected.replace(abbr, abbr.replace(".", "<DOT>"))

        sentences = re.split(r"(?<!\d)(?<=[.!?])\s+", protected)
        for sent in sentences:
            sent_restored = _restore_links(sent.replace("<DOT>", ".")).strip()
            # Ignore short fragments or pure citation lists without claim text
            plain_words = re.sub(r"__CITE_LINK_\d+__", "", sent)
            plain_words = re.sub(r"[^A-Za-z0-9\s]", " ", plain_words).split()
            if len(sent_restored) < 20 or len(plain_words) < 4:
                continue

            citations = [
                (m.group(1).strip(), m.group(2).strip())
                for m in INLINE_CITATION_RE.finditer(sent_restored)
            ]
            claims.append(
                {
                    "claim": sent_restored,
                    "citations": citations,
                    "has_citation": len(citations) > 0,
                }
            )

    return claims


def build_grounding_banner(grounding_results: dict[str, Any] | None) -> str:
    """Build the Report Grounding Check markdown banner from grounding_check_results."""
    if not grounding_results or not isinstance(grounding_results, dict):
        return (
            "> [!NOTE]\n"
            "> ### 🛡️ Report Grounding Check\n"
            "> - **Grounding Status:** ⚪ **UNVERIFIED** — *No cited claims were verified against source text.*\n"
            "> - **Grounding Confidence:** **Unverified** (No checkable citations evaluated)\n"
            "> - **Claim Verdicts:** **0 supported** | **0 uncited** | **0 contradicted**\n\n"
        )

    summary = grounding_results.get("summary", {})
    claims = grounding_results.get("claims_processed", [])

    conf = summary.get("overall_confidence")
    supported = summary.get("supported_claims", 0)
    unsupported = summary.get("unsupported_claims", 0)
    contradicted = summary.get("contradicted_claims", 0)
    neutral = summary.get("neutral_claims", 0)
    unchecked = summary.get("unchecked_claims", 0)
    checked = summary.get("checked_claims", supported + contradicted + neutral)
    total = summary.get("total_claims", checked + unsupported + unchecked)
    status = str(summary.get("grounding_status") or "UNVERIFIED").upper()

    if conf is None or checked == 0:
        return (
            "> [!NOTE]\n"
            "> ### 🛡️ Report Grounding Check\n"
            "> - **Grounding Status:** ⚪ **UNVERIFIED** — "
            "*No cited claims could be checked against retrieved source text.*\n"
            "> - **Grounding Confidence:** **Unverified** (0 cited claims verified)\n"
            f"> - **Claim Verdicts:** **{supported} supported** | "
            f"**{unsupported} uncited** | **{contradicted} contradicted** "
            f"({neutral} neutral; {unchecked} cited but unchecked; {checked}/{total} claims checked)\n\n"
        )

    conf_pct = int(round(conf * 100)) if conf <= 1.0 else int(round(conf))
    raw_support_rate = summary.get("support_rate")
    if raw_support_rate is None and checked > 0:
        raw_support_rate = supported / checked
    support_pct = (
        int(round(raw_support_rate * 100))
        if raw_support_rate is not None and raw_support_rate <= 1.0
        else int(round(raw_support_rate or 0))
    )

    if contradicted > 0 or status == "CONTRADICTIONS DETECTED":
        icon = "🟠"
    elif status == "NOT GROUNDED":
        icon = "🔴"
    elif status == "GROUNDED":
        icon = "🟢"
    else:
        icon = "🔵"

    status_note = (
        f"*Cited claims were evaluated via NLI, but 0 of {checked} were entailed by their cited source.*"
        if status == "NOT GROUNDED"
        else "*Each cited sentence checked via NLI against its cited source text.*"
    )

    lines = [
        "> [!NOTE]",
        "> ### 🛡️ Report Grounding Check",
        f"> - **Grounding Status:** {icon} **{status}** — {status_note}",
        f"> - **Support Rate:** {support_pct}% of checked claims entailed by their cited source "
        f"({supported}/{checked})",
        f"> - **Grounding Confidence:** **{conf_pct}%** (mean NLI confidence across {checked} cited claim(s))",
        f"> - **Claim Verdicts:** **{supported} supported** | "
        f"**{unsupported} uncited** | **{contradicted} contradicted** "
        f"({neutral} neutral; {unchecked} cited but unchecked; {checked}/{total} claims checked)",
    ]

    contradicted_items = [c for c in claims if c.get("status") == "contradicted"]
    if contradicted_items:
        lines.append("> - **Flagged Contradictions:**")
        for c in contradicted_items[:3]:
            claim_preview = (c.get("claim") or "")[:140]
            src_title = c.get("cited_title") or "cited source"
            lines.append(f">   * `{src_title}`: {claim_preview}")

    return "\n".join(lines) + "\n\n"


def inject_grounding_banner(report_content: str, banner: str) -> str:
    """Insert or replace the top Report Grounding Check banner in a markdown report."""
    text = report_content or ""
    # Strip any existing callout banner immediately following the top H1 heading
    banner_re = re.compile(
        r"(?ms)^(# [^\n]+\n\n)(?:> \[!NOTE\]\n(?:>.*\n)+\n*)?"
    )
    if text.startswith("# ") and banner_re.match(text):
        return banner_re.sub(lambda m: m.group(1) + banner, text, count=1)
    if text.startswith("# "):
        first_nl = text.find("\n")
        return text[: first_nl + 1] + "\n" + banner + text[first_nl + 1 :].lstrip("\n")
    return banner + text


class AsyncFactCheckerAgent(AsyncBaseAgent):
    """
    Asynchronous agent that performs post-synthesis Report Grounding Checks
    against cited source texts and Crossref DOI metadata.
    """

    def __init__(self, agent_id: str, message_bus, mcp_servers: dict[str, str] | None = None):
        super().__init__(agent_id, message_bus, mcp_servers or {})
        self.orchestrator_id = "orchestrator"
        self._init_fact_cache()
        logger.info(f"[{self.agent_id}] Async Grounding Check Agent initialized (Post-Synthesis NLI + Crossref + Groq)")

    def _init_fact_cache(self):
        """Initialize SQLite fact-check cache table."""
        try:
            db_path = get_sqlite_path()
            with closing(sqlite3.connect(db_path, timeout=10.0)) as conn, conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS fact_check_cache (
                        claim_hash TEXT PRIMARY KEY,
                        claim TEXT,
                        premise_snippet TEXT,
                        nli_verdict TEXT,
                        nli_confidence REAL,
                        numerical_match INTEGER,
                        grounding_quote TEXT,
                        epistemic_score REAL,
                        reasoning TEXT,
                        cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                conn.commit()
        except Exception as e:
            logger.warning(f"[{self.agent_id}] Could not initialize fact_check_cache table: {e}")

    def _check_fact_cache(self, claim_hash: str) -> dict[str, Any] | None:
        """Look up existing verification in SQLite cache enforcing TTL."""
        try:
            with closing(sqlite3.connect(get_sqlite_path(), timeout=5.0)) as conn, conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT nli_verdict, nli_confidence, numerical_match, grounding_quote, "
                    "epistemic_score, reasoning, cached_at FROM fact_check_cache WHERE claim_hash = ?",
                    (claim_hash,),
                )
                row = cursor.fetchone()
                if row:
                    ttl_hours = get_cache_ttl_hours("FACT_CACHE_TTL_HOURS", 24.0)
                    if is_cache_fresh(row[6], ttl_hours) and row[0]:
                        return {
                            "nli_verdict": row[0],
                            "nli_confidence": row[1],
                            "numerical_match": bool(row[2]),
                            "grounding_quote": row[3],
                            "epistemic_score": row[4],
                            "reasoning": (row[5] or "") + " (from local grounding cache)",
                        }
                    conn.execute("DELETE FROM fact_check_cache WHERE claim_hash = ?", (claim_hash,))
                    conn.commit()
        except Exception as e:
            logger.debug(f"[{self.agent_id}] Cache lookup error: {e}")
        return None

    def _save_fact_cache(self, claim_hash: str, claim: str, premise: str, res: dict[str, Any]):
        """Save verified non-fallback claim result to SQLite cache."""
        if not res or res.get("is_fallback") or not res.get("nli_verdict"):
            return
        try:
            with closing(sqlite3.connect(get_sqlite_path(), timeout=5.0)) as conn, conn:
                conn.execute(
                    """INSERT OR REPLACE INTO fact_check_cache
                       (claim_hash, claim, premise_snippet, nli_verdict, nli_confidence,
                        numerical_match, grounding_quote, epistemic_score, reasoning, cached_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        claim_hash,
                        claim[:300],
                        premise[:500],
                        res.get("nli_verdict", "NEUTRAL"),
                        res.get("nli_confidence", 0.8),
                        1 if res.get("numerical_match", True) else 0,
                        res.get("grounding_quote", ""),
                        res.get("epistemic_score", 0.8),
                        res.get("reasoning", ""),
                        utc_timestamp_str(),
                    ),
                )
                conn.commit()
        except Exception as e:
            logger.debug(f"[{self.agent_id}] Cache save error: {e}")

    async def handle_message(self, message: ACPMessage):
        """Handle incoming ACP messages."""
        try:
            if message.msg_type == ACPMsgType.TASK_ASSIGN:
                await self._handle_task_assignment(message)
            elif message.msg_type == ACPMsgType.VALIDATION_REQUEST:
                await self._handle_validation_request(message)
            else:
                logger.warning(f"[{self.agent_id}] Unhandled message type: {message.msg_type.value}")
        except Exception as e:
            logger.error(f"[{self.agent_id}] Error handling message: {e}", exc_info=True)

    async def _handle_task_assignment(self, message: ACPMessage):
        """Handle report grounding check task assignments."""
        try:
            payload = TaskAssignPayload(**message.payload)
            if payload.task_type in ("grounding_check", "fact_check"):
                await self._perform_grounding_check(payload.task_data)
            else:
                logger.warning(f"[{self.agent_id}] Unknown task type: {payload.task_type}")
        except Exception as e:
            task_id = None
            try:
                task_id = message.payload.get("task_data", {}).get("task_id")
            except Exception:
                pass
            logger.error(f"[{self.agent_id}] Error in task assignment: {e}", exc_info=True)
            await self._send_error_status(str(e), task_id)

    async def _handle_validation_request(self, message: ACPMessage):
        """Handle direct validation requests from other agents."""
        try:
            payload = ValidationRequestPayload(**message.payload)
            sender_id = message.sender_id

            logger.info(f"[{self.agent_id}] Validation request from {sender_id}: '{payload.claim}'")
            premise = payload.evidence or ""
            if not premise.strip():
                response_message = self.create_message(
                    receiver_id=sender_id,
                    msg_type=ACPMsgType.VALIDATION_RESPONSE,
                    payload=ValidationResponsePayload(
                        is_valid=False,
                        confidence=0.0,
                        evidence="No source evidence provided for validation.",
                        source=self.agent_id,
                    ).model_dump(),
                )
                await self.send_message(response_message)
                return

            nli_result = await self._validate_nli_async(premise, payload.claim)
            is_valid = nli_result.get("nli_verdict") == "ENTAILMENT"
            confidence = float(nli_result.get("nli_confidence", 0.0))
            evidence = nli_result.get("grounding_quote") or nli_result.get("reasoning", "")

            response_message = self.create_message(
                receiver_id=sender_id,
                msg_type=ACPMsgType.VALIDATION_RESPONSE,
                payload=ValidationResponsePayload(
                    is_valid=is_valid,
                    confidence=confidence,
                    evidence=evidence,
                    source=self.agent_id,
                ).model_dump(),
            )
            await self.send_message(response_message)
        except Exception as e:
            logger.error(f"[{self.agent_id}] Error handling validation request: {e}")

    @staticmethod
    def _build_source_lookup(
        sources: list[dict[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Build URL and title lookup maps from extracted/search sources."""
        by_url: dict[str, dict[str, Any]] = {}
        by_title: dict[str, dict[str, Any]] = {}

        for src in sources or []:
            if not isinstance(src, dict):
                continue
            for key in ("url", "pdf_url"):
                norm = _normalize_url(src.get(key))
                if norm:
                    by_url.setdefault(norm, src)
            oa = src.get("openAccessPdf")
            if isinstance(oa, dict):
                norm_oa = _normalize_url(oa.get("url"))
                if norm_oa:
                    by_url.setdefault(norm_oa, src)
            doi = src.get("doi")
            if isinstance(doi, str) and doi.strip():
                clean_doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi.strip(), flags=re.IGNORECASE)
                by_url.setdefault(_normalize_url(f"https://doi.org/{clean_doi}"), src)

            t_key = _normalize_title_key(src.get("title"))
            if t_key:
                by_title.setdefault(t_key, src)

        return by_url, by_title

    @staticmethod
    def _get_source_premise_text(source: dict[str, Any], claim: str = "", max_chars: int = PREMISE_MAX_CHARS) -> str:
        """
        Select the source passages most relevant to `claim` for grounding NLI.

        Full-text sources are 30-60k characters; the first ~2k are usually a title page or table of contents,
        so taking a prefix leaves the NLI model with nothing to judge. Instead the full text is split into
        overlapping windows, each scored by overlap with the claim's content words (numbers weigh more), and
        the best windows are returned in document order. Falls back to the abstract when nothing matches.
        """
        text = (source.get("content") or "").strip()
        abstract = (source.get("abstract") or (source.get("sections") or {}).get("abstract") or "").strip()
        if not text:
            text = abstract
        if not text:
            return ""
        if len(text) <= max_chars:
            return text

        claim_tokens = _content_tokens(claim)
        if not claim_tokens:
            return (abstract or text)[:max_chars]

        window, step = PREMISE_WINDOW_CHARS, PREMISE_WINDOW_CHARS // 2
        scored: list[tuple[float, int]] = []
        for start in range(0, max(1, len(text) - window // 2), step):
            chunk_tokens = _content_tokens(text[start:start + window])
            overlap = claim_tokens & chunk_tokens
            if not overlap:
                continue
            score = sum(2.0 if t.replace(".", "").isdigit() else 1.0 for t in overlap)
            scored.append((score, start))

        if not scored:
            return (abstract or text)[:max_chars]

        per_window = max_chars // PREMISE_TOP_WINDOWS
        best = sorted(sorted(scored, reverse=True)[:PREMISE_TOP_WINDOWS], key=lambda x: x[1])
        passages: list[str] = []
        last_end = -1
        for _, start in best:
            if start < last_end:  # overlapping windows: continue from where the previous passage ended
                start = last_end
            passages.append(text[start:start + per_window].strip())
            last_end = start + per_window
        return "\n...\n".join(p for p in passages if p)[:max_chars]

    async def _perform_grounding_check(self, task_data: dict[str, Any]):
        """
        Check synthesized report claims against the sources they cite.
        Uncited claims are marked 'unsupported'; cited claims are checked via NLI against their cited source.
        """
        task_id = task_data.get("task_id", "unknown")
        report_content = task_data.get("report_content", "") or ""
        sources = task_data.get("sources", []) or task_data.get("items", []) or []

        logger.info(f"[{self.agent_id}] 🔍 Initiating Report Grounding Check (Task: {task_id})...")
        await self._send_status_update("grounding_check_started", 10.0, task_id)

        # Verify DOIs concurrently via Crossref for metadata completeness
        doi_verification_map: dict[str, bool] = {}
        unique_dois: list[str] = []
        seen_dois: set[str] = set()
        for s in sources[:8]:
            doi = s.get("doi") if isinstance(s, dict) else None
            if doi and re.match(r"^10\.\d{4,9}/", doi.strip()):
                clean_doi = doi.strip()
                if clean_doi not in seen_dois:
                    seen_dois.add(clean_doi)
                    unique_dois.append(clean_doi)

        if unique_dois:
            verify_results = await asyncio.gather(
                *(self._verify_doi_crossref_async(d) for d in unique_dois),
                return_exceptions=True,
            )
            for clean_doi, res in zip(unique_dois, verify_results, strict=True):
                doi_verification_map[clean_doi] = False if isinstance(res, BaseException) else bool(res)

        claims = extract_report_claims(report_content)
        by_url, by_title = self._build_source_lookup(sources)

        cited_tasks_meta: list[tuple[int, dict[str, Any], str, str, dict[str, Any], str]] = []
        claim_verdicts: list[dict[str, Any] | None] = [None] * len(claims)

        nli_scheduled = 0
        for idx, item in enumerate(claims):
            claim_text = item["claim"]
            citations = item["citations"]

            if not citations:
                claim_verdicts[idx] = {
                    "claim_index": idx + 1,
                    "claim": claim_text,
                    "cited_title": None,
                    "cited_url": None,
                    "verdict": "UNSUPPORTED",
                    "status": "unsupported",
                    "nli_confidence": None,
                    "numerical_match": True,
                    "grounding_quote": "",
                    "reasoning": "Claim carries no inline citation [Title](URL).",
                }
                continue

            # Resolve the first citation whose source exists with usable text
            matched_src = None
            matched_title, matched_url = citations[0]
            for c_title, c_url in citations:
                cand = by_url.get(_normalize_url(c_url)) or by_title.get(_normalize_title_key(c_title))
                if cand is not None:
                    matched_src = cand
                    matched_title, matched_url = c_title, c_url
                    break

            premise_text = self._get_source_premise_text(matched_src, claim_text) if matched_src else ""
            if not matched_src or len(premise_text.strip()) < 20:
                claim_verdicts[idx] = {
                    "claim_index": idx + 1,
                    "claim": claim_text,
                    "cited_title": matched_title,
                    "cited_url": matched_url,
                    "verdict": "UNCHECKED",
                    "status": "unchecked",
                    "nli_confidence": None,
                    "numerical_match": None,
                    "grounding_quote": "",
                    "reasoning": "Cited source text was unavailable for grounding check.",
                }
                continue

            if nli_scheduled >= MAX_NLI_CHECKS_PER_REPORT:
                # Beyond NLI check budget; do not pretend it was checked
                claim_verdicts[idx] = {
                    "claim_index": idx + 1,
                    "claim": claim_text,
                    "cited_title": matched_title,
                    "cited_url": matched_url,
                    "verdict": "UNCHECKED",
                    "status": "unchecked",
                    "nli_confidence": None,
                    "numerical_match": None,
                    "grounding_quote": "",
                    "reasoning": "Skipped due to per-report NLI check limit.",
                }
                continue

            nli_scheduled += 1
            cited_tasks_meta.append((idx, item, matched_title, matched_url, matched_src, premise_text))

        if cited_tasks_meta:
            await self._send_status_update("checking_cited_claims", 40.0, task_id)
            semaphore = asyncio.Semaphore(4)

            async def _check_one(meta_tuple):
                idx, item, c_title, c_url, src_obj, premise = meta_tuple
                claim_text = item["claim"]
                async with semaphore:
                    nli_eval = await self._validate_nli_async(
                        premise,
                        claim_text,
                        benchmarks=src_obj.get("numerical_benchmarks") or [],
                    )
                    verdict = nli_eval.get("nli_verdict", "NEUTRAL")
                    raw_conf = float(nli_eval.get("nli_confidence", 0.5))
                    if verdict == "ENTAILMENT":
                        status = "supported"
                        score = raw_conf
                    elif verdict == "CONTRADICTION":
                        status = "contradicted"
                        score = min(0.25, raw_conf)
                    else:
                        status = "neutral"
                        score = min(0.50, raw_conf)

                    if not nli_eval.get("numerical_match", True):
                        score = max(0.0, score - 0.15)

                    return idx, {
                        "claim_index": idx + 1,
                        "claim": claim_text,
                        "cited_title": c_title,
                        "cited_url": c_url,
                        "doi": src_obj.get("doi", ""),
                        "verdict": verdict,
                        "status": status,
                        "is_valid": verdict == "ENTAILMENT",
                        "nli_confidence": round(score, 2),
                        "numerical_match": nli_eval.get("numerical_match", True),
                        "grounding_quote": nli_eval.get("grounding_quote", ""),
                        "reasoning": nli_eval.get("reasoning", ""),
                    }

            checked_results = await asyncio.gather(*[_check_one(m) for m in cited_tasks_meta])
            for idx, entry in checked_results:
                claim_verdicts[idx] = entry

        final_verdicts = [v for v in claim_verdicts if v is not None]
        supported_count = sum(1 for v in final_verdicts if v["status"] == "supported")
        unsupported_count = sum(1 for v in final_verdicts if v["status"] == "unsupported")
        contradicted_count = sum(1 for v in final_verdicts if v["status"] == "contradicted")
        neutral_count = sum(1 for v in final_verdicts if v["status"] == "neutral")
        unchecked_count = sum(1 for v in final_verdicts if v["status"] == "unchecked")
        checked_items = [v for v in final_verdicts if v["status"] in ("supported", "contradicted", "neutral")]
        checked_count = len(checked_items)
        numerical_verified_count = sum(1 for v in checked_items if v.get("numerical_match"))

        if checked_count == 0:
            overall_confidence: float | None = None
            support_rate: float | None = None
            grounding_status = "UNVERIFIED"
        else:
            avg_score = sum(float(v["nli_confidence"]) for v in checked_items) / checked_count
            if contradicted_count > 0:
                avg_score = max(0.0, avg_score - 0.08)
            overall_confidence = round(avg_score, 2)
            support_rate = round(supported_count / checked_count, 2)
            if contradicted_count > 0:
                grounding_status = "CONTRADICTIONS DETECTED"
            elif supported_count == 0:
                grounding_status = "NOT GROUNDED"
            elif unsupported_count == 0 and neutral_count == 0 and unchecked_count == 0:
                grounding_status = "GROUNDED"
            else:
                grounding_status = "PARTIALLY GROUNDED"

        summary = {
            "total_claims": len(final_verdicts),
            "checked_claims": checked_count,
            "supported_claims": supported_count,
            "unsupported_claims": unsupported_count,
            "contradicted_claims": contradicted_count,
            "neutral_claims": neutral_count,
            "unchecked_claims": unchecked_count,
            "numerical_verified": numerical_verified_count,
            "support_rate": support_rate,
            "overall_confidence": overall_confidence,
            "verification_status": "unverified" if overall_confidence is None else "checked",
            "grounding_status": grounding_status,
        }

        grounding_data: dict[str, Any] = {
            "claims_processed": final_verdicts,
            "doi_verifications": [
                {"doi": d, "status": "verified_crossref"} for d, ok in doi_verification_map.items() if ok
            ],
            "summary": summary,
            "sources_analyzed_count": len(sources),
            "task_id": task_id,
        }

        banner = build_grounding_banner(grounding_data)
        grounded_report = inject_grounding_banner(report_content, banner)
        grounding_data["grounded_report"] = grounded_report

        logger.info(
            f"[{self.agent_id}] ✅ Grounding check finished (Task: {task_id}): "
            f"{supported_count} supported, {unsupported_count} unsupported, {contradicted_count} contradicted, "
            f"{neutral_count} neutral (confidence={overall_confidence})"
        )
        await self._send_status_update("grounding_check_complete", 100.0, task_id)

        data_message = self.create_message(
            receiver_id=self.orchestrator_id,
            msg_type=ACPMsgType.DATA_SUBMIT,
            payload=DataSubmitPayload(
                data_type="grounding_check_results",
                data=grounding_data,
                source="grounding_checker",
                task_id=task_id,
            ).model_dump(),
        )
        await self.send_message(data_message)

    async def _verify_doi_crossref_async(self, doi: str) -> bool:
        """Verify publication existence and metadata via Crossref API."""
        try:
            url = f"https://api.crossref.org/works/{doi}"
            headers = {"User-Agent": get_scholarly_user_agent()}
            resp = await asyncio.to_thread(requests.get, url, headers=headers, timeout=5)
            return resp.status_code == 200
        except Exception:
            return False

    async def _validate_nli_async(
        self,
        premise: str,
        hypothesis: str,
        benchmarks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """
        Grounded Natural Language Inference (NLI) & quantitative number check.
        Classifies Claim (Hypothesis) against Cited Source Text (Premise) into
        ENTAILMENT, CONTRADICTION, or NEUTRAL.
        """
        cache_key = hashlib.sha256((premise + "::" + hypothesis).encode("utf-8")).hexdigest()
        cached = self._check_fact_cache(cache_key)
        if cached:
            return cached

        groq_api_key = os.getenv("GROQ_API_KEY")
        if groq_api_key:
            from groq import AsyncGroq

            client = AsyncGroq(api_key=groq_api_key)
            models_to_try = [
                os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b"),
                "openai/gpt-oss-20b",
            ]

            prompt = (
                "You are a strict scientific validator executing Grounded Natural Language Inference (NLI).\n"
                "Compare the Report Claim against the Cited Source Text.\n\n"
                f"CITED SOURCE TEXT:\n{premise[:1500]}\n\n"
                f"REPORT CLAIM:\n{hypothesis}\n\n"
                "Evaluate strictly based on the Cited Source Text. Respond in this exact format:\n"
                "NLI_VERDICT: [ENTAILMENT | CONTRADICTION | NEUTRAL]\n"
                "NLI_CONFIDENCE: [0.0 to 1.0]\n"
                "NUMERICAL_MATCH: [True | False | N/A]\n"
                "GROUNDING_QUOTE: [Exact verbatim sentence from Cited Source Text proving this, or None]\n"
                "REASONING: [1-sentence explanation]"
            )

            for model_name in models_to_try:
                try:
                    response = await client.chat.completions.create(
                        model=model_name,
                        messages=[
                            {
                                "role": "system",
                                "content": "You are a precise, objective scientific NLI grounding checker.",
                            },
                            {"role": "user", "content": prompt},
                        ],
                        temperature=0.05,
                        max_tokens=180,
                    )
                    res_text = response.choices[0].message.content

                    verdict = "NEUTRAL"
                    if "NLI_VERDICT: ENTAILMENT" in res_text.upper() or "VERDICT: ENTAILMENT" in res_text.upper():
                        verdict = "ENTAILMENT"
                    elif (
                        "NLI_VERDICT: CONTRADICTION" in res_text.upper()
                        or "VERDICT: CONTRADICTION" in res_text.upper()
                    ):
                        verdict = "CONTRADICTION"

                    confidence = 0.85
                    conf_match = re.search(r"(?:NLI_CONFIDENCE|CONFIDENCE):\s*([\d\.]+)", res_text, re.IGNORECASE)
                    if conf_match:
                        try:
                            confidence = max(0.0, min(1.0, float(conf_match.group(1))))
                        except ValueError:
                            confidence = 0.85

                    numerical_match = True
                    num_match = re.search(r"NUMERICAL_MATCH:\s*(True|False|N/A)", res_text, re.IGNORECASE)
                    if num_match and num_match.group(1).upper() == "FALSE":
                        numerical_match = False

                    quote = ""
                    quote_match = re.search(r"GROUNDING_QUOTE:\s*(.*)", res_text, re.IGNORECASE)
                    if quote_match:
                        quote = quote_match.group(1).strip()
                        if quote.lower() in ["none", "n/a", "none."]:
                            quote = ""

                    reasoning = "Validated via grounded NLI against cited source."
                    reason_match = re.search(r"REASONING:\s*(.*)", res_text, re.IGNORECASE)
                    if reason_match:
                        reasoning = reason_match.group(1).strip()

                    numerical_match = self._verify_numerical_anchoring(
                        hypothesis, premise, benchmarks, numerical_match
                    )

                    res = {
                        "nli_verdict": verdict,
                        "nli_confidence": confidence,
                        "numerical_match": numerical_match,
                        "grounding_quote": quote,
                        "reasoning": reasoning,
                    }
                    self._save_fact_cache(cache_key, hypothesis, premise, res)
                    return res
                except Exception as e:
                    logger.debug(f"[{self.agent_id}] NLI validation error with {model_name}: {e}")
                    continue

        # Deterministic heuristic fallback if LLM is unavailable (not cached)
        overlap = self._compute_lexical_grounding(hypothesis, premise)
        verdict = "ENTAILMENT" if overlap > 0.45 else "NEUTRAL"
        return {
            "nli_verdict": verdict,
            "nli_confidence": 0.75 if verdict == "ENTAILMENT" else 0.50,
            "numerical_match": True,
            "grounding_quote": premise[:120] if verdict == "ENTAILMENT" else "",
            "reasoning": "Heuristic lexical overlap against cited source text (LLM unavailable).",
            "is_fallback": True,
        }

    def _verify_numerical_anchoring(
        self,
        hypothesis: str,
        premise: str,
        benchmarks: list[dict[str, Any]] | None = None,
        llm_match: bool = True,
    ) -> bool:
        """Check that numerical figures in the claim appear in the cited source text or its benchmarks."""
        if not llm_match:
            return False

        # Strip markdown URLs before extracting numbers so digits in URLs (e.g., 1706.03762) are not treated as metrics
        claim_without_urls = INLINE_CITATION_RE.sub(r"\1", hypothesis)
        numbers = re.findall(r"\b\d+(?:\.\d+)?(?:%|x|ms|s|k|M|B|G|fps|FLOPs)?\b", claim_without_urls)
        relevant_numbers = [n for n in numbers if not (len(n) == 4 and n.startswith(("19", "20")))]

        if not relevant_numbers:
            return True

        premise_text = premise.lower()
        benchmark_text = " ".join(
            (b.get("snippet", "") if isinstance(b, dict) else str(b)).lower()
            for b in (benchmarks or [])
        )

        for num in relevant_numbers:
            clean_num = num.lower().replace("%", "").strip()
            if clean_num in premise_text or clean_num in benchmark_text:
                continue
            return False

        return True

    def _compute_lexical_grounding(self, hypothesis: str, premise: str) -> float:
        """Fallback word overlap ratio for offline environments."""
        clean_hyp = INLINE_CITATION_RE.sub(r"\1", hypothesis)
        h_words = set(re.findall(r"\b\w{4,}\b", clean_hyp.lower()))
        p_words = set(re.findall(r"\b\w{4,}\b", premise.lower()))
        if not h_words:
            return 0.5
        return len(h_words.intersection(p_words)) / len(h_words)

    async def _send_status_update(self, status: str, progress: float | None = None, task_id: str | None = None):
        """Send status update to orchestrator."""
        status_message = self.create_message(
            receiver_id=self.orchestrator_id,
            msg_type=ACPMsgType.STATUS_UPDATE,
            payload=StatusUpdatePayload(
                status=status,
                progress=progress,
                task_id=task_id,
            ).model_dump(),
        )
        await self.send_message(status_message)

    async def _send_error_status(self, error_message: str, task_id: str | None = None):
        """Send error status to orchestrator."""
        await self._send_status_update(f"grounding_check_failed: {error_message}", 0.0, task_id)

    def get_capabilities(self) -> dict[str, Any]:
        """Return agent capabilities."""
        return {
            "agent_type": "fact_checker_agent",
            "primary_function": "post_synthesis_report_grounding_check",
            "supported_tasks": ["grounding_check", "fact_check"],
            "features": "citation_claim_splitting, per_source_nli, numerical_anchoring, crossref_doi, sqlite_cache",
            "confidence_scoring": True,
            "async_capable": True,
        }
