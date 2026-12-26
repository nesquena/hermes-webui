"""#5747 eighth round (review 2026-11-30T08:02:34Z at ``b92c11684fa7``): two
supported-write gaps remain after the credited multiline/pipeline/escape repairs.

* R8a - ordinary stdout redirects still miss the target. ``printf updated> notes.md``
  and ``printf updated 1> notes.md`` write ``notes.md`` but record no mutation,
  and ``printf updated > docs/a\\ b.md`` writes ``docs/a b.md`` while recording
  ``docs/a``: the redirect matcher still requires a whitespace/separator before
  ``>`` and does not keep escaped operand whitespace.
* R8b - keyword forms of the supported Python ``open()`` operation still miss.
  ``open('report.md', mode='w').write('updated')`` and
  ``open(file='report.md', mode='w').write('updated')`` write the file but record
  no mutation; the parser only accepts positional quoted path/mode arguments.

Every case drives the REAL symbols extracted from ``static/workspace.js`` through
the shared block harness of the fourth round. The only seam is ``openFile``. The
controls keep the descriptor-duplication, read-only, containment, quoting,
effective-directory and ordinary positional contracts intact.
"""

import json

from tests.test_issue5747_regate4_quoted_and_successor import (
    PRELUDE,
    STATE,
    _run,
)


def _driver(body):
    return STATE + "\n" + PRELUDE + "\n" + body


def _paths_expr():
    return "[..._turnMutatedPreviewPaths.values()].map(e=>e.path).sort()"


def _tokens(cases, workdir="/w"):
    body = (
        "const cases=__PAYLOAD__;\n"
        "const out={};\n"
        "for(const k of Object.keys(cases)) out[k]=_textPathTokens(cases[k],"
        + json.dumps(workdir)
        + ");\n"
        "process.stdout.write(JSON.stringify(out));\n"
    )
    return json.loads(_run(_driver(body), cases))


def _composed(name, args, result, preview):
    tc = {"tid": "t-p8", "name": name, "arguments": args, "result": result}
    body = (
        "noteWorkspaceMutationsFromToolCall(" + json.dumps(tc) + ");\n"
        "const recorded=" + _paths_expr() + ";\n"
        "_previewCurrentPath=" + json.dumps(preview) + ";\n"
        "const started=refreshOpenPreviewIfMutated();\n"
        "(async()=>{ await __pump(true); await started;\n"
        "  process.stdout.write(JSON.stringify({recorded:recorded, calls:__calls,\n"
        "    painted:__painted, paths:" + _paths_expr() + "}));\n"
        "})();\n"
    )
    return json.loads(_run(_driver(body)))


def test_stdout_redirect_operators_are_recorded():
    """R8a: adjacent and explicit-stdout redirects still write the target."""
    cases = {
        "spaced": "printf updated > notes.md",
        "adjacent": "printf updated> notes.md",
        "adjacent_append": "printf updated>> notes.md",
        "explicit_stdout": "printf updated 1> notes.md",
        "explicit_stdout_append": "printf updated 1>> notes.md",
        "escaped_space": "printf updated > docs/a\\ b.md",
        "adjacent_escaped_space": "printf updated>docs/a\\ b.md",
        "quoted_space": "printf updated > 'docs/a b.md'",
        "double_quoted_space": 'printf updated > "docs/a b.md"',
        "adjacent_quoted": "printf updated>'docs/a b.md'",
    }
    out = _tokens(cases)
    assert out["spaced"] == ["notes.md"], (
        f"the separated redirect must keep working; got {out}"
    )
    assert out["adjacent"] == ["notes.md"], (
        f"an adjacent redirect still writes the target; got {out}"
    )
    assert out["adjacent_append"] == ["notes.md"], (
        f"an adjacent append redirect writes the target too; got {out}"
    )
    assert out["explicit_stdout"] == ["notes.md"], (
        f"an explicit stdout redirect (1>) writes the target; got {out}"
    )
    assert out["explicit_stdout_append"] == ["notes.md"], (
        f"an explicit stdout append (1>>) writes the target; got {out}"
    )
    assert out["escaped_space"] == ["docs/a b.md"], (
        f"an escaped operand space belongs to the filename; got {out}"
    )
    assert out["adjacent_escaped_space"] == ["docs/a b.md"], (
        f"the escaped operand keeps its space next to an adjacent operator; got {out}"
    )
    assert out["quoted_space"] == ["docs/a b.md"], (
        f"a single-quoted operand keeps its spaces; got {out}"
    )
    assert out["double_quoted_space"] == ["docs/a b.md"], (
        f"a double-quoted operand keeps its spaces; got {out}"
    )
    assert out["adjacent_quoted"] == ["docs/a b.md"], (
        f"a quoted operand keeps its spaces next to an adjacent operator; got {out}"
    )


