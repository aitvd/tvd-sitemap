#!/usr/bin/env python3
"""site-watch: daily public checks of thevillagedentist.com for search and AI discoverability.

Standard library only. Reads public URLs, needs no credentials.

Levels:
  FAIL    something broke (page down, unexpected redirect, noindex appeared, JSON-LD
          stopped parsing, a required schema type disappeared, robots.txt blocks
          crawlers, sitemap or llms.txt unreachable, an AI crawler user agent refused).
          FAIL makes the run exit 1, which opens or updates the alert issue.
  CHANGE  differs from the last committed snapshot (title, canonical, schema ids,
          sitemap URLs added or removed). Informational, recorded in REPORT.md.
  TARGET  gap against the recommended target state (more than one practice id,
          rating markup in JSON-LD, duplicate homepage URLs in the sitemap, phrases
          listed in spec.json "report_phrases"). Informational to-do list.

Usage:
  python watch/site_watch.py --spec watch/spec.json --root .
  python watch/site_watch.py --spec watch/spec.json --root /tmp/out --fixtures fixtures.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 site-watch/1.0"
)
PRACTICE_TYPES = {
    "Dentist", "LocalBusiness", "MedicalBusiness", "MedicalClinic", "MedicalOrganization",
    "Organization", "ProfessionalService", "HealthAndBeautyBusiness",
}
CHALLENGE_MARKERS = ("cf-challenge", "challenge-platform", "Just a moment...", "Attention Required!")


# ---------------------------------------------------------------- fetching

class _Recorder(urllib.request.HTTPRedirectHandler):
    def __init__(self) -> None:
        self.hops: list[tuple[int, str]] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        self.hops.append((code, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Fetcher:
    def __init__(self, fixtures: dict | None = None, timeout: int = 30) -> None:
        self.fixtures = fixtures
        self.timeout = timeout
        self.cache: dict[tuple[str, str], dict] = {}

    def get(self, url: str, ua: str = BROWSER_UA) -> dict:
        key = (url, ua)
        if key in self.cache:
            return self.cache[key]
        if self.fixtures is not None:
            res = self._fixture(url)
        else:
            res = self._live(url, ua)
        self.cache[key] = res
        return res

    def _fixture(self, url: str) -> dict:
        fx = self.fixtures.get(url)
        if fx is None:
            return {"url": url, "status": 0, "final_url": url, "ctype": "", "body": "",
                    "hops": [], "error": "no fixture"}
        body = Path(fx["file"]).read_text(encoding="utf-8", errors="replace") if fx.get("file") else ""
        return {"url": url, "status": fx.get("status", 200), "final_url": fx.get("final_url", url),
                "ctype": fx.get("ctype", "text/html"), "body": body, "hops": [], "error": ""}

    def _live(self, url: str, ua: str) -> dict:
        rec = _Recorder()
        opener = urllib.request.build_opener(rec)
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(8_000_000)
                return {"url": url, "status": resp.status, "final_url": resp.geturl(),
                        "ctype": resp.headers.get("Content-Type", ""),
                        "body": raw.decode("utf-8", errors="replace"), "hops": rec.hops, "error": ""}
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read(200_000).decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
            return {"url": url, "status": e.code, "final_url": e.geturl() or url,
                    "ctype": e.headers.get("Content-Type", "") if e.headers else "",
                    "body": body, "hops": rec.hops, "error": f"HTTP {e.code}"}
        except Exception as e:  # noqa: BLE001
            return {"url": url, "status": 0, "final_url": url, "ctype": "", "body": "",
                    "hops": rec.hops, "error": f"{type(e).__name__}: {e}"}


def looks_challenged(res: dict) -> bool:
    return res["status"] in (403, 429, 503) and any(m in res["body"] for m in CHALLENGE_MARKERS)


def norm(url: str) -> str:
    """Compare URLs without scheme case, trailing slash, or fragment differences."""
    p = urlsplit(url)
    path = p.path.rstrip("/") or "/"
    return f"{p.scheme.lower()}://{p.netloc.lower()}{path}" + (f"?{p.query}" if p.query else "")


# ---------------------------------------------------------------- parsing

class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: str | None = None
        self._in_title = False
        self.robots: list[str] = []
        self.canonical: list[str] = []
        self.h1 = 0
        self.ld_blocks: list[str] = []
        self._in_ld = False
        self._ld_buf: list[str] = []
        self._skip = 0
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title" and self.title is None:
            self._in_title = True
            self.title = ""
        elif tag == "meta" and a.get("name", "").lower() == "robots":
            self.robots.append(a.get("content", "").lower())
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.canonical.append(a.get("href", ""))
        elif tag == "h1":
            self.h1 += 1
        elif tag == "script":
            if a.get("type", "").lower() == "application/ld+json":
                self._in_ld = True
                self._ld_buf = []
            else:
                self._skip += 1
        elif tag in ("style", "noscript", "template"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "script":
            if self._in_ld:
                self.ld_blocks.append("".join(self._ld_buf))
                self._in_ld = False
            elif self._skip:
                self._skip -= 1
        elif tag in ("style", "noscript", "template") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if self._in_ld:
            self._ld_buf.append(data)
        elif self._in_title:
            self.title += data
        elif not self._skip:
            self.text.append(data)


def walk_nodes(obj, out: list[dict]) -> None:
    if isinstance(obj, dict):
        if "@type" in obj:
            out.append(obj)
        for v in obj.values():
            walk_nodes(v, out)
    elif isinstance(obj, list):
        for v in obj:
            walk_nodes(v, out)


def types_of(node: dict) -> set[str]:
    t = node.get("@type", [])
    return set(t if isinstance(t, list) else [t])


def summarize_jsonld(blocks: list[str]) -> dict:
    parse_errors = 0
    nodes: list[dict] = []
    has_rating = False
    for b in blocks:
        try:
            data = json.loads(b)
        except json.JSONDecodeError:
            parse_errors += 1
            continue
        if '"aggregateRating"' in json.dumps(data):
            has_rating = True
        walk_nodes(data, nodes)
    all_types: set[str] = set()
    practice_ids: set[str] = set()
    person_ids: set[str] = set()
    same_as: set[str] = set()
    founding: set[str] = set()
    for n in nodes:
        ts = types_of(n)
        all_types |= ts
        if ts & PRACTICE_TYPES and len(n) > 2 and ("@id" in n or "address" in n or "telephone" in n):
            practice_ids.add(n.get("@id", "(no @id)"))
            sa = n.get("sameAs", [])
            same_as |= set(sa if isinstance(sa, list) else [sa])
            if n.get("foundingDate"):
                founding.add(str(n["foundingDate"]))
        if "Person" in ts and len(n) > 2:
            person_ids.add(n.get("@id", "(no @id)"))
    return {
        "blocks": len(blocks), "parse_errors": parse_errors, "types": sorted(all_types),
        "practice_ids": sorted(practice_ids), "person_ids": sorted(person_ids),
        "practice_sameAs": sorted(same_as), "foundingDate": sorted(founding),
        "aggregateRating_in_jsonld": has_rating,
    }


def parse_page(html: str) -> dict:
    p = PageParser()
    try:
        p.feed(html)
    except Exception:  # noqa: BLE001  (malformed markup should not stop the run)
        pass
    text = re.sub(r"\s+", " ", " ".join(p.text)).strip()
    return {
        "title": (p.title or "").strip(), "robots": p.robots, "canonical": p.canonical,
        "h1": p.h1, "jsonld": summarize_jsonld(p.ld_blocks), "text": text,
        "words": len(text.split()),
    }


# ---------------------------------------------------------------- checks

class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def add(self, level: str, check: str, detail: str) -> None:
        self.rows.append((level, check, detail))

    def count(self, level: str) -> int:
        return sum(1 for r in self.rows if r[0] == level)


def check_robots(f: Fetcher, spec: dict, rep: Report, snap: dict) -> None:
    url = spec["origin"] + "/robots.txt"
    res = f.get(url)
    if res["status"] != 200:
        rep.add("FAIL", "robots.txt", f"{url} returned {res['status'] or res['error']}")
        return
    body = res["body"]
    snap["robots.txt"] = body
    groups: list[tuple[list[str], list[str]]] = []
    agents: list[str] = []
    rules: list[str] = []
    for line in body.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        k, v = (s.strip() for s in line.split(":", 1))
        if k.lower() == "user-agent":
            if rules:
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(v.lower())
        elif k.lower() in ("allow", "disallow"):
            rules.append(f"{k.lower()}:{v}")
    if agents:
        groups.append((agents, rules))
    watched = ["*"] + [a.lower() for a in spec.get("ai_user_agents", {})]
    for agents, rules in groups:
        hit = [a for a in agents if a in watched]
        if hit and "disallow:/" in rules:
            rep.add("FAIL", "robots.txt", f"'Disallow: /' applies to {', '.join(hit)}")
    if "sitemap:" not in body.lower():
        rep.add("TARGET", "robots.txt", "no Sitemap line")
    named = {a.lower() for ags, _ in groups for a in ags}
    missing = [a for a in spec.get("robots_explicit_agents", []) if a.lower() not in named]
    if missing:
        rep.add("TARGET", "robots.txt",
                f"no explicit group for {len(missing)} AI crawlers (allow-all still applies): "
                + ", ".join(missing))


def check_sitemap(f: Fetcher, spec: dict, rep: Report, snap: dict, prev: dict) -> list[tuple[str, str]]:
    url = spec["origin"] + "/sitemap.xml"
    res = f.get(url)
    if res["status"] != 200:
        rep.add("FAIL", "sitemap", f"{url} returned {res['status'] or res['error']}")
        return []
    entries = re.findall(r"<url>\s*<loc>\s*([^<\s]+)\s*</loc>(?:\s*<lastmod>\s*([^<\s]+)\s*</lastmod>)?",
                         res["body"])
    if not entries:
        rep.add("FAIL", "sitemap", "sitemap has 0 <loc> entries")
        return []
    now = {u for u, _ in entries}
    before = {line.split("\t")[0] for line in prev.get("sitemap-urls.txt", "").splitlines() if line}
    dropped = bool(before) and len(now) < len(before) * (1 - spec.get("sitemap_max_drop", 0.1))
    accept = os.environ.get("SITE_WATCH_ACCEPT_SITEMAP_DROP") == "1"
    if not dropped or accept:
        # A large drop keeps the old snapshot, so the alert holds until someone accepts it.
        snap["sitemap-urls.txt"] = "\n".join(f"{u}\t{m}" for u, m in sorted(entries)) + "\n"
    if before:
        added, removed = sorted(now - before), sorted(before - now)
        if dropped and not accept:
            rep.add("FAIL", "sitemap", f"URL count fell from {len(before)} to {len(now)} "
                                       "(if deliberate, run the workflow with accept_sitemap_drop)")
        if added:
            rep.add("CHANGE", "sitemap", f"{len(added)} added: " + ", ".join(added[:10]))
        if removed:
            rep.add("CHANGE", "sitemap", f"{len(removed)} removed: " + ", ".join(removed[:10]))
    rep.add("INFO", "sitemap", f"{len(now)} URLs")
    norms = [norm(u) for u in now]
    o = spec["origin"]
    if norm(o + "/") in norms and norm(o + "/home") in norms:
        rep.add("TARGET", "sitemap", "homepage listed twice (/ and /home)")
    for u in spec.get("sitemap_should_exclude", []):
        if norm(urljoin(o, u)) in norms:
            rep.add("TARGET", "sitemap", f"{u} is listed but should not be")
    return entries


def check_llms(f: Fetcher, spec: dict, rep: Report, snap: dict) -> str:
    url = spec["origin"] + "/llms.txt"
    res = f.get(url)
    if res["status"] != 200 or not res["body"].strip():
        rep.add("FAIL", "llms.txt", f"{url} returned {res['status'] or res['error']} "
                                    f"({len(res['body'])} bytes)")
        return ""
    snap["llms.txt"] = res["body"]
    if "text/plain" not in res["ctype"] and f.fixtures is None:
        rep.add("TARGET", "llms.txt", f"content type is {res['ctype']!r}, expected text/plain")
    links = sorted(set(re.findall(r"\((https?://[^)\s]+)\)", res["body"])))
    broken = []
    for link in links[: spec.get("llms_max_links", 80)]:
        r = f.get(link)
        if r["status"] != 200:
            broken.append(f"{link} ({r['status'] or r['error']})")
    if broken:
        rep.add("FAIL", "llms.txt", f"{len(broken)} broken links: " + "; ".join(broken[:5]))
    rep.add("INFO", "llms.txt", f"{len(links)} links, {len(res['body'])} bytes")
    return res["body"]


def check_redirects(f: Fetcher, spec: dict, rep: Report) -> None:
    for r in spec.get("redirects", []):
        res = f.get(r["from"])
        if looks_challenged(res):
            rep.add("FAIL", "redirect", f"{r['from']} answered with a bot challenge ({res['status']})")
        elif res["status"] != 200:
            rep.add("FAIL", "redirect", f"{r['from']} returned {res['status'] or res['error']}")
        elif norm(res["final_url"]) != norm(r["to"]):
            rep.add("FAIL", "redirect", f"{r['from']} landed on {res['final_url']}, expected {r['to']}")


def check_pages(f: Fetcher, spec: dict, rep: Report, snap: dict, prev: dict,
                extra_posts: list[str]) -> dict:
    o = spec["origin"]
    pages = list(spec.get("pages", []))
    for u in extra_posts:
        pages.append({"path": urlsplit(u).path, "required_types": spec.get("post_required_types", []),
                      "auto": True})
    prev_pages = json.loads(prev.get("pages.json", "{}") or "{}")
    summary: dict[str, dict] = {}
    for pg in pages:
        path = pg["path"]
        url = urljoin(o, path)
        res = f.get(url)
        if looks_challenged(res):
            rep.add("FAIL", path, f"bot challenge ({res['status']}); the runner may be blocked by Cloudflare")
            continue
        if res["status"] != 200:
            rep.add("FAIL", path, f"returned {res['status'] or res['error']}")
            continue
        expected_final = urljoin(o, pg.get("final", path))
        if norm(res["final_url"]) != norm(expected_final):
            rep.add("FAIL", path, f"landed on {res['final_url']}, expected {expected_final}")
        info = parse_page(res["body"])
        robots = " ".join(info["robots"])
        if "noindex" in robots and not pg.get("noindex_expected"):
            rep.add("FAIL", path, f"robots meta is '{robots}'")
        if pg.get("noindex_expected") and "noindex" not in robots:
            rep.add("CHANGE", path, "noindex expected but not present")
        for c in info["canonical"]:
            if urlsplit(urljoin(url, c)).netloc.lower() != urlsplit(o).netloc.lower():
                rep.add("FAIL", path, f"canonical points off-site: {c}")
        if not info["title"]:
            rep.add("FAIL" if not pg.get("auto") else "TARGET", path, "no <title>")
        if info["h1"] != 1:
            rep.add("TARGET", path, f"{info['h1']} H1 elements")
        js = info["jsonld"]
        if js["parse_errors"]:
            rep.add("FAIL", path, f"{js['parse_errors']} JSON-LD block(s) do not parse")
        missing = [t for t in pg.get("required_types", []) if t not in js["types"]]
        if missing:
            rep.add("FAIL", path, "schema types missing: " + ", ".join(missing))
        if js["aggregateRating_in_jsonld"]:
            rep.add("TARGET", path, "aggregateRating in JSON-LD (self-serving, not eligible for stars)")
        for phrase in spec.get("report_phrases", []):
            pat = re.compile(re.escape(phrase), re.I)
            seen, raw = len(pat.findall(info["text"])), len(pat.findall(res["body"]))
            if seen or raw:
                rep.add("TARGET", path, f"phrase {phrase!r}: {seen}x in visible text, {raw}x in raw HTML")
        rec = {
            "title": info["title"], "canonical": info["canonical"], "robots": robots, "h1": info["h1"],
            "words": info["words"], **{k: v for k, v in js.items() if k != "parse_errors"},
        }
        old = prev_pages.get(path)
        if old and not pg.get("auto"):
            for k in ("title", "canonical", "robots", "types", "practice_ids", "person_ids",
                      "practice_sameAs", "foundingDate"):
                if old.get(k) != rec.get(k):
                    rep.add("CHANGE", path, f"{k}: {old.get(k)!r} -> {rec.get(k)!r}")
        summary[path] = rec
    stable = {k: v for k, v in summary.items() if not any(p.get("auto") and p["path"] == k for p in pages)}
    snap["pages.json"] = json.dumps(stable, indent=2, sort_keys=True) + "\n"
    # Sitewide entity consistency (target state: one practice id, one person id).
    pids = sorted({i for r in summary.values() for i in r["practice_ids"]})
    peids = sorted({i for r in summary.values() for i in r["person_ids"]})
    founding = sorted({i for r in summary.values() for i in r["foundingDate"]})
    if len(pids) > 1:
        rep.add("TARGET", "entity", f"{len(pids)} practice @ids across pages: {', '.join(pids)}")
    if len(peids) > 1:
        rep.add("TARGET", "entity", f"{len(peids)} person @ids across pages: {', '.join(peids)}")
    if len(founding) > 1:
        rep.add("TARGET", "entity", f"foundingDate differs across pages: {', '.join(founding)}")
    return summary


def check_ai_agents(f: Fetcher, spec: dict, rep: Report) -> None:
    url = urljoin(spec["origin"], spec.get("ai_probe_path", "/"))
    base = f.get(url)
    if base["status"] != 200:
        return
    for name, ua in spec.get("ai_user_agents", {}).items():
        r = f.get(url, ua=ua) if f.fixtures is None else base
        if r["status"] != 200:
            rep.add("FAIL", "ai-crawlers", f"{name} user agent got {r['status'] or r['error']} on {url}")
        elif base["body"] and len(r["body"]) < 0.5 * len(base["body"]):
            rep.add("FAIL", "ai-crawlers", f"{name} got {len(r['body'])} bytes vs {len(base['body'])} for a browser")


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", default="watch/spec.json")
    ap.add_argument("--root", default=".", help="repo root holding snapshots/ and watch/")
    ap.add_argument("--fixtures", help="JSON map url -> {file,status,final_url,ctype} for offline tests")
    args = ap.parse_args()

    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    root = Path(args.root)
    snap_dir = root / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    prev = {p.name: p.read_text(encoding="utf-8") for p in snap_dir.glob("*") if p.is_file()}
    fixtures = json.loads(Path(args.fixtures).read_text()) if args.fixtures else None

    f = Fetcher(fixtures)
    rep = Report()
    snap: dict[str, str] = {}

    check_robots(f, spec, rep, snap)
    entries = check_sitemap(f, spec, rep, snap, prev)
    check_llms(f, spec, rep, snap)
    check_redirects(f, spec, rep)
    newest = [u for u, m in sorted(entries, key=lambda e: e[1] or "", reverse=True)
              if "/post/" in u][: spec.get("newest_posts", 3)]
    check_pages(f, spec, rep, snap, prev, newest)
    check_ai_agents(f, spec, rep)

    for name, body in snap.items():
        (snap_dir / name).write_text(body, encoding="utf-8")

    fails = sorted(f"{c}: {d}" for lvl, c, d in rep.rows if lvl == "FAIL")
    sig = hashlib.sha256("\n".join(fails).encode()).hexdigest()[:16] if fails else ""
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    order = {"FAIL": 0, "CHANGE": 1, "TARGET": 2, "INFO": 3}
    lines = [
        "# site-watch report", "",
        f"Origin: {spec['origin']}. Last run with a result change: {today}.", "",
        f"FAIL {rep.count('FAIL')} | CHANGE {rep.count('CHANGE')} | TARGET {rep.count('TARGET')}", "",
        "| Level | Check | Detail |", "|---|---|---|",
    ]
    for lvl, c, d in sorted(rep.rows, key=lambda r: (order.get(r[0], 9), r[1])):
        lines.append(f"| {lvl} | {c} | {d.replace('|', '/')} |")
    lines += ["", "Levels: FAIL = broken, opens an issue. CHANGE = differs from the last snapshot. "
              "TARGET = gap against the recommended target state. See watch/README.md."]
    report = "\n".join(lines) + "\n"
    prev_report = (root / "watch" / "REPORT.md").read_text(encoding="utf-8") \
        if (root / "watch" / "REPORT.md").exists() else ""
    strip = lambda s: re.sub(r"Last run with a result change: [^.]*\.", "", s)  # noqa: E731
    (root / "watch").mkdir(exist_ok=True)
    if strip(prev_report) != strip(report):
        (root / "watch" / "REPORT.md").write_text(report, encoding="utf-8")
    issue = ["site-watch found checks that fail on " + today + ":", ""] + [f"- {x}" for x in fails] + [
        "", "Full table: watch/REPORT.md. This issue closes itself when the checks pass.",
        "", f"<!-- signature: {sig} -->"]
    (root / "watch" / "issue-body.md").write_text("\n".join(issue) + "\n", encoding="utf-8")
    (root / "watch" / "fail-signature.txt").write_text(sig + "\n", encoding="utf-8")
    print(report)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
