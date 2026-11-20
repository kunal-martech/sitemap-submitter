"""Tests for the sitemap submitter. Run: python3 -m unittest discover -s tests -v
Everything runs against local fake websites and a fake Search Console; nothing real is contacted."""
import gzip
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="sitemap-test-")
os.environ["SITEMAP_DATA"] = TMP
os.environ["SITEMAP_RETRY_WAIT"] = "0"
sys.path.insert(0, ROOT)


def serve(handler_fn):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _go(self):
            status, headers, body = handler_fn(self)
            if isinstance(body, str):
                body = body.encode()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_PUT = do_POST = _go

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}"


def urlset(base, n, lastmod="2026-11-01"):
    items = "".join(f"<url><loc>{base}/p{i}</loc><lastmod>{lastmod}</lastmod></url>" for i in range(n))
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>'


def site(routes):
    """A fake website. routes: path -> (status, body) or callable(base) -> (status, body)."""
    holder = {}

    def h(req):
        r = routes.get(urlsplit(req.path).path)
        if r is None:
            return 404, {}, "not found"
        if callable(r):
            r = r(holder["base"])
        status, body = r[0], r[1]
        ctype = "text/plain" if req.path.endswith(".txt") else ("text/html" if "<html" in str(body)[:50] else "application/xml")
        return status, {"Content-Type": ctype}, body

    holder["base"] = serve(h)
    return holder["base"]


import sitemap_submitter as S  # noqa: E402


