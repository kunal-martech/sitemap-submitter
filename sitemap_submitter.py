#!/usr/bin/env python3
"""Sitemap Submitter: checks every client site's sitemaps and submits new or changed ones to Google
through the official Search Console API. Python standard library only.

  python3 sitemap_submitter.py check                 validate sitemaps (no Google login needed)
  python3 sitemap_submitter.py setup CLIENT.json     one-time Google login in your browser
  python3 sitemap_submitter.py sites                 Search Console properties you can access
  python3 sitemap_submitter.py run [--force] [--dry-run]   check, read Google's status, submit what changed
  python3 sitemap_submitter.py remove PROPERTY SITEMAP_URL  take a dead sitemap off Search Console's list
Common options: --site example.com (one site only), --sites FILE, --json,
  --inspect N (new pages per site checked in Google's index; default 10, 0 = off)
Exit codes: 0 all fine, 1 problems found, 2 setup or input error.
"""
import base64
import codecs
import datetime as dt
import gzip
import hashlib
import http.server
import io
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
import zlib
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib import error, parse, request

VERSION = "1.2"
BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("SITEMAP_DATA") or os.path.join(BASE, "data")
SITES_FILE = os.path.join(BASE, "sites.txt")
TOKEN_FILE = os.path.join(DATA, "google-token.json")
STATE_FILE = os.path.join(DATA, "state.json")
REPORTS = os.path.join(DATA, "reports")
API = os.environ.get("SEARCH_CONSOLE_API", "https://www.googleapis.com/webmasters/v3")
INSPECT_API = os.environ.get("URL_INSPECTION_API", "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect")
URLS_DIR = os.path.join(DATA, "pages")
INSPECT_DEFAULT = 10                    # new pages checked in Google per site per run (Google allows 2,000 a day per property)
LOGIN_WARN_DAYS = 6                     # apps in "Testing" are signed out after 7 days
RUN_NOTES = []
TOKEN_URL = os.environ.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
SCOPE = "https://www.googleapis.com/auth/webmasters openid email"
UA = "Mozilla/5.0 (compatible; SitemapCheck/1.1)"
SITEMAP_LIMIT = 52_428_800              # 50MB uncompressed (sitemaps.org)
MAX_URLS = 50_000
MAX_CHILDREN = 1000                     # child sitemaps read from one index
CHILD_WORKERS = 2                       # files fetched at once from one site (small servers struggle with more)
TIMEOUT = 25
RETRY_WAIT = float(os.environ.get("SITEMAP_RETRY_WAIT", "3"))
FAKE_LASTMOD_WINDOW = 15 * 60           # a lastmod this close to "now" is the request time, not a real edit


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
            os.makedirs(DATA, mode=0o700, exist_ok=True)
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
        if not ctx.cert_store_stats().get("x509_ca"):
            print("Hint: no CA certificates could be loaded, so HTTPS sites may fail verification. "
                  "Install your system's CA bundle or use a Python build that includes one.", file=sys.stderr)
    _ctx = ctx
    return ctx


def get(url, max_bytes=SITEMAP_LIMIT, deadline=60, retry=True):
    """GET a URL, retrying once after a server error or a dropped connection. Never raises."""
    out = _get_limited(url, max_bytes, deadline)
    if retry and transient(out):
        time.sleep(RETRY_WAIT)
        out = _get_limited(url, max_bytes, deadline)
    return out


def transient(out):
    return out["status"] >= 500 or out["status"] == 429 or bool(out["error"] and not out["status"] and out["retryable"])


def _get_limited(url, max_bytes, deadline):
    """_get with a hard overall time limit, so one slow server can never hold up the run."""
    box = {}
    t = threading.Thread(target=lambda: box.update(out=_get(url, max_bytes, deadline)), daemon=True)
    t.start()
    t.join(deadline + TIMEOUT + 5)
    return box.get("out") or {"status": 0, "url": url, "body": b"", "type": "", "too_big": False, "retryable": True,
                              "error": "the website took too long to respond"}


def _get(url, max_bytes, deadline):
    out = {"status": 0, "url": url, "body": b"", "type": "", "error": None, "too_big": False, "retryable": False}
    start = time.monotonic()
    try:
        req = request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "gzip"})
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
                out["too_big"] = True
            if r.headers.get("Content-Encoding", "").lower() == "gzip":
                try:
                    body, big = gunzip(body, max_bytes)
                    out["too_big"] = out["too_big"] or big
                except DamagedGzip:
                    out["damaged"] = True
            out["body"] = body
    except error.HTTPError as e:
        out["status"], out["error"] = e.code, f"HTTP {e.code}"
        e.close()
    except ValueError as e:                                   # not a usable address, e.g. "c.xml"
        out["error"] = f"is not a full web address ({str(e)[:60]})"
    except (error.URLError, socket.timeout, TimeoutError, ConnectionError, ssl.SSLError, OSError) as e:
        reason = getattr(e, "reason", e)
        text = str(reason).lower()
        if "nodename" in text or "name or service" in text or "getaddrinfo" in text:
            out["error"] = "website not found"
        elif "timed out" in text:
            out["error"], out["retryable"] = "the website took too long to respond", True
        elif "certificate" in text:
            out["error"] = "the security certificate could not be verified"
        else:
            out["error"], out["retryable"] = f"could not connect ({str(reason)[:80]})", True
    return out


class DamagedGzip(Exception):
    """A gzip file that is corrupt or cut short."""


