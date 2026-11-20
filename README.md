# Sitemap Submitter

Checks every client website's sitemaps and submits new or changed ones to Google through the official Search Console API, then reports what Google says about each sitemap.

Python 3 only; nothing to install.

## Why not "ping" Google?

Google switched off its sitemap ping address in 2023 ([announcement](https://developers.google.com/search/blog/2023/06/sitemaps-lastmod-ping)). The supported ways are Search Console (which this tool uses through its API) and a `Sitemap:` line in robots.txt (which this tool checks).

Submitting the same sitemap again does not make Google crawl faster; Google re-reads sitemaps on its own schedule. So this tool only submits a sitemap when it is **new to Google** or its **pages have changed**, and its main job is catching broken sitemaps early.

## What it checks for every site

- Finds the sitemaps: the `Sitemap:` lines in robots.txt, or `/sitemap.xml`, `/sitemap_index.xml`, `/wp-sitemap.xml`
- Loads each one (including sitemap indexes, their child sitemaps and `.gz` files) and reports problems: not loading, a web page instead of a sitemap, invalid XML, over 50,000 pages, pages on another website, addresses that redirect
- Notes when robots.txt doesn't list the sitemap
- With Google connected: which Search Console property covers the site and your access level, what Google reports (last read, pages, errors, warnings), and submits new or changed sitemaps

## Commands

| What | Command |
|---|---|
| Check all sites (no Google login needed) | `python3 sitemap_submitter.py check` |
| Check one site | `python3 sitemap_submitter.py check --site example.com` |
| Connect Google (once) | `python3 sitemap_submitter.py setup ~/Downloads/client_secret_....json` |
| See the Search Console properties you can access | `python3 sitemap_submitter.py sites` |
| Preview what would be submitted | `python3 sitemap_submitter.py run --dry-run` |
| Check and submit | `python3 sitemap_submitter.py run` |
| Submit even if unchanged | `python3 sitemap_submitter.py run --force` |

Add `--json` for machine-readable output (for n8n or other tools). Exit codes: 0 all fine, 1 problems found, 2 setup or input error. Reports are saved in `data/reports/`.

The site list is `sites.txt`, one website per line; `#` starts a note.

## Connecting Google (one time, about 10 minutes)

1. Go to [console.cloud.google.com](https://console.cloud.google.com), sign in with the Google account that has Search Console access to your clients, and **create a project** (for example "Sitemap Submitter").
2. **APIs & Services > Library**: search for **Google Search Console API** and click **Enable**.
3. **Google Auth Platform** (or "OAuth consent screen"): choose **External**, give the app a name and your email, then under **Audience** add your own Gmail as a **test user**.
4. Still under **Audience**, click **Publish app** so it is "In production". Otherwise Google signs you out every 7 days. Because only you use it, Google won't review it; at sign-in you'll see "Google hasn't verified this app": click **Advanced > Go to … (unsafe)**. It is your own app.
5. **Credentials > Create credentials > OAuth client ID**, application type **Desktop app**. Click **Download JSON**.
6. Run `python3 sitemap_submitter.py setup` followed by the downloaded file's path. A browser tab opens: choose your account and allow access to Search Console.
7. Run `python3 sitemap_submitter.py sites` to confirm your client properties are listed, then `run --dry-run`.

The login is saved in `data/google-token.json`, readable only by your Mac user account. To disconnect, delete that file and remove the app at [myaccount.google.com/permissions](https://myaccount.google.com/permissions).

**Access level:** to submit a sitemap your account needs **Owner** or **Full** access to the client's Search Console property; "Restricted" users can only read. The report tells you when access is too low.

## Tests

`python3 -m unittest discover -s tests`: 19 tests using fake websites and a fake Search Console, so nothing real is contacted.
