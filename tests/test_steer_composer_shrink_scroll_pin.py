"""Browser regressions for pinned readers across steer composer reflow."""
import json
from pathlib import Path

from tests.test_steer_transient_order import _SETUP, _emit, steer_browser, steer_page

ROOT = Path(__file__).resolve().parents[1]
BOOT_JS = (ROOT / "static" / "boot.js").read_text(encoding="utf-8")


def _composer_observer_source() -> str:
    """Extract the real composer ResizeObserver installed by boot.js."""
    marker = BOOT_JS.index("// #5514/#5515:")
    start = BOOT_JS.index("(()=>{", marker)
    end = BOOT_JS.index("// Track IME composition", start)
    return BOOT_JS[start:end]


def _prepare_long_transcript(page, *, with_pending: bool):
    """Install the real page, a long transcript, and the real composer observer."""
    steer_text = "STEER TEXT " + "long steer " * 180
    if with_pending:
        pending = "[{id:'1',text:" + json.dumps(steer_text) + ",sessionId:'probe',streamId:'stream-probe'}]"
    else:
        pending = "[]"
    setup = _SETUP.replace(
        "window._steerPending=[{id:'steer-1',text:'STEER TEXT',sessionId:'probe'}];",
        "window._steerPending=" + pending + ";",
    )
    assert setup != _SETUP, "steer fixture setup drifted"
    page.evaluate(setup)
    page.evaluate(
        """() => {
          S.messages = Array.from({length: 36}, (_, i) => ({
            role: i % 2 ? 'assistant' : 'user',
            content: ('message ' + i + ' ' + 'scroll-pin-regression '.repeat(8)),
            timestamp: i + 1,
          }));
          renderMessages({preserveScroll:true});
          _renderPendingSteerArea();
        }"""
    )
    page.evaluate(_composer_observer_source())
    page.wait_for_timeout(100)
    return steer_text


def _set_reader_state(page, *, pinned: bool):
    page.evaluate(
        """(pinned) => {
          const el = $('messages');
          window._autoScrollFollow = true;
          _scrollPinned = pinned;
          _messageUserUnpinned = !pinned;
          el.scrollTop = pinned ? el.scrollHeight - el.clientHeight : 0;
          _lastScrollTop = el.scrollTop;
          _lastMessageClientHeight = el.clientHeight;
        }""",
        pinned,
    )
    page.wait_for_timeout(100)


def _reader_state(page):
    return page.evaluate(
        """() => {
          const el = $('messages');
          return {
            composerHeight: $('composerWrap').offsetHeight,
            clientHeight: el.clientHeight,
            scrollHeight: el.scrollHeight,
            top: el.scrollTop,
            bottomDistance: el.scrollHeight - el.scrollTop - el.clientHeight,
            pinned: _scrollPinned,
            unpinned: _messageUserUnpinned,
            pendingArea: !!document.getElementById('steerPendingArea'),
            inlineSteers: document.querySelectorAll('.steer-inline-box').length,
            savedSteers: S.messages.filter(m => m.display_kind === 'steer').length,
          };
        }"""
    )


def _deliver_steer(page, steer_text):
    steer_id = page.evaluate(
        """() => {
          const entry = window._steerPending.find(s => s.sessionId === 'probe' && !s.permanent);
          return entry ? entry.id : '1';
        }"""
    )
    _emit(
        page,
        "steer_delivered",
        {
            "text": steer_text,
            "session_id": "probe",
            "stream_id": "stream-probe",
            "phase": "drain",
            "steer_id": steer_id,
        },
    )


