"""Binary workspace files must download instead of opening as editable text.

``read_file_content`` used to decode every non-Office file with
``errors='replace'``, so a NUL-bearing binary (``.wasm``, ``.npy``, an
extension-less executable, ...) opened in the code preview as mojibake with
the Edit button available; saving that buffer rewrote the file as UTF-8 text.
``openFile()`` already downloads when the read payload carries ``binary``,
but the server never set it.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

import api.routes as routes
from api.workspace import read_file_content

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_JS = (ROOT / "static" / "workspace.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

BINARY_BYTES = b"\x00asm\x01\x00\x00\x00\xff\xfe payload"


def test_read_file_content_flags_nul_bearing_files_as_binary(tmp_path):
    (tmp_path / "module.wasm").write_bytes(BINARY_BYTES)

    payload = read_file_content(tmp_path, "module.wasm")

    assert payload["binary"] is True
    assert payload["content"] == ""
    assert payload["size"] == len(BINARY_BYTES)


def test_read_file_content_keeps_text_and_non_utf8_text_previews(tmp_path):
    (tmp_path / "notes.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (tmp_path / "latin1.txt").write_bytes("caf\xe9\n".encode("latin-1"))

    text = read_file_content(tmp_path, "notes.txt")
    latin1 = read_file_content(tmp_path, "latin1.txt")

    assert "binary" not in text
    assert text["content"] == "alpha\nbeta\n"
    assert text["lines"] == 3
    assert "binary" not in latin1
    assert latin1["content"] == "caf\ufffd\n"


def test_read_file_content_only_sniffs_the_leading_window(tmp_path):
    (tmp_path / "log.txt").write_bytes(b"x" * 9000 + b"\x00tail")

    assert "binary" not in read_file_content(tmp_path, "log.txt")


def test_file_read_route_returns_binary_flag(tmp_path, monkeypatch):
    (tmp_path / "blob").write_bytes(BINARY_BYTES)
    captured = {}
    monkeypatch.setattr(
        routes, "get_session_for_file_ops", lambda sid: SimpleNamespace(workspace=str(tmp_path))
    )
    monkeypatch.setattr(
        routes, "j", lambda handler, payload, status=200, extra_headers=None: captured.update(ok=payload, status=status)
    )
    monkeypatch.setattr(routes, "bad", lambda handler, message, status=400: captured.update(bad=(message, status)))

    routes._handle_file_read(object(), urlparse("/api/file?session_id=sid&path=blob"))

    assert captured["status"] == 200
    assert captured["ok"]["binary"] is True
    assert captured["ok"]["content"] == ""


def _extract_async_function(name: str) -> str:
    start = WORKSPACE_JS.index(f"async function {name}(")
    body_start = WORKSPACE_JS.index("){", start) + 1
    depth = 0
    for idx in range(body_start, len(WORKSPACE_JS)):
        if WORKSPACE_JS[idx] == "{":
            depth += 1
        elif WORKSPACE_JS[idx] == "}":
            depth -= 1
            if depth == 0:
                return WORKSPACE_JS[start : idx + 1]
    raise AssertionError(f"unbalanced {name}")


def _run_open_file(path: str) -> dict:
    consts = WORKSPACE_JS[WORKSPACE_JS.index("const IMAGE_EXTS") : WORKSPACE_JS.index("function fileExt")]
    js = (
        consts
        + "function fileExt(p){ const i=p.lastIndexOf('.'); return i>=0?p.slice(i).toLowerCase():''; }\n"
        + _extract_async_function("openFile")
        + """
const S = { session: { session_id: 'sid-1' } };
const els = {};
function $(id){ return els[id] || (els[id] = { textContent:'', innerHTML:'', style:{}, classList:{ add(){} } }); }
let _previewServerEditable=null, _previewSaveRoute='', _previewOfficeFormat='', _previewPreviewKind='';
let _previewCurrentPath='', _previewOpenGen=0, _wsTreeGen=0, _previewRawContent='', _previewRawContentPath='';
let downloaded=null, rendered=null;
function _previewOpenOwned(){ return true; }
let breadcrumb='previous.docx';
function renderFileBreadcrumb(p){breadcrumb=p;}
_previewCurrentPath=breadcrumb;
$('previewPathText').textContent=breadcrumb;
_previewSaveRoute='/api/file/office-save';
_previewServerEditable=false;
_previewPreviewKind='office';
_previewOfficeFormat='docx';
function showPreview(mode){ rendered = mode; }
function renderCodePreviewContent(p){ rendered = 'code:' + p; }
function renderMarkdownPreviewContent(){ rendered = 'md'; }
function shouldRenderMarkdownPreviewAsPlainText(){ return false; }
function setStatus(){}
function t(k){ return k; }
function _workspaceRouteForPath(p, kind){ return '/api/file?path=' + p; }
async function api(){ return { path: 'x', binary: true, content: '', size: 12, lines: 0 }; }
function downloadFile(p){ downloaded = p; }
"""
        + f"(async()=>{{ const ok = await openFile({json.dumps(path)}); "
        + """console.log(JSON.stringify({ok, downloaded, rendered, _previewRawContentPath,
            breadcrumb, header: $('previewPathText').textContent, _previewCurrentPath,
            _previewServerEditable, _previewSaveRoute, _previewPreviewKind, _previewOfficeFormat})); })();\n"""
    )
    result = subprocess.run([NODE, "-e", js], check=True, capture_output=True, text=True, timeout=30)
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
@pytest.mark.parametrize("path", ["bin/tool", "module.wasm", "README.md", "data.csv", "note.txt"])
def test_open_file_downloads_binary_payload_instead_of_previewing(path):
    state = _run_open_file(path)

    assert state["ok"] is False
    assert state["downloaded"] == path
    assert state["rendered"] is None
    assert state["_previewRawContentPath"] == ""
    assert state["breadcrumb"] == state["header"] == state["_previewCurrentPath"] == "previous.docx"
    assert state["_previewServerEditable"] is False
    assert state["_previewSaveRoute"] == "/api/file/office-save"
    assert state["_previewPreviewKind"] == "office"
    assert state["_previewOfficeFormat"] == "docx"
