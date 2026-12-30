"""The orchestrator's review of one stage's output.

Two kinds of review, in this order:

1. Rules. Every check below reads the artifact the stage wrote and the run's own
   facts, and returns the defects it can prove. These run on every stage, with
   or without a model.
2. A model, when one can answer. It reads the agent's own prompt and the
   artifact and reports what the rules cannot judge: whether the content is
   about this application at all, and whether it says anything it did not earn.

A stage that fails review is sent back once with the defects named. A stage that
fails again is recorded with its findings rather than quietly accepted.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import config, facts

GENERIC_TEMPLATE = [
    (r"no application under test", "claims there is no application under test, "
     "which is false for a run that tested a live site"),
    (r"if backend code exists", "carries template text that would fit any project"),
    (r"based on the feature interface", "describes an abstract feature instead of this site"),
    (r"the feature\b(?! at )", "talks about \"the feature\" instead of the site's pages"),
]

STAGE_CHECKS: dict[str, list[tuple[str, str]]] = {
    "story-intake": [
        (r"##\s*User Story", "has no section restating the story's own requirement"),
    ],
    "discovery": [
        (r"What the site itself shows|Pages reached|## .*Pages", "does not list the pages it reached"),
    ],
    "analysis": [
        (r"(?m)^\s*[-*]\s+\S", "lists no checkable statement"),
    ],
    "grill": [
        (r"(?m)^\s*(?:###|\*\*)?\s*Q\d|^\s*\|\s*Q\d", "asks no numbered question"),
    ],
    "risk": [
        (r"Severity:\s*(Critical|High|Medium|Low)", "grades no risk with a severity"),
    ],
    "architecture": [
        (r"https?://|/\w+", "names no page or route from the site"),
    ],
    "specification": [
        (r"(?i)expected", "writes no expected result for its criteria"),
    ],
    "test-design": [
        (r"(?m)^\|\s*TC-\d+\s*\|\s*P[0-3]\s*\|", "has no test row with an id and a priority"),
    ],
    "delegation": [
        (r"(?m)^\|\s*(TC-\d+|SC-\d+)\s*\|", "assigns no test to a specialist"),
    ],
}


def _missing(text: str, pattern: str) -> bool:
    return re.search(pattern, text or "") is None


def rule_review(stage: str, text: str, root: Path, story_id: str,
                story_text: str = "") -> list[str]:
    problems: list[str] = []
    text = text or ""
    site_urls = facts.pages_in(story_text)
    has_site = bool(site_urls)

    if not text.strip():
        return [f"the {stage} stage wrote no artifact at all"]

    for pattern, message in GENERIC_TEMPLATE:
        if re.search(pattern, text, re.I) and has_site:
            problems.append(message)

    for pattern, message in STAGE_CHECKS.get(stage, []):
        if _missing(text, pattern):
            problems.append(message)

    if stage not in ("story-intake", "evidence", "final-report") and has_site \
            and not facts.pages_in(text):
        problems.append("never names the page or URL it is talking about")

    if stage == "execution":
        records = facts.test_records(root, story_id)
        if not records:
            problems.append("wrote no per-test record, so the run cannot show what "
                            "any test did or asserted")
        else:
            bare = [t.get("id") for t in records if not (t.get("assertions") or [])]
            if bare:
                problems.append(f"{len(bare)} test(s) have no assertion recorded: "
                                + ", ".join(str(b) for b in bare[:6]))
            stepless = [t.get("id") for t in records if not (t.get("steps") or [])]
            if stepless:
                problems.append(f"{len(stepless)} test(s) have no step recorded: "
                                + ", ".join(str(b) for b in stepless[:6]))
            shotless = [t.get("id") for t in records
                        if str(t.get("status")) == "passed" and not t.get("screenshot")]
            if shotless:
                problems.append(f"{len(shotless)} passing test(s) kept no picture: "
                                + ", ".join(str(b) for b in shotless[:6]))

    if stage == "failure-analysis":
        records = facts.test_records(root, story_id)
        not_passed = [t for t in records if str(t.get("status")) != "passed"]
        if not_passed and not re.search(r"(?m)^\|\s*(TC-\d+|SC-\d+|ISSUE)", text):
            problems.append(f"{len(not_passed)} test(s) did not pass and none is classified")

    if stage == "review":
        if not re.search(r"(?i)verdict|overall judgment|rejected|accepted", text):
            problems.append("gives no verdict")

    if stage == "evidence":
        pictures = list((Path(root) / "shared-state" / story_id / "evidence").glob("*.png"))
        listed = re.findall(r"[\w.-]+\.png", text)
        if pictures and len(listed) < min(len(pictures), 5):
            problems.append(f"{len(pictures)} picture(s) are on disk and the index lists "
                            f"{len(listed)} of them")

    if stage == "final-report":
        for name in config.known_stages():
            if name not in text:
                problems.append(f"the report has no section for the {name} stage")
        if re.search(r"passed, nothing to report", text, re.I):
            problems.append("contains \"passed, nothing to report\", which stands in for evidence")
        for record in facts.test_records(root, story_id):
            if str(record.get("id")) not in text:
                problems.append(f"test {record.get('id')} is missing from the report")
                break

    return problems


MODEL_REVIEW_SYSTEM = """You are the orchestrator of a QA harness. You review one stage's
output before it is allowed into the final report.

Answer with JSON only, in this shape:
{"verdict": "accepted" | "weak", "problems": ["<defect>", ...]}

Judge only these things:
- Is the output about the application named in the story, or would it fit any site?
- Does it claim work the run did not do, or a fact it did not establish?
- Does it leave out what the stage is responsible for?

Do not rewrite the artifact. Do not comment on style. If the output is thin but
honest, say weak and name what is missing. Never invent a problem you cannot
point at in the text."""


def model_review(stage: str, text: str, story_text: str) -> tuple[list[str], str, str]:
    """Returns (problems, model_id, error)."""
    prompt = config.prompt_for(stage)
    user = (
        f"The agent's own prompt:\n\n{prompt}\n\n"
        f"The story it worked from:\n\n{story_text[:6000]}\n\n"
        f"The artifact it produced:\n\n{text[:12000]}"
    )
    answer, model_id, error = config.complete(stage, MODEL_REVIEW_SYSTEM, user, max_tokens=600)
    if error:
        return [], model_id, error
    try:
        data = json.loads(answer[answer.find("{"):answer.rfind("}") + 1])
    except (ValueError, json.JSONDecodeError):
        return [], model_id, "the reviewer's answer was not JSON"
    problems = [str(item)[:300] for item in (data.get("problems") or []) if str(item).strip()]
    verdict = str(data.get("verdict") or "").lower()
    if verdict == "accepted" and problems:
        problems = problems[:1]
    return problems, model_id, ""


def review(stage: str, text: str, root: Path, story_id: str, story_text: str = "",
           use_model: bool = True) -> dict:
    problems = rule_review(stage, text, root, story_id, story_text)
    reviewer = "rules"
    model_id = ""
    error = ""
    if use_model:
        extra, model_id, error = model_review(stage, text, story_text)
        if model_id and not error:
            reviewer = f"rules+model ({model_id})"
            problems = problems + [p for p in extra if p not in problems]
    verdict = "weak" if problems else "accepted"
    return {"verdict": verdict, "problems": problems, "reviewer": reviewer,
            "model": model_id, "error": error}
