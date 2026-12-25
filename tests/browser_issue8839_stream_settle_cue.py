#!/usr/bin/env python3
"""Real-browser acceptance for the #9429 review: the new-message cue must
survive a real stream-to-terminal handoff.

Scenario (the reviewer's phone flow):
  * transcript virtualization OFF, viewport 390x844 with touch,
  * a real Agent run streams through the deterministic Gateway transport
    (short draft deltas, then run.completed.output carries the full answer),
  * the reader drags more than 1,300 px away from the bottom while the reply
    streams,
  * the reply settles; the pill must read "New message".

Control: the identical run with a pinned follower must stay on "End" (and
keep the viewport at the tail).

No artificial cue, no renderMessages() call after arrival and no
post-arrival re-window: the only inputs are the composer, a trusted touch
scroll wheel and the Gateway SSE stream.

The precise suppression path the reviewer described (a render whose pre-wipe
snapshot already describes the arrived tail, so only the pre-arrival witness
can tell the arrival) is pinned in
tests/test_issue8839_new_message_cue_real_content.py — cases 12/13, which
fail on the pre-fix build and pass on the fix. This browser gate proves the
end-to-end flow stays green on a real transcript.

Run:  HERMES_WEBUI_PYTHON=<py3.12+> <py3.12+> tests/browser_issue8839_stream_settle_cue.py
       (LIFECYCLE_ARTIFACT_DIR=<dir> places the server log under <dir>/issue8839-stream-cue/,
       inside the tree the lifecycle workflow uploads on failure)
Exit 0 = every assertion passed.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from browser_conversation_lifecycle import (
    _capture_page_errors,
    _start_webui_server,
    _terminate_process,
)

ROOT = Path(__file__).resolve().parent.parent
MESSAGE_PAIRS = 60  # 120 renderable rows: plenty of scroll range above the tail
LAST_TEXT = f"Answer {MESSAGE_PAIRS}"


class RunState:
    def __init__(self, index: int) -> None:
        self.index = index
        self.activity_ready = threading.Event()
        self.release_settle = threading.Event()
        self.final_prefix_ready = threading.Event()
        self.release_terminal = threading.Event()
        self.events_started = False
        self.prompt = ""
        # The Agent streams a short draft, then run.completed.output carries
        # the full answer (the Runs API contract: output replaces streamed
        # text). Settlement therefore renders more content than the live turn
        # showed — the reviewer's "+48px terminal render" shape without any
        # artificial re-window.
        self.prefix = (
            f"Cue gate stream {index} opening draft paragraph.\n\n"
            "```\n"
            + "".join(f"draft line {n} of the streamed block\n" for n in range(1, 5))
        )
        self.suffix = "draft line 5 of the streamed block\n```\n"
        self.final_output = (
            self.prefix
            + self.suffix
            + "\n\n"
            + "".join(
                f"Final paragraph {n} of the completed answer lands at settlement. "
                "The reader is far from the tail and must be told a new message arrived.\n\n"
                for n in range(1, 9)
            )
        )
        self.final_text = self.final_output


class StreamingGateway:
    """Localhost-only Runs API with one deterministic stream per send."""

    def __init__(self) -> None:
        self.runs: list[RunState] = []
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def run(self, index: int) -> RunState:
        """Return the run the Gateway created for send #index (0-based)."""
        with self._lock:
            if len(self.runs) <= index:
                raise IndexError(f"run {index} has not been received yet")
            return self.runs[index]

    def _handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format, *_args):
                return

            def _json(self, payload, status=200):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _event(self, event_name, payload):
                frame = (
                    f"event: {event_name}\n"
                    f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
                ).encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()

            def do_GET(self):
                request_path = urlsplit(self.path).path
                if request_path == "/v1/capabilities":
                    self._json({"features": {"approval_events": True, "run_approval_response": True}})
                    return
                prefix = "/v1/runs/"
                suffix = "/events"
                if not (request_path.startswith(prefix) and request_path.endswith(suffix)):
                    self._json({"error": "not found"}, status=404)
                    return
                run_id = request_path[len(prefix):-len(suffix)]
                try:
                    run = owner.runs[int(run_id.rsplit("-", 1)[-1])]
                except (ValueError, IndexError):
                    self._json({"error": "unknown run"}, status=404)
                    return
                if run.events_started:
                    # A reconnect must not replay deltas into the transcript.
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
                run.events_started = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self._event("message.delta", {
                        "event": "message.delta",
                        "delta": run.prefix,
                    })
                    run.activity_ready.set()
                    if not run.release_settle.wait(timeout=60):
                        return
                    self._event("message.delta", {
                        "event": "message.delta",
                        "delta": run.suffix,
                    })
                    run.final_prefix_ready.set()
                    if not run.release_terminal.wait(timeout=60):
                        return
                    self._event("run.completed", {
                        "event": "run.completed",
                        "output": run.final_output,
                        "usage": {"input_tokens": 12, "output_tokens": 5},
                    })
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return

            def do_POST(self):
                if urlsplit(self.path).path != "/v1/runs":
                    self._json({"error": "not found"}, status=404)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length) or b"{}")
                with owner._lock:
                    run = RunState(len(owner.runs))
                    run.prompt = str(payload.get("input") or payload.get("prompt") or "")[:4000]
                    owner.runs.append(run)
                    run_id = f"cue-run-{run.index}"
                self._json({"run_id": run_id})

        return Handler

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        for run in self.runs:
            run.release_settle.set()
            run.release_terminal.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _long_transcript_messages() -> list[dict]:
    messages: list[dict] = []
    for i in range(1, MESSAGE_PAIRS + 1):
        messages.append({
            "role": "user",
            "content": f"Question {i}: " + ("context line for a tall user row. " * 8),
        })
        messages.append({
            "role": "assistant",
            "content": f"Answer {i}: "
            + ("A fairly long answer paragraph so every row is tall enough to scroll. " * 8),
        })
    return messages