def test_pinned_reader_stays_at_tail_when_adding_a_steer_grows_composer(steer_page):
    page = steer_page
    steer_text = _prepare_long_transcript(page, with_pending=False)
    _set_reader_state(page, pinned=True)
    before = _reader_state(page)
    assert before["pendingArea"] is False, before
    assert before["bottomDistance"] <= 1, before

    page.evaluate(
        """(text) => {
          $('msg').value = text;
          autoResize();
        }""",
        steer_text,
    )
    page.wait_for_timeout(100)
    page.evaluate(
        """(text) => {
          // Busy steer send: clear/resize the input first, then optimistically
          // add the pending row. This is the full composer mutation sequence.
          $('msg').value = '';
          autoResize();
          _showSteerIndicator(text, {
            freshSend:true, sessionId:'probe', streamId:'stream-probe'
          });
        }""",
        steer_text,
    )
    page.wait_for_timeout(2500)
    after = _reader_state(page)
    assert after["composerHeight"] > before["composerHeight"], (before, after)
    assert after["pendingArea"] is True, after
    assert after["bottomDistance"] <= 1, (before, after)
    assert after["pinned"] is True and after["unpinned"] is False, (before, after)


def test_pinned_reader_stays_at_tail_at_steer_delivery_boundary(steer_page):
    page = steer_page
    steer_text = _prepare_long_transcript(page, with_pending=True)
    _set_reader_state(page, pinned=True)
    before = _reader_state(page)
    assert before["pendingArea"] is True, before
    assert before["bottomDistance"] <= 1, before
    assert before["pinned"] is True and before["unpinned"] is False, before

    _deliver_steer(page, steer_text)
    # Allow promotion and later pending-row/badge shrink to settle. A later
    # done-event settle is deliberately not used to mask the bug.
    page.wait_for_timeout(2500)
    after = _reader_state(page)
    assert after["composerHeight"] < before["composerHeight"], (before, after)
    assert after["savedSteers"] == 1, after
    assert after["inlineSteers"] == 1, after
    assert after["bottomDistance"] <= 1, (before, after)
    assert after["pinned"] is True and after["unpinned"] is False, (before, after)


def test_unpinned_reader_is_not_yanked_by_steer_reflow(steer_page):
    page = steer_page
    steer_text = _prepare_long_transcript(page, with_pending=True)
    _set_reader_state(page, pinned=False)
    before = _reader_state(page)
    assert before["top"] == 0 and before["unpinned"] is True, before

    _deliver_steer(page, steer_text)
    page.wait_for_timeout(2500)
    after = _reader_state(page)
    assert after["savedSteers"] == 1 and after["inlineSteers"] == 1, after
    assert after["top"] == before["top"], (before, after)
    assert after["pinned"] is False and after["unpinned"] is True, (before, after)


def test_pinned_reader_stays_at_tail_when_steer_grows_transcript_without_composer_resize(steer_page):
    page = steer_page
    steer_text = _prepare_long_transcript(page, with_pending=False)
    _set_reader_state(page, pinned=True)
    before = _reader_state(page)
    assert before["pendingArea"] is False and before["bottomDistance"] <= 1, before

    _deliver_steer(page, steer_text)
    page.wait_for_timeout(2500)
    after = _reader_state(page)
    assert after["composerHeight"] == before["composerHeight"], (before, after)
    assert after["savedSteers"] == 1 and after["inlineSteers"] == 1, after
    assert after["bottomDistance"] <= 1, (before, after)
    assert after["pinned"] is True and after["unpinned"] is False, (before, after)


def test_reader_who_scrolls_away_after_delivery_keeps_position(steer_page):
    page = steer_page
    steer_text = _prepare_long_transcript(page, with_pending=False)
    _set_reader_state(page, pinned=True)
    _deliver_steer(page, steer_text)
    page.evaluate(
        """() => {
          const el = $('messages');
          el.scrollTop = 0;
          _scrollPinned = false;
          _messageUserUnpinned = true;
          if (typeof _captureMessageScrollInputTail === 'function') {
            _captureMessageScrollInputTail(el);
          }
        }"""
    )
    page.wait_for_timeout(2500)
    after = _reader_state(page)
    assert after["savedSteers"] == 1 and after["inlineSteers"] == 1, after
    assert after["top"] == 0, after
    assert after["pinned"] is False and after["unpinned"] is True, after
