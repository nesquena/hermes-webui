"""Regression tests: a reasoning segment's first chunk must not paint alone.

Providers stream reasoning in small chunks, and the first chunk after a segment
boundary (a `tool` event, an `interim_assistant` event, or the turn's own start)
is frequently only 1-2 characters — "用户", "列表", "行。", "家". The live
Thinking card was painted from whatever `liveReasoningText` held at the first
render after that boundary, so a 1-2 character opener rendered as a Thinking
card containing a single character. Users read that as a broken/truncated card.

The fix defers the segment's FIRST paint while the accumulated text is shorter
than a threshold, keeping `_reasoningRenderPending` armed so the next chunk
(usually <0.3s later) carries the real text in. Two invariants matter:

1. The guard applies only to the segment's first paint. Once a card holds real
   text, later short chunks must append normally — otherwise the live card
   would stall.
2. A genuinely short segment must not be swallowed when the turn ends before a
   second chunk arrives, hence the `_streamFinalized` escape.

These are static source assertions (the frontend has no unit harness for the
stream closure); they pin the guard's shape so a later edit cannot silently
delete it.
"""

import pathlib
import re

REPO = pathlib.Path(__file__).parent.parent
MIN_CHARS = 6


def read(rel):
    return (REPO / rel).read_text(encoding='utf-8')


def _flush_fn_body():
    """Extract _flushPendingReasoningRender's body."""
    src = read('static/messages.js')
    start = src.find('function _flushPendingReasoningRender()')
    assert start >= 0, "_flushPendingReasoningRender not found"
    end = src.find('\n  function ', start + 1)
    assert end > start, "could not bound _flushPendingReasoningRender"
    return src[start:end]


def _listener_body(event_name):
    """Extract a source.addEventListener('<event_name>' ...) listener body."""
    src = read('static/messages.js')
    marker = "source.addEventListener('%s'" % event_name
    start = src.find(marker)
    assert start >= 0, "%s listener not found" % event_name
    # The listener ends at the next addEventListener for a different event.
    nxt = src.find("source.addEventListener('", start + len(marker))
    assert nxt > start, "could not bound %s listener" % event_name
    return src[start:nxt]


class TestSegmentFirstPaintGuard:
    def test_guard_exists_and_threshold_is_declared(self):
        body = _flush_fn_body()
        assert '_reasoningSegmentPainted' in body, (
            "the segment-first-paint guard must gate the first render of a "
            "reasoning segment"
        )
        assert '_REASONING_FRAGMENT_MIN_CHARS' in body, (
            "the guard must compare against the shared fragment threshold"
        )

    def test_threshold_constant_is_defined_once(self):
        src = read('static/messages.js')
        assert src.count('const _REASONING_FRAGMENT_MIN_CHARS=') == 1, (
            "the fragment threshold must be declared exactly once"
        )
        m = re.search(r'const _REASONING_FRAGMENT_MIN_CHARS\s*=\s*(\d+)', src)
        assert m, "threshold constant must be a numeric literal"
        assert int(m.group(1)) == MIN_CHARS, (
            "observed segment openers are 1-2 chars; keep the threshold above "
            "them (expected %d)" % MIN_CHARS
        )

    def test_guard_defers_by_rearming_pending_flag(self):
        body = _flush_fn_body()
        # Deferral must re-arm _reasoningRenderPending and return early, so the
        # next chunk still renders through the same path.
        guard = body.split('if(!_reasoningSegmentPainted', 1)
        assert len(guard) == 2, "guard condition not found"
        guarded = guard[1].split('}', 1)[0]
        assert '_reasoningRenderPending=true' in guarded.replace(' ', ''), (
            "a deferred fragment must keep the render pending so the next "
            "chunk paints"
        )
        assert 'return' in guarded, "a deferred fragment must not paint"

    def test_guard_covers_only_the_first_paint(self):
        body = _flush_fn_body()
        # After the guard, the flag flips so later short chunks append.
        after = body.split('if(!_reasoningSegmentPainted', 1)[1]
        assert '_reasoningSegmentPainted=true' in after, (
            "the flag must be set once the segment paints, so later short "
            "chunks append instead of being deferred forever"
        )

    def test_finalized_stream_escapes_the_guard(self):
        body = _flush_fn_body()
        cond = body.split('if(!_reasoningSegmentPainted', 1)[1].split('{', 1)[0]
        assert '_streamFinalized' in cond, (
            "a genuinely short segment must still paint when the turn ends "
            "before a second chunk arrives"
        )


class TestSegmentBoundariesResetTheGuard:
    """Every boundary that clears liveReasoningText must also reset the
    painted flag, or the next segment's opener would be judged against the
    previous segment's paint state."""

    def test_tool_listener_resets_guard(self):
        body = _listener_body('tool')
        assert '_reasoningSegmentPainted=false' in body, (
            "the tool listener clears liveReasoningText and must re-arm the "
            "short-fragment guard for the next segment"
        )

    def test_interim_assistant_listener_resets_guard(self):
        body = _listener_body('interim_assistant')
        assert '_reasoningSegmentPainted=false' in body, (
            "the interim_assistant listener clears liveReasoningText and must "
            "re-arm the short-fragment guard for the next segment"
        )

    def test_reset_count_matches_live_reasoning_reset_count(self):
        """Guard resets and liveReasoningText clears must stay paired."""
        src = read('static/messages.js')
        clears = src.count("liveReasoningText=''")
        resets = src.count('_reasoningSegmentPainted=false')
        # One extra reset is the declaration (`let _reasoningSegmentPainted=false`).
        assert resets == clears + 1, (
            "expected one guard reset per liveReasoningText clear plus the "
            "declaration; got %d resets vs %d clears" % (resets, clears)
        )
