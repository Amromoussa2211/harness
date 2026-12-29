"""The orchestrator: dispatch every stage to its own agent, then review it.

It owns four things the harness did not have before:

- Every stage is run by the agent its manifest entry names, with that agent's
  tools and context, not by a shared function with no identity.
- Every output is reviewed before it can stand in the report. A weak output is
  sent back once with the defects named; a second failure is recorded.
- Every stage leaves a record: what it did, what it decided, what was rejected
  and why, which model answered.
- The independent review stage holds reject authority: what it rejects is
  recorded against the stage it rejected, and the report shows it.

When no model can answer, the run still completes: the stages run their
deterministic tools and the records say a model was not available and why.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import config, context, facts, reviewer
from .record import StageRecord, load_record, records_dir

AGENT_NOTES_SYSTEM = """You are one stage agent in a QA harness. Your tools have already
produced the artifact below. You may add a short section titled "## Agent notes"
with at most five bullets saying what you checked, what you could not establish,
and what a human should look at first.

Rules:
- Every bullet must point at something in the artifact. Do not add a number, a
  page, a test or a fact that is not already in it.
- No summary of the artifact, no praise, no filler.
- If you cannot add anything the artifact does not already say, output nothing at all."""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Orchestrator:
    def __init__(self, root: Path, story_id: str, story_path: str,
                 project_name: str = "", runner=None):
        self.root = Path(root)
        self.story_id = story_id
        self.story_path = story_path
        self.project_name = project_name
        self.runner = runner
        self.status_path = records_dir(self.root, story_id) / "model-status.json"

    # -- model availability ---------------------------------------------------
    def _model_state(self) -> dict:
        try:
            return json.loads(self.status_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _model_state_write(self, available: bool, reason: str, model: str = "") -> None:
        self.status_path.write_text(json.dumps({
            "available": available, "reason": reason, "model": model, "at": now_iso(),
        }, indent=2), encoding="utf-8")

    def _can_use_model(self, stage: str) -> tuple[bool, dict]:
        info = config.model_for(stage)
        if not info["available"]:
            return False, info
        state = self._model_state()
        if state.get("available") is False:
            return False, dict(info, reason=state.get("reason") or "no model answered earlier")
        return True, info

    # -- one stage ------------------------------------------------------------
    def run_stage(self, stage: str, stage_status: dict | None = None,
                  runner=None) -> tuple[str, list[str]]:
        runner = runner or self.runner
        if runner is None:
            raise RuntimeError("the orchestrator needs a runner to dispatch stages")

        spec = config.stage_spec(stage)
        record = StageRecord(self.root, self.story_id, stage)

        use_model, model_info = self._can_use_model(stage)
        model = {
            "role": spec["model_role"],
            "id": model_info.get("model") or "",
            "used": False,
            "reason": "" if use_model else (model_info.get("reason") or ""),
        }
        record.start(spec["agent"], spec["tools"], model)

        story_text = ""
        try:
            story_text = Path(self.story_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass

        notes: list[str] = []
        status, artifacts, verdict = "pending", [], {}
        max_attempts = max(1, spec["max_attempts"])

        for attempt in range(1, max_attempts + 1):
            status, artifacts = runner(stage, notes)
            text = context.read_artifact(self.root, self.story_id, stage)
            if text and use_model and stage not in ("final-report",):
                text = self._add_agent_notes(stage, text, record)
            verdict = reviewer.review(stage, text, self.root, self.story_id,
                                      story_text, use_model=use_model)
            if verdict.get("model"):
                model["used"] = True
                model["id"] = verdict["model"]
                self._model_state_write(True, "", verdict["model"])
            elif verdict.get("error"):
                model["reason"] = verdict["error"]
                self._model_state_write(False, verdict["error"], model.get("id") or "")
                use_model = False
            record.attempt(attempt, status, artifacts, verdict["verdict"],
                           verdict["problems"], notes="; ".join(notes))
            if not verdict["problems"]:
                break
            notes = verdict["problems"]
            if attempt == max_attempts:
                for problem in verdict["problems"]:
                    record.reject(
                        what=problem,
                        why=(f"the {stage} stage was run {attempt} time(s) and the review "
                             f"did not clear this"),
                    )

        record.review(verdict.get("verdict", ""), verdict.get("reviewer", ""),
                      verdict.get("problems", []))
        record.data["model"] = model
        text = context.read_artifact(self.root, self.story_id, stage)
        stage_facts = facts.facts_for(stage, text, self.root, self.story_id)
        record.facts(stage_facts["summary"], stage_facts["decisions"])
        record.finish(status)

        if stage == "review":
            self.apply_review_rejections(text)

        return status, artifacts

    # -- the agent's own notes ------------------------------------------------
    def _add_agent_notes(self, stage: str, text: str, record: StageRecord) -> str:
        if "## Agent notes" in text:
            return text
        prompt = config.prompt_for(stage)
        if not prompt:
            return text
        answer, model_id, error = config.complete(
            stage, prompt + "\n\n" + AGENT_NOTES_SYSTEM,
            f"The artifact this stage produced:\n\n{text[:12000]}", max_tokens=500)
        if error or not answer:
            if error:
                record.data["model"]["reason"] = error
                self._model_state_write(False, error, model_id or "")
            return text
        section = answer if answer.lstrip().startswith("## Agent notes") \
            else "## Agent notes\n\n" + answer.strip()
        if len(section) > 2000:
            section = section[:2000]
        path = context.artifact_path(self.root, self.story_id, stage)
        try:
            path.write_text(text.rstrip() + "\n\n" + section + "\n", encoding="utf-8")
        except OSError:
            return text
        return text.rstrip() + "\n\n" + section + "\n"

    # -- reject authority -----------------------------------------------------
    def apply_review_rejections(self, review_text: str) -> list[dict]:
        """Record the independent reviewer's rejections against the stages it names."""
        applied: list[dict] = []
        stages = config.known_stages()
        for line in (review_text or "").splitlines():
            if "reject" not in line.lower():
                continue
            lowered = line.lower()
            # Longest name first, and only one stage per line: "failure-analysis"
            # contains "analysis", and the finding belongs to the stage it names.
            named = []
            for name in sorted(stages, key=len, reverse=True):
                if re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", lowered):
                    named = [name]
                    break
            if not named:
                continue
            reason = line.strip().lstrip("-*# ").strip()[:400]
            for name in named:
                if name in ("review", "final-report"):
                    continue
                record = load_record(self.root, self.story_id, name)
                if not record:
                    continue
                record.setdefault("rejected", []).append({
                    "what": f"the independent review rejected the {name} stage",
                    "why": reason,
                    "by": "independent-reviewer",
                })
                record_path = records_dir(self.root, self.story_id) / f"{name}.json"
                record_path.write_text(json.dumps(record, indent=2, ensure_ascii=False),
                                       encoding="utf-8")
                applied.append({"stage": name, "why": reason})
        return applied
