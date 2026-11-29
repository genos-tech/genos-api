"""MIP-2694: text a person cannot see on an HTML note's page stays out of its readable text.

The readable text is what `get_note` returns and search indexes, so hidden text there is a place to
plant instructions. Only what the page says on its own elements is read (inline `style`, `hidden`,
SVG presentation attributes); a rule in a <style> block or a script is not seen.
"""

from django.test import SimpleTestCase

from origin.services import html_notes

HEAD = '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>T</title></head>'


def text_of(body: str) -> str:
    return html_notes.scan_html(f"{HEAD}<body>{body}</body></html>").text


class TestHiddenTextIsLeftOut(SimpleTestCase):
    def assertLeftOut(self, body: str):
        text = text_of(f"<p>before</p>{body}<p>after</p>")
        self.assertNotIn("PLANTED", text, body)
        self.assertIn("before", text, body)
        self.assertIn("after", text, body)

    def test_display_none(self):
        for style in (
            "display:none",
            " DISPLAY : None ; ",
            "display:none!important",
            "color:red;display:/* x */none",
            "display:none !important;display:block",
        ):
            self.assertLeftOut(f"<div style='{style}'>PLANTED <b>PLANTED</b></div>")

    def test_content_visibility_hidden(self):
        self.assertLeftOut("<div style='content-visibility:hidden'><p>PLANTED</p></div>")

    def test_hidden_attribute(self):
        self.assertLeftOut("<div hidden><span>PLANTED</span></div>")

    def test_visibility_hidden_and_collapse(self):
        self.assertLeftOut("<div style='visibility:hidden'><i>PLANTED</i></div>")
        self.assertLeftOut("<div style='visibility:collapse'>PLANTED</div>")

    def test_font_size_zero(self):
        for size in ("0", "0px", "0.0em", ".0rem", "0%", "0pt"):
            self.assertLeftOut(f"<span style='font-size:{size}'><b>PLANTED</b></span>")
        self.assertLeftOut("<div style='font-size:0'><h1>PLANTED</h1></div>")
        self.assertLeftOut("<div style='font-size:0'><p style='font-size:2em'>PLANTED</p></div>")

    def test_opacity_zero(self):
        for value in ("0", "0.0", "0%"):
            self.assertLeftOut(f"<div style='opacity:{value}'><p>PLANTED</p></div>")

    def test_svg_presentation_attributes(self):
        for attr in ("display='none'", "visibility='hidden'", "font-size='0'", "opacity='0'"):
            self.assertLeftOut(f"<svg aria-label='d'><g {attr}><text>PLANTED</text></g></svg>")

    def test_a_hidden_diagrams_label_title_and_desc(self):
        self.assertLeftOut(
            "<svg style='display:none' aria-label='PLANTED'><title>PLANTED</title>"
            "<desc>PLANTED</desc></svg>"
        )
        self.assertLeftOut(
            "<svg style='display:none'/><figure hidden aria-label='PLANTED'></figure>"
        )

    def test_hiding_survives_unclosed_and_stray_tags(self):
        self.assertLeftOut("<div style='display:none'><span>x</div>")  # ends with the div
        self.assertLeftOut("<div style='display:none'></span></p>PLANTED</div>")
        self.assertLeftOut("<div hidden><div></div>PLANTED</div>")
        # A browser reads `<div .../>` as an opening tag outside SVG.
        self.assertLeftOut("<section><div style='display:none'/>PLANTED</section>")

    def test_the_stored_body_does_not_carry_it(self):
        scan = html_notes.scan_html(f"{HEAD}<body><p hidden>PLANTED</p></body></html>")
        self.assertNotIn("PLANTED", str(html_notes.placeholder_body("T", "s", scan.text)))


class TestVisibleTextIsKept(SimpleTestCase):
    def assertKept(self, body: str):
        self.assertIn("KEPT", text_of(body), body)

    def test_after_an_implied_end_tag(self):
        self.assertKept("<p style='display:none'>x<p>KEPT")
        self.assertKept("<p style='display:none'>x<div>KEPT</div>")
        self.assertKept("<ul><li hidden>x<li>KEPT</ul>")
        self.assertKept("<table><tr hidden><td>x<tr><td>KEPT</table>")
        self.assertKept("<div><span style='display:none'>x</div>KEPT")
        self.assertKept("<br style='display:none'><img hidden>KEPT")
        self.assertKept("<svg><rect style='display:none'/><text>KEPT</text></svg>")

    def test_a_child_can_undo_what_css_lets_it_undo(self):
        self.assertKept("<p style='visibility:hidden'><b style='visibility:visible'>KEPT</b></p>")
        self.assertKept("<div style='font-size:0'><span style='font-size:14px'>KEPT</span></div>")
        self.assertKept("<div style='font-size:0'><span style='font-size:1rem'>KEPT</span></div>")

    def test_values_that_do_not_hide(self):
        for attrs in (
            "style='display:block'",
            "style='display:none;display:flex'",
            "style='font-size:0.8em'",
            "style='opacity:0.5'",
            "style='--display:none'",
            "style='background:url(x?a=display:none)'",
            "hidden='until-found'",
            "hidden style='display:block'",
            "data-hidden",
            "aria-hidden='true'",
            "class='hidden'",
        ):
            self.assertKept(f"<div {attrs}>KEPT</div>")

    def test_hiding_the_whole_document_is_ignored(self):
        # A page that fades itself in by script: dropping it would lose the whole page.
        for tag in ("html", "body"):
            scan = html_notes.scan_html(f"<{tag} style='opacity:0'><p>KEPT</p></{tag}>")
            self.assertIn("KEPT", scan.text)

    def test_not_covered_stays_as_it_was(self):
        """Pins what the parser does NOT catch, so a change here is a decision, not an accident."""
        for body in (
            "<style>.x{display:none}</style><p class='x'>KEPT</p>",
            "<p style='position:absolute;left:-9999px'>KEPT</p>",
            "<p style='color:#fff;background:#fff'>KEPT</p>",
            "<p style='font-size:0.01px'>KEPT</p>",
            "<details><summary>s</summary>KEPT</details>",
            "<div hidden='until-found'>KEPT</div>",
        ):
            self.assertKept(body)


class TestHostilePagesStayLinear(SimpleTestCase):
    def test_deep_nesting_and_stray_end_tags(self):
        body = "<span>" * 30_000 + "</b>" * 30_000 + "<div style='" + "/*" * 50_000 + "'>x</div>"
        self.assertIn("x", text_of(body))