def test_stdout_redirect_negatives_stay_non_mutations():
    """R8a controls: descriptor dups, other fds, reads and escapes stay out."""
    cases = {
        "fd_dup": "printf updated > notes.md 2>&1",
        "stderr_dup_only": "printf updated 2>&1",
        "stderr_redirect": "printf updated 2> err.log",
        "literal_gt_in_quotes": "printf 'a > b'",
        "input_redirect": "grep a < notes.md",
        "read_only": "cat notes.md",
        "absolute_escape": "echo hi > /etc/passwd",
        "relative_escape": "echo hi > ../../outside.md",
    }
    out = _tokens(cases)
    assert out["fd_dup"] == ["notes.md"], (
        f"the descriptor duplication is not an extra target; got {out}"
    )
    assert out["stderr_dup_only"] == [], (
        f"a bare descriptor duplication writes nothing; got {out}"
    )
    assert out["stderr_redirect"] == [], (
        f"a non-stdout descriptor stays excluded, as today; got {out}"
    )
    assert out["literal_gt_in_quotes"] == [], (
        f"a '>' inside quotes is text, not an operator; got {out}"
    )
    assert out["input_redirect"] == [], f"an input redirect does not write; got {out}"
    assert out["read_only"] == [], f"a plain read is not a mutation; got {out}"
    assert out["absolute_escape"] == [], (
        f"a target outside the workspace is dropped; got {out}"
    )
    assert out["relative_escape"] == [], (
        f"a relative escape is dropped too; got {out}"
    )


def test_python_open_keyword_forms_are_recorded():
    """R8b: literal file=/mode= arguments are the same supported write."""
    cases = {
        "mode_kw": "open('report.md', mode='w').write('updated')",
        "file_kw": "open(file='report.md', mode='w').write('updated')",
        "double_quoted_kw": 'open("report.md", mode="w").write("updated")',
        "file_kw_double_quoted": 'open(file="report.md", mode="w").write("updated")',
        "mode_kw_append": "open('out.log', mode='a').write('x')",
        "mode_kw_plus": "open('report.md', mode='w+').write('x')",
        "kw_with_encoding": "open(file='report.md', mode='w', encoding='utf-8').write('x')",
        "kw_multiline": "open(\n  file='report.md',\n  mode='w'\n).write('x')",
    }
    out = _tokens(cases)
    assert out["mode_kw"] == ["report.md"], (
        f"a keyword mode argument is the same write; got {out}"
    )
    assert out["file_kw"] == ["report.md"], (
        f"a keyword path argument is the same write; got {out}"
    )
    assert out["double_quoted_kw"] == ["report.md"], (
        f"double-quoted keyword literals must work; got {out}"
    )
    assert out["file_kw_double_quoted"] == ["report.md"], (
        f"both keyword literals may be double quoted; got {out}"
    )
    assert out["mode_kw_append"] == ["out.log"], (
        f"a keyword append mode counts as a write; got {out}"
    )
    assert out["mode_kw_plus"] == ["report.md"], (
        f"a keyword update mode counts as a write; got {out}"
    )
    assert out["kw_with_encoding"] == ["report.md"], (
        f"extra keyword arguments keep the write; got {out}"
    )
    assert out["kw_multiline"] == ["report.md"], (
        f"a multiline keyword call is still one write; got {out}"
    )


