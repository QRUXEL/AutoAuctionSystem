import asyncio
import base64
import hmac
import io
import json
import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, FastAPI, Form, HTTPException, Request, UploadFile, File
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import config, db, describe, ftp, imaging, ingest, layout, station, tradera, videos, videohost, schedule, bids

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("app")
WEB = Path(__file__).parent / "static"          # the built React app (see web/)
EDITABLE_ITEM = {"title", "description", "category_id", "category_path", "start_price", "buy_now_price", "duration_days",
                 "end_at", "shipping_override", "accepted_bidder_override", "attributes"}
STATUSES = ("capturing", "processing", "review", "publishing", "sent", "published", "withdrawn", "error")


@asynccontextmanager
async def lifespan(_app):
    db.init()
    ingest.start()
    videos.start()
    videohost.start()
    bids.start()
    ftp.start()
    yield


app = FastAPI(title="Auction station", lifespan=lifespan)


@app.middleware("http")
async def auth(request: Request, call_next):
    if request.url.path == "/healthz" or request.url.path.startswith("/v/"):   # health check, public video pages
        return await call_next(request)
    key = request.headers.get("x-station-key", "")
    if config.STATION_KEY and hmac.compare_digest(key, config.STATION_KEY):
        return await call_next(request)
    if config.REVIEW_PASSWORD:
        try:
            scheme, token = request.headers.get("authorization", " ").split(" ", 1)
            password = base64.b64decode(token).decode().split(":", 1)[1] if scheme.lower() == "basic" else ""
        except Exception:
            password = ""
        if not hmac.compare_digest(password, config.REVIEW_PASSWORD):
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Auction station"'})
    return await call_next(request)


# ---- items -------------------------------------------------------------------
def _url(rel: str) -> str | None:
    if not rel:
        return None
    path = config.ITEMS / rel
    v = int(path.stat().st_mtime) if path.exists() else 0
    return f"/media/{rel}?v={v}"


def item_json(item: dict) -> dict:
    files = db.query("SELECT * FROM files WHERE item_id = ? ORDER BY kind, seq", item["id"])
    item["photos"] = [{
        "seq": f["seq"],
        "framed": _url(f["framed"]),
        "raw": f"/media/{f['raw']}" if f["raw"] else _url(f["framed"]),
        "has_original": bool(f["raw"]),
        "id": f["id"],
        "preview": f"/api/items/{item['id']}/photos/{f['seq']}/preview?f={f['id']}",
        "crop": json.loads(f["crop"] or f["crop_auto"] or "null"),
        "manual_crop": bool(f["crop"]),
        "adjust": json.loads(f["adjust"]) if f["adjust"] else {"brightness": 0, "contrast": 0},
        "name": f["name"],
    } for f in files if f["kind"] == "photo"]
    item["changed_since_sent"] = item["status"] == "sent" and _changed_since_sent(item["id"])
    end, how = schedule.resolve(item, config.settings())
    item["end_preview"] = {"at": schedule.to_local(end) if end else None, "text": (schedule.human(end) if end else "") , "how": how,
                            "problem": "" if item.get("listing_end_at") and item["status"] in ("sent", "published") else schedule.problem(end)}
    item["shipping_options"] = tradera.item_shipping(item, config.settings())
    host = videohost.view(item["id"])
    item["video_host"] = host
    item["videos"] = [{"seq": f["seq"], "url": f"/media/{f['raw']}" if f["raw"] else
                       (f"/v/{videos.ensure_token(f['id'])}/video.mp4" if f["web_status"] == "ready" else None), "name": f["name"],
                       # with the video site set up, the public link is streamhjalpen.tv's; otherwise this server's /v page
                       "public_url": (host or {}).get("url") if host is not None else (videos.public_url(f["token"]) if f["token"] else None),
                       "public_path": None if host is not None else (f"/v/{f['token']}" if f["token"] else None),
                       "preview": f"/v/{videos.ensure_token(f['id'])}/video.mp4" if f["web_status"] == "ready" else None,
                       "web_status": f["web_status"] or ""} for f in files if f["kind"] == "video"]
    return item


def get_item(item_id: int) -> dict:
    item = db.one("SELECT * FROM items WHERE id = ?", item_id)
    if not item:
        raise HTTPException(404, "No such item")
    return item


def _need_original(f: dict):
    if not ingest.has_original(f):
        raise HTTPException(409, "This photo's camera original was deleted to save space, so it can't be cropped or adjusted "
                                 "any more. Add a new photo instead.")


def get_photo(item_id: int, seq: int) -> dict:
    f = db.one("SELECT * FROM files WHERE item_id = ? AND kind = 'photo' AND seq = ?", item_id, seq)
    if not f:
        raise HTTPException(404, "No such photo")
    return f


def editable(item: dict):
    if item["status"] in ("publishing", "published", "processing", "capturing"):
        raise HTTPException(409, f"Item is {item['status']}")


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/info")
def info():
    counts = {s: 0 for s in STATUSES}
    for row in db.query("SELECT status, COUNT(*) AS n FROM items GROUP BY status"):
        counts[row["status"]] = row["n"]
    loose = db.one("SELECT COUNT(*) AS n FROM files WHERE item_id = 0")["n"]
    return {"tradera_ready": config.tradera_ready(), "dry_run": config.dry_run(), "auto_commit": bool(config.get("TRADERA_AUTO_COMMIT")),
            "ai_ready": bool(config.get("ANTHROPIC_API_KEY")), "photo_aspect": imaging.photo_aspect(),
            "counts": counts, "loose": loose, "camera_offset": ingest.camera_offset(),
            "campaign_code": config.settings().get("campaign_code") or "",
            "accepted_bidder_id": config.settings().get("accepted_bidder_id"),
            "charity": {"id": config.settings().get("charity_id"), "name": config.settings().get("charity_name") or "",
                        "anonymous": bool(config.settings().get("charity_anonymous"))},
            "video_host": videohost.BASE_URL if videohost.configured() else None, "video_site": videohost.summary()}


