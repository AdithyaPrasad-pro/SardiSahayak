"""HTTP API (one Lambda behind API Gateway). Routes:

PUBLIC (anyone, like a stranger calling):
  POST /chat       {message, session_id, caller_phone?, lat?, lon?}
  POST /voice      {audio_b64 (16 kHz PCM), session_id, caller_phone?, lang?}
  GET  /greet      ?caller_phone   spoken greeting at the start of a call
  GET  /grid       ?lat&lon            fog + smog grid for the map
  GET  /nearby     ?lat&lon&kind       hospitals / pharmacies / shelters ...
  POST /route      {origin, destination, depart_iso?}  fog-safe route planner
  GET  /ack        ?id&t&who           "I'm on it" link from alert emails (+ emergency card)
  GET  /card       ?id&t&who           "Read this to 112" emergency card (24 h)

LOGGED IN (Cognito token, for the family):
  GET    /family            list loved ones
  PUT    /family            add / update a loved one
  DELETE /family?id=        remove a loved one
  GET    /alerts            recent alerts + whether someone responded
  POST   /alerts/ack        respond to an alert from the dashboard
"""
import base64
import html
import time
import uuid

import brain
import tools
from common import (respond, parse_body, client_ip, ai_enabled, rate_limited,
                    put_item, get_item, query_pk, delete_item, normalize_phone)


def _claims(event):
    return (((event.get("requestContext") or {}).get("authorizer") or {})
            .get("jwt", {}) or {}).get("claims", {})


def _qs(event):
    return event.get("queryStringParameters") or {}


def _api_base(event):
    """This API's public address, e.g. https://abc123.execute-api.us-east-1.amazonaws.com"""
    dom = (event.get("requestContext") or {}).get("domainName")
    return f"https://{dom}" if dom else ""


def _float(v):
    try:
        return float(v) if v not in (None, "") else None
    except Exception:
        return None


# ------------------------------------------------------------------ public
def chat(event):
    if not ai_enabled():
        return respond(503, {"error": "AI is switched off right now. For emergencies call 112."})
    b = parse_body(event)
    msg = (b.get("message") or "").strip()[:1000]
    if not msg:
        return respond(400, {"error": "message is required"})
    sid = (b.get("session_id") or str(uuid.uuid4()))[:64]
    if rate_limited(f"{client_ip(event)}"):
        return respond(429, {"error": "Too many messages. Please wait a minute."})
    out = brain.ask(msg, sid, lang=b.get("lang", "auto"), mode="chat",
                    caller_phone=normalize_phone(b.get("caller_phone")),
                    lat=_float(b.get("lat")), lon=_float(b.get("lon")), api_url=_api_base(event))
    out["session_id"] = sid
    return respond(200, out)


def voice(event):
    if not ai_enabled():
        return respond(503, {"error": "AI is switched off right now. For emergencies call 112."})
    import voice as v  # imported here so other routes start faster
    b = parse_body(event)
    sid = (b.get("session_id") or str(uuid.uuid4()))[:64]
    if rate_limited(f"{client_ip(event)}"):
        return respond(429, {"error": "Too many messages. Please wait a minute."})
    try:
        pcm = base64.b64decode(b.get("audio_b64") or "")
    except Exception:
        return respond(400, {"error": "bad audio"})
    if len(pcm) < 16000:  # less than 0.5 s
        return respond(400, {"error": "Audio too short. Hold the button and speak."})
    pcm = pcm[: 16000 * 2 * 25]  # max 25 seconds
    text, lang = v.transcribe(pcm, b.get("lang", "auto"))
    if not text:
        return respond(200, {"transcript": "", "lang": lang, "session_id": sid,
                             "reply": "", "error": "I couldn't hear anything. Please try again."})
    out = brain.ask(text, sid, lang=lang, mode="voice",
                    caller_phone=normalize_phone(b.get("caller_phone")),
                    lat=_float(b.get("lat")), lon=_float(b.get("lon")), api_url=_api_base(event))
    out.update({"transcript": text, "lang": lang, "session_id": sid,
                "audio_b64": v.speak(out["reply"], lang)})
    return respond(200, out)


