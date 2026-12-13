"""Behavioural regression for #8563: a silent clip must not drop a queued send.

The server-STT path answers HTTP 200 with an empty transcript when the recorded
audio carried no speech. That must reach the composer strip as its own timed
"no speech" outcome — never as a toast, which repeated the sentence and covered
the header on a phone — and it must suppress the outcome entirely when there is
something to send: if the user clicked Send while recording (an unambiguous send
intent) and the composer still holds a draft, the draft must go out.

Rather than regex the source, this drives the ACTUAL `_transcribeBlob` and
`_commitTranscript` from static/boot.js via node with a fake fetch/composer, and
observes whether `send()` runs and which toasts are shown.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.resolve()
BOOT_JS_PATH = REPO_ROOT / "static" / "boot.js"
UI_JS_PATH = REPO_ROOT / "static" / "ui.js"

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


_DRIVER_SRC = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const input = JSON.parse(process.argv[3]);

// ── Extract a named function body from boot.js by brace-matching ────────────
function extractFunc(name) {
  const re = new RegExp('function\\s+' + name + '\\s*\\(');
  const start = src.search(re);
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  const slice = src.slice(start, i);
  // Keep an `async` modifier that sits just before `function` — without it the
  // extracted body would be re-parsed as a sync function and any `await` inside
  // it would be a syntax error.
  return src.slice(Math.max(0, start - 6), start).trim() === 'async' ? 'async ' + slice : slice;
}

// ── Fake browser + closure environment ──────────────────────────────────────
const _store = Object.assign({}, input.store || {});
global.localStorage = {
  getItem: (k) => (k in _store ? _store[k] : null),
  setItem: (k, v) => { _store[k] = String(v); },
};
global.window = { _micActive: false, _micPendingSend: !!input.pendingSend };
global.document = { addEventListener: () => {}, visibilityState: 'visible' };

let SpeechRecognition = function () {};
let recognition = null;
let _forceMediaRecorder = false;
let _micTranscribeSeq = 0;
// `_transcribeBlob` reads the hold times of the dictation strip outcomes; the
// driver must provide every constant the shipped function references, or a
// failure path dies with a ReferenceError that has nothing to do with the fix.
const _MIC_EMPTY_MS = 2500;
const _MIC_FAILED_MS = 4000;
const paints = [];
function _micPaint(state) { paints.push(state === undefined ? null : state); }
// The strip element exists for this driver: the silence outcome is painted on
// it, and the toast is only the fallback when there is no strip to paint.
const status = {};
const _micForceMediaRecorderKey = 'mic_force_mediarecorder';
let ta = { value: input.composerText || '' };
const toasts = [];
let sendCalls = 0;
const statuses = [];

function autoResize() {}
function send() { sendCalls++; }
function showToast(m) { toasts.push(m); }
function t(k) { return k; }
function setComposerStatus(s) { statuses.push(s); }
function _ensureSpeechRecognition() { return null; }
// Mirrors static/ui.js _composerHasContent(): text, staged files or selected context.
function _composerHasContent() {
  return !!(ta.value.trim().length > 0 || (input.pendingFiles || 0) > 0 || !!input.hasSelection);
}

// The real transcription endpoint answer: 200 + empty transcript.
global.FormData = class { append() {} };
global.File = class { constructor(parts, name, opts) { this.name = name; } };
global.fetch = async () => ({
  ok: true,
  status: 200,
  json: async () => ({ ok: true, transcript: '', no_speech: true }),
});

// ── The real functions under test ───────────────────────────────────────────
eval(extractFunc('_commitTranscript'));
eval(extractFunc('_isServerSttUnavailable'));
eval(extractFunc('_allowBrowserSttFallback'));
eval(extractFunc('_micSignalNoSpeech'));
eval(extractFunc('_transcribeBlob'));

const blob = { type: 'audio/webm', size: 1024 };

(async () => {
  await _transcribeBlob(
    blob,
    input.prefixSnapshot === undefined ? '' : input.prefixSnapshot,
    input.currentCapture === undefined ? true : input.currentCapture
  );
  const out = {
    sendCalls: sendCalls,
    toasts: toasts,
    paints: paints,
    taValue: ta.value,
    pendingSendAfter: !!window._micPendingSend,
    statuses: statuses,
  };
  process.stdout.write(JSON.stringify(out));
})();
"""


