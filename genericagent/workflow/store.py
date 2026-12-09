from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
import re
import shutil
import threading
from pathlib import Path

from genericagent.core.redaction import redact_sensitive_text, sanitize
from genericagent.agents.state import (
    atomic_write_json,
    atomic_write_text,
    cross_process_lock,
    ensure_path_budget,
    read_json_retrying,
    read_text_retrying,
)
from genericagent.workflow.models import (
    AgentResult,
    WorkflowEvent,
    WorkflowJob,
    WorkflowRun,
    refresh_workflow_execution_metadata,
)

from genericagent import paths


def copy_tool_summary(value) -> dict:
    return copy.deepcopy(value) if isinstance(value, dict) else {}


def copy_token_usage(value) -> dict:
    return copy.deepcopy(value) if isinstance(value, dict) else {}


from genericagent.workflow.workspace import artifact_ownership_index, workspace_writes_with_writer

PROJECT_ROOT = paths.PROJECT_ROOT
DEFAULT_ROOT = paths.SESSIONS_DIR


def build_artifact_ownership_index(run: WorkflowRun) -> dict[str, list[str]]:
    """Run-level ``path -> writers`` index derived from diff-time ownership.

    A downstream reader needs to know which job produced a file even when the
    producing stage kept no in-process handoff dict (a child process does not).
    It never re-infers a writer from a tool name: the writer is recorded once,
    at workspace-diff time, and this only unions it across the run.
    """
    return artifact_ownership_index(getattr(run, "jobs", None) or [])


# CC parity (m0869_0xd12567a.js Mt()/Co=400): a workflow *preview* is the
# head of the text (whitespace collapsed to one line), capped at 400 chars
# with a trailing ellipsis; the tail is discarded. The full text always
# lives in the durable record / agent transcript and is read on demand.
PREVIEW_CHARS = 400


