"""
Async Orchestrator Agent

Central coordination authority that manages the research workflow asynchronously.
Stateless, high-throughput hub-and-spoke state machine keyed by task_id.
Delegates heavy extraction, fact-checking, synthesis, and file persistence
to specialized companion agents.
"""

import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from ..database import SessionLocal, Workflow
from ..fallback import build_fallback_report
from ..protocols.acp_schema import (
    ACPMessage,
    ACPMsgType,
    DataSubmitPayload,
    LogBroadcastPayload,
    StatusUpdatePayload,
    TaskAssignPayload,
)
from .async_base_agent import AsyncBaseAgent, generate_task_id

logger = logging.getLogger(__name__)

DEFAULT_STAGE_TIMEOUTS = {
    "search": ("STAGE_TIMEOUT_SEARCH", 30),
    "extraction": ("STAGE_TIMEOUT_EXTRACTION", 90),
    "synthesis": ("STAGE_TIMEOUT_SYNTHESIS", 120),
    "grounding_check": ("STAGE_TIMEOUT_GROUNDING_CHECK", 90),
    "save": ("STAGE_TIMEOUT_SAVE", 30),
}


def get_stage_timeout(stage: str) -> float:
    """Return timeout in seconds for a workflow stage from env or default."""
    env_name, default_val = DEFAULT_STAGE_TIMEOUTS.get(stage, ("STAGE_TIMEOUT_DEFAULT", 90))
    raw = os.getenv(env_name)
    if raw is None and stage == "grounding_check":
        raw = os.getenv("STAGE_TIMEOUT_FACT_CHECK")
    try:
        return float(raw if raw is not None else default_val)
    except ValueError:
        return float(default_val)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class AsyncOrchestratorAgent(AsyncBaseAgent):
    """
    Lean, high-level director for academic research workflows.

    Coordinates the pipeline:
      Search Agent (Multi-Source + Citations)
         -> Extraction Agent (Batch + Open-Access Discovery)
         -> Synthesis Agent (Seminal Anchor Emphasis + Groq LLM)
         -> Grounding Check Agent (Post-Synthesis Report Claim Verification)
         -> File Save Agent (Atomic Persistence + SQLite Registration)
    """

    def __init__(self, agent_id: str, message_bus, mcp_servers: dict[str, str] | None = None):
        super().__init__(agent_id, message_bus, mcp_servers or {})

        # Multi-tenant workflow store keyed by task_id
        self.active_workflows: dict[str, dict[str, Any]] = {}
        self.agent_status: dict[str, str] = {}

        logger.info(f"[{self.agent_id}] Async Orchestrator initialized (Lean Stateless State Machine)")

    @staticmethod
    def _json_loads_safe(raw: str | None, default: Any):
        if not raw:
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    @classmethod
    def _row_to_workflow(cls, row: Workflow) -> dict[str, Any]:
        return {
            "task_id": row.task_id,
            "user_id": row.user_id,
            "query": row.query,
            "search_results": cls._json_loads_safe(getattr(row, "search_results_json", None), []),
            "extracted_content": cls._json_loads_safe(getattr(row, "extracted_content_json", None), []),
            "synthesis_report": cls._json_loads_safe(getattr(row, "synthesis_report_json", None), {}),
            "fact_check_results": cls._json_loads_safe(getattr(row, "grounding_results_json", None), {}),
            "search_retries": getattr(row, "search_retries", 0) or 0,
            "start_time": row.created_at,
            "stage": row.stage or "search",
            "stage_started_at": getattr(row, "stage_started_at", None) or row.updated_at or row.created_at,
            "status": row.status or "in_progress",
            "error": row.error,
            "fallback_dispatched": bool(getattr(row, "fallback_dispatched", False)),
            "updated_at": row.updated_at,
        }

    def _load_workflow_from_db(self, task_id: str | None) -> dict[str, Any] | None:
        if not task_id:
            return None
        db = SessionLocal()
        try:
            row = db.query(Workflow).filter(Workflow.task_id == task_id).first()
            if row is None:
                return None
            return self._row_to_workflow(row)
        except Exception as exc:
            logger.warning(f"[{self.agent_id}] Failed to load workflow {task_id} from SQLite: {exc}")
            return None
        finally:
            db.close()

    def _load_in_progress_workflows_from_db(self):
        """Ensure any active in_progress rows in SQLite are mirrored in active_workflows."""
        db = SessionLocal()
        try:
            rows = db.query(Workflow).filter(Workflow.status == "in_progress").all()
            for row in rows:
                if row.task_id not in self.active_workflows:
                    self.active_workflows[row.task_id] = self._row_to_workflow(row)
        except Exception as exc:
            logger.debug(f"[{self.agent_id}] Failed to sync active workflows from SQLite: {exc}")
        finally:
            db.close()

    def recover_interrupted_workflows(self, stale_minutes: int | None = None) -> int:
        """
        On startup, fail stale orphaned in_progress workflows older than STALE_WORKFLOW_MINUTES
        and reload recent in_progress workflows from SQLite so worker restarts resume cleanly.
        """
        if stale_minutes is None:
            try:
                stale_minutes = int(os.getenv("STALE_WORKFLOW_MINUTES", "15"))
            except ValueError:
                stale_minutes = 15

        db = SessionLocal()
        updated = 0
        resumed = 0
        try:
            now = _utcnow()
            cutoff = now - timedelta(minutes=max(1, stale_minutes))
            orphans = db.query(Workflow).filter(Workflow.status == "in_progress").all()
            for row in orphans:
                ts = row.updated_at or row.created_at
                if ts is not None and ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                if ts is not None and ts < cutoff:
                    row.status = "failed"
                    row.error = "Interrupted by server restart"
                    row.updated_at = now
                    updated += 1
                else:
                    self.active_workflows[row.task_id] = self._row_to_workflow(row)
                    resumed += 1
            if updated:
                db.commit()
                logger.warning(
                    f"[{self.agent_id}] Marked {updated} stale orphaned in_progress "
                    "workflow(s) as failed after restart."
                )
            if resumed:
                logger.info(
                    f"[{self.agent_id}] Reloaded {resumed} active in_progress workflow(s) from SQLite."
                )
        except Exception as e:
            logger.warning(f"[{self.agent_id}] Failed to recover workflows from SQLite on startup: {e}")
        finally:
            db.close()
        return updated

    async def start(self):
        """Recover orphaned DB workflows from prior server restarts, then start agent."""
        self.recover_interrupted_workflows()
        await super().start()

    def _latest_workflow(self) -> dict[str, Any]:
        """Return the most recently created workflow, or an empty template."""
        if self.active_workflows:
            return list(self.active_workflows.values())[-1]
        return {
            "task_id": "",
            "user_id": 0,
            "query": "",
            "search_results": [],
            "extracted_content": [],
            "synthesis_report": {},
            "fact_check_results": {},
            "search_retries": 0,
            "start_time": None,
            "status": "idle"
        }

    # Backward-compatible properties for external inspection / UI callers
    @property
    def current_query(self) -> str:
        return self._latest_workflow().get("query", "")

    @property
    def current_task_id(self) -> str:
        return self._latest_workflow().get("task_id", "")

    @property
    def user_id(self) -> int:
        return self._latest_workflow().get("user_id", 0)

    @property
    def search_results(self) -> list:
        return self._latest_workflow().get("search_results", [])

    @property
    def extracted_content(self) -> list:
        return self._latest_workflow().get("extracted_content", [])

    @property
    def synthesis_report(self) -> dict:
        return self._latest_workflow().get("synthesis_report", {})

    @property
    def fact_check_results(self) -> dict:
        return self._latest_workflow().get("fact_check_results", {})

    @property
    def search_retries(self) -> int:
        return self._latest_workflow().get("search_retries", 0)

    @property
    def workflow_start_time(self) -> datetime | None:
        return self._latest_workflow().get("start_time")

    def _get_workflow(
        self,
        task_id: str | None,
        context: str = "message",
        require_in_progress: bool = False,
    ) -> dict[str, Any] | None:
        """Look up an active workflow in memory or SQLite; ignore if missing or non-in_progress."""
        if not task_id:
            logger.warning(
                f"[{self.agent_id}] Ignoring {context} for unknown/missing task_id: {task_id!r}"
            )
            return None
        workflow = self.active_workflows.get(task_id)
        if workflow is None:
            workflow = self._load_workflow_from_db(task_id)
            if workflow is not None:
                self.active_workflows[task_id] = workflow
        if workflow is None:
            logger.warning(
                f"[{self.agent_id}] Ignoring {context} for unknown/missing task_id: {task_id!r}"
            )
            return None
        if require_in_progress and workflow.get("status") != "in_progress":
            logger.info(
                f"[{self.agent_id}] Ignoring {context} for task {task_id}: "
                f"workflow status is '{workflow.get('status')}' (expected 'in_progress')"
            )
            return None
        return workflow

    def _prune_old_workflows(self, max_workflows: int = 500):
        """Prune stale failed/cancelled/timed_out workflows (>1h) and cap completed entries."""
        now = _utcnow()
        one_hour_ago = now - timedelta(hours=1)
        stale_error_statuses = {"failed", "cancelled", "timed_out"}

        for k in list(self.active_workflows.keys()):
            wf = self.active_workflows[k]
            if wf.get("status") in stale_error_statuses:
                ts = wf.get("updated_at") or wf.get("start_time")
                if ts is not None:
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    if ts <= one_hour_ago:
                        self.active_workflows.pop(k, None)

        if len(self.active_workflows) > max_workflows:
            terminal_statuses = {"completed", "failed", "cancelled", "timed_out"}
            terminal_keys = [
                k for k, v in self.active_workflows.items()
                if v.get("status") in terminal_statuses
            ]
            for k in terminal_keys[: len(self.active_workflows) - max_workflows]:
                self.active_workflows.pop(k, None)

    def _persist_workflow(self, workflow: dict[str, Any]):
        """Persist full workflow state, stage, results, and error to SQLite workflows table."""
        try:
            db = SessionLocal()
            try:
                now = _utcnow()
                search_json = json.dumps(workflow.get("search_results", []))
                extract_json = json.dumps(workflow.get("extracted_content", []))
                synth_json = json.dumps(workflow.get("synthesis_report", {}))
                grounding_json = json.dumps(workflow.get("fact_check_results", {}))

                row = db.query(Workflow).filter(Workflow.task_id == workflow["task_id"]).first()
                if row is None:
                    row = Workflow(
                        task_id=workflow["task_id"],
                        user_id=workflow.get("user_id", 0),
                        query=workflow.get("query", ""),
                        status=workflow.get("status", "in_progress"),
                        stage=workflow.get("stage", "search"),
                        error=workflow.get("error"),
                        stage_started_at=workflow.get("stage_started_at") or workflow.get("start_time") or now,
                        search_retries=workflow.get("search_retries", 0),
                        fallback_dispatched=bool(workflow.get("fallback_dispatched", False)),
                        search_results_json=search_json,
                        extracted_content_json=extract_json,
                        synthesis_report_json=synth_json,
                        grounding_results_json=grounding_json,
                        created_at=workflow.get("start_time") or now,
                        updated_at=workflow.get("updated_at") or now,
                    )
                    db.add(row)
                else:
                    row.status = workflow.get("status", row.status)
                    row.stage = workflow.get("stage", row.stage)
                    row.error = workflow.get("error")
                    row.stage_started_at = workflow.get("stage_started_at") or row.stage_started_at
                    row.search_retries = workflow.get("search_retries", row.search_retries)
                    row.fallback_dispatched = bool(workflow.get("fallback_dispatched", False))
                    row.search_results_json = search_json
                    row.extracted_content_json = extract_json
                    row.synthesis_report_json = synth_json
                    row.grounding_results_json = grounding_json
                    row.updated_at = workflow.get("updated_at") or now
                db.commit()
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"[{self.agent_id}] Failed to persist workflow {workflow.get('task_id')}: {e}")

    def _set_stage(self, workflow: dict[str, Any], stage: str):
        now = _utcnow()
        workflow["stage"] = stage
        workflow["stage_started_at"] = now
        workflow["updated_at"] = now
        self._persist_workflow(workflow)

    async def periodic_task(self):
        """Run stage watchdog timeouts and prune stale workflows periodically."""
        await self.check_stage_timeouts()
        self._prune_old_workflows()

    def _is_task_cancelled(self, task_id: str | None) -> bool:
        """Return True if task_id was cancelled in memory or in the persisted workflows table."""
        if not task_id:
            return False
        wf = self.active_workflows.get(task_id)
        if wf and wf.get("status") == "cancelled":
            return True
        try:
            db = SessionLocal()
            try:
                row = db.query(Workflow.status).filter(Workflow.task_id == task_id).first()
                if row and row[0] == "cancelled":
                    if wf:
                        wf["status"] = "cancelled"
                        wf["stage"] = "cancelled"
                    return True
            finally:
                db.close()
        except Exception as e:
            logger.debug(f"[{self.agent_id}] Cancellation check notice for {task_id}: {e}")
        return False

    async def check_stage_timeouts(self):
        """Expire any in_progress workflow whose current stage exceeded its configured timeout."""
        self._load_in_progress_workflows_from_db()
        now = _utcnow()
        for task_id, workflow in list(self.active_workflows.items()):
            if self._is_task_cancelled(task_id) or workflow.get("status") != "in_progress":
                continue
            stage = workflow.get("stage", "search")
            started_at = workflow.get("stage_started_at") or workflow.get("start_time") or now
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=UTC)
            timeout = get_stage_timeout(stage)
            elapsed = (now - started_at).total_seconds()
            if elapsed > timeout:
                reason = f"Stage '{stage}' timed out after {int(timeout)}s"
                logger.warning(f"[{self.agent_id}] ⏱️ Task {task_id}: {reason}")
                await self._terminate_with_fallback(workflow, status="timed_out", reason=reason)

    async def _terminate_with_fallback(
        self,
        workflow: dict[str, Any],
        status: str,
        reason: str,
        from_file_save_failure: bool = False,
    ):
        """Mark workflow with terminal error status and save a fallback report from collected data."""
        now = _utcnow()
        workflow["status"] = status
        workflow["error"] = reason
        workflow["updated_at"] = now
        self._persist_workflow(workflow)

        if workflow.get("fallback_dispatched"):
            return

        sources = workflow.get("extracted_content") or workflow.get("search_results") or []
        fallback_text = build_fallback_report(
            query=workflow.get("query", "Academic Query"),
            sources=sources,
            reason=reason,
        )
        workflow["synthesis_report"] = {
            "report_content": fallback_text,
            "word_count": len(fallback_text.split()),
        }
        workflow["fallback_dispatched"] = True
        self._persist_workflow(workflow)

        if from_file_save_failure:
            # Avoid dispatching back to file_save_agent if file_save_agent itself failed;
            # still persist a local fallback report file if user_id is valid.
            uid = workflow.get("user_id", 0)
            if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
                try:
                    import uuid as _uuid
                    from pathlib import Path

                    from .async_file_save_agent import REPORT_FILE_MODE, ensure_dir_0750

                    ts = now.strftime("%Y%m%d_%H%M%S")
                    fb_dir = Path("output/reports") / str(uid)
                    ensure_dir_0750(fb_dir)
                    fb_path = fb_dir / f"research_report_{ts}_{workflow['task_id']}_{_uuid.uuid4().hex[:6]}_fallback.md"
                    fb_path.write_text(fallback_text, encoding="utf-8")
                    os.chmod(fb_path, REPORT_FILE_MODE)
                    workflow["fallback_file_path"] = str(fb_path)
                except Exception as fb_err:
                    logger.warning(f"[{self.agent_id}] Emergency fallback local write failed: {fb_err}")
            return

        save_msg = self.create_message(
            receiver_id="file_save_agent",
            msg_type=ACPMsgType.TASK_ASSIGN,
            payload=TaskAssignPayload(
                task_type="save_file",
                task_data={
                    "content": fallback_text,
                    "query": workflow.get("query", ""),
                    "user_id": workflow.get("user_id", 0),
                    "task_id": workflow["task_id"],
                    "sources": sources,
                    "is_fallback": True,
                },
                priority=1,
            ).model_dump(),
        )
        await self.send_message(save_msg)

    async def handle_message(self, message: ACPMessage):
        """Handle incoming ACP messages asynchronously."""
        try:
            if message.msg_type == ACPMsgType.TASK_ASSIGN:
                payload = TaskAssignPayload(**message.payload)
                if payload.task_type in ("start_research", "research_query"):
                    task_data = payload.task_data or {}
                    query = task_data.get("query", "")
                    user_id = task_data.get("user_id", 0)
                    task_id = task_data.get("task_id")
                    await self.start_research(query=query, user_id=user_id, task_id=task_id)
                else:
                    logger.warning(f"[{self.agent_id}] Unknown TASK_ASSIGN type: {payload.task_type}")
            elif message.msg_type == ACPMsgType.STATUS_UPDATE:
                await self._handle_status_update(message)
            elif message.msg_type == ACPMsgType.DATA_SUBMIT:
                await self._handle_data_submission(message)
            else:
                logger.warning(f"[{self.agent_id}] Unhandled message type: {message.msg_type.value}")
        except Exception as e:
            logger.error(f"[{self.agent_id}] Error handling message: {e}", exc_info=True)

    def register_workflow(self, query: str, user_id: int, task_id: str | None = None) -> str:
        """Synchronously register a new workflow in memory and SQLite before background execution."""
        if not task_id or task_id == "default_task":
            task_id = generate_task_id()

        now = _utcnow()
        workflow = {
            "task_id": task_id,
            "user_id": user_id,
            "query": query,
            "search_results": [],
            "extracted_content": [],
            "synthesis_report": {},
            "fact_check_results": {},
            "search_retries": 0,
            "start_time": now,
            "stage": "search",
            "stage_started_at": now,
            "status": "in_progress",
            "error": None,
            "fallback_dispatched": False,
            "updated_at": now,
        }
        self.active_workflows[task_id] = workflow
        self._persist_workflow(workflow)
        self._prune_old_workflows()
        return task_id

    async def start_research(self, query: str, user_id: int, task_id: str | None = None):
        """
        Initiate an academic research workflow.
        """
        if not task_id or task_id == "default_task":
            task_id = generate_task_id()

        if task_id not in self.active_workflows:
            existing = self._load_workflow_from_db(task_id)
            if existing is not None:
                self.active_workflows[task_id] = existing
            else:
                self.register_workflow(query, user_id, task_id)

        logger.info(f"[{self.agent_id}] 🚀 Starting Research Pipeline (Task: {task_id}, User: {user_id}): '{query}'")
        await self._broadcast_log("INFO", f"Research workflow initiated (Task: {task_id}): '{query}'")

        # Step 1: Dispatch multi-source search to Search Agent
        await self._assign_search_task(query, user_id, task_id)

    async def _assign_search_task(self, query: str, user_id: int, task_id: str, strategy: str = "standard"):
        """Assign academic search task to SearchAgent."""
        task_data = {
            "query": query,
            "task_id": task_id,
            "user_id": user_id,
            "strategy": strategy,
            "max_results": 10
        }

        search_message = self.create_message(
            receiver_id="search_agent",
            msg_type=ACPMsgType.TASK_ASSIGN,
            payload=TaskAssignPayload(
                task_type="web_search",
                task_data=task_data,
                priority=1
            ).model_dump()
        )
        await self.send_message(search_message)
        logger.info(f"[{self.agent_id}] Dispatched search task (Task: {task_id}) for: '{query}'")

    async def _handle_status_update(self, message: ACPMessage):
        """Process status updates from worker agents."""
        payload = StatusUpdatePayload(**message.payload)
        sender_id = message.sender_id
        task_id = payload.task_id
        if self._is_task_cancelled(task_id):
            logger.info(f"[{self.agent_id}] Dropping status update for cancelled task {task_id}")
            return

        self.agent_status[sender_id] = payload.status
        logger.info(f"[{self.agent_id}] Status from {sender_id} (Task: {task_id}): {payload.status}")

        if "failed" in payload.status.lower():
            await self._handle_agent_failure(sender_id, payload.status, task_id)

    async def _handle_data_submission(self, message: ACPMessage):
        """Route worker data submissions based on task_id and data_type."""
        payload = DataSubmitPayload(**message.payload)
        sender_id = message.sender_id
        task_id = payload.task_id or (payload.data.get("task_id") if isinstance(payload.data, dict) else None)
        if self._is_task_cancelled(task_id):
            logger.info(f"[{self.agent_id}] Dropping '{payload.data_type}' for cancelled task {task_id}")
            return

        logger.info(f"[{self.agent_id}] Received '{payload.data_type}' from {sender_id} (Task: {task_id})")

        if payload.data_type == "search_results":
            await self._handle_search_results(payload, sender_id, task_id)
        elif payload.data_type in ["extracted_content_batch", "extracted_content"]:
            await self._handle_extracted_batch(payload, sender_id, task_id)
        elif payload.data_type in ["grounding_check_results", "fact_check_results"]:
            await self._handle_grounding_check_results(payload, sender_id, task_id)
        elif payload.data_type == "synthesis_report":
            await self._handle_synthesis_report(payload, sender_id, task_id)
        elif payload.data_type == "file_save_result":
            await self._handle_file_save_result(payload, sender_id, task_id)
        else:
            logger.warning(f"[{self.agent_id}] Unhandled data type: {payload.data_type}")

    @staticmethod
    def _normalize_doi(doi: Any) -> str:
        if not doi or not isinstance(doi, str):
            return ""
        cleaned = doi.strip().lower()
        cleaned = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", cleaned)
        return cleaned.strip()

    @staticmethod
    def _normalize_title(title: Any) -> str:
        if not title or not isinstance(title, str):
            return ""
        return " ".join(re.sub(r"[^\w\s]", "", title.lower()).split())

    @classmethod
    def _merge_and_dedupe_papers(
        cls,
        existing: list[dict[str, Any]],
        incoming: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Merge search rounds and dedupe by normalized DOI, falling back to normalized title."""
        merged: list[dict[str, Any]] = []
        seen_dois: set[str] = set()
        seen_titles: set[str] = set()

        for paper in list(existing or []) + list(incoming or []):
            doi_key = cls._normalize_doi(paper.get("doi"))
            title_key = cls._normalize_title(paper.get("title"))

            if doi_key:
                if doi_key in seen_dois:
                    continue
                seen_dois.add(doi_key)
                if title_key:
                    seen_titles.add(title_key)
            else:
                if title_key and title_key in seen_titles:
                    continue
                if title_key:
                    seen_titles.add(title_key)

            merged.append(paper)

        return merged

    async def _handle_search_results(self, payload: DataSubmitPayload, sender_id: str, task_id: str | None):
        """Forward search candidates directly to Extraction Agent in a single batch."""
        workflow = self._get_workflow(task_id, "search_results", require_in_progress=True)
        if workflow is None:
            return
        search_data = payload.data
        results = search_data.get("results", [])

        merged_results = self._merge_and_dedupe_papers(workflow.get("search_results", []), results)
        workflow["search_results"] = merged_results
        workflow["updated_at"] = _utcnow()
        self._persist_workflow(workflow)

        logger.info(
            f"[{self.agent_id}] Task {workflow['task_id']}: Acquired {len(results)} candidates "
            f"({len(merged_results)} unique merged)."
        )

        if not merged_results:
            logger.warning(
                f"[{self.agent_id}] Task {workflow['task_id']}: No papers found; "
                "proceeding directly to synthesis."
            )
            await self._assign_synthesis_task(workflow["task_id"])
            return

        self._set_stage(workflow, "extraction")
        # Delegate batch extraction to ExtractionAgent (avoiding individual round-trips)
        batch_task_data = {
            "items": merged_results[:8],
            "task_id": workflow["task_id"],
            "query": workflow["query"]
        }

        extraction_msg = self.create_message(
            receiver_id="extraction_agent",
            msg_type=ACPMsgType.TASK_ASSIGN,
            payload=TaskAssignPayload(
                task_type="batch_extract",
                task_data=batch_task_data,
                priority=1
            ).model_dump()
        )
        await self.send_message(extraction_msg)
        logger.info(
            f"[{self.agent_id}] Delegated batch extraction for "
            f"{len(batch_task_data['items'])} papers to ExtractionAgent."
        )

    async def _handle_extracted_batch(self, payload: DataSubmitPayload, sender_id: str, task_id: str | None):
        """Forward extracted documents directly to Synthesis Agent."""
        workflow = self._get_workflow(task_id, "extracted_batch", require_in_progress=True)
        if workflow is None:
            return
        data = payload.data

        if payload.data_type == "extracted_content_batch":
            extracted_items = data.get("items", [])
        else:
            extracted_items = [data]

        workflow["extracted_content"] = extracted_items
        self._persist_workflow(workflow)
        logger.info(
            f"[{self.agent_id}] Task {workflow['task_id']}: "
            f"Extraction complete ({len(extracted_items)} sources). Dispatching synthesis..."
        )
        await self._assign_synthesis_task(workflow["task_id"])

    async def _assign_synthesis_task(self, task_id: str):
        """Dispatch synthesis task to SynthesisAgent."""
        workflow = self._get_workflow(task_id, "assign_synthesis", require_in_progress=True)
        if workflow is None:
            return
        self._set_stage(workflow, "synthesis")
        task_data = {
            "query": workflow["query"],
            "search_results": workflow["search_results"],
            "extracted_content": workflow["extracted_content"],
            "task_id": task_id
        }

        synthesis_message = self.create_message(
            receiver_id="synthesis_agent",
            msg_type=ACPMsgType.TASK_ASSIGN,
            payload=TaskAssignPayload(
                task_type="synthesize_research",
                task_data=task_data,
                priority=1
            ).model_dump()
        )
        await self.send_message(synthesis_message)

    async def _handle_synthesis_report(self, payload: DataSubmitPayload, sender_id: str, task_id: str | None):
        """Forward synthesized report to FactCheckerAgent for post-synthesis Report Grounding Check."""
        workflow = self._get_workflow(task_id, "synthesis_report", require_in_progress=True)
        if workflow is None:
            return
        report_data = payload.data
        workflow["synthesis_report"] = report_data
        self._set_stage(workflow, "grounding_check")

        word_count = report_data.get("word_count", 0)
        logger.info(
            f"[{self.agent_id}] Task {workflow['task_id']}: "
            f"Synthesis received ({word_count} words). Dispatching grounding check..."
        )

        sources = workflow.get("extracted_content", []) or workflow.get("search_results", [])
        grounding_msg = self.create_message(
            receiver_id="fact_checker_agent",
            msg_type=ACPMsgType.TASK_ASSIGN,
            payload=TaskAssignPayload(
                task_type="grounding_check",
                task_data={
                    "report_content": report_data.get("report_content", ""),
                    "sources": sources,
                    "query": workflow["query"],
                    "task_id": workflow["task_id"],
                },
                priority=1
            ).model_dump()
        )
        await self.send_message(grounding_msg)

    async def _handle_grounding_check_results(self, payload: DataSubmitPayload, sender_id: str, task_id: str | None):
        """Attach Report Grounding Check banner/verdicts and forward report to FileSaveAgent."""
        workflow = self._get_workflow(task_id, "grounding_check_results", require_in_progress=True)
        if workflow is None:
            return
        results_data = payload.data or {}
        summary = results_data.get("summary", {})
        overall_confidence = summary.get("overall_confidence")
        workflow["fact_check_results"] = results_data

        if isinstance(workflow.get("synthesis_report"), dict) and results_data.get("grounded_report"):
            workflow["synthesis_report"]["report_content"] = results_data["grounded_report"]
            workflow["synthesis_report"]["word_count"] = len(results_data["grounded_report"].split())
        self._persist_workflow(workflow)

        conf_display = f"{overall_confidence:.2f}" if overall_confidence is not None else "unverified (None)"
        logger.info(
            f"[{self.agent_id}] Task {workflow['task_id']}: "
            f"Grounding check confidence: {conf_display}. Dispatching file save..."
        )

        self._set_stage(workflow, "save")
        report_content = (workflow.get("synthesis_report") or {}).get("report_content", "")
        save_msg = self.create_message(
            receiver_id="file_save_agent",
            msg_type=ACPMsgType.TASK_ASSIGN,
            payload=TaskAssignPayload(
                task_type="save_file",
                task_data={
                    "content": report_content,
                    "query": workflow["query"],
                    "user_id": workflow["user_id"],
                    "task_id": workflow["task_id"],
                    "sources": workflow.get("extracted_content", []) or workflow.get("search_results", []),
                    "grounding_summary": summary,
                },
                priority=1
            ).model_dump()
        )
        await self.send_message(save_msg)

    async def _handle_file_save_result(self, payload: DataSubmitPayload, sender_id: str, task_id: str | None):
        """Finalize workflow upon report persistence."""
        workflow = self._get_workflow(task_id, "file_save_result")
        if workflow is None:
            return
        saved_path = payload.data.get("file_path", "unknown")
        logger.info(f"[{self.agent_id}] 🎉 Task {workflow['task_id']}: Report persisted at {saved_path}")
        if workflow.get("status") in ("failed", "timed_out", "cancelled"):
            workflow["updated_at"] = _utcnow()
            self._persist_workflow(workflow)
            return
        await self._broadcast_workflow_completion(workflow["task_id"])

    async def _handle_agent_failure(self, agent_id: str, error_status: str, task_id: str | None = None):
        """Handle agent failures gracefully at any stage to ensure workflows never hang."""
        workflow = self._get_workflow(task_id, f"agent_failure:{agent_id}")
        if workflow is None:
            return
        logger.warning(
            f"[{self.agent_id}] Failure notification: {agent_id} "
            f"on task {workflow['task_id']} ({error_status})"
        )
        if workflow.get("status") in ("failed", "timed_out", "cancelled") and workflow.get("fallback_dispatched"):
            return

        reason = f"{agent_id}: {error_status}"
        from_save = "file_save" in agent_id or workflow.get("stage") == "save"
        await self._terminate_with_fallback(
            workflow,
            status="failed",
            reason=reason,
            from_file_save_failure=from_save,
        )

    async def _broadcast_log(self, level: str, message: str):
        """Broadcast log message to all subscribers."""
        log_message = self.create_message(
            topic="logs",
            msg_type=ACPMsgType.LOG_BROADCAST,
            payload=LogBroadcastPayload(
                level=level,
                message=message,
                component=self.agent_id
            ).model_dump()
        )
        await self.send_message(log_message)

    async def _broadcast_workflow_completion(self, task_id: str):
        """Broadcast workflow completion status and mark workflow finished."""
        workflow = self._get_workflow(task_id, "workflow_completion")
        if workflow is None:
            return
        workflow["status"] = "completed"
        workflow["stage"] = "completed"
        workflow["updated_at"] = _utcnow()
        self._persist_workflow(workflow)

        start_time = workflow.get("start_time")
        if start_time and start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=UTC)
        duration_str = str(_utcnow() - start_time).split('.')[0] if start_time else "unknown"

        completion_message = (
            f"Research workflow completed! "
            f"Task: {task_id} | "
            f"Query: '{workflow['query']}' | "
            f"Duration: {duration_str} | "
            f"Sources: {len(workflow['extracted_content'])} | "
            f"Report words: {workflow['synthesis_report'].get('word_count', 0)}"
        )
        await self._broadcast_log("INFO", completion_message)
        logger.info(f"[{self.agent_id}] 🏁 {completion_message}")

    def get_workflow_status(self, task_id: str | None = None) -> dict[str, Any]:
        """Get current workflow status and metrics without mutating active_workflows."""
        if task_id is not None:
            workflow = self.active_workflows.get(task_id)
            if workflow is None:
                return {
                    "agent_id": self.agent_id,
                    "task_id": task_id,
                    "status": "unknown",
                    "active_workflows_count": len(self.active_workflows),
                    "agent_status": self.agent_status.copy(),
                    "running": self.running,
                }
        else:
            workflow = self._latest_workflow()
        start_time = workflow.get("start_time")
        return {
            "agent_id": self.agent_id,
            "task_id": workflow.get("task_id", ""),
            "status": workflow.get("status", "idle"),
            "current_query": workflow.get("query", ""),
            "user_id": workflow.get("user_id", 0),
            "workflow_start_time": start_time.isoformat() if start_time else None,
            "search_results_count": len(workflow.get("search_results", [])),
            "extracted_content_count": len(workflow.get("extracted_content", [])),
            "synthesis_complete": bool(workflow.get("synthesis_report")),
            "active_workflows_count": len(self.active_workflows),
            "agent_status": self.agent_status.copy(),
            "running": self.running
        }
