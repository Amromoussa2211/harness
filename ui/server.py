#!/usr/bin/env python3
"""
QA Harness UI — a small local web app in front of the QA Agent Harness.

    python3 ui/server.py                 # http://127.0.0.1:8765
    python3 ui/server.py --port 9000     # another port

What it does
------------
The harness itself is driven from the command line: a story file under
projects/<project>/stories/, a project.yaml, and `qa-run`. This server is a
thin layer on top of that:

  * one screen to enter a site URL or a user story (plus optional acceptance
    criteria) and pick a mode,
  * a real site intake for URL runs (fetch, title, headings, links, forms),
  * the 14 workflow stages driven one invocation at a time, with each stage's
    status and output streamed to the page as it happens,
  * the final report, readable and copyable, plus a download of every artifact.

The provider stays behind one setting: any OpenAI-compatible endpoint
(Ollama, LM Studio, vLLM, OpenRouter, Groq, ...) or the built-in noop
provider for a demo run with no model at all. Nothing is hard-wired.

Standard library only, plus PyYAML (already required by qa-run).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent
ROOT = UI_DIR.parent                      # harness root (qa-run lives here)
STATIC_DIR = UI_DIR / "static"
WORKSPACE_DIR = UI_DIR / "workspace"      # Playwright target project
RUNS_DIR = ROOT / "runs"
PROJECTS_DIR = ROOT / "projects"
SETTINGS_PATH = UI_DIR / "settings.json"
STORY_ROOT = ROOT / "shared-state"

DEFAULT_SETTINGS = {
    "provider": "openrouter",   # openrouter | openai-compatible | noop
    "base_url": "",              # for openai-compatible endpoints
    "model": "",                 # pinned model (optional)
    "api_key": "",               # server-side only, never sent to the page
    "local_base_url": "",        # last-resort local model (Ollama, LM Studio)
    "local_model": "",
    "temperature": 0.3,
    "max_free_models": 12,
}

OPENROUTER_KEY_FILE = UI_DIR / "openrouter.key"
CHAIN_CACHE = {"at": 0.0, "models": [], "error": ""}
CHAIN_TTL_S = 600

RUNS: dict[str, "Run"] = {}
RUNS_LOCK = threading.Lock()
STAGE_LOCK = threading.Lock()
# Only one run drives the Playwright workspace at a time: the harness copies a
# spec into that directory, runs it and deletes it, so two runs at once would
# overwrite each other's spec. Runs queue here and report "queued".
RUN_QUEUE = threading.Lock()


# ── small helpers ────────────────────────────────────────────────────────────

def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def workflow_stages() -> list[str]:
    data = read_json(ROOT / "workflow-stages.json", {}) or {}
    return data.get("stages", [])


def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    settings.update(read_json(SETTINGS_PATH, {}) or {})
    return settings


def save_settings(settings: dict) -> None:
    write_json(SETTINGS_PATH, settings)


def slugify(value: str, fallback: str = "run") -> str:
    value = re.sub(r"^https?://", "", value or "")
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    return (value[:40] or fallback)


def chrome_path() -> str:
    """An installed Google Chrome / Chromium, so Playwright needs no download."""
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def harness_env(settings: dict) -> dict:
    """Environment for qa-run: one provider setting, mapped to the harness env."""
    env = os.environ.copy()
    provider = (settings.get("provider") or "openrouter").lower()
    env["AI_ENABLED"] = "true"
    env["AI_TEMPERATURE"] = str(settings.get("temperature", 0.3))
    env["AI_TIMEOUT_S"] = "180"
    if chrome_path():
        env["PW_CHANNEL"] = "chrome"

    # A local model is always the last link in the chain, whatever the provider.
    local_base = (settings.get("local_base_url") or "").strip()
    local_model = (settings.get("local_model") or "").strip()
    if local_base and local_model:
        env["LOCAL_LLM_BASE_URL"] = local_base
        env["LOCAL_LLM_MODEL"] = local_model
    else:
        env.pop("LOCAL_LLM_BASE_URL", None)

    if provider == "openrouter":
        key = openrouter_key(settings)
        chain = resolve_chain(settings)
        if not key or not chain["models"]:
            env["AI_PROVIDER"] = "noop"
            return env
        env["AI_PROVIDER"] = "openrouter"
        env["OPENROUTER_API_KEY"] = key
        env["OPENROUTER_MODELS"] = ",".join(chain["models"])
        env["OPENROUTER_MAX_MODELS"] = str(settings.get("max_free_models", 12))
        env["AI_MODEL"] = chain["models"][0]
        return env

    if provider == "openai-compatible" and settings.get("base_url"):
        # Any OpenAI-compatible endpoint goes through the harness "local"
        # provider, which speaks plain HTTP and needs no extra package.
        env["AI_PROVIDER"] = "local"
        env["LOCAL_LLM_BASE_URL"] = settings["base_url"]
        if settings.get("model"):
            env["LOCAL_LLM_MODEL"] = settings["model"]
            env["AI_MODEL"] = settings["model"]
        if settings.get("api_key"):
            env["LOCAL_LLM_API_KEY"] = settings["api_key"]
        return env

    env["AI_PROVIDER"] = "noop"
    return env


def openrouter_key(settings: dict) -> str:
    """The OpenRouter key, server-side only: env, then the key file, then settings."""
    from_env = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if from_env:
        return from_env
    try:
        from_file = OPENROUTER_KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        from_file = ""
    if from_file:
        return from_file
    return (settings.get("api_key") or "").strip()


def resolve_chain(settings: dict, refresh: bool = False) -> dict:
    """The ordered free-model chain plus the local fallback, cached for a while."""
    now = time.time()
    if not refresh and CHAIN_CACHE["models"] and now - CHAIN_CACHE["at"] < CHAIN_TTL_S:
        models = list(CHAIN_CACHE["models"])
    else:
        sys.path.insert(0, str(ROOT))
        try:
            from ai.provider import fetch_openrouter_free_models
            found = fetch_openrouter_free_models(openrouter_key(settings),
                                                 limit=int(settings.get("max_free_models", 12)))
            models = ["openrouter/free"] + [m["id"] for m in found if m["id"] != "openrouter/free"]
            CHAIN_CACHE.update({"at": now, "models": models, "error": ""})
        except Exception as exc:  # network down, module missing, ...
            CHAIN_CACHE.update({"at": now, "models": [], "error": str(exc)[:200]})
            models = []
    pinned = (settings.get("model") or "").strip()
    if pinned:
        models = [pinned] + [m for m in models if m != pinned]
    local = ""
    if (settings.get("local_base_url") or "").strip() and (settings.get("local_model") or "").strip():
        local = settings["local_model"].strip()
    return {"models": models, "local": local, "error": CHAIN_CACHE.get("error", "")}


def provider_snapshot(settings: dict) -> dict:
    """What this run will actually use, decided once when the run is created."""
    provider = (settings.get("provider") or "openrouter").lower()
    chain = resolve_chain(settings)
    if provider == "openrouter":
        key = openrouter_key(settings)
        if not key:
            return {"provider": "noop", "model": "noop-demo", "reason": "no_key",
                    "note": "No OpenRouter key yet — this run used the built-in noop model."}
        if not chain["models"]:
            return {"provider": "noop", "model": "noop-demo", "reason": "no_models",
                    "note": "OpenRouter's free model list could not be read — this run used noop."}
        return {"provider": "openrouter", "model": chain["models"][0],
                "models": chain["models"], "local": chain["local"], "reason": ""}
    if provider == "openai-compatible" and settings.get("base_url"):
        return {"provider": "openai-compatible", "model": settings.get("model") or "",
                "models": [settings.get("model") or ""], "local": chain["local"], "reason": ""}
    return {"provider": "noop", "model": "noop-demo", "reason": "configured_noop",
            "note": "No model configured — the stages ran on the built-in noop provider."}


# ── site intake ──────────────────────────────────────────────────────────────

class SiteParser(HTMLParser):
    """Pull the handful of facts about a page that a QA story can stand on."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.description = ""
        self.headings: list[dict] = []
        self.links: list[dict] = []
        self.forms: list[dict] = []
        self.images = 0
        self.scripts = 0
        self._in_title = False
        self._heading_tag: str | None = None
        self._heading_text: list[str] = []
        self._anchor_href: str | None = None
        self._anchor_text: list[str] = []
        self._form: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self._in_title = True
        elif tag == "meta" and (a.get("name") or "").lower() == "description":
            self.description = (a.get("content") or "").strip()[:300]
        elif tag in ("h1", "h2", "h3") and len(self.headings) < 30:
            self._heading_tag = tag
            self._heading_text = []
        elif tag == "a" and a.get("href") and len(self.links) < 60:
            self._anchor_href = a["href"]
            self._anchor_text = []
        elif tag == "form" and len(self.forms) < 10:
            self._form = {
                "action": a.get("action", ""),
                "method": (a.get("method") or "get").lower(),
                "fields": [],
            }
        elif tag in ("input", "textarea", "select") and self._form is not None:
            name = a.get("name") or a.get("id") or a.get("type") or "field"
            if len(self._form["fields"]) < 15:
                self._form["fields"].append(f"{tag}:{name}")
        elif tag == "img":
            self.images += 1
        elif tag == "script":
            self.scripts += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == self._heading_tag:
            text = " ".join("".join(self._heading_text).split())
            if text:
                self.headings.append({"level": tag, "text": text[:160]})
            self._heading_tag = None
        elif tag == "a" and self._anchor_href is not None:
            text = " ".join("".join(self._anchor_text).split())
            if text:
                self.links.append({"text": text[:80], "href": self._anchor_href[:200]})
            self._anchor_href = None
        elif tag == "form" and self._form is not None:
            self.forms.append(self._form)
            self._form = None

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._heading_tag:
            self._heading_text.append(data)
        if self._anchor_href is not None:
            self._anchor_text.append(data)


