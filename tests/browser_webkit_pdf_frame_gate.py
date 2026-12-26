#!/usr/bin/env python3
"""Browser-level reproduction for #9412 (Safari/WebKit blank PDF preview).

Chromium cannot catch this regression class: its PDF viewer is a
MimeHandlerView, not a plugin, so a sandboxed preview renders fine there.
The gate is WebKit-specific: a CSP `sandbox` directive sets
SandboxFlag::Plugins, and WebKit refuses the PDF plugin inside the iframe.

This script serves the same PDF twice, differing only in the enforcing CSP:

  /sandbox.pdf  ->  Content-Security-Policy: sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox
  /frame.pdf    ->  Content-Security-Policy: frame-ancestors 'self'

and loads each in an iframe. Under WebKit, the sandbox variant must stay
about:blank (plugin refused) and the framing variant must navigate to the
PDF URL (plugin instantiated). Expected results are inverted under Chromium,
where both variants navigate.

Usage:
    python tests/browser_webkit_pdf_frame_gate.py [--engine webkit|chromium]

Requires: pip install playwright && playwright install webkit chromium
"""

from __future__ import annotations

import argparse
import http.server
import socketserver
import threading

PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)

PARENT = b"""<!doctype html><meta charset="utf-8"><body>
<script>
window.report = (id, ok) => fetch("/result?" + id + "=" + (ok ? "ok" : "fail"));
</script>
<iframe id="sandboxed" src="/sandbox.pdf"></iframe>
<iframe id="framed" src="/frame.pdf"></iframe>
"""

VARIANTS = {
    "/sandbox.pdf": "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox",
    "/frame.pdf": "frame-ancestors 'self'",
}
RESULTS: dict[str, bool] = {}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/parent.html":
            body = PARENT
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
        elif self.path in VARIANTS:
            body = PDF
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Security-Policy", VARIANTS[self.path])
        elif self.path.startswith("/result"):
            name, verdict = self.path[len("/result?") :].split("=")
            RESULTS[name] = verdict == "ok"
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
        else:
            self.send_response(404)
            return
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


PARENT_PROBE = """(() => {
  const out = {};
  for (const id of ["sandboxed", "framed"]) {
    const frame = document.getElementById(id);
    const doc = frame.contentDocument;
    // A failed subframe navigation keeps the initial about:blank document.
    // A loaded PDF hands the frame over to the PDF plugin: contentDocument
    // becomes the plugin document (or is retained with the PDF URL).
    out[id] = frame.contentWindow.location.href;
  }
  return out;
})()"""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", default="webkit", choices=("webkit", "chromium"))
    parser.add_argument("--port", type=int, default=8790)
    args = parser.parse_args()

    from playwright.sync_api import sync_playwright

    server = socketserver.TCPServer(("127.0.0.1", args.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{args.port}"

    with sync_playwright() as p:
        browser = p[args.engine].launch()
        try:
            page = browser.new_page()
            page.goto(f"{base}/parent.html")
            page.wait_for_timeout(1500)
            locations = page.evaluate(PARENT_PROBE)
        finally:
            browser.close()
    server.shutdown()

    sandboxed_ok = "/sandbox.pdf" in locations["sandboxed"]
    framed_ok = "/frame.pdf" in locations["framed"]
    if args.engine == "webkit":
        # WebKit: sandbox variant must fail (blank preview), framing must load.
        passed = (not sandboxed_ok) and framed_ok
    else:
        # Chromium: both variants load; this run just proves the harness.
        passed = sandboxed_ok and framed_ok

    print(f"[{args.engine}] sandbox variant navigated: {sandboxed_ok} (expected "
          f"{'load' if args.engine != 'webkit' else 'refuse'})")
    print(f"[{args.engine}] framing variant navigated: {framed_ok}")
    print(f"RESULT: {'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
