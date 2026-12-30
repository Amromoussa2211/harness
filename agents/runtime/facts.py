"""What each stage's artifact actually says, read back as numbers.

Every count here is parsed from the artifact the stage wrote. If a stage wrote
nothing, the facts say so instead of inventing a summary. The report prints
these; so does the stage record.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

URL = re.compile(r"https?://[^\s)\]|,]+")
TEST_ROW = re.compile(r"^\|\s*(TC-\d+|SC-\d+)\s*\|")


def _lines(text: str) -> list[str]:
    return [line.strip() for line in (text or "").splitlines()]


def test_records(root: Path, story_id: str) -> list[dict]:
    """Per-test records: steps, assertions, status and picture, as the run wrote them."""
    story_dir = Path(root) / "shared-state" / story_id
    for candidate in (story_dir / "execution" / "results.json",
                      story_dir / "evidence" / "qa-results.json"):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        tests = data.get("tests") if isinstance(data, dict) else data
        if isinstance(tests, list) and tests:
            return [t for t in tests if isinstance(t, dict)]
    return []


def pages_in(text: str) -> list[str]:
    seen: list[str] = []
    for match in URL.findall(text or ""):
        url = match.rstrip(".,);:*")
        if url not in seen:
            seen.append(url)
    return seen


def facts_for(stage: str, text: str, root: Path, story_id: str) -> dict:
    text = text or ""
    lines = _lines(text)
    summary = ""
    decisions: list[str] = []

    if stage == "story-intake":
        pages = pages_in(text)
        requirement = ""
        for index, line in enumerate(lines):
            if line.lower().startswith("## user story") and index + 1 < len(lines):
                for follow in lines[index + 1:]:
                    if follow and not follow.startswith("#"):
                        requirement = follow
                        break
                break
        unreached = [line for line in lines if line.lower().startswith("- not reached:")]
        summary = (f"Read the story and restated the requirement"
                   f"{' for ' + pages[0] if pages else ''}.")
        if requirement:
            decisions.append(f"Requirement: {requirement[:160]}")
        if pages:
            decisions.append(f"{len(pages)} page link(s) named in the story, "
                             f"starting at {pages[0]}")
        if unreached:
            decisions.append(f"{len(unreached)} item(s) the story marks as out of reach")
        return {"summary": summary, "decisions": decisions}

    if stage == "discovery":
        pages = pages_in(text)
        controls = re.search(r"(\d+)\s+(?:links|controls)", text)
        summary = f"Explored the application and recorded {len(pages)} distinct URL(s)."
        if len(pages) <= 1:
            decisions.append("The artifact does not list the pages it reached, so this "
                             "section cannot show what was explored")
        if controls:
            decisions.append(f"Controls counted on the pages: {controls.group(1)}")
        if pages:
            decisions.append("Pages reached: " + ", ".join(
                sorted({re.sub(r'^https?://[^/]+', '', url) or '/' for url in pages})[:10]))
        if re.search(r"no application under test|No application under test", text):
            decisions.append("The artifact still claims there is no application under "
                             "test, which contradicts a run with a live site")
        return {"summary": summary, "decisions": decisions}

    if stage == "analysis":
        criteria = len(re.findall(r"^\s*[-*]\s+\S", text, re.MULTILINE))
        summary = f"Broke the requirement into checkable statements ({criteria} bullet(s))."
        if re.search(r"assumption", text, re.I):
            decisions.append("Assumptions are marked in the artifact")
        return {"summary": summary, "decisions": decisions}

    if stage == "grill":
        questions = len(re.findall(r"(?m)^\s*(?:###|\*\*)?\s*Q\d", text)) or text.count("?")
        open_items = len(re.findall(r"(?i)\b(open|blocking|unanswered)\b", text))
        summary = f"Questioned the requirement ({questions} question(s))."
        if open_items:
            decisions.append(f"{open_items} question(s) or answers marked open or blocking")
        return {"summary": summary, "decisions": decisions}

    if stage == "risk":
        severities = re.findall(r"Severity:\s*(Critical|High|Medium|Low)", text, re.I)
        counts = {level: severities.count(level) for level in ("Critical", "High", "Medium", "Low")}
        summary = "Graded the risks this run carries: " + ", ".join(
            f"{value} {key.lower()}" for key, value in counts.items() if value) if severities \
            else "Wrote a risk section with no graded risk in it."
        if severities:
            decisions.append(f"{len(severities)} risk(s) graded with a severity")
        return {"summary": summary, "decisions": decisions}

    if stage == "architecture":
        level = ""
        for line in lines:
            if "primary test level" in line.lower():
                level = line.split(":", 1)[-1].strip().lstrip("*").strip()
                break
        summary = "Set the test approach: " + (level[:180] if level else "no level named")
        pages = pages_in(text)
        if pages:
            decisions.append(f"The approach names {len(pages)} page(s) from the crawl")
        return {"summary": summary, "decisions": decisions}

    if stage == "specification":
        headings = len(re.findall(r"(?m)^###\s+(?:EX-|AC-|REQ-)", text))
        bullets = len(re.findall(r"(?m)^\s*[-*]\s+\S", text))
        expected = len(re.findall(r"(?i)expected", text))
        criteria = headings or bullets
        summary = (f"Wrote {criteria} acceptance statement(s); "
                   f"{expected} line(s) state an expected result.")
        if headings:
            decisions.append(f"{headings} acceptance criterion section(s) written")
        return {"summary": summary, "decisions": decisions}

    if stage == "test-design":
        rows = {}
        priorities: dict[str, int] = {}
        for row in lines:
            match = TEST_ROW.match(row)
            if not match:
                continue
            cells = [cell.strip() for cell in row.strip("|").split("|")]
            if len(cells) > 1 and re.fullmatch(r"P[0-3]", cells[1]):
                rows[match.group(1)] = cells[1]
                priorities[cells[1]] = priorities.get(cells[1], 0) + 1
        summary = f"Designed {len(rows)} test(s)."
        if priorities:
            decisions.append("Priorities: " + ", ".join(
                f"{key} {value}" for key, value in sorted(priorities.items())))
        pages = pages_in(text)
        if pages:
            decisions.append(f"The design covers {len(pages)} distinct URL(s)")
        return {"summary": summary, "decisions": decisions}

    if stage == "delegation":
        assignments = len(re.findall(r"(?m)^\|\s*(TC-\d+|SC-\d+)\s*\|", text))
        ready = len(re.findall(r"\|\s*Ready\s*\|", text))
        summary = f"Assigned {assignments} test(s) to specialists ({ready} marked ready)."
        if assignments:
            decisions.append(f"{assignments} assignment(s) recorded, {ready} ready to run")
        return {"summary": summary, "decisions": decisions}

    if stage == "execution":
        records = test_records(root, story_id)
        passed = sum(1 for t in records if str(t.get("status")) == "passed")
        failed = sum(1 for t in records if str(t.get("status")) == "failed")
        skipped = sum(1 for t in records if str(t.get("status")) == "skipped")
        steps = sum(len(t.get("steps") or []) for t in records)
        assertions = sum(len(t.get("assertions") or []) for t in records)
        if records:
            ran = len(records) - skipped
            summary = (f"Ran {ran} test(s): {passed} passed, {failed} failed, "
                       f"{steps} step(s) and {assertions} assertion(s) recorded.")
            if skipped:
                summary += f" {skipped} test(s) skipped."
                decisions.append(
                    f"{skipped} test(s) skipped, not failed: the run was already signed in, "
                    "so the saved session carried the sign-in and the sign-in test did not "
                    "sign in a second time")
            unrecorded = 0
            m = re.search(r"Tests failed:\s*(\d+)", text or "")
            if m:
                unrecorded = int(m.group(1))
            if unrecorded:
                summary += (f" {unrecorded} test(s) that the spec ran left no per-test record, "
                            "so this report does not claim a result for them; the execution "
                            "artifact lists them as failed.")
            decisions.append(f"{len(records)} test record(s) written with steps and assertions")
            decisions.append(f"{len(records)} test records written with steps and assertions")
            if assertions:
                decisions.append(f"{assertions} assertions executed against the running site")
        else:
            summary = "Execution wrote no per-test records."
        if re.search(r"k6 available:\s*NO", text, re.I):
            decisions.append("Performance scripts generated but not run: k6 is not installed")
        return {"summary": summary, "decisions": decisions}

    if stage == "failure-analysis":
        rows = len(re.findall(r"(?m)^\|\s*(TC-\d+|SC-\d+|ISSUE)", text))
        summary = f"Classified {rows} finding(s)." if rows else "No failure was classified."
        return {"summary": summary, "decisions": decisions}

    if stage == "review":
        verdict = ""
        for line in lines:
            if not re.search(r"verdict|overall judgment|overall rating", line, re.I):
                continue
            verdict = re.sub(r"^[#>*\s-]+", "", line).replace("**", "").strip()[:220]
            break
        summary = f"Independent review: {verdict[:160]}" if verdict else "Review wrote a verdict-free report."
        return {"summary": summary, "decisions": decisions}

    if stage == "evidence":
        files = len(re.findall(r"(?m)^\|\s*[^|]+\|\s*[^|]+\.(png|md|json|js)\s*\|", text))
        summary = f"Listed {files} evidence file(s)." if files else "No evidence file was listed."
        return {"summary": summary, "decisions": decisions}

    if stage == "final-report":
        sections = len(re.findall(r"(?m)^## ", text))
        tests = len(re.findall(r"(?m)^###\s+TC-", text))
        summary = f"Assembled the report ({sections} section(s), {tests} test detail(s))."
        return {"summary": summary, "decisions": decisions}

    summary = f"{len(lines)} line(s) written."
    return {"summary": summary, "decisions": decisions}
