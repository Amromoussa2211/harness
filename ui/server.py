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
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import ssl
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
    "device": "desktop",         # desktop | iphone-13 | pixel-5 | android-360
}

# Device presets: the same Playwright engine, a phone viewport and a phone UA.
DEVICES = {
    "desktop": {"label": "Desktop (1280x720)", "playwright": "", "viewport": "1280x720",
                "user_agent": ""},
    "iphone-13": {"label": "iPhone 13 (390x844)", "playwright": "iPhone 13",
                  "viewport": "390x844",
                  "user_agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                                 "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 "
                                 "Mobile/15E148 Safari/604.1")},
    "pixel-5": {"label": "Pixel 5 (393x851)", "playwright": "Pixel 5",
                "viewport": "393x851",
                "user_agent": ("Mozilla/5.0 (Linux; Android 13; Pixel 5) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")},
    "android-360": {"label": "Android phone (360x800)", "playwright": "Pixel 5",
                    "viewport": "360x800",
                    "user_agent": ("Mozilla/5.0 (Linux; Android 12) AppleWebKit/537.36 "
                                   "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")},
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


# ── TLS: a Python without CA certificates poisons every stage ────────────────
#
# python.org's macOS installer ships without a CA bundle, so every https call
# fails with CERTIFICATE_VERIFY_FAILED and the run dies quietly: intake, the
# model calls and the execution stage all at once. If certifi is installed we
# point OpenSSL at it, and either way the UI says what is wrong in plain words.

CERTIFI_PATH = ""
TLS_PROBE = {"at": 0.0, "ok": None, "detail": "", "fix": ""}


def _install_certifi() -> str:
    """Use certifi's bundle when nothing else has been chosen."""
    global CERTIFI_PATH
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE"):
        return ""
    try:
        import certifi
    except ImportError:
        return ""
    CERTIFI_PATH = certifi.where()
    os.environ.setdefault("SSL_CERT_FILE", CERTIFI_PATH)
    os.environ.setdefault("REQUESTS_CA_BUNDLE", CERTIFI_PATH)
    try:
        ssl._create_default_https_context = lambda: ssl.create_default_context(  # noqa: SLF001
            cafile=CERTIFI_PATH)
    except (AttributeError, ssl.SSLError):
        pass
    return CERTIFI_PATH


_install_certifi()


TLS_FIX = ("This Python has no CA certificates. Install them with `pip install certifi` "
           "(the app then uses them automatically), or run "
           "`/Applications/Python 3.x/Install Certificates.command` if Python came from "
           "python.org, or export SSL_CERT_FILE to a bundle you trust.")


def is_tls_trust_error(exc: BaseException | None) -> bool:
    """Is this the "no CA certificates" failure rather than a network problem?"""
    seen: list[BaseException] = []
    while exc is not None and exc not in seen and len(seen) < 5:
        seen.append(exc)
        if isinstance(exc, ssl.SSLCertVerificationError):
            return True
        text = f"{exc}".lower()
        if ("certificate_verify_failed" in text or "no certificate or crl found" in text
                or "unable to get local issuer certificate" in text
                or "self-signed certificate in certificate chain" in text):
            return True
        exc = getattr(exc, "reason", None) or getattr(exc, "__cause__", None)
    return False


def tls_probe(force: bool = False) -> dict:
    """One cheap https request with verification on, cached for a few minutes."""
    if not force and TLS_PROBE["ok"] is not None and time.time() - TLS_PROBE["at"] < 300:
        return dict(TLS_PROBE)
    url = "https://openrouter.ai/api/v1/models"
    if os.environ.get("QA_FORCE_TLS_FAILURE"):
        # Test seam: show the warning on a machine whose certificates are fine.
        result = {"at": time.time(), "ok": False, "detail": "forced by QA_FORCE_TLS_FAILURE",
                  "fix": TLS_FIX, "certifi": CERTIFI_PATH}
        TLS_PROBE.clear()
        TLS_PROBE.update(result)
        return dict(result)
    request = urllib.request.Request(url, headers={"User-Agent": "QA-Harness-UI/1.0"})
    result = {"at": time.time(), "ok": True, "detail": "", "fix": "", "certifi": CERTIFI_PATH}
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            response.read(1)
    except ssl.SSLError as exc:
        if not is_tls_trust_error(exc):
            result.update({"ok": None, "detail": str(exc)})
            TLS_PROBE.clear()
            TLS_PROBE.update(result)
            return dict(result)
        result.update({
            "ok": False,
            "detail": str(exc),
            "fix": TLS_FIX,
        })
    except urllib.error.URLError as exc:
        if is_tls_trust_error(exc):
            result.update({
                "ok": False,
                "detail": str(exc.reason),
                "fix": TLS_FIX,
            })
        else:
            result.update({"ok": None, "detail": str(exc.reason)})   # network, not TLS
    except (TimeoutError, OSError) as exc:
        result.update({"ok": None, "detail": str(exc)})
    TLS_PROBE.clear()
    TLS_PROBE.update(result)
    return dict(result)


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


def harness_env(settings: dict, project: dict | None = None) -> dict:
    """Environment for qa-run: one provider setting, mapped to the harness env."""
    env = os.environ.copy()
    provider = (settings.get("provider") or "openrouter").lower()
    env["AI_ENABLED"] = "true"
    if project:
        if project.get("base_url"):
            env["QA_BASE_URL"] = project["base_url"]
        if project.get("secret"):
            try:
                secret = decrypt_secret(project["secret"])
            except (ValueError, KeyError):
                secret = ""
            if secret:
                if project.get("auth") == "token":
                    env["QA_AUTH_TOKEN"] = secret
                else:
                    env["QA_LOGIN_PASSWORD"] = secret
        if project.get("username"):
            env["QA_LOGIN_USERNAME"] = project["username"]
    state_file = WORKSPACE_DIR / ".auth" / "state.json"
    if state_file.exists():
        env["QA_STORAGE_STATE"] = str(state_file)
    else:
        env.pop("QA_STORAGE_STATE", None)
    env["AI_TEMPERATURE"] = str(settings.get("temperature", 0.3))
    env["AI_TIMEOUT_S"] = "180"
    if chrome_path():
        env["PW_CHANNEL"] = "chrome"
    device = settings.get("device") or "desktop"
    if device != "desktop":
        env["QA_DEVICE"] = device
        env["QA_VIEWPORT"] = DEVICES.get(device, DEVICES["desktop"])["viewport"]
    else:
        env.pop("QA_DEVICE", None)
        env.pop("QA_VIEWPORT", None)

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