def fetch_site(url: str, timeout: int = 20) -> dict:
    """Fetch a site the way a visitor would and report what is actually there."""
    result = {
        "ok": False,
        "url": url,
        "final_url": "",
        "status_code": None,
        "title": "",
        "description": "",
        "headings": [],
        "links": [],
        "forms": [],
        "images": 0,
        "scripts": 0,
        "bytes": 0,
        "elapsed_ms": 0,
        "fetched_at": now_iso(),
        "error": "",
    }
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        result["error"] = "That does not look like a web address — it needs http:// or https:// and a domain."
        return result

    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; QA-Harness-UI/1.0)",
        "Accept": "text/html,application/xhtml+xml",
    })
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(2_000_000)
            charset = response.headers.get_content_charset() or "utf-8"
            html = body.decode(charset, errors="replace")
            result["status_code"] = response.status
            result["final_url"] = response.geturl()
            result["bytes"] = len(body)
    except urllib.error.HTTPError as exc:
        result["status_code"] = exc.code
        result["error"] = f"The site answered HTTP {exc.code} {exc.reason}."
        result["elapsed_ms"] = int((time.time() - started) * 1000)
        return result
    except urllib.error.URLError as exc:
        result["error"] = f"Could not reach the site: {exc.reason}."
        result["elapsed_ms"] = int((time.time() - started) * 1000)
        return result
    except (TimeoutError, OSError) as exc:
        result["error"] = f"Could not reach the site: {exc}."
        result["elapsed_ms"] = int((time.time() - started) * 1000)
        return result

    result["elapsed_ms"] = int((time.time() - started) * 1000)
    parser = SiteParser()
    try:
        parser.feed(html)
    except Exception as exc:  # a malformed page should not fail the run
        result["error"] = f"Page fetched but could not be parsed: {exc}"
    result.update({
        "ok": True,
        "title": " ".join(parser.title.split())[:200],
        "description": parser.description,
        "headings": parser.headings,
        "links": parser.links,
        "forms": parser.forms,
        "images": parser.images,
        "scripts": parser.scripts,
    })
    if not result["title"] and not result["headings"]:
        result["ok"] = False
        result["error"] = "The site answered, but there was no title and no heading on the page."
    return result


