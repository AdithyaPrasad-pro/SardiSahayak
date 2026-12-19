import time
"""Offline tests: run with  python3 tests/test_local.py
They fake AWS + weather APIs so you can check the logic without spending credits."""
import os, sys, json, datetime as dt
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["STATE_MACHINE_ARN"] = "arn:aws:states:us-east-1:1:stateMachine:x"
os.environ["SENDER_EMAIL"] = "alerts@example.com"
os.environ["API_URL"] = "https://api.example.com"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import common
from decimal import Decimal

# ---------------- fake DynamoDB ----------------
class FakeTable:
    def __init__(self): self.d = {}
    def put_item(self, Item): self.d[(Item["pk"], Item["sk"])] = Item
    def get_item(self, Key):
        it = self.d.get((Key["pk"], Key["sk"])); return {"Item": it} if it else {}
    def delete_item(self, Key): self.d.pop((Key["pk"], Key["sk"]), None)
    def query(self, KeyConditionExpression):
        pk = KeyConditionExpression._values[1]
        return {"Items": [v for (p, s), v in self.d.items() if p == pk]}
    def update_item(self, Key, **kw):
        it = self.d.setdefault((Key["pk"], Key["sk"]), {"pk": Key["pk"], "sk": Key["sk"], "count": Decimal(0)})
        it["count"] = it.get("count", Decimal(0)) + 1
        return {"Attributes": {"count": it["count"]}}

common.table = FakeTable()

import tools, brain, api, escalation