@app.get("/api/items")
def list_items(status: str = ""):
    statuses = [s for s in status.split(",") if s]
    if statuses:
        marks = ",".join("?" * len(statuses))
        rows = db.query(f"SELECT * FROM items WHERE status IN ({marks}) ORDER BY id DESC LIMIT 500", *statuses)
    else:
        rows = db.query("SELECT * FROM items ORDER BY id DESC LIMIT 500")
    return [item_json(r) for r in rows]


@app.post("/api/items")
async def open_item(request: Request):
    """Called by the station controller just before it starts shooting."""
    body = await request.json() if await request.body() else {}
    return {"id": ingest.open_item("station", body.get("photos"), body.get("videos"))}


@app.post("/api/items/{item_id}/captured")
def captured(item_id: int):
    item = get_item(item_id)
    if item["source"] == "session":       # a turntable run inside an item started by hand: the item stays open
        return {"ok": True, "session": True}
    db.update_item(item_id, captured_at=db.now())
    return {"ok": True}


@app.get("/api/items/{item_id}")
def read_item(item_id: int):
    return item_json(get_item(item_id))


@app.patch("/api/items/{item_id}")
def patch_item(item_id: int, body: dict = Body(...)):
    editable(get_item(item_id))
    fields = {k: (v if v != "" or k in ("title", "description", "category_path", "end_at") else None)
              for k, v in body.items() if k in EDITABLE_ITEM}
    if "attributes" in fields:                 # {"<attribute id>": ["value", ...]}
        v = fields["attributes"]
        if v is not None and not isinstance(v, dict):
            raise HTTPException(422, "attributes must be an object")
        fields["attributes"] = json.dumps({str(k): (x if isinstance(x, list) else [x]) for k, x in (v or {}).items() if x not in (None, "", [])})
    if "shipping_override" in fields:          # a list of options, or null for the defaults in Settings
        v = fields["shipping_override"]
        if v is not None and not isinstance(v, list):
            raise HTTPException(422, "shipping_override must be a list or null")
        fields["shipping_override"] = json.dumps(v) if v is not None else ""
    if fields.get("end_at") and not schedule.parse_local(fields["end_at"]):
        raise HTTPException(422, "end_at must be a date and time like 2026-12-13T20:00")
    db.update_item(item_id, **fields)
    if "title" in fields:
        videohost.kick()
    return item_json(get_item(item_id))


@app.post("/api/items/{item_id}/video-host/retry")
def video_host_retry(item_id: int):
    get_item(item_id)
    videohost.retry(item_id)
    return item_json(get_item(item_id))


@app.post("/api/items/{item_id}/regenerate")
def regenerate(item_id: int, body: dict = Body(default={})):
    editable(get_item(item_id))
    ingest.reprocess(item_id, photos=bool(body.get("photos", True)), text=bool(body.get("text", True)))
    return {"ok": True}


# ---- listing on tradera.com by hand (the only way to donate to a charity; the API has no charity field) ----
@app.post("/api/items/{item_id}/manual-listing")
async def manual_listing(item_id: int):
    """Everything to fill in on tradera.com's sell form, with the charity preselected. Uploads the video first
    so the description holds a working link."""
    item = get_item(item_id)
    if item["status"] not in ("review", "error", "sent"):
        raise HTTPException(409, f"Item is {item['status']}")
    try:
        item, paths, settings, video_url = await asyncio.to_thread(_listing, item_id, True)
    except Exception as exc:
        raise HTTPException(409, str(exc))
    end, how = schedule.resolve(item, settings)
    payload = tradera.build_payload(item, settings, video_url, end)
    attrs = []
    try:
        defs = {str(a["id"]): a for a in tradera.attribute_definitions(item["category_id"])} if item["category_id"] else {}
        for aid, values in json.loads(item.get("attributes") or "{}").items():
            if aid in defs and values:
                attrs.append({"name": defs[aid]["name"], "value": ", ".join(map(str, values))})
    except Exception:
        pass
    shipping = []
    products = {}
    try:
        products = {(p["providerId"], p["productId"]): p for p in tradera.shipping_products()}
    except Exception:
        pass
    for o in tradera.item_shipping(item, settings):
        if o.get("pickup"):
            shipping.append(f"Avhämtning{(' i ' + o['place']) if o.get('place') else ''}")
        else:
            p = products.get((o.get("shippingProviderId"), o.get("shippingProductId")))
            name = (p["name"] if p["name"].lower().startswith(p["provider"].lower()) else f"{p['provider']} {p['name']}") if p \
                else f"leverantör {o.get('shippingProviderId')}"
            shipping.append(f"{name}: {o.get('cost') or 0} kr" + (" (gratis)" if not o.get("cost") else ""))
    bidder = next((b["description"] for b in (tradera.bidder_types() if config.get("TRADERA_APP_ID") else [])
                   if b["id"] == payload["acceptedBidderId"]), "")
    charity_id = settings.get("charity_id")
    return {
        "sell_url": f"https://www.tradera.com/selling/new?charityId={charity_id}" if charity_id else "https://www.tradera.com/selling/new",
        "charity": settings.get("charity_name") or "", "charity_id": charity_id,
        "photos": len(paths), "photos_zip": f"/api/items/{item_id}/photos.zip",
        "photo_urls": [f"/media/{p.relative_to(config.ITEMS)}" for p in paths],
        "fields": [f for f in [
            {"name": "Rubrik", "value": payload["title"]},
            {"name": "Beskrivning", "value": payload["description"], "long": True},
            {"name": "Kategori", "value": item["category_path"] or ""},
            *attrs,
            {"name": "Utropspris", "value": f"{payload['startPrice']} kr"},
            {"name": "Köp nu-pris", "value": f"{payload['buyItNowPrice']} kr" if payload.get("buyItNowPrice") else ""},
            {"name": "Sluttid", "value": f"{schedule.human(end)} ({schedule.to_local(end).replace('T', ' ')})" if end else f"{payload['duration']} dagar"},
            {"name": "Frakt", "value": "\n".join(shipping), "long": len(shipping) > 1},
            {"name": "Fraktvillkor", "value": payload.get("shippingCondition") or ""},
            {"name": "Vem får buda", "value": bidder},
        ] if f["value"]],
    }


