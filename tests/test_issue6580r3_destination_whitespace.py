"""#6580 round 3 — ordinary Markdown destination preservation across composition.

Gate certificate (2026-12-15T18:54:15Z) reproduced a destination regression that
the three-title-forms repair introduced on top of the widened destination class
(`[^)\r\n]+?`):

1. CommonMark allows whitespace between the destination (or its title) and the
   closing parenthesis. With the widened class that whitespace is captured into
   the destination and percent-encoded, so ``[doc](https://example.com/a )``
   emits ``href="https://example.com/a%20"`` instead of the bare destination,
   and ``[doc](https://example.com/a "t" )`` folds the whole title into the URL.
2. A backslash-escaped quote inside a title ends the title arm early, so the
   remainder of the title is captured as the destination.

Every case in ``TestDestinationPreservedAcrossComposition`` asserts only the
destination: the set of ``href``/``src`` attributes the real ``renderMd()``
emits must be exactly ``[expected]``. That contract holds on frozen master,
fails on the integration head, and holds again after the repair.

``TestTitleFormsWithWhitespace`` keeps the intended fixes' contract: the title
text stays visible and the bare destination is kept.
"""
from __future__ import annotations

import html as html_lib
import re
import unittest

from tests.test_issue6580_quoted_media_port import _render

_ATTR = re.compile(r'(?:href|src)="([^"]*)"')


def _destinations(out: str) -> list[str]:
    return [html_lib.unescape(value) for value in _ATTR.findall(out)]


URL = "https://example.com/a"
IMG = "https://example.com/i.png"


class TestDestinationPreservedAcrossComposition(unittest.TestCase):
    """Destination set is exactly the bare URL (frozen-master contract)."""

    def _assert_destination(self, markdown: str, expected: str) -> str:
        out = _render(markdown)
        self.assertEqual(
            _destinations(out),
            [expected],
            f"destination must stay {expected!r} for {markdown!r}: {out!r}",
        )
        return out

    # -- links: whitespace before the closing parenthesis --------------------
    def test_link_trailing_space(self):
        self._assert_destination(f"[doc]({URL} )", URL)

    def test_link_two_trailing_spaces(self):
        self._assert_destination(f"[doc]({URL}  )", URL)

    def test_link_trailing_tab(self):
        self._assert_destination(f"[doc]({URL}\t)", URL)

    def test_link_trailing_space_with_prose(self):
        out = self._assert_destination(f"see [doc]({URL} ) tail", URL)
        self.assertIn("tail", out)

    # -- links: whitespace after a quoted / single / parenthesised title ----
    def test_link_double_quoted_title_trailing_space(self):
        self._assert_destination(f'[doc]({URL} "t" )', URL)

    def test_link_single_quoted_title_trailing_space(self):
        self._assert_destination(f"[doc]({URL} 't' )", URL)

    def test_link_parenthesised_title_trailing_space(self):
        self._assert_destination(f"[doc]({URL} (t) )", URL)

    # -- links: escaped delimiters inside a title ---------------------------
    def test_link_double_quoted_title_escaped_quote(self):
        self._assert_destination(f'[doc]({URL} "t \\"q\\"")', URL)

    def test_link_single_quoted_title_escaped_quote(self):
        self._assert_destination(f"[doc]({URL} 't \\'q\\'')", URL)

    # -- images: whitespace before the closing parenthesis ------------------
    def test_image_trailing_space(self):
        self._assert_destination(f"![alt]({IMG} )", IMG)

    def test_image_two_trailing_spaces(self):
        self._assert_destination(f"![alt]({IMG}  )", IMG)

    def test_image_trailing_tab(self):
        self._assert_destination(f"![alt]({IMG}\t)", IMG)

    # -- composition: list item, table cell and blockquote paths ------------
    def test_link_trailing_space_in_list_item(self):
        self._assert_destination(f"- item [doc]({URL} )", URL)

    def test_link_trailing_space_in_table_cell(self):
        self._assert_destination(f"| a |\n|---|\n| [doc]({URL} ) |", URL)

    def test_link_trailing_space_in_blockquote(self):
        self._assert_destination(f"> [doc]({URL} )", URL)

    def test_link_titled_trailing_space_in_list_item(self):
        self._assert_destination(f"- item [doc]({URL} \"t\" )", URL)

    def test_image_trailing_space_in_list_item(self):
        self._assert_destination(f"- item ![alt]({IMG} )", IMG)

    def test_image_trailing_space_in_table_cell(self):
        self._assert_destination(f"| a |\n|---|\n| ![alt]({IMG} ) |", IMG)

    def test_image_trailing_space_in_blockquote(self):
        self._assert_destination(f"> ![alt]({IMG} )", IMG)


class TestTitleFormsWithWhitespace(unittest.TestCase):
    """The intended title fixes still hold with CommonMark whitespace."""

    def _assert_bare_destination_and_title(self, markdown: str, expected: str, title: str) -> None:
        out = _render(markdown)
        self.assertEqual(_destinations(out), [expected], f"bare destination expected for {markdown!r}: {out!r}")
        self.assertIn(title, out, f"title text must stay visible for {markdown!r}: {out!r}")

    def test_double_quoted_title_with_trailing_space(self):
        self._assert_bare_destination_and_title(f'[doc]({URL} "the title" )', URL, "the title")

    def test_single_quoted_title_with_trailing_space(self):
        self._assert_bare_destination_and_title(f"[doc]({URL} 'the title' )", URL, "the title")

    def test_parenthesised_title_with_trailing_space(self):
        self._assert_bare_destination_and_title(f"[doc]({URL} (the title) )", URL, "the title")

    def test_image_parenthesised_title_with_trailing_space(self):
        self._assert_bare_destination_and_title(f"![alt]({IMG} (the title) )", IMG, "the title")

    def test_destination_with_space_keeps_encoding_once(self):
        out = _render("[doc](https://example.com/my file.txt )")
        self.assertEqual(_destinations(out), ["https://example.com/my%20file.txt"], out)

    def test_quoted_media_with_space_still_renders_media(self):
        out = _render('MEDIA:"/tmp/my screenshot.png" done')
        self.assertIn("api/media?path=%2Ftmp%2Fmy%20screenshot.png", out)
        self.assertNotIn("MEDIA:", out)


if __name__ == "__main__":
    unittest.main()