# ── story + project files ────────────────────────────────────────────────────

def build_story(run: dict) -> str:
    """Write the harness story file the way the harness expects to read it."""
    data = run["input"]
    story_id = run["story_id"]
    lines = [f"# {story_id}", "", "## User Story", ""]

    if run["kind"] == "url":
        url = data["url"]
        snap = run.get("intake") or {}
        lines.append(
            f"As a visitor, I want to open {url} and use what the site offers, "
            "so that I can get what I came for."
        )
        lines += ["", "## Acceptance Criteria", ""]
        lines += [
            "### AC1 — The page loads",
            "",
            "**Given** a visitor with a browser",
            f"**When** the visitor opens {url}",
            "**Then** the site answers with a success status and the page renders a title",
            "",
            "### AC2 — The main content is visible",
            "",
            "**Given** the page has loaded",
            "**When** the visitor looks at the page",
            "**Then** the main heading and the body content are visible",
            "",
            "### AC3 — The page is navigable",
            "",
            "**Given** the page has loaded",
            "**When** the visitor reads the page",
            "**Then** the links to the site's sections are present and reachable",
            "",
            "## Notes",
            "",
            f"- Site intake by the harness UI at {snap.get('fetched_at', now_iso())}.",
            f"- HTTP {snap.get('status_code')} from {snap.get('final_url') or url} "
            f"in {snap.get('elapsed_ms', 0)} ms.",
            f"- Page title: {snap.get('title') or '(none)'}",
        ]
        if snap.get("description"):
            lines.append(f"- Meta description: {snap['description']}")
        headings = snap.get("headings") or []
        if headings:
            lines.append("- Headings found: " + "; ".join(
                f"{h['level']}: {h['text']}" for h in headings[:10]))
        if snap.get("forms"):
            lines.append(f"- Forms found: {len(snap['forms'])}")
        if snap.get("links"):
            lines.append("- Sample links: " + ", ".join(
                l["text"] for l in snap["links"][:10]))
        if snap.get("error"):
            lines.append(f"- Site intake warning: {snap['error']}")
    else:
        lines.append(data.get("story", "").strip() or "(no user story given)")
        acceptance = (data.get("acceptance") or "").strip()
        if acceptance:
            lines += ["", "## Acceptance Criteria", "", acceptance]
        lines += ["", "## Notes", "",
                  f"- Submitted through the harness UI at {now_iso()}."]
        if data.get("url"):
            lines.append(f"- Related site: {data['url']}")
    lines.append("")
    return "\n".join(lines)