@app.get("/api/items/{item_id}/photos.zip")
def photos_zip(item_id: int):
    """The framed photos in listing order (01-main.jpg first), for uploading on tradera.com."""
    import zipfile
    _, paths, _, _ = _listing(item_id, upload_video=False)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for i, p in enumerate(paths, 1):
            z.write(p, f"{i:02d}{'-huvudbild' if i == 1 else ''}.jpg")
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="auktion-{item_id:04d}-bilder.zip"'})


@app.post("/api/items/{item_id}/manual-listing/link")
def manual_listing_link(item_id: int, body: dict):
    """The listing made on tradera.com: its link (or item number). The item is then followed like any published one."""
    import re as _re
    item = get_item(item_id)
    text = str(body.get("url") or "").strip()
    m = _re.search(r"/item/(?:\d+/)?(\d{6,})", text) or _re.fullmatch(r"(\d{6,})", text)
    if not m:
        raise HTTPException(422, "Paste the listing's address from tradera.com, e.g. https://www.tradera.com/item/230901/762159181/…")
    tid = int(m.group(1))
    end, _ = schedule.resolve(item, config.settings())
    db.update_item(item_id, status="published", published_at=db.now(), tradera_item_id=tid, listing_end_at=end,
                   message=f"Listed by hand on tradera.com{' for ' + config.settings().get('charity_name') if config.settings().get('charity_name') else ''}.")
    videohost.kick()           # the video page gets the Tradera link
    bids.kick()                # starts following the bidding
    return item_json(get_item(item_id))


@app.post("/api/items/{item_id}/duplicate")
async def duplicate(item_id: int, body: dict = Body(default={})):
    """A copy to review and send again, e.g. after a listing was removed from Tradera because of an error.
    {"withdraw_original": true} also marks the original as removed from Tradera."""
    item = get_item(item_id)
    if item["status"] in ("capturing", "processing", "publishing"):
        raise HTTPException(409, f"Item is {item['status']}; wait until it is done")
    if body.get("withdraw_original"):
        _withdraw(item)
    new_id = await asyncio.to_thread(ingest.duplicate_item, item_id)
    return item_json(get_item(new_id))


def _withdraw(item: dict):
    """The listing was removed from Tradera: stop following its bids and take its video page down."""
    if item["status"] not in ("published", "sent"):
        return
    videohost.forget(item["id"])
    db.update_item(item["id"], status="withdrawn", video_host="",
                   message="Removed from Tradera. Kept here as a record.")


@app.post("/api/items/{item_id}/withdraw")
def withdraw(item_id: int):
    item = get_item(item_id)
    if item["status"] not in ("published", "sent"):
        raise HTTPException(409, "Only items on Tradera can be marked as removed")
    _withdraw(item)
    return item_json(get_item(item_id))


@app.delete("/api/items/{item_id}")
def delete_item(item_id: int):
    item = get_item(item_id)
    if item["status"] in ("publishing", "published"):
        raise HTTPException(409, "Published items are kept as a record")
    videohost.forget(item_id)
    db.run("DELETE FROM files WHERE item_id = ?", item_id)
    db.run("DELETE FROM items WHERE id = ?", item_id)
    return {"ok": True}


@app.get("/api/items/{item_id}/photos/{seq}/preview")
def photo_preview(item_id: int, seq: int):
    f = get_photo(item_id, seq)
    out = config.ITEMS / str(item_id) / "preview" / f"p{f['id']}.jpg"     # by file, so reordering can't mix them up
    if not out.exists():
        src = ingest.source(f)
        if not src:
            raise HTTPException(404, "The photo's files are gone")
        imaging.preview(src, out)
    return FileResponse(out, headers={"Cache-Control": "private, max-age=3600"})


@app.post("/api/items/{item_id}/photos")
async def upload_photos(item_id: int, files: list[UploadFile] = File(...)):
    """Adds photos from the computer or phone to an item (JPEG, PNG, HEIC)."""
    editable(get_item(item_id))
    uploads = []
    for f in files:
        data = await f.read()
        if len(data) > 40 * 1024 * 1024:
            raise HTTPException(413, f"{f.filename} is over 40 MB")
        uploads.append((f.filename or "upload.jpg", data))
    try:
        await asyncio.to_thread(ingest.add_uploads, item_id, uploads)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    videohost.kick()
    return item_json(get_item(item_id))


@app.put("/api/items/{item_id}/photos/order")
def reorder_photos(item_id: int, body: dict = Body(...)):
    """{"order": [3, 1, 2, 4]} puts photo 3 first (the main photo on Tradera); {"order": null} restores shooting order."""
    editable(get_item(item_id))
    try:
        ingest.reorder_photos(item_id, body.get("order"))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    videohost.kick()          # the first photo is also the video's poster
    return item_json(get_item(item_id))


@app.put("/api/items/{item_id}/photos/{seq}/crop")
def set_crop(item_id: int, seq: int, body: dict = Body(...)):
    editable(get_item(item_id))
    f = get_photo(item_id, seq)
    _need_original(f)
    try:
        crop = {k: float(body[k]) for k in ("x", "y", "w", "h")}
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "Crop needs x, y, w and h as fractions of the photo")
    if not (0 <= crop["x"] < 1 and 0 <= crop["y"] < 1 and 0 < crop["w"] <= 1.0001 and 0 < crop["h"] <= 1.0001):
        raise HTTPException(422, "Crop is outside the photo")
    db.run("UPDATE files SET crop = ? WHERE id = ?", json.dumps(crop), f["id"])
    ingest.frame_one(get_photo(item_id, seq))
    return item_json(get_item(item_id))


