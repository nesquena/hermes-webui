"""Regressions for the #6285 gate: visible text survives, processing stays bounded.

Both families drive ``api.shares._public_share_payload`` — the production
consumer of a stored share snapshot — so this file also runs unchanged against
frozen master, where that symbol exists and the stored content is returned as
it was written.

1. Content fidelity. A Markdown link or image whose destination is a local
   ``file://`` URL must keep its visible label: that label is the text the
   public page shows, so dropping it is lost user content. Frozen master keeps
   the whole reference; this branch's sanitizer replaces the destination with
   the shared placeholder and has to leave the label in front of it. Removing
   the destination itself is pinned by the earlier specs of this PR, so these
   assertions only require that the visible text is not lost.
2. Processing cost. The consumer must stay near-linear for the families the
   gate reported: many ``MEDIA:`` tokens, many unterminated ``<pre>``
   openers, and the unclosed ``\\[`` / ``\\(`` math siblings.
   Frozen master does no per-token work here, so the same budget
   passes there; a super-linear sanitizer exceeds it.

The cost cases compare two sizes. A linear pass multiplies the elapsed time by
roughly the size factor, while the reported shapes multiplied it by the square.
"""

from __future__ import annotations

import time

import pytest

from api.shares import _public_share_payload


def _published(text: str) -> str:
    """Run one message through the production public-share consumer."""
    payload = {"messages": [{"role": "assistant", "content": text}]}
    return _public_share_payload(payload)["messages"][0]["content"]


# ── 1. Visible label text must survive ───────────────────────────────────────


@pytest.mark.parametrize(
    "raw, label",
    [
        ("[the file](file:///tmp/shot.png)", "the file"),
        ("see [the build log](file:///tmp/build.txt) now", "the build log"),
        ("- [release notes](file:///tmp/notes.txt)", "release notes"),
        ("> [quoted file](file:///tmp/q.txt)", "quoted file"),
        ("| [cell file](file:///tmp/c.txt) |", "cell file"),
        ("[**bold label**](file:///tmp/b.txt)", "bold label"),
        ("[label with `code`](file:///tmp/d.txt)", "label with `code`"),
    ],
)
def test_link_label_survives_the_public_payload(raw, label):
    out = _published(raw)
    assert label in out, out


@pytest.mark.parametrize(
    "raw, alt",
    [
        ("![annotated chart](file:///tmp/chart.png)", "annotated chart"),
        ("![my shot](file:///tmp/my shot.png)", "my shot"),
        ("![multi\nline](file:///tmp/a\nb.png)", "multi"),
        ("before ![alt text](file:///tmp/x.png) after", "alt text"),
    ],
)
def test_image_alt_survives_the_public_payload(raw, alt):
    out = _published(raw)
    assert alt in out, out


def test_two_references_keep_both_labels():
    out = _published(
        "first [alpha file](file:///tmp/a.png) then [beta file](file:///tmp/b.png)"
    )
    assert "alpha file" in out, out
    assert "beta file" in out, out


# ── 2. Controls: unchanged shapes stay unchanged ─────────────────────────────


@pytest.mark.parametrize(
    "raw",
    [
        "plain prose with no references",
        "```\nfile:///tmp/shot.png\n```",
        "run `file:///tmp/shot.png` now",
        "<pre>file:///tmp/shot.png</pre>",
        "$file:///tmp/shot.png$",
    ],
)
def test_controls_are_unchanged(raw):
    assert _published(raw) == raw


def test_unterminated_pre_opener_keeps_its_trailing_prose():
    """No closer means no code block: the prose after the opener must survive."""
    out = _published("<pre>not a block file:///tmp/a.png tail")
    assert "not a block" in out, out
    assert "tail" in out, out


# ── 3. Processing cost stays linear for the two reported families ────────────

# Resolution floor: frozen master answers these inputs in microseconds, which is
# noise on a wall clock. The floor keeps the budget meaningful there while the
# reported shapes (hundreds of milliseconds at 4x) still blow through it.
_FLOOR_SECONDS = 0.002


def _best_of(text: str, reps: int = 3) -> float:
    best = float("inf")
    for _ in range(reps):
        start = time.perf_counter()
        _published(text)
        best = min(best, time.perf_counter() - start)
    return best


def _growth(family, small_n: int, large_n: int) -> tuple[float, float, float]:
    small = _best_of(family(small_n))
    large = _best_of(family(large_n))
    return small, large, large / max(small, _FLOOR_SECONDS)


def _media_family(n: int) -> str:
    return "".join(f"MEDIA:/tmp/file{i}.png " for i in range(n))


def _unclosed_pre_family(n: int) -> str:
    return '<pre class="note">' * n

def _unclosed_bracket_family(n: int) -> str:
    return "\\[ " * n


def _unclosed_paren_family(n: int) -> str:
    return "\\( " * n


def _closed_then_unclosed_bracket_family(n: int) -> str:
    return "\\[ok\\] " + "\\[ " * n


@pytest.mark.parametrize(
    "family, small_n, large_n, factor, budget",
    [
        # 12000 -> 48000 tokens is 4x the work in a linear pass.
        (_media_family, 12000, 48000, 4.0, 8.0),
        # 1000 -> 4000 unclosed openers is also 4x the work.
        (_unclosed_pre_family, 1000, 4000, 4.0, 8.0),
        # The unclosed math siblings reported in the r5 review: each opener
        # used to rescan the tail, so 4x input cost ~20x time.
        (_unclosed_bracket_family, 500, 2000, 4.0, 8.0),
        (_unclosed_paren_family, 500, 2000, 4.0, 8.0),
        (_closed_then_unclosed_bracket_family, 500, 2000, 4.0, 8.0),
    ],
    ids=[
        "media-tokens",
        "unclosed-pre-openers",
        "unclosed-bracket-openers",
        "unclosed-paren-openers",
        "closed-then-unclosed-bracket-openers",
    ],
)
def test_reported_growth_families_stay_near_linear(family, small_n, large_n, factor, budget):
    small, large, ratio = _growth(family, small_n, large_n)
    assert ratio < budget, (
        f"{large_n} took {large * 1000:.1f} ms against {small * 1000:.1f} ms for {small_n}: "
        f"{ratio:.1f}x for {factor:.0f}x the input (budget {budget:.1f}x)"
    )