_IMPORT_AND_LOAD_JS = """
async ({messages, lastText}) => {
  const response = await fetch('/api/session/import', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title: 'Issue 9429 stream settle gate', messages}),
  });
  const data = await response.json();
  if (!response.ok || !data.session || !data.session.session_id) {
    throw new Error('session import failed: ' + JSON.stringify(data));
  }
  const sid = data.session.session_id;
  await loadSession(sid);
  const full = await fetch(
    '/api/session?session_id=' + encodeURIComponent(sid) + '&messages=1&resolve_model=0&msg_limit=all'
  ).then((r) => r.json());
  if (full && full.session && Array.isArray(full.session.messages) && full.session.messages.length) {
    S.messages = full.session.messages;
  }
  window._virtualizeTranscript = false; // the reviewer's flow: virtualization off
  // Final-answer-only display: the live turn shows run status while the
  // settled row renders the answer body, so the terminal render genuinely
  // grows (a real layout change, not a synthetic re-window).
  window._chatActivityDisplayMode = 'hide_all_activity';
  window._transparentStream = false;
  renderMessages({preserveScroll: false});
  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 15000;
    const check = () => {
      const text = (document.querySelector('#msgInner') || {}).innerText || '';
      if (text.includes(lastText)) return resolve();
      if (Date.now() >= deadline) return reject(new Error('loaded session never rendered'));
      setTimeout(check, 50);
    };
    check();
  });
  // Confirm the full history is mounted (virtualization really off).
  const rows = document.querySelectorAll('#msgInner [data-msg-idx]').length;
  return {sid, rows};
}
"""


def _pill(page) -> dict:
    return page.evaluate(
        """() => {
          const pill = document.getElementById('scrollToBottomBtn');
          const label = pill && pill.querySelector('.session-jump-btn__text');
          const style = pill ? getComputedStyle(pill) : null;
          const c = document.getElementById('messages');
          return {
            text: label ? label.textContent : null,
            display: style ? style.display : null,
            newMessageClass: pill ? pill.classList.contains('scroll-to-bottom-btn--new-message') : null,
            distance: c ? c.scrollHeight - c.scrollTop - c.clientHeight : null,
            userUnpinned: typeof _messageUserUnpinned === 'boolean' ? _messageUserUnpinned : null,
            virtualized: typeof _virtualizeTranscript === 'boolean' ? _virtualizeTranscript : null,
          };
        }"""
    )