@app.delete("/api/items/{item_id}/photos/{seq}/crop")
def reset_crop(item_id: int, seq: int):
    editable(get_item(item_id))
    f = get_photo(item_id, seq)
    _need_original(f)
    db.run("UPDATE files SET crop = '' WHERE id = ?", f["id"])
    ingest.frame_one(get_photo(item_id, seq))
    return item_json(get_item(item_id))


@app.put("/api/items/{item_id}/photos/{seq}/adjust")
def set_adjust(item_id: int, seq: int, body: dict = Body(...)):
    """Brightness/contrast for one photo, or for all photos of the item with "all": true."""
    item = get_item(item_id)
    editable(item)
    adj = layout.clean_adjust(body)
    value = "" if not any(adj.values()) else json.dumps(adj)
    targets = db.query("SELECT * FROM files WHERE item_id = ? AND kind = 'photo'", item_id) if body.get("all") \
        else [get_photo(item_id, seq)]
    if not body.get("all"):
        _need_original(targets[0])
    targets = [f for f in targets if ingest.has_original(f)]
    if not targets:
        _need_original({})
    cfg = imaging.frame_config()
    for f in targets:
        db.run("UPDATE files SET adjust = ? WHERE id = ?", value, f["id"])
        ingest.frame_one({**f, "adjust": value}, cfg)
    return item_json(get_item(item_id))


@app.post("/api/items/{item_id}/photos/{seq}/adjust-preview")
def adjust_preview(item_id: int, seq: int, body: dict = Body(...)):
    """The framed photo with trial brightness/contrast, for the Adjust dialog. Nothing is saved."""
    import io
    f = get_photo(item_id, seq)
    cfg = imaging.frame_config()
    cfg = {**cfg, "canvas": {**cfg["canvas"], "long_side": 1000}}
    _need_original(f)
    photo, _ = imaging.cropped(config.ITEMS / f["raw"], cfg, json.loads(f["crop"]) if f["crop"] else None)
    buf = io.BytesIO()
    imaging.frame_image(photo, cfg, f"#{item_id:04d}", layout.clean_adjust(body)).save(buf, "JPEG", quality=85)
    return Response(buf.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


def _listing(item_id: int, upload_video: bool):
    """What would go to Tradera for this item: (item, image paths, settings, video link)."""
    item = get_item(item_id)
    photos = db.query("SELECT framed FROM files WHERE item_id = ? AND kind = 'photo' ORDER BY seq", item_id)
    paths = [config.ITEMS / p["framed"] for p in photos if p["framed"]][:ingest.MAX_PHOTOS]   # Tradera's limit
    if videohost.configured():
        # dry runs and checks don't upload; they use the link if the background upload has already happened
        video_url = videohost.link_for_publish(item_id) if upload_video else (videohost.view(item_id) or {}).get("url")
    else:
        video_url = videos.link_for_item(item_id)
    return item, paths, config.settings(), video_url


def _went_live(item_id: int, request_id: int, tradera_item_id):
    db.update_item(item_id, status="published", message="", published_at=db.now(),
                   tradera_request_id=request_id, tradera_item_id=tradera_item_id)
    bids.kick()               # starts following the bidding
    videohost.kick()          # tells the video page which Tradera item it belongs to


def _publish(item_id: int):
    """Send: creates the listing on Tradera uncommitted, and commits it too when auto-publish is on."""
    try:
        item, paths, settings, video_url = _listing(item_id, upload_video=not config.dry_run())
        if config.dry_run():
            end, how = schedule.resolve(item, settings)
            payload = tradera.build_payload(item, settings, video_url, end)
            note = f" It would end {schedule.human(end)} ({how})." if end else ""
            if payload.get("campaignCode"):
                if config.tradera_ready():
                    check = tradera.validate_campaign(payload["campaignCode"], payload["categoryId"])
                    note = f" Campaign code: {check['message']}."
                else:
                    note = " The campaign code was not checked (Tradera is not connected)."
            (config.ITEMS / str(item_id) / "tradera_payload.json").write_text(
                json.dumps({"payload": payload, "images": [p.name for p in paths]}, ensure_ascii=False, indent=2), "utf-8")
            db.update_item(item_id, status="review",
                           message="Dry run: nothing was sent to Tradera. The request is saved next to the photos." + note)
            return
        end_at = schedule.reserve(item_id, settings)
        sent = tradera.send(item, paths, settings, log=lambda m: log.info("item %s: %s", item_id, m), video_url=video_url,
                            end_at=end_at)
        if config.get("TRADERA_AUTO_COMMIT"):
            tradera.commit(sent["request_id"])
            _went_live(item_id, sent["request_id"], sent["item_id"])
            return
        db.update_item(item_id, status="sent", sent_at=db.now(), tradera_request_id=sent["request_id"],
                       tradera_pending_item_id=sent["item_id"], tradera_sent_sig=sent["signature"],
                       message="" if sent["confirmed"] else "Tradera has not confirmed the listing yet; Go live checks again.")
    except Exception as exc:
        log.exception("sending item %s failed", item_id)
        db.update_item(item_id, status="error", message=f"Sending to Tradera failed: {exc}")


def _go_live(item_id: int):
    item = get_item(item_id)
    try:
        tradera.commit(item["tradera_request_id"])
        _went_live(item_id, item["tradera_request_id"], item["tradera_pending_item_id"])
    except Exception as exc:
        log.exception("committing item %s failed", item_id)
        db.update_item(item_id, status="sent", message=f"Going live failed: {exc}")   # still sent: Go live can be tried again


@app.post("/api/items/{item_id}/publish")
def publish(item_id: int):
    """Send to Tradera (uncommitted unless auto-publish is on). Also 'Send again' after edits."""
    with db.lock():
        item = get_item(item_id)
        if item["status"] not in ("review", "error", "sent"):
            raise HTTPException(409, f"Item is {item['status']}")
        missing = [name for name, ok in (("title", item["title"]), ("description", item["description"]),
                                         ("category", item["category_id"])) if not ok]
        if config.tradera_ready() and not config.dry_run():
            missing += tradera.missing_attributes(item)          # e.g. Skick, when the category requires it
        if missing:
            raise HTTPException(422, "Missing: " + ", ".join(missing))
        db.update_item(item_id, status="publishing", publish_attempts=item["publish_attempts"] + 1, message="")
    threading.Thread(target=_publish, args=(item_id,), daemon=True).start()
    return {"ok": True}


def _changed_since_sent(item_id: int) -> bool:
    item, paths, settings, video_url = _listing(item_id, upload_video=False)
    end, _ = schedule.resolve(item, settings)
    return tradera.signature(tradera.build_payload(item, settings, video_url, end), paths) != item["tradera_sent_sig"]


@app.post("/api/items/{item_id}/go-live")
def go_live(item_id: int):
    """Commits a listing that was sent uncommitted."""
    with db.lock():
        item = get_item(item_id)
        if item["status"] != "sent" or not item["tradera_request_id"]:
            raise HTTPException(409, "Only items sent to Tradera and not live yet can go live")
        if _changed_since_sent(item_id):
            raise HTTPException(409, "The item has changed since it was sent. Send it again so Tradera gets the new version.")
        db.update_item(item_id, status="publishing", message="")
    threading.Thread(target=_go_live, args=(item_id,), daemon=True).start()
    return {"ok": True}


@app.get("/api/categories")
def categories(q: str = ""):
    try:
        return tradera.search_categories(q.split(), limit=25) if q.strip() else []
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)