def greet(event):
    """Opening line of the call, spoken by Polly. Greets registered callers by name."""
    import voice as v
    q = _qs(event)
    profile = brain.lookup_caller(normalize_phone(q.get("caller_phone")))
    if profile:
        text = (f"Namaste {profile.get('name')}! This is Sardi Sahayak, your winter helpline. "
                f"Your family will see a short summary of this call. How can I help you today? "
                f"You can speak in any language.")
    else:
        text = ("Namaste! Welcome to Sardi Sahayak, the free winter helpline. In an emergency, call 112 right away. "
                "How can I help you? You can speak in Hindi, English, or your own language.")
    # The first line is in English; after the caller speaks, replies follow the language they used.
    return respond(200, {"text": text, "registered": bool(profile),
                         "name": profile.get("name") if profile else None,
                         "audio_b64": v.speak(text, "en-IN")})


def grid(event):
    q = _qs(event)
    lat, lon = _float(q.get("lat")), _float(q.get("lon"))
    if lat is None or lon is None:
        return respond(400, {"error": "lat and lon required"})
    if rate_limited(f"grid:{client_ip(event)}", per_minute=20):
        return respond(429, {"error": "Too many requests"})
    lat, lon = round(lat, 1), round(lon, 1)  # round so nearby users share the cache
    return respond(200, tools.fog_smog_grid(lat, lon))


def nearby(event):
    q = _qs(event)
    lat, lon = _float(q.get("lat")), _float(q.get("lon"))
    if lat is None or lon is None:
        return respond(400, {"error": "lat and lon required"})
    if rate_limited(f"near:{client_ip(event)}", per_minute=30):
        return respond(429, {"error": "Too many requests"})
    kind = q.get("kind", "hospital")
    return respond(200, {"kind": kind, "results": tools.find_nearby(lat, lon, kind, limit=8, radius_km=15)})


def route(event):
    b = parse_body(event)
    if not b.get("origin") or not b.get("destination"):
        return respond(400, {"error": "origin and destination required"})
    if rate_limited(f"route:{client_ip(event)}", per_minute=6):
        return respond(429, {"error": "Too many requests"})
    return respond(200, tools.plan_safe_trip(b["origin"], b["destination"],
                                             b.get("depart_iso"), include_geometry=True))


def _mark_ack(alert_id, who):
    item = get_item("ALERT#" + alert_id, "STATE")
    if not item:
        return None
    if not item.get("acked"):
        item.update({"acked": True, "acked_by": who, "acked_at": int(time.time()),
                     "status": f"{who} is responding"})
        put_item(item)
    return item


CARD_HOURS = 24  # the card shows a home address, so links stop working after a day


def _alert_with_token(q):
    """Alert state if id + token match and it isn't too old, else None."""
    item = get_item("ALERT#" + (q.get("id") or "")[:60], "STATE")
    if not item:
        return None
    if item.get("token") and q.get("t") != item.get("token"):
        return None
    if time.time() - int(item.get("created", 0)) > CARD_HOURS * 3600:
        return None
    return item