def _scroll_away(page, target: int) -> dict:
    """Trusted wheel/touch input scroll away from the tail; read settled state."""
    page.mouse.move(195, 420)
    state = {"distance": None, "unpinned": None}
    client = page.context.new_cdp_session(page)
    for attempt in range(40):
        # Alternate real input channels: wheel is the most reliable trusted
        # scroll producer in headless Chromium; touch gestures follow.
        if attempt % 5 == 4:
            try:
                client.send("Input.synthesizeScrollGesture", {
                    "x": 195, "y": 420,
                    "xDistance": 0, "yDistance": 350,
                    "speed": 1200, "gestureSourceType": "touch",
                })
            except Exception:
                pass
        else:
            page.mouse.wheel(0, -420)
        page.wait_for_timeout(60)
        state = page.evaluate(
            """() => {
              const c = document.getElementById('messages');
              return {
                distance: c.scrollHeight - c.scrollTop - c.clientHeight,
                unpinned: typeof _messageUserUnpinned === 'boolean' ? _messageUserUnpinned : null,
                scrollTop: c.scrollTop,
              };
            }"""
        )
        if state["distance"] >= target:
            return state
    return state


def _send_prompt(page, text: str) -> None:
    page.locator("#msg").fill(text)
    page.locator("#btnSend").click()


def _wait_run_activity(page, run: RunState, timeout: float) -> None:
    if not run.activity_ready.wait(timeout=timeout):
        debug = page.evaluate(
            """async () => {
              let gatewayChat = null;
              try {
                const health = await fetch('/api/health/agent').then((r) => r.json());
                gatewayChat = health && health.gateway_chat;
              } catch (err) { gatewayChat = String(err); }
              return {
                busy: typeof S !== 'undefined' ? S.busy : null,
                activeStreamId: typeof S !== 'undefined' ? S.activeStreamId : null,
                sid: (typeof S !== 'undefined' && S.session) ? S.session.session_id : null,
                composerValue: (document.getElementById('msg') || {}).value || '',
                sendDisabled: (document.getElementById('btnSend') || {}).disabled,
                toast: (document.querySelector('.toast,.notification') || {}).innerText || '',
                gatewayChat,
              };
            }"""
        )
        raise AssertionError(
            f"Gateway did not reach the activity checkpoint for run {run.index}; "
            f"events_started={run.events_started}, prompt={run.prompt!r}, debug={debug}"
        )
    try:
        page.wait_for_function(
            """() => Boolean(document.querySelector('#liveAssistantTurn'))""",
            timeout=15000,
        )
    except Exception as exc:
        dump = page.evaluate(
            """() => ({
              live: Boolean(document.querySelector('#liveAssistantTurn')),
              inner: ((document.querySelector('#msgInner') || {}).innerHTML || '').slice(0, 1200),
              busy: typeof S !== 'undefined' ? S.busy : null,
              stream: typeof S !== 'undefined' ? S.activeStreamId : null,
              msgCount: (typeof S !== 'undefined' && Array.isArray(S.messages)) ? S.messages.length : null,
              tail: (typeof S !== 'undefined' && Array.isArray(S.messages)) ? S.messages.slice(-2).map(m => ({role: m.role, len: String(m.content || '').length})) : null,
            })"""
        )
        raise AssertionError(f"live turn never appeared: {dump}") from exc


def _wait_settled(page, run: RunState) -> None:
    page.wait_for_function(
        """() => typeof S !== 'undefined' && S.busy === false && !S.activeStreamId""",
        timeout=25000,
    )
    page.wait_for_timeout(400)


def _wait_for_run(gateway: StreamingGateway, index: int) -> RunState:
    import time as _time

    deadline = _time.monotonic() + 15
    while True:
        try:
            return gateway.run(index)
        except IndexError:
            if _time.monotonic() >= deadline:
                raise AssertionError(f"Gateway never received send #{index}") from None
            _time.sleep(0.05)


