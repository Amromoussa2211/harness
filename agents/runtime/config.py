"""Which agent runs each stage, with which prompt, tools, context and model.

workflow-stages.json owns the stage list and its order. agents/manifest.yaml
says who runs each of those stages. This module is the only place that reads
both, so a stage cannot run without an agent definition behind it.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / "agents" / "manifest.yaml"
AGENT_CONFIG_PATH = ROOT / "config" / "agents.yaml"


def _read_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def manifest() -> dict:
    return _read_yaml(MANIFEST_PATH)


def agent_config() -> dict:
    return _read_yaml(AGENT_CONFIG_PATH)


def orchestrator_spec() -> dict:
    data = manifest().get("orchestrator") or {}
    return {
        "name": data.get("name") or "qa-orchestrator",
        "prompt": data.get("prompt") or "agents/orchestrator/AGENT.md",
        "model_role": data.get("model_role") or "strong",
        "max_attempts": int(data.get("max_attempts")
                            or agent_config().get("max_attempts") or 2),
    }


def stage_spec(stage: str) -> dict:
    stages = manifest().get("stages") or {}
    spec = stages.get(stage) or {}
    return {
        "stage": stage,
        "agent": spec.get("agent") or stage,
        "prompt": spec.get("prompt") or f"agents/stages/{stage}/AGENT.md",
        "tools": list(spec.get("tools") or []),
        "needs": list(spec.get("needs") or []),
        "model_role": spec.get("model_role") or "cheap",
        "max_attempts": int(spec.get("max_attempts")
                            or agent_config().get("max_attempts") or 2),
    }


def known_stages() -> list[str]:
    return list((manifest().get("stages") or {}).keys())


def prompt_for(stage: str) -> str:
    """The agent's own prompt, read from disk. Empty when the file is missing."""
    path = ROOT / stage_spec(stage)["prompt"]
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    return _strip_frontmatter(text)


def orchestrator_prompt() -> str:
    path = ROOT / orchestrator_spec()["prompt"]
    try:
        return _strip_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        return ""


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            return parts[2].strip()
    return text.strip()


def _stage_env(stage: str) -> str:
    return "AGENT_MODEL_" + stage.replace("-", "_").upper()


def model_for(stage: str) -> dict:
    """Resolve provider and model for one agent.

    Returns {"available": bool, "provider", "model", "role", "reason"}. It never
    invents a model id: when nothing resolves, the agent runs on its tools and
    the stage record says a model was not available and why.
    """
    cfg = agent_config()
    spec = stage_spec(stage)
    role = spec["model_role"]
    per_stage = (cfg.get("stages") or {}).get(stage) or {}
    models = cfg.get("models") or {}

    provider = (os.environ.get("AGENT_PROVIDER") or "").strip().lower()
    if provider in ("", "inherit"):
        provider = (cfg.get("provider") or "").strip().lower()
    if provider in ("", "inherit"):
        provider = (os.environ.get("AI_PROVIDER") or "").strip().lower()
    if provider in ("", "noop"):
        return {"available": False, "provider": "none", "model": "", "role": role,
                "reason": "no model provider is configured for this run"}

    model = (os.environ.get(_stage_env(stage))
             or per_stage.get("model")
             or models.get(role)
             or os.environ.get("AGENT_MODEL_" + role.upper())
             or "").strip()
    if model in ("", "inherit"):
        model = (os.environ.get("AI_MODEL") or "").strip()
    if not model:
        return {"available": False, "provider": provider, "model": "", "role": role,
                "reason": "no model id is set for this agent"}

    return {
        "available": True,
        "provider": provider,
        "model": model,
        "role": role,
        "temperature": float(per_stage.get("temperature", cfg.get("temperature", 0.2))),
        "max_tokens": int(per_stage.get("max_tokens", cfg.get("max_tokens", 900))),
        "timeout_s": float(cfg.get("timeout_s", 120)),
        "reason": "",
    }


def llm_for(stage: str):
    """A provider for this agent, or (None, info) when no model can answer."""
    info = model_for(stage)
    if not info["available"]:
        return None, info
    try:
        from ai.provider import create_provider
        provider = create_provider(info["provider"], model=info["model"],
                                   temperature=info["temperature"],
                                   timeout_s=info["timeout_s"])
    except Exception as exc:  # a broken provider must not stop the run
        info = dict(info, available=False, reason=f"provider error: {exc}")
        return None, info
    if getattr(provider, "name", "") in ("", "noop"):
        info = dict(info, available=False,
                    reason="the provider resolved to noop, so no model can answer")
        return None, info
    return provider, info


def complete(stage: str, system: str, user: str, max_tokens: int | None = None) -> tuple[str, str, str]:
    """One model call for one agent.

    Returns (text, model_id, error). A rate limit or a broken provider comes
    back as an error, never as invented content.
    """
    provider, info = llm_for(stage)
    if provider is None:
        return "", "", info.get("reason") or "no model available"
    try:
        result = provider.chat_completion(
            [{"role": "system", "content": system},
             {"role": "user", "content": user}],
            max_tokens=max_tokens or info["max_tokens"],
            temperature=info["temperature"],
        )
    except Exception as exc:
        return "", "", f"model call raised: {exc}"
    if result.get("error"):
        return "", "", _short_error(str(result["error"]))
    text = (result.get("content") or "").strip()
    model_id = result.get("raw_model") or result.get("model") or info["model"]
    if not text:
        return "", model_id, "the model returned nothing"
    return text, model_id, ""


def _short_error(message: str) -> str:
    """A model failure in one line: the status and the reason, not the whole chain."""
    text = " ".join(message.split())
    if "free-models-per-day" in text:
        return "HTTP 429: the free-model daily quota is used up for this key"
    if "HTTP 429" in text:
        return "HTTP 429: the provider is rate-limiting this key"
    match = re.search(r"HTTP (\d{3}):\s*([^\n]{0,120})", text)
    if match:
        return f"HTTP {match.group(1)}: {match.group(2).strip()[:120]}"
    return text[:160]