def preview_text(value, limit: int = PREVIEW_CHARS) -> str:
    """CC-style head preview: ``r.length > Co ? re(r, Co) + "…" : r``."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")


# A named workflow is the GA analogue of CC's "save as named workflow"
# (m1906_0xe19cc02.js). CC keeps the saved name as a display string and only
# ever round-trips it through Workflow({name, args}); GA also has to map it to
# a file on disk, so the canonical name is slugified to a safe file stem.
NAMED_WORKFLOW_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def normalize_named_workflow_name(name: str) -> str:
    """Slugify a workflow name into a safe, stable file stem.

    Raises ``ValueError`` when the name cannot produce a usable stem, so a bad
    name is rejected at save time instead of writing an unreachable file.
    """
    text = str(name or "").strip()
    if not text:
        raise ValueError("workflow name is required")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")
    slug = slug[:64]
    if not slug or not NAMED_WORKFLOW_NAME_RE.match(slug):
        raise ValueError(f"invalid workflow name: {name!r}")
    return slug


_TAIL_WINDOW_BYTES = 64 * 1024

# Statuses that mean "a user/operator stopped this run from outside". A stale
# in-memory row must never be written back over one of these. Kept next to
# _preserve_external_kill because that guard is the only consumer, and the
# runtime's _raise_if_externally_stopped recognises the same two values.
_TERMINAL_STOP_STATUSES = frozenset({"killed", "cancelled"})


def _tail_sequence(journal_path: Path) -> int:
    """Highest ``sequence`` in an append-only journal, reading only its tail.

    The next sequence needs exactly one thing: the last record's sequence. The
    previous implementation re-read and re-parsed the *whole* journal on every
    append, so writing n events cost O(n^2) -- 2000 events spent ~31s inside
    the store. A bounded tail window keeps each append O(1).
    """
    try:
        with journal_path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            window = min(size, _TAIL_WINDOW_BYTES)
            handle.seek(size - window)
            data = handle.read(window)
    except FileNotFoundError:
        return 0
    except OSError:
        return 0
    if not data:
        return 0

    def parse(lines):
        for raw in reversed(lines):
            if not raw.strip():
                continue
            try:
                return int(json.loads(raw.decode("utf-8", "replace")).get("sequence") or 0)
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
        return None

    if window < size:
        # The first line of the window may be cut in half; start after it.
        newline = data.find(b"\n")
        lines = data[newline + 1:].splitlines() if newline != -1 else []
    else:
        lines = data.splitlines()
    found = parse(lines)
    if found is None and window < size:
        # Tail unreadable (e.g. an oversized record): fall back once, so a
        # sequence is never silently reset to 0 and reused.
        try:
            fallback = journal_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return 0
        found = parse(fallback)
    return found or 0


class WorkflowStore:
    def __init__(
        self,
        root: str | Path | None = None,
        *,
        project_workflows_dir: str | Path | None = None,
        user_workflows_dir: str | Path | None = None,
        legacy_workflows_dir: str | Path | None = None,
        named_workflow_resolver=None,
    ):
        self.root = Path(root) if root is not None else paths.SESSIONS_DIR
        self.project_workflows_dir = Path(project_workflows_dir) if project_workflows_dir is not None else None
        self.user_workflows_dir = Path(user_workflows_dir) if user_workflows_dir is not None else None
        self.legacy_workflows_dir = Path(legacy_workflows_dir) if legacy_workflows_dir is not None else None
        self.named_workflow_resolver = named_workflow_resolver

    def create_run(self, run: WorkflowRun) -> WorkflowRun:
        artifact_dir = self._artifact_dir(run.session_id, run.run_id)
        # Check the budget BEFORE the first mkdir: an over-long tree raises WinError 206
        # from `mkdir` on a path the user never chose (e.g. `.../workflows`), which reads as
        # a broken workflow runtime rather than "your workspace path is too deep". The
        # longest file this method writes is `final-result.json` plus the atomic writer's
        # `.<pid>.<tid>.tmp` suffix, so that is what the budget must accommodate.
        ensure_path_budget(
            artifact_dir,
            purpose="creating a workflow run directory",
            suffix_probe=".final-result.json.%d.%d.tmp" % (os.getpid(), threading.get_ident()),
        )
        artifact_dir.mkdir(parents=True, exist_ok=True)
        run.artifact_dir = str(artifact_dir)
        sanitized = sanitize(run.to_dict())
        self._write_json(artifact_dir / "run.json", sanitized)
        self._write_json(artifact_dir / "state.json", sanitized)
        self._write_text(artifact_dir / "script.js", run.script or "")
        (artifact_dir / "journal.jsonl").touch(exist_ok=True)
        final_result = artifact_dir / "final-result.json"
        if not final_result.exists():
            self._write_json(final_result, {})
        self._written_scripts = getattr(self, "_written_scripts", {})
        self._written_scripts[run.run_id] = run.script or ""
        return run

    def save_run(self, run: WorkflowRun) -> WorkflowRun:
        artifact_dir = self._run_dir(run)
        run.artifact_dir = str(artifact_dir)
        # The kill guard is a read-modify-write, so it only works while it is the only one running.
        with cross_process_lock(self._run_lock_path(artifact_dir)):
            self._preserve_external_kill(run, artifact_dir)
            sanitized = sanitize(run.to_dict())
            self._write_json(artifact_dir / "run.json", sanitized)
            self._write_json(artifact_dir / "state.json", sanitized)
            script_text = run.script or ""
            written_scripts = getattr(self, "_written_scripts", None)
            if written_scripts is None:
                written_scripts = self._written_scripts = {}
            script_path = artifact_dir / "script.js"
            if written_scripts.get(run.run_id) != script_text or not script_path.exists():
                self._write_text(script_path, script_text)
                written_scripts[run.run_id] = script_text
        return run

    def load_run(self, run_id: str) -> WorkflowRun:
        artifact_dir = self._find_run_dir(run_id)
        data_path = artifact_dir / "state.json"
        if not data_path.exists():
            data_path = artifact_dir / "run.json"
        data = read_json_retrying(data_path)
        run = WorkflowRun.from_dict(data)
        run.artifact_dir = str(artifact_dir)
        script_path = artifact_dir / "script.js"
        if script_path.exists():
            run.script = read_text_retrying(script_path)
        return run

    def append_event(self, run: WorkflowRun | str, event: WorkflowEvent) -> WorkflowEvent:
        artifact_dir = self._run_dir(run) if isinstance(run, WorkflowRun) else self._find_run_dir(run)
        journal_path = artifact_dir / "journal.jsonl"
        cache = getattr(self, "_journal_seq_cache", None)
        if cache is None:
            cache = self._journal_seq_cache = {}
        jkey = str(journal_path)
        with cross_process_lock(artifact_dir / ".journal.lock"):
            try:
                cur_size = journal_path.stat().st_size
            except FileNotFoundError:
                cur_size = 0
            cached = cache.get(jkey)
            if cached is not None and cached[0] == cur_size:
                current_max = cached[1]
            else:
                current_max = _tail_sequence(journal_path)
            if event.sequence <= current_max:
                event.sequence = current_max + 1
            line = (json.dumps(sanitize(event.to_dict()), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", errors="replace")
            try:
                fh = journal_path.open("ab")
            except FileNotFoundError:
                artifact_dir.mkdir(parents=True, exist_ok=True)
                fh = journal_path.open("ab")
            with fh:
                fh.write(line)
            cache[jkey] = (cur_size + len(line), event.sequence)
        return event

    def append_permission_event(self, run: WorkflowRun, raw_event: dict) -> WorkflowEvent:
        raw_run_id = raw_event.get("runId") or raw_event.get("run_id")
        if raw_run_id and raw_run_id != run.run_id:
            raise ValueError(f"permission event runId mismatch: {raw_run_id} != {run.run_id}")
        event_type = str(raw_event.get("type") or raw_event.get("eventType") or raw_event.get("event_type") or "")
        if event_type not in {"permission_profile_selected", "tool_allowed", "tool_denied"}:
            raise ValueError(f"unsupported permission event type: {event_type}")
        payload = {
            "toolName": raw_event.get("toolName") or raw_event.get("tool_name"),
            "profile": raw_event.get("profile"),
            "decision": raw_event.get("decision"),
            "reason": raw_event.get("reason"),
            "permission": raw_event.get("permission") or {},
        }
        for key, value in raw_event.items():
            if key not in {"type", "eventType", "event_type", "runId", "run_id", "sessionId", "session_id", "jobId", "job_id"} and key not in payload:
                payload[key] = value
        event = WorkflowEvent(
            run_id=run.run_id,
            session_id=run.session_id,
            job_id=raw_event.get("jobId") or raw_event.get("job_id"),
            event_type=event_type,
            sequence=0,
            payload=payload,
        )
        return self.append_event(run, event)

    def write_agent_result(self, run: WorkflowRun, job: WorkflowJob, result: AgentResult) -> str:
        result_ref = f"agents/{job.job_id}/result.json"
        result_path = self._run_dir(run) / result_ref
        result_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_json(result_path, sanitize(result.to_artifact_dict()))
        job.result_ref = result_ref
        metadata = dict(job.metadata) if isinstance(job.metadata, dict) else {}
        metadata["resultSha256"] = self._file_sha256(result_path)
        metadata.pop("resultIntegrity", None)
        job.metadata = metadata
        return result_ref

    def write_test_gate_result(self, run: WorkflowRun, gate_id: str, result: dict) -> str:
        result_ref = f"test-gates/{gate_id}.json"
        result_path = self._run_dir(run) / result_ref
        result_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_json(result_path, sanitize(result))
        return result_ref

    def write_test_failures(self, run: WorkflowRun, text: str) -> str:
        result_ref = "TEST_FAILURES.txt"
        result_path = self._run_dir(run) / result_ref
        self._write_text(result_path, sanitize(text))
        return result_ref

    @staticmethod
    def write_test_failures_to_workspace(workspace: str | Path, text: str) -> str:
        result_path = Path(workspace) / "TEST_FAILURES.txt"
        atomic_write_text(result_path, sanitize(text))
        return "TEST_FAILURES.txt"

    def read_agent_result(self, run: WorkflowRun | str, job: WorkflowJob | str) -> AgentResult:
        artifact_dir = self._run_dir(run) if isinstance(run, WorkflowRun) else self._find_run_dir(run)
        if isinstance(job, WorkflowJob):
            result_ref = job.result_ref or f"agents/{job.job_id}/result.json"
        else:
            result_ref = f"agents/{job}/result.json"
        result_path = artifact_dir / result_ref
        if not result_path.exists():
            raise FileNotFoundError(str(result_path))
        return AgentResult.from_dict(json.loads(result_path.read_text(encoding="utf-8")))

    def write_agent_transcript(self, run: WorkflowRun, job: WorkflowJob, events_or_messages: list[dict]) -> str:
        transcript_ref = f"agents/{job.job_id}/transcript.jsonl"
        transcript_path = self._run_dir(run) / transcript_ref
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        with transcript_path.open("w", encoding="utf-8", errors="replace") as fh:
            for event in events_or_messages:
                fh.write(json.dumps(sanitize(event), ensure_ascii=False, separators=(",", ":")) + "\n")
        return transcript_ref

    def live_telemetry_path(self, run: WorkflowRun | str, job_id: str) -> Path:
        artifact_dir = self._run_dir(run) if isinstance(run, WorkflowRun) else self._find_run_dir(run)
        return artifact_dir / "agents" / str(job_id) / "live.json"

    def write_job_live_telemetry(self, run: WorkflowRun | str, job_id: str, payload: dict) -> None:
        """Persist one running child's live turn/tool/token counters.

        A child only writes its transcript when the job *ends*, so a
        multi-minute child used to be a frozen row in the UI. This file is a
        UI observation channel only: it never feeds a durable contract check,
        and ``workflow-progress.json`` stays the single durable snapshot.
        """
        if not isinstance(payload, dict):
            return
        path = self.live_telemetry_path(run, job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write_json(path, sanitize(payload))

    def read_job_live_telemetry(self, run: WorkflowRun | str, job_id: str) -> dict | None:
        path = self.live_telemetry_path(run, job_id)
        if not path.exists():
            return None
        try:
            payload = read_json_retrying(path)
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def copy_agent_transcript(self, source_run: WorkflowRun | str, source_ref: str, target_run: WorkflowRun, target_job: WorkflowJob) -> str | None:
        if not source_ref:
            return None
        source_path = self._run_dir(source_run) / source_ref if isinstance(source_run, WorkflowRun) else self._find_run_dir(source_run) / source_ref
        if not source_path.exists():
            return None
        target_ref = f"agents/{target_job.job_id}/transcript.jsonl"
        target_path = self._run_dir(target_run) / target_ref
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with source_path.open("r", encoding="utf-8", errors="replace") as source_fh:
            with target_path.open("w", encoding="utf-8", errors="replace") as target_fh:
                for line in source_fh:
                    if not line.strip():
                        continue
                    row = sanitize(json.loads(line))
                    target_fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        return target_ref

    def write_final_result(self, run: WorkflowRun, payload: dict) -> str:
        result_ref = "final-result.json"
        self._write_json(self._run_dir(run) / result_ref, sanitize(payload))
        run.result_ref = result_ref
        return result_ref

    def write_final_audit(self, run: WorkflowRun, payload: dict) -> str:
        """Render final-audit.md for full-contract runs from recorded facts.

        Everything here comes from host-side records (the plan's computed eval
        contract, test gate summaries, acceptance/integration metadata). No
        agent prose is read, so the audit cannot be talked into passing.
        """

        metadata = run.metadata if isinstance(run.metadata, dict) else {}
        eval_contract = metadata.get("evalContract") if isinstance(metadata.get("evalContract"), dict) else {}
        surfaces = [item for item in eval_contract.get("sharedSurfaces") or [] if isinstance(item, dict)]
        gates = [gate for gate in (payload.get("testGates") or metadata.get("testGates") or []) if isinstance(gate, dict)]
        payload = payload if isinstance(payload, dict) else {}
        outcome = str(payload.get("status") or run.status or "unknown")

        if not surfaces:
            audit_status = "insufficient_evidence"
        elif outcome == "succeeded" and str(metadata.get("integrationStatus") or "") == "accepted":
            audit_status = "passed"
        else:
            audit_status = "failed"

        lines = [
            "# Final audit",
            "",
            "## Eval contract",
            f"- level: {eval_contract.get('level') or 'unknown'}",
            f"- outcome: {eval_contract.get('outcome') or 'unknown'}",
            f"- shared surfaces: {len(surfaces)}",
            f"- required checks: {', '.join(str(item) for item in eval_contract.get('requiredChecks') or []) or 'none'}",
            f"- blocking conditions: {', '.join(str(item) for item in eval_contract.get('blockingConditions') or []) or 'none'}",
            "",
            "## Shared surfaces",
        ]
        if surfaces:
            lines.extend(["| surface | producer | consumers | structured |", "| --- | --- | --- | --- |"])
            for surface in surfaces:
                consumers = ", ".join(str(item) for item in surface.get("consumers") or []) or "none"
                lines.append(
                    f"| {surface.get('surface') or 'unknown'} | {surface.get('producer') or 'unknown'} | {consumers} | {bool(surface.get('structured'))} |"
                )
        else:
            lines.append("- none enumerated: the plan declared no producer/consumer handoff")
        plan_validation = str(metadata.get("planValidation") or ("pass" if metadata.get("workflowContractRefs") else "unknown"))
        lines.extend(["", "## Checks applied", f"- plan_validation: {plan_validation}"])
        acceptance_status = str(metadata.get("acceptanceStatus") or "not_recorded")
        lines.append(f"- acceptance: {acceptance_status}")
        if metadata.get("acceptanceFailures"):
            lines.extend(f"  - {item}" for item in metadata["acceptanceFailures"])
        if gates:
            for gate in gates:
                lines.append(
                    f"- test gate {gate.get('gateId') or 'unknown'}: {gate.get('status') or 'unknown'}"
                    f" (pass={gate.get('passCount', 0)}, fail={gate.get('failCount', 0)})"
                )
        else:
            lines.append("- test gates: not_applicable")
        lines.extend(
            [
                "",
                "## Integration",
                f"- integrationStatus: {metadata.get('integrationStatus') or 'unknown'}",
                f"- finalAuditStatus: {audit_status}",
                f"- executionOutcome: {metadata.get('executionOutcome') or outcome}",
                f"- run status: {outcome}",
            ]
        )
        if metadata.get("integrationIssues"):
            lines.append("- integrationIssues:")
            lines.extend(f"  - {item}" for item in metadata["integrationIssues"])
        if run.error:
            lines.append(f"- error: {redact_sensitive_text(str(run.error))}")

        audit_ref = "final-audit.md"
        self._write_text(self._run_dir(run) / audit_ref, sanitize("\n".join(lines) + "\n"))
        metadata = dict(metadata)
        metadata["finalAuditStatus"] = audit_status
        metadata["finalAuditRef"] = audit_ref
        run.metadata = metadata
        return audit_ref

    def write_workflow_progress(self, run: WorkflowRun) -> str:
        progress_ref = "workflow-progress.json"
        metadata = run.metadata if isinstance(run.metadata, dict) else {}
        progress = {
            "runId": run.run_id,
            "sessionId": run.session_id,
            "status": run.status,
            # Two roots, stated explicitly so no reader has to guess. Per-job
            # ``resultRef``/``transcriptRef`` are run-internal and resolve under
            # ``runArtifactDir``; ``observedArtifacts``/``artifactRefs`` are
            # workspace relative and resolve under ``workspacePath``. Joining a
            # ``resultRef`` onto ``workspacePath`` is what made the durable
            # result look missing to the GA agent.
            "runArtifactDir": str(run.artifact_dir) if run.artifact_dir else None,
            "workspacePath": metadata.get("workspacePath"),
            "workspaceBasePath": metadata.get("workspaceBasePath"),
            "workflowIssues": copy.deepcopy((run.metadata or {}).get("workflowIssues") or []),
            "workflowProgress": [self._build_job_progress(run, job, index) for index, job in enumerate(run.jobs, start=1)],
        }
        for key in ("mode", "riskLevel", "orchestration", "approvalGate"):
            if key in metadata:
                progress[key] = copy.deepcopy(metadata[key])
        if "childSummary" in metadata:
            progress["childSummary"] = copy.deepcopy(metadata["childSummary"])
        if "executionOutcome" in metadata:
            progress["executionOutcome"] = metadata["executionOutcome"]
        if "acceptanceStatus" in metadata:
            progress["acceptanceStatus"] = metadata["acceptanceStatus"]
            progress["acceptanceFailures"] = copy.deepcopy(metadata.get("acceptanceFailures") or [])
        for key in ("integrationStatus", "integrationIssues", "finalAuditStatus"):
            if key in metadata:
                progress[key] = copy.deepcopy(metadata[key])
        if "artifactCollisions" in metadata:
            progress["artifactCollisions"] = copy.deepcopy(metadata["artifactCollisions"])
        ownership = build_artifact_ownership_index(run)
        if ownership:
            progress["artifactOwnership"] = ownership
        self._write_json(self._run_dir(run) / progress_ref, sanitize(progress))
        return progress_ref

    def _build_job_progress(self, run: WorkflowRun, job: WorkflowJob, index: int) -> dict:
        result = None
        if job.result_ref:
            try:
                result = self.read_agent_result(run, job)
            except FileNotFoundError:
                result = None
        transcript_ref = job.metadata.get("transcriptRef") or (result.transcript_ref if result else None)
        transcript_events = self.read_agent_transcript_events(run, transcript_ref) if transcript_ref else []
        tool_calls = self._extract_tool_calls(transcript_events)
        loaded_skills = self._extract_loaded_skills(transcript_events)
        capabilities = self._extract_capability_summary(transcript_events)
        tool_summary = copy_tool_summary(result.tool_summary if result else job.metadata.get("toolSummary") or {})
        allowed_tools = list(tool_summary.get("allowedTools") or self._extract_permission_tools(transcript_events, "tool_allowed"))
        denied_tools = list(tool_summary.get("deniedTools") or self._extract_permission_tools(transcript_events, "tool_denied"))
        skill_load_events = self._extract_skill_load_events(transcript_events)
        payload = result.payload if result else {}

        def _absolute(ref):
            if not ref or not run.artifact_dir:
                return None
            return str(Path(run.artifact_dir) / ref)

        handoff = copy.deepcopy(job.metadata.get("handoff") or {}) if isinstance(job.metadata, dict) else {}
        if not isinstance(handoff, dict):
            handoff = {}
        readable_ref = handoff.get("readableResultRef")
        readable_path = handoff.get("resultPath")
        if readable_ref:
            # ``resultRef`` alone is relative to the run's internal artifact
            # directory, so a reader that only knows the run workspace joins it
            # onto the wrong root and finds nothing. Publish the host's readable
            # copy and keep the internal ref under an explicit name.
            handoff["runInternalResultRef"] = job.result_ref
            handoff["resultRef"] = readable_ref

        progress = {
            "type": "workflow_agent",
            "index": index,
            "agentId": job.job_id,
            "jobId": job.job_id,
            "label": job.metadata.get("label"),
            "phase": job.phase,
            "phaseTitle": job.phase,
            "state": job.status,
            # ``resultRef``/``transcriptRef`` are run-internal refs; the absolute
            # ``*Path`` beside each one is the fully resolved location, so a
            # reader never has to join a ref onto the wrong root and conclude the
            # file is missing.
            "resultRef": readable_ref or job.result_ref,
            "resultPath": readable_path or _absolute(job.result_ref),
            "runInternalResultRef": job.result_ref,
            "transcriptRef": transcript_ref,
            "transcriptPath": _absolute(transcript_ref),
            "lastToolName": tool_calls[-1] if tool_calls else None,
            "lastToolSummary": self._last_tool_summary(transcript_events),
            "toolCalls": tool_calls,
            "skillToolCalls": tool_calls.count("load_skill"),
            "skillLoadEvents": skill_load_events,
            "allowedTools": allowed_tools,
            "deniedTools": denied_tools,
            "loadedSkills": loaded_skills,
            "missingRequiredSkills": [],
            "capability": copy.deepcopy(capabilities),
            "capabilities": capabilities,
            "tokenUsage": copy_token_usage(result.token_usage if result else job.metadata.get("tokenUsage") or {}),
            "promptPreview": self._preview(job.prompt),
            "resultPreview": self._preview(payload.get("summary") if isinstance(payload, dict) and payload.get("summary") is not None else payload),
            "error": job.error,
            "schemaValidation": copy.deepcopy(job.metadata.get("schemaValidation") or {}),
            "handoff": handoff,
            "retryPolicy": copy.deepcopy(job.metadata.get("retryPolicy") or {}),
            # Ground truth of files the child actually wrote, so the UI and the
            # Ink handoff can carry resolvable workspace paths instead of the
            # plan's semantic labels ("synthesis").
            "observedArtifacts": [
                {"path": entry["path"], "writer": entry["writer"]}
                for entry in workspace_writes_with_writer(job.metadata.get("observedArtifacts"))
            ],
        }
        return progress

    def _read_agent_transcript_events(self, run: WorkflowRun, transcript_ref: str | None) -> list[dict]:
        return self.read_agent_transcript_events(run, transcript_ref)

    def read_agent_transcript_events(
        self,
        run: WorkflowRun | str,
        transcript_ref: str | None,
        *,
        max_bytes: int = 64_000,
        max_events: int = 256,
    ) -> list[dict]:
        """Return transcript events without positional bias.

        A transcript grows append-only and can be hundreds of KB once a child
        pastes file contents into tool calls. Reading a fixed head window made
        late evidence (for example an artifact readback after a large write)
        invisible: the runtime then failed a run whose evidence was physically
        present. ``max_bytes`` is therefore a per-line safety bound, not a
        scan window; the file is streamed end to end and ``max_events`` bounds
        the returned list.
        """

        if not transcript_ref:
            return []
        max_bytes = max(0, int(max_bytes))
        max_events = max(0, int(max_events))
        if max_bytes == 0 or max_events == 0:
            return []
        artifact_dir = self._run_dir(run) if isinstance(run, WorkflowRun) else self._find_run_dir(run)
        ref_path = Path(str(transcript_ref))
        if ref_path.is_absolute() or ".." in ref_path.parts:
            raise ValueError("transcript_ref must stay within the workflow artifact directory")
        artifact_root = artifact_dir.resolve()
        transcript_path = (artifact_dir / ref_path).resolve()
        if transcript_path != artifact_root and artifact_root not in transcript_path.parents:
            raise ValueError("transcript_ref must stay within the workflow artifact directory")
        if not transcript_path.exists():
            return []

        events: list[dict] = []
        with transcript_path.open("rb") as fh:
            for raw_line in fh:
                if len(events) >= max_events:
                    break
                if len(raw_line) > max_bytes:
                    # Oversized tool payloads stay useful for evidence via
                    # parsing the JSON head; decode a bounded prefix so an
                    # enormous log line cannot blow up memory.
                    raw_line = raw_line[:max_bytes]
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    events.append(sanitize(event))
        return events

    @staticmethod
    def _extract_tool_calls(events: list[dict]) -> list[str]:
        return [event.get("toolName") for event in events if event.get("type") == "tool_call" and event.get("toolName")]

    @staticmethod
    def _extract_permission_tools(events: list[dict], event_type: str) -> list[str]:
        return [event.get("toolName") for event in events if event.get("type") == event_type and event.get("toolName")]

    @staticmethod
    def _extract_skill_load_events(events: list[dict]) -> list[dict]:
        skill_events: list[dict] = []
        for event in events:
            if event.get("type") != "tool_result" or event.get("toolName") != "load_skill":
                continue
            data = event.get("data")
            if not isinstance(data, dict):
                continue
            item = {
                "name": data.get("name"),
                "status": data.get("status"),
                "source": data.get("source"),
                "path": data.get("path"),
                "baseDir": data.get("base_dir"),
                "allowedTools": data.get("allowed_tools") or [],
            }
            cleaned = {key: value for key, value in item.items() if value not in (None, "", [])}
            if cleaned:
                skill_events.append(cleaned)
        return skill_events


    @staticmethod
    def _extract_loaded_skills(events: list[dict]) -> list[str]:
        loaded: list[str] = []
        for event in events:
            if event.get("type") != "tool_call" or event.get("toolName") != "load_skill":
                continue
            args = event.get("args") or {}
            skill = args.get("skill") or args.get("name") or args.get("skill_name")
            if isinstance(skill, str) and skill and skill not in loaded:
                loaded.append(skill)
        for event in events:
            if event.get("type") != "tool_result" or event.get("toolName") != "load_skill":
                continue
            data = event.get("data") or {}
            skill = data.get("name") if isinstance(data, dict) else None
            if isinstance(skill, str) and skill and skill not in loaded:
                loaded.append(skill)
        return loaded

    @staticmethod
    def _extract_capability_summary(events: list[dict]) -> dict:
        capabilities = {}
        for event in events:
            if event.get("type") == "capability_snapshot" and isinstance(event.get("capabilities"), dict):
                capabilities = event.get("capabilities") or {}
        mcp_discovery = capabilities.get("mcpDiscovery") if isinstance(capabilities.get("mcpDiscovery"), dict) else {}
        mcp_tool_names = capabilities.get("mcpToolNames") if isinstance(capabilities.get("mcpToolNames"), list) else []
        return {
            "loadSkillAvailable": bool(capabilities.get("loadSkillAvailable")),
            "fileReadAvailable": bool(capabilities.get("fileReadAvailable")),
            "mcpDiscoveryStatus": mcp_discovery.get("status"),
            "mcpDiscoveryInjectedToolCount": mcp_discovery.get("injectedToolCount"),
            "mcpToolCount": len(mcp_tool_names),
        }

    @staticmethod
    def _last_tool_summary(events: list[dict]) -> str | None:
        for event in reversed(events):
            if event.get("type") != "tool_result" or not event.get("toolName"):
                continue
            data = event.get("data")
            if isinstance(data, dict):
                for key in ("path", "file", "name", "status", "error"):
                    if data.get(key):
                        return str(data.get(key))[:160]
        return None

    @staticmethod
    def _preview(value, limit: int = PREVIEW_CHARS) -> str:
        # Single canonical implementation (see ``preview_text``): CC's
        # 400-char head preview with a trailing ellipsis.
        return preview_text(value, limit)

    def replay_events(self, run_id: str) -> list[WorkflowEvent]:
        artifact_dir = self._find_run_dir(run_id)
        journal_path = artifact_dir / "journal.jsonl"
        if not journal_path.exists():
            return []
        events: list[WorkflowEvent] = []
        for line in journal_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            events.append(WorkflowEvent.from_dict(json.loads(line)))
        return events

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _mark_corrupt_result_artifacts_stale(self, run: WorkflowRun) -> bool:
        changed = False
        for job in run.jobs:
            if job.status not in {"succeeded", "cached"} or not job.result_ref:
                continue
            expected = (job.metadata or {}).get("resultSha256") if isinstance(job.metadata, dict) else None
            if not expected:
                continue
            result_path = self._run_dir(run) / job.result_ref
            actual = self._file_sha256(result_path) if result_path.is_file() else None
            if actual == expected:
                continue
            job.status = "stale"
            job.error = "result artifact integrity check failed; result artifact integrity must be revalidated"
            metadata = dict(job.metadata) if isinstance(job.metadata, dict) else {}
            metadata["resultIntegrity"] = "missing" if actual is None else "checksum_mismatch"
            job.metadata = metadata
            changed = True
        return changed

    def project_resume_state(self, run_id: str) -> WorkflowRun:
        run = self.load_run(run_id)
        changed = self._mark_corrupt_result_artifacts_stale(run)
        if run.status == "running":
            run.status = "interrupted"
            changed = True
        for job in run.jobs:
            if job.status == "running":
                job.status = "stale"
                changed = True
        running_job_ids = {
            event.job_id
            for event in self.replay_events(run_id)
            if event.event_type in {"job_running", "agent_started"} and event.job_id
        }
        known_job_ids = {job.job_id for job in run.jobs}
        for job_id in sorted(running_job_ids - known_job_ids):
            run.jobs.append(WorkflowJob(job_id=job_id, status="stale"))
            changed = True
        if changed:
            self.append_event(
                run,
                WorkflowEvent(
                    run_id=run.run_id,
                    session_id=run.session_id,
                    event_type="workflow_interrupted",
                    sequence=0,
                ),
            )
            refresh_workflow_execution_metadata(run)
            self.save_run(run)
            self.write_workflow_progress(run)
        return run

    def _artifact_dir(self, session_id: str, run_id: str) -> Path:
        return self.root / session_id / "workflows" / run_id

    def _run_dir(self, run: WorkflowRun) -> Path:
        if run.artifact_dir:
            return Path(run.artifact_dir)
        return self._artifact_dir(run.session_id, run.run_id)

    def _find_run_dir(self, run_id: str) -> Path:
        matches = list(self.root.glob(f"*/workflows/{run_id}"))
        if not matches:
            raise FileNotFoundError(run_id)
        return matches[0]

    def list_runs(self, *, session_id: str | None = None) -> list[WorkflowRun]:
        """List runs, optionally scoped to one session.

        CC keeps the workflow history per session (``/workflows`` shows
        "No dynamic workflows in this session."), and ``temp/sessions`` is
        shared by every GA session, so an unscoped ``list_runs`` grows without
        bound and made the Ink agent read model (``list_records`` /
        ``events_since``) take seconds per call. Callers that only care about
        the live session must pass ``session_id``.
        """
        scope = str(session_id or "").strip()
        pattern = f"{scope}/workflows/*/state.json" if scope else "*/workflows/*/state.json"
        run_ids = sorted({path.parent.name for path in self.root.glob(pattern)})
        return [self.load_run(run_id) for run_id in run_ids]

    # -- Named workflow library -------------------------------------------
    #
    # CC evidence: m1906_0xe19cc02.js saves the run's script under a name taken
    # from ``meta.name`` (or a slug of the summary) and warns
    # ``"... already exists. Press Enter again to overwrite, or change the
    # name."``. GA stores one JSON document per name under
    # ``<root>/named-workflows/<slug>.json``; ``overwrite`` is the explicit
    # second press.

    @property
    def named_workflows_dir(self) -> Path:
        if self.project_workflows_dir is not None:
            return self.project_workflows_dir
        return self.root / "named-workflows"

    def _named_scope_roots(self) -> list[tuple[str, Path]]:
        roots: list[tuple[str, Path]] = []
        if self.project_workflows_dir is not None:
            roots.append(("project", self.project_workflows_dir))
        if self.user_workflows_dir is not None:
            roots.append(("user", self.user_workflows_dir))
        if self.legacy_workflows_dir is not None:
            roots.append(("legacy", self.legacy_workflows_dir))
        if not roots:
            roots.append(("legacy", self.named_workflows_dir))
        return roots

    def _named_definition_path(self, name: str, scope: str = "auto") -> tuple[str, Path]:
        slug = normalize_named_workflow_name(name)
        scope = str(scope or "auto").strip().lower()
        if scope not in {"auto", "project", "user", "legacy"}:
            raise ValueError(f"unknown named workflow scope: {scope!r}")
        roots = self._named_scope_roots()
        if scope == "auto":
            for root_scope, directory in roots:
                path = directory / f"{slug}.json"
                if path.is_file():
                    return root_scope, path
            candidates = ", ".join(f"{root_scope}:{directory}" for root_scope, directory in roots)
            raise FileNotFoundError(f"{slug} (candidates: {candidates})")
        for root_scope, directory in roots:
            if root_scope == scope:
                return root_scope, directory / f"{slug}.json"
        raise FileNotFoundError(f"{slug} (scope {scope} is not configured)")

    def save_named_workflow(
        self,
        name: str,
        script: str,
        *,
        scope: str | None = None,
        source_run_id: str | None = None,
        description: str | None = None,
        overwrite: bool = False,
    ) -> dict:
        script = str(script or "")
        if not script.strip():
            raise ValueError("workflow script is required")
        slug = normalize_named_workflow_name(name)
        # New callers with a configured project library save project-scoped by
        # default. The historical store has no project/user split, so its
        # direct ``WorkflowStore(root=...)`` API keeps the legacy location.
        if scope is None:
            scope = "project" if self.project_workflows_dir is not None else "legacy"
        root_scope, path = self._named_definition_path(name, scope=scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not overwrite:
            raise FileExistsError(slug)
        record = {
            "name": slug,
            "requestedName": str(name or "").strip(),
            "description": (str(description).strip() if description else None),
            "script": script,
            "scriptBytes": len(script.encode("utf-8")),
            "scriptHash": hashlib.sha256(script.encode("utf-8")).hexdigest(),
            "sourceRunId": str(source_run_id) if source_run_id else None,
            "savedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "scope": root_scope,
            "sourcePath": str(path),
        }
        self._write_json(path, record)
        return {key: value for key, value in record.items() if key != "script"}

    def load_named_workflow(self, name: str, *, scope: str = "auto") -> dict:
        root_scope, path = self._named_definition_path(name, scope=scope)
        if not path.exists():
            raise FileNotFoundError(normalize_named_workflow_name(name))
        data = read_json_retrying(path)
        if not isinstance(data, dict) or not isinstance(data.get("script"), str):
            raise ValueError(f"named workflow {normalize_named_workflow_name(name)!r} is corrupt")
        data.setdefault("scope", root_scope)
        data.setdefault("sourcePath", str(path))
        return data

    def list_named_workflows(self, *, include_shadowed: bool = False) -> list[dict]:
        by_name: dict[str, dict] = {}
        records: list[dict] = []
        for root_scope, directory in self._named_scope_roots():
            if not directory.exists():
                continue
            for path in sorted(directory.glob("*.json")):
                try:
                    data = read_json_retrying(path)
                except Exception:
                    continue
                if not isinstance(data, dict) or not isinstance(data.get("script"), str):
                    continue
                name = str(data.get("name") or path.stem)
                if name in by_name:
                    if str(by_name[name].get("scope")) == "project":
                        by_name[name]["user_shadowed"] = root_scope != "project"
                    if not include_shadowed:
                        continue
                item = {key: value for key, value in data.items() if key != "script"}
                item["scope"] = root_scope
                item["sourcePath"] = str(path)
                by_name.setdefault(name, item)
                records.append(item)
        records.sort(key=lambda item: str(item.get("name") or ""))
        return records

    def _preserve_external_kill(self, run: WorkflowRun, artifact_dir: Path) -> None:
        """Carry a terminal stop status that landed on disk onto the row about to be written.

        Callers must already hold `_run_lock_path`: this reads the row it is about to overwrite,
        so an unserialized copy loses exactly the stop it exists to preserve.

        Both stop states count, not just `killed`. `_raise_if_externally_stopped`
        (runtime.py) treats `killed` and `cancelled` identically -- the user
        pressing stop and the run being killed must both halt the workflow. The
        guard originally only carried `killed`, so an external `cancelled` was
        written over by the scheduler's next `save_run` of its stale in-memory
        row and the run continued to its deadline. Measured: a stale save turned
        a persisted `cancelled` back into `running`.
        """
        if run.status in _TERMINAL_STOP_STATUSES:
            return
        state_path = artifact_dir / "state.json"
        if not state_path.exists():
            return
        current = WorkflowRun.from_dict(read_json_retrying(state_path))
        if current.status not in _TERMINAL_STOP_STATUSES:
            return
        run.status = current.status
        run.error = current.error

    @staticmethod
    def _run_lock_path(artifact_dir: Path) -> Path:
        # Leading dot so it never matches the `*/workflows/*/state.json` scan in the Ink bridge.
        return artifact_dir / ".run.lock"

    @staticmethod
    def _write_json(path: Path, data: dict):
        # tmp + os.replace, so a concurrent `load_run` sees either the old row or the new one.
        # `write_text` truncates first, which produced 11k+ JSONDecodeErrors in 2 seconds under
        # three writers — and `WorkflowRuntime._safe_load_current_run` turns each one into a
        # silently stale row, i.e. another way to miss a kill.
        atomic_write_json(path, data)

    @staticmethod
    def _write_text(path: Path, text: str):
        atomic_write_text(path, text)
