"""The sync chat and handoff paths resolve custom credentials under their profile."""

from __future__ import annotations

import ast
from pathlib import Path


_ROUTES = Path(__file__).resolve().parents[1] / "api" / "routes.py"


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _profile_bound_connection_calls() -> dict[str, int]:
    tree = ast.parse(_ROUTES.read_text(encoding="utf-8"))
    found: dict[str, int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.With):
            continue
        for item in node.items:
            context = item.context_expr
            if not isinstance(context, ast.Call):
                continue
            if _call_name(context.func) != "profile_env_for_thread_readonly":
                continue
            purpose = ""
            if len(context.args) > 1 and isinstance(context.args[1], ast.Constant):
                purpose = str(context.args[1].value)
            bundle_calls = sum(
                1
                for statement in node.body
                for child in ast.walk(statement)
                if isinstance(child, ast.Call)
                and _call_name(child.func) == "_resolve_agent_connection_bundle"
            )
            if bundle_calls:
                found[purpose] = found.get(purpose, 0) + bundle_calls
    return found


def test_chat_and_handoff_connection_resolution_are_profile_bound():
    """Both HTTP paths must bind the session profile before credential lookup."""
    assert _profile_bound_connection_calls() == {
        "chat custom provider connection": 1,
        "handoff summary custom provider connection": 1,
    }
