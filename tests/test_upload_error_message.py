"""Composer upload failures show the server's error text, not the raw body.

uploadPendingFiles() posts with fetch() directly (not api()), so it must parse
the {"error": ...} JSON shape itself. These tests run the real function from
static/ui.js in node with a stubbed fetch and record the status line.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")

_START = UI_JS.index("async function uploadPendingFiles(")
UPLOAD_SRC = UI_JS[_START : UI_JS.index("\n}\n", _START) + 2]

HARNESS = r"""
const statuses=[];
const S={session:{session_id:'sid-1'},pendingFiles:[],currentDir:'.'};
const MAX_UPLOAD_BYTES=1e9;
const _ARCHIVE_EXTS=/\.(zip|tar|tgz)$/i;
const document={baseURI:'http://127.0.0.1:8787/'};
const location={href:'http://127.0.0.1:8787/'};
class FormData{append(){}}
function t(key,n){return key==='upload_failed'?'Upload failed: ':key+(n===undefined?'':':'+n);}
function setStatus(s){statuses.push(s);}
function showToast(){}
function renderTray(){}
function _redirectIfUnauth(res){return res.status===401;}
function _uploadTooLargeMessage(){return 'too large';}
function _uploadPendingFilesUpdateProgress(){}
function _uploadPendingFilesCurrentSession(){return true;}
const CASE=JSON.parse(process.argv[1]);
async function fetch(){
  return {ok:false,status:CASE.status,statusText:CASE.statusText||'',
    async text(){return CASE.body;},async json(){return JSON.parse(CASE.body);}};
}
__UPLOAD__
(async()=>{
  let thrown='';
  try{await uploadPendingFiles({files:[{name:CASE.name||'notes.txt',size:3}]});}
  catch(e){thrown=e.message;}
  console.log(JSON.stringify({statuses,thrown}));
})();
""".replace("__UPLOAD__", UPLOAD_SRC)


def _run(case: dict) -> dict:
    proc = subprocess.run(
        [NODE, "-e", HARNESS, json.dumps(case)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    "case, expected",
    [
        ({"status": 404, "body": '{"error": "Session not found"}'}, "Session not found"),
        (
            {"status": 409, "body": '{"error": "Upload destination already exists: notes.txt"}'},
            "Upload destination already exists: notes.txt",
        ),
        (
            {"status": 400, "name": "a.zip", "body": '{"error": "Archive has duplicate member names"}'},
            "Archive has duplicate member names",
        ),
        (
            {
                "status": 413,
                "statusText": "Request Entity Too Large",
                "body": "<html><head><title>413 Request Entity Too Large</title></head><body>nginx</body></html>",
            },
            "HTTP 413 Request Entity Too Large",
        ),
        ({"status": 502, "statusText": "Bad Gateway", "body": ""}, "HTTP 502 Bad Gateway"),
        ({"status": 500, "body": '{"ok": false}'}, "HTTP 500"),
        ({"status": 503, "body": "Service restarting"}, "Service restarting"),
    ],
)
def test_upload_failure_status_shows_readable_reason(case, expected):
    out = _run(case)
    name = case.get("name", "notes.txt")
    assert out["statuses"] == [f"\u274c Upload failed: {name} \u2014 {expected}"]
    assert out["thrown"] == "all_uploads_failed:1"