# ---- loose shots ----------------------------------------------------------------
def _ids(body: dict) -> list:
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        raise HTTPException(422, "Nothing selected")
    return ids


# ---- camera originals (as the camera sent them over FTP) --------------------------------------
@app.get("/api/originals")
def list_originals(kind: str = "photo"):
    kinds = ("photo", "video") if kind == "all" else (kind,)
    rows = db.query(f"SELECT f.*, i.title AS item_title, i.status AS item_status FROM files f LEFT JOIN items i ON i.id = f.item_id"
                    f" WHERE f.raw != '' AND f.kind IN ({', '.join('?' for _ in kinds)})"
                    f" ORDER BY f.item_id = 0, f.item_id DESC, f.kind, f.seq, COALESCE(f.shot_at, f.received_at)", *kinds)
    out = []
    for f in rows:
        path = config.ITEMS / f["raw"]
        try:
            size = path.stat().st_size
        except OSError:
            continue
        out.append({"id": f["id"], "kind": f["kind"], "item_id": f["item_id"], "item_title": f["item_title"] or "",
                    "item_status": f["item_status"] or "", "seq": f["seq"], "name": _original_name(f), "size": size,
                    "shot_at": f["shot_at"], "received_at": f["received_at"],
                    "thumb": f"/api/files/{f['id']}/thumb" if f["kind"] == "photo" else None,
                    "url": f"/api/originals/{f['id']}"})
    return out


def _original_name(f: dict) -> str:
    """The camera's own file name (DSC01234.JPG), or one made from the stored file."""
    name = Path(f["name"] or "").name
    return name or Path(f["raw"]).name


@app.get("/api/originals/{file_id}")
def download_original(file_id: int):
    f = db.one("SELECT * FROM files WHERE id = ? AND raw != ''", file_id)
    if not f or not (config.ITEMS / f["raw"]).is_file():
        raise HTTPException(404, "That camera original is gone")
    return FileResponse(config.ITEMS / f["raw"], filename=_original_name(f))