def gunzip(data, limit=SITEMAP_LIMIT):
    """Return (bytes, too_big). Leaves non-gzip data alone; raises DamagedGzip for corrupt/truncated gzip."""
    if data[:2] != b"\x1f\x8b":
        return data, False
    try:
        raw = gzip.GzipFile(fileobj=io.BytesIO(data)).read(limit + 1)
        return raw, len(raw) > limit
    except (OSError, EOFError, zlib.error):
        raise DamagedGzip("damaged gzip")


# --------------------------------------------------------------------------- sitemap reading
def site_root(site):
    """Turn 'example.com', 'https://www.example.com/x' into ('https://www.example.com', 'example.com')."""
    s = site.strip()
    if not re.match(r"^https?://", s, re.I):
        s = "https://" + s
    try:
        p = parse.urlsplit(s)
        host = (p.hostname or "").lower().rstrip(".")
        port = p.port
    except ValueError:
        raise SetupError(f'"{site}" is not a valid website address.')
    if not host or "." not in host:
        raise SetupError(f'"{site}" is not a website address.')
    root = f"{p.scheme.lower()}://{host}" + (f":{port}" if port else "")
    return root, host[4:] if host.startswith("www.") else host


def same_site(host, bare):
    host = (host or "").lower()
    return host == bare or host.endswith("." + bare)


def robots_sitemaps(root):
    r = get(root + "/robots.txt", max_bytes=500_000, deadline=20)
    text = r["body"].decode("utf-8-sig", "replace") if r["status"] == 200 and not r["error"] else ""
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
    """Return dict(kind, entries [(loc, lastmod)], children, problem, warnings). kind: urlset|index|text|feed|invalid."""
    out = {"kind": "invalid", "entries": [], "children": [], "problem": None, "warnings": []}
    if body.startswith(codecs.BOM_UTF8):
        body = body[len(codecs.BOM_UTF8):]
    head = body[:2000].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<html" in head[:300]:
        out["problem"] = "returns a web page, not a sitemap"
        return out
    if not head.startswith(b"<"):
        lines = [ln.strip() for ln in body.decode("utf-8", "replace").splitlines() if ln.strip()]
        if lines and all(re.match(r"^https?://\S+$", ln) for ln in lines[:100]):
            out.update(kind="text", entries=[(ln, "") for ln in lines])
        else:
            out["problem"] = "is not a sitemap (no XML and not a plain list of addresses)"
        return out
    low = body.lower()
    if b"<!doctype" in low or b"<!entity" in low:
        out["problem"] = "contains a DOCTYPE or entity declarations, which sitemaps must not use"
        return out
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        out["problem"] = f"is not valid XML ({str(e)[:60]})"
        return out
    kind = local(root.tag)
    if kind in ("urlset", "sitemapindex"):
        if "sitemaps.org/schemas/sitemap/0.9" not in root.tag:
            out["warnings"].append("does not use the standard sitemap namespace (xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\")")
        for item in root:
            loc = lastmod = ""
            for el in item:
                name = local(el.tag)
                if name == "loc":
                    loc = (el.text or "").strip()
                elif name == "lastmod":
                    lastmod = (el.text or "").strip()
            if loc:
                if kind == "urlset":
                    out["entries"].append((loc, lastmod))
                else:
                    out["children"].append(loc)
        out["kind"] = "urlset" if kind == "urlset" else "index"
    elif kind in ("rss", "feed"):
        for el in root.iter():
            if local(el.tag) in ("item", "entry"):
                for sub in el:
                    if local(sub.tag) == "link":
                        href = sub.get("href") or (sub.text or "").strip()
                        if href.startswith("http"):
                            out["entries"].append((href, ""))
        out["kind"] = "feed"
    else:
        out["problem"] = f"has an unexpected root element <{kind}>; expected <urlset> or <sitemapindex>"
    return out


def parse_time(value):
    """A lastmod with a time of day as a UTC datetime, or None (date-only values are left alone)."""
    v = value.strip()
    if "T" not in v:
        return None
    v = v.replace("Z", "+00:00")
    v = re.sub(r"(\.\d{1,6})\d*", r"\1", v)
    try:
        t = dt.datetime.fromisoformat(v)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(dt.timezone.utc)


def new_report(url):
    return {"url": url, "final_url": url, "status": None, "kind": "", "urls": 0, "children": [], "problems": [],
            "warnings": [], "url_list": [], "lastmods": {}, "fake_lastmods": 0, "redirect": None}


