"""The context one stage agent is given.

A stage sees the story, the project's target, the artifacts its manifest entry
lists under `needs`, and the reviewer's notes if it is being sent back. It does
not see the other stages' outputs, and it does not see the whole run.
"""

from __future__ import annotations

from pathlib import Path

MAX_CHARS_PER_ARTIFACT = 12000
MAX_STORY_CHARS = 20000

ARTIFACTS = {
    "story-intake": "story-intake.md",
    "discovery": "discovery/output.md",
    "analysis": "analysis/output.md",
    "grill": "grill/output.md",
    "risk": "risk/output.md",
    "architecture": "architecture/output.md",
    "specification": "specification/output.md",
    "test-design": "test-design/output.md",
    "delegation": "delegation/output.md",
    "execution": "execution/run-report.md",
    "failure-analysis": "failure-analysis/classifications.md",
    "review": "review/review-report.md",
    "evidence": "evidence/consolidated.md",
    "final-report": "final-report.md",
}


def artifact_path(root: Path, story_id: str, stage: str) -> Path:
    return Path(root) / "shared-state" / story_id / ARTIFACTS.get(stage, f"{stage}/output.md")


def read_artifact(root: Path, story_id: str, stage: str, limit: int = MAX_CHARS_PER_ARTIFACT) -> str:
    try:
        text = artifact_path(root, story_id, stage).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n[trimmed: {len(text) - limit} more characters in the file]\n"


def build(root: Path, story_id: str, story_path: str, stage: str,
          needs: list[str], notes: list[str] | None = None) -> dict:
    try:
        story = Path(story_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        story = ""
    if len(story) > MAX_STORY_CHARS:
        story = story[:MAX_STORY_CHARS] + "\n[story trimmed]\n"

    prior = {}
    for name in needs:
        if name == "all":
            continue
        text = read_artifact(root, story_id, name)
        if text:
            prior[name] = text

    return {
        "story_id": story_id,
        "story": story,
        "prior": prior,
        "notes": list(notes or []),
    }


def render(ctx: dict, stage_prompt: str) -> str:
    """The user message one stage agent is given when a model answers for it."""
    parts = [stage_prompt.strip(), "", f"## Story ({ctx['story_id']})", "",
             ctx["story"] or "(the story file could not be read)"]
    for name, text in ctx["prior"].items():
        parts += ["", f"## What the {name} stage produced", "", text]
    if ctx["notes"]:
        parts += ["", "## What the orchestrator rejected in your previous attempt", ""]
        parts += [f"- {note}" for note in ctx["notes"]]
        parts += ["", "Fix exactly these defects. Do not rewrite what was already right."]
    return "\n".join(parts)
