"""Follows the bidding on published listings.

Tradera has no bid history in its API, so the server reads each listing (GET /v4/items/{id}) on a schedule
that tightens towards the end, and notes the time whenever the highest bid changes ("last bid").
  more than a day left   every hour
  more than 6 hours      every 30 min
  more than an hour      every 10 min
  more than 10 minutes   every 2 min
  less                   every 30 s
  ended                  once more after the end (for the winner), then a last check 10 min later

Tradera allows 10 000 calls per method per 24 hours. The checker keeps its own count: past SOFT_BUDGET
calls in the last 24 h it only follows listings in their last hour (and ended ones), past HARD_BUDGET it
stops until the count drops. On HTTP 429 it pauses all checks, 5 minutes first and doubling up to an hour.
"""
import logging
import threading
import time
from collections import deque
from datetime import datetime

from . import config, db, tradera

log = logging.getLogger("bids")
_wake = threading.Event()
SOFT_BUDGET = 6000
HARD_BUDGET = 9000
_calls: deque = deque()                                  # times of our GET /v4/items calls, last 24 h
_pause = {"until": 0.0, "step": 0.0}


def _count(now: float) -> int:
    while _calls and _calls[0] < now - 86400:
        _calls.popleft()
    return len(_calls)


def status() -> dict:
    now = time.time()
    return {"calls_24h": _count(now), "paused_until": _pause["until"] if _pause["until"] > now else None}


def _interval(item: dict, now: float) -> float | None:
    end = item["tr_end"] or item["listing_end_at"]
    if item["tr_ended"]:
        if item["tr_checked_at"] and end and item["tr_checked_at"] > end + 600:
            return None                                       # final result recorded
        return 600 if item["tr_checked_at"] and end and item["tr_checked_at"] > end else 30
    if not end:
        return 300
    left = end - now
    if left > 86400:
        return 3600
    if left > 6 * 3600:
        return 1800
    if left > 3600:
        return 600
    if left > 600:
        return 120
    return 30