def read_sitemap(url, depth=0, seen=None):
    """Fetch and validate one sitemap (following an index one level down). Returns a report dict."""
    rep = new_report(url)
    seen = seen if seen is not None else set()
    seen.add(url)
    r = get(url)
    rep["status"] = r["status"]
    rep["busy"] = transient(r)
    if r["error"] and not r["body"]:
        rep["problems"].append(f"could not be loaded: {r['error']}")
        return rep
    if r["status"] != 200:
        rep["problems"].append(f"returned HTTP {r['status']}")
        return rep
    if r["error"]:
        rep["problems"].append(r["error"])
    rep["final_url"] = r["url"]
    a, b = parse.urlsplit(url), parse.urlsplit(r["url"])
    if (a.scheme, a.netloc.lower(), a.path) != (b.scheme, b.netloc.lower(), b.path):
        rep["redirect"] = r["url"]
        if not same_site(b.hostname, (a.hostname or "").lower().removeprefix("www.")):
            rep["problems"].append(f"redirects to another website ({r['url']})")
    if r.get("damaged"):
        rep["problems"].append("is a damaged gzip file (corrupt or cut short); re-create or re-upload it")
        return rep
    try:
        body, big = gunzip(r["body"])
    except DamagedGzip:
        rep["problems"].append("is a damaged gzip file (corrupt or cut short); re-create or re-upload it")
        return rep
    if r["too_big"] or big or len(body) > SITEMAP_LIMIT:
        rep["problems"].append("is larger than the 50MB limit for one sitemap; split it into several files")
        return rep
    p = parse_sitemap(body)
    rep["kind"] = p["kind"]
    rep["warnings"] += p["warnings"]
    if p["problem"]:
        rep["problems"].append(p["problem"])
        return rep
    host = (parse.urlsplit(rep["final_url"]).hostname or "").lower()
    bare = host.removeprefix("www.")
    if p["kind"] == "index":
        kids = p["children"]
        if not kids:
            rep["warnings"].append("is an empty sitemap index")
        if len(kids) > MAX_CHILDREN:
            rep["warnings"].append(f"lists {len(kids)} sitemaps; only the first {MAX_CHILDREN} were read")
        foreign = [k for k in kids if not same_site(parse.urlsplit(k).hostname, bare)]
        if foreign:
            rep["problems"].append(f"lists {len(foreign)} sitemap(s) on another website (e.g. {foreign[0][:80]}); "
                                   "Google requires them on the same site")
        if depth == 0:
            todo = [k for k in kids[:MAX_CHILDREN] if k not in seen and k not in foreign]
            # Gentle on small servers: at most 2 files from the same site at a time, then a slow, one-by-one
            # second try for files that failed because the server was busy.
            with ThreadPoolExecutor(max_workers=CHILD_WORKERS) as pool:
                rep["children"] = list(pool.map(lambda u: read_sitemap(u, depth + 1, seen), todo))
            for n, k in enumerate(rep["children"]):
                if k["problems"] and k.get("busy"):
                    time.sleep(RETRY_WAIT)
                    rep["children"][n] = read_sitemap(k["url"], depth + 1, seen)
            failed = [k for k in rep["children"] if k["problems"]]
            if len(failed) > 3:
                rep["problems"].append(f"{len(failed)} of {len(rep['children'])} child sitemaps could not be read "
                                       f"(e.g. {failed[0]['url']}: {'; '.join(failed[0]['problems'])}). The server may be "
                                       "slow or blocking repeated requests; if Google's report for this sitemap shows no errors, it is our connection")
            for k in rep["children"]:
                if len(failed) > 3 and k["problems"]:
                    rep["url_list"] += k["url_list"]
                    continue
                if k["kind"] == "index":
                    rep["warnings"].append(f"{k['url']} is an index inside an index; Google does not read nested indexes")
                if k["problems"]:
                    rep["problems"].append(f"child sitemap {k['url']} " + "; ".join(k["problems"]))
                for w in k["warnings"]:
                    rep["warnings"].append(f"child sitemap {k['url']} {w}")
                rep["url_list"] += k["url_list"]
                rep["lastmods"].update(k["lastmods"])
                rep["fake_lastmods"] += k["fake_lastmods"]
            rep["urls"] = len(rep["url_list"])
        return rep

    urls = [loc for loc, _ in p["entries"]]
    rep["urls"], rep["url_list"] = len(urls), urls
    now = dt.datetime.now(dt.timezone.utc)
    for loc, lm in p["entries"]:
        t = parse_time(lm) if lm else None
        if t is not None and abs((now - t).total_seconds()) <= FAKE_LASTMOD_WINDOW:
            rep["fake_lastmods"] += 1                   # set to the time of the request; not a real change date
        elif lm:
            rep["lastmods"][loc] = lm
    if not urls:
        rep["warnings"].append("is empty (lists no pages); fine if that section has no pages yet")
    if len(urls) > MAX_URLS:
        rep["problems"].append(f"lists {len(urls)} pages; the limit is {MAX_URLS} per sitemap")
    dupes = len(urls) - len(set(urls))
    if dupes:
        rep["warnings"].append(f"lists {dupes} page address(es) more than once")
    relative = [u for u in urls if not re.match(r"^https?://", u, re.I)]
    if relative:
        rep["problems"].append(f"{len(relative)} addresses are not full URLs (e.g. {relative[0][:60]})")
    foreign = [u for u in urls if re.match(r"^https?://", u, re.I) and not same_site(parse.urlsplit(u).hostname, bare)]
    if foreign:
        rep["warnings"].append(f"{len(foreign)} pages are on another website (e.g. {foreign[0][:80]})")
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
    if declared:
        for url in declared:
            rep["sitemaps"].append(read_sitemap(url))
    else:
        tried = []
        for url in (root + "/sitemap.xml", root + "/sitemap_index.xml", root + "/wp-sitemap.xml"):
            s = read_sitemap(url)
            if not s["problems"] and (s["urls"] or s["children"]):
                rep["sitemaps"].append(s)              # the first working standard address is enough
                break
            if s["status"] not in (404, 410, 0) or (s["status"] == 0 and "not found" not in " ".join(s["problems"])):
                tried.append(s)
        if not rep["sitemaps"]:
            if tried:
                rep["sitemaps"].append(tried[0])       # report the guessed address that exists but is broken
            else:
                rep["problems"].append("no sitemap found (checked robots.txt, /sitemap.xml, /sitemap_index.xml, /wp-sitemap.xml)")
        if rep["sitemaps"] and not rep["sitemaps"][0]["problems"]:
            rep["warnings"].append("robots.txt does not list the sitemap; add a 'Sitemap:' line (most SEO plugins have a setting) so every search engine finds it")

    in_index = {k["url"] for s in rep["sitemaps"] for k in s["children"]}
    for s in rep["sitemaps"]:
        s["is_child"] = s["url"] in in_index
        if s["is_child"]:
            continue                                   # already reported as part of its index
        for p in s["problems"]:
            rep["problems"].append(f"{s['url']} {p}")
        for w in s["warnings"]:
            rep["warnings"].append(f"{s['url']} {w}")
        if s["redirect"] and not s["problems"]:
            where = "robots.txt lists" if declared else "The standard address"
            rep["warnings"].append(f"{where} {s['url']}, which redirects to {s['redirect']}. Update the Sitemap line "
                                   f"(in robots.txt or the SEO plugin's sitemap setting) to the final address; "
                                   f"this tool submits the final address to Google.")
        if s["fake_lastmods"]:
            rep["warnings"].append(f"{s['url']}: {s['fake_lastmods']} page(s) show the current time as their last-modified "
                                   "date; Google ignores dates that don't match real changes, so fix the site to use real edit dates")
    rep["pages"] = len({u for s in rep["sitemaps"] for u in s["url_list"]})
    return rep


