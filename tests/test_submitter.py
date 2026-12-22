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
os.environ["SITEMAP_NO_NOTIFY"] = "1"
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

        do_GET = do_PUT = do_POST = do_DELETE = _go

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
        self.assertEqual((p["kind"], p["children"]), ("index", ["https://a.com/s1.xml"]))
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
        a = {"url_list": ["https://a.com/1", "https://a.com/2"], "lastmods": {"https://a.com/1": "2026-11-01"}}
        b = {"url_list": ["https://a.com/2", "https://a.com/1"], "lastmods": {"https://a.com/1": "2026-11-01"}}
        c = {"url_list": ["https://a.com/1", "https://a.com/3"], "lastmods": {"https://a.com/1": "2026-11-01"}}
        d = {"url_list": ["https://a.com/1", "https://a.com/2"], "lastmods": {"https://a.com/1": "2026-11-02"}}
        self.assertEqual(S.fingerprint(a), S.fingerprint(b))
        self.assertNotEqual(S.fingerprint(a), S.fingerprint(c))
        self.assertNotEqual(S.fingerprint(a), S.fingerprint(d))

    def test_property_choice(self):
        entries = [{"siteUrl": "https://example.com/", "permissionLevel": "siteRestrictedUser"},
                   {"siteUrl": "sc-domain:example.com", "permissionLevel": "siteOwner"},
                   {"siteUrl": "sc-domain:other.com", "permissionLevel": "siteOwner"}]
        self.assertEqual(S.property_for(entries, "https://www.example.com/sitemap.xml")["siteUrl"], "sc-domain:example.com")
        self.assertIsNone(S.property_for(entries, "https://nope.org/sitemap.xml"))
        both = [{"siteUrl": "https://example-agency.com/", "permissionLevel": "siteOwner"},
                {"siteUrl": "https://www.example-agency.com/", "permissionLevel": "siteFullUser"}]
        self.assertEqual(S.property_for(both, "https://www.example-agency.com/sitemap.xml")["siteUrl"], "https://www.example-agency.com/")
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
        self.submitted, self.listed, self.perm, self.removed, self.inspected = [], {}, "siteOwner", [], []
        test = self

        def api(req):
            path = unquote(urlsplit(req.path).path)
            if req.command == "POST" and path == "/token":
                return 200, {"Content-Type": "application/json"}, json.dumps({"access_token": "t", "expires_in": 3600})
            if req.headers.get("Authorization") != "Bearer t":
                return 401, {}, json.dumps({"error": {"message": "no token"}})
            if path == "/sites":
                return 200, {"Content-Type": "application/json"}, json.dumps({"siteEntry": [{"siteUrl": test.prop, "permissionLevel": test.perm}]})
            if path == "/inspect" and req.command == "POST":
                body = json.loads(req.rfile.read(int(req.headers.get("Content-Length", 0))))
                test.inspected.append(body["inspectionUrl"])
                verdict = "PASS" if body["inspectionUrl"].endswith("p0") else "NEUTRAL"
                return 200, {"Content-Type": "application/json"}, json.dumps({"inspectionResult": {"indexStatusResult": {
                    "verdict": verdict, "coverageState": "Submitted and indexed" if verdict == "PASS" else "Discovered - currently not indexed",
                    "lastCrawlTime": "2026-11-20T10:00:00Z"}}})
            if path.endswith("/sitemaps") and req.command == "GET":
                return 200, {"Content-Type": "application/json"}, json.dumps({"sitemap": list(test.listed.values())})
            if "/sitemaps/" in path and req.command == "DELETE":
                sm = path.split("/sitemaps/", 1)[1]
                test.listed.pop(sm, None)
                test.removed.append(sm)
                return 204, {}, ""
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
        S.API, S.TOKEN_URL, S.INSPECT_API = self.api, self.api + "/token", self.api + "/inspect"
        import shutil
        shutil.rmtree(S.URLS_DIR, ignore_errors=True)
        S.save_private(S.TOKEN_FILE, {"client_id": "c", "client_secret": "s", "refresh_token": "r"})
        if os.path.exists(S.STATE_FILE):
            os.remove(S.STATE_FILE)
        self.pages = {"n": 3}
        self.base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/sitemap.xml\n"),
                          "/sitemap.xml": lambda b: (200, urlset(b, self.pages["n"]))})
        self.prop = self.base + "/"

    def test_known_sitemap_gets_a_starting_point_not_a_resubmission(self):
        self.listed[self.base + "/sitemap.xml"] = {"path": self.base + "/sitemap.xml", "errors": "0", "warnings": "0"}
        r = S.run([self.base])[0]
        self.assertEqual(self.submitted, [])
        self.assertIn("starting point", r["google"]["skipped"][0]["why"])
        self.pages["n"] = 5
        S.run([self.base])
        self.assertEqual(self.submitted, [self.base + "/sitemap.xml"])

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

    def test_remove_only_listed_sitemaps(self):
        old = self.base + "/old.xml"
        self.listed[old] = {"path": old}
        self.assertEqual(S.main(["remove", self.prop, old]), 0)
        self.assertEqual(self.removed, [old])
        self.assertEqual(S.main(["remove", self.prop, self.base + "/never-listed.xml"]), 2)
        self.assertEqual(S.main(["remove", self.prop]), 2)

    def test_new_and_removed_pages_and_index_check(self):
        r = S.run([self.base])[0]
        self.assertTrue(r["changes"]["first_run"])
        self.assertEqual(self.inspected, [])
        self.pages["n"] = 5                                   # p3 and p4 are new
        r = S.run([self.base])[0]
        self.assertEqual((r["changes"]["new_count"], r["changes"]["removed_count"]), (2, 0))
        self.assertEqual(sorted(self.inspected), [self.base + "/p3", self.base + "/p4"])
        self.assertTrue(any("not in Google yet" in w for w in r["warnings"]))
        text = S.report_text([r])
        self.assertIn("2 new, 0 removed", text)
        self.assertIn("Discovered - currently not indexed", text)
        self.pages["n"] = 2
        r = S.run([self.base], inspect_limit=0)[0]
        self.assertEqual(r["changes"]["removed_count"], 3)
        self.assertEqual(len(self.inspected), 2)              # inspect_limit=0 checks nothing

    def test_failed_sitemap_is_not_reported_as_removed_pages(self):
        S.run([self.base])
        broken = {"n": 0}
        self.pages["n"] = 3
        orig = S.read_sitemap
        def failing(url, depth=0, seen=None):
            rep = orig(url, depth, seen)
            rep["problems"].append("could not be loaded: HTTP 503")
            rep["url_list"] = []
            return rep
        S.read_sitemap = failing
        try:
            r = S.run([self.base])[0]
        finally:
            S.read_sitemap = orig
        self.assertIsNone(r["changes"])
        self.assertEqual(len(S.load_pages(r["domain"])), 3)   # last good list kept

    def test_old_sign_in_warns(self):
        tok = json.load(open(S.TOKEN_FILE))
        tok["signed_in"] = time.time() - 6.5 * 86400
        S.save_private(S.TOKEN_FILE, tok)
        S.run([self.base])
        self.assertTrue(any("signed out after 7 days" in n for n in S.RUN_NOTES))
        self.assertIn("NOTE:", S.report_text([]))

    def test_dry_run_sends_nothing(self):
        r = S.run([self.base], dry_run=True)[0]
        self.assertEqual(self.submitted, [])
        self.assertEqual(r["google"]["submitted"], [])
        self.assertEqual(r["google"]["would_submit"][0]["why"], "new to Google")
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
        self.assertEqual(S.main(["run", "--inspect", "lots"]), 2)
        self.assertTrue(any(n.endswith(".txt") for n in os.listdir(S.REPORTS)))