@app.post("/api/originals/zip")
def download_originals(ids: str = Form(...)):
    """The chosen originals, byte for byte, in one zip (stored, not recompressed). Posted from a plain form so the
    browser saves it as it arrives instead of holding it all in memory."""
    import zipfile
    wanted = [int(x) for x in ids.replace(",", " ").split() if x.strip().isdigit()]
    if not wanted:
        raise HTTPException(422, "Pick at least one file")
    rows = db.query(f"SELECT * FROM files WHERE raw != '' AND id IN ({', '.join('?' for _ in wanted)})", *wanted)
    entries, used = [], set()
    for f in sorted(rows, key=lambda r: (r["item_id"], r["kind"], r["seq"], r["id"])):
        path = config.ITEMS / f["raw"]
        if not path.is_file():
            continue
        folder = f"{f['item_id']:04d}" if f["item_id"] else "loose"
        name = f"{folder}/{_original_name(f)}"
        if name in used:                                   # two files with the same camera name
            stem, dot, ext = name.rpartition(".")
            name = f"{stem}-{f['id']}{dot}{ext}" if dot else f"{name}-{f['id']}"
        used.add(name)
        entries.append((path, name))
    if not entries:
        raise HTTPException(404, "Those camera originals are gone")

    class _Pipe(io.RawIOBase):                            # zipfile writes into this; the response reads from it
        def __init__(self):
            self.chunks = []
        def writable(self):
            return True
        def write(self, b):
            self.chunks.append(bytes(b))
            return len(b)

    def stream():
        pipe = _Pipe()
        with zipfile.ZipFile(pipe, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
            for path, name in entries:
                with open(path, "rb") as src, z.open(name, "w", force_zip64=True) as dst:
                    while chunk := src.read(1 << 20):
                        dst.write(chunk)
                        if pipe.chunks:
                            yield b"".join(pipe.chunks)
                            pipe.chunks.clear()
                if pipe.chunks:
                    yield b"".join(pipe.chunks)
                    pipe.chunks.clear()
        if pipe.chunks:
            yield b"".join(pipe.chunks)

    stamp = time.strftime("%Y%m%d-%H%M")
    return StreamingResponse(stream(), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="originaler-{stamp}.zip"'})


@app.get("/api/loose")
def list_loose():
    rows = db.query("SELECT * FROM files WHERE item_id = 0 ORDER BY COALESCE(shot_at, received_at) DESC, id DESC LIMIT 1000")
    return [{"id": f["id"], "kind": f["kind"], "name": f["name"], "shot_at": f["shot_at"], "received_at": f["received_at"],
             "url": f"/media/{f['raw']}", "thumb": f"/api/files/{f['id']}/thumb" if f["kind"] == "photo" else None}
            for f in rows]


@app.post("/api/loose/make-item")
def loose_make_item(body: dict = Body(...)):
    try:
        return {"id": ingest.make_item(_ids(body))}
    except ValueError as exc:
        raise HTTPException(422, str(exc))


@app.post("/api/loose/attach")
def loose_attach(body: dict = Body(...)):
    try:
        ingest.attach(_ids(body), int(body.get("item_id") or 0))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"ok": True}


@app.post("/api/loose/delete")
def loose_delete(body: dict = Body(...)):
    try:
        return {"deleted": ingest.delete_loose(_ids(body))}
    except ValueError as exc:
        raise HTTPException(422, str(exc))


@app.post("/api/items/{item_id}/photos/remove")
def remove_photos(item_id: int, body: dict = Body(...)):
    """{"ids": [file ids], "delete": false} moves them to Loose shots; "delete": true deletes them for good."""
    editable(get_item(item_id))
    try:
        ingest.remove_photos(item_id, body.get("ids") or [], bool(body.get("delete")))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return item_json(get_item(item_id))


@app.post("/api/items/{item_id}/files/{kind}/{seq}/detach")
def detach_file(item_id: int, kind: str, seq: int):
    editable(get_item(item_id))
    if kind not in ("photo", "video"):
        raise HTTPException(404)
    try:
        ingest.detach(item_id, kind, seq)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    return {"ok": True}


@app.get("/api/files/{file_id}/thumb")
def file_thumb(file_id: int):
    f = db.one("SELECT * FROM files WHERE id = ? AND kind = 'photo'", file_id)
    if not f:
        raise HTTPException(404)
    out = config.DATA / "thumbs" / f"{file_id}.jpg"
    if not out.exists():
        src = ingest.source(f)
        if not src:
            raise HTTPException(404, "The photo's files are gone")
        imaging.preview(src, out, size=480)
    return FileResponse(out, headers={"Cache-Control": "private, max-age=86400"})


# ---- settings ------------------------------------------------------------------
def _hint(value: str) -> str:
    return "…" + value[-4:] if len(value) > 8 else "set"


@app.get("/api/settings")
def read_settings():
    values, secrets = {}, {}
    for name, (kind, _default) in config.EDITABLE.items():
        value = config.get(name)
        if kind == "secret":
            secrets[name] = {"set": bool(value), "hint": _hint(value) if value else "", "source": config.source(name)}
        else:
            values[name] = value
    return {"values": values, "secrets": secrets, "listing": config.settings()}


@app.put("/api/settings")
def write_settings(body: dict = Body(...)):
    changes = {}
    for name, value in (body.get("values") or {}).items():
        if name not in config.EDITABLE or config.EDITABLE[name][0] == "secret":
            raise HTTPException(422, f"Unknown setting {name}")
        changes[name] = value
    for name, value in (body.get("secrets") or {}).items():
        if config.EDITABLE.get(name, ("",))[0] != "secret":
            raise HTTPException(422, f"Unknown secret {name}")
        changes[name] = value if value else None          # empty / null = remove, fall back to the environment
    try:
        config.update_integrations(changes)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc))
    listing = body.get("listing") or {}
    if "shipping_options" in listing and not isinstance(listing["shipping_options"], list):
        raise HTTPException(422, "shipping_options must be a list")
    config.update_listing(listing)
    return read_settings()


@app.get("/api/auctions")
def auctions():
    """Published listings with their bidding state, for the Auctions page."""
    return {"auctions": bids.table(), "now": db.now(), "checks": bids.status()}


@app.post("/api/auctions/refresh")
def auctions_refresh():
    if not config.tradera_ready():
        raise HTTPException(409, "Connect Tradera first")
    n = bids.refresh_all()
    return {"checked": n, "auctions": bids.table(), "now": db.now(), "checks": bids.status()}


@app.get("/api/tradera/shipping-options")
def shipping_options(country: str = "SE"):
    if not config.tradera_ready():
        raise HTTPException(409, "Connect Tradera first")
    try:
        return tradera.shipping_products(country.upper()[:2])
    except Exception as exc:
        raise HTTPException(502, f"Tradera's shipping list could not be fetched: {exc}")


@app.get("/api/categories/{category_id}/attributes")
def category_attributes(category_id: int):
    """The category's attributes (Skick and others), for the item page."""
    if not config.get("TRADERA_APP_ID"):
        return []
    try:
        return tradera.attribute_definitions(category_id)
    except Exception as exc:
        raise HTTPException(502, f"Tradera's attributes for the category could not be fetched: {exc}")


@app.get("/api/tradera/charities")
def charities():
    """Tradera's charities, for the Settings page."""
    if not config.get("TRADERA_APP_ID"):
        return []
    try:
        return tradera.charity_list()
    except Exception as exc:
        raise HTTPException(502, f"Tradera's charity list could not be fetched: {exc}")


@app.get("/api/tradera/pickup")
def pickup_support():
    """Whether Tradera's lists have a 'buyer collects' option. Either way the note tells buyers where to collect."""
    return {"provider_id": tradera.pickup_provider_id() if config.tradera_ready() else None}


