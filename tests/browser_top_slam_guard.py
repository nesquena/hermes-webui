#!/usr/bin/env python3
"""Real-DOM stale-anchor comparison, not a replay of a private user session.

Import a disposable transcript into the real WebUI, capture its real top anchor,
move the reader into history, then deliberately reuse that stale anchor. No
geometry APIs or scroll writers are mocked. Compare the pre-fix ui.js with the
candidate in desktop, narrow and touch-enabled Chromium contexts. A normal
above-viewport growth control also exercises the browser's native anchor layer.
Touch emulation is not physical Android/iOS verification.

The child server runs from this checkout, whose boot script fire-and-forget
POSTs /api/updates/check; that handler runs ``git fetch origin --tags --force``
in the checkout, and a worktree shares refs with the operator's real checkout.
The gate therefore pins ``check_for_updates: false`` in its disposable settings
file (the handler then answers ``{"disabled": true}`` without touching Git) and
fails the run if any page still requests the endpoint.

Usage: python tests/browser_top_slam_guard.py --baseline-ref <pre-fix-commit> \
    --artifacts <directory>
Requires Playwright and its Chromium browser, like the other browser gates.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

if __package__:
    from ._browser_child_env import browser_child_env
else:
    from _browser_child_env import browser_child_env

if __package__:
    from .browser_conversation_lifecycle import _start_webui_server, _terminate_process
    from .browser_virtual_transcript_anchor import _IMPORT_AND_LOAD_JS, _long_transcript_messages, LAST_TEXT
else:
    from browser_conversation_lifecycle import _start_webui_server, _terminate_process
    from browser_virtual_transcript_anchor import _IMPORT_AND_LOAD_JS, _long_transcript_messages, LAST_TEXT


SETUP = """async () => {
  window._autoScrollFollow = false;
  window._virtualizeTranscript = false;
  renderMessages({preserveScroll:false});
  await new Promise(r=>setTimeout(r,600));
  _messageUserUnpinned = true;
  _scrollPinned = false;
  const c = document.getElementById('messages');
  c.scrollTop = 0;
  await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
  const anchor = _captureMessageViewportAnchor();
  if (!anchor) throw new Error('no real viewport anchor');
  window.__topSlamOldAnchor = anchor;
  c.scrollTop = Math.round((c.scrollHeight-c.clientHeight)*0.5);
  _messageUserUnpinned = true;
  _scrollPinned = false;
  await new Promise(r=>setTimeout(r,300));
  // Retain the stale row identity/offset but refresh actual container height:
  // isolate the top-landing guard from the older touch/content-growth veto.
  anchor.scrollHeightAtCapture = c.scrollHeight;
  return {top:c.scrollTop, height:c.scrollHeight, client:c.clientHeight,
    anchor, follow:window._autoScrollFollow, native:getComputedStyle(c).overflowAnchor,
    coarse:matchMedia('(pointer:coarse)').matches, ua:navigator.userAgent};
}"""
RESTORE = """async () => {
  const c = document.getElementById('messages');
  const before = c.scrollTop;
  const restored = _restoreMessageViewportAnchor(window.__topSlamOldAnchor, 0);
  await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
  return {before,after:c.scrollTop,restored};
}"""
GROWTH_CONTROL = """async () => {
  const c = document.getElementById('messages');
  c.scrollTop = Math.round((c.scrollHeight-c.clientHeight)*0.5);
  await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
  const anchor = _captureMessageViewportAnchor();
  const row = Array.from(c.querySelectorAll('[data-message-anchor-key]'))
    .find(el=>el.dataset.messageAnchorKey===anchor.key);
  if (!row) throw new Error('growth control anchor missing');
  const before = row.getBoundingClientRect().top;
  const grower = Array.from(c.querySelectorAll('[data-msg-idx]'))
    .find(el=>el.getClientRects().length && el.getBoundingClientRect().bottom<c.getBoundingClientRect().top-50);
  if (!grower) throw new Error('growth control needs a laid-out row above viewport');
  const snapshot = _captureMessageScrollSnapshot();
  const oldHeight = grower.getBoundingClientRect().height;
  grower.style.minHeight = (oldHeight+120)+'px';
  void c.offsetHeight;
  _restoreMessageScrollSnapshotSameFrame(snapshot);
  await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
  return {before,after:row.getBoundingClientRect().top,
    growth:grower.getBoundingClientRect().height-oldHeight,top:c.scrollTop};
}"""


def main() -> int:
    from playwright.sync_api import sync_playwright

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-ref', required=True)
    parser.add_argument('--artifacts', type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    artifacts = args.artifacts.resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    baseline = subprocess.check_output(['git', 'show', f'{args.baseline_ref}:static/ui.js'], cwd=root)
    candidate = (root / 'static/ui.js').read_bytes()
    report = {'baseline_ref':args.baseline_ref,
              'candidate_commit':subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip(),
              'baseline_ui_sha256':hashlib.sha256(baseline).hexdigest(),
              'candidate_ui_sha256':hashlib.sha256(candidate).hexdigest(),
              'scope':'Controlled stale captured anchor, real WebUI/DOM/CSS; touch is Chromium emulation, not a physical device.',
              'cases':[]}
    proc = log = None
    try:
        with tempfile.TemporaryDirectory(prefix='top-slam-browser-') as tmp:
            state = Path(tmp)
            agent = state / 'no-agent'
            agent.mkdir()
            (agent / 'run_agent.py').write_text('"""No inference in browser gate."""\n')
            env = browser_child_env(state, extra={
                'HERMES_WEBUI_HOST':'127.0.0.1',
                'HERMES_WEBUI_AGENT_DIR':str(agent),
                'HERMES_WEBUI_SKIP_ONBOARDING':'1',
                'HOME':str(state / 'os-home'),
            })
            # Don't inherit the invoking Hermes Python dependency graph.
            env.pop('PYTHONPATH', None)
            env.pop('PYTHONHOME', None)
            # Pin the boot's fire-and-forget update check OFF. Its handler runs
            # `git fetch origin --tags --force` in the checkout this server runs
            # from; a worktree shares refs with the operator's real checkout, so
            # that write would land outside the disposable state. With the pin,
            # the handler answers {"disabled": true} without touching Git. The
            # tripwire below fails the run if a page requests the endpoint anyway.
            settings_file = Path(env['HERMES_WEBUI_SETTINGS_FILE'])
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text(json.dumps({'check_for_updates': False}), encoding='utf-8')
            update_check_requests = []
            proc, log, _, base = _start_webui_server(root, env, artifacts)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=['--no-sandbox','--disable-dev-shm-usage'])
                try:
                    for label, size, touch in [('desktop',{'width':1440,'height':1000},False),
                                               ('narrow',{'width':390,'height':844},False),
                                               ('mobile',{'width':390,'height':844},True)]:
                        for version, source in [('before',baseline),('after',candidate)]:
                            context = browser.new_context(viewport=size, has_touch=touch,
                                                          is_mobile=touch, service_workers='block')
                            try:
                                context.route('**/static/ui.js*', lambda route, request, data=source: route.fulfill(
                                    status=200,content_type='application/javascript',body=data))
                                page = context.new_page()
                                # Tripwire: if the boot's update check fires anyway, its
                                # handler would run `git fetch` in this checkout (see the
                                # settings pin above). Record it and fail the run.
                                page.on('request', lambda request, bucket=update_check_requests:
                                    bucket.append(request.url) if '/api/updates/check' in request.url else None)
                                errors = []
                                page.on('pageerror', lambda error, bucket=errors: bucket.append(str(error)))
                                page.goto(base,wait_until='domcontentloaded')
                                page.wait_for_selector('#msg',state='visible')
                                page.wait_for_function("typeof window._autoScrollFollow==='boolean'")
                                page.evaluate(_IMPORT_AND_LOAD_JS,{'messages':_long_transcript_messages(),'lastText':LAST_TEXT})
                                setup = page.evaluate(SETUP)
                                assert setup['follow'] is False and setup['top']>1000, setup
                                page.screenshot(path=str(artifacts/f'{label}-{version}-reader.png'))
                                result = page.evaluate(RESTORE)
                                page.screenshot(path=str(artifacts/f'{label}-{version}.png'))
                                print(json.dumps({'viewport':label,'version':version,'setup':setup,'result':result}),flush=True)
                                if version=='before':
                                    assert result['after']<=2 and result['restored'] is True,result
                                else:
                                    assert abs(result['after']-result['before'])<=2 and result['restored'] is False,result
                                growth = page.evaluate(GROWTH_CONTROL)
                                assert growth['growth']>=119 and abs(growth['after']-growth['before'])<=3,growth
                                assert not errors,errors
                                case={'viewport':label,'version':version,'setup':setup,'stale_restore':result,'growth_control':growth}
                                report['cases'].append(case)
                                print(json.dumps(case),flush=True)
                            finally:
                                context.close()
                finally:
                    browser.close()
            # The settings pin above keeps the boot update check from firing;
            # if it fired anyway the handler would run `git fetch` in this
            # checkout, so treat any recorded request as a hard failure.
            assert not update_check_requests, (
                'boot update check reached the server despite the settings pin: '
                f'{update_check_requests}')
    finally:
        _terminate_process(proc)
        if log is not None:
            log.close()
        (artifacts/'results.json').write_text(json.dumps(report,indent=2)+'\n')
    print('TOP-SLAM BROWSER COMPARISON PASSED',flush=True)
    return 0


if __name__=='__main__':
    raise SystemExit(main())