class ReviewFixes(GoogleFlow):
    """Defects found by the independent review, each locked in by a test."""

    def test_fake_now_lastmod_does_not_trigger_resubmission(self):
        def now_sitemap(b):
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
            return 200, f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{b}/</loc><lastmod>{stamp}</lastmod></url></urlset>'
        base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/s.xml\n"), "/s.xml": now_sitemap})
        self.prop = base + "/"
        S.run([base]); time.sleep(1.1); r = S.run([base])[0]
        self.assertEqual(len(self.submitted), 1)
        self.assertTrue(any("current time" in w for w in r["warnings"]))

    def test_redirecting_sitemap_submits_final_address_with_clear_advice(self):
        base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/sitemap.xml\n"),
                     "/sitemap.xml": (301, ""), "/sitemap_index.xml": lambda b: (200, urlset(b, 2))})
        # the fake site needs a Location header for the redirect
        def h(req):
            if req.path == "/robots.txt":
                return 200, {"Content-Type": "text/plain"}, f"Sitemap: {b2['b']}/sitemap.xml\n"
            if req.path == "/sitemap.xml":
                return 301, {"Location": b2["b"] + "/sitemap_index.xml"}, ""
            if req.path == "/sitemap_index.xml":
                return 200, {"Content-Type": "application/xml"}, urlset(b2["b"], 2)
            return 404, {}, ""
        b2 = {}
        b2["b"] = serve(h)
        self.prop = b2["b"] + "/"
        r = S.run([b2["b"]])[0]
        self.assertEqual(self.submitted, [b2["b"] + "/sitemap_index.xml"])
        self.assertTrue(any("Update the Sitemap line" in w for w in r["warnings"]))

    def test_sitemap_outside_property_is_a_reported_problem(self):
        other = site({"/s.xml": lambda b: (200, urlset(b, 2))})
        base = site({"/robots.txt": (200, f"Sitemap: {other}/s.xml\n")})
        self.prop = base + "/"
        r = S.run([base])[0]
        self.assertEqual(self.submitted, [])
        self.assertTrue(r["google"]["errors"])
        self.assertIn("no Search Console property", S.report_text([r]))

    def test_api_not_enabled_is_explained(self):
        err = S.GoogleError(403, "Google Search Console API has not been used in project 123 before or it is disabled.", "accessNotConfigured")
        self.assertIn("not switched on", err.plain())
        self.assertIn("Run setup again", S.GoogleError(401, "Invalid Credentials").plain())
        self.assertEqual(S.error_text(b'{"error":"invalid_token"}')[1], "invalid_token")

    def test_restricted_dry_run_is_not_counted_as_submitted(self):
        self.perm = "siteRestrictedUser"
        r = S.run([self.base], dry_run=True)[0]
        self.assertEqual(r["google"]["would_submit"], [])
        self.assertTrue(r["google"]["errors"])

    def test_index_and_children_listed_in_robots_submit_only_the_index(self):
        base = site({
            "/robots.txt": lambda b: (200, f"Sitemap: {b}/index.xml\nSitemap: {b}/a.xml\n"),
            "/index.xml": lambda b: (200, f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>{b}/a.xml</loc></sitemap></sitemapindex>'),
            "/a.xml": lambda b: (200, urlset(b, 2))})
        self.prop = base + "/"
        S.run([base])
        self.assertEqual(self.submitted, [base + "/index.xml"])


class RobustnessFixes(unittest.TestCase):
    def test_bad_child_address_does_not_crash_the_run(self):
        base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/i.xml\n"),
                     "/i.xml": (200, '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>c.xml</loc></sitemap></sitemapindex>')})
        reports = S.run([base, "example.com:80a", "https://example.com:99999"], use_google=False)
        self.assertEqual(len(reports), 3)
        self.assertTrue(all(r["problems"] for r in reports))

    def test_bom_sitemap_and_robots(self):
        base = site({"/robots.txt": lambda b: (200, "\ufeff" + f"Sitemap: {b}/s.xml\n"),
                     "/s.xml": lambda b: (200, b"\xef\xbb\xbf" + urlset(b, 2).encode())})
        r = S.discover(base)
        self.assertEqual((r["problems"], r["pages"], r["robots_lists_sitemap"]), ([], 2, True))

    def test_soft_404_guess_does_not_hide_a_working_sitemap(self):
        base = site({"/sitemap.xml": (200, "<!doctype html><html>not here</html>"), "/sitemap_index.xml": lambda b: (200, urlset(b, 3))})
        r = S.discover(base)
        self.assertEqual((r["problems"], r["pages"]), ([], 3))

    def test_size_limit_and_entity_tricks(self):
        big = b"<urlset>" + b"<!-- " + b"x" * (S.SITEMAP_LIMIT + 10) + b" --></urlset>"
        base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/big.xml.gz\n"), "/big.xml.gz": (200, gzip.compress(big))})
        self.assertTrue(any("50MB" in p for p in S.discover(base)["problems"]))
        padded = b'<?xml version="1.0"?>' + b"<!--" + b" " * 7000 + b'-->' + b'<!DOCTYPE x [<!ENTITY a "aa">]><urlset/>'
        self.assertIn("DOCTYPE", S.parse_sitemap(padded)["problem"])

    def test_other_website_checks(self):
        r = S.read_sitemap(site({"/s.xml": (200, urlset("https://notexample.com", 1))}) + "/s.xml")
        self.assertTrue(any("another website" in w for w in r["warnings"]))
        idx = site({"/i.xml": (200, '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>https://elsewhere.org/a.xml</loc></sitemap></sitemapindex>')})
        self.assertTrue(any("another website" in p for p in S.read_sitemap(idx + "/i.xml")["problems"]))

    def test_duplicate_sites_and_rss_channel_link(self):
        f = os.path.join(TMP, "dups.txt")
        with open(f, "w") as fh:
            fh.write("example.com\nhttps://example.com/\nwww.example.com\nother.org\n")
        self.assertEqual(S.read_sites(f), ["example.com", "other.org"])
        rss = b'<rss><channel><link>https://a.com/</link><item><link>https://a.com/post</link></item></channel></rss>'
        self.assertEqual(S.parse_sitemap(rss)["entries"], [("https://a.com/post", "")])

    def test_duplicate_locs_are_noted(self):
        body = urlset("https://a.com", 1).replace("</urlset>", "<url><loc>https://a.com/p0</loc></url></urlset>")
        r = S.read_sitemap(site({"/s.xml": (200, body)}) + "/s.xml")
        self.assertTrue(any("more than once" in w for w in r["warnings"]))