def test_python_open_keyword_negatives_and_positional_controls():
    """R8b controls: read-only, escapes and the positional forms are unchanged."""
    cases = {
        "positional": "open('report.md','w').write('x')",
        "positional_extra": "open('report.md', 'w', encoding='utf-8').write('x')",
        "mode_kw_read": "open('report.md', mode='r').read()",
        "file_kw_read": "open(file='report.md', mode='r').read()",
        "read_kw_with_encoding": "open(file='report.md', mode='r', encoding='utf-8')",
        "kw_escape": "open(file='../../etc/passwd', mode='w').write('x')",
        "kw_escape_abs": "open(file='/etc/passwd', mode='w').write('x')",
    }
    out = _tokens(cases)
    assert out["positional"] == ["report.md"], (
        f"the positional form must keep working; got {out}"
    )
    assert out["positional_extra"] == ["report.md"], (
        f"the positional form with extra args must keep working; got {out}"
    )
    assert out["mode_kw_read"] == [], f"a keyword read is not a mutation; got {out}"
    assert out["file_kw_read"] == [], f"a keyword read is not a mutation; got {out}"
    assert out["read_kw_with_encoding"] == [], (
        f"a keyword read with extra args is not a mutation either; got {out}"
    )
    assert out["kw_escape"] == [], (
        f"a keyword target outside the workspace is dropped; got {out}"
    )
    assert out["kw_escape_abs"] == [], (
        f"an absolute keyword target is dropped too; got {out}"
    )


def test_keyword_form_follows_the_effective_directory():
    """R8b: the keyword path resolves against the directory in force."""
    cases = {
        "kw_after_cd": "cd docs && open(file='a.md', mode='w').write('x')",
        "mode_kw_after_cd": "cd docs; open('a.md', mode='w').write('x')",
        "positional_after_cd": "cd docs && open('a.md','w').write('x')",
        "kw_pipe_cd": "cd docs | cat; open(file='a.md', mode='w').write('x')",
    }
    out = _tokens(cases)
    assert out["kw_after_cd"] == ["docs/a.md"], (
        f"the keyword call runs with the effective directory; got {out}"
    )
    assert out["mode_kw_after_cd"] == ["docs/a.md"], (
        f"a semicolon-separated cd applies to the keyword call; got {out}"
    )
    assert out["positional_after_cd"] == ["docs/a.md"], (
        f"the positional control resolves the same way; got {out}"
    )
    assert out["kw_pipe_cd"] == ["a.md"], (
        f"a subshell cd must not move the keyword call's directory; got {out}"
    )


def test_redirect_reaches_the_pending_refresh():
    """R8a composed: terminal payload -> pending map -> drain -> reload."""
    out = _composed(
        "terminal",
        {"command": "printf updated> notes.md", "workdir": "/w"},
        "",
        "notes.md",
    )
    assert out["recorded"] == ["notes.md"], (
        f"the real terminal payload must record the adjacent redirect; got {out}"
    )
    assert out["calls"] == ["notes.md"] and out["painted"] == 1, (
        f"the open preview must reload exactly once; got {out}"
    )
    assert out["paths"] == [], f"the drained entry must be consumed; got {out}"

    escaped = _composed(
        "terminal",
        {"command": "printf updated > docs/a\\ b.md", "workdir": "/w"},
        "",
        "docs/a b.md",
    )
    assert escaped["recorded"] == ["docs/a b.md"], (
        f"the escaped operand must be recorded verbatim; got {escaped}"
    )
    assert escaped["calls"] == ["docs/a b.md"] and escaped["painted"] == 1, (
        f"the open preview of that name must reload exactly once; got {escaped}"
    )


def test_keyword_open_reaches_the_pending_refresh():
    """R8b composed: execute_code payload -> pending map -> drain -> reload."""
    out = _composed(
        "execute_code",
        {"code": "open(file='report.md', mode='w').write('updated')", "workdir": "/w"},
        "",
        "report.md",
    )
    assert out["recorded"] == ["report.md"], (
        f"the real execute_code payload must record the keyword write; got {out}"
    )
    assert out["calls"] == ["report.md"] and out["painted"] == 1, (
        f"the open preview must reload exactly once; got {out}"
    )
    assert out["paths"] == [], f"the drained entry must be consumed; got {out}"
