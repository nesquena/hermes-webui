"""Silence auto-stop is opt-in and dictation-only: manual stop is the default.

The contract test in `test_mic_dictation_feedback.py` pins the call site; this
runs the shipped predicate against real storage states, because "off by default"
is exactly the kind of claim a source grep cannot falsify (the previous default
was opt-OUT and grepped fine).

It also drives the shipped capture start / meter / stop path in node with a fake
Web Audio analyser, because the greptile pass found the meter was armed for both
recorder modes: with auto-stop on, a pause in RAW-AUDIO mode called `_stopMic()`
and `_sendRawAudio()` shipped an unfinished clip with no Send click.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BOOT_JS = (ROOT / "static" / "boot.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _extract_function(src, name):
    """Return the full source of a top-level `function name(...)` in boot.js."""
    marker = "function %s(" % name
    start = src.index(marker)
    if src[max(0, start - 6):start] == "async ":
        start -= 6
    brace = src.index("{", start)
    depth = 0
    for pos in range(brace, len(src)):
        if src[pos] == "{":
            depth += 1
        elif src[pos] == "}":
            depth -= 1
            if depth == 0:
                return src[start:pos + 1]
    raise AssertionError("unbalanced braces around %s" % name)


_HARNESS = r"""
const _MIC_AUTOSTOP_KEY = 'hermes-mic-auto-stop';
const store = {};
globalThis.localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
};
__FUNCSIF__
const out = {};
out.absent = _micAutoStopEnabled();
store[_MIC_AUTOSTOP_KEY] = '0';
out.explicitZero = _micAutoStopEnabled();
store[_MIC_AUTOSTOP_KEY] = 'false';
out.explicitFalse = _micAutoStopEnabled();
store[_MIC_AUTOSTOP_KEY] = 'true';
out.explicitTrue = _micAutoStopEnabled();
delete store[_MIC_AUTOSTOP_KEY];
globalThis.localStorage.getItem = () => { throw new Error('storage blocked'); };
out.blockedStorage = _micAutoStopEnabled();
console.log(JSON.stringify(out));
"""


def _run():
    js = _HARNESS.replace("__FUNCSIF__", _extract_function(BOOT_JS, "_micAutoStopEnabled"))
    proc = subprocess.run(
        [NODE, "-e", js], capture_output=True, text=True, cwd=ROOT, timeout=60
    )
    assert proc.returncode == 0, "node harness failed:\n%s" % proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


# --- the meter on the real capture path ------------------------------------
#
# The analyser feeds a constant floor (a silent room). `_micSpokeAt` is in the
# past, so the capture has already heard speech and the 1.6 s of silence that
# follows is exactly what auto-stop is for. The same silence must end a
# dictation capture and must not touch a raw-audio one.

_METER_HARNESS = r"""
const _MIC_AUTOSTOP_KEY = 'hermes-mic-auto-stop';
const _MIC_SILENCE_MS = 1600;
const _MIC_LEVEL_GAIN = 6;
const _MIC_READY_MS = 3000, _MIC_EMPTY_MS = 2500, _MIC_FAILED_MS = 4000;
const _MIC_THINK_MAX_MS = 180000;
const store = { 'hermes-mic-auto-stop': 'true' };
globalThis.localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
};

// A controllable clock and animation-frame queue: the shipped tick schedules
// the next frame before reading the analyser, so each flush is one tick.
let now = 100000;
Date.now = () => now;
let frames = [];
globalThis.requestAnimationFrame = (cb) => { frames.push(cb); return frames.length; };
globalThis.cancelAnimationFrame = () => {};

const micLevelEl = { style: { setProperty() {} } };
const status = null, micTextEl = null, micTimerEl = null;
let _micMeterCtx = null, _micMeterRaf = 0, _micSpokeAt = 0, _micLevelAvailable = false;
let _micElapsedTimer = null, _micStateTimer = null, _micShown = false, _micPaintGen = 0;
let _micTranscribeSeq = 0;

class FakeCtx {
  createMediaStreamSource() { return { connect() {} }; }
  createAnalyser() {
    return { fftSize: 1024, getByteTimeDomainData(buf) { buf.fill(128); } };
  }
  close() {}
}
globalThis.window = { AudioContext: FakeCtx, _micActive: false, _micPendingSend: false };

const btn = {
  classList: { toggle() {} },
  setAttribute() {}, removeAttribute() {}, hasAttribute() { return false; },
};
function _setButtonTooltipAndKey() {}
function t(k) { return k; }
function showToast() {}
function _micButtonAvailable() { return true; }
function _micOriginNeedsSecureContext() { return false; }
function _micDictationContinuous() { return false; }
function _acquireMicWakeLock() {}
function _applyDeferredServerSttFlip() {}
function _micToastKeyForRecognitionError() { return 'mic_denied'; }
function _stopTracks() {}
const _locale = { _speech: 'en-US' };