def build_project_yaml(run: dict) -> str:
    data = run["input"]
    name = run["project"]
    description = data.get("title") or data.get("url") or "Run from the QA harness UI"
    app_url = data.get("url") or ""
    lines = [
        "project:",
        f"  name: {name}",
        f"  description: {json.dumps(description)}",
        "",
        "application:",
        "  web: true",
        "  api: false",
        "  mobile: false",
        "",
        "automation:",
        "  framework: playwright",
        "  language: javascript",
        "",
        "target_repository:",
        "  path: ui/workspace",
        "  ci_workspace: false",
        "",
        "api:",
        "  rest: false",
        "  graphql: false",
        "  webhooks: false",
        "",
        "database:",
        "  enabled: false",
        "  type: none",
        "",
        "environments:",
        "  dev: true",
        "  staging: false",
        "  production: false",
        "",
        "safety:",
        "  production_execution: false",
        "  real_payments: false",
        "  destructive_database_operations: false",
        "",
    ]
    if app_url:
        lines += [f"app_url: {json.dumps(app_url)}", ""]
    return "\n".join(lines)


# ── a run ────────────────────────────────────────────────────────────────────

class Run:
    def __init__(self, run_id: str, kind: str, data: dict, mode: str, settings: dict):
        self.id = run_id
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.cancelled = False
        suffix = run_id.rsplit("-", 1)[-1]
        story_id = f"STORY-{stamp()}-{suffix}"
        self.state = {
            "id": run_id,
            "kind": kind,
            "input": data,
            "mode": mode,
            "provider": provider_snapshot(settings),
            "chain": resolve_chain(settings),
            "project": "ui-" + slugify(data.get("url") or data.get("title") or run_id, run_id)
                       + "-" + suffix,
            "story_id": story_id,
            "status": "queued",
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "intake": None,
            "stages": [],
            "final_report": "",
            "error": "",
            "log": [],
        }
        self.dir = RUNS_DIR / run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.save()

    # -- persistence ---------------------------------------------------------
    @property
    def story_path(self) -> Path:
        return PROJECTS_DIR / self.state["project"] / "stories" / f"{self.state['story_id']}.md"

    def save(self) -> None:
        with self.lock:
            self.state["updated_at"] = now_iso()
            write_json(self.dir / "run.json", self.state)

    def set_status(self, status: str, error: str = "") -> None:
        self.state["status"] = status
        if error:
            self.state["error"] = error
        self.save()

    def log(self, line: str) -> None:
        with self.lock:
            self.state["log"].append(f"{datetime.now().strftime('%H:%M:%S')}  {line}")
            del self.state["log"][:-400]
        self.save()

    # -- files the harness reads --------------------------------------------
    def write_inputs(self) -> None:
        project_dir = PROJECTS_DIR / self.state["project"]
        (project_dir / "stories").mkdir(parents=True, exist_ok=True)
        (project_dir / "project.yaml").write_text(build_project_yaml(self.state), encoding="utf-8")
        self.story_path.write_text(build_story(self.state), encoding="utf-8")

    # -- driving qa-run ------------------------------------------------------
    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name=f"run-{self.id}", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        self.log("Queued.")
        with RUN_QUEUE:
            if self.cancelled:
                self.set_status("stopped")
                return
            try:
                if self.state["kind"] == "url":
                    self.set_status("intake")
                    self.log("Site intake: fetching " + self.state["input"]["url"])
                    snapshot = fetch_site(self.state["input"]["url"])
                    self.state["intake"] = snapshot
                    if snapshot["ok"]:
                        self.log(f"Site intake: HTTP {snapshot['status_code']} · "
                                 f"title “{snapshot['title'] or '(none)'}” · "
                                 f"{len(snapshot['headings'])} headings · "
                                 f"{len(snapshot['links'])} links")
                    else:
                        self.log("Site intake failed: " + snapshot["error"])
                        self.set_status("awaiting_confirmation")
                        return
                self._proceed_locked()
            except Exception as exc:  # keep the UI usable whatever happens
                self.log(f"Run failed: {exc}")
                self.set_status("failed", str(exc))

    def resume(self) -> None:
        """Continue a run whose site intake needed a human decision."""
        self.log("Continuing past the failed site intake.")
        with RUN_QUEUE:
            try:
                self._proceed_locked()
            except Exception as exc:
                self.log(f"Run failed: {exc}")
                self.set_status("failed", str(exc))

    def _proceed_locked(self) -> None:
        """Write the project/story files and walk the stages. Caller holds RUN_QUEUE."""
        if self.state["status"] == "awaiting_confirmation":
            self.state["error"] = ""
        self.write_inputs()
        self.set_status("running")
        self.log(f"Story {self.state['story_id']} · mode {self.state['mode']}")
        stages = workflow_stages()
        for _ in range(len(stages) + 4):
            if self.cancelled:
                self.log("Stopped by the user.")
                self.set_status("stopped")
                return
            code, out, err = self.run_one_stage()
            self.sync_stages()
            if "All stages completed or skipped" in out:
                self.finish()
                return
            if code != 0:
                reason = (err or out).strip().splitlines()
                self.log("qa-run stopped: " + (reason[0] if reason else f"exit code {code}"))
                self.sync_stages()
                self.set_status("stopped", reason[0] if reason else "")
                return
            if not out.strip():
                self.set_status("stopped", "qa-run produced no output")
                return
        self.log("Stage loop limit reached.")
        self.finish()

    def run_one_stage(self) -> tuple[int, str, str]:
        rel = self.story_path.relative_to(ROOT).as_posix()
        cmd = [sys.executable, "qa-run", rel, "--mode", self.state["mode"]]
        settings = load_settings()
        try:
            proc = subprocess.run(
                cmd, cwd=str(ROOT), env=harness_env(settings),
                capture_output=True, text=True, timeout=900,
            )
        except subprocess.TimeoutExpired:
            return 1, "", "qa-run timed out after 900 seconds"
        out, err = proc.stdout or "", proc.stderr or ""
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("Stage:") or line.startswith("Status:"):
                self.log(line)
        for line in err.splitlines()[:4]:
            if line.strip():
                self.log("stderr: " + line.strip())
        return proc.returncode, out, err

    def sync_stages(self) -> None:
        """Mirror shared-state/<story>/stage-status.json into the run state."""
        status_file = STORY_ROOT / self.state["story_id"] / "stage-status.json"
        data = read_json(status_file, {}) or {}
        harness_stages = data.get("stages", {})
        if not harness_stages:
            return
        rows = []
        ai_labels = {
            "analysis": "analyst", "grill": "grill", "risk": "risk",
            "architecture": "architect", "specification": "specification",
            "test-design": "test_designer", "failure-analysis": "failure_analysis",
            "review": "reviewer",
        }
        for name in workflow_stages():
            info = harness_stages.get(name, {})
            ai_info = harness_stages.get(f"ai-{name}", {})
            artifacts = []
            for artifact in info.get("artifacts", []) or []:
                artifacts.append({"path": str(artifact), "name": Path(str(artifact)).name})
            ai_artifacts = []
            for artifact in ai_info.get("artifacts", []) or []:
                ai_artifacts.append({"path": str(artifact), "name": Path(str(artifact)).name})
            rows.append({
                "name": name,
                "status": info.get("status", "pending"),
                "started_at": info.get("started_at"),
                "completed_at": info.get("completed_at"),
                "reason": info.get("blocked_reason") or info.get("failed_reason") or info.get("skip_reason") or "",
                "artifacts": artifacts,
                "ai_status": ai_info.get("status"),
                "ai_artifacts": ai_artifacts,
                "model": self.ai_model_for(ai_labels.get(name)),
                "preview": self.preview(artifacts),
            })
        with self.lock:
            self.state["stages"] = rows
            report = STORY_ROOT / self.state["story_id"] / "final-report.md"
            if report.exists():
                self.state["final_report"] = report.read_text(encoding="utf-8", errors="replace")
        self.save()

    def ai_model_for(self, label: str | None) -> str:
        """Which model actually answered this stage's AI call.

        The harness writes one result file per agent under
        shared-state/<story>/ai-runs/<run-id>/, and the model recorded there is
        the one that replied — not necessarily the first in the chain.
        """
        if not label:
            return ""
        runs_dir = STORY_ROOT / self.state["story_id"] / "ai-runs"
        if not runs_dir.is_dir():
            return ""
        # Each AI stage writes its own run directory, so look for this agent's
        # result file across all of them and take the newest one.
        newest, newest_mtime = None, -1.0
        for candidate in runs_dir.glob(f"*/{label}.result.json"):
            try:
                mtime = candidate.stat().st_mtime
            except OSError:
                continue
            if mtime > newest_mtime:
                newest, newest_mtime = candidate, mtime
        if newest is None:
            return ""
        data = read_json(newest, {}) or {}
        return str(data.get("model") or "")

    def preview(self, artifacts: list[dict], limit: int = 700) -> str:
        for artifact in artifacts:
            path = ROOT / artifact["path"]
            if path.suffix == ".md" and path.exists():
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                body = "\n".join(
                    line for line in text.splitlines()
                    if line.strip() and not line.startswith("#") and not line.startswith("**")
                )
                return body[:limit]
        return ""

    def finish(self) -> None:
        self.sync_stages()
        if self.state["final_report"]:
            self.log("Final report written.")
            self.set_status("done")
        else:
            self.set_status("done")

    # -- view ----------------------------------------------------------------
    def view(self, include_report: bool = True) -> dict:
        with self.lock:
            state = json.loads(json.dumps(self.state))
        if not include_report:
            state["final_report"] = "1" if state.get("final_report") else ""
        return state


