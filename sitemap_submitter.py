#!/usr/bin/env python3
"""Sitemap Submitter: checks every client site's sitemaps and submits new or changed ones to Google
through the official Search Console API. Python standard library only.

  python3 sitemap_submitter.py check                 validate sitemaps (no Google login needed)
  python3 sitemap_submitter.py setup CLIENT.json     one-time Google login in your browser
  python3 sitemap_submitter.py sites                 Search Console properties you can access
  python3 sitemap_submitter.py run [--force] [--dry-run]   check, read Google's status, submit what changed
Common options: --site example.com (one site only), --sites FILE, --json
Exit codes: 0 all fine, 1 problems found, 2 setup or input error.
"""
import base64
import gzip
import hashlib
import http.server
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib import error, parse, request

VERSION = "1.0"
BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("SITEMAP_DATA") or os.path.join(BASE, "data")
SITES_FILE = os.path.join(BASE, "sites.txt")
TOKEN_FILE = os.path.join(DATA, "google-token.json")
STATE_FILE = os.path.join(DATA, "state.json")
REPORTS = os.path.join(DATA, "reports")
API = os.environ.get("SEARCH_CONSOLE_API", "https://www.googleapis.com/webmasters/v3")
TOKEN_URL = os.environ.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
SCOPE = "https://www.googleapis.com/auth/webmasters"
UA = "Mozilla/5.0 (compatible; SitemapCheck/1.0)"
MAX_SITEMAP_BYTES = 55_000_000          # the sitemap protocol allows 50MB uncompressed
MAX_URLS = 50_000
MAX_CHILDREN = 200                      # sitemaps read from one index
TIMEOUT = 25


class SetupError(Exception):
    """Something the user has to fix before the tool can run (shown as a plain message)."""


# --------------------------------------------------------------------------- fetching
_ctx = None


def ssl_context():
    """Verify certificates; if this Python has no CA store (python.org builds on macOS), load the system roots."""
    global _ctx
    if _ctx:
        return _ctx
    ctx = ssl.create_default_context()
    if not ctx.cert_store_stats().get("x509_ca"):
        bundle = os.path.join(DATA, "cacert.pem")
        if not os.path.exists(bundle) and sys.platform == "darwin":
            os.makedirs(DATA, exist_ok=True)
            try:
                pem = subprocess.run(["security", "find-certificate", "-a", "-p",
                                      "/System/Library/Keychains/SystemRootCertificates.keychain"],
                                     capture_output=True, text=True, timeout=20).stdout
                if "BEGIN CERTIFICATE" in pem:
                    with open(bundle, "w") as f:
                        f.write(pem)
            except (OSError, subprocess.SubprocessError):
                pass
        for path in (bundle, "/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.exists(path):
                try:
                    ctx.load_verify_locations(path)
                except (OSError, ssl.SSLError):
                    pass
    _ctx = ctx
    return ctx


def get(url, max_bytes=MAX_SITEMAP_BYTES, deadline=60, retry=True):
    """GET a URL, retrying once after a server error or a dropped connection. Never raises."""
    out = _get(url, max_bytes, deadline)
    if retry and (out["status"] >= 500 or (out["error"] and not out["status"] and "not found" not in out["error"])):
        time.sleep(float(os.environ.get("SITEMAP_RETRY_WAIT", "3")))
        out = _get(url, max_bytes, deadline)
    return out


def _get(url, max_bytes, deadline):
    out = {"status": 0, "url": url, "body": b"", "type": "", "error": None}
    req = request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "gzip"})
    start = time.monotonic()
    try:
        with request.urlopen(req, timeout=TIMEOUT, context=ssl_context()) as r:
            out["status"], out["url"] = r.status, r.geturl()
            out["type"] = r.headers.get("Content-Type", "")
            chunks, size = [], 0
            while size <= max_bytes:
                if time.monotonic() - start > deadline:
                    out["error"] = "took too long to download"
                    return out
                c = r.read1(65536)
                if not c:
                    break
                chunks.append(c)
                size += len(c)
            body = b"".join(chunks)
            if size > max_bytes:
                out["error"] = "file is larger than the 50MB sitemap limit"
            if r.headers.get("Content-Encoding", "").lower() == "gzip":
                body = gunzip(body)
            out["body"] = body
    except error.HTTPError as e:
        out["status"], out["error"] = e.code, f"HTTP {e.code}"
        e.close()
    except (error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError, ValueError) as e:
        reason = getattr(e, "reason", e)
        text = str(reason).lower()
        if "nodename" in text or "name or service" in text or "getaddrinfo" in text:
            out["error"] = "website not found"
        elif "timed out" in text:
            out["error"] = "the website took too long to respond"
        elif "certificate" in text:
            out["error"] = "the security certificate could not be verified"
        else:
            out["error"] = f"could not connect ({str(reason)[:80]})"
    return out


