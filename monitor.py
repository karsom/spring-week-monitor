#!/usr/bin/env python3
"""
Spring-week monitor (personal use).

Polls two sources and sends ONE phone push (via ntfy) the first time any live
spring week shows up on either of them:

  * Trackr     - JSON API (api.the-trackr.com)
  * SimplyTK   - server-rendered HTML tracker (simplytk.com)

Usage
  python monitor.py                 one check (what GitHub Actions runs)
  python monitor.py --loop 300      keep checking every 300s (always-on machine)
  python monitor.py --test-notify   send a test push and exit
  python monitor.py --report        which source spotted openings first
  python monitor.py --dry-run       print alerts instead of sending them

Environment
  NTFY_TOPIC (required to send)   your secret ntfy topic
  NTFY_SERVER   default https://ntfy.sh
  NTFY_TOKEN    only if your topic is access-controlled
  TRACKR_URL, SIMPLYTK_URL        override the feeds
  SIMPLYTK_TAGS                   comma list, default "Spring week" ("" = all types)
  SIMPLYTK_MAX_PAGES              newest pages to read per check (default 5; stops at the first empty page)
  EXCLUDE_REGEX                   skip openings whose title matches (default: none)
  FAIL_ALERT_AFTER                runs in a row before a "monitor broken" push (default 3)
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

TRACKR_URL = os.getenv(
    "TRACKR_URL",
    "https://api.the-trackr.com/programmes?region=UK&industry=Finance&season=2027&type=spring-weeks",
)
# programme=spring_week restricts the list to spring weeks only (all sectors, all year groups).
# Deliberately NOT using degree=first_year: that filter hides programmes that don't tag a year
# (Evercore, Rothschild and Standard Chartered all vanished). The list is sorted newest-first,
# so a brand-new opening always lands on page 1; we only read SIMPLYTK_MAX_PAGES pages.
SIMPLYTK_URL = os.getenv("SIMPLYTK_URL", "https://simplytk.com/internship-tracker?programme=spring_week")
SIMPLYTK_MAX_PAGES = int(os.getenv("SIMPLYTK_MAX_PAGES", "5"))  # spring-week list is 3 pages today; stops at the first empty page
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
NTFY_TOKEN = os.getenv("NTFY_TOKEN", "").strip()
SIMPLYTK_TAGS = {t.strip().lower() for t in os.getenv("SIMPLYTK_TAGS", "Spring week").split(",") if t.strip()}
EXCLUDE_REGEX = os.getenv("EXCLUDE_REGEX", "").strip()
FAIL_ALERT_AFTER = int(os.getenv("FAIL_ALERT_AFTER", "3"))
MAX_SEND_ATTEMPTS = 20
UA = "Mozilla/5.0 (compatible; SpringWeekMonitor/1.0; personal use)"
SOURCE_LABEL = {"trackr": "Trackr", "simplytk": "SimplyTK"}


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Item:
    source: str
    ext_id: str
    company: str
    title: str
    url: str = ""
    deadline: str = ""
    note: str = ""
    lag: str = ""  # e.g. "1 min" (SimplyTK's own "detected X after posting")


# --------------------------------------------------------------------------- #
# Name normalisation / cross-source matching
# --------------------------------------------------------------------------- #
TITLE_STOP = {
    "2025", "2026", "2027", "2028", "programme", "program", "programmes", "spring",
    "week", "weeks", "insight", "insights", "the", "a", "an", "of", "and", "for",
    "in", "at", "to", "uk", "london", "emea", "europe",
}
COMPANY_STOP = {"group", "plc", "ltd", "limited", "inc", "llc", "co", "company", "the", "and", "holdings"}


def _words(s: str) -> list[str]:
    s = (s or "").lower().replace("&", " and ").replace(".", "")
    return re.sub(r"[^a-z0-9]+", " ", s).split()


def norm_company(s: str) -> str:
    return " ".join(w for w in _words(s) if w not in COMPANY_STOP)


def title_tokens(s: str) -> list[str]:
    return sorted({w for w in _words(s) if w not in TITLE_STOP})


def company_match(a: str, b: str) -> bool:
    sa, sb = set(a.split()), set(b.split())
    if not sa or not sb:
        return a == b
    return sa <= sb or sb <= sa  # "Citadel" ~ "Citadel Securities"


def title_match(a: list[str], b: list[str]) -> bool:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return True
    if not sa or not sb:
        return False
    return len(sa & sb) / len(sa | sb) >= 0.6


# --------------------------------------------------------------------------- #
# Source 1: Trackr (JSON)
# --------------------------------------------------------------------------- #
def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_day(d: datetime) -> str:
    return f"{d.day} {d.strftime('%b')}"


def trackr_is_live(p: dict, now: datetime) -> bool:
    """Open = opening date reached (or a live link exists when no date is set) and not closed."""
    closing = parse_iso(p.get("closingDate"))
    if closing and closing + timedelta(days=1) < now:
        return False
    opening = parse_iso(p.get("openingDate"))
    if opening:
        return opening <= now
    return bool(p.get("url"))


def fetch_trackr(session: requests.Session, now: datetime) -> list[Item]:
    r = session.get(TRACKR_URL, timeout=30)
    r.raise_for_status()
    programmes = r.json()["programmes"]
    if not programmes:
        raise RuntimeError("Trackr returned an empty list")
    items = []
    for p in programmes:
        if not trackr_is_live(p, now):
            continue
        co = p.get("company") or {}
        closing = parse_iso(p.get("closingDate"))
        notes = []
        if p.get("rolling"):
            notes.append("Rolling")
        if p.get("eligibility"):
            notes.append(f"Eligibility: {p['eligibility']}")
        items.append(Item(
            source="trackr",
            ext_id=str(p["id"]),
            company=co.get("name") or p.get("companyId", ""),
            title=p.get("name", ""),
            url=p.get("url") or co.get("careersSite") or "",
            deadline=fmt_day(closing) if closing else "",
            note=" · ".join(notes),
        ))
    return items


# --------------------------------------------------------------------------- #
# Source 2: SimplyTK (server-rendered HTML)
# --------------------------------------------------------------------------- #
OPENING_RE = re.compile(r"^/openings/")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
KNOWN_TAGS = {"spring week", "summer internship", "off-cycle", "placement", "graduate", "insight day"}
MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"


class ParseError(RuntimeError):
    pass


def parse_simplytk_page(html: str) -> tuple[list[dict], int | None]:
    """Return (rows, expected_count). Uses only stable bits: /openings/<slug>-<uuid> links."""
    soup = BeautifulSoup(html, "html.parser")
    m = re.search(r"(\d+)\s+live\s+[A-Za-z ]*?openings", soup.get_text(" ", strip=True))
    expected = int(m.group(1)) if m else None
    rows = []
    for tr in soup.find_all("tr"):
        a_open = tr.find("a", href=OPENING_RE)
        if not a_open:
            continue
        um = UUID_RE.search(a_open["href"])
        if not um:
            continue
        a_co = tr.find("a", href=re.compile(r"^/companies/"))
        apply_url = next((a["href"] for a in tr.find_all("a", href=True) if a["href"].startswith("http")), "")
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        tag = next((c for c in cells if c.lower() in KNOWN_TAGS), "")
        text = tr.get_text(" | ", strip=True)
        dm = re.search(rf"\|\s*(\d{{1,2}} (?:{MONTHS}))\b", text)
        lm = re.search(r"detected (.+?) after posting", text)
        rows.append({
            "uuid": um.group(0),
            "company": a_co.get_text(" ", strip=True) if a_co else "",
            "title": a_open.get_text(" ", strip=True),
            "tag": tag,
            "apply": apply_url,
            "page_url": a_open["href"],
            "deadline": dm.group(1) if dm else "",
            "lag": lm.group(1) if lm else "",
        })
    return rows, expected


def fetch_simplytk(session: requests.Session, now: datetime) -> list[Item]:
    seen: dict[str, dict] = {}
    expected = None
    capped = False
    for page in range(1, SIMPLYTK_MAX_PAGES + 1):
        capped = page == SIMPLYTK_MAX_PAGES
        url = SIMPLYTK_URL if page == 1 else f"{SIMPLYTK_URL}{'&' if '?' in SIMPLYTK_URL else '?'}page={page}"
        r = session.get(url, timeout=30)
        r.raise_for_status()
        rows, exp = parse_simplytk_page(r.text)
        if page == 1:
            expected = exp
            if not rows:
                raise ParseError("SimplyTK page 1 had no opening rows (layout changed or blocked?)")
        fresh = [row for row in rows if row["uuid"] not in seen]
        for row in fresh:
            seen[row["uuid"]] = row
        if not fresh or (expected and len(seen) >= expected):
            break
        time.sleep(1)
    if expected and len(seen) < expected and not capped:
        print(f"  warning: SimplyTK says {expected} openings, parsed {len(seen)}", flush=True)
    if SIMPLYTK_TAGS and seen and not any(r["tag"] for r in seen.values()):
        raise ParseError("SimplyTK rows carry no recognisable type tag (layout changed?)")
    items = []
    for row in seen.values():
        if SIMPLYTK_TAGS and row["tag"].lower() not in SIMPLYTK_TAGS:
            continue  # anything that isn't a spring week: summer, placement, graduate, untagged
        link = row["apply"] or f"https://simplytk.com{row['page_url']}"
        items.append(Item(
            source="simplytk", ext_id=row["uuid"], company=row["company"], title=row["title"],
            url=link, deadline=row["deadline"], lag=row["lag"],
        ))
    return items


# --------------------------------------------------------------------------- #
# ntfy
# --------------------------------------------------------------------------- #
def make_ntfy_sender(session: requests.Session):
    def send(title: str, message: str, click: str | None = None, priority: int = 4, tags=("bell",)):
        if not NTFY_TOPIC:
            raise RuntimeError("NTFY_TOPIC is not set")
        payload = {"topic": NTFY_TOPIC, "title": title, "message": message, "priority": priority, "tags": list(tags)}
        if click:
            payload["click"] = click
            payload["actions"] = [{"action": "view", "label": "Apply", "url": click}]
        headers = {"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else {}
        last = None
        for attempt in range(3):
            try:
                resp = session.post(NTFY_SERVER, json=payload, headers=headers, timeout=15)
                resp.raise_for_status()
                return
            except Exception as exc:  # noqa: BLE001
                last = exc
                time.sleep(2 * (attempt + 1))
        raise last  # type: ignore[misc]
    return send


def dry_sender(title, message, click=None, priority=4, tags=("bell",)):
    print(f"  [DRY-RUN push p{priority}] {title}\n    " + message.replace("\n", "\n    ") + (f"\n    -> {click}" if click else ""))


# --------------------------------------------------------------------------- #
# State + core logic
# --------------------------------------------------------------------------- #
def load_state(path: str) -> dict:
    p = Path(path)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print("warning: state file unreadable, starting fresh", file=sys.stderr)
    return {"version": 1, "sources": {}, "openings": {}}


def save_state(path: str, state: dict) -> None:
    text = json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    p = Path(path)
    if p.exists() and p.read_text(encoding="utf-8") == text:
        return  # no change -> no git commit noise
    p.write_text(text, encoding="utf-8")


def build_message(e: dict) -> str:
    bits = [b for b in (f"Closes {e['deadline']}" if e.get("deadline") else "", e.get("note", "")) if b]
    first = SOURCE_LABEL.get(e.get("first_source", ""), e.get("first_source", ""))
    src = f"First spotted on {first}"
    lag = (e.get("lag") or {}).get("simplytk")
    if lag:
        src += f" (SimplyTK: detected {lag} after posting)"
    return "\n".join(x for x in (e["title"], " · ".join(bits), src) if x)


def run_once(state: dict, fetchers: dict, send, now: datetime, log=print) -> int:
    """One polling pass. Returns a process exit code (1 only if every source failed)."""
    iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    openings = state["openings"]
    index = {}
    for key, e in openings.items():
        for src, ids in e.get("ids", {}).items():
            for i in ids:
                index[(src, i)] = key
    exclude = re.compile(EXCLUDE_REGEX, re.I) if EXCLUDE_REGEX else None
    ok_sources = 0

    for name, fetch in fetchers.items():
        st = state["sources"].setdefault(name, {"fails": 0, "last_count": 0, "seeded": False, "fail_alerted": False})
        try:
            items = fetch(now)
        except Exception as exc:  # noqa: BLE001
            st["fails"] += 1
            log(f"{name}: FAILED ({exc})")
            if st["fails"] >= FAIL_ALERT_AFTER and not st["fail_alerted"]:
                try:
                    send(f"Monitor problem: {SOURCE_LABEL.get(name, name)}",
                         f"{SOURCE_LABEL.get(name, name)} has failed {st['fails']} checks in a row.\n{str(exc)[:200]}",
                         None, 3, ["warning"])
                    st["fail_alerted"] = True
                except Exception as exc2:  # noqa: BLE001
                    log(f"  could not send failure alert: {exc2}")
            continue

        ok_sources += 1
        if st["fail_alerted"]:
            try:
                send(f"Monitor recovered: {SOURCE_LABEL.get(name, name)}", "Back to normal.", None, 3, ["white_check_mark"])
            except Exception:  # noqa: BLE001
                pass
            st["fail_alerted"] = False
        st["fails"] = 0
        seeded_before = st["seeded"]
        st["seeded"] = True  # first successful pass for a source is silent (existing openings)
        st["last_count"] = len(items)
        new = 0
        for it in items:
            if exclude and exclude.search(it.title):
                continue
            nc, tk = norm_company(it.company), title_tokens(it.title)
            key = index.get((it.source, it.ext_id))
            if key is None:
                key = next((k for k, e in openings.items()
                            if company_match(e["nc"], nc) and title_match(e["tk"], tk)), None)
            if key is not None:
                e = openings[key]
                e["first_seen"].setdefault(it.source, iso)
                ids = e["ids"].setdefault(it.source, [])
                if it.ext_id not in ids:
                    ids.append(it.ext_id)
                if it.lag:
                    e.setdefault("lag", {}).setdefault(it.source, it.lag)
                e["url"] = e.get("url") or it.url
                e["deadline"] = e.get("deadline") or it.deadline
                index[(it.source, it.ext_id)] = key
                continue
            key = f"{it.source}:{it.ext_id}"
            openings[key] = {
                "company": it.company, "title": it.title, "nc": nc, "tk": tk, "url": it.url,
                "deadline": it.deadline, "note": it.note, "first_source": it.source,
                "first_seen": {it.source: iso}, "ids": {it.source: [it.ext_id]},
                "lag": {it.source: it.lag} if it.lag else {},
                "alerted": not seeded_before, "attempts": 0,
            }
            index[(it.source, it.ext_id)] = key
            if seeded_before:
                new += 1
        log(f"{name}: {len(items)} live, {new} new")

    sent = 0
    for e in openings.values():
        if e.get("alerted") or e.get("attempts", 0) >= MAX_SEND_ATTEMPTS:
            continue
        try:
            send(f"New spring week: {e['company']}", build_message(e), e.get("url") or None, 4, ["bell"])
            e["alerted"] = True
            sent += 1
        except Exception as exc:  # noqa: BLE001
            e["attempts"] = e.get("attempts", 0) + 1
            log(f"  push failed for {e['company']} (attempt {e['attempts']}): {exc}")
    if sent:
        log(f"sent {sent} alert(s)")

    if ok_sources and not state.get("announced"):
        try:
            send("Monitor is live",
                 f"Watching {len(openings)} spring-week openings on Trackr + SimplyTK. "
                 "You'll get a push the moment a new one appears.", None, 3, ["white_check_mark"])
            state["announced"] = True
        except Exception as exc:  # noqa: BLE001
            log(f"  could not send start-up push: {exc}")

    return 1 if ok_sources == 0 else 0


def report(state: dict) -> None:
    both = [e for e in state["openings"].values() if len(e.get("first_seen", {})) > 1]
    print(f"{len(state['openings'])} openings tracked, {len(both)} seen by both sources")
    wins: Counter = Counter()
    for e in both:
        seen = sorted((datetime.fromisoformat(t.replace("Z", "+00:00")), s) for s, t in e["first_seen"].items())
        gap = (seen[1][0] - seen[0][0]).total_seconds() / 60
        wins[seen[0][1]] += 1
        tag = "same run" if gap == 0 else f"{gap:.0f} min ahead"
        print(f"  {e['company']} - {e['title']}: {SOURCE_LABEL[seen[0][1]]} first ({tag})")
    if wins:
        print("First-spotted tally:", ", ".join(f"{SOURCE_LABEL[s]} {n}" for s, n in wins.items()))
    lags = [(e["company"], e["lag"]["simplytk"]) for e in state["openings"].values() if (e.get("lag") or {}).get("simplytk")]
    if lags:
        print("SimplyTK's own 'detected after posting' figures:", "; ".join(f"{c}: {l}" for c, l in lags))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Spring-week monitor (Trackr + SimplyTK -> ntfy)")
    ap.add_argument("--state", default=os.getenv("STATE_PATH", "state.json"))
    ap.add_argument("--dry-run", action="store_true", help="print alerts instead of sending them")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="poll forever every SECONDS (min 60)")
    ap.add_argument("--test-notify", action="store_true", help="send a test push and exit")
    ap.add_argument("--report", action="store_true", help="show which source spotted openings first")
    args = ap.parse_args()

    if args.report:
        report(load_state(args.state))
        return 0

    if not args.dry_run and not NTFY_TOPIC:
        sys.exit("NTFY_TOPIC is not set. Export it locally, or add a GitHub Actions secret named NTFY_TOPIC.")

    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "en-GB,en;q=0.9"})
    send = dry_sender if args.dry_run else make_ntfy_sender(session)

    if args.test_notify:
        send("Test from your spring-week monitor", "If you can read this, push notifications work.", None, 4, ["white_check_mark"])
        print("test push sent")
        return 0

    fetchers = {"trackr": lambda now: fetch_trackr(session, now),
                "simplytk": lambda now: fetch_simplytk(session, now)}

    def one_pass() -> int:
        now = datetime.now(timezone.utc)
        print(f"[{now:%Y-%m-%d %H:%M:%S}Z] checking...", flush=True)
        state = load_state(args.state)
        code = run_once(state, fetchers, send, now)
        save_state(args.state, state)
        return code

    if args.loop:
        interval = max(args.loop, 60)
        while True:
            try:
                one_pass()
            except Exception as exc:  # noqa: BLE001  keep the loop alive
                print(f"pass crashed: {exc}", flush=True)
            time.sleep(interval + random.uniform(0, 15))
    return one_pass()


if __name__ == "__main__":
    sys.exit(main())
