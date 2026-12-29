"""Read-only Anki progress snapshot for Karan's January exams.

Downloads the collection from AnkiWeb into a throwaway folder (a full DOWNLOAD,
never an upload, so AnkiWeb is never changed), then writes study stats as JSON.

Env: ANKIWEB_USER, ANKIWEB_PASS (GitHub Actions secrets). Optional: OUT (output path).
Local test without syncing: python anki_stats.py --local path/to/collection.anki2
"""
import datetime as dt
import json
import os
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

from anki.collection import Collection
from anki.errors import NetworkError, SyncError, SyncErrorKind
from anki.sync_pb2 import SyncCollectionResponse

SCOPE = "tag:Econ"  # every exam card carries an Econ::MODULE::... tag; decks get renamed, tags do not
MODULES = {"ECON0002": "Econ::ECON0002*", "ECON0005": "Econ::ECON0005*", "ECON0010": "Econ::ECON0010*"}
BACK_IN_LONDON = dt.date(2027, 1, 7)  # India / Sri Lanka (UTC+5:30) before this date
RETRY_WAITS = (30, 90)  # seconds; AnkiWeb sometimes answers "429 Too Many Requests", so back off


def local_tz(now_utc: dt.datetime) -> ZoneInfo:
    london = now_utc.astimezone(ZoneInfo("Europe/London"))
    return ZoneInfo("Europe/London") if london.date() >= BACK_IN_LONDON else ZoneInfo("Asia/Kolkata")


def download_collection() -> Collection:
    # Secrets typed on a phone often pick up a trailing space/newline; AnkiWeb then rejects them.
    user = os.environ["ANKIWEB_USER"].strip().lower()
    pw = os.environ["ANKIWEB_PASS"].strip("\r\n ")
    folder = tempfile.mkdtemp()
    col = Collection(os.path.join(folder, "collection.anki2"))
    auth = col.sync_login(user, pw, None)
    out = col.sync_collection(auth, False)
    if out.new_endpoint:
        auth.endpoint = out.new_endpoint
    R = SyncCollectionResponse.ChangesRequired
    if out.required in (R.FULL_SYNC, R.FULL_DOWNLOAD, R.FULL_UPLOAD):
        # Empty local collection: always take AnkiWeb's copy. upload=False is the safety lock.
        col.close_for_full_sync()
        col.full_upload_or_download(auth=auth, server_usn=out.server_media_usn, upload=False)
        col.reopen(after_full_sync=True)
    return col


def download_with_retry() -> Collection:
    """Retry brief AnkiWeb failures. Each attempt starts again from an empty local collection."""
    for wait in RETRY_WAITS:
        try:
            return download_collection()
        except (NetworkError, SyncError) as e:
            # A rejected login will not fix itself, and repeating it could lock the account.
            if isinstance(e, SyncError) and e.kind == SyncErrorKind.AUTH:
                raise
            # Only the error type: this log is public.
            print(f"AnkiWeb download failed ({type(e).__name__}); retrying in {wait}s", file=sys.stderr, flush=True)
            time.sleep(wait)
    return download_collection()


def day_start_ms(day: dt.date, tz: ZoneInfo, rollover: int) -> int:
    start = dt.datetime.combine(day, dt.time(rollover), tzinfo=tz)
    return int(start.timestamp() * 1000)


def stats(col: Collection) -> dict:
    now = dt.datetime.now(dt.timezone.utc)
    tz = local_tz(now)
    rollover = int(col.get_config("rollover", 4) or 4)
    local_now = now.astimezone(tz)
    # Anki's day starts at the rollover hour, not midnight
    today = (local_now - dt.timedelta(hours=rollover)).date()

    scope = SCOPE
    cids = col.find_cards(scope)
    if not cids:
        sys.exit("No cards tagged Econ in this collection: refusing to publish misleading zeros")
    cid_set = ",".join(str(c) for c in cids) or "0"

    def day_block(day: dt.date) -> dict:
        lo, hi = day_start_ms(day, tz, rollover), day_start_ms(day + dt.timedelta(days=1), tz, rollover)
        reviews, ms = col.db.first(
            f"select count(), coalesce(sum(time),0) from revlog where id >= ? and id < ? and cid in ({cid_set})",
            lo, hi)
        new = col.db.scalar(
            f"select count() from (select cid, min(id) m from revlog where cid in ({cid_set}) group by cid) "
            "where m >= ? and m < ?", lo, hi)
        return {"date": day.isoformat(), "minutes": round(ms / 60000, 1), "reviews": reviews, "new_introduced": new}

    def count(q: str) -> int:
        return len(col.find_cards(f"{scope} {q}"))

    week_ago = day_start_ms(today - dt.timedelta(days=7), tz, rollover)
    passed, total = col.db.first(
        f"select coalesce(sum(ease > 1),0), count() from revlog where type = 1 and id >= ? and cid in ({cid_set})",
        week_ago)

    last_ms = col.db.scalar(f"select max(id) from revlog where cid in ({cid_set})")
    last_review = dt.datetime.fromtimestamp(last_ms / 1000, tz).isoformat(timespec="minutes") if last_ms else None

    return {
        "generated_at_utc": now.isoformat(timespec="seconds"),
        "local_time": local_now.isoformat(timespec="minutes"),
        "timezone": str(tz),
        "anki_day": today.isoformat(),
        "scope": SCOPE,
        "last_review_local": last_review,
        "today_so_far": day_block(today),
        "yesterday": day_block(today - dt.timedelta(days=1)),
        "day_before": day_block(today - dt.timedelta(days=2)),
        "last_7_days": [day_block(today - dt.timedelta(days=i)) for i in range(7)],
        "due_now": count("is:due -is:suspended"),
        "due_by_module": {m: count(f"tag:{t} is:due -is:suspended") for m, t in MODULES.items()},
        "unseen_new": count("is:new -is:suspended"),
        "unseen_by_module": {m: len(col.find_cards(f"{scope} tag:{t} is:new -is:suspended".strip())) for m, t in MODULES.items()},
        "total_cards_by_module": {m: len(col.find_cards(f"{scope} tag:{t}".strip())) for m, t in MODULES.items()},
        "true_retention_7d_pct": round(100 * passed / total, 1) if total else None,
        "mature_review_count_7d": total,
    }


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--local":
        col = Collection(sys.argv[2])
    else:
        col = download_with_retry()
    data = stats(col)
    col.close()
    out = os.environ.get("OUT", "latest.json")
    with open(out, "w") as f:
        json.dump(data, f, indent=2)
    print(json.dumps({k: data[k] for k in ("local_time", "due_now", "unseen_new", "today_so_far")}))


if __name__ == "__main__":
    main()