def _card_page(item, profile, acked_now, q):
    e = lambda s: html.escape(str(s if s not in (None, "") else "—"))
    ist = time.gmtime(int(item.get("created", 0)) + 19800)
    when = time.strftime("%d %b %Y, %I:%M %p", ist) + " IST"
    maps = (f"https://www.google.com/maps?q={profile.get('lat')},{profile.get('lon')}"
            if profile.get("lat") else "")
    ack_url = f"/ack?id={html.escape(q.get('id', ''))}&t={html.escape(q.get('t', ''))}&who={html.escape(q.get('who', 'family'))}"
    if acked_now:
        top = (f"<div class='ok'>✅ Thank you. We've recorded that <b>{e(item.get('acked_by'))}</b> is responding. "
               f"Other contacts won't be alerted.</div>")
    elif item.get("acked"):
        top = f"<div class='ok'>✅ <b>{e(item.get('acked_by'))}</b> is already responding.</div>"
    else:
        top = f"<a class='btn ack' href='{ack_url}'>I'm on it · मैं जा रहा/रही हूँ</a>"
    said = item.get("transcript") or item.get("reason")
    rows = [("Name", "नाम", e(profile.get("name") or item.get("name"))),
            ("Age", "उम्र", e(profile.get("age"))),
            ("Address", "पता", e(profile.get("address"))),
            ("Landmark", "पास में", e(profile.get("landmark"))),
            ("Health conditions", "बीमारियाँ", e(profile.get("conditions"))),
            ("What they said", "उन्होंने कहा", f"&ldquo;{e(said)}&rdquo;"),
            ("Time", "समय", e(when)),
            ("Their phone", "उनका फ़ोन", e(profile.get("phone")))]
    body = "".join(f"<div class='r'><div class='l'>{a} · {b}</div><div class='v'>{v}</div></div>" for a, b, v in rows)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Emergency card - Sardi Sahayak</title>