def gunzip(data):
    if data[:2] != b"\x1f\x8b":
        return data
    try:
        d = gzip.GzipFile(fileobj=__import__("io").BytesIO(data))
        return d.read(MAX_SITEMAP_BYTES + 1)
    except (OSError, EOFError):
        return data


# --------------------------------------------------------------------------- sitemap reading
def site_root(site):
    """Turn 'example.com', 'https://www.example.com/x' into ('https://www.example.com', 'example.com')."""
    s = site.strip()
    if not re.match(r"^https?://", s, re.I):
        s = "https://" + s
    p = parse.urlsplit(s)
    host = (p.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        raise SetupError(f'"{site}" is not a website address.')
    root = f"{p.scheme.lower()}://{host}" + (f":{p.port}" if p.port else "")
    return root, host[4:] if host.startswith("www.") else host


def robots_sitemaps(root):
    r = get(root + "/robots.txt", max_bytes=500_000, deadline=20)
    text = r["body"].decode("utf-8", "replace") if r["status"] == 200 and not r["error"] else ""
    if re.match(r"\s*<", text):
        text = ""                                    # an HTML page served as robots.txt
    found = []
    for m in re.finditer(r"(?im)^\s*sitemap\s*:\s*(\S+)", text):
        u = m.group(1).strip()
        if re.match(r"^https?://", u, re.I) and u not in found:
            found.append(u)
    return found, r


def local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def parse_sitemap(body):
    """Return dict(kind, urls, children, newest, problem). kind: urlset | index | text | feed | invalid."""
    out = {"kind": "invalid", "urls": [], "children": [], "newest": "", "problem": None}
    head = body[:2000].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<html" in head[:300]:
        out["problem"] = "returns a web page, not a sitemap"
        return out
    if not head.startswith(b"<"):
        lines = [ln.strip() for ln in body.decode("utf-8", "replace").splitlines() if ln.strip()]
        if lines and all(re.match(r"^https?://\S+$", ln) for ln in lines[:100]):
            out.update(kind="text", urls=lines)
        else:
            out["problem"] = "is not a sitemap (no XML and not a plain list of addresses)"
        return out
    if b"<!entity" in body[:5000].lower():
        out["problem"] = "contains XML entity declarations, which sitemaps do not use"
        return out
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        out["problem"] = f"is not valid XML ({str(e)[:60]})"
        return out
    kind = local(root.tag)
    newest = ""
    if kind in ("urlset", "sitemapindex"):
        target = out["urls"] if kind == "urlset" else out["children"]
        for item in root:
            loc = lastmod = ""
            for el in item:
                name = local(el.tag)
                if name == "loc":
                    loc = (el.text or "").strip()
                elif name == "lastmod":
                    lastmod = (el.text or "").strip()
            if loc:
                target.append(loc)
            if lastmod > newest:
                newest = lastmod
        out["kind"] = "urlset" if kind == "urlset" else "index"
    elif kind in ("rss", "feed"):
        for el in root.iter():
            name = local(el.tag)
            if name == "link":
                href = el.get("href") or (el.text or "").strip()
                if href.startswith("http"):
                    out["urls"].append(href)
        out["kind"] = "feed"
    else:
        out["problem"] = f"has an unexpected root element <{kind}>; expected <urlset> or <sitemapindex>"
    out["newest"] = newest
    return out


def read_sitemap(url, depth=0):
    """Fetch and validate one sitemap (following an index one level down). Returns a report dict."""
    rep = {"url": url, "status": None, "kind": "", "urls": 0, "children": [], "newest": "", "problems": [],
           "warnings": [], "url_list": []}
    r = get(url)
    rep["status"] = r["status"]
    if r["error"] and not r["body"]:
        rep["problems"].append(f"could not be loaded: {r['error']}")
        return rep
    if r["status"] != 200:
        rep["problems"].append(f"returned HTTP {r['status']}")
        return rep
    if r["error"]:
        rep["problems"].append(r["error"])
    if parse.urlsplit(r["url"]).path != parse.urlsplit(url).path:
        rep["warnings"].append(f"redirects to {r['url']}; submit the final address instead")
    body = gunzip(r["body"]) if url.lower().endswith(".gz") or r["body"][:2] == b"\x1f\x8b" else r["body"]
    p = parse_sitemap(body)
    rep["kind"], rep["newest"] = p["kind"], p["newest"]
    if p["problem"]:
        rep["problems"].append(p["problem"])
        return rep
    host = (parse.urlsplit(url).hostname or "").lower()
    if p["kind"] == "index":
        if not p["children"]:
            rep["warnings"].append("is an empty sitemap index")
        if len(p["children"]) > MAX_CHILDREN:
            rep["warnings"].append(f"lists {len(p['children'])} sitemaps; only the first {MAX_CHILDREN} were read")
        if depth == 0:
            kids = p["children"][:MAX_CHILDREN]
            with ThreadPoolExecutor(max_workers=6) as pool:
                rep["children"] = list(pool.map(lambda u: read_sitemap(u, depth + 1), kids))
            rep["urls"] = sum(k["urls"] for k in rep["children"])
            rep["url_list"] = [u for k in rep["children"] for u in k["url_list"]]
            for k in rep["children"]:
                if k["kind"] == "index":
                    rep["warnings"].append(f"{k['url']} is an index inside an index; Google does not read nested indexes")
                if k["problems"]:
                    rep["problems"].append(f"child sitemap {k['url']} " + "; ".join(k["problems"]))
                for w in k["warnings"]:
                    rep["warnings"].append(f"child sitemap {k['url']} {w}")
                if k["newest"] > rep["newest"]:
                    rep["newest"] = k["newest"]
        return rep
    urls = p["urls"]
    rep["urls"], rep["url_list"] = len(urls), urls
    if not urls:
        rep["warnings"].append("is empty (lists no pages); fine if that section has no pages yet")
    if len(urls) > MAX_URLS:
        rep["problems"].append(f"lists {len(urls)} pages; the limit is {MAX_URLS} per sitemap")
    bare = host[4:] if host.startswith("www.") else host
    foreign = [u for u in urls if not ((parse.urlsplit(u).hostname or "").lower().endswith(bare))]
    if foreign:
        rep["warnings"].append(f"{len(foreign)} pages are on another website (e.g. {foreign[0][:80]})")
    relative = [u for u in urls if not re.match(r"^https?://", u, re.I)]
    if relative:
        rep["problems"].append(f"{len(relative)} addresses are not full URLs (e.g. {relative[0][:60]})")
    return rep


def discover(site):
    """Find and validate a site's sitemaps. Returns a site report."""
    root, bare = site_root(site)
    rep = {"site": site.strip(), "root": root, "domain": bare, "sitemaps": [], "problems": [], "warnings": [],
           "robots_lists_sitemap": False, "google": None, "pages": 0}
    declared, robots = robots_sitemaps(root)
    if robots["error"] and not robots["status"]:
        r2 = get(root + "/", max_bytes=10_000, deadline=20)
        if r2["error"] and not r2["status"]:
            rep["problems"].append(f"the website could not be reached: {r2['error']}")
            return rep
    rep["robots_lists_sitemap"] = bool(declared)
    candidates = declared or [root + "/sitemap.xml", root + "/sitemap_index.xml", root + "/wp-sitemap.xml"]
    seen = set()
    for url in candidates:
        if url in seen:
            continue
        seen.add(url)
        s = read_sitemap(url)
        if not declared and s["status"] in (404, 410, None) and not s["urls"] and not s["children"]:
            continue                                  # a guessed address that simply doesn't exist
        rep["sitemaps"].append(s)
        if not declared and not s["problems"]:
            break                                     # one working sitemap at a standard address is enough
    if not rep["sitemaps"]:
        rep["problems"].append("no sitemap found (checked robots.txt, /sitemap.xml, /sitemap_index.xml, /wp-sitemap.xml)")
    elif not declared:
        rep["warnings"].append("robots.txt does not list the sitemap; add a 'Sitemap:' line so every search engine finds it")
    in_index = {k["url"] for s in rep["sitemaps"] for k in s["children"]}
    for s in rep["sitemaps"]:
        if s["url"] in in_index:
            continue                                  # already reported as part of its index
        for p in s["problems"]:
            rep["problems"].append(f"{s['url']} {p}")
        for w in s["warnings"]:
            rep["warnings"].append(f"{s['url']} {w}")
    rep["pages"] = len({u for s in rep["sitemaps"] for u in s["url_list"]})
    return rep


def fingerprint(sitemap_report):
    """Changes when the list of pages or the newest lastmod changes; used to decide whether to resubmit."""
    h = hashlib.sha256()
    for u in sorted(set(sitemap_report["url_list"])):
        h.update(u.encode("utf-8", "replace") + b"\n")
    h.update(sitemap_report["newest"].encode())
    return h.hexdigest()[:20]


# --------------------------------------------------------------------------- Google login (OAuth, desktop app)
def load_client(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        raise SetupError(f"Could not read the Google client file {path}. Download it from Google Cloud "
                         "(APIs & Services > Credentials > your Desktop client > Download JSON).")
    c = data.get("installed") or data.get("web")
    if not c or "client_id" not in c:
        raise SetupError("That file is not a Google OAuth client. Create a 'Desktop app' OAuth client and download its JSON.")
    if "installed" not in data:
        raise SetupError("This is a 'Web application' client. Create a 'Desktop app' OAuth client instead.")
    return {"client_id": c["client_id"], "client_secret": c.get("client_secret", "")}


def save_private(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(path + ".tmp", path)
    os.chmod(path, 0o600)


def post_form(url, fields):
    body = parse.urlencode(fields).encode()
    req = request.Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with request.urlopen(req, timeout=TIMEOUT, context=ssl_context()) as r:
            return json.loads(r.read())
    except error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("error_description") or ""
        except ValueError:
            detail = ""
        e.close()
        raise SetupError(f"Google refused the login ({e.code}{': ' + detail if detail else ''}). Run setup again.")
    except (error.URLError, OSError) as e:
        raise SetupError(f"Could not reach Google to log in ({getattr(e, 'reason', e)}).")


def setup(client_path, open_browser=True):
    client = load_client(client_path)
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    got = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            q = parse.parse_qs(parse.urlsplit(self.path).query)
            if q.get("state", [""])[0] != state:
                self.send_response(400); self.end_headers(); self.wfile.write(b"Unexpected request."); return
            got.update({k: v[0] for k, v in q.items()})
            ok = "code" in got
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = ("Signed in. You can close this tab and go back to the terminal." if ok
                   else "Sign-in was cancelled. You can close this tab.")
            self.wfile.write(f"<p style='font:16px sans-serif;margin:40px'>{msg}</p>".encode())

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{srv.server_address[1]}"
    url = AUTH_URL + "?" + parse.urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "code_challenge": challenge, "code_challenge_method": "S256", "access_type": "offline",
        "prompt": "consent", "state": state})
    print("Opening Google sign-in in your browser. If it does not open, visit:\n" + url + "\n")
    if open_browser:
        webbrowser.open(url)
    srv.timeout = 300
    deadline = time.time() + 300
    while "code" not in got and "error" not in got and time.time() < deadline:
        srv.handle_request()
    srv.server_close()
    if "code" not in got:
        raise SetupError("Sign-in did not complete: " + got.get("error", "no answer within 5 minutes") + ".")
    tok = post_form(TOKEN_URL, {"code": got["code"], "client_id": client["client_id"],
                                "client_secret": client["client_secret"], "redirect_uri": redirect,
                                "grant_type": "authorization_code", "code_verifier": verifier})
    if "refresh_token" not in tok:
        raise SetupError("Google did not return a lasting login. Remove this app's access in your Google account and run setup again.")
    save_private(TOKEN_FILE, {"client_id": client["client_id"], "client_secret": client["client_secret"],
                              "refresh_token": tok["refresh_token"], "access_token": tok.get("access_token"),
                              "expires_at": time.time() + int(tok.get("expires_in", 0)) - 60})
    print("Saved. The login is stored in", TOKEN_FILE, "(readable only by you).")


class Google:
    """Minimal Search Console API client (sites and sitemaps)."""

    def __init__(self):
        try:
            with open(TOKEN_FILE) as f:
                self.tok = json.load(f)
        except (OSError, ValueError):
            raise SetupError("Not signed in to Google yet. Run: python3 sitemap_submitter.py setup CLIENT.json")

    def token(self):
        if self.tok.get("access_token") and time.time() < self.tok.get("expires_at", 0):
            return self.tok["access_token"]
        t = post_form(TOKEN_URL, {"client_id": self.tok["client_id"], "client_secret": self.tok["client_secret"],
                                  "refresh_token": self.tok["refresh_token"], "grant_type": "refresh_token"})
        self.tok["access_token"] = t["access_token"]
        self.tok["expires_at"] = time.time() + int(t.get("expires_in", 3600)) - 60
        save_private(TOKEN_FILE, self.tok)
        return self.tok["access_token"]

    def call(self, method, path, query=None):
        url = API + path + ("?" + parse.urlencode(query) if query else "")
        req = request.Request(url, method=method, headers={"Authorization": "Bearer " + self.token()},
                              data=b"" if method == "PUT" else None)
        try:
            with request.urlopen(req, timeout=TIMEOUT, context=ssl_context()) as r:
                raw = r.read()
                return json.loads(raw) if raw.strip() else {}
        except error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", {}).get("message", "")
            except ValueError:
                msg = ""
            e.close()
            raise GoogleError(e.code, msg)
        except (error.URLError, OSError) as e:
            raise GoogleError(0, f"could not reach Google ({getattr(e, 'reason', e)})")

    def sites(self):
        return self.call("GET", "/sites").get("siteEntry", [])

    def sitemaps(self, prop):
        return self.call("GET", f"/sites/{parse.quote(prop, safe='')}/sitemaps").get("sitemap", [])

    def submit(self, prop, sitemap_url):
        self.call("PUT", f"/sites/{parse.quote(prop, safe='')}/sitemaps/{parse.quote(sitemap_url, safe='')}")


class GoogleError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg

    def plain(self):
        if self.code == 403:
            return "Google refused: your account does not have enough access to this property (Owner or Full user is needed to submit)"
        if self.code == 404:
            return "Google does not know this property under your account"
        if self.code == 429:
            return "Google's daily limit was reached; try again tomorrow"
        return f"Google error {self.code}: {self.msg[:120]}" if self.code else self.msg


PERM_RANK = {"siteOwner": 3, "siteFullUser": 2, "siteRestrictedUser": 1, "siteUnverifiedUser": 0}


def pick_property(entries, root, domain):
    """Choose the Search Console property that covers this site, preferring domain properties and higher access."""
    host = parse.urlsplit(root).hostname
    best = None
    for e in entries:
        p = e.get("siteUrl", "")
        covers = (p == f"sc-domain:{domain}" or (p.startswith("sc-domain:") and domain.endswith("." + p[10:]))
                  or p.rstrip("/").lower() in (root.lower(), f"https://{domain}", f"http://{domain}",
                                               f"https://www.{domain}", f"http://www.{domain}", f"http://{host}"))
        if not covers:
            continue
        score = (PERM_RANK.get(e.get("permissionLevel"), 0), p.startswith("sc-domain:"))
        if best is None or score > best[0]:
            best = (score, e)
    return best[1] if best else None


def property_covers(prop, url):
    if prop.startswith("sc-domain:"):
        h = (parse.urlsplit(url).hostname or "").lower()
        d = prop[10:]
        return h == d or h.endswith("." + d)
    return url.lower().startswith(prop.lower().rstrip("/") + "/") or url.lower() == prop.lower().rstrip("/")


# --------------------------------------------------------------------------- state and the run
def load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_sites(path, only=None):
    if only:
        return [only]
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except OSError:
        raise SetupError(f"No site list at {path}. Create it with one website per line.")
    sites, seen = [], set()
    for ln in lines:
        ln = re.sub(r"(^|\s)#.*$", "", ln).strip()
        for item in re.split(r"[,\s]+", ln):
            if item and item.lower() not in seen:
                seen.add(item.lower())
                sites.append(item)
    if not sites:
        raise SetupError(f"{path} has no websites in it.")
    return sites


def run(sites, use_google=True, force=False, dry_run=False):
    state = load_state()
    google = Google() if use_google else None
    props = google.sites() if google else []
    if google and not props:
        raise SetupError("Your Google account has no Search Console properties. Sign in with the account that has access to the client sites.")

    def one(site):
        try:
            return discover(site)
        except SetupError as e:
            return {"site": site, "root": "", "domain": "", "sitemaps": [], "problems": [str(e)], "warnings": [],
                    "robots_lists_sitemap": False, "google": None, "pages": 0}

    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = list(pool.map(one, sites))

    for rep in reports:
        if not google or not rep["root"]:
            continue
        g = {"property": None, "permission": None, "submitted": [], "skipped": [], "status": [], "errors": []}
        rep["google"] = g
        e = pick_property(props, rep["root"], rep["domain"])
        if not e:
            g["errors"].append("no Search Console property for this site under your Google account")
            continue
        g["property"], g["permission"] = e["siteUrl"], e.get("permissionLevel")
        try:
            known = {s.get("path"): s for s in google.sitemaps(e["siteUrl"])}
        except GoogleError as err:
            g["errors"].append(err.plain())
            continue
        for s in rep["sitemaps"]:
            key = f"{e['siteUrl']}|{s['url']}"
            fp = fingerprint(s) if not s["problems"] else None
            reason = None
            if s["problems"]:
                g["skipped"].append({"sitemap": s["url"], "why": "not submitted because it has problems"})
            elif not property_covers(e["siteUrl"], s["url"]):
                g["skipped"].append({"sitemap": s["url"], "why": f"outside the property {e['siteUrl']}"})
            elif force:
                reason = "forced"
            elif s["url"] not in known:
                reason = "new to Google"
            elif state.get(key, {}).get("fingerprint") != fp:
                reason = "pages changed since the last submission" if key in state else "first run of this tool"
            else:
                g["skipped"].append({"sitemap": s["url"], "why": "unchanged"})
            if reason:
                if dry_run:
                    g["submitted"].append({"sitemap": s["url"], "why": reason + " (dry run: not sent)"})
                elif g["permission"] in ("siteRestrictedUser", "siteUnverifiedUser"):
                    g["errors"].append(f"{s['url']}: your access is '{g['permission']}', which cannot submit sitemaps")
                else:
                    try:
                        google.submit(e["siteUrl"], s["url"])
                        g["submitted"].append({"sitemap": s["url"], "why": reason})
                        state[key] = {"fingerprint": fp, "submitted": time.strftime("%Y-%m-%d %H:%M"), "pages": s["urls"]}
                    except GoogleError as err:
                        g["errors"].append(f"{s['url']}: {err.plain()}")
        try:
            listed = google.sitemaps(e["siteUrl"])
        except GoogleError:
            listed = list(known.values())
        for k in listed:
            contents = k.get("contents") or [{}]
            g["status"].append({
                "sitemap": k.get("path"), "last_submitted": (k.get("lastSubmitted") or "")[:16].replace("T", " "),
                "last_read_by_google": (k.get("lastDownloaded") or "")[:16].replace("T", " "),
                "pending": bool(k.get("isPending")), "errors": int(k.get("errors") or 0),
                "warnings": int(k.get("warnings") or 0),
                "pages_submitted": sum(int(c.get("submitted") or 0) for c in contents)})
            if int(k.get("errors") or 0):
                rep["problems"].append(f"Google reports {k.get('errors')} error(s) in {k.get('path')}; open Search Console > Sitemaps")
    if google and not dry_run:
        save_private(STATE_FILE, state)
    return reports


def report_text(reports):
    lines = [f"SITEMAP CHECK - {time.strftime('%d %b %Y, %H:%M')}", ""]
    bad = [r for r in reports if r["problems"] or (r["google"] and r["google"]["errors"])]
    sent = sum(len(r["google"]["submitted"]) for r in reports if r["google"])
    lines.append(f"Sites: {len(reports)}    With problems: {len(bad)}    Sitemaps submitted to Google: {sent}")
    lines.append("")
    for r in sorted(reports, key=lambda r: (not (r["problems"] or (r["google"] or {}).get("errors")), r["site"])):
        pages = r.get("pages", 0)
        mark = "PROBLEM" if r["problems"] or (r["google"] and r["google"]["errors"]) else ("note" if r["warnings"] else "ok")
        lines.append(f"[{mark}] {r['site']}: {len(r['sitemaps'])} sitemap(s), {pages} unique pages")
        for p in r["problems"]:
            lines.append(f"    problem: {p}")
        for w in r["warnings"]:
            lines.append(f"    note: {w}")
        g = r["google"]
        if g:
            if g["property"]:
                lines.append(f"    Google property: {g['property']} ({(g['permission'] or '').replace('site', '')})")
            for s in g["submitted"]:
                lines.append(f"    submitted: {s['sitemap']} ({s['why']})")
            for e in g["errors"]:
                lines.append(f"    Google problem: {e}")
            for st in g["status"]:
                lines.append(f"    Google: {st['sitemap']} last read {st['last_read_by_google'] or 'never'}, "
                             f"{st['pages_submitted']} pages, {st['errors']} errors, {st['warnings']} warnings"
                             + (", waiting to be read" if st["pending"] else ""))
    return "\n".join(lines)


def save_report(reports, text):
    os.makedirs(REPORTS, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d-%H%M%S")
    slim = [{k: v for k, v in r.items() if k != "sitemaps"} | {"sitemaps": [
        {k: v for k, v in s.items() if k not in ("url_list", "children")} for s in r["sitemaps"]]} for r in reports]
    with open(os.path.join(REPORTS, f"sitemaps-{stamp}.json"), "w") as f:
        json.dump(slim, f, indent=1)
    path = os.path.join(REPORTS, f"sitemaps-{stamp}.txt")
    with open(path, "w") as f:
        f.write(text + "\n")
    return path, slim


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    opts = {"site": None, "sites": SITES_FILE, "json": False, "force": False, "dry-run": False}
    pos = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("--json", "--force", "--dry-run"):
            opts[a[2:]] = True
        elif a in ("--site", "--sites"):
            if i + 1 >= len(rest) or rest[i + 1].startswith("--"):
                print(f"{a} needs a value.", file=sys.stderr)
                return 2
            opts[a[2:]] = rest[i + 1]
            i += 1
        elif a.startswith("--"):
            print(f"Unknown option {a}.", file=sys.stderr)
            return 2
        else:
            pos.append(a)
        i += 1
    try:
        if cmd == "setup":
            if len(pos) != 1:
                raise SetupError("Usage: python3 sitemap_submitter.py setup PATH/TO/client_secret.json")
            setup(pos[0])
            return 0
        if cmd == "sites":
            entries = Google().sites()
            if opts["json"]:
                print(json.dumps(entries, indent=1))
            else:
                for e in sorted(entries, key=lambda e: e.get("siteUrl", "")):
                    print(f"{e.get('siteUrl'):45} {e.get('permissionLevel', '').replace('site', '')}")
                if not entries:
                    print("No Search Console properties under this Google account.")
            return 0
        if cmd not in ("check", "run"):
            raise SetupError(f"Unknown command '{cmd}'. Use check, setup, sites or run.")
        reports = run(read_sites(opts["sites"], opts["site"]), use_google=(cmd == "run"),
                      force=opts["force"], dry_run=opts["dry-run"])
        text = report_text(reports)
        path, slim = save_report(reports, text)
        if opts["json"]:
            print(json.dumps(slim, indent=1))
        else:
            print(text + f"\n\nSaved: {path}")
        problems = any(r["problems"] or (r["google"] and r["google"]["errors"]) for r in reports)
        return 1 if problems else 0
    except SetupError as e:
        print(str(e), file=sys.stderr)
        return 2
    except GoogleError as e:
        print(e.plain(), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
