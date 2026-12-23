"""
Async File Save Agent

Agent responsible for securely persisting research reports and managing report filesystems.
Owns standardized report path resolution, directory scaffolding, root-boundary validation,
atomic writes with SHA-256 integrity checks, metadata sidecar creation, multi-format export,
and database record insertion.
"""

import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from ..database import get_sqlite_path
from ..protocols.acp_schema import (
    ACPMessage,
    ACPMsgType,
    DataSubmitPayload,
    LogBroadcastPayload,
    StatusUpdatePayload,
    TaskAssignPayload,
)
from .async_base_agent import AsyncBaseAgent

logger = logging.getLogger(__name__)

# Report directory/file modes: owner rwx/rw + group rx/r so host operators in GID 10001 can read backups
# without exposing multi-tenant reports to world access (0o750 dirs, 0o640 files instead of 0o600 tempfiles).
REPORT_DIR_MODE = stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP
REPORT_FILE_MODE = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP


def ensure_dir_0750(dir_path: Path) -> None:
    """Create missing directories with restricted group-readable permissions (0o750)."""
    missing: list[Path] = []
    cur = dir_path
    while not cur.exists() and cur != cur.parent:
        missing.append(cur)
        cur = cur.parent
    for d in reversed(missing):
        d.mkdir(exist_ok=True)
        os.chmod(d, REPORT_DIR_MODE)