@pytest.fixture(scope="module")
def driver_path(tmp_path_factory):
    p = tmp_path_factory.mktemp("silent_clip_driver") / "driver.js"
    p.write_text(_DRIVER_SRC, encoding="utf-8")
    return str(p)


# The Send gesture itself lives in static/ui.js. Driving the real
# `handleComposerPrimaryAction` against the real `_transcribeBlob` proves the two
# halves compose: the click sets the intent (and stops the capture), the silent
# clip settles it by sending without painting the no-speech outcome.
_GESTURE_DRIVER_SRC = r"""
const fs = require('fs');
const bootSrc = fs.readFileSync(process.argv[2], 'utf8');
const uiSrc = fs.readFileSync(process.argv[3], 'utf8');
const input = JSON.parse(process.argv[4]);

function extractFunc(src, name) {
  const re = new RegExp('function\\s+' + name + '\\s*\\(');
  const start = src.search(re);
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  const slice = src.slice(start, i);
  return src.slice(Math.max(0, start - 6), start).trim() === 'async' ? 'async ' + slice : slice;
}

const _store = {};
global.localStorage = {
  getItem: (k) => (k in _store ? _store[k] : null),
  setItem: (k, v) => { _store[k] = String(v); },
};
// The click handler is the only thing that turns a Send press while recording
// into the pending-send intent; the flag starts absent, as in a fresh document.
global.window = { _micActive: !!input.micActive };
global.document = { addEventListener: () => {}, visibilityState: 'visible' };

let SpeechRecognition = function () {};
let recognition = null;
let _forceMediaRecorder = false;
let _micTranscribeSeq = 0;
const _MIC_EMPTY_MS = 2500;
const _MIC_FAILED_MS = 4000;
const paints = [];
function _micPaint(state) { paints.push(state === undefined ? null : state); }
const status = {};
const _micForceMediaRecorderKey = 'mic_force_mediarecorder';
let ta = { value: input.composerText || '' };
const toasts = [];
let sendCalls = 0;
let stopCalls = 0;
const statuses = [];

function autoResize() {}
function send() { sendCalls++; }
function showToast(m) { toasts.push(m); }
function t(k) { return k; }
function setComposerStatus(s) { statuses.push(s); }
function _ensureSpeechRecognition() { return null; }
function _stopMic() { stopCalls++; window._micActive = false; }
function getComposerPrimaryAction() { return 'send'; }
function _composerHasContent() {
  return !!(ta.value.trim().length > 0 || (input.pendingFiles || 0) > 0 || !!input.hasSelection);
}

global.FormData = class { append() {} };
global.File = class { constructor(parts, name, opts) { this.name = name; } };
global.fetch = async () => ({
  ok: true,
  status: 200,
  json: async () => ({ ok: true, transcript: '', no_speech: true }),
});

eval(extractFunc(uiSrc, 'handleComposerPrimaryAction'));
eval(extractFunc(bootSrc, '_commitTranscript'));
eval(extractFunc(bootSrc, '_isServerSttUnavailable'));
eval(extractFunc(bootSrc, '_allowBrowserSttFallback'));
eval(extractFunc(bootSrc, '_micSignalNoSpeech'));
eval(extractFunc(bootSrc, '_transcribeBlob'));

const blob = { type: 'audio/webm', size: 1024 };

(async () => {
  await handleComposerPrimaryAction();
  const pendingAfterClick = !!window._micPendingSend;
  const sendsAfterClick = sendCalls;
  const paintsAfterClick = paints.slice();
  // The capture stops on the click; its settled clip is what reaches the server.
  await _transcribeBlob(blob, '');
  process.stdout.write(JSON.stringify({
    pendingAfterClick: pendingAfterClick,
    sendsAfterClick: sendsAfterClick,
    paintsAfterClick: paintsAfterClick,
    stopCalls: stopCalls,
    sendCalls: sendCalls,
    toasts: toasts,
    paints: paints,
    taValue: ta.value,
    pendingSendAfter: !!window._micPendingSend,
  }));
})();
"""