# ---------------- fake weather ----------------
IST = tools.IST
start = dt.datetime.now(IST).replace(minute=0, second=0, microsecond=0)
TIMES = [(start + dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(72)]

def fake_http(url, params=None, timeout=10):
    n = len(params["latitude"].split(","))
    lons = [float(x) for x in params["longitude"].split(",")]
    out = []
    for k in range(n):
        if "air-quality" in url:
            out.append({"hourly": {"time": TIMES, "pm2_5": [180.0] * 72}})
        else:
            # Dense fog (80 m) for first 8 hours east of lon 77.6, clear later
            vis = [80.0 if (h < 8 and lons[k] > 77.6) else 3000.0 for h in range(72)]
            out.append({"hourly": {"time": TIMES, "temperature_2m": [4.0] * 72, "visibility": vis},
                        "daily": {"temperature_2m_min": [3.0, 4.0, 5.0], "temperature_2m_max": [15, 16, 17]}})
    return out if n > 1 else out[0]

tools.http_get_json = fake_http

class FakePlaces:
    def geocode(self, **kw):
        q = kw["QueryText"].lower()
        pos = {"delhi": [77.21, 28.63], "agra": [78.01, 27.18], "barabanki": [81.19, 26.93]}
        for k, v in pos.items():
            if k in q: return {"ResultItems": [{"Position": v, "Title": k.title()}]}
        return {"ResultItems": []}
    def search_text(self, **kw):
        c = kw.get("Filter", {}).get("Circle", {}).get("Center", [77.2, 28.6])
        return {"ResultItems": [{"Title": kw["QueryText"].title() + " A", "Position": [c[0] + 0.01, c[1]],
                                 "Address": {"Label": "Somewhere"}, "Contacts": {"Phones": [{"Value": "011-1234"}]}}]}

class FakeRoutes:
    def calculate_routes(self, **kw):
        o, d = kw["Origin"], kw["Destination"]
        line = [[o[0] + (d[0] - o[0]) * i / 40, o[1] + (d[1] - o[1]) * i / 40] for i in range(41)]
        alt = [[p[0], p[1] + 0.05 * (1 - abs(20 - i) / 20)] for i, p in enumerate(line)]
        mk = lambda ln, dur: {"Legs": [{"Geometry": {"LineString": ln}}],
                              "Summary": {"Distance": 230000, "Duration": dur}, "MajorRoadLabels": []}
        return {"Routes": [mk(line, 11400), mk(alt, 13200)]}

tools.places, tools.routes = FakePlaces(), FakeRoutes()

class FakeSfn:
    started = []
    def start_execution(self, **kw): self.started.append(kw); return {}
brain.sfn = FakeSfn()

# ---------------- fake Bedrock: scripted tool use ----------------
class FakeBedrock:
    def __init__(self, script): self.script, self.calls = list(script), []
    def converse(self, **kw):
        self.calls.append(kw)
        step = self.script.pop(0)
        if step[0] == "tool":
            return {"output": {"message": {"role": "assistant", "content": [
                {"toolUse": {"toolUseId": "t1", "name": step[1], "input": step[2]}}]}}}
        return {"output": {"message": {"role": "assistant", "content": [{"text": step[1]}]}}}

def ok(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond: ok.failed = True
ok.failed = False

# 1. AQI maths
ok(tools.pm25_to_indian_aqi(180)[1] == "Very Poor", "PM2.5 180 -> Very Poor")
ok(tools.pm25_to_indian_aqi(20)[1] == "Good", "PM2.5 20 -> Good")

# 2. winter conditions
wc = tools.winter_conditions(28.6, 77.7)
ok(wc["cold_status"] == "cold wave", f"cold wave detected ({wc['lowest_next_24h_c']}C)")
ok(wc["fog_now"] == "dense fog", "dense fog now")

# 3. safe trip: fog now, clear later -> best departure later
trip = tools.plan_safe_trip("Delhi", "Agra", include_geometry=True)
r0 = trip["routes"][0]
ok(r0["dense_fog_km_if_leaving_as_planned"] > 0, f"fog on route now ({r0['dense_fog_km_if_leaving_as_planned']} km)")
ok(r0["dense_fog_km_at_best_departure"] == 0, f"later departure is fog-free ({r0['best_departure']})")
ok(len(trip["safe_stops_before_fog"]) > 0, "safe stops suggested")
ok("coords" in r0 and "segments" in r0, "map geometry returned")

# 4. stranger asks for shelter -> geocode + find_nearby, no alert
brain.USE_BEDROCK = True  # these tests cover the optional Bedrock upgrade
brain.bedrock = FakeBedrock([("tool", "geocode_place", {"place": "Kashmere Gate, Delhi"}),
                             ("tool", "find_nearby", {"lat": 28.63, "lon": 77.21, "kind": "shelter"}),
                             ("text", "Sabse paas rain basera 1 km par hai.")])
out = brain.ask("raat ko sone ki jagah chahiye, Kashmere Gate Delhi", "s1", mode="voice")
ok("rain basera" in out["reply"].lower(), "stranger gets shelter answer")
ok(out["alert"] is None and not out["caller"]["registered"], "stranger: no alert, not registered")
ok("NOT known" in brain.bedrock.calls[0]["system"][0]["text"], "stranger location unknown in prompt")

# 5. family registers Dadaji, then Dadaji calls with chest pain
claims = {"requestContext": {"http": {"method": "PUT"}, "authorizer": {"jwt": {"claims": {"sub": "son1", "email": "son@example.com"}}}}}
ev = dict(claims, rawPath="/family", body=json.dumps({
    "name": "Dadaji", "phone": "+91 98765 43210", "age": 74, "conditions": "BP",
    "address": "Barabanki", "contacts": [{"name": "Aman", "email": "aman@example.com", "role": "son"},
                                         {"name": "Sharma ji", "email": "sharma@example.com", "role": "neighbour"}]}))
res = api.handler(ev, None)
ok(res["statusCode"] == 200, "family member saved")
res_loved = json.loads(res["body"])["saved"]["loved_id"]
brain.bedrock = FakeBedrock([("text", "Dadaji, baith jaiye. Aman ko khabar kar di hai. 112 par call karein.")])
FakeSfn.started.clear()
out = brain.ask("seene mein dard ho raha hai", "s2", mode="voice", caller_phone="9876543210", api_url="https://api.example.com")
ok(out["caller"]["registered"] and out["caller"]["name"] == "Dadaji", "Dadaji recognised by phone")
ok(out["alert"] and out["alert"]["started"], "danger words -> escalation started")
ok(len(FakeSfn.started) == 1, "exactly one Step Functions run")
ok("Barabanki" in brain.bedrock.calls[0]["system"][0]["text"] or "Dadaji" in brain.bedrock.calls[0]["system"][0]["text"], "profile in prompt")

# 6. escalation steps
alert_id = out["alert"]["alert_id"]
sent = []
escalation.ses = type("S", (), {"send_email": lambda self, **kw: sent.append(kw["Destination"]["ToAddresses"][0])})()
s = escalation.handler({"action": "notify", "alert_id": alert_id, "step": 0}, None)
ok(sent == ["aman@example.com"] and s["has_next"], "step 1 emails son, neighbour next")
s = escalation.handler({**s, "action": "check"}, None)
ok(s["acked"] is False, "no response yet")
s = escalation.handler({**s, "action": "notify"}, None)
ok(sent[-1] == "sharma@example.com" and not s["has_next"], "step 2 emails neighbour")
# neighbour taps "I'm on it"
page = api.handler({"requestContext": {"http": {"method": "GET"}}, "rawPath": "/ack",
                    "queryStringParameters": {"id": alert_id, "who": "Sharma ji",
                                              "t": common.table.d[("ALERT#" + alert_id, "STATE")]["token"]}}, None)
ok("Sharma ji" in page["body"], "ack page confirms responder")
ok("Read this to 112" in page["body"] and "Barabanki" in page["body"], "ack page shows the 112 card")
bad = api.handler({"requestContext": {"http": {"method": "GET"}}, "rawPath": "/card",
                   "queryStringParameters": {"id": alert_id, "t": "wrong"}}, None)
ok(bad["statusCode"] == 404, "card needs the secret token")
open("/tmp/card.html", "w").write(page["body"])
s = escalation.handler({**s, "action": "check"}, None)
ok(s["acked"] is True, "chain stops after ack")

# 7. alerts list for son's dashboard
ev = dict(claims, rawPath="/alerts"); ev["requestContext"] = {**claims["requestContext"], "http": {"method": "GET"}}
res = json.loads(api.handler(ev, None)["body"])
ok(res["alerts"] and res["alerts"][0]["acked_by"] == "Sharma ji", "dashboard shows who responded")

ok(res["alerts"][0]["card_url"] and "/card?id=" in res["alerts"][0]["card_url"], "dashboard links the 112 card")
ok(res["calls"] and res["calls"][0]["lines"][0]["did"].startswith("🚨"), "call summary saved for the family")

# 7b. daily check-in: test ring -> phone sees it -> no answer -> escalation
import voice as _v; _v.speak = lambda text, lang: None
ev = dict(claims, rawPath="/checkin/test", body=json.dumps({"loved_id": res_loved}))
ev["requestContext"] = {**claims["requestContext"], "http": {"method": "POST"}}
r1 = json.loads(api.handler(ev, None)["body"])
ok(r1.get("started"), "test check-in started")
pend = json.loads(api.handler({"requestContext": {"http": {"method": "GET"}}, "rawPath": "/checkin",
                               "queryStringParameters": {"caller_phone": "9876543210"}}, None)["body"])
ok(pend["pending"] and "सब ठीक है" in pend["text"], "phone sees the check-in ring")
ans = json.loads(api.handler({"requestContext": {"http": {"method": "POST"}}, "rawPath": "/checkin",
                              "body": json.dumps({"caller_phone": "9876543210", "check_id": pend["check_id"], "ok": True})}, None)["body"])
ok(ans["status"] == "ok", "answering 'all OK' closes the check-in")
api.open_check(brain.lookup_caller("9876543210"))
common.table.d[("CHECK#9876543210", "OPEN")]["expires"] = 0   # pretend 2 minutes passed
FakeSfn.started.clear()
out_ci = api.handler({"source": "sardi.checkin"}, None)
ok(out_ci["escalated"] == ["Dadaji"] and len(FakeSfn.started) == 1, "no answer -> alert chain starts")

# 8. public map endpoints
g = json.loads(api.handler({"requestContext": {"http": {"method": "GET"}}, "rawPath": "/grid",
                            "queryStringParameters": {"lat": "28.6", "lon": "77.2"}}, None)["body"])
ok(len(g["cells"]) == 49 and len(g["cells"][0]["aqi"]) > 0, "fog/smog grid has 49 cells")

def call(method, path, body=None):
    e = {"requestContext": {"http": {"method": method}, "http_ip": "1.2.3.4"}, "rawPath": path}
    if body is not None: e["body"] = json.dumps(body)
    r = api.handler(e, None); return r["statusCode"], json.loads(r["body"])
s, r = call("POST", "/reports", {"lat": 28.64, "lon": 77.22, "people": 2, "note": "Old man sleeping near bus stop", "landmark": "ISBT gate 2"})
ok(s == 200 and r["report"]["status"] == "open" and r["report"]["people"] == 2, "report someone in the cold")
s2, bad = call("POST", "/reports", {"lat": 51.5, "lon": -0.1})
ok(s2 == 400, "report outside India is refused")
s, lst = call("GET", "/reports")
ok(any(x["id"] == r["id"] for x in lst["reports"]), "report shows on the map list")
s, h = call("POST", "/reports/helped", {"id": r["id"], "note": "Taken to Sarai Kale Khan rain basera"})
ok(s == 200 and h["report"]["status"] == "helped", "volunteer marks it helped")

# ---- Amazon Translate + Comprehend in the backup brain (Bedrock refused)

class Refuse:
    def converse(self, **kw): raise Exception("ValidationException: Operation not allowed")
class FakeTranslate:
    def translate_text(self, Text, SourceLanguageCode, TargetLanguageCode):
        if TargetLanguageCode == "en": return {"TranslatedText": "I have a fever, where is the nearest hospital?", "SourceLanguageCode": "ta"}
        return {"TranslatedText": "[ta] " + Text, "SourceLanguageCode": "en"}
class FakeComprehend:
    def detect_sentiment(self, Text, LanguageCode): return {"SentimentScore": {"Negative": 0.93 if "anymore" in Text else 0.1}}
    def detect_dominant_language(self, Text): return {"Languages": [{"LanguageCode": "hi", "Score": 0.99}]}
brain.bedrock, brain.translate, brain.comprehend = Refuse(), FakeTranslate(), FakeComprehend()
brain.USE_BEDROCK = True
brain._bedrock_off_until = 0
o = brain.ask("எனக்கு காய்ச்சல், அருகில் மருத்துவமனை எங்கே?", "ta1", mode="chat", lat=13.08, lon=80.27)
ok(o["reply"].startswith("[ta]") and (o.get("ai") or {}).get("translated_from") == "Tamil", "Tamil understood and answered in Tamil (Translate)")
ok(brain._bedrock_off_until > time.time(), "Bedrock paused after refusal")
o = brain.ask("I can't take this anymore, nothing matters now", "sad1", mode="chat")
ok("14416" in o["reply"] and (o.get("ai") or {}).get("feeling"), "distress noticed by Comprehend")
o = brain.ask("I feel very cold", "cold9", mode="chat")
ok("warm" in o["reply"].lower() and not (o.get("ai") or {}).get("feeling"), "normal message not treated as distress")

class Boom:
    def converse(self, **kw): raise AssertionError("Bedrock must not be called when it is off")
brain.bedrock, brain.USE_BEDROCK, brain._bedrock_off_until = Boom(), False, 0
o = brain.ask("I feel very cold", "off1", mode="chat")
ok("warm" in o["reply"].lower(), "default: helpline engine answers without Bedrock")

# ---- Google Gemini as the chat model (OpenAI-compatible API), with the helpline engine as fallback
import io, urllib.request as _ur
_g_calls = []
def _fake_urlopen(req, timeout=None):
    body = json.loads(req.data.decode()); _g_calls.append(body)
    assert req.full_url.startswith("https://generativelanguage.googleapis.com/")
    if len(_g_calls) == 1:
        msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function",
               "function": {"name": "geocode_place", "arguments": json.dumps({"place": "Kashmere Gate, Delhi"})}}]}
    else:
        assert body["messages"][-1]["role"] == "tool" and body["messages"][-2].get("tool_calls"), "tool result sent back"
        msg = {"role": "assistant", "content": "Kashmere Gate ke paas Rain Basera hai. Sir aur pair dhak kar rakhein."}
    class R:
        def __enter__(s): return s
        def __exit__(s, *a): return False
        def read(s): return json.dumps({"choices": [{"message": msg}]}).encode()
    return R()