@app.get("/api/tradera/bidder-types")
def bidder_types():
    try:
        return tradera.bidder_types() if config.get("TRADERA_APP_ID") else []
    except Exception:
        return []
    

@app.post("/api/admin/purge-originals")
def purge_originals(body: dict = Body(default={})):
    """Deletes the camera originals. Without {"apply": true} it only counts what would go."""
    return ingest.purge_originals(apply=body.get("apply") is True)


@app.get("/api/settings/end-preview")
def end_preview():
    """When the next item sent would end, with the current settings."""
    end, how = schedule.resolve({"id": 0, "end_at": "", "listing_end_at": None}, config.settings())
    return {"at": schedule.to_local(end) if end else None, "text": schedule.human(end) if end else "", "how": how,
            "problem": schedule.problem(end)}


@app.post("/api/settings/campaign-check")
def campaign_check(body: dict):
    code = str(body.get("code") or config.settings().get("campaign_code") or "").strip()
    if not code:
        raise HTTPException(422, "No campaign code")
    if not config.tradera_ready():
        return {"ok": False, "message": "Connect Tradera first"}
    try:
        return tradera.validate_campaign(code, int(body.get("category_id") or 0))
    except Exception as exc:
        return {"ok": False, "message": str(exc)}


@app.post("/api/settings/campaign-trial")
def campaign_trial(body: dict):
    """Adds a code to a hidden, never-committed test listing via POST /v4/listings/items/{requestId}/campaign-code."""
    if not config.tradera_ready():
        raise HTTPException(409, "Connect Tradera first")
    code = str(body.get("code") or "").strip()
    category = body.get("category_id") or tradera.default_check_category()
    if not code or not category:
        raise HTTPException(422, "A code and a category are needed")
    try:
        return tradera.trial_campaign(code, int(category))
    except Exception as exc:
        return {"ok": False, "message": f"The test listing could not be created: {exc}"}


@app.post("/api/settings/campaign-codes")
def campaign_codes(body: dict):
    """Tries likely campaign codes (and any typed) against a category; Tradera can't list them."""
    if not config.tradera_ready():
        raise HTTPException(409, "Connect Tradera first")
    category = body.get("category_id") or tradera.default_check_category()
    if not category:
        raise HTTPException(422, "Pick a category to check against")
    codes = [str(c) for c in body.get("codes", []) if isinstance(c, (str, int))]
    if body.get("only"):
        return tradera.find_campaigns(int(category), codes, only=True)
    return tradera.find_campaigns(int(category), codes + [config.settings().get("campaign_code") or ""])


@app.post("/api/settings/test/{what}")
def test_settings(what: str):
    if what == "claude":
        return describe.check()
    if what == "tradera":
        return tradera.check()
    if what == "video":
        return videohost.test()
    raise HTTPException(404)


# ---- photo layout -------------------------------------------------------------------
TEST_SHAPES = {"landscape": 3 / 2, "portrait": 2 / 3, "square": 1.0}


@app.get("/api/layout")
def get_layout():
    return {"layout": layout.load(), "assets": layout.list_assets()}


@app.put("/api/layout")
def put_layout(body: dict = Body(...)):
    try:
        return {"layout": layout.save(body.get("layout") or {}), "assets": layout.list_assets()}
    except ValueError as exc:
        raise HTTPException(422, str(exc))


@app.post("/api/layout/preview")
def layout_preview(body: dict = Body(...)):
    try:
        cfg = layout.validate(body.get("layout") or {})
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    source = None
    if body.get("file_id"):
        f = db.one("SELECT raw FROM files WHERE id = ? AND kind = 'photo'", int(body["file_id"]))
        source = config.ITEMS / f["raw"] if f and f["raw"] else None
    data = imaging.layout_preview(cfg, source, TEST_SHAPES.get(body.get("test") or ""), int(body.get("size") or 900))
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/layout/samples")
def layout_samples():
    rows = db.query("SELECT id, item_id, seq, name FROM files WHERE kind = 'photo' AND raw != '' ORDER BY id DESC LIMIT 24")
    return [{"id": r["id"], "label": (f"#{r['item_id']:04d} photo {r['seq']}" if r["item_id"] else f"Loose: {r['name']}"),
             "thumb": f"/api/files/{r['id']}/thumb"} for r in rows]


@app.get("/api/layout/assets/{name}")
def get_asset(name: str):
    try:
        path = layout.asset_path(name)
    except ValueError:
        raise HTTPException(404)
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path)


@app.put("/api/layout/assets/{name}")
async def put_asset(name: str, request: Request):
    try:
        saved = layout.add_asset(name, await request.body())
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"name": saved, "assets": layout.list_assets()}


@app.delete("/api/layout/assets/{name}")
def delete_asset(name: str):
    try:
        layout.delete_asset(name)
    except ValueError:
        raise HTTPException(404)
    return {"assets": layout.list_assets()}


@app.post("/api/layout/apply")
def apply_layout():
    """Re-frames the photos of every item that hasn't been published."""
    items = db.query("SELECT id FROM items WHERE status IN ('review', 'error')")
    for item in items:
        ingest.reprocess(item["id"], photos=True, text=False)
    return {"items": len(items)}


# ---- Tradera token login -----------------------------------------------------------
# Tradera app settings: Accept return URL = https://<site>/tradera/accept,
#                       Reject return URL = https://<site>/tradera/reject.
# Works whether or not "Display token on return URL" is enabled.
LOGIN_STATE = config.DATA / "tradera_login.json"


@app.get("/api/tradera/connect", include_in_schema=False)
def tradera_connect():
    missing = [n for n in ("TRADERA_APP_ID", "TRADERA_APP_KEY", "TRADERA_PUBLIC_KEY") if not config.get(n)]
    if missing:
        return RedirectResponse("/settings?tradera=missing", status_code=303)
    skey = uuid.uuid4().hex + uuid.uuid4().hex          # 64 characters; Tradera wants 32-255
    LOGIN_STATE.write_text(json.dumps({"skey": skey, "at": time.time()}), "utf-8")
    os.chmod(LOGIN_STATE, 0o600)
    return RedirectResponse(tradera.login_url(skey), status_code=303)


