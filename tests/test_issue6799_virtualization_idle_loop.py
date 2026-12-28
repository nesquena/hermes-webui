"""Regression coverage for the settled-transcript virtualization loop (#6799)."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
MESSAGES_JS = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")


def _scroll_listener_body() -> str:
    start = UI_JS.index("el.addEventListener('scroll',()=>{")
    end = UI_JS.index("  },{passive:true});", start)
    return UI_JS[start:end]


def test_programmatic_scroll_cannot_schedule_virtualized_rerender():
    listener = _scroll_listener_body()

    # The guard now lets genuine reader scroll intent through even when the
    # programmatic latch is fresh (detach-vibration fix); pure programmatic
    # writes are still swallowed.
    guard_pos = listener.index("if(_freshProgrammaticScrollActive() && !_recentMessageWheelIntent()")
    schedule_pos = listener.index("_scheduleMessageVirtualizedRender();")

    assert guard_pos < schedule_pos


def test_settled_full_window_is_restored_to_default_after_render():
    assert "function _restoreMessageRenderWindowAfterSettledRender()" in UI_JS
    restore_fn = UI_JS[UI_JS.index("function _restoreMessageRenderWindowAfterSettledRender()"):]
    assert "_messageRenderWindowSize=MESSAGE_RENDER_WINDOW_DEFAULT;" in restore_fn

    # #8989 keeps terminal renders bounded. Both terminal paths paint first and
    # then restore the default window; neither expands to the full transcript.
    done = MESSAGES_JS[MESSAGES_JS.index("source.addEventListener('done'"):]
    done_render = done.index("renderMessages({preserveScroll:true});")
    done_restore = done.index("_restoreMessageRenderWindowAfterSettledRender();")
    assert done_render < done_restore
    assert "_messageRenderWindowSize=Math.max(" not in done[:done_restore]

    recovery = MESSAGES_JS[MESSAGES_JS.index("source.addEventListener('stream_end'"):]
    recovery_render = recovery.index("renderMessages({preserveScroll:true});")
    recovery_restore = recovery.index("_restoreMessageRenderWindowAfterSettledRender();")
    assert recovery_render < recovery_restore
    assert "_messageRenderWindowSize=Math.max(" not in recovery[:recovery_restore]
