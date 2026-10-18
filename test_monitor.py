"""Offline tests. Run from the project folder:  python -m unittest discover -s tests -v"""
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
import monitor as m  # noqa: E402

NOW = datetime(2026, 10, 18, 21, 0, tzinfo=timezone.utc)


def item(src, ext, company, title, **kw):
    return m.Item(source=src, ext_id=ext, company=company, title=title, url=kw.pop("url", "https://x"), **kw)


class Recorder:
    def __init__(self, fail_times=0):
        self.sent = []
        self.fail_times = fail_times

    def __call__(self, title, message, click=None, priority=4, tags=("bell",)):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("ntfy down")
        self.sent.append((title, message, click))

    def titles(self):
        return [t for t, _, _ in self.sent]


def fresh_state():
    return {"version": 1, "sources": {}, "openings": {}}


class ParseSimplyTK(unittest.TestCase):
    def test_fixture(self):
        rows, expected = m.parse_simplytk_page((HERE / "simplytk_page1.html").read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 25)
        self.assertEqual(expected, 27)
        self.assertEqual(len({r["uuid"] for r in rows}), 25)
        first = rows[0]
        self.assertEqual((first["company"], first["tag"]), ("Macquarie", "Spring week"))
        cit = next(r for r in rows if r["company"] == "Citadel Securities")
        self.assertEqual(cit["deadline"], "29 Jan")
        self.assertEqual(cit["lag"], "1 min")
        self.assertTrue(cit["apply"].startswith("https://www.citadelsecurities.com/"))
        tags = {r["tag"] for r in rows}
        self.assertEqual(tags, {"Spring week", "Summer internship", "Off-cycle"})

    def test_page_cap_and_tag_filter(self):
        html = (HERE / "simplytk_page1.html").read_text(encoding="utf-8")
        calls = []
        class R:
            text = html
            def raise_for_status(self): pass
        class S:
            def get(self, url, **k):
                calls.append(url)
                return R()
        old = m.SIMPLYTK_MAX_PAGES
        try:
            m.SIMPLYTK_MAX_PAGES = 1
            items = m.fetch_simplytk(S(), NOW)
        finally:
            m.SIMPLYTK_MAX_PAGES = old
        self.assertEqual(len(calls), 1)                       # never reads past the cap
        self.assertEqual(len(items), 17)                      # 25 rows -> 17 tagged "Spring week"
        self.assertTrue(all(i.source == "simplytk" and i.url.startswith("http") for i in items))

    def test_untagged_rows_skipped_and_layout_drift_detected(self):
        def row(i, tag):
            cells = f"<td>{tag}</td>" if tag else "<td>London</td>"
            uid = f"{i:08x}-0000-0000-0000-000000000000"
            return (f'<tr><td><a href="/companies/co{i}">Co{i}</a></td><td><a href="/openings/co{i}-prog-{uid}">Prog {i}</a></td>'
                    f'{cells}<td><a href="https://apply.example/{i}">Apply</a></td></tr>')
        def session_for(rows):
            html = "<html><body><p>3 live UK openings</p><table>" + "".join(rows) + "</table></body></html>"
            class R:
                text = html
                def raise_for_status(self): pass
            class S:
                def get(self, *a, **k): return R()
            return S()
        old = m.SIMPLYTK_MAX_PAGES
        try:
            m.SIMPLYTK_MAX_PAGES = 1
            items = m.fetch_simplytk(session_for([row(1, "Spring week"), row(2, "Summer internship"), row(3, "")]), NOW)
            self.assertEqual([i.company for i in items], ["Co1"])        # untagged + summer skipped
            with self.assertRaises(m.ParseError):                         # no row has a known tag at all
                m.fetch_simplytk(session_for([row(1, ""), row(2, "")]), NOW)
        finally:
            m.SIMPLYTK_MAX_PAGES = old

    def test_empty_page_raises_via_fetch(self):
        class R:
            text = "<html><body>blocked</body></html>"
            def raise_for_status(self): pass
        class S:
            def get(self, *a, **k): return R()
        with self.assertRaises(m.ParseError):
            m.fetch_simplytk(S(), NOW)


