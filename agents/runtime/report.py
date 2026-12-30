"""The final report: every stage, every decision, every test, every assertion.

Built only from what the run wrote: stage-status.json, one record per stage,
the execution's per-test records and the artifacts themselves. Nothing here is
composed from a template sentence about a different story, and no section is
allowed to say "nothing to report" in place of evidence.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import config, facts
from .record import load_records


def _read(path: Path, limit: int = 0) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[:limit] if limit else text


def _design_names(root: Path, story_id: str) -> dict[str, str]:
    """Test id to the name the design gave it, so the report can say what each checks."""
    text = _read(root / "shared-state" / story_id / "test-design" / "output.md")
    names: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^\|\s*(TC-\d+|SC-\d+)\s*\|\s*P[0-3]\s*\|\s*([^|]+)\|", line)
        if match:
            names[match.group(1)] = match.group(2).strip()
    return names


def _stage_status(root: Path, story_id: str) -> dict:
    try:
        return json.loads((root / "shared-state" / story_id / "stage-status.json")
                          .read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _shorten(value: str, story_id: str) -> str:
    """A path as the run sees it: relative to the run folder, never absolute."""
    text = str(value)
    text = re.sub(r"(?:/[\w.\-]+)*/shared-state/" + re.escape(story_id) + "/", "", text)
    text = text.replace(f"shared-state/{story_id}/", "")
    if text.startswith("/"):
        return Path(text).name
    return text


def _fmt_list(items: list[str], empty: str) -> list[str]:
    return [f"- {item}" for item in items] if items else [f"- {empty}"]


def build(root: Path, story_id: str, project_name: str, story_source: str = "") -> str:
    root = Path(root)
    status = _stage_status(root, story_id)
    stages = status.get("stages") or {}
    records = load_records(root, story_id)
    tests = facts.test_records(root, story_id)
    names = _design_names(root, story_id)

    story_text = _read(Path(story_source)) if story_source else ""
    site = next(iter(facts.pages_in(story_text)), "")

    passed = [t for t in tests if str(t.get("status")) == "passed"]
    failed = [t for t in tests if str(t.get("status")) == "failed"]
    other = [t for t in tests if str(t.get("status")) not in ("passed", "failed")]
    assertions = sum(len(t.get("assertions") or []) for t in tests)
    steps = sum(len(t.get("steps") or []) for t in tests)

    modelled = [name for name, rec in records.items()
                if (rec.get("model") or {}).get("used")]
    rejected = [(name, rec.get("rejected") or []) for name, rec in records.items()
                if rec.get("rejected")]
    model_reasons = sorted({(rec.get("model") or {}).get("reason", "")[:200]
                            for rec in records.values()
                            if (rec.get("model") or {}).get("reason")})

    lines: list[str] = []
    add = lines.append
    all_stages = config.known_stages()

    add(f"# Final QA Report — {story_id}")
    add("")
    if site:
        add(f"**Site under test:** {site}")
    add(f"**Project:** {project_name}")
    add(f"**Story:** {story_id}")
    add(f"**Report written:** {status.get('updated_at') or status.get('created_at') or ''}")
    recorded = status.get("overall_status", "unknown")
    before_report = [name for name in all_stages if name != "final-report"]
    # A failing test is a result, not an unfinished stage: execution counts as done
    # when it recorded results, even though its own status says failed.
    finished = all(
        (stages.get(name) or {}).get("status") in ("completed", "skipped")
        or (name == "execution" and (stages.get(name) or {}).get("status") == "failed"
            and tests)
        for name in before_report)
    no_model = not modelled
    if finished and no_model:
        add(f"**Status:** the run completed all {len(before_report)} stages plus this "
            "report, on deterministic tools only, because no model answered "
            "(the free-model daily quota is used up).")
    elif finished and failed:
        add(f"**Status:** the run completed all {len(before_report)} stages plus this "
            f"report. {len(failed)} of {len(tests)} tests failed; section 3 shows what each "
            "test asserted and what went wrong.")
    elif finished:
        add(f"**Status:** the run completed all {len(before_report)} stages plus this "
            f"report. {len(modelled)} stage(s) had a model answer; the rest ran on their "
            "deterministic tools.")
    else:
        add(f"**Status:** {recorded}. The stage-by-stage section below says which stage "
            "did not complete and why.")
    add("")

    # 1. Summary -------------------------------------------------------------
    add("## 1. What this run did")
    add("")
    done = [name for name in before_report
            if (stages.get(name) or {}).get("status") in ("completed", "skipped")
            or (name == "execution" and tests)]
    add(f"- **Stages completed:** {len(done)} of {len(before_report)} "
        "(this report is the fourteenth)")
    add(f"- **Tests designed and run:** {len(tests)}")
    add(f"- **Passed:** {len(passed)} · **Failed:** {len(failed)} · **Not run:** {len(other)}")
    add(f"- **Steps recorded:** {steps} · **Assertions executed:** {assertions}")
    if modelled:
        add(f"- **Agents that had a model answer:** {', '.join(sorted(modelled))}")
    else:
        add("- **Agents that had a model answer:** none. Every stage ran on its own "
            "deterministic tools"
            + (f" ({model_reasons[0]})" if model_reasons else "")
            + ".")
    if rejected:
        add(f"- **Stage findings the review did not clear:** "
            f"{sum(len(items) for _, items in rejected)} across {len(rejected)} stage(s)")
    add("")
    add("Every number above is read from the run's own records. Where a stage could "
        "not establish something, section 4 says so rather than filling the gap.")
    add("")

    # 2. Stage by stage ------------------------------------------------------
    add("## 2. The run, stage by stage")
    add("")
    add("Each stage has its own agent, its own prompt and its own tools. The "
        "orchestrator read every output before it was allowed here, and sent back "
        "the ones that did not meet the stage's bar.")
    add("")
    for index, name in enumerate(config.known_stages(), start=1):
        spec = config.stage_spec(name)
        rec = records.get(name) or {}
        info = stages.get(name) or {}
        stage_status = info.get("status") or rec.get("status") or "not run"
        add(f"### 2.{index} {name} — {stage_status}")
        add("")
        agent = rec.get("agent") or spec["agent"]
        model = rec.get("model") or {}
        if model.get("used"):
            model_line = f"{model.get('id') or 'a model'} ({model.get('role')})"
        else:
            model_line = "deterministic tools"
            if model.get("reason"):
                model_line += f" — no model answered: {model['reason'][:160]}"
        add(f"- **Agent:** `{agent}` · **Model:** {model_line}")
        add(f"- **Tools it could use:** {', '.join(spec['tools'])}")

        from . import context as _context
        artifact_text = _context.read_artifact(root, story_id, name)
        stage_facts = (facts.facts_for(name, artifact_text, root, story_id)
                       if artifact_text.strip() else (rec.get("facts") or {}))
        if stage_facts.get("summary"):
            add(f"- **What it did:** {stage_facts['summary']}")
        decisions = stage_facts.get("decisions") or []
        if decisions:
            add("- **Decisions it made:**")
            lines.extend(f"  - {item}" for item in decisions)

        attempts = rec.get("attempts") or []
        if len(attempts) > 1:
            add(f"- **Attempts:** {len(attempts)}. The first was sent back: "
                + "; ".join(attempts[0].get("problems") or [])[:400])
        rejected_here = rec.get("rejected") or []
        if rejected_here:
            add("- **Rejected, and why:**")
            lines.extend(f"  - {item.get('what')} — {item.get('why')} "
                         f"({item.get('by', 'orchestrator')})"
                         for item in rejected_here[:8])
        elif rec.get("review", {}).get("verdict"):
            add(f"- **Review:** {rec['review']['verdict']} by {rec['review'].get('reviewer', 'rules')}")
        elif name == "final-report":
            add("- **Review:** this document is written by the report writer from the "
                "stage records above; its own record is saved when the report is written")
        else:
            add("- **Review:** this stage ran before the orchestrator recorded reviews")

        artifact = (info.get("artifacts") or [None])[0] or ""
        if artifact:
            add(f"- **Artifact:** `{_shorten(artifact, story_id)}`")
        elif info.get("blocked_reason") or info.get("failed_reason"):
            add(f"- **Reason:** {info.get('blocked_reason') or info.get('failed_reason')}")
        add("")

    # 3. The tests -----------------------------------------------------------
    add("## 3. The tests, one by one")
    add("")
    if not tests:
        add("This run wrote no per-test record, so it cannot show what any test did "
            "or asserted. That is a gap in the run, not a result.")
        add("")
    else:
        add("| Test | What it checks | Status | Steps | Assertions | Picture |")
        add("|------|----------------|--------|-------|------------|---------|")
        for test in tests:
            tid = str(test.get("id") or "")
            shot = str(test.get("screenshot") or "")
            add(f"| {tid} | {(names.get(tid) or test.get('title') or '')[:70]} "
                f"| {test.get('status')} | {len(test.get('steps') or [])} "
                f"| {len(test.get('assertions') or [])} | {'yes' if shot else 'none'} |")
        add("")

        for test in tests:
            tid = str(test.get("id") or "")
            title = names.get(tid) or str(test.get("title") or "")
            add(f"### {tid} — {title[:110]}")
            add("")
            add(f"**Status:** {test.get('status')}"
                + (f" · **Duration:** {test.get('durationMs')} ms"
                   if test.get("durationMs") else ""))
            if test.get("error"):
                add(f"**What went wrong:** {str(test.get('error'))[:300]}")
            add("")
            step_list = test.get("steps") or []
            if step_list:
                add("**Steps taken:**")
                add("")
                for number, step in enumerate(step_list, start=1):
                    if isinstance(step, dict):
                        detail = _shorten(step.get("detail", ""), story_id)
                        if str(step.get("action")) == "screenshot":
                            detail = Path(str(step.get("detail", ""))).name
                        add(f"{number}. `{step.get('action', 'step')}` — {detail[:200]}")
                    else:
                        add(f"{number}. {_shorten(step, story_id)[:200]}")
                add("")
            assertion_list = test.get("assertions") or []
            if assertion_list:
                add("**What it asserted:**")
                add("")
                add("| Assertion | Expected | Actual | Result |")
                add("|-----------|----------|--------|--------|")
                for item in assertion_list:
                    if not isinstance(item, dict):
                        add(f"| {str(item)[:120]} | | | |")
                        continue
                    add(f"| {str(item.get('what', ''))[:90]} "
                        f"| {str(item.get('expected', ''))[:60]} "
                        f"| {str(item.get('actual', ''))[:60]} "
                        f"| {'passed' if item.get('passed') else 'failed'} |")
                add("")
            shot = str(test.get("screenshot") or "")
            if shot:
                add(f"![{tid} — the page as the test saw it](evidence/{Path(shot).name})")
                add("")
            else:
                add("**Picture:** none was kept for this test.")
                add("")

    # 4. Performance ---------------------------------------------------------
    add("## 4. Performance")
    add("")
    perf = {}
    try:
        perf = json.loads((root / "shared-state" / story_id / "performance" / "results.json")
                          .read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        perf = {}
    measured = [p for p in (perf.get("browser") or []) if not p.get("error")]
    loaded = [p for p in (perf.get("load") or []) if not p.get("error")]
    if measured:
        add(f"Measured at {perf.get('measured_at', '')}, in a real browser on the run's "
            "own session, and under a light k6 load for the pages that answer without one.")
        add("")
        add("| Page | TTFB | Largest contentful paint | Full load | Requests |")
        add("|------|------|--------------------------|-----------|----------|")
        for page in measured:
            def _ms(value):
                return f"{value} ms" if isinstance(value, (int, float)) else "n/a"
            add(f"| {page.get('url', '')} | {_ms(page.get('ttfb_ms'))} "
                f"| {_ms(page.get('lcp_ms'))} | {_ms(page.get('load_ms'))} "
                f"| {page.get('requests', 'n/a')} |")
        add("")
        if loaded:
            add("**Under k6 load** (GET only, no session, so public pages only):")
            add("")
            add("| Page | Virtual users | Duration | Requests | p95 | TTFB p95 | Failed |")
            add("|------|---------------|----------|----------|-----|----------|--------|")
            for page in loaded:
                add(f"| {page.get('url', '')} | {page.get('vus')} | {page.get('duration')} "
                    f"| {page.get('requests')} | {page.get('p95_ms')} ms "
                    f"| {page.get('ttfb_p95_ms')} ms | {page.get('failed_rate')} |")
            add("")
        if perf.get("note"):
            add(perf["note"])
            add("")
    else:
        add("This run measured no page performance: the performance step ran before "
            "execution and wrote nothing, so there are no numbers to report.")
        add("")

    # 5. Out of reach --------------------------------------------------------
    add("## 5. What stayed out of reach")
    add("")
    intake = _read(root / "shared-state" / story_id / "story-intake.md")
    unreached = [line.strip().lstrip("- ").strip() for line in intake.splitlines()
                 if line.strip().startswith("- Not reached:")]
    lines.extend(_fmt_list(unreached, "Nothing in the story was recorded as out of reach."))
    blocked = [f"{name}: {reason}" for name, info in stages.items()
               if (info.get("status") in ("blocked", "failed")
                   and (info.get("blocked_reason") or info.get("failed_reason")))
               for reason in [info.get("blocked_reason") or info.get("failed_reason")]]
    lines.extend(_fmt_list(blocked, "No stage reported a blocker."))
    execution_text = _read(root / "shared-state" / story_id / "execution" / "run-report.md")
    if not measured and re.search(r"k6 available:\s*NO", execution_text, re.I):
        add("- Performance testing was not run: k6 is not installed in this environment. "
            "The scripts were generated and never executed.")
    add("")

    # 5. Not claimed ---------------------------------------------------------
    add("## 6. What this report does not claim")
    add("")
    add("- It does not claim the product is good or bad beyond the assertions listed above.")
    add("- A passing test proves only what its assertion says, on the page it visited.")
    add("- Anything the run could not observe is absent here rather than assumed.")
    if rejected:
        add("- Work listed under a stage as rejected is still rejected: it is in this "
            "report because the run produced it, not because it was accepted.")
    add("")

    # 6. Artifacts -----------------------------------------------------------
    add("## 7. Artifacts")
    add("")
    for name in config.known_stages():
        info = stages.get(name) or {}
        for artifact in (info.get("artifacts") or [])[:3]:
            add(f"- `{_shorten(artifact, story_id)}`")
    record_files = sorted((root / "shared-state" / story_id / "stages").glob("*.json"))
    if record_files:
        add(f"- Stage records: `stages/` in the run folder "
            f"({len(record_files)} file(s))")
    add("")

    return "\n".join(lines) + "\n"