def fingerprint(sitemap_report):
    """Changes when pages are added or removed or a real last-modified date changes (fake 'now' dates are ignored)."""
    h = hashlib.sha256()
    for u in sorted(set(sitemap_report["url_list"])):
        h.update(f"{u}\t{sitemap_report['lastmods'].get(u, '')}\n".encode("utf-8", "replace"))
    return h.hexdigest()[:20]


# --------------------------------------------------------------------------- Google login (OAuth, desktop app)
def load_client(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        raise SetupError(f"Could not read the Google client file {path}. Download it from Google Cloud "
                         "(APIs & Services > Credentials > your Desktop client > Download JSON).")
    c = data.get("installed") or data.get("web") if isinstance(data, dict) else None
    if not c or "client_id" not in c:
        raise SetupError("That file is not a Google OAuth client. Create a 'Desktop app' OAuth client and download its JSON.")
    if "installed" not in data:
        raise SetupError("This is a 'Web application' client. Create a 'Desktop app' OAuth client instead.")
    return {"client_id": c["client_id"], "client_secret": c.get("client_secret", "")}


def save_private(path, data):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(path + ".tmp", path)
    os.chmod(path, 0o600)


def error_text(raw):
    """Google's error message from an error body, whatever its shape."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return "", ""
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        reasons = " ".join(str(e.get("reason", "")) for e in err.get("errors", []) if isinstance(e, dict))
        details = " ".join(str(d.get("reason", "")) for d in err.get("details", []) if isinstance(d, dict))
        return str(err.get("message", "")), (reasons + " " + details + " " + str(err.get("status", ""))).strip()
    if isinstance(err, str):
        return str(data.get("error_description") or err), err
    return "", ""


def post_form(url, fields):
    body = parse.urlencode(fields).encode()
    req = request.Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with request.urlopen(req, timeout=TIMEOUT, context=ssl_context()) as r:
            return json.loads(r.read())
    except error.HTTPError as e:
        msg, reason = error_text(e.read())
        e.close()
        if "invalid_grant" in reason or "invalid_grant" in msg:
            raise SetupError("Your Google login has expired or was removed. Run setup again.")
        raise SetupError(f"Google refused the login ({e.code}{': ' + msg if msg else ''}). Run setup again.")
    except (error.URLError, OSError, ValueError) as e:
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
            if not secrets.compare_digest(q.get("state", [""])[0].encode(), state.encode()):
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
        "prompt": "consent select_account", "state": state})
    print("Opening Google sign-in in your browser. If it does not open, visit:\n" + url + "\n")
    if open_browser:
        opened = False
        if sys.platform == "darwin" and os.path.exists("/Applications/Google Chrome.app"):
            opened = subprocess.run(["open", "-a", "Google Chrome", url], capture_output=True).returncode == 0
        if not opened:
            webbrowser.open(url)
    deadline = time.time() + 300
    while "code" not in got and "error" not in got and time.time() < deadline:
        srv.timeout = max(1, deadline - time.time())
        srv.handle_request()
    srv.server_close()
    if "code" not in got:
        raise SetupError("Sign-in did not complete: " + got.get("error", "no answer within 5 minutes") + ".")
    tok = post_form(TOKEN_URL, {"code": got["code"], "client_id": client["client_id"],
                                "client_secret": client["client_secret"], "redirect_uri": redirect,
                                "grant_type": "authorization_code", "code_verifier": verifier})
    if "refresh_token" not in tok:
        raise SetupError("Google did not return a lasting login. Remove this app's access in your Google account and run setup again.")
    email = id_email(tok.get("id_token", ""))
    scope = tok.get("scope") or ""
    if not scope:
        raise SetupError("Google did not say which access was granted, so Search Console access cannot be confirmed. Run setup again.")
    if "webmasters" not in scope:
        raise SetupError("Search Console access was not allowed on Google's screen. Run setup again and tick the Search Console box.")
    save_private(TOKEN_FILE, {"client_id": client["client_id"], "client_secret": client["client_secret"],
                              "refresh_token": tok["refresh_token"], "access_token": tok.get("access_token"),
                              "expires_at": time.time() + int(tok.get("expires_in", 0)) - 60, "email": email,
                              "signed_in": time.time()})
    print(f"Signed in as {email or 'an unknown account'}. The login is stored in {TOKEN_FILE} (readable only by you).")


def id_email(id_token):
    """The account email inside Google's sign-in token (only read, never sent anywhere)."""
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email", "")
    except (IndexError, ValueError):
        return ""


class GoogleError(Exception):
    def __init__(self, code, msg, reason=""):
        super().__init__(msg)
        self.code, self.msg, self.reason = code, msg, reason

    def plain(self):
        text = (self.msg + " " + self.reason).lower()
        if "has not been used" in text or "is disabled" in text or "accessnotconfigured" in text or "service_disabled" in text:
            return "The Search Console API is not switched on in your Google Cloud project (README step 2: APIs & Services > Library > Google Search Console API > Enable)"
        if "insufficient" in text and "scope" in text:
            return "Your Google login was given without Search Console access. Run setup again and allow access"
        if self.code == 401:
            return "Your Google login has expired or was removed. Run setup again"
        if self.code == 403:
            return "Google refused: " + (self.msg or "your account lacks permission for this property") + \
                   " (submitting needs Owner, and sometimes works with Full, access in Search Console)"
        if self.code == 404:
            return "Google does not know this property or sitemap under your account"
        if self.code == 429:
            return "Google is limiting requests right now; try again in a few minutes"
        if self.code >= 500:
            return "Google had a temporary problem; try again later"
        return f"Google error {self.code}: {self.msg[:120]}" if self.code else self.msg


class Google:
    """Minimal Search Console API client (sites and sitemaps)."""

    def __init__(self):
        try:
            with open(TOKEN_FILE) as f:
                self.tok = json.load(f)
            self.tok["refresh_token"]
        except (OSError, ValueError, KeyError, TypeError):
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

    def call(self, method, path, body=None, url=None):
        """One API call; waits and retries on rate limits and Google server errors."""
        for attempt in range(3):
            try:
                headers = {"Authorization": "Bearer " + self.token()}
                data = b"" if method in ("PUT", "DELETE") else None
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    data = json.dumps(body).encode()
                req = request.Request(url or (API + path), method=method, headers=headers, data=data)
                with request.urlopen(req, timeout=TIMEOUT, context=ssl_context()) as r:
                    raw = r.read()
                    return json.loads(raw) if raw.strip() else {}
            except error.HTTPError as e:
                msg, reason = error_text(e.read())
                e.close()
                if e.code == 401 and attempt == 0:
                    self.tok["expires_at"] = 0               # the access token went stale: refresh once
                    continue
                if (e.code == 429 or e.code >= 500) and attempt < 2:
                    time.sleep(RETRY_WAIT * (5 if attempt else 2))
                    continue
                raise GoogleError(e.code, msg, reason)
            except (error.URLError, OSError, ValueError) as e:
                if attempt < 2:
                    time.sleep(RETRY_WAIT)
                    continue
                raise GoogleError(0, f"could not reach Google ({getattr(e, 'reason', e)})")
        raise GoogleError(0, "Google did not answer")

    def sites(self):
        return self.call("GET", "/sites").get("siteEntry", []) or []

    def sitemaps(self, prop):
        return self.call("GET", f"/sites/{parse.quote(prop, safe='')}/sitemaps").get("sitemap", []) or []

    def submit(self, prop, sitemap_url):
        self.call("PUT", f"/sites/{parse.quote(prop, safe='')}/sitemaps/{parse.quote(sitemap_url, safe='')}")

    def inspect(self, prop, page_url):
        """Ask Google's URL Inspection tool whether a page is in Google, and why not."""
        res = self.call("POST", "", body={"inspectionUrl": page_url, "siteUrl": prop}, url=INSPECT_API)
        r = (res.get("inspectionResult") or {}).get("indexStatusResult") or {}
        return {"url": page_url, "verdict": r.get("verdict", "UNKNOWN"), "coverage": r.get("coverageState", ""),
                "last_crawl": (r.get("lastCrawlTime") or "")[:10], "robots": r.get("robotsTxtState", ""),
                "indexing": r.get("indexingState", ""), "fetch": r.get("pageFetchState", "")}

    def remove(self, prop, sitemap_url):
        """Remove a sitemap from Search Console's list (the file on the website is not touched)."""
        self.call("DELETE", f"/sites/{parse.quote(prop, safe='')}/sitemaps/{parse.quote(sitemap_url, safe='')}")


PERM_RANK = {"siteOwner": 3, "siteFullUser": 2, "siteRestrictedUser": 1, "siteUnverifiedUser": 0}
CAN_SUBMIT = ("siteOwner", "siteFullUser")


def property_covers(prop, url):
    if prop.startswith("sc-domain:"):
        return same_site(parse.urlsplit(url).hostname, prop[10:].lower())
    p = prop.lower().rstrip("/")
    return url.lower() == p or url.lower().startswith(p + "/")


def property_for(entries, url):
    """The Search Console property that covers this address, preferring higher access, then domain properties."""
    best = None
    for e in entries:
        if property_covers(e.get("siteUrl", ""), url):
            score = (PERM_RANK.get(e.get("permissionLevel"), 0), e.get("siteUrl", "").startswith("sc-domain:"))
            if best is None or score > best[0]:
                best = (score, e)
    return best[1] if best else None


# --------------------------------------------------------------------------- pages added or removed since last run
def pages_file(domain):
    return os.path.join(URLS_DIR, re.sub(r"[^a-z0-9.-]", "_", domain.lower()) + ".txt.gz")


def load_pages(domain):
    try:
        with gzip.open(pages_file(domain), "rt", encoding="utf-8") as f:
            return set(f.read().split("\n")) - {""}
    except (OSError, EOFError):
        return None


def save_pages(domain, pages):
    os.makedirs(URLS_DIR, exist_ok=True)
    tmp = pages_file(domain) + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        f.write("\n".join(sorted(pages)))
    os.replace(tmp, pages_file(domain))


def page_changes(rep, save=True):
    """Compare this run's pages with the last run's. Skipped when a sitemap could not be read,
    so a temporary failure is never reported as hundreds of removed pages."""
    if not rep["root"] or rep["problems"] or not rep["sitemaps"]:
        return None
    now = {u for s in rep["sitemaps"] for u in s["url_list"]}
    before = load_pages(rep["domain"])
    if save:
        save_pages(rep["domain"], now)
    if before is None:
        return {"first_run": True, "new": [], "new_count": 0, "removed": [], "removed_count": 0}
    new, gone = sorted(now - before), sorted(before - now)
    return {"first_run": False, "new": new[:200], "new_count": len(new), "removed": gone[:200], "removed_count": len(gone)}


def inspect_new_pages(rep, google, props, limit):
    """Check up to `limit` new pages in Google's URL Inspection tool."""
    ch = rep.get("changes")
    if not ch or not ch["new"] or limit <= 0:
        return
    found = []
    for url in ch["new"][:limit]:
        e = property_for(props, url)
        if not e or e.get("permissionLevel") not in CAN_SUBMIT:
            continue
        try:
            found.append(google.inspect(e["siteUrl"], url))
        except GoogleError as err:
            rep["warnings"].append(f"could not check new pages in Google: {err.plain()}")
            break
    rep["inspections"] = found
    missing = [i for i in found if i["verdict"] != "PASS"]
    if missing:
        rep["warnings"].append(f"{len(missing)} of {len(found)} new pages checked are not in Google yet")


# --------------------------------------------------------------------------- state and the run
def load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_sites(path, only=None):
    raw = [only] if only else None
    if raw is None:
        try:
            with open(path, encoding="utf-8-sig") as f:
                lines = f.read().splitlines()
        except OSError:
            raise SetupError(f"No site list at {path}. Create it with one website per line.")
        raw = []
        for ln in lines:
            ln = re.sub(r"(^|\s)#.*$", "", ln).strip()
            raw += [x for x in re.split(r"[,\s]+", ln) if x]
    sites, seen = [], set()
    for item in raw:
        try:
            key = site_root(item)[1]
        except SetupError:
            key = item.lower()
        if key not in seen:                               # example.com, www.example.com, https://example.com/ are one site
            seen.add(key)
            sites.append(item)
    if not sites:
        raise SetupError(f"{path} has no websites in it.")
    return sites


def check_with_google(rep, google, props, state, force, dry_run):
    g = {"property": None, "permission": None, "submitted": [], "would_submit": [], "skipped": [], "status": [], "errors": []}
    rep["google"] = g
    top = [s for s in rep["sitemaps"] if not s.get("is_child")]
    if not top:
        return
    used = {}
    for s in top:
        target = s["final_url"] if s["redirect"] and not s["problems"] else s["url"]
        e = property_for(props, target)
        if not e:
            host = (parse.urlsplit(target).hostname or "").lower()
            twin = "www." + host if not host.startswith("www.") else host[4:]
            near = [x["siteUrl"] for x in props if twin in x.get("siteUrl", "").lower() or host in x.get("siteUrl", "").lower()]
            hint = (f"; your property is {near[0]}, so the sitemap address should use the same www/non-www form "
                    "(update the Sitemap line in robots.txt), or add a Domain property") if near else ""
            g["errors"].append(f"no Search Console property under your Google account covers {target}{hint}")
            continue
        prop, perm = e["siteUrl"], e.get("permissionLevel")
        g["property"], g["permission"] = g["property"] or prop, g["permission"] or perm
        if prop not in used:
            try:
                used[prop] = {k.get("path"): k for k in google.sitemaps(prop)}
            except GoogleError as err:
                g["errors"].append(err.plain())
                used[prop] = None
        known = used[prop]
        if known is None:
            continue
        key = f"{prop}|{target}"
        if s["problems"]:
            g["skipped"].append({"sitemap": target, "why": "not submitted because it has problems"})
            continue
        fp = fingerprint(s)
        if force:
            reason = "forced"
        elif target not in known:
            reason = "new to Google"
        elif key not in state:
            # Google already reads this sitemap; just remember how it looks now, so later changes are noticed.
            if not dry_run:
                state[key] = {"fingerprint": fp, "baseline": time.strftime("%Y-%m-%d %H:%M"), "pages": s["urls"]}
            g["skipped"].append({"sitemap": target, "why": "already known to Google; starting point saved"})
            continue
        elif state[key].get("fingerprint") != fp:
            reason = "pages changed since the last check"
        else:
            g["skipped"].append({"sitemap": target, "why": "unchanged"})
            continue
        if perm not in CAN_SUBMIT:
            g["errors"].append(f"{target}: your access to {prop} is '{(perm or 'unknown').replace('site', '')}', which cannot submit sitemaps")
            continue
        if dry_run:
            g["would_submit"].append({"sitemap": target, "why": reason})
            continue
        try:
            google.submit(prop, target)
            g["submitted"].append({"sitemap": target, "why": reason})
            state[key] = {"fingerprint": fp, "submitted": time.strftime("%Y-%m-%d %H:%M"), "pages": s["urls"]}
        except GoogleError as err:
            g["errors"].append(f"{target}: {err.plain()}")
    for prop, known in used.items():
        if known is None:
            continue
        try:
            listed = google.sitemaps(prop) if g["submitted"] else list(known.values())
        except GoogleError:
            listed = list(known.values())
        for k in listed:
            if not same_site(parse.urlsplit(k.get("path", "")).hostname, rep["domain"]):
                continue
            contents = k.get("contents") or [{}]
            errs, warns = int(k.get("errors") or 0), int(k.get("warnings") or 0)
            g["status"].append({
                "sitemap": k.get("path"), "last_submitted": (k.get("lastSubmitted") or "")[:16].replace("T", " "),
                "last_read_by_google": (k.get("lastDownloaded") or "")[:16].replace("T", " "),
                "pending": bool(k.get("isPending")), "errors": errs, "warnings": warns,
                "pages_submitted": sum(int(c.get("submitted") or 0) for c in contents)})
            if errs:
                rep["problems"].append(f"Google reports {errs} error(s) in {k.get('path')}; open Search Console > Sitemaps")


def run(sites, use_google=True, force=False, dry_run=False, inspect_limit=INSPECT_DEFAULT):
    state = load_state()
    RUN_NOTES.clear()
    google = Google() if use_google else None
    if google:
        age = (time.time() - google.tok.get("signed_in", time.time())) / 86400
        if age >= LOGIN_WARN_DAYS:
            RUN_NOTES.append(f"Your Google sign-in is {age:.0f} days old; apps in 'Testing' are signed out after 7 days. "
                             "Run setup again soon (or publish the app in Google Cloud).")
    props = google.sites() if google else []
    if google and not props:
        raise SetupError("Your Google account has no Search Console properties. Sign in with the account that has access to the client sites.")

    def one(site):
        try:
            return discover(site)
        except SetupError as e:
            msg = str(e)
        except Exception as e:                            # one bad site must never stop the others
            msg = f"the check stopped unexpectedly ({e.__class__.__name__}: {str(e)[:80]})"
        return {"site": site, "root": "", "domain": "", "sitemaps": [], "problems": [msg], "warnings": [],
                "robots_lists_sitemap": False, "google": None, "pages": 0}

    with ThreadPoolExecutor(max_workers=3) as pool:
        reports = list(pool.map(one, sites))
    for rep in reports:
        rep["changes"] = page_changes(rep, save=bool(google) and not dry_run)   # only real Google runs move the baseline
        rep["inspections"] = []
    try:
        for rep in reports:
            if google and rep["root"]:
                try:
                    check_with_google(rep, google, props, state, force, dry_run)
                    inspect_new_pages(rep, google, props, inspect_limit)
                except SetupError as e:                  # e.g. the login could not be refreshed mid-run
                    rep.setdefault("google", None)
                    rep["google"] = rep["google"] or {"property": None, "permission": None, "submitted": [],
                                                      "would_submit": [], "skipped": [], "status": [], "errors": []}
                    rep["google"]["errors"].append(str(e))
                    for later in reports[reports.index(rep) + 1:]:
                        if later["root"]:
                            later["google"] = {"property": None, "permission": None, "submitted": [], "would_submit": [],
                                               "skipped": [], "status": [], "errors": ["not checked: " + str(e)]}
                    break
    finally:
        if google and not dry_run:
            save_private(STATE_FILE, state)               # always record what was already submitted
    return reports


def has_problem(r):
    return bool(r["problems"] or (r["google"] and r["google"]["errors"]))


def report_text(reports, dry_run=False):
    lines = [f"SITEMAP CHECK - {time.strftime('%d %b %Y, %H:%M')}" + (" (dry run: nothing sent to Google)" if dry_run else ""), ""]
    bad = [r for r in reports if has_problem(r)]
    sent = sum(len(r["google"]["submitted"]) for r in reports if r["google"])
    would = sum(len(r["google"]["would_submit"]) for r in reports if r["google"])
    lines.append(f"Sites: {len(reports)}    With problems: {len(bad)}    Submitted to Google: {sent}"
                 + (f"    Would submit: {would}" if dry_run else ""))
    added = sum((r.get("changes") or {}).get("new_count", 0) for r in reports)
    removed = sum((r.get("changes") or {}).get("removed_count", 0) for r in reports)
    if any(r.get("changes") and not r["changes"]["first_run"] for r in reports):
        lines.append(f"Pages added since last run: {added}    Pages removed: {removed}")
    for n in RUN_NOTES:
        lines.append("NOTE: " + n)
    lines.append("")
    for r in sorted(reports, key=lambda r: (not has_problem(r), r["site"])):
        top = [s for s in r["sitemaps"] if not s.get("is_child")]
        kids = sum(len(s["children"]) for s in top)
        mark = "PROBLEM" if has_problem(r) else ("note" if r["warnings"] else "ok")
        lines.append(f"[{mark}] {r['site']}: {len(top)} sitemap(s)" + (f" ({kids} inside)" if kids else "")
                     + f", {r.get('pages', 0)} unique pages")
        for p in r["problems"]:
            lines.append(f"    problem: {p}")
        for w in r["warnings"]:
            lines.append(f"    note: {w}")
        ch = r.get("changes")
        if ch and ch["first_run"]:
            lines.append("    pages: list saved; new and removed pages will be shown from the next run")
        elif ch and (ch["new_count"] or ch["removed_count"]):
            lines.append(f"    pages: {ch['new_count']} new, {ch['removed_count']} removed since last run")
            for u in ch["new"][:5]:
                lines.append(f"      + {u}")
            for u in ch["removed"][:5]:
                lines.append(f"      - {u}")
        for i in r.get("inspections") or []:
            state_text = "in Google" if i["verdict"] == "PASS" else (i["coverage"] or i["verdict"].lower())
            lines.append(f"    Google index: {i['url']} - {state_text}" + (f" (last crawled {i['last_crawl']})" if i["last_crawl"] else ""))
        g = r["google"]
        if g:
            if g["property"]:
                lines.append(f"    Google property: {g['property']} ({(g['permission'] or '').replace('site', '')})")
            for s in g["submitted"]:
                lines.append(f"    submitted: {s['sitemap']} ({s['why']})")
            for s in g["would_submit"]:
                lines.append(f"    would submit: {s['sitemap']} ({s['why']})")
            for s in g["skipped"]:
                if s["why"] not in ("unchanged", "already known to Google; starting point saved"):
                    lines.append(f"    not submitted: {s['sitemap']} ({s['why']})")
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
    drop = ("url_list", "children", "lastmods")
    slim = [{**{k: v for k, v in r.items() if k != "sitemaps"},
             "sitemaps": [{k: v for k, v in s.items() if k not in drop} for s in r["sitemaps"]]} for r in reports]
    with open(os.path.join(REPORTS, f"sitemaps-{stamp}.json"), "w") as f:
        json.dump(slim, f, indent=1)
    path = os.path.join(REPORTS, f"sitemaps-{stamp}.txt")
    with open(path, "w") as f:
        f.write(text + "\n")
    return path, slim


def notify(reports):
    """A macOS notification when something needs attention (turn off with SITEMAP_NO_NOTIFY=1)."""
    if sys.platform != "darwin" or os.environ.get("SITEMAP_NO_NOTIFY"):
        return
    bad = sum(1 for r in reports if has_problem(r))
    missing = sum(1 for r in reports for i in (r.get("inspections") or []) if i["verdict"] != "PASS")
    parts = ([f"{bad} site(s) with problems"] if bad else []) + ([f"{missing} new page(s) not in Google"] if missing else []) \
        + (["Google sign-in expires soon"] if RUN_NOTES else [])
    if parts:
        msg = ", ".join(parts) + ". See the report in sitemap-submitter/data/reports."
        subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "Sitemap check"'], capture_output=True)


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    if any(a in ("-h", "--help") for a in argv):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    opts = {"site": None, "sites": SITES_FILE, "json": False, "force": False, "dry-run": False, "inspect": str(INSPECT_DEFAULT)}
    pos = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("--json", "--force", "--dry-run"):
            opts[a[2:]] = True
        elif a.split("=", 1)[0] in ("--site", "--sites", "--inspect") and "=" in a:
            opts[a[2:].split("=", 1)[0]] = a.split("=", 1)[1]
        elif a in ("--site", "--sites", "--inspect"):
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
            g = Google()
            entries = g.sites()
            if not opts["json"] and g.tok.get("email"):
                print("Google account:", g.tok["email"])
            if opts["json"]:
                print(json.dumps(entries, indent=1))
            else:
                for e in sorted(entries, key=lambda e: e.get("siteUrl", "")):
                    print(f"{e.get('siteUrl'):45} {e.get('permissionLevel', '').replace('site', '')}")
                if not entries:
                    print("No Search Console properties under this Google account. If your client sites are in another "
                          "account, run setup again and pick that account.")
            return 0
        if cmd == "remove":
            if len(pos) != 2:
                raise SetupError("Usage: python3 sitemap_submitter.py remove PROPERTY SITEMAP_URL  "
                                 "(e.g. remove sc-domain:example.com https://example.com/old-sitemap.xml)")
            g = Google()
            known = [k.get("path") for k in g.sitemaps(pos[0])]
            if pos[1] not in known:
                raise SetupError(f"{pos[1]} is not in the Sitemaps list of {pos[0]}. Listed: " + (", ".join(known) or "none"))
            g.remove(pos[0], pos[1])
            print(f"Removed {pos[1]} from Search Console ({pos[0]}). The file on the website was not changed; "
                  "to undo, run the tool with --force or submit it again in Search Console.")
            return 0
        if cmd not in ("check", "run"):
            raise SetupError(f"Unknown command '{cmd}'. Use check, setup, sites, run or remove.")
        if not opts["inspect"].isdigit():
            raise SetupError("--inspect needs a number (how many new pages per site to check in Google; 0 turns it off).")
        reports = run(read_sites(opts["sites"], opts["site"]), use_google=(cmd == "run"),
                      force=opts["force"], dry_run=opts["dry-run"], inspect_limit=int(opts["inspect"]))
        text = report_text(reports, dry_run=opts["dry-run"])
        path, slim = save_report(reports, text)
        if opts["json"]:
            print(json.dumps(slim, indent=1))
        else:
            print(text + f"\n\nSaved: {path}")
        notify(reports)
        return 1 if any(has_problem(r) for r in reports) else 0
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
