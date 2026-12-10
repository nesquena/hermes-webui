"""#8450 re-gate round 4: the `webui.workspace_path_maps` key is documented.

The key is a deployment-facing configuration key: an operator in a
multi-container setup has to be able to find what it is and what it does.
A doc that drifts from the code is worse than no doc, so the test reads the
key out of the code and requires the documentation to describe that key.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WORKSPACE_PY = REPO / "api" / "workspace.py"
MAPS_DOC = REPO / "docs" / "workspace-path-maps.md"
README = REPO / "README.md"
GIT_DOC = REPO / "docs" / "workspace-git.md"


def _declared_map_key() -> str:
    """The dotted config path the code actually reads."""
    source = WORKSPACE_PY.read_text(encoding="utf-8")
    match = re.search(
        r"_WORKSPACE_PATH_MAPS_KEYS\s*=\s*\(\s*\"([^\"]+)\"\s*,\s*\"([^\"]+)\"\s*\)",
        source,
    )
    assert match, "the map key tuple moved -- update this test and the doc"
    return f"{match.group(1)}.{match.group(2)}"


def test_the_map_key_is_documented():
    key = _declared_map_key()
    assert MAPS_DOC.exists(), "docs/workspace-path-maps.md is missing"
    doc = MAPS_DOC.read_text(encoding="utf-8")
    assert key in doc, f"the doc must name the config key {key}"
    # Both halves of an entry, so the operator can write one.
    assert "agent:" in doc and "webui:" in doc


def test_the_doc_is_linked_from_the_readme():
    assert MAPS_DOC.exists()
    readme = README.read_text(encoding="utf-8")
    assert "docs/workspace-path-maps.md" in readme, (
        "the README docs index must point at the map documentation"
    )


def test_the_doc_is_linked_from_the_git_controls_doc():
    assert MAPS_DOC.exists()
    git_doc = GIT_DOC.read_text(encoding="utf-8")
    assert "workspace-path-maps.md" in git_doc, (
        "the workspace Git doc must point at the map documentation"
    )


def test_the_doc_describes_the_trust_rules_it_cannot_omit():
    """The map must not read as a way around the trust rules."""
    doc = MAPS_DOC.read_text(encoding="utf-8")
    lowered = doc.lower()
    for needle in ("trust", "saved workspace", "re-validate"):
        assert needle in lowered, f"the doc must mention {needle!r}"


def test_the_doc_states_mapped_root_confinement():
    """The maintainer ruling must be visible to operators reading the doc."""
    doc = MAPS_DOC.read_text(encoding="utf-8")
    lowered = doc.lower()
    assert "confinement boundary" in lowered
    assert "fails closed" in lowered
    assert "shared-home" in lowered


def test_the_doc_states_the_profile_authority_limits():
    """#8450 re-gate round 5: the documented trust-rule limits must name the
    isolated session-owner authority the repair implements.

    A doc that still reads as "the profile's own config only" without the
    override-isolation rule describes a boundary the code did not enforce
    before this round; the doc now has to state it precisely.
    """
    doc = MAPS_DOC.read_text(encoding="utf-8")
    lowered = doc.lower()
    # The override that used to leak across profiles is named, with the rule
    # that a named profile never consumes another profile's override.
    assert "hermes_config_path" in lowered, (
        "the doc must name the process-level configuration override"
    )
    assert "isolated authority" in lowered, (
        "the doc must state the isolated session-owner profile authority"
    )
    # The root profile's documented carve-out is part of the rule.
    assert "<root>/profiles" in doc, (
        "the doc must state the root profile's override carve-out"
    )


def test_the_doc_states_one_local_root_for_every_session_origin():
    """The external-session contract: listing, reading and mutation resolve
    one local root, and the agent-visible workspace is preserved."""
    doc = MAPS_DOC.read_text(encoding="utf-8")
    lowered = doc.lower()
    assert "owner" in lowered and "external" in lowered, (
        "the doc must describe the external session's owner-profile resolution"
    )
    assert "agent-visible" in lowered, (
        "the doc must state the agent-visible workspace is preserved"
    )


def test_every_entry_key_the_code_reads_is_documented():
    """The code reads ``agent`` and ``webui``; the doc has to name both.

    Locate the ACTUAL entry parser (``_workspace_path_map``) through the AST
    instead of slicing from ``_WORKSPACE_PATH_MAPS_KEYS`` to the next
    ``def ``: that slice stops at ``_profile_owned_config``, before the
    ``entry.get(...)`` loop, which made both conditional key assertions
    vacuous. Assert both keys are read in the parser body first, so the
    documentation checks below can never be skipped.
    """
    import ast

    source = WORKSPACE_PY.read_text(encoding="utf-8")

    def _parser_body() -> str:
        tree = ast.parse(source)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "_workspace_path_map":
                return ast.get_source_segment(source, node) or ""
        raise AssertionError(
            "_workspace_path_map not found -- update this test and the doc"
        )

    body = _parser_body()
    # Guard: the parser really is the consumer of the entry keys, so the doc
    # assertions below can never be skipped by a missing read site.
    assert 'entry.get("agent")' in body, "parser no longer reads agent key"
    assert 'entry.get("webui")' in body, "parser no longer reads webui key"
    doc = MAPS_DOC.read_text(encoding="utf-8")
    for key in ("agent", "webui"):
        assert f"{key}:" in doc, f"the entry key {key!r} is read but not documented"
