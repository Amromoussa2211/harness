"""The record of what one stage agent did, and what the orchestrator made of it.

One file per stage: shared-state/<story>/stages/<stage>.json. It is the source
the report reads for "what this stage decided and what was rejected", so it is
written even when a stage fails.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def records_dir(root: Path, story_id: str) -> Path:
    path = Path(root) / "shared-state" / story_id / "stages"
    path.mkdir(parents=True, exist_ok=True)
    return path


def record_path(root: Path, story_id: str, stage: str) -> Path:
    return records_dir(root, story_id) / f"{stage}.json"


class StageRecord:
    def __init__(self, root: Path, story_id: str, stage: str):
        self.path = record_path(root, story_id, stage)
        self.data = {
            "stage": stage,
            "agent": "",
            "tools": [],
            "model": {"role": "", "id": "deterministic", "used": False, "reason": ""},
            "status": "pending",
            "attempts": [],
            "review": {"verdict": "", "reviewer": "", "problems": [], "notes": ""},
            "facts": {"summary": "", "decisions": []},
            "rejected": [],
            "started_at": now_iso(),
            "finished_at": "",
        }

    # -- lifecycle -----------------------------------------------------------
    def start(self, agent: str, tools: list[str], model: dict) -> None:
        self.data["agent"] = agent
        self.data["tools"] = list(tools)
        self.data["model"] = dict(model)
        self.data["started_at"] = now_iso()
        self.save()

    def attempt(self, number: int, status: str, artifacts: list[str],
                verdict: str, problems: list[str], notes: str = "") -> None:
        self.data["attempts"].append({
            "n": number,
            "status": status,
            "artifacts": [str(a) for a in artifacts],
            "verdict": verdict,
            "problems": list(problems),
            "notes": notes,
            "at": now_iso(),
        })
        self.save()

    def review(self, verdict: str, reviewer: str, problems: list[str], notes: str = "") -> None:
        self.data["review"] = {"verdict": verdict, "reviewer": reviewer,
                               "problems": list(problems), "notes": notes}
        self.save()

    def facts(self, summary: str, decisions: list[str]) -> None:
        self.data["facts"] = {"summary": summary, "decisions": list(decisions)}
        self.save()

    def reject(self, what: str, why: str, by: str = "orchestrator") -> None:
        self.data["rejected"].append({"what": what, "why": why, "by": by})
        self.save()

    def finish(self, status: str) -> None:
        self.data["status"] = status
        self.data["finished_at"] = now_iso()
        self.save()

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False),
                             encoding="utf-8")


def load_record(root: Path, story_id: str, stage: str) -> dict:
    path = record_path(root, story_id, stage)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def load_records(root: Path, story_id: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    directory = Path(root) / "shared-state" / story_id / "stages"
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("stage"):
            out[path.stem] = data
    return out