<style>
body{{margin:0;background:#fff;color:#111;font-family:"Segoe UI","Noto Sans","Noto Sans Devanagari",sans-serif;font-size:20px;line-height:1.45}}
.w{{max-width:640px;margin:0 auto;padding:16px}}
h1{{background:#c62828;color:#fff;margin:0 0 12px;padding:14px 16px;border-radius:14px;font-size:24px}}
h1 small{{display:block;font-size:17px;font-weight:500;opacity:.95}}
.btn{{display:block;text-align:center;text-decoration:none;font-weight:800;border-radius:14px;padding:16px;margin:10px 0;font-size:22px}}
.call{{background:#c62828;color:#fff}} .ack{{background:#0b4f8a;color:#fff}} .alt{{background:#f0ece4;color:#111}}
.ok{{background:#e6f4ec;border:2px solid #1e7a46;border-radius:14px;padding:12px 14px;margin:10px 0}}
.r{{border-bottom:2px solid #eee;padding:10px 2px}} .l{{font-size:15px;color:#555;font-weight:700;text-transform:uppercase;letter-spacing:.02em}}
.v{{font-size:24px;font-weight:700}} .n{{font-size:15px;color:#555;margin-top:14px}}
</style></head><body><div class="w">
<h1>🚨 Read this to 112 <small>112 को यह पढ़कर सुनाएँ · Sardi Sahayak emergency card</small></h1>
<a class="btn call" href="tel:112">📞 Call 112 now</a>
{top}
{body}
{f"<a class='btn alt' href='{maps}' target='_blank' rel='noopener'>📍 Open location in Maps</a>" if maps else ""}
{f"<a class='btn alt' href='tel:{e(profile.get('phone'))}'>📞 Call {e(profile.get('name'))}</a>" if profile.get('phone') else ""}
<p class="n">Status: {e(item.get("status"))}. This card stops working {CARD_HOURS} hours after the alert, to protect their address.</p>
</div></body></html>"""


def card_link(event, mark=False):
    q = _qs(event)
    item = _alert_with_token(q)
    if not item:
        page = ("<html><head><meta name='viewport' content='width=device-width,initial-scale=1'></head>"
                "<body style='font-family:sans-serif;padding:24px;font-size:20px'><h2>Sardi Sahayak</h2>"
                "<p>This alert link was not found or has expired. If someone is in danger, call <b>112</b> now.</p></body></html>")
        return respond(404, page, content_type="text/html")
    acked_now = False
    if mark and not item.get("acked"):
        item = _mark_ack(q["id"], (q.get("who") or "family")[:40]) or item
        acked_now = True
    profile = get_item("USER#" + item["owner"], "LOVED#" + item["loved_id"]) or {}
    return respond(200, _card_page(item, profile, acked_now, q), content_type="text/html")


# ------------------------------------------------------------------ daily check-in
# On cold mornings, the helpline "rings" a registered elder at the time the family chose:
# "सब ठीक है?" If nobody answers within 2 minutes, the same Step Functions alert chain starts.
# (Here the ring arrives on the simulated phone; on a real line it's an Amazon Connect outbound call.)
CHECK_WAIT_S = 120
COLD_C = 10  # check in when it's 10 °C or colder


def _ist():
    return time.gmtime(time.time() + 19800)


def _checkin_due(cfg, ist):
    try:
        hh, mm = (cfg.get("checkin_time") or "07:30").split(":")[:2]
        due = int(hh) * 60 + int(mm)
    except Exception:
        return False
    return 0 <= (ist.tm_hour * 60 + ist.tm_min) - due < 5


def open_check(profile, reason="daily check-in"):
    now, check_id = int(time.time()), uuid.uuid4().hex[:10]
    ref_sk = f"CHECK#{now}-{check_id}"
    item = {"pk": "CHECK#" + profile["phone"], "sk": "OPEN", "check_id": check_id, "ref_sk": ref_sk,
            "owner": profile["owner"], "loved_id": profile["loved_id"], "name": profile.get("name"),
            "created": now, "expires": now + CHECK_WAIT_S, "status": "ringing", "reason": reason,
            "ttl": now + 86400}
    put_item(item)
    put_item({"pk": "USER#" + profile["owner"], "sk": ref_sk, "check_id": check_id, "name": profile.get("name"),
              "created": now, "status": "ringing", "reason": reason, "ttl": now + 7 * 86400})
    return item


def _finish_check(item, status, profile=None, api_url=""):
    item["status"] = status
    put_item(item)
    ref = get_item("USER#" + item["owner"], item["ref_sk"])
    if ref:
        ref["status"] = status
        put_item(ref)
    if status == "no answer" and profile:
        alert = brain.start_escalation(profile, "no answer to daily check-in",
                                       "Did not answer the morning check-in call (सब ठीक है?)", api_url)
        if ref:
            ref["alert_id"] = alert.get("alert_id")
            put_item(ref)


def run_checkins():
    """Runs every minute (Amazon EventBridge): start due check-ins, escalate unanswered ones."""
    now, ist = int(time.time()), _ist()
    today, out = time.strftime("%Y-%m-%d", ist), {"started": [], "escalated": []}
    for cfg in query_pk("CHECKINS"):
        profile = get_item("USER#" + cfg["owner"], "LOVED#" + cfg["loved_id"])
        if not profile:
            continue
        pending = get_item("CHECK#" + profile["phone"], "OPEN")
        if pending and pending.get("status") == "ringing" and now > int(pending.get("expires", 0)):
            _finish_check(pending, "no answer", profile, cfg.get("api_url", ""))
            out["escalated"].append(profile.get("name"))
        if cfg.get("last_date") == today or not _checkin_due(cfg, ist):
            continue
        cfg["last_date"] = today
        put_item(cfg)
        if cfg.get("cold_only", True) and profile.get("lat"):
            try:
                c = tools.winter_conditions(float(profile["lat"]), float(profile["lon"]))
                if (c.get("temperature_now_c") if c.get("temperature_now_c") is not None else 0) > COLD_C \
                        and c.get("cold_status") not in ("cold wave", "severe cold wave"):
                    continue  # a mild morning: no need to disturb them
            except Exception as e:
                print("checkin weather failed", e)
        open_check(profile)
        out["started"].append(profile.get("name"))
    return out


def checkin_pending(event):
    """The (simulated) phone asks: is the helpline ringing me?"""
    phone = normalize_phone(_qs(event).get("caller_phone"))
    item = get_item("CHECK#" + phone, "OPEN") if phone else None
    if not item or item.get("status") != "ringing" or time.time() > int(item.get("expires", 0)) + 30:
        return respond(200, {"pending": False})
    text = f"नमस्ते {item.get('name')} जी, सर्दी सहायक से सुबह की खैर-खबर। सब ठीक है? ठीक हैं तो 1 दबाएँ या 'हाँ' बोलें।"
    import voice as v
    return respond(200, {"pending": True, "check_id": item["check_id"], "text": text,
                         "seconds_left": max(0, int(item["expires"]) - int(time.time())),
                         "audio_b64": v.speak(text, "hi-IN")})


def checkin_answer(event):
    b = parse_body(event)
    phone = normalize_phone(b.get("caller_phone"))
    item = get_item("CHECK#" + phone, "OPEN") if phone else None
    if not item or item.get("check_id") != b.get("check_id") or item.get("status") != "ringing":
        return respond(404, {"error": "No check-in call is waiting."})
    if b.get("ok", True):
        _finish_check(item, "answered: all OK")
        return respond(200, {"status": "ok", "text": "बहुत अच्छा! अपना ध्यान रखिए। गरम कपड़े पहनें और बंद कमरे में अंगीठी न जलाएँ।"})
    profile = get_item("USER#" + item["owner"], "LOVED#" + item["loved_id"])
    _finish_check(item, "answered: needs help", None)
    alert = brain.start_escalation(profile, "needs help at daily check-in", "Said they are NOT okay at the morning check-in",
                                   _api_base(event))
    return respond(200, {"status": "help", "alert": alert,
                         "text": "मैंने आपके परिवार को खबर कर दी है। हालत गंभीर हो तो तुरंत 112 पर कॉल करें।"})


def checkin_test(event, sub):
    """Family dashboard button: ring them right now (for testing / the demo)."""
    profile = get_item("USER#" + sub, "LOVED#" + parse_body(event).get("loved_id", ""))
    if not profile:
        return respond(404, {"error": "Person not found."})
    item = open_check(profile, "test check-in")
    cfg = get_item("CHECKINS", profile["loved_id"])
    if not cfg:  # make sure the minute-by-minute job also watches this test call
        put_item({"pk": "CHECKINS", "sk": profile["loved_id"], "owner": sub, "loved_id": profile["loved_id"],
                  "checkin_time": "", "cold_only": True, "enabled": False, "api_url": _api_base(event)})
    return respond(200, {"started": True, "check_id": item["check_id"], "seconds": CHECK_WAIT_S})


# ------------------------------------------------------------------ family (logged in)
def family_list(event, sub):
    items = [i for i in query_pk("USER#" + sub) if i["sk"].startswith("LOVED#")]
    return respond(200, {"loved_ones": items})


def family_put(event, sub, email):
    b = parse_body(event)
    name = (b.get("name") or "").strip()[:60]
    phone = normalize_phone(b.get("phone"))
    if not name or len(phone) != 10:
        return respond(400, {"error": "Name and a 10-digit phone number are required."})
    contacts = []
    for c in (b.get("contacts") or [])[:3]:
        if c.get("email") or c.get("phone"):
            contacts.append({"name": (c.get("name") or "Contact")[:60],
                             "email": (c.get("email") or "").strip()[:120],
                             "phone": normalize_phone(c.get("phone")),
                             "role": c.get("role", "family")[:20]})
    if not contacts:
        return respond(400, {"error": "Add at least one emergency contact."})
    loved_id = b.get("loved_id") or uuid.uuid4().hex[:12]

    # The same phone can't belong to two different accounts
    link = get_item("PHONE#" + phone, "PROFILE")
    if link and link["owner"] != sub:
        return respond(409, {"error": "This phone number is already registered by someone else."})

    lat, lon = _float(b.get("lat")), _float(b.get("lon"))
    if (lat is None or lon is None) and b.get("address"):
        g = tools.geocode_place(b["address"])
        lat, lon = g.get("lat"), g.get("lon")

    old = get_item("USER#" + sub, "LOVED#" + loved_id)
    if old and old.get("phone") != phone:
        delete_item("PHONE#" + old["phone"], "PROFILE")

    item = {"pk": "USER#" + sub, "sk": "LOVED#" + loved_id, "owner": sub, "owner_email": email,
            "loved_id": loved_id, "name": name, "phone": phone,
            "age": b.get("age"), "conditions": (b.get("conditions") or "")[:200],
            "address": (b.get("address") or "")[:200], "landmark": (b.get("landmark") or "")[:120],
            "lat": lat, "lon": lon,
            "contacts": contacts, "updated": int(time.time())}
    item.update({"checkin_enabled": bool(b.get("checkin_enabled")),
                 "checkin_time": (b.get("checkin_time") or "07:30")[:5],
                 "checkin_cold_only": b.get("checkin_cold_only", True) is not False})
    put_item(item)
    put_item({"pk": "PHONE#" + phone, "sk": "PROFILE", "owner": sub, "loved_id": loved_id})
    if item["checkin_enabled"]:
        old_cfg = get_item("CHECKINS", loved_id) or {}
        put_item({"pk": "CHECKINS", "sk": loved_id, "owner": sub, "loved_id": loved_id,
                  "checkin_time": item["checkin_time"], "cold_only": item["checkin_cold_only"], "enabled": True,
                  "last_date": old_cfg.get("last_date"), "api_url": _api_base(event)})
    else:
        delete_item("CHECKINS", loved_id)
    return respond(200, {"saved": item})


def family_delete(event, sub):
    loved_id = _qs(event).get("id", "")
    old = get_item("USER#" + sub, "LOVED#" + loved_id)
    if old:
        delete_item("PHONE#" + old["phone"], "PROFILE")
        delete_item("USER#" + sub, "LOVED#" + loved_id)
        delete_item("CHECKINS", loved_id)
    return respond(200, {"deleted": bool(old)})


def alerts_list(event, sub):
    refs = sorted([i for i in query_pk("USER#" + sub) if i["sk"].startswith("ALERT#")],
                  key=lambda x: x.get("created", 0), reverse=True)[:10]
    out = []
    for r in refs:
        st = get_item("ALERT#" + r["alert_id"], "STATE") or {}
        out.append({"alert_id": r["alert_id"], "name": r.get("name"), "reason": r.get("reason"),
                    "created": r.get("created"), "acked": st.get("acked", False),
                    "acked_by": st.get("acked_by"), "status": st.get("status"),
                    "transcript": st.get("transcript"),
                    "card_url": (f"{_api_base(event)}/card?id={r['alert_id']}&t={st.get('token', '')}&who=family"
                                 if st and time.time() - int(r.get("created", 0)) < CARD_HOURS * 3600 else None)})
    items = query_pk("USER#" + sub)
    checks = sorted([i for i in items if i["sk"].startswith("CHECK#")], key=lambda x: x.get("created", 0), reverse=True)[:7]
    calls = sorted([i for i in items if i["sk"].startswith("CALL#")], key=lambda x: x.get("updated", 0), reverse=True)[:8]
    return respond(200, {"alerts": out,
                         "checkins": [{k: c.get(k) for k in ("name", "created", "status", "reason")} for c in checks],
                         "calls": [{k: c.get(k) for k in ("name", "started", "updated", "lines", "alert")} for c in calls]})


def alerts_ack(event, sub):
    b = parse_body(event)
    alert_id = b.get("alert_id", "")
    ref = get_item("USER#" + sub, "ALERT#" + alert_id)
    if not ref:
        return respond(404, {"error": "alert not found"})
    item = _mark_ack(alert_id, (b.get("who") or "family")[:40])
    return respond(200, {"alert": item})


# ------------------------------------------------------------------ "someone is out in the cold" reports
# Anyone can drop a pin when they see a person sleeping outside on a cold night. Volunteers and NGOs see
# the open pins on the map and mark them "helped". Reports vanish after 2 days. No names or photos are kept.
REPORT_DAYS = 2


def _clean(s, n):
    return " ".join(str(s or "").split())[:n]


def _report_out(i):
    out = {k: i.get(k) for k in ("id", "people", "note", "landmark", "status", "created", "helped_at", "helped_note")}
    out["lat"], out["lon"] = float(i["lat"]), float(i["lon"])
    if i.get("temp_c") not in (None, ""):
        out["temp_c"] = float(i["temp_c"])
    return out


def report_add(event):
    b = parse_body(event)
    lat, lon = _float(b.get("lat")), _float(b.get("lon"))
    if lat is None or lon is None or not (6 <= lat <= 38 and 68 <= lon <= 98):
        return respond(400, {"error": "Please share a location in India (tap 'Use my location' or move the map)."})
    if rate_limited("report#" + client_ip(event), 5):
        return respond(429, {"error": "Too many reports from here. Please wait a minute."})
    try:
        people = max(1, min(int(b.get("people") or 1), 50))
    except Exception:
        people = 1
    now = int(time.time())
    rid = uuid.uuid4().hex[:10]
    item = {"pk": "REPORTS", "sk": f"R#{now}#{rid}", "id": rid, "lat": str(round(lat, 5)), "lon": str(round(lon, 5)),
            "people": people, "note": _clean(b.get("note"), 280), "landmark": _clean(b.get("landmark"), 120),
            "status": "open", "created": now, "ttl": now + REPORT_DAYS * 86400}
    try:
        t_now = (tools.winter_conditions(lat, lon) or {}).get("temperature_now_c")
        if t_now is not None:
            item["temp_c"] = str(round(float(t_now), 1))
    except Exception as e:
        print("report temp", repr(e))
    put_item(item)
    return respond(200, {"ok": True, "id": rid, "report": _report_out(item)})


def report_list(event):
    cutoff = int(time.time()) - REPORT_DAYS * 86400
    items = [i for i in query_pk("REPORTS") if int(i.get("created", 0)) >= cutoff]
    items.sort(key=lambda i: (i.get("status") != "open", -int(i.get("created", 0))))
    return respond(200, {"reports": [_report_out(i) for i in items[:200]]})


def report_helped(event):
    b = parse_body(event)
    rid = _clean(b.get("id"), 20)
    if rate_limited("helped#" + client_ip(event), 10):
        return respond(429, {"error": "Please wait a minute."})
    for i in query_pk("REPORTS"):
        if i.get("id") == rid:
            if i.get("status") != "helped":
                i["status"], i["helped_at"] = "helped", int(time.time())
                i["helped_note"] = _clean(b.get("note"), 200)
                put_item(i)
            return respond(200, {"ok": True, "report": _report_out(i)})
    return respond(404, {"error": "Report not found (reports are removed after 2 days)."})

# ------------------------------------------------------------------ router
def handler(event, context):
    if event.get("source") == "sardi.checkin":  # Amazon EventBridge, every minute
        return run_checkins()
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/")
    if method == "OPTIONS":
        return respond(200, {})
    try:
        if path == "/chat" and method == "POST":
            return chat(event)
        if path == "/voice" and method == "POST":
            return voice(event)
        if path == "/greet":
            return greet(event)
        if path == "/grid":
            return grid(event)
        if path == "/nearby":
            return nearby(event)
        if path == "/route" and method == "POST":
            return route(event)
        if path == "/ack":
            return card_link(event, mark=True)
        if path == "/card":
            return card_link(event)
        if path == "/checkin" and method == "GET":
            return checkin_pending(event)
        if path == "/checkin" and method == "POST":
            return checkin_answer(event)

        claims = _claims(event)
        sub = claims.get("sub")
        if path == "/reports" and method == "GET":
            return report_list(event)
        if path == "/reports" and method == "POST":
            return report_add(event)
        if path == "/reports/helped" and method == "POST":
            return report_helped(event)
        if path == "/checkin/test" and method == "POST":
            return checkin_test(event, sub) if sub else respond(401, {"error": "Please log in."})
        if path.startswith("/family") or path.startswith("/alerts"):
            if not sub:
                return respond(401, {"error": "Please log in."})
            if path == "/family" and method == "GET":
                return family_list(event, sub)
            if path == "/family" and method == "PUT":
                return family_put(event, sub, claims.get("email", ""))
            if path == "/family" and method == "DELETE":
                return family_delete(event, sub)
            if path == "/alerts" and method == "GET":
                return alerts_list(event, sub)
            if path == "/alerts/ack" and method == "POST":
                return alerts_ack(event, sub)
        return respond(404, {"error": "not found"})
    except Exception as e:
        print("ERROR", path, repr(e))
        return respond(500, {"error": "Something went wrong. For emergencies call 112.",
                             "detail": str(e)[:300]})