let recognition = null;
let _forceMediaRecorder = false;
let _rawAudioMode = false;
let _isRecording = false;
let _micStartSeq = 0;
let _micHoldActive = false;
let _finalText = '', _prefix = '';
let _speechStopRequested = false, _micHeardNothing = false;
let _micRestartCount = 0;
const _micMaxRestarts = 20;
let _activeCaptureMode = 'speech';
let _canRecordAudio = true;
let mediaStream = null, mediaRecorder = null, audioChunks = [];
const ta = { value: '' };

class FakeRecorder {
  static isTypeSupported() { return true; }
  constructor(stream, opts) {
    this.mimeType = (opts && opts.mimeType) || '';
    this.state = 'inactive';
    this.onstop = null; this.ondataavailable = null; this.onerror = null;
  }
  start() { this.state = 'recording'; }
  stop() { this.state = 'inactive'; if (this.onstop) this.onstop(); }
}
globalThis.MediaRecorder = FakeRecorder;
window.MediaRecorder = FakeRecorder;
Object.defineProperty(globalThis, 'navigator', {
  configurable: true,
  writable: true,
  value: { mediaDevices: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } },
});

let stopCalls = 0, sends = 0, transcribed = 0;
function _stopMic() { stopCalls++; if (mediaRecorder) mediaRecorder.stop(); }
async function _sendRawAudio() { sends++; }
async function _transcribeBlob() { transcribed++; }

__FUNCSIF__

function flush(n) {
  for (let i = 0; i < n; i++) {
    now += 100;
    const queue = frames;
    frames = [];
    for (const cb of queue) cb();
  }
}

async function run(rawMode) {
  stopCalls = 0; sends = 0; transcribed = 0;
  _rawAudioMode = rawMode;
  _isRecording = false;
  window._micActive = false;
  mediaStream = null; mediaRecorder = null; audioChunks = [];
  frames = [];
  await _startMicCapture();
  const fed = _micLevelAvailable;
  // A person spoke, then went quiet: the speech stamp is already older than
  // the silence threshold when the ticks run.
  _micSpokeAt = now - 5000;
  flush(40);
  return { stopCalls, sends, transcribed, fed, active: _isRecording };
}

const out = {};
(async () => {
  out.raw = await run(true);         // captureMode 'media-raw'
  out.dictation = await run(false);  // captureMode 'media-transcribe'
  console.log(JSON.stringify(out));
  process.exit(0);  // the elapsed timer stays armed while a capture is live
})().catch((e) => { console.error((e && e.stack) || e); process.exit(1); });
"""


def _run_meter():
    funcs = "\n".join([
        _extract_function(BOOT_JS, "_micAutoStopEnabled"),
        _extract_function(BOOT_JS, "_micStateClear"),
        _extract_function(BOOT_JS, "_micPaint"),
        _extract_function(BOOT_JS, "_micStateLabel"),
        _extract_function(BOOT_JS, "_micStartElapsed"),
        _extract_function(BOOT_JS, "_micStopElapsed"),
        _extract_function(BOOT_JS, "_micStopMeter"),
        _extract_function(BOOT_JS, "_micStartMeter"),
        _extract_function(BOOT_JS, "_setRecording"),
        _extract_function(BOOT_JS, "_startMicCapture"),
    ])
    js = _METER_HARNESS.replace("__FUNCSIF__", funcs)
    proc = subprocess.run(
        [NODE, "-e", js], capture_output=True, text=True, cwd=ROOT, timeout=60
    )
    assert proc.returncode == 0, "node harness failed:\n%s" % proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def runs():
    if NODE is None:
        pytest.skip("node not on PATH")
    return _run()


@pytest.fixture(scope="module")
def meter_runs():
    if NODE is None:
        pytest.skip("node not on PATH")
    return _run_meter()


def test_default_is_off(runs):
    assert runs["absent"] is False, "auto-stop must be off when the preference was never set"
    assert runs["explicitZero"] is False
    assert runs["explicitFalse"] is False


def test_opt_in_arms_the_rule(runs):
    assert runs["explicitTrue"] is True


def test_blocked_storage_degrades_to_manual_stop(runs):
    assert runs["blockedStorage"] is False, (
        "a blocked localStorage must not silently turn auto-stop ON"
    )


def test_raw_audio_silence_is_not_an_auto_stop(meter_runs):
    raw = meter_runs["raw"]
    assert raw["fed"] is True, (
        "the level meter must still run on the raw-audio path: the bar is not "
        "the problem, the auto-stop is"
    )
    assert raw["stopCalls"] == 0, (
        "a pause in raw-audio mode stopped the capture with auto-stop ON; that "
        "calls _sendRawAudio() and ships an unfinished clip with no Send click"
    )
    assert raw["sends"] == 0, "silence in raw-audio mode must not send anything"
    assert raw["active"] is True, "the raw-audio capture must still be recording"


def test_dictation_silence_still_auto_stops(meter_runs):
    dictation = meter_runs["dictation"]
    assert dictation["fed"] is True
    assert dictation["stopCalls"] == 1, (
        "the same 1.6 s of silence must still end a dictation capture: the fix "
        "limits auto-stop to media-transcribe, it does not disable it"
    )
    assert dictation["sends"] == 0, "a dictation stop transcribes, it never sends raw audio"
    assert dictation["active"] is False, "the dictation capture must be stopped by the silence"
