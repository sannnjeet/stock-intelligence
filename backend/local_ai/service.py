"""Runs the local-AI tasks: budget, recording, apply-or-suggest, revert.

With ``local_ai.enabled: false`` - the default - :meth:`LocalAiService.run`
returns at once having done nothing, and nothing else in the system calls a
model. That is the spec's "core system works without Ollama".
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from backend.database.base import Database
from backend.local_ai.client import LocalAiUnavailable, OllamaClient
from backend.local_ai.tasks import TASKS, TASKS_BY_NAME, Case, Task, Verdict
from backend.utils.logging_setup import get_logger
from backend.utils.timeutils import now_utc, to_db

logger = get_logger(__name__)

#: Cases settled without the model cost no budget, but are still bounded so
#: one run cannot sweep a very long queue at once.
MAX_DETERMINISTIC_PER_RUN = 1000

#: Longest stored copy of a prompt or reply.
_KEEP = 4000


@dataclass(slots=True)
class AiRunReport:
    skipped: str | None = None
    calls: int = 0
    budget: int = 0
    by_task: dict[str, dict[str, int]] = field(default_factory=dict)

    def count(self, task: str, outcome: str) -> None:
        bucket = self.by_task.setdefault(task, {})
        bucket[outcome] = bucket.get(outcome, 0) + 1

    def summary(self) -> str:
        if self.skipped:
            return f"local AI skipped: {self.skipped}"
        parts = [
            f"{task}: " + ", ".join(f"{n} {o}" for o, n in sorted(counts.items()))
            for task, counts in self.by_task.items()
        ]
        return f"{self.calls} of {self.budget} model calls used; " + ("; ".join(parts) or "nothing to do")

    def to_dict(self) -> dict[str, Any]:
        return {"skipped": self.skipped, "calls": self.calls, "budget": self.budget, "by_task": self.by_task}


class LocalAiService:
    def __init__(self, db: Database, settings, *, client: OllamaClient | None = None) -> None:
        self.db = db
        self.settings = settings
        self.config = settings.local_ai
        self.client = client or OllamaClient.from_settings(settings)

    # ---------------------------------------------------------------- status

    def enabled_tasks(self) -> list[str]:
        flags = self.config.tasks
        return [task.name for task in TASKS if getattr(flags, task.name, False)]

    def status(self, *, probe: bool = True) -> dict[str, Any]:
        counts = self.db.query(
            "SELECT task, outcome, COUNT(*) AS n FROM ai_decisions "
            "WHERE reverted_at IS NULL GROUP BY task, outcome"
        )
        by_task: dict[str, dict[str, int]] = {}
        for row in counts:
            by_task.setdefault(row["task"], {})[row["outcome"]] = row["n"]
        server = self.client.status() if (probe and self.config.enabled) else None
        return {
            "enabled": self.config.enabled,
            "provider": self.config.provider,
            "model": self.config.model,
            "base_url": self.config.base_url,
            "apply_changes": self.config.apply_changes,
            "max_calls_per_run": self.config.max_calls_per_run,
            "tasks": {task.name: bool(getattr(self.config.tasks, task.name, False)) for task in TASKS},
            "server": server,
            "usable": bool(self.config.enabled and server and server["reachable"] and server["model_available"]),
            "decisions": by_task,
            "last_decision_at": self.db.scalar("SELECT MAX(created_at) FROM ai_decisions"),
            "note": (
                "Disabled: the system runs entirely on deterministic processing."
                if not self.config.enabled
                else "Only cases the deterministic pipeline could not settle are sent, and "
                "every answer is checked before anything changes."
            ),
        }

    # ------------------------------------------------------------------- run

    def run(self, *, tasks: list[str] | None = None, budget: int | None = None) -> AiRunReport:
        budget = self.config.max_calls_per_run if budget is None else budget
        report = AiRunReport(budget=budget)
        if not self.config.enabled:
            report.skipped = "local_ai.enabled is false in config"
            return report
        names = [n for n in (tasks or self.enabled_tasks()) if n in TASKS_BY_NAME]
        if not names:
            report.skipped = "no local-AI task is switched on under local_ai.tasks"
            return report

        server = self.client.status()
        if not server["reachable"] or not server["model_available"]:
            report.skipped = server["error"] or "the local model is not available"
            logger.warning("local AI: %s - continuing without it", report.skipped)
            return report

        runners = [TASKS_BY_NAME[n](self.db, self.settings) for n in names]
        iterators = {task.name: iter(task.cases()) for task in runners}

        # Round-robin, one model call per task per turn, so a long queue in
        # one task cannot use the whole budget.
        active = list(runners)
        while active and report.calls < budget:
            for task in list(active):
                if report.calls >= budget:
                    break
                case = self._next_needing_model(task, iterators[task.name], report)
                if case is None:
                    active.remove(task)
                    continue
                report.calls += 1
                self._ask(task, case, report)

        logger.info("local AI: %s", report.summary())
        return report

    def _next_needing_model(self, task: Task, cases, report: AiRunReport) -> Case | None:
        """The next case the model is needed for, settling others on the way.

        A case the deterministic re-check settles costs no model call. It is
        recorded either way; the stale queue item is closed only when
        ``apply_changes`` allows changing anything.
        """
        for case in cases:
            verdict = task.precheck(case)
            if verdict is None:
                return case
            settled = sum(c.get("resolved_without_model", 0) for c in report.by_task.values())
            if settled >= MAX_DETERMINISTIC_PER_RUN:
                return None
            case.input_hash = self._hash(task, case)
            if case.subject_type == "review_item" and self.config.apply_changes:
                task._resolve_review_item(case.subject_id, verdict.reason)
            self._record(task, case, verdict, response=None, previous={}, applied={})
            report.count(task.name, "resolved_without_model")
        return None

    def _ask(self, task: Task, case: Case, report: AiRunReport) -> None:
        case.input_hash = self._hash(task, case)
        try:
            result = self.client.chat_json(task.system, case.prompt, max_tokens=task.max_tokens)
        except LocalAiUnavailable as exc:
            self._record(task, case, Verdict("error", str(exc)[:500]), response=None, previous={}, applied={})
            report.count(task.name, "error")
            return

        if result.parsed is None:
            verdict = Verdict("reject", "the reply was not valid JSON")
        else:
            try:
                verdict = task.judge(case, result.parsed)
            except Exception as exc:  # a malformed reply must not stop the run
                verdict = Verdict("reject", f"could not read the reply: {type(exc).__name__}: {exc}")

        previous: dict = {}
        applied: dict = {}
        outcome = verdict.outcome
        if verdict.outcome in ("apply", "suggest"):
            if self.config.apply_changes:
                with self.db.transaction():
                    previous, applied = task.apply(case, verdict)
                    if case.subject_type == "review_item" and task.name == "ambiguous_categorization":
                        choice = verdict.payload.get("event_type") or "no event type"
                        task._resolve_review_item(
                            case.subject_id, f"local model chose {choice}: {verdict.reason}"[:500]
                        )
                outcome = "applied" if verdict.outcome == "apply" else "suggested"
            else:
                outcome = "suggested"
        elif verdict.outcome == "no_change" and task.name == "ambiguous_categorization" and self.config.apply_changes:
            task._resolve_review_item(case.subject_id, f"local model agreed with the classifier: {verdict.reason}"[:500])

        self._record(
            task, case, Verdict(outcome, verdict.reason, verdict.payload),
            response=result, previous=previous, applied=applied,
        )
        report.count(task.name, outcome)

    # ------------------------------------------------------------- recording

    def _hash(self, task: Task, case: Case) -> str:
        from backend.local_ai.tasks import _hash

        return _hash(task.name, task.prompt_version, case.subject_type, case.subject_id, case.prompt)

    def _record(self, task: Task, case: Case, verdict: Verdict, *, response, previous, applied) -> int:
        return self.db.insert(
            "ai_decisions",
            {
                "task": task.name,
                "subject_type": case.subject_type,
                "subject_id": case.subject_id,
                "model": response.model if response else (self.config.model if verdict.outcome != "resolved_without_model" else None),
                "prompt_version": task.prompt_version,
                "input_hash": case.input_hash or self._hash(task, case),
                "request_json": json.dumps({"system": task.system, "user": case.prompt})[:_KEEP],
                "response_text": (response.text[:_KEEP] if response else None),
                "parsed_json": json.dumps(response.parsed) if response and response.parsed else None,
                "outcome": verdict.outcome,
                "reason": verdict.reason[:1000] if verdict.reason else None,
                "previous_json": json.dumps(previous) if previous else None,
                "applied_json": json.dumps(applied or verdict.payload or {}) or None,
                "duration_ms": response.duration_ms if response else None,
                "created_at": to_db(now_utc()),
            },
        )

    # ---------------------------------------------------------------- revert

    def revert(self, decision_id: int) -> dict[str, Any]:
        """Undo one applied decision from its recorded previous values."""
        decision = self.db.query_one("SELECT * FROM ai_decisions WHERE id = ?", [decision_id])
        if decision is None:
            raise LookupError(f"no AI decision with id {decision_id}")
        if decision["reverted_at"]:
            raise ValueError("this decision has already been reverted")
        if decision["outcome"] not in ("applied", "suggested"):
            raise ValueError(f"a decision with outcome {decision['outcome']!r} changed nothing")
        task = TASKS_BY_NAME[decision["task"]](self.db, self.settings)
        with self.db.transaction():
            task.revert(dict(decision))
            self.db.execute(
                "UPDATE ai_decisions SET reverted_at = ? WHERE id = ?",
                [to_db(now_utc()), decision_id],
            )
        return dict(self.db.query_one("SELECT * FROM ai_decisions WHERE id = ?", [decision_id]))

    # --------------------------------------------------------------- reading

    def decisions(self, *, task: str | None = None, outcome: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses, params = [], []
        if task:
            clauses.append("task = ?")
            params.append(task)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        return [
            dict(row) for row in self.db.query(
                f"SELECT id, task, subject_type, subject_id, model, outcome, reason, "
                f"applied_json, previous_json, duration_ms, created_at, reverted_at "
                f"FROM ai_decisions {where} ORDER BY id DESC LIMIT ?",
                params,
            )
        ]


def ai_annotations(db: Database, event_ids: list[int]) -> dict[int, dict[str, Any]]:
    """For display: what the local model contributed to each event, if anything.

    One query per kind for the page. Reverted decisions are not shown.
    """
    out: dict[int, dict[str, Any]] = {}
    if not event_ids:
        return out
    for start in range(0, len(event_ids), 900):
        chunk = event_ids[start : start + 900]
        holes = ",".join("?" for _ in chunk)
        for row in db.query(
            f"SELECT event_id, kind, text, model FROM event_ai_text WHERE event_id IN ({holes})",
            chunk,
        ):
            entry = out.setdefault(int(row["event_id"]), {"notes": []})
            entry["summary" if row["kind"] == "summary" else "display_headline"] = row["text"]
            entry["model"] = row["model"]
            entry["notes"].append("AI summary" if row["kind"] == "summary" else "AI-shortened headline")
        for row in db.query(
            f"""
            SELECT subject_id, task, applied_json FROM ai_decisions
            WHERE subject_type = 'event' AND outcome = 'applied' AND reverted_at IS NULL
              AND task = 'entity_normalization' AND subject_id IN ({holes})
            """,
            chunk,
        ):
            out.setdefault(int(row["subject_id"]), {"notes": []})["notes"].append(
                "subject chosen by the local model"
            )
        # Types chosen by the model reach events through their canonical article.
        for row in db.query(
            f"""
            SELECT ae.event_id FROM ai_decisions d
            JOIN review_queue q ON q.id = d.subject_id
            JOIN article_events ae ON ae.article_id = q.article_id AND ae.role = 'canonical'
            WHERE d.task = 'ambiguous_categorization' AND d.outcome = 'applied'
              AND d.reverted_at IS NULL AND ae.event_id IN ({holes})
            """,
            chunk,
        ):
            out.setdefault(int(row["event_id"]), {"notes": []})["notes"].append(
                "event type chosen by the local model"
            )
    return out


__all__ = ["AiRunReport", "LocalAiService", "ai_annotations"]