class AsyncFileSaveAgent(AsyncBaseAgent):
    """
    Asynchronous agent that handles secure file persistence and metadata registration.

    Responsibilities:
    - Path resolution: Standardized timestamped directory schemes (output/reports/{user_id}/...)
    - Allowed-root boundary validation (preventing traversal and symlink escapes)
    - Direct atomic writes (tempfile + os.fsync + os.replace) to eliminate race conditions
    - SHA-256 integrity verification
    - Companion metadata sidecar (.meta.json) generation
    - Multi-format HTML report generation
    - SQLite Report registration in sentinelarc.db
    """

    def __init__(self, agent_id: str, message_bus, mcp_servers: dict[str, str] | None = None):
        super().__init__(agent_id, message_bus, mcp_servers or {})

        self.orchestrator_id = "orchestrator"
        logger.info(f"[{self.agent_id}] Async File Save Agent initialized")

    async def handle_message(self, message: ACPMessage):
        """Handle incoming ACP messages."""
        try:
            if message.msg_type == ACPMsgType.TASK_ASSIGN:
                await self._handle_task_assignment(message)
            else:
                logger.warning(f"[{self.agent_id}] Unhandled message type: {message.msg_type.value}")
        except Exception as e:
            logger.error(f"[{self.agent_id}] Error handling message: {e}", exc_info=True)

    async def _handle_task_assignment(self, message: ACPMessage):
        """Handle file save task assignments."""
        try:
            payload = TaskAssignPayload(**message.payload)
            if payload.task_type == "save_file":
                await self._save_file_securely(payload.task_data)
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

    def _write_atomic_direct(self, file_path: str, content: str) -> tuple[int, str]:
        """Direct atomic write fallback using temporary file and atomic replace."""
        target_path = Path(file_path).resolve()
        ensure_dir_0750(target_path.parent)
        content_bytes = content.encode("utf-8")
        checksum = hashlib.sha256(content_bytes).hexdigest()

        with tempfile.NamedTemporaryFile("wb", dir=target_path.parent, delete=False, prefix=".tmp_") as tmp:
            tmp.write(content_bytes)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)

        # NamedTemporaryFile defaults to 0o600; grant group read (0o640) while keeping world access blocked.
        os.chmod(tmp_path, REPORT_FILE_MODE)
        tmp_path.replace(target_path)
        return len(content_bytes), checksum

    def _generate_html_report(self, query: str, content: str, task_id: str, timestamp_str: str) -> str:
        """Render a clean, styled HTML report from markdown content."""
        safe_query = html.escape(str(query or ""), quote=True)
        safe_task_id = html.escape(str(task_id or ""), quote=True)
        safe_timestamp = html.escape(str(timestamp_str or ""), quote=True)

        html_body = ""
        try:
            from markdown_it import MarkdownIt
            md = MarkdownIt("commonmark", {"html": False})
            html_body = md.render(content)
        except Exception:
            # Fallback simple converter with full HTML escaping
            lines = content.split("\n")
            html_lines = []
            for line in lines:
                escaped_line = html.escape(line, quote=True)
                if escaped_line.startswith("# "):
                    html_lines.append(f"<h1>{escaped_line[2:]}</h1>")
                elif escaped_line.startswith("## "):
                    html_lines.append(f"<h2>{escaped_line[3:]}</h2>")
                elif escaped_line.startswith("### "):
                    html_lines.append(f"<h3>{escaped_line[4:]}</h3>")
                elif escaped_line.startswith("- "):
                    html_lines.append(f"<li>{escaped_line[2:]}</li>")
                elif escaped_line.strip():
                    html_lines.append(f"<p>{escaped_line}</p>")
            html_body = "\n".join(html_lines)

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>SentinelARC Research Report: {safe_query}</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      line-height: 1.68;
      color: #1f2937;
      background-color: #f9fafb;
      margin: 0;
      padding: 40px 20px;
    }}
    .container {{
      max-width: 860px;
      margin: 0 auto;
      background: #ffffff;
      padding: 48px;
      border-radius: 12px;
      box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05), 0 2px 4px -1px rgba(0, 0, 0, 0.03);
      border: 1px solid #e5e7eb;
    }}
    h1 {{ color: #111827; font-size: 2.1em; border-bottom: 2px solid #e5e7eb; padding-bottom: 12px; }}
    h2 {{ color: #1f2937; font-size: 1.5em; margin-top: 32px; border-bottom: 1px solid #f3f4f6; padding-bottom: 6px; }}
    h3 {{ color: #374151; font-size: 1.2em; margin-top: 24px; }}
    p {{ margin: 16px 0; }}
    code {{ background: #f3f4f6; color: #dc2626; padding: 2px 6px; border-radius: 4px; font-size: 0.9em; }}
    pre {{ background: #1e293b; color: #f8fafc; padding: 16px; border-radius: 8px; overflow-x: auto; }}
    blockquote {{
      border-left: 4px solid #3b82f6;
      margin: 20px 0;
      padding-left: 16px;
      color: #4b5563;
      font-style: italic;
    }}
    a {{ color: #2563eb; text-decoration: none; font-weight: 500; }}
    a:hover {{ text-decoration: underline; }}
    .badge {{
      display: inline-block;
      padding: 6px 12px;
      background: #eff6ff;
      color: #1d4ed8;
      border: 1px solid #bfdbfe;
      border-radius: 6px;
      font-size: 0.82em;
      margin-bottom: 24px;
    }}
  </style>
</head>
<body>
  <div class="container">
    <div class="badge">
      <strong>SentinelARC Report</strong> | Query: {safe_query} | Generated: {safe_timestamp} | Task: {safe_task_id}
    </div>
    {html_body}
  </div>
</body>
</html>"""

    async def _save_file_securely(self, task_data: dict[str, Any]):
        """Save report file securely, ensuring atomic writes, metadata sidecar, and DB registration."""
        task_id = task_data.get("task_id", "unknown")
        user_id = task_data.get("user_id", 0)
        query = task_data.get("query", "Academic Research Query")
        content = task_data.get("content", "")

        # Self-contained file path generation if omitted
        file_path = task_data.get("file_path")
        timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        if not file_path:
            safe_task = re.sub(r"[^A-Za-z0-9_-]", "", str(task_id or ""))[:24]
            short_uid = uuid.uuid4().hex[:6]
            suffix = f"{safe_task}_{short_uid}" if safe_task and safe_task != "unknown" else short_uid
            file_path = f"output/reports/{user_id}/research_report_{timestamp_str}_{suffix}.md"

        logger.info(f"[{self.agent_id}] Persisting report (task: {task_id}) -> {file_path}")

        try:
            await self._send_status_update("file_save_starting", 10.0, task_id)

            if not self._is_path_allowed(file_path):
                raise PermissionError(f"Access denied: '{file_path}' is outside allowed roots.")

            # Direct atomic write
            bytes_written, checksum = self._write_atomic_direct(file_path, content)
            saved_path = str(Path(file_path).resolve())

            logger.info(
                f"[{self.agent_id}] ✅ Markdown saved: {saved_path} "
                f"({bytes_written} bytes, SHA-256: {checksum[:12]}...)"
            )

            # -----------------------------------------------------------------
            # 2. Companion Metadata Sidecar (.meta.json)
            # -----------------------------------------------------------------
            meta_path = str(Path(saved_path).with_suffix(".meta.json"))
            metadata = {
                "task_id": task_id,
                "user_id": user_id,
                "query": query,
                "generated_at": datetime.now().isoformat(),
                "report_file": os.path.basename(saved_path),
                "file_size": bytes_written,
                "checksum": checksum,
                "word_count": len(content.split()),
                "sources_count": len(task_data.get("sources", [])),
                "seminal_papers": task_data.get("seminal_papers", []),
                "metadata_version": "1.1.0"
            }
            meta_json_str = json.dumps(metadata, indent=2)
            try:
                self._write_atomic_direct(meta_path, meta_json_str)
                logger.info(f"[{self.agent_id}] 📄 Metadata sidecar saved: {meta_path}")
            except Exception as meta_err:
                logger.warning(f"[{self.agent_id}] Non-fatal metadata sidecar error: {meta_err}")

            # -----------------------------------------------------------------
            # 3. HTML Export (.html)
            # -----------------------------------------------------------------
            html_path = str(Path(saved_path).with_suffix(".html"))
            try:
                html_content = self._generate_html_report(query, content, task_id, timestamp_str)
                self._write_atomic_direct(html_path, html_content)
                logger.info(f"[{self.agent_id}] 🌐 HTML report saved: {html_path}")
            except Exception as html_err:
                logger.warning(f"[{self.agent_id}] Non-fatal HTML export error: {html_err}")

            # -----------------------------------------------------------------
            # 4. Record in SQLite Database (sentinelarc.db)
            # -----------------------------------------------------------------
            db_ok = self._persist_db_record(
                user_id=user_id,
                file_path=saved_path,
                query=query,
                file_size=bytes_written,
                checksum=checksum,
                meta_file_path=meta_path
            )
            if not db_ok:
                await self._send_error_status("Invalid user_id or DB error; skipped DB registration", task_id)
                return

            await self._send_status_update("file_save_complete", 100.0, task_id)

            # Send confirmation result to orchestrator
            save_data = {
                "file_path": saved_path,
                "meta_path": meta_path,
                "html_path": html_path,
                "bytes_written": bytes_written,
                "checksum": checksum,
                "content_length": len(content),
                "save_successful": True,
                "task_id": task_id
            }

            data_message = self.create_message(
                receiver_id=self.orchestrator_id,
                msg_type=ACPMsgType.DATA_SUBMIT,
                payload=DataSubmitPayload(
                    data_type="file_save_result",
                    data=save_data,
                    source="filesystem",
                    task_id=task_id
                ).model_dump()
            )
            await self.send_message(data_message)

            # Broadcast completion log
            log_message = self.create_message(
                topic="logs",
                msg_type=ACPMsgType.LOG_BROADCAST,
                payload=LogBroadcastPayload(
                    level="INFO",
                    message=f"Research report saved to {saved_path} ({bytes_written} bytes, SHA-256: {checksum[:8]})",
                    component=self.agent_id
                ).model_dump()
            )
            await self.send_message(log_message)

        except Exception as e:
            error_msg = f"File save failed for {file_path}: {e}"
            logger.error(f"[{self.agent_id}] {error_msg}", exc_info=True)
            await self._send_error_status(error_msg, task_id)

    @staticmethod
    def _parse_valid_user_id(user_id: Any) -> int | None:
        """Return positive integer user_id or None if missing/invalid."""
        if isinstance(user_id, bool) or user_id is None:
            return None
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return None
        return uid if uid > 0 else None

    def _persist_db_record(
        self,
        user_id: Any,
        file_path: str,
        query: str,
        file_size: int = 0,
        checksum: str = "",
        meta_file_path: str | None = None
    ) -> bool:
        """Insert report metadata into SQLite database with schema compatibility."""
        uid = self._parse_valid_user_id(user_id)
        if uid is None:
            logger.error(
                f"[{self.agent_id}] Invalid or missing user_id ({user_id!r}); "
                f"skipping DB registration for '{file_path}'."
            )
            return False

        try:
            target_db = get_sqlite_path()

            clean_rel_path = file_path.replace("/app/", "")
            clean_meta_path = meta_file_path.replace("/app/", "") if meta_file_path else None

            with closing(sqlite3.connect(target_db, timeout=10)) as conn, conn:
                cursor = conn.cursor()

                # Inspect columns to support both upgraded and legacy tables
                cursor.execute("PRAGMA table_info(reports)")
                cols = {row[1] for row in cursor.fetchall()}

                if "checksum" in cols:
                    cursor.execute(
                        """INSERT INTO reports
                           (user_id, file_path, query, file_size, checksum, meta_file_path, format, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                        (uid, clean_rel_path, query, file_size, checksum, clean_meta_path, "markdown")
                    )
                else:
                    cursor.execute(
                        "INSERT INTO reports (user_id, file_path, query, created_at) "
                        "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                        (uid, clean_rel_path, query)
                    )
            logger.info(
                f"[{self.agent_id}] 🗄️ Database Report record registered via sqlite3 "
                f"(User: {uid}, Path: {clean_rel_path})"
            )
            return True
        except Exception as db_err:
            logger.error(f"[{self.agent_id}] SQLite record registration error: {db_err}")
            return False

    @staticmethod
    def _get_allowed_roots() -> list[Path]:
        raw = os.getenv("ALLOWED_ROOTS", "output,temp,/app/output,/app/temp")
        roots: list[Path] = []
        for root_str in raw.split(","):
            cleaned = root_str.strip()
            if cleaned:
                roots.append(Path(cleaned).resolve())
        return roots

    def _is_path_allowed(self, file_path: str) -> bool:
        """Verify file_path resolves inside configured allowed roots and is not a symlink."""
        try:
            raw_path = Path(file_path)
            if raw_path.is_symlink():
                return False
            target_path = raw_path.resolve()
            for root in self._get_allowed_roots():
                if target_path == root:
                    return False
                if target_path.is_relative_to(root):
                    return True
            return False
        except (OSError, ValueError):
            return False

    async def _send_status_update(self, status: str, progress: float = None, task_id: str = None):
        """Send status update to orchestrator."""
        status_message = self.create_message(
            receiver_id=self.orchestrator_id,
            msg_type=ACPMsgType.STATUS_UPDATE,
            payload=StatusUpdatePayload(
                status=status,
                progress=progress,
                task_id=task_id
            ).model_dump()
        )
        await self.send_message(status_message)

    async def _send_error_status(self, error_message: str, task_id: str = None):
        """Send error status to orchestrator."""
        await self._send_status_update(f"file_save_failed: {error_message}", 0.0, task_id)

    def get_capabilities(self) -> dict[str, Any]:
        """Return agent capabilities."""
        return {
            "agent_type": "file_save_agent",
            "primary_function": "secure_file_operations",
            "supported_tasks": ["save_file"],
            "features": "atomic_writes, sha256_checksums, metadata_sidecars, html_export, sqlite_db_registration",
            "async_capable": True
        }
