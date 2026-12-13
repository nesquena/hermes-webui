"""Regression tests: a boundary-created reasoning segment must not paint a
1-2 character fragment on its own.

Providers stream reasoning in small chunks. Both segment boundaries — the `tool`
listener and the `interim_assistant` listener — clear `liveReasoningText` to
close the current Thinking card. The provider's very first reasoning chunk
*after* that boundary is frequently only 1-2 characters, because reasoning
arrives split on token boundaries. The live card was painted from whatever
`liveReasoningText` held at the first render after the boundary, so a 1-2
character opener rendered as a Thinking card containing a single character.
Users read that as a broken/truncated card.

The fix defers a BOUNDARY segment's first paint while the accumulated text is
shorter than a threshold, keeping `_reasoningRenderPending` armed so the next
chunk (usually <0.3s later) carries the real text in. Three invariants matter:

1. Only boundary segments are guarded. The turn's own first segment must paint
   immediately — #5720 pins that contract, and it is not the reported symptom.
2. Once a boundary segment has painted, later short chunks append normally.
   The guard must never stall a card that already holds text.
3. A genuinely short segment must not be swallowed when the turn ends before a
   second chunk arrives, hence the `_streamFinalized` escape.

These are static source assertions (the frontend has no unit harness for the
stream closure); they pin the guard's shape so a later edit cannot silently
delete or over-widen it. The behavioural proof lives in
tests/test_issue5720_reasoning_owner.py, which drives the real closure via node.
"""

import pathlib
import re

REPO = pathlib.Path(__file__).parent.parent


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
    nxt = src.find("source.addEventListener('", start + len(marker))
    assert nxt > start, "could not bound %s listener" % event_name
    return src[start:nxt]


class TestBoundaryFirstPaintGuard:
    def test_guard_is_gated_on_boundary_segment(self):
        body = _flush_fn_body()
        cond = body.split('if(', 1)[1].split('{', 1)[0]
        # The guard must key off the boundary flag, not off "any segment" or a
        # length-only test: a length-only guard also swallows the turn's own
        # first segment, which #5720 requires to paint immediately.
        assert '_reasoningBoundarySegment' in cond, (
            "the guard must apply only to boundary-created segments"
        )

    def test_guard_compares_against_shared_threshold(self):
        body = _flush_fn_body()
        cond = body.split('if(', 1)[1].split('{', 1)[0]
        assert '_REASONING_FRAGMENT_MIN_CHARS' in cond, (
            "the guard must compare against the shared fragment threshold"
        )

    def test_threshold_constant_is_defined_once_and_stays_small(self):
        src = read('static/messages.js')
        assert src.count('const _REASONING_FRAGMENT_MIN_CHARS=') == 1, (
            "the fragment threshold must be declared exactly once"
        )
        m = re.search(r'const _REASONING_FRAGMENT_MIN_CHARS\s*=\s*(\d+)', src)
        assert m, "threshold constant must be a numeric literal"
        # Observed post-boundary fragments are 1-2 chars. The threshold must sit
        # above them but below a short-but-real opener ("Plan" is 4 chars) so
        # that real openers still paint.
        assert 3 <= int(m.group(1)) <= 4, (
            "threshold must separate 1-2 char fragments from real openers "
            "(3-4); got %s" % m.group(1)
        )

    def test_guard_defers_by_rearming_pending_flag(self):
        body = _flush_fn_body()
        guarded = body.split('_reasoningBoundarySegment', 1)[1].split('}', 1)[0]
        assert '_reasoningRenderPending=true' in guarded.replace(' ', ''), (
            "a deferred fragment must keep the render pending so the next "
            "chunk paints"
        )
        assert 'return' in guarded, "a deferred fragment must not paint"

    def test_guard_clears_once_the_segment_paints(self):
        body = _flush_fn_body()
        after = body.split('_reasoningBoundarySegment', 1)[1]
        # After the guard, the flag must be cleared so later short chunks append
        # instead of being deferred forever.
        assert '_reasoningBoundarySegment=false' in after, (
            "the boundary flag must clear once the segment paints, so later "
            "short chunks append instead of stalling the card"
        )

    def test_finalized_stream_escapes_the_guard(self):
        body = _flush_fn_body()
        cond = body.split('if(', 1)[1].split('{', 1)[0]
        assert '_streamFinalized' in cond, (
            "a genuinely short segment must still paint when the turn ends "
            "before a second chunk arrives"
        )

    def test_turn_start_is_not_a_boundary(self):
        """The flag is declared false, so the turn's own first segment paints
        immediately (#5720)."""
        src = read('static/messages.js')
        m = re.search(r'let _reasoningBoundarySegment\s*=\s*(\w+)', src)
        assert m, "_reasoningBoundarySegment declaration not found"
        assert m.group(1) == 'false', (
            "the turn's first segment must not be guarded; the flag must "
            "start false"
        )


class TestSegmentBoundariesArmTheGuard:
    """Every boundary that clears liveReasoningText must arm the guard, or the
    next segment's 1-2 char opener would paint again."""

    def test_tool_listener_arms_guard(self):
        body = _listener_body('tool')
        assert '_reasoningBoundarySegment=true' in body, (
            "the tool listener clears liveReasoningText and must arm the "
            "fragment guard for the next segment"
        )

    def test_interim_assistant_listener_arms_guard(self):
        body = _listener_body('interim_assistant')
        assert '_reasoningBoundarySegment=true' in body, (
            "the interim_assistant listener clears liveReasoningText and must "
            "arm the fragment guard for the next segment"
        )

    def test_arm_count_matches_live_reasoning_reset_count(self):
        """Guard arms and liveReasoningText clears must stay paired."""
        src = read('static/messages.js')
        clears = src.count("liveReasoningText=''")
        arms = src.count('_reasoningBoundarySegment=true')
        assert arms == clears, (
            "expected one guard arm per liveReasoningText clear; got %d arms "
            "vs %d clears" % (arms, clears)
        )