class GentleFetching(unittest.TestCase):
    def test_busy_children_are_retried_and_many_failures_summarised(self):
        hits = {}

        def child(b, name, fail_times):
            def f(_b):
                hits[name] = hits.get(name, 0) + 1
                return (500, "busy") if hits[name] <= fail_times else (200, urlset(b + "/" + name, 2))
            return f
        routes = {"/robots.txt": lambda b: (200, f"Sitemap: {b}/i.xml\n")}
        base = site(routes)
        kids = [f"k{i}.xml" for i in range(6)]
        routes["/i.xml"] = (200, '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
                            "".join(f"<sitemap><loc>{base}/{k}</loc></sitemap>" for k in kids) + "</sitemapindex>")
        for k in kids:
            routes["/" + k] = child(base, k, 2)          # fails twice (first try + its retry), then works
        r = S.discover(base)
        self.assertEqual(r["problems"], [])
        self.assertEqual(r["pages"], 12)
        for k in kids:
            routes["/" + k] = child(base, k + "x", 99)   # never works
        r = S.discover(base)
        self.assertEqual(len(r["problems"]), 1)
        self.assertIn("6 of 6 child sitemaps could not be read", r["problems"][0])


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

    def test_save_private_fixes_stale_tmp_and_dir_modes(self):
        d = os.path.join(TMP, "newdir")
        path = os.path.join(d, "t.json")
        os.makedirs(d)
        with open(path + ".tmp", "w") as f:
            f.write("stale")
        os.chmod(path + ".tmp", 0o644)
        S.save_private(path, {"a": 1})
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        d2 = os.path.join(TMP, "fresh", "sub")
        S.save_private(os.path.join(d2, "t.json"), {"a": 1})
        self.assertEqual(os.stat(d2).st_mode & 0o777, 0o700)

    def test_damaged_gzip_is_reported(self):
        good = gzip.compress(urlset("http://x", 50).encode())
        with self.assertRaises(S.DamagedGzip):
            S.gunzip(good[:len(good) // 2])
        with self.assertRaises(S.DamagedGzip):
            S.gunzip(b"\x1f\x8b" + b"garbage" * 5)
        self.assertEqual(S.gunzip(b"plain"), (b"plain", False))
        base = site({"/s.xml.gz": (200, good[:len(good) // 2])})
        r = S.read_sitemap(base + "/s.xml.gz")
        self.assertTrue(any("damaged gzip" in p for p in r["problems"]))
        self.assertFalse(any("not a sitemap" in p for p in r["problems"]))

    def test_ca_hint_when_no_certs(self):
        import io
        import contextlib
        import ssl
        old_ctx, old_make, old_plat = S._ctx, ssl.create_default_context, S.sys.platform

        class Ctx:
            def cert_store_stats(self):
                return {"x509_ca": 0}

            def load_verify_locations(self, *a):
                pass
        S._ctx, ssl.create_default_context, S.sys.platform = None, (lambda: Ctx()), "linux"
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                S.ssl_context()
        finally:
            S._ctx, ssl.create_default_context, S.sys.platform = old_ctx, old_make, old_plat
        self.assertIn("no CA certificates", err.getvalue())


class CommandLine(unittest.TestCase):
    def run_main(self, args):
        import io
        import contextlib
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = S.main(args)
        return code, out.getvalue(), err.getvalue()

    def test_help_anywhere_exits_zero(self):
        for args in (["-h"], ["--help"], ["check", "--help"], ["check", "--site", "x", "-h"]):
            code, out, _ = self.run_main(args)
            self.assertEqual(code, 0, args)
            self.assertIn("sitemap", out.lower())
        self.assertEqual(self.run_main([])[0], 2)

    def test_equals_form_options(self):
        base = site({"/robots.txt": lambda b: (200, f"Sitemap: {b}/s.xml\n"), "/s.xml": lambda b: (200, urlset(b, 2))})
        sites_file = os.path.join(TMP, "eq-sites.txt")
        with open(sites_file, "w") as f:
            f.write(base + "\n")
        code, out, err = self.run_main(["check", f"--sites={sites_file}", f"--site={base}", "--inspect=0", "--json"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("pages", out)
        self.assertEqual(self.run_main(["check", "--bogus=1"])[0], 2)


if __name__ == "__main__":
    unittest.main()