def _epoch(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def check(item_id: int) -> dict:
    """Reads one listing from Tradera and stores its bidding state."""
    item = db.one("SELECT * FROM items WHERE id = ?", item_id)
    tid = item["tradera_item_id"] if item else None
    if not tid:
        raise ValueError("The item has no Tradera id")
    now = time.time()
    if _pause["until"] > now:
        raise RuntimeError("Tradera asked us to slow down; checks resume at "
                           + datetime.fromtimestamp(_pause["until"]).strftime("%H:%M"))
    _calls.append(now)
    try:
        r = tradera._call(tradera._session(user=True), "GET", f"/v4/items/{tid}") or {}
    except Exception as exc:
        if "HTTP 429" in str(exc):
            _pause["step"] = min(3600, (_pause["step"] or 150) * 2)
            _pause["until"] = now + _pause["step"]
            log.warning("Tradera call limit reached (%s calls in 24 h); pausing bid checks for %d min",
                        _count(now), _pause["step"] // 60)
            raise
        db.update_item(item_id, tr_checked_at=now, tr_error=str(exc)[:300])
        raise
    _pause["step"] = 0
    status = r.get("status") or {}
    bids = int(r.get("totalBids") or 0)
    bid = r.get("maxBid") if bids else None
    bidder = (r.get("maxBidder") or {}).get("alias") or ""
    winner = ""
    if status.get("gotWinner"):
        buyers = r.get("buyerList") or []
        winner = (buyers[0].get("alias") if buyers else "") or bidder
    fields = {"tr_bid": bid, "tr_bids": bids, "tr_bidder": bidder, "tr_winner": winner, "tr_next_bid": r.get("nextBid"),
              "tr_end": _epoch(r.get("endDate")) or item["tr_end"], "tr_ended": 1 if status.get("ended") else 0,
              "tr_link": r.get("itemLink") or item["tr_link"] or "", "tr_thumb": r.get("thumbnailLink") or item["tr_thumb"] or "",
              "tr_checked_at": now, "tr_error": ""}
    if bids and (bids != (item["tr_bids"] or 0) or bid != item["tr_bid"]):
        fields["tr_last_bid_at"] = now                       # first seen now; Tradera doesn't give bid times
        db.run("INSERT INTO bids (item_id, at, amount, bidder, total_bids) VALUES (?, ?, ?, ?, ?)", item_id, now, bid, bidder, bids)
        log.info("item %s: bid %s kr by %s (%s bids)", item_id, bid, bidder or "?", bids)
    db.update_item(item_id, **fields)
    return fields


def _due(now: float) -> list:
    if _pause["until"] > now:
        return []
    used = _count(now)
    if used >= HARD_BUDGET:
        return []
    rows = db.query("SELECT * FROM items WHERE status = 'published' AND tradera_item_id IS NOT NULL")
    due = []
    for r in rows:
        step = _interval(r, now)
        if step is None or (r["tr_checked_at"] and now - r["tr_checked_at"] < step):
            continue
        end = r["tr_end"] or r["listing_end_at"]
        if used >= SOFT_BUDGET and not r["tr_ended"] and (not end or end - now > 3600):
            continue                                      # save the calls for listings about to end
        due.append((now - (r["tr_checked_at"] or 0) - step, r["id"]))
    due.sort(reverse=True)                                 # most overdue first
    return [i for _, i in due]


def refresh_all() -> int:
    """The Refresh button: listings not read in the last 5 minutes (ended ones with a result are skipped)."""
    n, now = 0, time.time()
    for r in db.query("SELECT * FROM items WHERE status = 'published' AND tradera_item_id IS NOT NULL"):
        if _interval(r, now) is None or (r["tr_checked_at"] and now - r["tr_checked_at"] < 300):
            continue
        if _pause["until"] > time.time() or _count(time.time()) >= HARD_BUDGET:
            break
        try:
            check(r["id"])
            n += 1
        except Exception as exc:
            log.warning("checking item %s failed: %s", r["id"], exc)
        time.sleep(0.5)
    return n


def kick():
    _wake.set()


def _worker():
    while True:
        if config.tradera_ready():
            for item_id in _due(time.time()):
                if _pause["until"] > time.time():
                    break
                try:
                    check(item_id)
                except Exception as exc:
                    if "HTTP 429" not in str(exc):
                        log.warning("checking item %s failed: %s", item_id, exc)
                time.sleep(1)                               # gentle on Tradera's rate limits
        _wake.wait(15)
        _wake.clear()


def start():
    threading.Thread(target=_worker, daemon=True, name="bids").start()


def table() -> list:
    """Rows for the Auctions page."""
    rows = db.query("SELECT * FROM items WHERE tradera_item_id IS NOT NULL AND status = 'published' ORDER BY COALESCE(tr_end, listing_end_at)")
    out = []
    for r in rows:
        photo = db.one("SELECT framed FROM files WHERE item_id = ? AND kind = 'photo' AND framed != '' ORDER BY seq LIMIT 1", r["id"])
        out.append({
            "id": r["id"], "title": r["title"], "tradera_item_id": r["tradera_item_id"],
            "link": r["tr_link"] or f"https://www.tradera.com/item/{r['tradera_item_id']}",
            "image": f"/media/{photo['framed']}" if photo else (r["tr_thumb"] or None),
            "bid": r["tr_bid"], "bids": r["tr_bids"] or 0, "next_bid": r["tr_next_bid"], "start_price": r["start_price"],
            "last_bid_at": r["tr_last_bid_at"], "bidder": r["tr_bidder"] or "", "winner": r["tr_winner"] or "",
            "end": r["tr_end"] or r["listing_end_at"], "ended": bool(r["tr_ended"]),
            "checked_at": r["tr_checked_at"], "error": r["tr_error"] or "",
        })
    return out