class Parsing(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(S.parse_sitemap(urlset("https://a.com", 3).encode())["kind"], "urlset")
        idx = b'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>https://a.com/s1.xml</loc><lastmod>2026-10-01</lastmod></sitemap></sitemapindex>'
        p = S.parse_sitemap(idx)
        self.assertEqual((p["kind"], p["children"], p["newest"]), ("index", ["https://a.com/s1.xml"], "2026-10-01"))
        self.assertEqual(S.parse_sitemap(b"https://a.com/1\nhttps://a.com/2\n")["kind"], "text")
        self.assertIn("web page", S.parse_sitemap(b"<!doctype html><html><body>404</body></html>")["problem"])
        self.assertIn("valid XML", S.parse_sitemap(b"<urlset><url><loc>x</url>")["problem"])
        self.assertIn("unexpected root", S.parse_sitemap(b"<foo/>")["problem"])
        self.assertIn("entity", S.parse_sitemap(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><urlset/>')["problem"])

    def test_site_root(self):
        self.assertEqual(S.site_root("Example.com"), ("https://example.com", "example.com"))
        self.assertEqual(S.site_root("https://www.example.com/blog/"), ("https://www.example.com", "example.com"))
        with self.assertRaises(S.SetupError):
            S.site_root("not a site")

    def test_fingerprint_changes_with_pages_and_lastmod(self):
        a = {"url_list": ["https://a.com/1", "https://a.com/2"], "newest": "2026-11-01"}
        b = {"url_list": ["https://a.com/2", "https://a.com/1"], "newest": "2026-11-01"}
        c = {"url_list": ["https://a.com/1", "https://a.com/3"], "newest": "2026-11-01"}
        d = {"url_list": ["https://a.com/1", "https://a.com/2"], "newest": "2026-11-02"}
        self.assertEqual(S.fingerprint(a), S.fingerprint(b))
        self.assertNotEqual(S.fingerprint(a), S.fingerprint(c))
        self.assertNotEqual(S.fingerprint(a), S.fingerprint(d))

    def test_property_choice(self):
        entries = [{"siteUrl": "https://example.com/", "permissionLevel": "siteRestrictedUser"},
                   {"siteUrl": "sc-domain:example.com", "permissionLevel": "siteOwner"},
                   {"siteUrl": "sc-domain:other.com", "permissionLevel": "siteOwner"}]
        self.assertEqual(S.pick_property(entries, "https://www.example.com", "example.com")["siteUrl"], "sc-domain:example.com")
        self.assertIsNone(S.pick_property(entries, "https://nope.org", "nope.org"))
        self.assertTrue(S.property_covers("sc-domain:example.com", "https://blog.example.com/sitemap.xml"))
        self.assertFalse(S.property_covers("https://example.com/", "https://www.example.com/sitemap.xml"))
        self.assertFalse(S.property_covers("sc-domain:example.com", "https://notexample.com/s.xml"))


class Discovery(unittest.TestCase):
    def test_declared_index_children_and_unique_pages(self):
        base = site({
            "/robots.txt": lambda b: (200, f"User-agent: *\nSitemap: {b}/sitemap_index.xml\nSitemap: {b}/posts.xml\n"),
            "/sitemap_index.xml": lambda b: (200, f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>{b}/posts.xml</loc></sitemap><sitemap><loc>{b}/empty.xml</loc></sitemap></sitemapindex>'),
            "/posts.xml": lambda b: (200, urlset(b, 5)),
            "/empty.xml": lambda b: (200, '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>'),
        })
        r = S.discover(base)
        self.assertEqual(r["pages"], 5)                         # posts.xml counted once
        self.assertTrue(r["robots_lists_sitemap"])
        self.assertEqual(r["problems"], [])
        self.assertTrue(any("empty" in w for w in r["warnings"]))
        self.assertEqual(sum("empty" in w for w in r["warnings"]), 1)   # reported once

    def test_fallback_locations_and_robots_note(self):
        base = site({"/sitemap_index.xml": lambda b: (200, urlset(b, 2))})
        r = S.discover(base)
        self.assertEqual(r["pages"], 2)
        self.assertTrue(any("robots.txt does not list" in w for w in r["warnings"]))

    def test_no_sitemap_and_broken_declared_sitemap(self):
        self.assertTrue(any("no sitemap found" in p for p in S.discover(site({"/": (200, "<html>hi</html>")}))["problems"]))
        base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/gone.xml\n")})
        self.assertTrue(any("HTTP 404" in p for p in S.discover(base)["problems"]))
        html = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/s.xml\n"), "/s.xml": (200, "<!doctype html><html>oops</html>")})
        self.assertTrue(any("web page" in p for p in S.discover(html)["problems"]))

    def test_gzip_and_redirect_note(self):
        def h(req):
            if req.path == "/robots.txt":
                return 200, {"Content-Type": "text/plain"}, f"Sitemap: {base['b']}/old.xml\n"
            if req.path == "/old.xml":
                return 301, {"Location": base["b"] + "/s.xml.gz"}, ""
            if req.path == "/s.xml.gz":
                return 200, {"Content-Type": "application/gzip"}, gzip.compress(urlset(base["b"], 4).encode())
            return 404, {}, ""
        base = {}
        base["b"] = serve(h)
        r = S.discover(base["b"])
        self.assertEqual(r["pages"], 4)
        self.assertTrue(any("redirects to" in w for w in r["warnings"]))

    def test_one_server_error_is_retried(self):
        calls = {"n": 0}

        def flaky(b):
            calls["n"] += 1
            return (522, "origin timeout") if calls["n"] == 1 else (200, urlset(b, 3))
        base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/s.xml\n"), "/s.xml": flaky})
        r = S.discover(base)
        self.assertEqual((r["problems"], r["pages"]), ([], 3))

    def test_unreachable_site(self):
        r = S.discover("http://127.0.0.1:1")
        self.assertTrue(r["problems"])


class GoogleFlow(unittest.TestCase):
    """Fake Search Console: records submissions and serves the sitemap list."""

    def setUp(self):
        self.submitted, self.listed, self.perm = [], {}, "siteOwner"
        test = self

        def api(req):
            path = unquote(urlsplit(req.path).path)
            if req.command == "POST" and path == "/token":
                return 200, {"Content-Type": "application/json"}, json.dumps({"access_token": "t", "expires_in": 3600})
            if req.headers.get("Authorization") != "Bearer t":
                return 401, {}, json.dumps({"error": {"message": "no token"}})
            if path == "/sites":
                return 200, {"Content-Type": "application/json"}, json.dumps({"siteEntry": [{"siteUrl": test.prop, "permissionLevel": test.perm}]})
            if path.endswith("/sitemaps") and req.command == "GET":
                return 200, {"Content-Type": "application/json"}, json.dumps({"sitemap": list(test.listed.values())})
            if "/sitemaps/" in path and req.command == "PUT":
                if test.perm == "siteRestrictedUser":
                    return 403, {}, json.dumps({"error": {"message": "forbidden"}})
                sm = path.split("/sitemaps/", 1)[1]
                test.submitted.append(sm)
                test.listed[sm] = {"path": sm, "lastSubmitted": "2026-11-20T10:00:00Z", "isPending": True,
                                   "errors": "0", "warnings": "0", "contents": [{"type": "web", "submitted": "3"}]}
                return 204, {}, ""
            return 404, {}, "{}"

        self.api = serve(api)
        S.API, S.TOKEN_URL = self.api, self.api + "/token"
        S.save_private(S.TOKEN_FILE, {"client_id": "c", "client_secret": "s", "refresh_token": "r"})
        if os.path.exists(S.STATE_FILE):
            os.remove(S.STATE_FILE)
        self.pages = {"n": 3}
        self.base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/sitemap.xml\n"),
                          "/sitemap.xml": lambda b: (200, urlset(b, self.pages["n"]))})
        self.prop = self.base + "/"

    def test_submits_new_then_only_when_changed(self):
        r = S.run([self.base])[0]
        self.assertEqual(self.submitted, [self.base + "/sitemap.xml"])
        self.assertEqual(r["google"]["submitted"][0]["why"], "new to Google")
        S.run([self.base])
        self.assertEqual(len(self.submitted), 1)                 # unchanged: not sent again
        self.pages["n"] = 4
        r = S.run([self.base])[0]
        self.assertEqual(len(self.submitted), 2)
        self.assertIn("changed", r["google"]["submitted"][0]["why"])
        S.run([self.base], force=True)
        self.assertEqual(len(self.submitted), 3)

    def test_dry_run_sends_nothing(self):
        r = S.run([self.base], dry_run=True)[0]
        self.assertEqual(self.submitted, [])
        self.assertIn("dry run", r["google"]["submitted"][0]["why"])
        self.assertFalse(os.path.exists(S.STATE_FILE))

    def test_restricted_access_is_explained(self):
        self.perm = "siteRestrictedUser"
        r = S.run([self.base])[0]
        self.assertEqual(self.submitted, [])
        self.assertTrue(any("cannot submit" in e for e in r["google"]["errors"]))

    def test_site_without_property(self):
        self.prop = "sc-domain:someone-else.com"
        r = S.run([self.base])[0]
        self.assertTrue(any("no Search Console property" in e for e in r["google"]["errors"]))

    def test_broken_sitemap_is_not_submitted(self):
        base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/s.xml\n"), "/s.xml": (200, "<!doctype html><html>x</html>")})
        self.prop = base + "/"
        r = S.run([base])[0]
        self.assertEqual(self.submitted, [])
        self.assertTrue(r["google"]["skipped"])

    def test_report_and_exit_codes(self):
        sites_file = os.path.join(TMP, "sites.txt")
        with open(sites_file, "w") as f:
            f.write(f"# clients\n{self.base}  # note\n{self.base}\n")
        self.assertEqual(S.read_sites(sites_file), [self.base])
        self.assertEqual(S.main(["run", "--sites", sites_file]), 0)
        self.assertEqual(S.main(["bogus"]), 2)
        self.assertEqual(S.main(["run", "--site"]), 2)
        self.assertEqual(S.main(["run", "--unknown"]), 2)
        self.assertTrue(any(n.endswith(".txt") for n in os.listdir(S.REPORTS)))


class Setup(unittest.TestCase):
    def test_client_file_errors_are_plain(self):
        bad = os.path.join(TMP, "bad.json")
        with open(bad, "w") as f:
            json.dump({"web": {"client_id": "x"}}, f)
        with self.assertRaises(S.SetupError) as e:
            S.load_client(bad)
        self.assertIn("Desktop app", str(e.exception))
        with self.assertRaises(S.SetupError):
            S.load_client(os.path.join(TMP, "missing.json"))

    def test_token_file_is_private(self):
        S.save_private(os.path.join(TMP, "t.json"), {"a": 1})
        self.assertEqual(os.stat(os.path.join(TMP, "t.json")).st_mode & 0o777, 0o600)

    def test_not_signed_in(self):
        old = S.TOKEN_FILE
        S.TOKEN_FILE = os.path.join(TMP, "none.json")
        try:
            self.assertEqual(S.main(["sites"]), 2)
        finally:
            S.TOKEN_FILE = old


if __name__ == "__main__":
    unittest.main()