@app.get("/tradera/accept", include_in_schema=False)
def tradera_accept(request: Request):
    q = request.query_params
    try:
        if q.get("token"):                                # "Display token on return URL" is on
            token, user_id, expires = q["token"], q.get("userId", ""), q.get("exp", "")
        else:                                             # fetch it with the secret key from the login
            state = json.loads(LOGIN_STATE.read_text("utf-8")) if LOGIN_STATE.exists() else {}
            if not state or time.time() - state["at"] > 3600:
                return RedirectResponse("/settings?tradera=expired", status_code=303)
            user_id = q.get("userId") or config.get("TRADERA_USER_ID")
            if not user_id:
                return RedirectResponse("/settings?tradera=nouser", status_code=303)
            got = tradera.fetch_token(int(user_id), state["skey"])
            token, expires = got["authToken"], str(got.get("hardExpirationTime") or "")
        config.update_integrations({"TRADERA_USER_TOKEN": token, "TRADERA_USER_ID": str(user_id) or None,
                                    "TRADERA_TOKEN_EXPIRES": expires or None})
        LOGIN_STATE.unlink(missing_ok=True)
        return RedirectResponse("/settings?tradera=connected", status_code=303)
    except Exception as exc:
        log.exception("Tradera token login failed")
        return RedirectResponse("/settings?tradera=failed&reason=" + quote(str(exc)[:200]), status_code=303)


@app.get("/tradera/reject", include_in_schema=False)
def tradera_reject():
    LOGIN_STATE.unlink(missing_ok=True)
    return RedirectResponse("/settings?tradera=rejected", status_code=303)


class _HideTokens(logging.Filter):
    """Keeps the token Tradera may put in the return URL out of the access log."""
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) >= 3 and str(record.args[2]).startswith("/tradera/accept"):
            record.args = record.args[:2] + ("/tradera/accept",) + record.args[3:]
        # the station checks in every second and the site polls its state: too noisy to log when they succeed
        if isinstance(record.args, tuple) and len(record.args) >= 5 and str(record.args[2]) in ("/api/station/poll", "/api/station") \
                and record.args[4] == 200:
            return False
        return True


logging.getLogger("uvicorn.access").addFilter(_HideTokens())


# ---- the capture station (ESP32) ------------------------------------------------------
@app.post("/api/station/poll")
def station_poll(request: Request, body: dict = Body(default={})):
    """The ESP32 checks in here about once a second (with X-Station-Key)."""
    if not (config.STATION_KEY and hmac.compare_digest(request.headers.get("x-station-key", ""), config.STATION_KEY)):
        raise HTTPException(403, "Station key required")
    keep = ("busy", "camera", "table", "camera_note", "table_note", "table_battery", "table_pan_deg", "last", "last_item",
            "wifi_rssi", "version")
    status = {k: body.get(k) for k in keep if k in body}
    return {"command": station.checked_in(status, request.client.host if request.client else "")}


@app.post("/api/session/start")
def session_start():
    return {"item_id": ingest.open_session(), **_session_view()}


@app.post("/api/session/stop")
def session_stop():
    item_id = ingest.stop_session()
    if not item_id:
        raise HTTPException(409, "No item is open")
    return {"item_id": item_id, **_session_view()}


def _session_view() -> dict:
    cur = ingest.current_session()
    if not cur:
        return {"session": None}
    counts = {k: db.one("SELECT COUNT(*) AS n FROM files WHERE item_id = ? AND kind = ?", cur["id"], k)["n"] for k in ("photo", "video")}
    return {"session": {"item_id": cur["id"], "started": cur["created_at"], "seconds": db.now() - cur["created_at"],
                        "photos": counts["photo"], "videos": counts["video"]}}


@app.get("/api/station")
def station_view():
    return {**station.view(), **_session_view()}


@app.post("/api/station/command")
def station_command(body: dict = Body(...)):
    try:
        station.request(str(body.get("command", "")))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {**station.view(), **_session_view()}


# ---- public video pages (no password) -------------------------------------------------
@app.get("/v/{token}", include_in_schema=False)
def video_page(token: str):
    status, body = videos.page(token)
    return Response(body, status_code=status, media_type="text/html", headers={"X-Robots-Tag": "noindex, nofollow"})


@app.get("/v/{token}/{what}", include_in_schema=False)
def video_media(token: str, what: str):
    path = videos.media(token, what)
    if not path or not path.exists():
        raise HTTPException(404)
    return FileResponse(path, headers={"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "public, max-age=3600"})


@app.post("/api/items/{item_id}/videos/{seq}/web-copy")
def retry_web_copy(item_id: int, seq: int):
    f = db.one("SELECT id FROM files WHERE item_id = ? AND kind = 'video' AND seq = ?", item_id, seq)
    if not f:
        raise HTTPException(404)
    db.run("UPDATE files SET web_status = '' WHERE id = ?", f["id"])
    videos.queue_web_copy(f["id"])
    return {"ok": True}


# ---- files and the web app -------------------------------------------------------
app.mount("/media", StaticFiles(directory=config.ITEMS), name="media")
if (WEB / "assets").exists():
    app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    if path.startswith(("api/", "media/", "tradera/", "v/")):
        raise HTTPException(404)
    target = WEB / path
    if path and target.is_file() and WEB in target.resolve().parents:
        return FileResponse(target)
    index = WEB / "index.html"
    if not index.exists():
        return Response("The web app is not built. Run npm run build in server/web.", status_code=503)
    return FileResponse(index, headers={"Cache-Control": "no-cache"})