def _run_unpinned_cell(page, gateway: StreamingGateway, index: int) -> dict:
    page.evaluate(
        """() => {
          const c = document.getElementById('messages');
          if (typeof _cancelBottomSettle === 'function') _cancelBottomSettle();
          if (typeof scrollToBottom === 'function') scrollToBottom();
          c.scrollTop = c.scrollHeight;
        }"""
    )
    _send_prompt(page, f"Stream a reply for the unpinned case ({index}).")
    run = _wait_for_run(gateway, index)
    _wait_run_activity(page, run, timeout=30)
    before = _scroll_away(page, target=1400)
    if before["distance"] < 1300:
        raise AssertionError(f"reader did not get 1300px away from the bottom: {before}")
    run.release_settle.set()
    if not run.final_prefix_ready.wait(timeout=15):
        raise AssertionError("Gateway did not emit the final-answer prefix")
    # Let the prefix delta land as a real live update before the terminal one.
    page.wait_for_timeout(400)
    run.release_terminal.set()
    _wait_settled(page, run)
    page.wait_for_timeout(250)
    return {"before": before, "pill": _pill(page)}


def _run_pinned_cell(page, gateway: StreamingGateway, index: int) -> dict:
    page.evaluate(
        """() => {
          if (typeof scrollToBottom === 'function') scrollToBottom();
        }"""
    )
    page.wait_for_timeout(150)
    _send_prompt(page, f"Stream a reply for the pinned case ({index}).")
    run = _wait_for_run(gateway, index)
    _wait_run_activity(page, run, timeout=30)
    # Control: stay pinned at the tail for the whole stream.
    page.evaluate(
        """() => {
          const c = document.getElementById('messages');
          c.scrollTop = c.scrollHeight;
        }"""
    )
    run.release_settle.set()
    if not run.final_prefix_ready.wait(timeout=15):
        raise AssertionError("Gateway did not emit the final-answer prefix")
    page.wait_for_timeout(400)
    run.release_terminal.set()
    _wait_settled(page, run)
    page.wait_for_timeout(250)
    return {"pill": _pill(page)}


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SETUP FAIL: playwright is not installed", file=sys.stderr)
        return 2

    state_tmp = tempfile.TemporaryDirectory(prefix="hermes-9429-stream-")
    state_dir = Path(state_tmp.name)
    agent_dir = state_dir / "no-agent"
    workspace_dir = state_dir / "workspace"
    agent_dir.mkdir()
    workspace_dir.mkdir()
    (agent_dir / "run_agent.py").write_text(
        '"""Empty agent stub for the Gateway-backed browser gate."""\n', encoding="utf-8"
    )

    gateway = StreamingGateway()
    gateway.start()

    env = os.environ.copy()
    for key in list(env):
        if key.endswith("_API_KEY"):
            env.pop(key, None)
    for key in (
        "API_SERVER_KEY",
        "HERMES_WEBUI_PASSWORD",
        "HERMES_WEBUI_EXTENSION_DIR",
        "HERMES_WEBUI_EXTENSION_MANIFEST",
    ):
        env.pop(key, None)
    env.update({
        "HERMES_WEBUI_HOST": "127.0.0.1",
        "HERMES_WEBUI_STATE_DIR": str(state_dir / "webui-state"),
        "HERMES_HOME": str(state_dir / "hermes-home"),
        "HERMES_BASE_HOME": str(state_dir / "hermes-home"),
        "HERMES_CONFIG_PATH": str(state_dir / "hermes-home" / "config.yaml"),
        "HERMES_WEBUI_SKIP_ONBOARDING": "1",
        "HERMES_WEBUI_AGENT_DIR": str(agent_dir),
        "HERMES_WEBUI_DEFAULT_WORKSPACE": str(workspace_dir),
        "HERMES_WEBUI_CHAT_BACKEND": "gateway",
        "HERMES_WEBUI_GATEWAY_BASE_URL": gateway.base_url,
        "HERMES_WEBUI_GATEWAY_USE_RUNS_API": "1",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    })

    proc = log = log_path = playwright = browser = page = None
    artifact_dir = None
    try:
        # #9429 review: CI uploads `lifecycle-artifacts` only, so a failure here
        # must write its server log inside that tree — a private /tmp path left
        # maintainers with no evidence. Local runs without the env keep a
        # throwaway temp dir (the sibling gates' pattern, e.g. #8228).
        artifact_env = str(os.environ.get("LIFECYCLE_ARTIFACT_DIR") or "").strip()
        artifact_dir = (
            Path(artifact_env) / "issue8839-stream-cue"
            if artifact_env
            else Path(tempfile.mkdtemp(prefix="hermes-9429-stream-artifacts-"))
        )
        artifact_dir.mkdir(parents=True, exist_ok=True)
        proc, log, log_path, base_url = _start_webui_server(ROOT, env, artifact_dir)
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        context = browser.new_context(
            base_url=base_url,
            viewport={"width": 390, "height": 844},
            has_touch=True,
            is_mobile=True,
        )
        page = context.new_page()
        errors = _capture_page_errors(page)
        page.goto(base_url + "/", wait_until="domcontentloaded")
        page.wait_for_selector("#msg", state="visible", timeout=20000)
        page.wait_for_function("() => typeof S !== 'undefined' && S._bootReady === true", timeout=20000)
        imported = page.evaluate(
            _IMPORT_AND_LOAD_JS, {"messages": _long_transcript_messages(), "lastText": LAST_TEXT}
        )
        if imported["rows"] < 120:
            print(f"FAIL import: expected 120 mounted rows, got {imported['rows']}", flush=True)
            return 1

        try:
            unpinned = _run_unpinned_cell(page, gateway, 0)
        except Exception:
            if log_path is not None and log_path.exists():
                print("---- server log (chat/gateway/error lines) ----", flush=True)
                for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    low = line.lower()
                    if any(k in low for k in ("chat/start", "gateway", "error", "traceback", "exception")):
                        print(line[:600], flush=True)
            raise
        print(json.dumps({"cell": "unpinned", **unpinned}, ensure_ascii=False), flush=True)
        pinned = _run_pinned_cell(page, gateway, 1)
        print(json.dumps({"cell": "pinned", **pinned}, ensure_ascii=False), flush=True)

        ok = True
        if errors:
            print(f"FAIL page errors: {errors}", flush=True)
            ok = False
        if unpinned["pill"]["virtualized"] is not False:
            print(
                f"FAIL unpinned: virtualization flag is {unpinned['pill']['virtualized']!r}, "
                "expected False",
                flush=True,
            )
            ok = False
        if unpinned["before"]["distance"] < 1300:
            print(
                f"FAIL unpinned: reader was {unpinned['before']['distance']}px from the bottom "
                "before the reply settled",
                flush=True,
            )
            ok = False
        if unpinned["pill"]["text"] != "New message":
            print(
                f"FAIL unpinned: settled reply under an away reader showed "
                f"{unpinned['pill']['text']!r} (distance {unpinned['pill']['distance']}px, "
                f"newMessageClass={unpinned['pill']['newMessageClass']})",
                flush=True,
            )
            ok = False
        if pinned["pill"]["text"] == "New message":
            print(
                f"FAIL pinned: pinned follower got 'New message' ({pinned['pill']})",
                flush=True,
            )
            ok = False
        if (pinned["pill"]["distance"] or 0) > 120:
            print(
                f"FAIL pinned: follower did not stay at the tail "
                f"(distance {pinned['pill']['distance']}px)",
                flush=True,
            )
            ok = False
        if not ok:
            return 1
        print("\nISSUE 9429 STREAM->SETTLE CUE GATE PASSED", flush=True)
        return 0
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass
        if browser is not None:
            browser.close()
        if playwright is not None:
            playwright.stop()
        _terminate_process(proc)
        if log is not None:
            log.close()
        gateway.close()
        if artifact_dir is not None:
            print(f"Artifacts: {artifact_dir}", file=sys.stderr)
        state_tmp.cleanup()


if __name__ == "__main__":
    sys.exit(main())
