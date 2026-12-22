# Sitemap Submitter

**Keeps every client's sitemap healthy and in Google, automatically, for agencies and freelancers who look after many websites.** One command checks all your client websites' sitemaps, tells Google about new or changed ones through the official Search Console API, shows which pages were added or removed, and checks whether the new pages are actually in Google.

Python 3 only; nothing to install.

```
python3 sitemap_submitter.py check   # validate every sitemap, no Google login needed
python3 sitemap_submitter.py run     # also read Google's status and submit what changed
```

Sample output of `run`:

```
SITEMAP CHECK - 27 Nov 2026, 09:45

Sites: 3    With problems: 1    Submitted to Google: 1
Pages added since last run: 12    Pages removed: 2

[PROBLEM] example-store.com: 1 sitemap(s) (4 inside), 1,204 unique pages
    problem: Google reports 1 error(s) in https://example-store.com/old-sitemap.xml; open Search Console > Sitemaps
[note] example-clinic.com: 1 sitemap(s), 86 unique pages
    note: robots.txt lists http://example-clinic.com/sitemap1.xml, which redirects to https://example-clinic.com/sitemap.xml.
          Update the Sitemap line (in robots.txt or the website's sitemap plugin setting) to the final address.
    pages: 12 new, 2 removed since last run
    Google index: https://example-clinic.com/new-service - Discovered - currently not indexed
    submitted: https://example-clinic.com/sitemap.xml (pages changed since the last check)
[ok] example-law.com: 1 sitemap(s) (11 inside), 143 unique pages
```

The example uses made-up websites.

## Results

- **Checked 23 client websites and about 241,000 pages in 88 seconds**, by reading each site's sitemaps the way search engines do and running every check on your own computer.
- **Found 6 real sitemap problems across client sites in its first week**, including outdated sitemap addresses in robots.txt, a sitemap that no longer existed, fake "last modified" dates and a www/non-www mismatch, by checking each sitemap against what Google and the sitemap rules expect.
- **Submitted 18 new or changed sitemaps in its first week and skipped every unchanged one**, by remembering each sitemap's pages and submitting only when they really change.
- **Brought false "broken sitemap" reports on 3 client sites down to zero**, by limiting how many files it loads from one server at a time and retrying calmly when a server is busy.
- **Closed all 5 high and 9 medium issues from an independent review**, locked in by 54 automated tests.

## Why not "ping" Google?

Google switched off its sitemap ping address in 2023 ([announcement](https://developers.google.com/search/blog/2023/06/sitemaps-lastmod-ping)). The supported ways are Search Console (which this tool uses through its API) and a `Sitemap:` line in robots.txt (which this tool checks).

Submitting the same sitemap again does not make Google crawl faster; Google re-reads sitemaps on its own schedule. So this tool only submits a sitemap when it is **new to Google** or its **pages have changed** (pages added or removed, or a real last-modified date changed), and its main job is catching broken sitemaps early. Last-modified dates that are just the time of the request are ignored and reported, because Google ignores them too.

## What it checks for every site

- Finds the sitemaps: the `Sitemap:` lines in robots.txt, or `/sitemap.xml`, `/sitemap_index.xml`, `/wp-sitemap.xml`
- Loads each one (including sitemap indexes, their child sitemaps and `.gz` files) and reports problems: not loading, a web page instead of a sitemap, invalid XML, over 50,000 pages or 50MB, child sitemaps or pages on another website, duplicate addresses, fake last-modified dates
- When a sitemap address redirects, it tells you which robots.txt or sitemap-plugin line to update, and submits the final address
- Notes when robots.txt doesn't list the sitemap
- With Google connected: which Search Console property covers the site and your access level, what Google reports (last read, pages, errors, warnings), and submits new or changed sitemaps

## What each run tells you

- **Pages added and removed** on each client's site since the last run, with examples
- **Whether new pages are in Google**: up to 10 new pages per site are checked with Google's URL Inspection tool, which says "Submitted and indexed" or why not (for example "Discovered - currently not indexed"). Google allows 2,000 checks a day per property; change the number with `--inspect N`, or `--inspect 0` to turn it off
- **A desktop alert** when a site has problems, new pages aren't in Google, or your Google sign-in is about to expire
- A warning when the Google sign-in is 6 days old (apps in "Testing" are signed out after 7)

If a sitemap can't be read on a run, its page list is left as it was, so a temporary failure is never reported as removed pages.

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
| Take a dead sitemap off Search Console's list | `python3 sitemap_submitter.py remove PROPERTY SITEMAP_URL` |
| Run every day at 09:45 automatically | `./install_schedule.sh` (remove with `./install_schedule.sh remove`) |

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

**Access level:** Google's help pages disagree on this. The Sitemaps report page says you need **Owner** access to submit ([help](https://support.google.com/webmasters/answer/7451001)); the permissions table lists submitting for both Owner and **Full** users ([help](https://support.google.com/webmasters/answer/2453966)). "Restricted" users can only read. If a submission is refused, the report says so; ask the client to make you an Owner.

**Google Workspace accounts:** if you sign in with a company Google Workspace account, you can choose **Internal** in step 3 instead. Then there is no test-user list, no 7-day sign-out and no "unverified app" screen.

**Where data is kept:** the login, run history and reports live in `data/` next to the tool (or wherever the `SITEMAP_DATA` setting points). The saved login file also stores the OAuth client id and secret; the file is private (0600) and gitignored.

## Tests

`python3 -m unittest discover -s tests`: 54 tests using fake websites and a fake Search Console, so nothing real is contacted.

## Licence

MIT. See [LICENSE](LICENSE).