def load_run(run_id: str) -> Run | None:
    with RUNS_LOCK:
        run = RUNS.get(run_id)
    if run:
        return run
    data = read_json(RUNS_DIR / run_id / "run.json")
    if not data:
        return None
    run = Run.__new__(Run)
    run.id = run_id
    run.lock = threading.Lock()
    run.thread = None
    run.cancelled = True
    run.state = data
    run.dir = RUNS_DIR / run_id
    with RUNS_LOCK:
        RUNS[run_id] = run
    return run


def all_runs() -> list[dict]:
    items = []
    if RUNS_DIR.is_dir():
        for path in sorted(RUNS_DIR.iterdir(), reverse=True):
            data = read_json(path / "run.json")
            if data:
                items.append({
                    "id": data.get("id"),
                    "kind": data.get("kind"),
                    "label": (data.get("input", {}).get("url")
                              or data.get("input", {}).get("title")
                              or data.get("id")),
                    "status": data.get("status"),
                    "created_at": data.get("created_at"),
                    "mode": data.get("mode"),
                })
    return items


# ── HTTP ─────────────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "QAHarnessUI/1.0"

    def log_message(self, fmt, *args):  # quieter console
        sys.stderr.write("%s  %s\n" % (self.log_date_time_string(), fmt % args))

    # -- plumbing ------------------------------------------------------------
    def send_json(self, data, code: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, content_type: str) -> None:
        try:
            body = path.read_bytes()
        except OSError:
            self.send_json({"error": "not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    # -- routes --------------------------------------------------------------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                self.send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            elif path.startswith("/static/"):
                name = path[len("/static/"):]
                if "/" in name or name.startswith("."):
                    self.send_json({"error": "not found"}, 404)
                    return
                ext = Path(name).suffix
                types = {".css": "text/css; charset=utf-8",
                         ".js": "application/javascript; charset=utf-8",
                         ".svg": "image/svg+xml"}
                self.send_file(STATIC_DIR / name, types.get(ext, "text/plain; charset=utf-8"))
            elif path == "/api/health":
                self.send_json(health())
            elif path == "/api/models":
                settings = load_settings()
                self.send_json({
                    "key_set": bool(openrouter_key(settings)),
                    "chain": resolve_chain(settings, refresh=True),
                    "provider": settings.get("provider"),
                })
            elif path == "/api/settings":
                self.send_json(settings_view())
            elif path == "/api/runs":
                self.send_json({"runs": all_runs()})
            elif path.startswith("/api/runs/"):
                self.handle_run_get(path)
            else:
                self.send_json({"error": "not found"}, 404)
        except BrokenPipeError:
            pass
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/runs":
                self.create_run()
            elif path == "/api/settings":
                self.update_settings()
            elif path.startswith("/api/runs/") and path.endswith("/continue"):
                run = load_run(path.split("/")[3])
                if not run:
                    self.send_json({"error": "no such run"}, 404)
                    return
                if run.state["status"] != "awaiting_confirmation":
                    self.send_json({"error": "run is not waiting for confirmation"}, 409)
                    return
                threading.Thread(target=run.resume, daemon=True).start()
                self.send_json({"ok": True})
            elif path.startswith("/api/runs/") and path.endswith("/stop"):
                run = load_run(path.split("/")[3])
                if not run:
                    self.send_json({"error": "no such run"}, 404)
                    return
                run.cancelled = True
                self.send_json({"ok": True})
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)

    # -- run routes ----------------------------------------------------------
    def handle_run_get(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]     # api, runs, <id>, <what?>
        if len(parts) < 3:
            self.send_json({"error": "bad request"}, 400)
            return
        run = load_run(parts[2])
        if not run:
            self.send_json({"error": "no such run"}, 404)
            return
        what = parts[3] if len(parts) > 3 else ""
        if what == "":
            self.send_json(run.view())
        elif what == "artifact":
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rel = (query.get("path") or [""])[0]
            target = (ROOT / rel).resolve()
            if not str(target).startswith(str(ROOT)) or not target.is_file():
                self.send_json({"error": "no such artifact"}, 404)
                return
            self.send_json({
                "path": rel,
                "name": target.name,
                "content": target.read_text(encoding="utf-8", errors="replace"),
            })
        elif what == "download":
            self.download_zip(run)
        else:
            self.send_json({"error": "not found"}, 404)

    def download_zip(self, run: Run) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            story_dir = STORY_ROOT / run.state["story_id"]
            if story_dir.is_dir():
                for file in sorted(story_dir.rglob("*")):
                    if file.is_file():
                        archive.write(file, file.relative_to(ROOT).as_posix())
            if run.story_path.exists():
                archive.write(run.story_path, run.story_path.relative_to(ROOT).as_posix())
            project_yaml = PROJECTS_DIR / run.state["project"] / "project.yaml"
            if project_yaml.exists():
                archive.write(project_yaml, project_yaml.relative_to(ROOT).as_posix())
            archive.writestr(f"runs/{run.id}/run.json",
                             json.dumps(run.state, indent=2, ensure_ascii=False))
        payload = buffer.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         f'attachment; filename="{run.id}-artifacts.zip"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    # -- writes --------------------------------------------------------------
    def create_run(self) -> None:
        data = self.body_json()
        kind = data.get("kind") if data.get("kind") in ("url", "story") else "url"
        mode = "ai" if data.get("mode") == "ai" else "deterministic"
        url = (data.get("url") or "").strip()
        story = (data.get("story") or "").strip()
        title = (data.get("title") or "").strip()
        acceptance = (data.get("acceptance") or "").strip()

        if kind == "url":
            if not url:
                self.send_json({"error": "A site URL is required."}, 400)
                return
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                self.send_json({"error": "That does not look like a web address. "
                                         "Use the full URL, starting with http:// or https://."}, 400)
                return
        else:
            if len(story) < 20:
                self.send_json({"error": "A user story needs a bit more than that — "
                                         "at least a sentence describing who does what."}, 400)
                return

        run_id = f"run-{stamp()}-{secrets.token_hex(2)}"
        settings = load_settings()
        run = Run(run_id, kind, {
            "url": url if kind == "url" else (url or ""),
            "story": story,
            "title": title,
            "acceptance": acceptance,
        }, mode, settings)
        with RUNS_LOCK:
            RUNS[run_id] = run
        run.start()
        self.send_json({"id": run_id, "run": run.view()})

    def update_settings(self) -> None:
        data = self.body_json()
        settings = load_settings()
        if data.get("provider") in ("noop", "openai-compatible", "openrouter"):
            settings["provider"] = data["provider"]
        for key in ("base_url", "model", "local_base_url", "local_model"):
            if key in data:
                settings[key] = (data.get(key) or "").strip()
        if "temperature" in data:
            try:
                settings["temperature"] = max(0.0, min(2.0, float(data["temperature"])))
            except (TypeError, ValueError):
                pass
        if data.get("max_free_models"):
            try:
                settings["max_free_models"] = max(1, min(25, int(data["max_free_models"])))
            except (TypeError, ValueError):
                pass
        if data.get("api_key") == "__clear__":
            settings["api_key"] = ""
        elif data.get("api_key"):
            settings["api_key"] = data["api_key"]
        save_settings(settings)
        resolve_chain(settings, refresh=True)
        self.send_json(settings_view())


# ── views ────────────────────────────────────────────────────────────────────

def settings_view() -> dict:
    settings = load_settings()
    key = openrouter_key(settings)
    chain = resolve_chain(settings)
    return {
        "provider": settings.get("provider", "openrouter"),
        "base_url": settings.get("base_url", ""),
        "model": settings.get("model", ""),
        "local_base_url": settings.get("local_base_url", ""),
        "local_model": settings.get("local_model", ""),
        "temperature": settings.get("temperature", 0.3),
        "max_free_models": settings.get("max_free_models", 12),
        "api_key_set": bool(key),
        "api_key_source": ("env" if os.environ.get("OPENROUTER_API_KEY")
                           else "file" if OPENROUTER_KEY_FILE.exists() and key else
                           "settings" if settings.get("api_key") else "none"),
        "chain": chain,
    }


def health() -> dict:
    node = shutil.which("node")
    npx = shutil.which("npx")
    playwright_pkg = (WORKSPACE_DIR / "node_modules" / "@playwright" / "test").is_dir()
    chrome = chrome_path()
    k6 = shutil.which("k6")
    settings = load_settings()
    snapshot = provider_snapshot(settings)
    return {
        "harness_root": str(ROOT),
        "stages": workflow_stages(),
        "python": sys.version.split()[0],
        "node": node or "",
        "npx": npx or "",
        "playwright_installed": playwright_pkg,
        "browser": Path(chrome).name if chrome else "",
        "k6": k6 or "",
        "workspace": str(WORKSPACE_DIR),
        "provider": snapshot["provider"],
        "model": snapshot.get("model", ""),
        "provider_reason": snapshot.get("reason", ""),
        "ai_ready": snapshot["provider"] != "noop",
        "execution_ready": bool(npx and playwright_pkg),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="QA Harness UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"QA Harness UI on http://{args.host}:{args.port}")
    print(f"harness root: {ROOT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
        server.shutdown()


if __name__ == "__main__":
    main()