@pytest.fixture(scope="module")
def gesture_driver_path(tmp_path_factory):
    p = tmp_path_factory.mktemp("silent_clip_gesture") / "gesture.js"
    p.write_text(_GESTURE_DRIVER_SRC, encoding="utf-8")
    return str(p)


def _run(driver_path, *, composer_text="", pending_send=False, prefix_snapshot="",
         pending_files=0, has_selection=False, current_capture=True):
    payload = {
        "composerText": composer_text,
        "pendingSend": pending_send,
        "prefixSnapshot": prefix_snapshot,
        "pendingFiles": pending_files,
        "hasSelection": has_selection,
        "currentCapture": current_capture,
    }
    result = subprocess.run(
        [NODE, driver_path, str(BOOT_JS_PATH), json.dumps(payload)],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"node driver failed: {result.stderr}")
    return json.loads(result.stdout)


def _run_gesture(gesture_driver_path, *, composer_text="", mic_active=True,
                 pending_files=0, has_selection=False):
    payload = {
        "composerText": composer_text,
        "micActive": mic_active,
        "pendingFiles": pending_files,
        "hasSelection": has_selection,
    }
    result = subprocess.run(
        [NODE, gesture_driver_path, str(BOOT_JS_PATH), str(UI_JS_PATH), json.dumps(payload)],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"node gesture driver failed: {result.stderr}")
    return json.loads(result.stdout)


class TestSilentClipWithQueuedSend:
    def test_draft_is_sent_and_no_speech_toast_is_suppressed(self, driver_path):
        # The core regression: draft typed, recording started, Send clicked,
        # the clip turns out to be silent.
        out = _run(driver_path, composer_text="Deploy it", pending_send=True)
        assert out["sendCalls"] == 1, (
            "a Send clicked while recording must still send the composer draft "
            "when the transcript comes back empty"
        )
        assert "mic_no_speech" not in out["toasts"], (
            "the no-speech toast must be suppressed when there is something to send"
        )
        # The strip is the visible voice of the outcome: painting "No speech
        # detected. Try again." while the draft is on its way out invited a
        # retry of an already-submitted message, so the queued send must clear
        # the in-flight strip instead of settling it to the empty state.
        assert "empty" not in out["paints"], (
            "a queued send must not paint the no-speech strip"
        )
        assert out["paints"] == ["think", None], (
            "the queued send clears the transcribing strip and paints nothing else"
        )
        assert out["taValue"] == "Deploy it", "the draft must survive to be sent"
        assert out["pendingSendAfter"] is False, "_micPendingSend must be consumed"


class TestSilentClipWithoutAnythingToSend:
    def test_outcome_is_painted_on_the_strip_and_nothing_is_sent(self, driver_path):
        out = _run(driver_path, composer_text="", pending_send=False)
        assert out["sendCalls"] == 0
        # The strip carries "No speech detected. Try again." on its own; the
        # toast that repeated it is gone.
        assert out["toasts"] == [], "the empty path must not toast"
        assert out["paints"] == ["think", "empty"], (
            "silence must still settle the strip to its timed empty outcome"
        )

    def test_pending_send_with_empty_composer_does_not_send(self, driver_path):
        # Send clicked while recording but nothing to send: no empty turn.
        out = _run(driver_path, composer_text="   ", pending_send=True)
        assert out["sendCalls"] == 0
        assert out["toasts"] == []
        assert out["paints"] == ["think", "empty"]
        assert out["pendingSendAfter"] is False


