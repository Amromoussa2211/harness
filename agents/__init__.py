"""Agents that run the QA harness.

agents/manifest.yaml names, for every stage in workflow-stages.json, the agent
that owns it: its prompt (agents/stages/<stage>/AGENT.md), the tools it may use,
the context it is given and the model role it runs on. agents/runtime/ is the
code that loads those files and runs them; agents/orchestrator/AGENT.md is the
reviewer that gates every stage's output.
"""