class TrackrLive(unittest.TestCase):
    def test_rules(self):
        live = m.trackr_is_live
        self.assertFalse(live({"openingDate": None, "url": None}, NOW))                     # not open yet
        self.assertTrue(live({"openingDate": None, "url": "https://apply"}, NOW))           # link, no date
        self.assertTrue(live({"openingDate": "2026-10-15T00:00:00.000Z"}, NOW))
        self.assertFalse(live({"openingDate": "2026-10-25T00:00:00.000Z"}, NOW))            # future
        self.assertFalse(live({"openingDate": "2026-10-06T00:00:00.000Z",
                               "closingDate": "2026-10-05T00:00:00.000Z"}, NOW))             # Kroll-style bad data
        self.assertFalse(live({"openingDate": "2026-10-01T00:00:00.000Z",
                               "closingDate": "2026-10-16T00:00:00.000Z"}, NOW))             # closed
        self.assertTrue(live({"openingDate": "2026-10-01T00:00:00.000Z",
                              "closingDate": "2026-10-18T00:00:00.000Z"}, NOW))             # closes today: still open

    def test_real_sample(self):
        data = json.loads((HERE / "trackr_sample.json").read_text())["programmes"]
        live = [p for p in data if m.trackr_is_live(p, NOW)]
        names = {(p["company"]["name"]) for p in live}
        self.assertTrue({"J.P. Morgan", "Evercore", "Macquarie Group"} <= names)
        self.assertNotIn("Lazard", names)   # no opening date yet
        self.assertNotIn("Kroll", names)    # closed


class Matching(unittest.TestCase):
    def same(self, c1, t1, c2, t2):
        return m.company_match(m.norm_company(c1), m.norm_company(c2)) and \
            m.title_match(m.title_tokens(t1), m.title_tokens(t2))

    def test_same_opening_across_sources(self):
        self.assertTrue(self.same("Macquarie Group", "2027 Spring Insight Programme", "Macquarie", "2027 Spring Insight Programme"))
        self.assertTrue(self.same("Citadel", "Discover Citadel | Citadel Securities",
                                  "Citadel Securities", "Discover Citadel Securities 2027 (EMEA)"))
        self.assertTrue(self.same("J.P. Morgan", "2027 Spring Insights: Influence & Execute",
                                  "J.P. Morgan", "2027 Spring Insights: Influence & Execute"))

    def test_different_openings_stay_different(self):
        self.assertFalse(self.same("J.P. Morgan", "2027 Spring Insights: Analyse & Trade",
                                   "J.P. Morgan", "2027 Spring Insights: Shape & Advance"))
        self.assertFalse(self.same("Nomura", "2027 - Explore Nomura - SEO Programme",
                                   "Nomura", "2027 - Discover Nomura Programme - Insight Programme"))
        self.assertFalse(self.same("Jefferies", "2027 Equity Research Spring Week Programme",
                                   "Jefferies", "2027 Investment Banking Spring Week Programme"))
        self.assertFalse(self.same("Fidelity International", "2027 Spring Insight Programme",
                                   "Fidelity International", "2027 Women in Investment Management Spring Insight Programme"))