def adb_status() -> dict:
    """Is there an Android device on this machine that Appium could drive?"""
    adb = shutil.which("adb")
    status = {"adb": adb or "", "devices": [], "appium": shutil.which("appium") or "",
              "driver": False, "ready": False, "reason": "", "check": "adb devices"}
    if not adb:
        status["reason"] = ("adb is not installed here, so a native Android run is not "
                            "possible on this machine.")
        return status
    try:
        out = subprocess.run([adb, "devices"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        status["reason"] = f"adb could not be run: {exc}"
        return status
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            status["devices"].append(parts[0])
    if not status["devices"]:
        status["reason"] = ("No Android device connected. Plug the phone in, enable USB "
                            "debugging, then run `adb devices` and accept the prompt on "
                            "the phone.")
        return status
    if not status["appium"]:
        status["reason"] = ("A device is connected, but Appium is not installed "
                            "(`npm install -g appium && appium driver install uiautomator2`).")
        return status
    try:
        listed = subprocess.run([status["appium"], "driver", "list"], capture_output=True,
                                text=True, timeout=20).stdout.lower()
        status["driver"] = "uiautomator2" in listed
    except (OSError, subprocess.SubprocessError):
        status["driver"] = False
    if not status["driver"]:
        status["reason"] = ("Appium is installed but the uiautomator2 driver is not "
                            "(`appium driver install uiautomator2`).")
        return status
    status["ready"] = True
    return status


def device_preset(settings: dict) -> dict:
    return DEVICES.get(settings.get("device") or "desktop", DEVICES["desktop"])


def fetch_site(url: str, timeout: int = 20, user_agent: str = "") -> dict:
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
        "User-Agent": user_agent or "Mozilla/5.0 (compatible; QA-Harness-UI/1.0)",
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
    except ssl.SSLError as exc:
        if not is_tls_trust_error(exc):
            result["error"] = f"Could not reach the site: {exc}."
            result["elapsed_ms"] = int((time.time() - started) * 1000)
            return result
        probe = tls_probe(force=True)
        result["error"] = ("Site intake could not verify the https certificate. "
                           + (probe.get("fix") or ""))
        result["tls_failure"] = True
        result["elapsed_ms"] = int((time.time() - started) * 1000)
        return result
    except (TimeoutError, OSError) as exc:
        if is_tls_trust_error(exc):
            probe = tls_probe(force=True)
            result["error"] = ("Site intake could not verify the https certificate. "
                               + (probe.get("fix") or ""))
            result["tls_failure"] = True
            result["elapsed_ms"] = int((time.time() - started) * 1000)
            return result
        result["error"] = f"Could not reach the site: {exc}."
        result["elapsed_ms"] = int((time.time() - started) * 1000)
        return result

    result["elapsed_ms"] = int((time.time() - started) * 1000)
    parser = SiteParser()
    try:
        parser.feed(html)
    except Exception as exc:  # a malformed page should not fail the run
        result["error"] = f"Page fetched but could not be parsed: {exc}"
    viewport = re.search(
        r'<meta[^>]+name=["\']viewport["\'][^>]*>', html, re.IGNORECASE)
    mobile_hints = []
    if viewport:
        mobile_hints.append("declares a viewport meta tag")
    if re.search(r'@media[^{]*(max-width|min-width)', html, re.IGNORECASE):
        mobile_hints.append("uses responsive media queries")
    if re.search(r'(is-mobile|mobile-nav|hamburger|menu-toggle)', html, re.IGNORECASE):
        mobile_hints.append("has a mobile nav pattern")
    result["device_user_agent"] = bool(user_agent)
    result["mobile_viewport"] = bool(viewport)
    result["mobile_hints"] = mobile_hints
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


# ── projects: one site under test, with optional test credentials ───────────
#
# Credentials are encrypted before they touch the disk. The key lives in
# ui/.credential-key (git-ignored, 32 random bytes, written once). With
# `cryptography` installed the file is a real Fernet token; without it the same
# plaintext is sealed with an HMAC-SHA256 keystream and an HMAC tag, which is
# still confidential and tamper-evident but hand-rolled. The UI says which one
# is in use rather than pretending they are the same.

PROJECTS_PATH = UI_DIR / "projects.json"
CREDENTIAL_KEY_FILE = UI_DIR / ".credential-key"


def credential_key() -> bytes:
    if CREDENTIAL_KEY_FILE.exists():
        raw = CREDENTIAL_KEY_FILE.read_bytes()
        if len(raw) >= 32:
            return raw[:32]
    key = secrets.token_bytes(32)
    CREDENTIAL_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    CREDENTIAL_KEY_FILE.write_bytes(key)
    try:
        os.chmod(CREDENTIAL_KEY_FILE, 0o600)
    except OSError:
        pass
    return key


def _subkeys() -> tuple[bytes, bytes]:
    key = credential_key()
    return (hmac.new(key, b"encrypt", hashlib.sha256).digest(),
            hmac.new(key, b"authenticate", hashlib.sha256).digest())


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = b""
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return out[:length]


def encryption_scheme() -> str:
    try:
        import cryptography  # noqa: F401
        return "fernet"
    except ImportError:
        return "hmac-ctr"


def encrypt_secret(plain: str) -> dict:
    if not plain:
        return {}
    if encryption_scheme() == "fernet":
        from cryptography.fernet import Fernet
        import base64
        token = Fernet(base64.urlsafe_b64encode(credential_key())).encrypt(plain.encode())
        return {"scheme": "fernet", "blob": token.decode()}
    enc_key, mac_key = _subkeys()
    nonce = secrets.token_bytes(16)
    data = plain.encode()
    cipher = bytes(a ^ b for a, b in zip(data, _keystream(enc_key, nonce, len(data))))
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    return {"scheme": "hmac-ctr", "nonce": nonce.hex(), "blob": cipher.hex(),
            "tag": tag.hex()}


def decrypt_secret(sealed: dict) -> str:
    if not sealed:
        return ""
    if sealed.get("scheme") == "fernet":
        from cryptography.fernet import Fernet
        import base64
        return Fernet(base64.urlsafe_b64encode(credential_key())).decrypt(
            sealed["blob"].encode()).decode()
    enc_key, mac_key = _subkeys()
    nonce = bytes.fromhex(sealed.get("nonce", ""))
    cipher = bytes.fromhex(sealed.get("blob", ""))
    expected = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, bytes.fromhex(sealed.get("tag", ""))):
        raise ValueError("the stored credential failed its integrity check")
    return bytes(a ^ b for a, b in zip(cipher, _keystream(enc_key, nonce, len(cipher)))).decode()


def load_projects() -> dict:
    data = read_json(PROJECTS_PATH, {}) or {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("projects", [])
    data.setdefault("active", "")
    return data


def save_projects(data: dict) -> None:
    write_json(PROJECTS_PATH, data)
    try:
        os.chmod(PROJECTS_PATH, 0o600)
    except OSError:
        pass


SIGN_IN_WORDS = ("login", "log-in", "signin", "sign-in", "auth", "account")

FIELD_TYPE_HINTS = {
    "password": "password", "email": "email", "tel": "tel", "phone": "tel",
    "code": "code", "otp": "code", "number": "text", "text": "text",
}


def describe_sign_in_field(field: dict, index: int) -> dict:
    """One row of the sign-in form, labelled the way the page labels it."""
    name = str(field.get("name") or field.get("id") or "")
    kind = str(field.get("type") or "").lower()
    placeholder = str(field.get("placeholder") or "")
    label = str(field.get("label") or "").strip() or placeholder
    haystack = f"{name} {kind} {label} {placeholder}".lower()
    if not label:
        if "password" in haystack:
            label = "Password"
        elif any(word in haystack for word in ("code", "otp")):
            label = "One-time code"
        elif "phone" in haystack or kind == "tel":
            label = "Phone number"
        elif "email" in haystack or kind == "email":
            label = "Email"
        else:
            label = f"Field {index + 1}" + (f" ({name})" if name else "")
    if "password" in haystack:
        widget = "password"
    elif any(word in haystack for word in ("code", "otp")):
        widget = "code"
    elif kind in ("email", "tel"):
        widget = kind
    else:
        widget = "text"
    return {"key": name or f"field-{index + 1}", "label": label,
            "placeholder": placeholder, "widget": widget, "type": kind}


def auth_wall(crawl: dict) -> dict | None:
    """Does this site put its content behind a sign-in, and what does the form ask for?"""
    for flow in crawl.get("flows") or []:
        fields = [str(field.get("name") or field.get("type") or "") if isinstance(field, dict)
                  else str(field) for field in (flow.get("fields") or [])]
        names = " ".join(fields).lower()
        page = str(flow.get("page") or "")
        looks_like_sign_in = any(word in page.lower() for word in SIGN_IN_WORDS)
        has_password = "password" in names
        has_code = "code" in names or "otp" in names
        has_phone = "phone" in names or "tel" in names
        if has_password or (has_code and (has_phone or looks_like_sign_in)) or (
                has_phone and looks_like_sign_in):
            described = [describe_sign_in_field(field, index)
                         for index, field in enumerate(flow.get("fields") or [])
                         if isinstance(field, dict)]
            return {
                "login_page": page,
                "fields": fields,
                "form_fields": described,
                "kind": "password" if has_password else "code",
                "asks_for": ("a password" if has_password
                             else "a phone number and a one-time code" if has_phone
                             else "a one-time code"),
            }
    for page in crawl.get("pages") or []:
        url = str(page.get("url") or "")
        if page.get("forms") and any(word in url.lower() for word in SIGN_IN_WORDS):
            return {"login_page": url, "fields": [], "kind": "unknown",
                    "asks_for": "a sign-in the crawl could not read"}
    return None


def site_origin(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else url


def save_run_credentials(site: str, login_page: str, username: str, secret: str,
                         project_id: str = "") -> dict:
    """Store what the person typed, encrypted, in the same place projects live."""
    store = load_projects()
    project_id = project_id or ("proj-" + secrets.token_hex(4))
    existing = next((item for item in store["projects"] if item.get("id") == project_id), {})
    entry = {
        "id": project_id,
        "name": existing.get("name") or ("Site sign-in for " + site),
        "base_url": existing.get("base_url") or login_page or site,
        "auth": "password",
        "username": username,
        "username_hint": ((username[:3] + "\u2026" + username[-2:])
                          if len(username) > 5 else ("set" if username else "")),
        "created_at": existing.get("created_at") or now_iso(),
        "needs_login": True,
        "secret": encrypt_secret(secret) if secret else existing.get("secret") or {},
    }
    store["projects"] = [item for item in store["projects"] if item.get("id") != project_id] + [entry]
    if not store.get("active"):
        store["active"] = project_id
    save_projects(store)
    return entry


def attempt_login(project: dict, code: str = "", screen_code: bool = False,
                  fields: dict | None = None) -> dict:
    """Sign in once with the project's credentials and keep the session."""
    if not project or not project.get("secret"):
        return {}
    node = shutil.which("node")
    script = WORKSPACE_DIR / "login.js"
    if not node or not script.exists():
        return {"ok": False, "reason": "node or ui/workspace/login.js is missing",
                "at": now_iso()}
    env = harness_env(load_settings(), project)
    env["QA_AUTH_DIR"] = str(WORKSPACE_DIR / ".auth")
    if code:
        env["QA_LOGIN_CODE"] = code
    if screen_code:
        env["QA_LOGIN_SCREEN_CODE"] = "1"
    if fields:
        env["QA_LOGIN_FIELDS"] = json.dumps(fields)
    if project.get("base_url"):
        env["QA_LOGIN_URL"] = project["base_url"]
    try:
        proc = subprocess.run([node, str(script)], cwd=str(WORKSPACE_DIR), env=env,
                              capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "the sign-in did not finish within 120 seconds",
                "at": now_iso()}
    lines = (proc.stdout or "").strip().splitlines()
    try:
        result = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        result = {"ok": False, "reason": (proc.stderr or "no output from login.js").strip()[:200]}
    result.setdefault("ok", False)
    result["at"] = now_iso()
    return result


def projects_view() -> dict:
    data = load_projects()
    items = []
    for project in data.get("projects", []):
        sealed = project.get("secret") or {}
        items.append({
            "id": project.get("id"),
            "name": project.get("name"),
            "base_url": project.get("base_url", ""),
            "auth": project.get("auth", "none"),
            "has_credentials": bool(sealed),
            "username_hint": project.get("username_hint", ""),
            "created_at": project.get("created_at", ""),
            "needs_login": bool(project.get("needs_login")),
        })
    active = data.get("active") or ""
    if active and not any(item["id"] == active for item in items):
        active = ""
    return {"projects": items, "active": active,
            "encryption": encryption_scheme(),
            "store": str(PROJECTS_PATH.relative_to(ROOT))}


def project_by_id(project_id: str) -> dict | None:
    for project in load_projects().get("projects", []):
        if project.get("id") == project_id:
            return project
    return None


# ── integrations (ClickUp, Jira) ─────────────────────────────────────────────
#
# Tokens live in ui/integrations.json (git-ignored, mode 600) and never leave
# this process: the page only ever learns "connected" plus a four-character
# hint. Revoke deletes the stored token from the file.

INTEGRATIONS_PATH = UI_DIR / "integrations.json"
# Test seams: point the API clients at a local stub during a UI walkthrough.
CLICKUP_API = os.environ.get("CLICKUP_API_BASE", "https://api.clickup.com/api/v2").rstrip("/")
JIRA_API_BASE = os.environ.get("JIRA_API_BASE", "").rstrip("/")
PROVIDER_LABELS = {"clickup": "ClickUp", "jira": "Jira"}
JIRA_FIELD_CACHE: dict[str, dict] = {}


def load_integrations() -> dict:
    data = read_json(INTEGRATIONS_PATH, {}) or {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("active", "")
    return data


def save_integrations(data: dict) -> None:
    write_json(INTEGRATIONS_PATH, data)
    try:
        os.chmod(INTEGRATIONS_PATH, 0o600)
    except OSError:
        pass


def _tail(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    return "…" + value[-4:] if len(value) > 8 else "set"


def integrations_view() -> dict:
    data = load_integrations()
    clickup = data.get("clickup") or {}
    jira = data.get("jira") or {}
    providers = {
        "clickup": {
            "connected": bool(clickup.get("token")),
            "label": "ClickUp",
            "hint": _tail(clickup.get("token", "")),
            "account": clickup.get("account", ""),
            "since": clickup.get("since", ""),
        },
        "jira": {
            "connected": bool(jira.get("token")),
            "label": "Jira",
            "hint": _tail(jira.get("token", "")),
            "site": jira.get("site", ""),
            "email": jira.get("email", ""),
            "account": jira.get("account", ""),
            "since": jira.get("since", ""),
        },
    }
    connected = [name for name, info in providers.items() if info["connected"]]
    active = data.get("active") or ""
    if active not in connected:
        active = connected[0] if connected else ""
    return {"providers": providers, "active": active,
            "any_connected": bool(connected), "connected": connected}


def http_json(url: str, headers: dict, timeout: int = 20) -> tuple[int, object]:
    """A GET that always returns (status, parsed body or an error string)."""
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(body) if body.strip() else {}
            except json.JSONDecodeError:
                return response.status, body[:400]
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed: object = json.loads(body)
        except json.JSONDecodeError:
            parsed = body[:300]
        return exc.code, parsed
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, f"could not reach the API: {exc}"


def api_message(body: object) -> str:
    if isinstance(body, dict):
        for key in ("message", "errorMessages", "error", "err"):
            value = body.get(key)
            if isinstance(value, list) and value:
                return str(value[0])
            if isinstance(value, str) and value:
                return value
    if isinstance(body, str) and body:
        return body[:200]
    return "the API refused the request"


def adf_text(node: object) -> str:
    """Flatten Atlassian Document Format (Jira Cloud descriptions) to plain text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_text(item) for item in node)
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    if kind == "text":
        return str(node.get("text") or "")
    if kind == "hardBreak":
        return "\n"
    if kind == "mention":
        return "@" + str((node.get("attrs") or {}).get("text") or "someone")
    inner = "".join(adf_text(child) for child in (node.get("content") or []))
    if kind in ("paragraph", "heading"):
        return inner + "\n"
    if kind == "listItem":
        return "- " + inner.strip() + "\n"
    if kind in ("bulletList", "orderedList", "codeBlock", "blockquote", "panel"):
        return inner + "\n"
    return inner


def split_acceptance(text: str) -> tuple[str, str]:
    """Pull an acceptance-criteria block out of a plain-text description."""
    text = (text or "").replace("\r\n", "\n").strip()
    match = re.search(r"^[#*\s]*acceptance criteria[^\n]*\n", text, re.IGNORECASE | re.MULTILINE)
    if not match:
        return text, ""
    head = text[:match.start()].strip()
    tail = text[match.end():]
    stop = re.search(r"^[#*\s]*(notes|definition of done|dod|references?|links?)\b",
                     tail, re.IGNORECASE | re.MULTILINE)
    criteria = (tail[:stop.start()] if stop else tail).strip()
    return head, criteria


def clickup_headers(token: str) -> dict:
    return {"Authorization": token.strip(), "Accept": "application/json"}


def validate_clickup(token: str) -> tuple[bool, str]:
    status, body = http_json(CLICKUP_API + "/user", clickup_headers(token))
    if status == 200 and isinstance(body, dict):
        user = body.get("user") or {}
        return True, str(user.get("username") or user.get("email") or "ClickUp account")
    if status in (401, 403):
        return False, "ClickUp rejected that token (HTTP %s)." % status
    return False, f"ClickUp check failed: HTTP {status} · {api_message(body)}"


def fetch_clickup_ticket(token: str, task_id: str) -> tuple[bool, dict]:
    url = CLICKUP_API + "/task/" + urllib.parse.quote(task_id, safe="")
    status, body = http_json(url, clickup_headers(token))
    if status != 200 or not isinstance(body, dict):
        if status == 404:
            return False, {"error": f"ClickUp has no task {task_id} in reach."}
        return False, {"error": f"ClickUp answered HTTP {status} · {api_message(body)}"}
    description = str(body.get("text_content") or body.get("description") or "")
    description, acceptance = split_acceptance(description)
    for field in body.get("custom_fields") or []:
        name = str(field.get("name") or "")
        if "acceptance" in name.lower():
            value = field.get("value")
            if isinstance(value, str) and value.strip():
                acceptance = (acceptance + "\n\n" + value.strip()).strip()
    title = str(body.get("name") or task_id)
    return True, {
        "provider": "clickup",
        "id": str(body.get("id") or task_id),
        "custom_id": body.get("custom_id") or "",
        "title": title,
        "description": description.strip(),
        "acceptance": acceptance.strip(),
        "url": str(body.get("url") or ""),
        "status": str((body.get("status") or {}).get("status") or ""),
        "list": str((body.get("list") or {}).get("name") or ""),
    }


def jira_site(site: str) -> str:
    site = (site or "").strip().rstrip("/")
    if not site:
        return ""
    if not re.match(r"^https?://", site, re.IGNORECASE):
        site = "https://" + site
    return site


def jira_headers(email: str, token: str) -> dict:
    raw = f"{email.strip()}:{token.strip()}".encode("utf-8")
    return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii"),
            "Accept": "application/json"}


def jira_get(site: str, email: str, token: str, path: str) -> tuple[int, object]:
    """Jira Cloud answers on /rest/api/3, older servers on /rest/api/2."""
    status, body = 0, {}
    for version in ("3", "2"):
        base = JIRA_API_BASE or site
        status, body = http_json(f"{base}/rest/api/{version}{path}", jira_headers(email, token))
        if status != 404:
            return status, body
    return status, body


def validate_jira(site: str, email: str, token: str) -> tuple[bool, str]:
    site = jira_site(site)
    if not site:
        return False, "Jira needs the site URL, for example https://your-team.atlassian.net."
    status, body = jira_get(site, email, token, "/myself")
    if status == 200 and isinstance(body, dict):
        return True, str(body.get("displayName") or body.get("emailAddress") or "Jira account")
    if status in (401, 403):
        return False, f"Jira rejected those credentials (HTTP {status}). Check the email and token."
    return False, f"Jira check failed: HTTP {status} · {api_message(body)}"


def jira_field_names(site: str, email: str, token: str) -> dict:
    cached = JIRA_FIELD_CACHE.get(site)
    if cached is not None:
        return cached
    names: dict = {}
    status, body = jira_get(site, email, token, "/field")
    if status == 200 and isinstance(body, list):
        for field in body:
            if isinstance(field, dict) and field.get("id"):
                names[str(field["id"])] = str(field.get("name") or "")
    JIRA_FIELD_CACHE[site] = names
    return names


def fetch_jira_ticket(site: str, email: str, token: str, key: str) -> tuple[bool, dict]:
    site = jira_site(site)
    status, body = jira_get(site, email, token,
                           "/issue/" + urllib.parse.quote(key, safe="") + "?fields=*all")
    if status == 404:
        return False, {"error": f"Jira has no issue {key} on {site}."}
    if status != 200 or not isinstance(body, dict):
        return False, {"error": f"Jira answered HTTP {status} · {api_message(body)}"}
    fields = body.get("fields") or {}
    description = fields.get("description")
    if isinstance(description, dict):
        description = adf_text(description)
    description, acceptance = split_acceptance(str(description or ""))
    names = jira_field_names(site, email, token)
    for field_id, field_name in names.items():
        if "acceptance" not in field_name.lower():
            continue
        value = fields.get(field_id)
        if isinstance(value, dict):
            value = adf_text(value)
        if isinstance(value, str) and value.strip():
            acceptance = (acceptance + "\n\n" + value.strip()).strip()
    return True, {
        "provider": "jira",
        "id": str(body.get("key") or key),
        "title": str(fields.get("summary") or key),
        "description": description.strip(),
        "acceptance": acceptance.strip(),
        "url": f"{site}/browse/{urllib.parse.quote(str(body.get('key') or key), safe='')}",
        "status": str((fields.get("status") or {}).get("name") or ""),
        "list": str((fields.get("project") or {}).get("name") or ""),
    }


TICKET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def fetch_ticket(provider: str, ticket_id: str) -> tuple[bool, dict]:
    data = load_integrations()
    provider = (provider or "").strip().lower()
    ticket_id = (ticket_id or "").strip()
    if provider not in PROVIDER_LABELS:
        return False, {"error": "Pick ClickUp or Jira."}
    if not TICKET_ID_RE.match(ticket_id):
        return False, {"error": "That does not look like a ticket id (letters, digits, dash)."}
    stored = data.get(provider) or {}
    if not stored.get("token"):
        return False, {"error": f"{PROVIDER_LABELS[provider]} is not connected."}
    if provider == "clickup":
        return fetch_clickup_ticket(stored["token"], ticket_id)
    return fetch_jira_ticket(stored.get("site", ""), stored.get("email", ""),
                             stored["token"], ticket_id)



# ── exploration: a link alone is enough ─────────────────────────────────────

def same_site(a: str, b: str) -> bool:
    try:
        pa, pb = urllib.parse.urlparse(a), urllib.parse.urlparse(b)
    except ValueError:
        return False
    return pa.netloc == pb.netloc


# A signed-in crawl goes deeper than the public one: the portal's own sections are
# only reachable with a session, and they are what the run is for.
SIGNED_IN_MAX_PAGES = 20


def render_crawl(url: str, device: str = "desktop", max_pages: int = 6) -> dict | None:
    """Crawl through a real browser, so a JavaScript app is not read as empty."""
    node = shutil.which("node")
    script = WORKSPACE_DIR / "render.js"
    if not node or not script.exists():
        return None
    env = os.environ.copy()
    if chrome_path():
        env["PW_CHANNEL"] = "chrome"
    env["QA_DEVICE"] = device
    state_file = WORKSPACE_DIR / ".auth" / "state.json"
    if state_file.exists():
        env["QA_STORAGE_STATE"] = str(state_file)
    try:
        proc = subprocess.run([node, str(script), url, str(max_pages)],
                              cwd=str(WORKSPACE_DIR), env=env, capture_output=True,
                              text=True, timeout=240)
        line = (proc.stdout or "").strip().splitlines()
        data = json.loads(line[-1]) if line else {}
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError, IndexError):
        return None
    if not data.get("ok") or not data.get("pages"):
        return None
    pages, flows = [], []
    for page in data["pages"]:
        pages.append({
            "url": page.get("url"),
            "status": page.get("status"),
            "ok": bool(page.get("ok")),
            "title": page.get("title") or "",
            "headings": [h.get("text") for h in (page.get("headings") or [])][:5],
            "forms": len(page.get("forms") or []),
            "links": len(page.get("links") or []),
            "error": page.get("error") or "",
        })
        for form in page.get("forms") or []:
            flows.append({"page": page.get("url"), "kind": form.get("kind") or "form",
                          "fields": form.get("fields") or []})
    return {"start": url, "fetched_at": now_iso(), "rendered": True,
            "pages": pages, "flows": flows}


def crawl_site(url: str, user_agent: str = "", max_pages: int = 6,
               device: str = "desktop") -> dict:
    """Follow the links a visitor could follow, and keep what each page shows."""
    rendered = render_crawl(url, device=device, max_pages=max_pages)
    if rendered:
        return rendered
    first = fetch_site(url, user_agent=user_agent)
    pages = [first]
    seen = {first.get("final_url") or url}
    queue = [urllib.parse.urljoin(first.get("final_url") or url, link["href"])
             for link in (first.get("links") or []) if link.get("href")]
    while queue and len(pages) < max_pages:
        candidate = queue.pop(0)
        if candidate in seen or not same_site(url, candidate):
            continue
        if re.search(r"(log-?out|sign-?out|delete|unsubscribe|mailto:|tel:)", candidate, re.I):
            continue
        seen.add(candidate)
        page = fetch_site(candidate, user_agent=user_agent)
        page["url"] = page.get("final_url") or candidate
        pages.append(page)
    flows = []
    for page in pages:
        for form in page.get("forms") or []:
            flows.append({"page": page.get("final_url") or page.get("url") or url,
                          "kind": form.get("kind") or form.get("purpose") or "form",
                          "fields": form.get("fields") or []})
    return {
        "start": url,
        "fetched_at": now_iso(),
        "pages": [{
            "url": p.get("final_url") or p.get("url"),
            "status": p.get("status_code"),
            "ok": p.get("ok"),
            "title": p.get("title"),
            "headings": [h["text"] for h in (p.get("headings") or [])][:5],
            "forms": len(p.get("forms") or []),
            "links": len(p.get("links") or []),
            "error": p.get("error") or "",
        } for p in pages],
        "flows": flows,
    }


FIELD_WORDS = {
    "phone": "a phone number", "tel": "a phone number", "mobile": "a phone number",
    "email": "an email address", "password": "a password", "passcode": "a passcode",
    "code": "a one-time code", "otp": "a one-time code", "token": "a code",
    "country": "a country", "name": "a name", "fullname": "a name",
    "username": "a username", "search": "a search box", "q": "a search box",
    "address": "an address", "card": "a card number", "amount": "an amount",
    "date": "a date", "message": "a message",
}


def describe_fields(fields: list) -> tuple[list[str], int]:
    """What the form asks for, in words. Fields the harness cannot name are counted."""
    known: list[str] = []
    unnamed = 0
    for field in fields:
        if isinstance(field, dict):
            raw = str(field.get("name") or field.get("type") or "")
        else:
            raw = str(field)
        name = raw.split(":")[-1].strip().lower()
        word = FIELD_WORDS.get(name)
        if word:
            if word not in known:
                known.append(word)
        elif (not name or name in ("type", "input", "text")
              or name.startswith("$action_id") or re.fullmatch(r"[\w-]{16,}", name)):
            unnamed += 1
    return known, unnamed



def expand_stories(stories: list[dict], crawl: dict) -> tuple[list[dict], dict]:
    """More than one test per page, from rules alone, and a count you can explain.

    Each addition is a rule anyone can check against the crawl: a page that renders,
    a form that must refuse an empty submit, a control nobody can name, the links a
    page offers. Nothing here is invented to raise the number.
    """
    pages = crawl.get("pages") or []
    forms_by_page: dict[str, list[dict]] = {}
    for flow in crawl.get("flows") or []:
        forms_by_page.setdefault(str(flow.get("page") or ""), []).append(flow)

    def taken(title: str) -> bool:
        return any(story["title"] == title for story in stories)

    added = 0
    for page in pages:
        if len(stories) >= 40:
            break
        url = str(page.get("url") or "")
        if not page.get("ok") or not url:
            continue
        label = _page_label(url)
        # render.js reports headings as objects; the urllib fallback reports strings.
        headings = [h.get("text") if isinstance(h, dict) else str(h)
                    for h in (page.get("headings") or [])]
        headings = [h for h in headings if h]
        if headings and not taken(f"{label} shows its heading"):
            stories.append({
                "id": "", "priority": "P2",
                "title": f"{label} shows its heading",
                "evidence": f"rendered heading “{headings[0]}” on {url}",
                "story": (f"As a visitor I want the page at {label} to show its heading "
                          f"“{headings[0]}”, so that I know I am where the link said I would be."),
                "criteria": [
                    f"A heading with the text “{headings[0]}” is visible",
                    "The page has a title",
                ],
            })
            added += 1
        if page.get("links") and not taken(f"{label} links somewhere that answers"):
            stories.append({
                "id": "", "priority": "P3",
                "title": f"{label} links somewhere that answers",
                "evidence": f"{page.get('links')} link(s) on {url}",
                "story": (f"As a visitor I want the links on {label} to lead to pages that "
                          "answer, so that I can move around the site."),
                "criteria": ["Following a link from this page reaches a page that answers",
                             "The page it reaches is not an error page"],
            })
            added += 1
        for flow in forms_by_page.get(url, []):
            fields = flow.get("fields") or []
            asked, unnamed = describe_fields(fields)
            if not taken(f"The form at {label} refuses an empty submit"):
                stories.append({
                    "id": "", "priority": "P1",
                    "title": f"The form at {label} refuses an empty submit",
                    "evidence": f"form on {url} with {len(fields)} field(s)",
                    "story": (f"As a visitor I want the form at {label} to tell me what is "
                              "missing instead of failing silently, so that I know what to do."),
                    "criteria": ["Submitting the empty form does not navigate away",
                                 "The page stays usable and shows something, not a blank screen"],
                })
                added += 1
            if unnamed and not taken(f"{label} has {unnamed} control(s) with no readable name"):
                stories.append({
                    "id": "", "priority": "P3",
                    "title": f"{label} has {unnamed} control(s) with no readable name",
                    "evidence": f"{unnamed} of {len(fields)} controls on {url} carry no name",
                    "story": ("As a screen reader user I want every control to have a name, "
                              "so that I can tell what each one is for."),
                    "criteria": ["Each control on the form has a label or an accessible name",
                                 "The harness can name every control it fills"],
                })
                added += 1

    for number, story in enumerate(stories, start=1):
        story["id"] = f"EX-{number}"

    coverage = {
        "pages_found": len(pages),
        "pages_ok": sum(1 for page in pages if page.get("ok")),
        "forms_found": len(crawl.get("flows") or []),
        "stories": len(stories),
        "added_by_rules": added,
        "crawl_depth": len(pages),
    }
    limits = []
    if coverage["pages_found"] < 3:
        limits.append("the crawl found fewer than three pages to work from")
    if crawl.get("signed_in") is False:
        limits.append("nothing behind a sign-in was reached")
    unnamed_total = sum(describe_fields(flow.get("fields") or [])[1]
                        for flow in crawl.get("flows") or [])
    if unnamed_total:
        limits.append(f"{unnamed_total} control(s) carry no name the harness can read, so "
                      "nothing is asserted about them")
    limits.append("the story names no expected text and no state after a submit, so no test "
                  "checks wording")
    coverage["limited_by"] = limits
    return stories, coverage


def _page_label(url: str) -> str:
    """The part of a URL a person would name it by: path plus query."""
    parsed = urllib.parse.urlparse(url)
    label = parsed.path or "/"
    if parsed.query:
        label += "?" + parsed.query
    return label


def merge_crawls(before: dict, after: dict) -> dict:
    """What the site showed before and after signing in, as one crawl."""
    pages: list[dict] = []
    seen: set[str] = set()
    for source in (before, after):
        for page in source.get("pages") or []:
            url = str(page.get("url") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            pages.append(page)
    flows: list[dict] = []
    flow_keys: set[str] = set()
    for source in (before, after):
        for flow in source.get("flows") or []:
            key = f"{flow.get('page')}::{flow.get('kind')}::{len(flow.get('fields') or [])}"
            if key in flow_keys:
                continue
            flow_keys.add(key)
            flows.append(flow)
    return {
        "start": (before or after).get("start"),
        "fetched_at": now_iso(),
        "rendered": True,
        "pages": pages,
        "flows": flows,
        "signed_in": True,
    }


def derive_stories(crawl: dict) -> list[dict]:
    """Turn what the crawl saw into stories with criteria and a priority.

    Rules, not guesses: every story names the page and the evidence it came from.
    """
    stories: list[dict] = []
    home = (crawl.get("pages") or [{}])[0]
    if home.get("ok"):
        stories.append({
            "id": "EX-1", "priority": "P0",
            "title": "The home page loads and renders",
            "evidence": f"HTTP {home.get('status')} from {home.get('url')}",
            "story": (f"As a visitor I want to open {home.get('url')} and see the page, "
                      "so that I can start using the site."),
            "criteria": [
                "The page answers with a success status",
                "A title is present and the main heading is visible",
                "The page has no console error that stops it rendering",
            ],
        })
    index = len(stories)
    for flow in crawl.get("flows") or []:
        index += 1
        fields = flow.get("fields") or []

        def field_name(field):
            if isinstance(field, dict):
                return str(field.get("name") or field.get("type") or "field")
            return str(field)

        names = ", ".join(field_name(field) for field in fields[:6]) or "no named fields"
        kind = str(flow.get("kind") or "form")
        asked, unnamed = describe_fields(fields)
        page = flow.get("page")
        haystack = f"{kind} {names} {page}"
        priority = "P1" if re.search(
            r"(login|signin|sign-in|log-in|checkout|payment|search|signup|register|"
            r"password|email|cart|order|phone|code)", haystack, re.I) else "P2"
        if asked:
            asks = " and ".join(asked[:3])
            story_line = (f"As a visitor I want to use the form at {page}, which asks for "
                          f"{asks}, so that I can complete that step.")
            title = f"The form at {page} takes {asks}"
        else:
            story_line = (f"As a visitor I want to use the form at {page}, so that I can "
                          "complete that step. The page shows a form, but the harness could "
                          "not tell from the page what it asks for.")
            title = f"The form at {page} works"
        criteria = [f"The form shows the controls the page has: {names}"]
        if asked:
            criteria.append(f"The form accepts {asks} and moves the visitor forward")
        else:
            criteria.append("A human names what this form asks for before the test can "
                            "be trusted")
        if unnamed:
            criteria.append(f"{unnamed} control(s) on this form carry no name the harness "
                            "could read, so no assertion is made about them")
        criteria.append("Submitting with the fields empty shows a validation message, "
                        "not a crash")
        stories.append({
            "id": f"EX-{index}", "priority": priority,
            "title": title,
            "evidence": f"form on {page} with fields: {names}",
            "story": story_line,
            "criteria": criteria,
        })
        if len(stories) >= 6:
            break
    for page in (crawl.get("pages") or [])[1:]:
        if len(stories) >= 6:
            break
        if not page.get("ok") or not page.get("headings"):
            continue
        index += 1
        stories.append({
            "id": f"EX-{index}", "priority": "P3",
            "title": (f"{page.get('title') or 'the page'} at "
                      f"{_page_label(page.get('url') or '')} is reachable and readable"),
            "evidence": f"linked from the start page, HTTP {page.get('status')}",
            "story": (f"As a visitor I want to reach {page.get('url')} from the site's own "
                      "links, so that I can use that part of the product."),
            "criteria": [
                "The page is reachable by following a link on the start page",
                "It renders its heading and body content",
                "It does not answer with an error status",
            ],
        })
    return stories


# ── story + project files ────────────────────────────────────────────────────

def build_story(run: dict) -> str:
    """Write the harness story file the way the harness expects to read it."""
    data = run["input"]
    story_id = run["story_id"]
    lines = [f"# {story_id}", "", "## User Story", ""]

    if run["kind"] == "url":
        url = data["url"]
        snap = run.get("intake") or {}
        derived = run.get("stories") or []
        if derived:
            lines.append(
                "The harness explored this site from the link alone and derived the "
                "stories below from what the pages actually show.")
            lines += ["", "## Acceptance Criteria", ""]
            for story in derived:
                lines += [
                    f"### {story['id']} · {story['priority']} — {story['title']}",
                    "",
                    story["story"],
                    "",
                    f"Evidence: {story['evidence']}",
                    "",
                ]
                lines += [f"- {item}" for item in story["criteria"]]
                lines.append("")
        else:
            lines.append(
                f"As a visitor, I want to open {url} and use what the site offers, "
                "so that I can get what I came for."
            )
        lines += [] if derived else ["", "## Acceptance Criteria", ""]
        lines += [] if derived else [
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
        ]
        lines += ["## Notes",
            "",
            f"- Site intake by the harness UI at {snap.get('fetched_at', now_iso())}.",
            f"- HTTP {snap.get('status_code')} from {snap.get('final_url') or url} "
            f"in {snap.get('elapsed_ms', 0)} ms.",
            f"- Page title: {snap.get('title') or '(none)'}",
        ]
        if run.get("crawl"):
            explored = run["crawl"].get("pages") or []
            lines.append(f"- Explored {len(explored)} pages from the link alone: "
                         + ", ".join(page.get("url") or "" for page in explored[:6]))
            lines.append(f"- Derived {len(run.get('stories') or [])} stories, "
                         "each with a priority and the evidence it came from.")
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
        wall = run.get("auth_wall")
        if wall:
            lines.append(f"- Sign-in page: {wall.get('login_page')} (asks for "
                         f"{wall.get('asks_for')})")
        for missed in run.get("unreachable") or []:
            lines.append(f"- Not reached: {missed.get('page')} — {missed.get('why')}")
        if data.get("device") and data["device"] != "desktop":
            label = DEVICES.get(data["device"], {}).get("label", data["device"])
            lines.append(f"- Target device: {label} (mobile web).")
            hints = snap.get("mobile_hints") or []
            lines.append("- Mobile layout: " + (", ".join(hints) if hints else
                         "no responsive or mobile signals found in the served HTML"))
    else:
        lines.append(data.get("story", "").strip() or "(no user story given)")
        acceptance = (data.get("acceptance") or "").strip()
        if acceptance:
            lines += ["", "## Acceptance Criteria", "", acceptance]
        lines += ["", "## Notes", ""]
        ticket = data.get("ticket")
        if ticket:
            label = PROVIDER_LABELS.get(ticket.get("provider", ""), ticket.get("provider", ""))
            where = f" ({ticket['url']})" if ticket.get("url") else ""
            lines.append(f"- Fetched from {label} ticket {ticket.get('id')}{where} "
                         f"at {now_iso()}.")
            if ticket.get("status"):
                lines.append(f"- Ticket status: {ticket['status']}")
            if ticket.get("list"):
                lines.append(f"- Ticket location: {ticket['list']}")
        lines.append(f"- Submitted through the harness UI at {now_iso()}.")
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
    device = data.get("device") or "desktop"
    if device != "desktop":
        lines += [
            "device:",
            f"  name: {json.dumps(device)}",
            f"  viewport: {json.dumps(DEVICES.get(device, {}).get('viewport', ''))}",
            "  mobile_web: true",
            "",
        ]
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
            "integrations": integrations_view(),
            "project_ref": ({key: value for key, value in
                             (project_by_id(data.get("project_id") or "") or {}).items()
                             if key != "secret"}
                            if data.get("project_id") else None),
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
        # The crawl is an artifact of the run, not only a UI detail: every stage
        # agent reads it so the pipeline can talk about the site's own pages.
        crawl = self.state.get("crawl") or {}
        if crawl:
            state_dir = STORY_ROOT / self.state["story_id"]
            state_dir.mkdir(parents=True, exist_ok=True)
            write_json(state_dir / "crawl.json", {
                **crawl,
                "signed_in": bool(self.state.get("login", {}).get("ok")),
                "run_id": self.id,
            })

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
                    preset = DEVICES.get(self.state["input"].get("device") or "desktop",
                                         DEVICES["desktop"])
                    snapshot = fetch_site(self.state["input"]["url"],
                                          user_agent=preset["user_agent"])
                    self.state["intake"] = snapshot
                    if snapshot["ok"]:
                        self.log(f"Site intake: HTTP {snapshot['status_code']} · "
                                 f"title “{snapshot['title'] or '(none)'}” · "
                                 f"{len(snapshot['headings'])} headings · "
                                 f"{len(snapshot['links'])} links")
                        self.set_status("exploring")
                        self.log("Exploring: following the site's own links")
                        crawl = crawl_site(self.state["input"]["url"],
                                           preset["user_agent"],
                                           device=self.state["input"].get("device") or "desktop")
                        self.state["crawl"] = crawl
                        self.state["stories"], self.state["coverage"] = expand_stories(
                            derive_stories(crawl), crawl)
                        self.state["needs_login"] = any(
                            "password" in str(field).lower()
                            for flow in crawl.get("flows", [])
                            for field in (flow.get("fields") or []))
                        project = project_by_id(
                            (self.state.get("input") or {}).get("project_id") or "")
                        if project and self.state["needs_login"]:
                            store = load_projects()
                            for item in store["projects"]:
                                if item.get("id") == project["id"]:
                                    item["needs_login"] = True
                            save_projects(store)
                        self.log(f"Explored {len(crawl['pages'])} pages · "
                                 f"derived {len(self.state['stories'])} stories with priorities")
                        wall = auth_wall(crawl)
                        self.state["auth_wall"] = wall
                        project = project_by_id(
                            (self.state.get("input") or {}).get("project_id") or "")
                        has_secret = bool(project and project.get("secret"))
                        if wall and not has_secret:
                            self.state["credential_request"] = {
                                "site": site_origin(self.state["input"]["url"]),
                                "login_page": wall["login_page"],
                                "asks_for": wall["asks_for"],
                                "fields": wall["fields"],
                                "form_fields": wall.get("form_fields") or [],
                                "why": ("The site has a sign-in page and this run has no "
                                        "credentials for it. Without them the pages behind "
                                        "it cannot be reached or tested."),
                            }
                            self.log("Paused: the site asks for a sign-in at "
                                     + str(wall["login_page"]))
                            self.save()
                            self.set_status("awaiting_credentials")
                            return
                        self.save()
                    else:
                        self.log("Site intake failed: " + snapshot["error"])
                        self.set_status("awaiting_confirmation")
                        return
                self._proceed_locked()
            except Exception as exc:  # keep the UI usable whatever happens
                self.log(f"Run failed: {exc}")
                self.set_status("failed", str(exc))

    def resume_after_restart(self) -> None:
        """Carry on from the last completed stage instead of starting over."""
        self.cancelled = False
        self.state["status"] = "running"
        self.state["error"] = ""
        self.log("Resuming after an interruption.")
        self.save()
        threading.Thread(target=self._resume_worker, daemon=True).start()

    def _clear_stale_stage(self) -> None:
        """A stage the dead process was in the middle of is pending again, not running."""
        path = STORY_ROOT / self.state["story_id"] / "stage-status.json"
        data = read_json(path)
        if not data:
            return
        changed = []
        for name, info in (data.get("stages") or {}).items():
            if str(info.get("status")) in ("in_progress", "running"):
                info["status"] = "pending"
                info["started_at"] = None
                changed.append(name)
        if changed:
            write_json(path, data)
            self.log("Reset a stage that was mid-run when the process died: "
                     + ", ".join(changed))

    def _resume_worker(self) -> None:
        self._clear_stale_stage()
        with RUN_QUEUE:
            try:
                self._proceed_locked()
            except Exception as exc:
                self.log(f"Run failed: {exc}")
                self.set_status("failed", str(exc))

    def crawl_signed_in(self) -> None:
        """Walk the application as the signed-in user, and derive the stories from it.

        A public crawl sees the marketing pages. Everything worth testing is behind
        the sign-in, so after a successful login the run crawls again with the saved
        session and merges what it found into the same crawl.
        """
        if self.state.get("kind") != "url":
            return
        start = (self.state.get("input") or {}).get("url") or ""
        if not start:
            return
        preset = DEVICES.get(self.state["input"].get("device") or "desktop", DEVICES["desktop"])
        self.log("Exploring as the signed-in user")
        try:
            signed_in = crawl_site(start, preset["user_agent"],
                                   device=self.state["input"].get("device") or "desktop",
                                   max_pages=SIGNED_IN_MAX_PAGES)
        except Exception as exc:  # a failed second crawl must not lose the first
            self.log(f"Signed-in crawl failed: {exc}")
            return
        if not signed_in or not signed_in.get("pages"):
            self.log("Signed-in crawl found no pages; keeping the public crawl")
            return
        before = self.state.get("crawl") or {}
        merged = merge_crawls(before, signed_in) if before else signed_in
        merged["signed_in"] = True
        self.state["crawl"] = merged
        self.state["stories"], self.state["coverage"] = expand_stories(
            derive_stories(merged), merged)
        self.log(f"Signed-in crawl reached {len(signed_in.get('pages') or [])} page(s); "
                 f"{len(merged.get('pages') or [])} in total, "
                 f"{len(self.state['stories'])} stories derived")
        self.save()

    def resume_without_credentials(self) -> None:
        """Carry on without signing in, and say what that leaves untested."""
        wall = self.state.get("auth_wall") or {}
        self.state["unreachable"] = [{
            "page": wall.get("login_page") or self.state["input"].get("url"),
            "why": ("the site asks for " + str(wall.get("asks_for") or "a sign-in")
                    + " and this run was not given credentials"),
        }]
        self.state["credential_request"] = None
        self.log("Continuing without signing in; the report will name what stayed out of reach.")
        self.save()
        self.resume()

    def provide_credentials(self, username: str, password: str, code: str = "",
                            screen_code: bool = False,
                            fields: dict | None = None) -> dict:
        """Store the sign-in details, use them once, then continue the run."""
        site = site_origin(self.state["input"].get("url") or "")
        wall = self.state.get("auth_wall") or {}
        project = save_run_credentials(site, wall.get("login_page") or site,
                                       username, password or ("screen-code" if screen_code else ""),
                                       (self.state.get("input") or {}).get("project_id") or "")
        self.state.setdefault("input", {})["project_id"] = project["id"]
        self.state["project_ref"] = {key: value for key, value in project.items()
                                     if key != "secret"}
        self.log("Signing in with the details just entered")
        login = attempt_login(project, code=code, screen_code=screen_code, fields=fields)
        self.state["login"] = login
        self.save()
        if not login.get("ok"):
            self.log("Sign-in did not take: " + str(login.get("reason") or "no reason given"))
            return {"ok": False, "reason": login.get("reason") or "the sign-in did not take",
                    "needs_code": bool(login.get("needs_code"))}
        self.log("Signed in. Exploring again, now with the session")
        preset = DEVICES.get(self.state["input"].get("device") or "desktop", DEVICES["desktop"])
        # Start where the sign-in landed: that is the first page behind the login.
        start = login.get("url") or self.state["input"]["url"]
        crawl = crawl_site(start, preset["user_agent"],
                           device=self.state["input"].get("device") or "desktop")
        if crawl:
            merged = merge_crawls(self.state.get("crawl") or {}, crawl)
            self.log(f"Signed-in crawl reached {len(crawl.get('pages') or [])} pages; "
                     f"{len(merged.get('pages') or [])} in total")
            self.state["crawl"] = merged
            self.state["stories"], self.state["coverage"] = expand_stories(
                derive_stories(merged), merged)
        self.state["credential_request"] = None
        self.save()
        threading.Thread(target=self.resume, daemon=True).start()
        return {"ok": True, "reason": login.get("reason", "signed in")}

    def resume(self) -> None:
        """Continue a run whose site intake needed a human decision."""
        self.cancelled = False        # a run loaded from disk starts out cancelled
        self.log("Continuing.")
        with RUN_QUEUE:
            try:
                self._proceed_locked()
            except Exception as exc:
                self.log(f"Run failed: {exc}")
                self.set_status("failed", str(exc))

    def _proceed_locked(self) -> None:
        """Write the project/story files and walk the stages. Caller holds RUN_QUEUE."""
        if self.state["status"] in ("awaiting_confirmation", "awaiting_credentials"):
            self.state["error"] = ""
        self.state["credential_request"] = None
        project = project_by_id((self.state.get("input") or {}).get("project_id") or "")
        if project and project.get("secret"):
            self.log("Signing in with the project's saved credentials")
            login = attempt_login(project)
            self.state["login"] = login
            self.log("Sign-in: " + ("worked - " if login.get("ok") else "failed - ")
                     + str(login.get("reason", "")))
            self.save()
            if login.get("ok"):
                self.crawl_signed_in()
        self.write_inputs()
        self.set_status("running")
        self.log(f"Story {self.state['story_id']} · mode {self.state['mode']}")
        stages = workflow_stages()
        # Each pass runs one deterministic stage and, in AI mode, the AI stage that
        # follows it: the loop must be long enough for both or the AI test design is
        # silently never reached.
        for _ in range(len(stages) * 2 + 6):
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
                message = reason[0] if reason else f"exit code {code}"
                self.sync_stages()
                failed = [s for s in self.state.get("stages", []) if s.get("status") == "failed"]
                if failed and failed[-1].get("name") == "execution":
                    # Tests that fail are a result, not a crash: keep going so the
                    # failure analysis, review and report can say what happened.
                    self.log("Execution reported failing tests; carrying on to the analysis.")
                    continue
                self.log("qa-run stopped: " + message)
                self.set_status("stopped", message)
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
            project = project_by_id((self.state.get("input") or {}).get("project_id") or "")
            env = harness_env(settings, project)
            evidence = STORY_ROOT / self.state["story_id"] / "evidence"
            evidence.mkdir(parents=True, exist_ok=True)
            env["QA_EVIDENCE_DIR"] = str(evidence)
            proc = subprocess.run(
                cmd, cwd=str(ROOT), env=env,
                capture_output=True, text=True, timeout=900,
            )
            # The spec writes a picture for every test it runs; keep the passing ones
            # with the run's evidence so a report can show what was actually seen.
            pass_shots = WORKSPACE_DIR / "screenshots"
            if pass_shots.is_dir():
                for shot in pass_shots.glob("*-pass.png"):
                    target = evidence / shot.name
                    try:
                        shutil.copyfile(shot, target)
                    except OSError:
                        pass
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

    def refresh_coverage(self) -> None:
        """Keep the count explained, including when the model wrote the scenarios."""
        coverage = self.state.get("coverage") or {}
        design = STORY_ROOT / self.state["story_id"] / "test-design" / "output.md"
        try:
            text = design.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        # Count design rows only: the traceability table repeats each id without a
        # priority, and counting both double-counts every scenario.
        rows = []
        for line in text.splitlines():
            if not line.startswith("| TC-"):
                continue
            cells = [cell.strip() for cell in line.split("|")]
            if len(cells) > 3 and re.fullmatch(r"P[0-3]", cells[2] or ""):
                rows.append(line)
        if not rows:
            return
        coverage["scenarios"] = len(rows)
        model_written = "written by the model" in text
        coverage["scenario_source"] = "model" if model_written else "rules"
        if model_written:
            coverage["model_scenarios"] = len(rows)
            coverage["rule_scenarios"] = coverage.get("added_by_rules", 0)
        self.state["coverage"] = coverage
        self.save()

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
        self.refresh_coverage()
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


def evidence_items(run_id: str, story_id: str) -> list[dict]:
    """The pictures a run left behind, with the test each one belongs to."""
    folder = STORY_ROOT / story_id / "evidence"
    items: list[dict] = []
    if not folder.is_dir():
        return items
    for file in sorted(folder.glob("*.png")):
        match = re.match(r"(TC-[\w-]+?)-", file.name)
        test_id = match.group(1) if match else ""
        label = file.stem
        if test_id:
            label = label[len(test_id):].strip("-")
        label = label.replace("-fail", "").replace("-", " ").strip() or "screenshot"
        items.append({
            "test_id": test_id,
            "label": label,
            "file": file.name,
            "bytes": file.stat().st_size,
            "url": f"/api/runs/{run_id}/evidence/{urllib.parse.quote(file.name)}",
        })
    return items


def reset_preview() -> dict:
    """Exactly what a clean slate would delete, and nothing else."""
    runs = sorted(p.name for p in RUNS_DIR.iterdir() if p.is_dir()) if RUNS_DIR.is_dir() else []
    stories = (sorted(p.name for p in STORY_ROOT.iterdir() if p.is_dir())
               if STORY_ROOT.is_dir() else [])
    generated = (sorted(p.name for p in PROJECTS_DIR.iterdir()
                        if p.is_dir() and p.name.startswith("ui-"))
                 if PROJECTS_DIR.is_dir() else [])
    saved = [item.get("id") for item in load_projects().get("projects", [])
             if item.get("id")]
    return {
        "runs": runs,
        "stories": stories,
        "generated_projects": generated,
        "saved_projects": saved,
        "settings_kept": True,
        "integrations_kept": True,
        "counts": {"runs": len(runs), "stories": len(stories),
                   "generated_projects": len(generated),
                   "saved_projects": len(saved)},
    }


def reset_run_state(include_saved_projects: bool = False) -> dict:
    """Delete this app's own run state. Settings, keys and tokens are never touched."""
    preview = reset_preview()
    deleted = {"runs": [], "stories": [], "projects": [], "saved_projects": []}
    with RUNS_LOCK:
        for run in list(RUNS.values()):
            run.cancelled = True
        RUNS.clear()
    for name in preview["runs"]:
        target = RUNS_DIR / name
        shutil.rmtree(target, ignore_errors=True)
        deleted["runs"].append(name)
    for name in preview["stories"]:
        target = STORY_ROOT / name
        shutil.rmtree(target, ignore_errors=True)
        deleted["stories"].append(name)
    for name in preview["generated_projects"]:
        target = PROJECTS_DIR / name
        shutil.rmtree(target, ignore_errors=True)
        deleted["projects"].append(name)
    if include_saved_projects:
        data = load_projects()
        keep = [item for item in data.get("projects", [])
                if item.get("id") not in preview["saved_projects"]]
        data["projects"] = keep
        data["active"] = ""
        save_projects(data)
        deleted["saved_projects"] = preview["saved_projects"]
    return deleted


def mark_interrupted_runs() -> None:
    """A run whose process died is not still running: say so, and keep it resumable."""
    if not RUNS_DIR.is_dir():
        return
    for folder in RUNS_DIR.iterdir():
        data = read_json(folder / "run.json")
        if not data or data.get("status") not in ("queued", "intake", "exploring", "running"):
            continue
        data["status"] = "interrupted"
        data["error"] = data.get("error") or ""
        data.setdefault("log", []).append(
            f"{datetime.now().strftime('%H:%M:%S')}  Interrupted: the process that was "
            "running this stopped. Resume to carry on from the last completed stage.")
        del data["log"][:-400]
        write_json(folder / "run.json", data)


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
            elif path == "/api/devices":
                self.send_json({"devices": [{"id": k, "label": v["label"]}
                                            for k, v in DEVICES.items()],
                                "native": adb_status()})
            elif path == "/api/projects":
                self.send_json(projects_view())
            elif path == "/api/integrations":
                self.send_json(integrations_view())
            elif path == "/api/ticket":
                self.handle_ticket_get(parsed)
            elif path == "/api/reset/preview":
                self.send_json(reset_preview())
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
            elif path == "/api/reset":
                body = self.body_json()
                if not body.get("confirm"):
                    self.send_json({"error": "reset needs confirm: true"}, 400)
                    return
                self.send_json({"deleted": reset_run_state(
                    bool(body.get("include_saved_projects")))})
            elif path.startswith("/api/projects/"):
                self.handle_project_post(path)
            elif path.startswith("/api/integrations/"):
                self.handle_integration_post(path)
            elif path.startswith("/api/runs/") and path.endswith("/resume"):
                run = load_run(path.split("/")[3])
                if not run:
                    self.send_json({"error": "no such run"}, 404)
                    return
                if run.state["status"] not in ("interrupted", "stopped", "failed"):
                    self.send_json({"error": "this run is not interrupted"}, 409)
                    return
                run.resume_after_restart()
                self.send_json({"ok": True})
            elif path.startswith("/api/runs/") and path.endswith("/credentials"):
                run = load_run(path.split("/")[3])
                if not run:
                    self.send_json({"error": "no such run"}, 404)
                    return
                if run.state["status"] != "awaiting_credentials":
                    self.send_json({"error": "this run is not waiting for a sign-in"}, 409)
                    return
                body = self.body_json()
                username = (body.get("username") or "").strip()
                password = body.get("password") or ""
                code = (body.get("code") or "").strip()
                screen_code = bool(body.get("screen_code"))
                fields = body.get("fields") if isinstance(body.get("fields"), dict) else None
                if fields:
                    filled = {key: value for key, value in fields.items()
                              if str(value or "").strip()}
                    if not filled:
                        self.send_json({"error": "fill in at least one field"}, 400)
                        return
                    username = username or next(iter(filled.values()), "")
                    password = password or next((value for key, value in filled.items()
                                                 if "pass" in key.lower()), "")
                    code = code or next((value for key, value in filled.items()
                                         if "code" in key.lower() or "otp" in key.lower()), "")
                    screen_code = screen_code or not code
                if not username or (not password and not code and not screen_code):
                    self.send_json({"error": "a username is needed, plus a password, a "
                                             "one-time code, or the site showing the code "
                                             "on screen"}, 400)
                    return
                self.send_json(run.provide_credentials(username, password, code,
                                                       screen_code, fields))
            elif path.startswith("/api/runs/") and path.endswith("/continue"):
                run = load_run(path.split("/")[3])
                if run and run.state["status"] == "awaiting_credentials":
                    threading.Thread(target=run.resume_without_credentials,
                                     daemon=True).start()
                    self.send_json({"ok": True})
                    return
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
        elif what == "evidence" and len(parts) > 4:
            name = urllib.parse.unquote(parts[4])
            folder = STORY_ROOT / run.state["story_id"] / "evidence"
            target = (folder / name).resolve()
            if (not str(target).startswith(str(folder.resolve()))
                    or target.suffix.lower() != ".png" or not target.is_file()):
                self.send_json({"error": "no such picture"}, 404)
                return
            self.send_file(target, "image/png")
        elif what == "evidence":
            self.send_json({"items": evidence_items(run.state.get("run_id") or parts[2],
                                                     run.state["story_id"])})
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

    # -- projects ------------------------------------------------------------
    def handle_project_post(self, path: str) -> None:
        action = path.rsplit("/", 1)[-1]
        data = self.body_json()
        store = load_projects()

        if action == "create":
            name = (data.get("name") or "").strip()
            base_url = (data.get("base_url") or "").strip()
            if not name:
                self.send_json({"error": "Give the project a name."}, 400)
                return
            if base_url and not re.match(r"^https?://", base_url, re.I):
                self.send_json({"error": "The base URL needs http:// or https://."}, 400)
                return
            username = (data.get("username") or "").strip()
            secret = (data.get("secret") or "").strip()
            auth = data.get("auth") if data.get("auth") in ("password", "token") else "password"
            project_id = data.get("id") or ("proj-" + secrets.token_hex(4))
            existing = project_by_id(project_id) or {}
            entry = {
                "id": project_id,
                "name": name,
                "base_url": base_url,
                "auth": auth,
                "username_hint": ((username[:3] + "\u2026" + username[-2:])
                                  if len(username) > 5 else ("set" if username else "")),
                "created_at": existing.get("created_at") or now_iso(),
                "needs_login": bool(data.get("needs_login", existing.get("needs_login", False))),
            }
            sealed = existing.get("secret") or {}
            if secret:
                sealed = encrypt_secret(secret)
            if username:
                entry["username"] = username
            elif existing.get("username"):
                entry["username"] = existing["username"]
            entry["secret"] = sealed
            others = [item for item in store["projects"] if item.get("id") != project_id]
            store["projects"] = others + [entry]
            if not store.get("active"):
                store["active"] = project_id
            save_projects(store)
            self.send_json(projects_view())
            return

        if action == "delete":
            project_id = (data.get("id") or "").strip()
            store["projects"] = [item for item in store["projects"]
                                 if item.get("id") != project_id]
            if store.get("active") == project_id:
                store["active"] = store["projects"][0]["id"] if store["projects"] else ""
            save_projects(store)
            self.send_json(projects_view())
            return

        if action == "active":
            project_id = (data.get("id") or "").strip()
            if project_id and not project_by_id(project_id):
                self.send_json({"error": "No such project."}, 404)
                return
            store["active"] = project_id
            save_projects(store)
            self.send_json(projects_view())
            return

        self.send_json({"error": "not found"}, 404)

    # -- integrations --------------------------------------------------------
    def handle_ticket_get(self, parsed) -> None:
        query = urllib.parse.parse_qs(parsed.query)
        provider = (query.get("provider") or [""])[0]
        ticket_id = (query.get("id") or [""])[0]
        ok, result = fetch_ticket(provider, ticket_id)
        if not ok:
            self.send_json(result, 400)
            return
        self.send_json({"ticket": result})

    def handle_integration_post(self, path: str) -> None:
        action = path.rsplit("/", 1)[-1]
        data = self.body_json()
        stored = load_integrations()

        if action in ("clickup", "jira"):
            if action == "clickup":
                token = (data.get("token") or "").strip()
                if not token:
                    self.send_json({"error": "Paste the ClickUp API token."}, 400)
                    return
                ok, message = validate_clickup(token)
                if not ok:
                    self.send_json({"error": message}, 400)
                    return
                stored["clickup"] = {"token": token, "account": message, "since": now_iso()}
            else:
                site = jira_site(data.get("site") or "")
                email = (data.get("email") or "").strip()
                token = (data.get("token") or "").strip()
                if not site or not email or not token:
                    self.send_json({"error": "Jira needs the site URL, the account email "
                                             "and an API token."}, 400)
                    return
                ok, message = validate_jira(site, email, token)
                if not ok:
                    self.send_json({"error": message}, 400)
                    return
                stored["jira"] = {"site": site, "email": email, "token": token,
                                  "account": message, "since": now_iso()}
            connected = [name for name in ("clickup", "jira") if (stored.get(name) or {}).get("token")]
            if stored.get("active") not in connected:
                stored["active"] = action
            save_integrations(stored)
            self.send_json(integrations_view())
            return

        if action == "revoke":
            provider = (data.get("provider") or "").strip().lower()
            if provider not in PROVIDER_LABELS:
                self.send_json({"error": "Pick ClickUp or Jira."}, 400)
                return
            stored.pop(provider, None)          # the token is gone from disk
            if stored.get("active") == provider:
                remaining = [name for name in ("clickup", "jira")
                             if (stored.get(name) or {}).get("token")]
                stored["active"] = remaining[0] if remaining else ""
            save_integrations(stored)
            JIRA_FIELD_CACHE.clear()
            self.send_json(integrations_view())
            return

        if action == "active":
            provider = (data.get("provider") or "").strip().lower()
            if provider and not (stored.get(provider) or {}).get("token"):
                self.send_json({"error": f"{PROVIDER_LABELS.get(provider, provider)} is not connected."}, 400)
                return
            stored["active"] = provider if provider in PROVIDER_LABELS else ""
            save_integrations(stored)
            self.send_json(integrations_view())
            return

        self.send_json({"error": "not found"}, 404)

    # -- writes --------------------------------------------------------------
    def create_run(self) -> None:
        data = self.body_json()
        kind = data.get("kind") if data.get("kind") in ("url", "story", "ticket") else "url"
        mode = "ai" if data.get("mode") == "ai" else "deterministic"
        project_id = (data.get("project_id") or "").strip()
        project = project_by_id(project_id) if project_id else None
        device = data.get("device") if data.get("device") in DEVICES else "desktop"
        platform = "android" if data.get("platform") == "android" else "web"
        if platform == "android":
            native = adb_status()
            if not native["ready"]:
                self.send_json({"error": native["reason"]}, 400)
                return
        url = (data.get("url") or "").strip()
        if project and project.get("base_url") and not url:
            # A project knows its own site: pick it and the base URL comes along.
            url = project["base_url"]
            if kind == "url":
                data["url"] = url
        story = (data.get("story") or "").strip()
        title = (data.get("title") or "").strip()
        acceptance = (data.get("acceptance") or "").strip()

        ticket = None
        if kind == "ticket":
            ok, fetched = fetch_ticket((data.get("provider") or "").strip().lower(),
                                       (data.get("ticket_id") or "").strip())
            if not ok:
                self.send_json({"error": fetched.get("error", "The ticket could not be fetched.")}, 400)
                return
            ticket = fetched
            story = fetched.get("description") or fetched.get("title") or ""
            acceptance = fetched.get("acceptance") or ""
            title = fetched.get("title") or title
            if not url:
                url = (data.get("url") or "").strip()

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
            if kind == "ticket" and ticket and len(story) < 20:
                story = (f"As a user of {ticket.get('list') or 'the product'}, I want "
                         f"{ticket.get('title')} to work, so that I can get what I came for.")

        run_id = f"run-{stamp()}-{secrets.token_hex(2)}"
        settings = load_settings()
        run = Run(run_id, kind, {
            "url": url if kind == "url" else (url or ""),
            "story": story,
            "title": title,
            "acceptance": acceptance,
            "ticket": ticket,
            "device": device,
            "platform": platform,
            "project_id": project_id,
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
        "device": settings.get("device", "desktop"),
        "devices": [{"id": key, "label": value["label"]} for key, value in DEVICES.items()],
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
        "integrations": integrations_view(),
        "device": settings.get("device", "desktop"),
        "native": adb_status(),
        "tls": tls_probe(),
        "execution_ready": bool(npx and playwright_pkg),
    }


def main() -> None:
    mark_interrupted_runs()

    parser = argparse.ArgumentParser(description="QA Harness UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    probe = tls_probe(force=True)
    if probe.get("ok") is False:
        print("WARNING: " + probe.get("fix", "TLS verification failed."), file=sys.stderr)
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
