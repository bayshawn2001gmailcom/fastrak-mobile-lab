#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fastrak Mobile Lab — Weekly SEO Automation (static-site edition)
Run: python tools/seo_audit.py
Requires: pip install requests

History: the site moved off WordPress to a static Cloudflare Pages site.
The old version of this script enumerated pages/posts through the WP REST
API (wp-json) and auto-fixed issues via Rank Math / WP writes. That API is
gone (404), so this rewrite:

  * enumerates pages from the live sitemap (sitemap_index.xml / sitemap.xml)
  * fetches each page's served HTML and extracts title / meta description /
    headings / word count / HTTP status
  * is REPORT-ONLY for the checks that used to auto-fix: meta description
    problems, duplicate-style URLs, and duplicate meta tags are flagged in
    the report for manual fixing in the site source. There is no static-site
    equivalent of the old Rank Math meta writes, 301 creation, or trashing
    duplicate posts.
  * keeps the sitemap redirect health check unchanged.

No credentials are required. WP_SITE may be set to override the site URL
(default https://fastrakmobilelab.com); it is used only as a plain URL.
"""
import os
import re
import time
import requests
from datetime import date
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MAX_DESC_LEN = 155
RATE_LIMIT_SLEEP = 0.1
# Reports go to repo root /seo_reports/, not inside tools/
REPORTS_DIR = Path(__file__).parent.parent / "seo_reports"
FALLBACK_DESC_TEMPLATE = (
    "{title} — Fastrak Mobile Lab provides certified mobile phlebotomy, "
    "drug testing, and DNA collection services in Gwinnett County and metro Atlanta, GA."
)
DUPLICATE_SLUG_RE = re.compile(r"^(.+)-(\d+)$")

SITE_URL = os.getenv("WP_SITE", "https://fastrakmobilelab.com").rstrip("/")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "FastrakSEOBot/1.0"})


def log(prefix, msg):
    print(f"{prefix}  {msg}")


def trim_to_word_boundary(text, max_len):
    if len(text) <= max_len:
        return text
    cut = text[:max_len - 1].rsplit(" ", 1)[0]
    return cut.rstrip(".,;:") + "..."


# ---------------------------------------------------------------------------
# Sitemap enumeration
# ---------------------------------------------------------------------------

def fetch_sitemap_urls():
    """Return (sitemap_found, [page_urls]) from the site's sitemap(s)."""
    candidates = [f"{SITE_URL}/sitemap_index.xml", f"{SITE_URL}/sitemap.xml"]
    sitemap_content = None
    for candidate in candidates:
        try:
            resp = SESSION.get(candidate, timeout=20)
            if resp.status_code == 200 and resp.content:
                sitemap_content = resp.text
                log("[OK]", f"Sitemap found: {candidate}")
                break
        except Exception:
            continue

    if not sitemap_content:
        log("[WARN]", "No sitemap found at expected locations")
        return False, []

    all_locs = re.findall(r"<loc>\s*(https?://[^\s<]+)\s*</loc>", sitemap_content)
    sub_sitemaps = [u for u in all_locs if u.endswith(".xml")]
    page_urls = [u for u in all_locs if not u.endswith(".xml")]

    for sub_url in sub_sitemaps:
        try:
            resp = SESSION.get(sub_url, timeout=20)
            if resp.status_code == 200:
                sub_urls = re.findall(r"<loc>\s*(https?://[^\s<]+)\s*</loc>", resp.text)
                page_urls.extend([u for u in sub_urls if not u.endswith(".xml")])
            time.sleep(RATE_LIMIT_SLEEP)
        except Exception:
            continue

    page_urls = list(dict.fromkeys(page_urls))
    log("[INFO]", f"Sitemap lists {len(page_urls)} page URLs")
    return True, page_urls


# ---------------------------------------------------------------------------
# Live page parsing
# ---------------------------------------------------------------------------

class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts = []
        self.descriptions = []
        self.headings = []          # list of (level, text)
        self.text_parts = []
        self._in_title = False
        self._heading_level = None
        self._heading_parts = []
        self._skip_depth = 0        # inside script/style

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            attr_dict = dict(attrs)
            if attr_dict.get("name", "").lower() == "description":
                self.descriptions.append(attr_dict.get("content", ""))
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading_level = tag
            self._heading_parts = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6") and self._heading_level == tag:
            text = " ".join("".join(self._heading_parts).split())
            if text:
                self.headings.append((tag, text))
            self._heading_level = None
            self._heading_parts = []

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._heading_level:
            self._heading_parts.append(data)
        self.text_parts.append(data)

    @property
    def title(self):
        return " ".join("".join(self.title_parts).split())

    @property
    def word_count(self):
        return len(" ".join(self.text_parts).split())


def fetch_page(url):
    """Fetch one page; return dict with status/title/descriptions/headings/words."""
    try:
        resp = SESSION.get(url, timeout=20)
        status = resp.status_code
        if status != 200:
            return {"url": url, "status": status, "title": "",
                    "descriptions": [], "headings": [], "word_count": 0}
        parser = PageParser()
        parser.feed(resp.text)
        return {"url": url, "status": status, "title": parser.title,
                "descriptions": parser.descriptions,
                "headings": parser.headings,
                "word_count": parser.word_count}
    except Exception as exc:
        log("[WARN]", f"Fetch failed for {url}: {exc}")
        return {"url": url, "status": 0, "title": "",
                "descriptions": [], "headings": [], "word_count": 0}


# ---------------------------------------------------------------------------
# Section 1: Meta Description Audit (report-only)
# ---------------------------------------------------------------------------

def audit_meta_descriptions(pages):
    log("[AUDIT]", "Starting meta description audit (report-only)...")
    findings = []
    ok = 0
    unreachable = 0

    for page in pages:
        if page["status"] != 200:
            unreachable += 1
            continue
        desc = page["descriptions"][0] if page["descriptions"] else ""
        if desc and len(desc) > MAX_DESC_LEN:
            findings.append({
                "url": page["url"],
                "reason": f"too long: {len(desc)} chars (max {MAX_DESC_LEN})",
                "current": desc,
                "suggested": trim_to_word_boundary(desc, MAX_DESC_LEN),
            })
            log("[FLAG]", f"{page['url']} — desc {len(desc)} chars")
        elif not desc:
            raw = FALLBACK_DESC_TEMPLATE.format(title=page["title"] or page["url"])
            findings.append({
                "url": page["url"],
                "reason": "missing meta description",
                "current": "",
                "suggested": trim_to_word_boundary(raw, MAX_DESC_LEN),
            })
            log("[FLAG]", f"{page['url']} — desc missing")
        else:
            ok += 1

    log("[DONE]", f"Meta desc: {len(findings)} flagged, {ok} OK, {unreachable} unreachable")
    return {"flagged": findings, "ok": ok, "unreachable": unreachable,
            "checked": len(pages)}


# ---------------------------------------------------------------------------
# Section 2: Duplicate-Style URL Check (report-only)
# ---------------------------------------------------------------------------

def check_duplicate_urls(urls):
    log("[AUDIT]", "Scanning sitemap for duplicate-style URLs (report-only)...")
    url_set = set(urls)
    findings = []

    for url in urls:
        path = urlparse(url).path.strip("/")
        if not path:
            continue
        slug = path.split("/")[-1]
        m = DUPLICATE_SLUG_RE.match(slug)
        if not m:
            continue
        canonical_slug = m.group(1)
        canonical_path = "/".join(path.split("/")[:-1] + [canonical_slug])
        canonical_url = f"{urlparse(url).scheme}://{urlparse(url).netloc}/{canonical_path}/"
        has_canonical = canonical_url in url_set or canonical_url.rstrip("/") in {
            u.rstrip("/") for u in url_set
        }
        findings.append({
            "url": url,
            "slug": slug,
            "canonical_url": canonical_url if has_canonical else "",
        })
        log("[FLAG]", f"Duplicate-style URL: {url} (canonical exists: {has_canonical})")

    log("[DONE]", f"Duplicate-style URLs: {len(findings)} flagged")
    return {"flagged": findings}


# ---------------------------------------------------------------------------
# Section 3: Duplicate Meta Description Tags (report-only)
# ---------------------------------------------------------------------------

def check_duplicate_meta_tags(pages):
    log("[AUDIT]", "Checking for duplicate <meta name=description> tags (report-only)...")
    findings = []

    for page in pages:
        if page["status"] != 200:
            continue
        if len(page["descriptions"]) <= 1:
            continue
        findings.append({
            "url": page["url"],
            "count_found": len(page["descriptions"]),
            "values": page["descriptions"],
        })
        log("[FLAG]", f"{len(page['descriptions'])} meta descriptions: {page['url']}")

    log("[DONE]", f"Duplicate meta tags: {len(findings)} pages flagged")
    return {"flagged": findings}


# ---------------------------------------------------------------------------
# Section 4: Sitemap Health Check (unchanged from WP era)
# ---------------------------------------------------------------------------

def check_sitemap_health(page_urls, sitemap_found):
    log("[AUDIT]", "Checking sitemap for redirects...")
    redirected_urls = []

    if not sitemap_found:
        return {"urls_checked": 0, "redirected_urls": [], "sitemap_found": False}

    log("[INFO]", f"Checking {len(page_urls)} URLs from sitemap...")
    for url in page_urls:
        try:
            resp = SESSION.head(url, timeout=15, allow_redirects=False)
            if 300 <= resp.status_code < 400:
                dest = resp.headers.get("Location", "unknown")
                redirected_urls.append({"url": url, "status": resp.status_code,
                                        "location": dest})
                log("[301]", f"[{resp.status_code}] {url} -> {dest}")
            time.sleep(RATE_LIMIT_SLEEP)
        except Exception as exc:
            log("[WARN]", f"HEAD request failed for {url}: {exc}")

    log("[DONE]", f"Sitemap: {len(page_urls)} URLs checked, {len(redirected_urls)} have redirects")
    return {"urls_checked": len(page_urls), "redirected_urls": redirected_urls,
            "sitemap_found": True}


# ---------------------------------------------------------------------------
# Section 5: Markdown Report
# ---------------------------------------------------------------------------

def write_report(meta_results, dupe_results, dup_meta_results, sitemap_results):
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    report_path = REPORTS_DIR / f"seo_report_{today}.md"

    lines = [
        f"# SEO Auto-Report -- {today}",
        "",
        "**Site:** https://fastrakmobilelab.com",
        "**Generated by:** tools/seo_audit.py",
        "",
        "_Static-site edition: findings are report-only. Fix flagged items in the site source._",
        "",
        "---",
        "",
        "## 1. Meta Description Audit",
        "",
        f"- Pages checked: **{meta_results['checked']}**",
        f"- Pages flagged: **{len(meta_results['flagged'])}**",
        f"- Pages OK: **{meta_results['ok']}**",
        f"- Unreachable (non-200): **{meta_results['unreachable']}**",
        "",
    ]

    if meta_results["flagged"]:
        lines.append("### Manual Attention Required — Meta Descriptions")
        lines.append("")
        for f in meta_results["flagged"]:
            lines.append(f"- {f['reason']}  \n  URL: {f['url']}  ")
            if f["current"]:
                lines.append(f"  Current: _{f['current']}_  ")
            lines.append(f"  Suggested: _{f['suggested']}_")
        lines.append("")

    lines += [
        "---",
        "",
        "## 2. Duplicate URL Check",
        "",
        f"- Duplicate-style URLs flagged: **{len(dupe_results['flagged'])}**",
        "",
    ]

    if dupe_results["flagged"]:
        lines.append("### Manual Attention Required — Duplicate-Style URLs")
        lines.append("")
        for f in dupe_results["flagged"]:
            if f["canonical_url"]:
                lines.append(f"- `{f['url']}` looks like a duplicate of `{f['canonical_url']}`")
            else:
                lines.append(f"- `{f['url']}` (slug: `{f['slug']}`, no canonical found)")
        lines.append("")

    lines += [
        "---",
        "",
        "## 3. Duplicate Meta Description Tags",
        "",
        f"- Pages with duplicate meta tags flagged: **{len(dup_meta_results['flagged'])}**",
        "",
    ]

    if dup_meta_results["flagged"]:
        lines.append("### Manual Attention Required — Duplicate Meta Tags")
        lines.append("")
        for f in dup_meta_results["flagged"]:
            lines.append(f"- Found {f['count_found']} meta tags  \n  URL: {f['url']}  ")
            for i, v in enumerate(f["values"], 1):
                lines.append(f"  Tag {i}: _{v}_")
        lines.append("")

    lines += [
        "---",
        "",
        "## 4. Sitemap Health Check",
        "",
        f"- Sitemap found: **{'Yes' if sitemap_results['sitemap_found'] else 'No'}**",
        f"- URLs checked: **{sitemap_results['urls_checked']}**",
        f"- URLs with redirects (3XX): **{len(sitemap_results['redirected_urls'])}**",
        "",
    ]

    if sitemap_results["redirected_urls"]:
        lines.append("### Manual Attention Required -- Redirected Sitemap URLs")
        lines.append("")
        for r in sitemap_results["redirected_urls"]:
            lines.append(f"- [{r['status']}] `{r['url']}` -> `{r['location']}`")
        lines.append("")

    lines += [
        "---",
        "",
        "## Summary",
        "",
        "| Section | Metric | Count |",
        "|---------|--------|-------|",
        f"| Meta Descriptions | Pages checked | {meta_results['checked']} |",
        f"| Meta Descriptions | Pages flagged | {len(meta_results['flagged'])} |",
        f"| Duplicate URLs | URLs flagged | {len(dupe_results['flagged'])} |",
        f"| Duplicate Meta Tags | Pages flagged | {len(dup_meta_results['flagged'])} |",
        f"| Sitemap | URLs checked | {sitemap_results['urls_checked']} |",
        f"| Sitemap | Redirected (needs fix) | {len(sitemap_results['redirected_urls'])} |",
        "",
    ]

    report_path.write_text("\n".join(lines), encoding="utf-8")
    log("[REPORT]", f"Written: {report_path}")
    return report_path


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("=" * 60)
    print("  Fastrak Mobile Lab -- Weekly SEO Automation")
    print(f"  Site: {SITE_URL}")
    print(f"  Date: {date.today().isoformat()}")
    print("=" * 60)
    print()

    log("[FETCH]", "Enumerating pages from sitemap...")
    sitemap_found, page_urls = fetch_sitemap_urls()
    if not sitemap_found or not page_urls:
        raise SystemExit("No sitemap / no page URLs found — cannot audit.")

    log("[FETCH]", f"Fetching {len(page_urls)} pages...")
    pages = []
    for url in page_urls:
        pages.append(fetch_page(url))
        time.sleep(RATE_LIMIT_SLEEP)
    ok_count = sum(1 for p in pages if p["status"] == 200)
    log("[FETCH]", f"Fetched {ok_count}/{len(pages)} pages with HTTP 200")

    print()
    meta_results = audit_meta_descriptions(pages)

    print()
    dupe_results = check_duplicate_urls(page_urls)

    print()
    dup_meta_results = check_duplicate_meta_tags(pages)

    print()
    sitemap_results = check_sitemap_health(page_urls, sitemap_found)

    print()
    report_path = write_report(meta_results, dupe_results, dup_meta_results,
                               sitemap_results)

    print()
    print("=" * 60)
    print("  DONE")
    print(f"  Meta desc flagged:   {len(meta_results['flagged'])}")
    print(f"  Duplicate URLs:      {len(dupe_results['flagged'])}")
    print(f"  Dup meta tags:       {len(dup_meta_results['flagged'])} pages")
    print(f"  Sitemap redirects:   {len(sitemap_results['redirected_urls'])} (manual review needed)")
    print(f"  Report:              {report_path}")
    print("=" * 60)


if __name__ == "__main__":
    main()