os.environ["GEMINI_API_KEY"] = "test-key"
_real_urlopen, _ur.urlopen = _ur.urlopen, _fake_urlopen
o = brain.ask("raat ko sone ki jagah chahiye, Kashmere Gate", "gem1", mode="voice")
_n = len(_g_calls); oc = brain.ask("I am about to die", "gemc", mode="chat")
ok(len(_g_calls) == _n and "14416" in oc["reply"], "crisis goes to the helpline engine, not Gemini")
ok("Rain Basera" in o["reply"] and (o.get("ai") or {}).get("model") == "Google Gemini" and len(_g_calls) == 2, "Gemini answers using tools")
ok(_g_calls[0]["tools"] and _g_calls[0]["messages"][0]["role"] == "system", "Gemini gets tools and system prompt")
def _down(req, timeout=None): raise OSError("429 quota")
_ur.urlopen = _down
o = brain.ask("I feel very cold", "gem2", mode="chat")
ok("warm" in o["reply"].lower() and not (o.get("ai") or {}).get("model"), "Gemini down -> helpline engine answers")
_ur.urlopen = _real_urlopen; del os.environ["GEMINI_API_KEY"]

print("\nALL PASSED" if not ok.failed else "\nSOME TESTS FAILED")
sys.exit(1 if ok.failed else 0)
