"""Settlement-merge steer dedup regression (api/streaming.py).

Writer 2 of the double-persist defect: _merge_display_messages_after_agent_result
re-appends an already-displayed steer. The `seen` gate only knows identities from
previous_display, which can be a windowed subset that does not carry an earlier
steer, so each settle re-appends the same steer. Observed in session
9661b053f890: 'steer test' landed 8x (idx1073 original + seven id=None copies) and
'when I create just one steer, it will not delete.' landed 8x.

Fix: a post-merge dedup keeps the first occurrence of each distinct steer row.
These tests drive the REAL merge function, not a Python mirror.
"""
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent.resolve()
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from api.streaming import _merge_display_messages_after_agent_result


def _steer(text, ts):
    return {'role': 'user', 'content': text, 'display_kind': 'steer', 'timestamp': ts}


def _steer_rows(merged):
    return [m for m in merged if m.get('role') == 'user' and m.get('display_kind') == 'steer']


def _merge(previous_display, result_messages, msg_text):
    return _merge_display_messages_after_agent_result(
        previous_display, [], result_messages, msg_text, source='webui',
    )


def _merge_with_deleted(previous_display, result_messages, msg_text, deleted_steers):
    return _merge_display_messages_after_agent_result(
        previous_display, [], result_messages, msg_text, source='webui',
        deleted_steers=deleted_steers,
    )


class TestSteerMergeDedup:
    def test_accumulated_steers_collapse_to_one(self):
        # The real bug shape: previous_display carries eight copies of the same
        # steer (accumulated across settles); the merge must collapse them to one.
        previous_display = [_steer('steer test', 100.0)] * 8 + [
            {'role': 'assistant', 'content': 'answer', 'timestamp': 101.0}
        ]
        merged = _merge(
            previous_display,
            [{'role': 'assistant', 'content': 'next', 'timestamp': 102.0}],
            'prompt',
        )
        assert len(_steer_rows(merged)) == 1, _steer_rows(merged)

    def test_steers_repeated_in_result_messages_land_once(self):
        previous_display = [{'role': 'user', 'content': 'prompt', 'timestamp': 50.0}]
        result_messages = [_steer('steer test', 100.0)] * 3
        merged = _merge(previous_display, result_messages, 'prompt')
        assert len(_steer_rows(merged)) == 1, _steer_rows(merged)

    def test_distinct_steers_are_all_preserved(self):
        previous_display = []
        result_messages = [
            _steer('steer one', 100.0),
            _steer('steer two', 101.0),
            _steer('steer three', 102.0),
        ]
        merged = _merge(previous_display, result_messages, 'prompt')
        assert len(_steer_rows(merged)) == 3, _steer_rows(merged)

    def test_oob_marker_steers_are_deduped_too(self):
        # Steers persisted with the OOB marker and display_kind=None must dedup too.
        def oob(ts):
            return {'role': 'user', 'content': '[OUT-OF-BAND USER MESSAGE] steer test', 'timestamp': ts}

        previous_display = [oob(100.0)] * 4 + [
            {'role': 'assistant', 'content': 'a', 'timestamp': 101.0}
        ]
        merged = _merge(
            previous_display,
            [{'role': 'assistant', 'content': 'b', 'timestamp': 102.0}],
            'prompt',
        )
        rows = [
            m for m in merged
            if m.get('role') == 'user' and '[OUT-OF-BAND USER MESSAGE' in str(m.get('content'))
        ]
        assert len(rows) == 1, rows

    def test_deleted_steer_is_dropped_from_merge(self):
        # A steer the user deleted (recorded in session.deleted_steers) must not be
        # re-appended by the settlement merge, even though the AI's context still
        # carries it. Both the previous_display copy and the result_messages copy
        # are dropped.
        previous_display = [_steer('steer test', 100.0)]
        result_messages = [_steer('steer test', 100.0)]
        merged = _merge_with_deleted(
            previous_display, result_messages, 'prompt', ['steer test'],
        )
        assert len(_steer_rows(merged)) == 0, _steer_rows(merged)

    def test_deleted_oob_marker_steer_is_dropped(self):
        # The delete-steer endpoint strips the [OUT-OF-BAND ...] frame when it
        # records the identity. A display_kind=None steer carrying the full frame
        # must normalize to the same key so the merge drops it too (this is the
        # OOB-marker normalization mismatch the merge fix addresses).
        oob = {
            'role': 'user',
            'content': '[OUT-OF-BAND USER MESSAGE] steer test [/OUT-OF-BAND USER MESSAGE]',
            'timestamp': 100.0,
        }
        previous_display = [oob]
        result_messages = [oob]
        merged = _merge_with_deleted(
            previous_display, result_messages, 'prompt', ['steer test'],
        )
        rows = [
            m for m in merged
            if m.get('role') == 'user' and '[OUT-OF-BAND USER MESSAGE' in str(m.get('content'))
        ]
        assert len(rows) == 0, rows

    def test_undeleted_steers_preserved_when_deleted_steers_present(self):
        # Only the deleted steer is dropped; a different steer survives.
        previous_display = [_steer('keep me', 100.0), _steer('drop me', 101.0)]
        result_messages = []
        merged = _merge_with_deleted(
            previous_display, result_messages, 'prompt', ['drop me'],
        )
        texts = [m.get('content') for m in _steer_rows(merged)]
        assert 'keep me' in texts, texts
        assert 'drop me' not in texts, texts