class TestSilentClipWithQueuedSendAndNoText:
    """A staged file or selected context is a turn even with an empty textarea."""

    def test_attachment_only_queued_send_is_sent(self, driver_path):
        out = _run(driver_path, composer_text="", pending_send=True, pending_files=1)
        assert out["sendCalls"] == 1, "a queued Send with a staged file must still send"
        assert "mic_no_speech" not in out["toasts"]
        assert "empty" not in out["paints"], (
            "a staged file is a turn: the queued send must not paint the no-speech strip"
        )
        assert out["pendingSendAfter"] is False

    def test_selection_only_queued_send_is_sent(self, driver_path):
        out = _run(driver_path, composer_text="", pending_send=True, has_selection=True)
        assert out["sendCalls"] == 1, "a queued Send with selected context must still send"
        assert "mic_no_speech" not in out["toasts"]
        assert "empty" not in out["paints"], (
            "selected context is a turn: the queued send must not paint the no-speech strip"
        )
        assert out["pendingSendAfter"] is False

    def test_staged_file_without_queued_send_only_paints(self, driver_path):
        out = _run(driver_path, composer_text="", pending_send=False, pending_files=1)
        assert out["sendCalls"] == 0
        assert out["toasts"] == []
        assert out["paints"] == ["think", "empty"]


class TestSupersededSilentClip:
    """Greptile: an older empty response must not settle a newer capture.

    Request A is pending; the user starts capture B and clicks Send. A comes
    back empty. A does not own the strip and did not receive the Send intent, so
    it must leave both alone: B's "Transcribing…" stays and B's clip settles the
    queued send exactly once.
    """

    def test_superseded_empty_clip_leaves_strip_and_intent_untouched(self, driver_path):
        out = _run(
            driver_path,
            composer_text="Deploy it",
            pending_send=True,
            current_capture=False,
        )
        assert out["sendCalls"] == 0, (
            "a superseded empty response consumed the newer capture's Send intent"
        )
        assert out["pendingSendAfter"] is True, (
            "the pending intent belongs to the capture that owns the button"
        )
        assert out["paints"] == [], (
            "a superseded request must not clear the newer capture's strip"
        )
        assert out["toasts"] == [], "it must not toast over the newer capture either"
        assert out["taValue"] == "Deploy it"

    def test_owner_still_sends_the_queued_intent_once(self, driver_path):
        out = _run(
            driver_path,
            composer_text="Deploy it",
            pending_send=True,
            current_capture=True,
        )
        assert out["sendCalls"] == 1
        assert out["paints"] == ["think", None]
        assert out["pendingSendAfter"] is False


class TestSendGestureWhileRecording:
    """The real Send gesture: `handleComposerPrimaryAction` in static/ui.js."""

    def test_click_while_recording_queues_the_intent_and_sends_silently(
        self, gesture_driver_path
    ):
        # Draft typed, recording live, the user clicks the actual Send button.
        # The click stops the capture and leaves the send to the settled clip.
        out = _run_gesture(gesture_driver_path, composer_text="Deploy it")
        assert out["stopCalls"] == 1, "the Send click while recording must stop the capture"
        assert out["sendsAfterClick"] == 0, (
            "the click defers the send until the clip has settled, it does not send twice"
        )
        assert out["pendingAfterClick"] is True, (
            "the Send click must set the pending-send intent the clip settles"
        )
        # The silent clip then honours that intent without the no-speech paint.
        assert out["sendCalls"] == 1
        assert out["toasts"] == [], "the queued send must not toast"
        assert out["paints"] == ["think", None], (
            "the settled queued send clears the strip instead of painting \"no speech\""
        )
        assert out["pendingSendAfter"] is False, "_micPendingSend must be consumed once"

    def test_click_without_recording_sends_directly(self, gesture_driver_path):
        out = _run_gesture(gesture_driver_path, composer_text="Deploy it", mic_active=False)
        assert out["stopCalls"] == 0
        assert out["sendCalls"] == 1
        assert out["pendingSendAfter"] is False
