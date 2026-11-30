"""#7687 re-gate — legacy writer envelopes keep their final-answer preview.

The round-3 re-gate found that the legacy ``## Prompt`` branch was deleted
when the framed-run rule landed, so unframed documents fall into the
fence-aware first-heading scan. Two real on-disk shapes hit that path:

* the Agent wrote ``## Prompt`` plus a response frame with **no prompt
  stamp** until ``00bbc5b64fc`` (2026-09-30);
* failed runs are never prompt-stamped at all
  (``cron/scheduler.py:_run_doc_header``).

Whenever such a document's prompt contains an unclosed fence or HTML
block, the scanner carries that prompt state across the writer's own
``## Response`` delimiter and returns the first 600 characters of
context instead of the answer — verified over real HTTP: master and
``25642a74098f`` display "Backup completed for 3 volumes" where the
pre-fix head shows prompt text with ``has_response_boundary=false``.

For these envelopes the writer's delimiter is authoritative, so the
boundary is the canonical ``## Response``, resolved without fence
tracking — the same rule the pre-``00bbc5b64fc`` reader used, and the
historical response-frame-only writer hits this path too. Framed
documents still go through frame validation first and never reach this
path, so a truncated or mismatched frame is still not promoted.

## Round-4 boundary rule (10-12 review, finding 1)

The delimiter is only unambiguous when the envelope carries EXACTLY ONE
canonical ``## Response`` heading. An answer may legitimately contain
its own ``## Response`` section (an output-format example, a skill
documenting its reply shape), and a prompt may quote one as well. With
more than one candidate the boundary is ambiguous, so the projection
does NOT guess: it keeps master's snippet and the raw-primary view
instead of promoting a guessed suffix, because a wrong guess makes the
preview worse than master. See
``test_ambiguous_multiple_response_headings_does_not_guess``.
"""
from __future__ import annotations

import textwrap

from api.cron_output_parser import parse_cron_output


def test_unclosed_prompt_fence_keeps_the_final_answer_preview():
    """The exact reproduction: a legacy ``## Prompt`` envelope whose prompt
    opens a fence it never closes must still project the writer's answer,
    not the prompt text."""
    text = textwrap.dedent(
        """\
        # Cron Job: backup

        ## Prompt

        Run the nightly volume backup. Sample config:

        ```json
        {"volumes": ["data", "media"]}

        ## Response

        Backup completed for 3 volumes.
        """
    )
    out = parse_cron_output(text)
    assert out.has_response_boundary is True, (
        "a legacy writer envelope must keep its response boundary"
    )
    assert out.response == "Backup completed for 3 volumes.", (
        f"the final-answer preview regressed to context: {out.response!r}"
    )


def test_unclosed_prompt_html_block_keeps_the_final_answer_preview():
    """Same shape with an unclosed HTML block instead of a fence — the
    ordered-tag walk must not swallow the writer's delimiter either."""
    text = textwrap.dedent(
        """\
        # Cron Job: backup

        ## Prompt

        Dump the status page snippet for the archive:

        <pre><code>
        status: ok

        ## Response

        Backup completed for 3 volumes.
        """
    )
    out = parse_cron_output(text)
    assert out.has_response_boundary is True
    assert out.response == "Backup completed for 3 volumes.", (
        f"the final-answer preview regressed to context: {out.response!r}"
    )


def test_ambiguous_multiple_response_headings_does_not_guess():
    """#7687 re-gate finding 1: an answer that contains its own
    ``## Response`` section makes the envelope boundary ambiguous.

    The prompt half may legitimately quote a literal ``## Response``
    (a skill documenting its output format), and the answer half may
    contain one too (an output-format example). With more than one
    candidate the envelope path must NOT guess a suffix: promoting the
    last candidate would cut the answer at the wrong line and make the
    preview WORSE than master, which is exactly what the 10-12 review
    reproduced.

    The document then falls through to the fence-aware unframed scan —
    but BOTH headings survive it (neither is inside a fence), so the scan
    has no evidence for which one is the writer's delimiter. Picking the
    first would be exactly the "guessed suffix" the review forbids: the
    projection stays raw-primary, while the collapsed snippet keeps
    master's first-heading preview so the row never previews worse.
    """
    text = textwrap.dedent(
        """\
        # Cron Job: report

        ## Prompt

        Emit the report. When a skill documents its format it may quote:

        ## Response

        <example answer placeholder>

        ## Response

        Real answer for 7 volumes.
        """
    )
    out = parse_cron_output(text)
    assert out.has_response_boundary is False, (
        "two unprotected candidates are ambiguous — the projection must not "
        f"promote a guessed suffix: {out.response!r}"
    )
    assert out.response == ""
    assert out.raw == text
    # Master's snippet cut at the FIRST response heading; keep that preview.
    from api.cron_output_parser import response_snippet

    assert response_snippet(text) == (
        "<example answer placeholder>\n\n## Response\n\nReal answer for 7 volumes."
    )


def test_framed_document_still_goes_through_frame_validation():
    """Control: a framed document must not silently take the legacy
    envelope path — its lengths remain the only authoritative boundary,
    and an invalid frame still fails closed."""
    text = textwrap.dedent(
        """\
        **Prompt Characters:** 10
        ## Prompt

        the prompt

        **Response Characters:** 10
        ## Response

        the answer
        """
    )
    out = parse_cron_output(text)
    assert out.has_response_boundary is True
    assert out.response == "the answer"

    # A truncated write whose length does not match must NOT be promoted
    # through either path.
    broken = textwrap.dedent(
        """\
        **Prompt Characters:** 10
        ## Prompt

        the prompt

        **Response Characters:** 99
        ## Response

        the answer
        """
    )
    out_broken = parse_cron_output(broken)
    assert out_broken.has_response_boundary is False, (
        "a frame whose length does not validate must stay raw-primary"
    )


def test_unframed_document_without_prompt_heading_is_untouched():
    """Control: a plain transcript with no ``## Prompt`` envelope keeps
    the conservative first-heading scan — the new branch must not widen
    what counts as a cron artifact."""
    text = textwrap.dedent(
        """\
        # Cron Job: adhoc

        Some preamble the user pasted.

        ## Response

        first heading wins here.
        """
    )
    out = parse_cron_output(text)
    assert out.has_response_boundary is True
    assert out.response == "first heading wins here.", (
        f"an unframed document without the envelope changed behavior: {out.response!r}"
    )
