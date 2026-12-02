"""The network adapter — the only module allowed to import JobSpy or touch
urllib. Everything the pipeline needs from a job board comes through here as
a plain list of dicts, so the rest of the engine never has to know JobSpy
exists.

JobSpy is imported inside `scrape()`, not at module scope, so this file
imports cleanly (and every test, `--dry-run`, and `--check` run cleanly)
without the dependency on the path at all.
"""
from __future__ import annotations

import re
import sys
import urllib.error
import urllib.request

_NAN_LIKE = ("nan", "NaT", "None", "<NA>")

# A backslash before any ASCII punctuation character — markdown's escape rule.
# Deliberately NOT a backslash before anything: `C:\new` and `\d+` appear in real
# postings, and stripping those backslashes would silently edit a path or a regex
# a posting quoted on purpose.
_MD_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")

_USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")


def unescape_markdown(text):
    """Remove markdown backslash escapes from a posting body.

    **This is the one place in the repo that knows a description is markdown**,
    and it is why the rest of the engine can treat a body as plain prose. A live
    LinkedIn scrape hands back `description` as markdown, and JobSpy escapes its
    punctuation, so the wire text reads:

        "This is a fully on\\-site position"

    Every kill pattern downstream is written against prose — `on-?site`,
    `in[- ]office`, `remote[- ]first`, `100 ?% remote` — and none of them match
    across a backslash. The on-site rule returned NO flags on real postings while
    passing every prose fixture in the suite, which is the failure this closes.

    The normalisation lives here rather than in `rules_engine` or `pipeline` for
    two reasons: this module is already the only one that knows what JobSpy is, and
    the pipeline stays a pure function over plain text, so nothing downstream has
    to remember to clean its input. It also means a body is unescaped BEFORE it is
    fingerprinted, so an original and a repost cannot differ by punctuation alone.
    """
    if text is None:
        return None
    return _MD_ESCAPE.sub(r"\1", str(text))


def _normalize_frame_rows(frames) -> list:
    """Flatten JobSpy's per-query DataFrames into plain dicts.

    A `None` frame (a query that returned nothing) is skipped. Within a row,
    any value whose str() reads as pandas' various flavors of "no value"
    (NaN, NaT, None, <NA>) becomes a real `None`, and `date_posted` is
    truncated to its date portion — JobSpy hands back a full timestamp, and
    downstream only ever wants the day.

    `description` additionally has its markdown escapes removed here — see
    `unescape_markdown`. Only `description`: a title or a location arrives as a
    plain string, and touching those would be a second normalisation point with
    no reason to exist.
    """
    rows = []
    for frame in frames:
        if frame is None:
            continue
        for _, row in frame.iterrows():
            d = {k: (None if str(v) in _NAN_LIKE else v)
                 for k, v in row.to_dict().items()}
            if d.get("date_posted") is not None:
                d["date_posted"] = str(d["date_posted"])[:10]
            if "description" in d:
                d["description"] = unescape_markdown(d["description"])
            rows.append(d)
    return rows


_REMOTE_WORDS = re.compile(r"\bremote\b|work from home|\bwfh\b", re.I)


def enrich_eligible(rows, cfg, seen, fetch, pause, max_consecutive_failures=5) -> list:
    """Fetch a full description only for rows that can actually be queued.

    The search list is cheap; each job page is one more LinkedIn request, and
    fetching every result tripped LinkedIn's 429 throttling (2026-11-28 to 12-01:
    runs crawled for an hour in retry backoff and looked hung). So a row gets a
    detail fetch only if it is new (not in `seen`), passes the title filter, and
    its company is not excluded. Everything else passes through untouched; the
    pipeline drops it exactly as before.

    An eligible row whose fetch fails is held back rather than queued without a
    body: every kill rule reads the body, so a bodyless row would dodge them all,
    and the pipeline would record it as seen and never look again. Held back, it
    gets another chance on the next run's window. After `max_consecutive_failures`
    failures in a row the remaining fetches are skipped, loudly.
    """
    from engine.radar.pipeline import excluded
    from engine.radar.rules_engine import title_passes

    out, fetched_ids = [], set()
    held = skipped = failures_in_a_row = fetched_ok = 0
    throttled = False
    for r in rows:
        rid = r.get("id")
        if rid in fetched_ids:
            continue                       # same posting from two queries
        eligible = (rid and rid not in seen and title_passes(r.get("title"), cfg)
                    and not excluded(r.get("company"), cfg.exclusions))
        if not eligible:
            out.append(r)
            continue
        fetched_ids.add(rid)
        if throttled:
            skipped += 1
            continue
        details = fetch(rid) or {}
        desc = details.get("description")
        if not desc:
            held += 1
            failures_in_a_row += 1
            if failures_in_a_row >= max_consecutive_failures:
                throttled = True
            continue
        failures_in_a_row = 0
        fetched_ok += 1
        desc = unescape_markdown(desc)
        r = dict(r, description=desc,
                 is_remote=bool(r.get("is_remote")) or bool(_REMOTE_WORDS.search(desc)))
        out.append(r)
        pause()
    print(f"radar: fetched {fetched_ok} job descriptions "
          f"({held} failed, held for next run; {skipped} skipped)")
    if throttled:
        print(f"radar: THROTTLED — {max_consecutive_failures} description fetches failed "
              f"in a row; stopped early. {held + skipped} postings held for the next run.")
    return out


def _list_rows(cfg) -> list:
    """The cheap pass: every configured query against JobSpy, search list only,
    no job pages. A query that raises (rate limit, bot wall, transient network
    error) is reported and skipped — one bad query must not sink the rest."""
    import jobspy

    frames = []
    for term in cfg.queries:
        try:
            frames.append(jobspy.scrape_jobs(
                site_name=cfg.sites,
                search_term=term,
                location=cfg.search_location,
                results_wanted=cfg.results_per_query,
                hours_old=cfg.hours_old,
                linkedin_fetch_description=False,
            ))
        except Exception as e:
            print(f"  query '{term}' failed: {e}")
    return _normalize_frame_rows(frames)


def _linkedin_fetch():
    """A one-posting description fetcher built on JobSpy's LinkedIn job-page
    parser, so the HTML-to-markdown conversion matches what the engine has
    always received."""
    from types import SimpleNamespace

    from jobspy.linkedin import LinkedIn
    from jobspy.model import DescriptionFormat

    li = LinkedIn()
    li.scraper_input = SimpleNamespace(description_format=DescriptionFormat.MARKDOWN)

    def fetch(rid):
        try:
            return li._get_job_details(str(rid).removeprefix("li-"))
        except Exception as e:
            print(f"  description fetch {rid} failed: {e}")
            return {}
    return fetch


def scrape(cfg) -> list:
    """Search lists first, then descriptions only for rows that can be queued."""
    import random
    import time

    from engine.radar.state import load_state

    rows = _list_rows(cfg)
    return enrich_eligible(rows, cfg, seen=load_state(cfg.state_file),
                           fetch=_linkedin_fetch(),
                           pause=lambda: time.sleep(random.uniform(1.5, 3.5)))


def http_fetch(url, timeout=15):
    """Thin network adapter for check_postings. Returns (status, body).

    HTTPError carries the status we care about (404/410 are the real
    signal), so it is unwrapped rather than raised. Anything else propagates
    — the caller (check_postings) turns an unexpected exception into
    "unknown" rather than a crash.
    """
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