class RunOnce(unittest.TestCase):
    def run_pass(self, state, trackr, simply, send, now=NOW):
        def ft(_now):
            if isinstance(trackr, Exception): raise trackr
            return trackr
        def fs(_now):
            if isinstance(simply, Exception): raise simply
            return simply
        return m.run_once(state, {"trackr": ft, "simplytk": fs}, send, now, log=lambda *_: None)

    def test_seed_silent_then_new_alerts_once(self):
        st, rec = fresh_state(), Recorder()
        t = [item("trackr", "t1", "Evercore", "Spring Insight (2027)")]
        s = [item("simplytk", "s1", "Macquarie", "2027 Spring Insight Programme")]
        self.run_pass(st, t, s, rec)
        self.assertEqual(rec.titles(), ["Monitor is live"])          # seeding is silent
        self.run_pass(st, t, s, rec)
        self.assertEqual(rec.titles(), ["Monitor is live"])          # nothing new, nothing sent
        t2 = t + [item("trackr", "t2", "Lazard", "2027 Spring Insight Programme", deadline="1 Nov")]
        self.run_pass(st, t2, s, rec)
        self.assertEqual(rec.titles()[-1], "New spring week: Lazard")
        n = len(rec.sent)
        self.run_pass(st, t2, s, rec)
        self.assertEqual(len(rec.sent), n)                             # no repeat

    def test_cross_source_duplicate_alerts_once(self):
        st, rec = fresh_state(), Recorder()
        self.run_pass(st, [item("trackr", "t1", "Evercore", "Spring Insight (2027)")], [], rec)
        n = len(rec.sent)
        # Citadel appears on BOTH sources in the same run
        t = [item("trackr", "t1", "Evercore", "Spring Insight (2027)"),
             item("trackr", "t9", "Citadel", "Discover Citadel | Citadel Securities")]
        s = [item("simplytk", "s9", "Citadel Securities", "Discover Citadel Securities 2027 (EMEA)", lag="1 min")]
        self.run_pass(st, t, s, rec)
        self.assertEqual(sum(1 for x in rec.titles()[n:] if x.startswith("New spring week")), 1)
        e = next(v for v in st["openings"].values() if "Citadel" in v["company"])
        self.assertEqual(set(e["first_seen"]), {"trackr", "simplytk"})
        self.assertIn("detected 1 min", m.build_message(e))

    def test_second_source_seen_later_is_not_realerted(self):
        st, rec = fresh_state(), Recorder()
        t = [item("trackr", "t1", "Evercore", "Spring Insight (2027)")]
        self.run_pass(st, t, [], rec)
        n = len(rec.sent)
        s = [item("simplytk", "s1", "Evercore", "Spring Insight 2027")]
        self.run_pass(st, t, s, rec)
        self.assertEqual(len(rec.sent), n)

    def test_failed_push_is_retried(self):
        st = fresh_state()
        ok = Recorder()
        self.run_pass(st, [item("trackr", "t1", "A", "Prog one")], [item("simplytk", "s1", "B", "Prog two")], ok)
        flaky = Recorder(fail_times=1)  # the first push attempt fails, the retry next pass works
        t = [item("trackr", "t1", "A", "Prog one"), item("trackr", "t2", "C", "Brand new programme")]
        self.run_pass(st, t, [item("simplytk", "s1", "B", "Prog two")], flaky)
        self.assertFalse([x for x in flaky.titles() if x.startswith("New spring week")])
        self.run_pass(st, t, [item("simplytk", "s1", "B", "Prog two")], flaky)   # recovers -> sends
        self.assertEqual([x for x in flaky.titles() if x.startswith("New spring week")], ["New spring week: C"])

    def test_source_failure_alert_once_then_recovery(self):
        st, rec = fresh_state(), Recorder()
        s = [item("simplytk", "s1", "B", "Prog two")]
        self.run_pass(st, [item("trackr", "t1", "A", "Prog one")], s, rec)
        boom = RuntimeError("layout changed")
        for _ in range(5):
            self.run_pass(st, boom, s, rec)
        self.assertEqual(sum(1 for x in rec.titles() if x.startswith("Monitor problem")), 1)
        self.run_pass(st, [item("trackr", "t1", "A", "Prog one")], s, rec)
        self.assertTrue(any(x.startswith("Monitor recovered") for x in rec.titles()))

    def test_source_returning_after_outage_does_not_flood(self):
        st, rec = fresh_state(), Recorder()
        t = [item("trackr", "t1", "A", "Prog one")]
        self.run_pass(st, t, RuntimeError("down"), rec)       # simplytk down on very first run
        n = len(rec.sent)
        s = [item("simplytk", f"s{i}", f"Firm{i}", "Insight thing") for i in range(10)]
        self.run_pass(st, t, s, rec)                           # first successful pass is silent
        self.assertEqual(len(rec.sent), n)

    def test_both_sources_down_returns_error_code(self):
        self.assertEqual(self.run_pass(fresh_state(), RuntimeError("x"), RuntimeError("y"), Recorder()), 1)


if __name__ == "__main__":
    unittest.main()
