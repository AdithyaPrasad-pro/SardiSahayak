"""The brain: a Bedrock agent loop (Converse API + tool use).

How it works, step by step:
1. We give the model a system prompt (who it is, safety rules, winter knowledge)
   and a list of tools it may call.
2. The model either answers, or asks to call a tool ("toolUse").
3. We run the tool (real AWS / weather lookups) and send back the result.
4. Repeat until the model gives a final answer (max 5 rounds, to control cost).
"""
import json
import os
import re
import secrets
import time
import datetime as dt

import boto3

import tools
from common import REGION, get_item, put_item

# Bedrock can live in a different region from the rest (we use Mumbai, ap-south-1, close to the callers).
bedrock = boto3.client("bedrock-runtime", region_name=os.environ.get("BEDROCK_REGION") or REGION)
sfn = boto3.client("stepfunctions", region_name=REGION)

MODEL_ID = os.environ.get("MODEL_ID", "us.amazon.nova-lite-v1:0")
STATE_MACHINE_ARN = os.environ.get("STATE_MACHINE_ARN", "")
MAX_ROUNDS = 5
# If Bedrock refuses (e.g. model access not granted yet), skip it for a while so the backup brain answers instantly.
# It is retried automatically, so the real AI switches on by itself as soon as access is granted.
BEDROCK_RETRY_S = 600
# Optional upgrade: a generative model on Amazon Bedrock. Off by default; the helpline runs on its own engine below.
USE_BEDROCK = os.environ.get("USE_BEDROCK", "false").lower() == "true"

# Chat model: Google Gemini through its OpenAI-compatible API, used only when GEMINI_API_KEY is set.
# If Gemini is slow, over its free limit or down, the helpline engine answers instead (never a dead line).
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
LLM_BUDGET_S = 20  # API Gateway gives us 29 s; leave room for the fallback


def gemini_ready():
    return bool(os.environ.get("GEMINI_API_KEY"))


def _to_openai(system, messages):
    out = [{"role": "system", "content": system}]
    for m in messages:
        if m.get("_raw"):  # Gemini's own message, kept as-is (it may carry thought signatures)
            out.append(m["_raw"])
            continue
        texts = [c["text"] for c in m["content"] if "text" in c]
        results = [c["toolResult"] for c in m["content"] if "toolResult" in c]
        if results:
            for res in results:
                c0 = res["content"][0]
                out.append({"role": "tool", "tool_call_id": res["toolUseId"],
                            "content": json.dumps(c0.get("json", c0.get("text")), default=str, ensure_ascii=False)[:6000]})
        else:
            out.append({"role": m["role"], "content": " ".join(texts)})
    return out


def gemini_converse(system, messages, max_tokens, timeout):
    import urllib.request
    tools = [{"type": "function", "function": {"name": s["toolSpec"]["name"], "description": s["toolSpec"]["description"],
                                               "parameters": s["toolSpec"]["inputSchema"]["json"]}} for s in TOOL_SPECS]
    body = {"model": GEMINI_MODEL, "messages": _to_openai(system, messages), "tools": tools, "tool_choice": "auto",
            "max_tokens": max_tokens, "temperature": 0.3}
    if "2.5-flash" in GEMINI_MODEL:
        body["reasoning_effort"] = "none"  # fast replies for a phone call
    req = urllib.request.Request(GEMINI_URL, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + os.environ["GEMINI_API_KEY"]})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        msg = json.loads(resp.read().decode("utf-8"))["choices"][0]["message"]
    content = [{"text": msg["content"]}] if msg.get("content") else []
    for i, tc in enumerate(msg.get("tool_calls") or []):
        tc.setdefault("id", f"call_{i}_{int(time.time() * 1000)}")
        try:
            args = json.loads(tc["function"].get("arguments") or "{}")
        except Exception:
            args = {}
        content.append({"toolUse": {"toolUseId": tc["id"], "name": tc["function"]["name"], "input": args}})
    raw = {k: v for k, v in msg.items() if k in ("role", "content", "tool_calls", "extra_content")}
    raw["role"] = "assistant"
    return {"output": {"message": {"role": "assistant", "content": content or [{"text": ""}], "_raw": raw}}}
_bedrock_off_until = 0.0
MEMORY_TURNS = 10


# ------------------------------------------------------------------ AWS AI helpers for the backup brain
# Amazon Translate: understand Tamil, Telugu, Bengali, Marathi, Punjabi, Gujarati, Kannada, Malayalam or Urdu, and answer
# back in the same language. Amazon Comprehend: notice fear or despair even when no keyword matched. Both fail safe.
translate = boto3.client("translate", region_name=REGION)
comprehend = boto3.client("comprehend", region_name=REGION)

# Amazon Translate code -> (name, speech/locale code for the phone's voice)
AI_LANGS = {
    "ta": ("Tamil", "ta-IN"), "te": ("Telugu", "te-IN"), "bn": ("Bengali", "bn-IN"), "mr": ("Marathi", "mr-IN"),
    "pa": ("Punjabi", "pa-IN"), "gu": ("Gujarati", "gu-IN"), "kn": ("Kannada", "kn-IN"), "ml": ("Malayalam", "ml-IN"),
    "ur": ("Urdu", "ur-IN"),
}
# Scripts that Hindi/English keyword rules can't read
_OTHER_SCRIPT = re.compile(r"[\u0980-\u09FF\u0A00-\u0A7F\u0A80-\u0AFF\u0B80-\u0BFF\u0C00-\u0C7F\u0C80-\u0CFF\u0D00-\u0D7F\u0600-\u06FF]")
_DEVANAGARI = re.compile(r"[\u0900-\u097F]")


def ai_understand(text, lang_hint=None):
    """Returns (text the brain should read, source language code if translated else None)."""
    t = (text or "").strip()
    if not t:
        return t, None
    hint = (lang_hint or "")[:2]
    try:
        if _OTHER_SCRIPT.search(t) or hint in AI_LANGS:
            r = translate.translate_text(Text=t[:900], SourceLanguageCode=hint if hint in AI_LANGS else "auto",
                                         TargetLanguageCode="en")
            src = r.get("SourceLanguageCode", "")
            return (r["TranslatedText"], src) if src in AI_LANGS else (t, None)
        if _DEVANAGARI.search(t):  # Hindi, or Marathi (same script): ask Comprehend which one
            langs = comprehend.detect_dominant_language(Text=t[:900]).get("Languages", [])
            top = max(langs, key=lambda x: x["Score"]) if langs else {}
            if top.get("LanguageCode") == "mr" and top.get("Score", 0) > 0.7:
                r = translate.translate_text(Text=t[:900], SourceLanguageCode="mr", TargetLanguageCode="en")
                return r["TranslatedText"], "mr"
    except Exception as e:
        print("translate (in) failed:", repr(e)[:160])
    return t, None


def ai_to_language(text, src):
    """Translate the helpline's English reply back into the caller's language."""
    if not src or not text:
        return text
    try:
        return translate.translate_text(Text=text[:4500], SourceLanguageCode="en", TargetLanguageCode=src)["TranslatedText"]
    except Exception as e:
        print("translate (out) failed:", repr(e)[:160])
        return text


def ai_distress(text, hindi=False):
    """How strongly negative the message feels, 0..1 (Amazon Comprehend sentiment). 0 if unavailable."""
    try:
        r = comprehend.detect_sentiment(Text=(text or "")[:4500], LanguageCode="hi" if hindi else "en")
        return float(r["SentimentScore"].get("Negative", 0.0))
    except Exception as e:
        print("comprehend failed:", repr(e)[:160])
        return 0.0

_SCRIPT_LANGS = [(r"[\u0900-\u097F]", "Hindi (Devanagari script), or Marathi if they wrote Marathi"),
                 (r"[\u0B80-\u0BFF]", "Tamil"), (r"[\u0C00-\u0C7F]", "Telugu"), (r"[\u0980-\u09FF]", "Bengali"),
                 (r"[\u0A80-\u0AFF]", "Gujarati"), (r"[\u0A00-\u0A7F]", "Punjabi (Gurmukhi)"),
                 (r"[\u0C80-\u0CFF]", "Kannada"), (r"[\u0D00-\u0D7F]", "Malayalam"), (r"[\u0600-\u06FF]", "Urdu")]
_HINGLISH = re.compile(r"\b(hai|hain|nahi|nahin|mujhe|mera|meri|kya|kahan|kaha|chahiye|bahut|thand|raat|jagah|"
                       r"hoon|hun|raha|rahi|kar|karo|batao|kaise|kyun|aap|ghar|dard|bukhar|paas)\b", re.I)


def _lang_of_text(text):
    for pat, name in _SCRIPT_LANGS:
        if re.search(pat, text or ""):
            return name
    if len(_HINGLISH.findall(text or "")) >= 2:
        return "Hindi written in simple Hinglish (Hindi words in English letters), the way the caller wrote"
    return "English (simple Indian English)"


LANG_NAMES = {
    "hi-IN": "Hindi (Devanagari script)", "en-IN": "Indian English",
    "ta-IN": "Tamil", "te-IN": "Telugu", "bn-IN": "Bengali", "mr-IN": "Marathi",
    "gu-IN": "Gujarati", "kn-IN": "Kannada", "ml-IN": "Malayalam", "pa-IN": "Punjabi",
}

# Danger words: if a REGISTERED caller says any of these, we alert family even if
# the model forgets to. Deterministic safety net for the demo and for real life.
DANGER_WORDS = [
    "chest pain", "heart pain", "heart attack", "can't breathe", "cannot breathe",
    "breathless", "unconscious", "fainted", "stroke", "collapsed",
    "seene mein dard", "seene me dard", "sine me dard", "chhati mein dard", "dil mein dard",
    "saans nahi", "saans phool", "behosh", "lakwa",
    "सीने में दर्द", "छाती में दर्द", "दिल में दर्द", "सांस नहीं", "साँस नहीं",
    "सांस फूल", "बेहोश", "लकवा", "हार्ट अटैक",
    "about to die", "going to die", "मरने वाला", "मरने वाली", "बचाओ",
]


SYSTEM_PROMPT = """You are Sardi Sahayak (सर्दी सहायक), a free winter helpline for anyone in India.
Callers may be elderly, poor, not able to read, or strangers on a basic phone.

HOW TO TALK
- Reply ONLY in this language: {lang_name}. Every sentence in that language; never mix in another language.
  Use simple everyday words.
- Plain text only: no markdown, no ** or # symbols.
- {style}
- Be warm and calm. Never lecture.

WHAT YOU HELP WITH (use your tools, never guess live data)
- Cold waves, fog, smog: call winter_conditions.
- Nearest hospital, pharmacy, night shelter (rain basera), police: call find_nearby.
- Travel in fog: as soon as the caller names a start and a destination (city names are enough), call
  plan_safe_trip right away. Never ask for a more exact starting point. Recommend the safest route OR a later departure time.
- Winter illness (fever, cough, cold, flu): give simple first steps and clear warning signs.
- Unsafe heating (angithi, coal/wood fire, gas geyser, room heater): safety steps.

LOCATION
- {location_line}
- If you need a location and don't have one, ask where they are (in the reply language), then call
  geocode_place with their answer. Any village, town or landmark is fine. Only ask when a tool needs it.

SAFETY RULES (never break these)
- You do NOT diagnose and you NEVER name medicines or doses. Say a doctor/pharmacist must decide.
- For danger signs (chest pain, trouble breathing, fainting, confusion, face drooping, weakness on one side,
  high fever in a baby under 3 months, a child who is very drowsy or breathing fast, someone found
  unconscious in a closed room with a heater/angithi/geyser): first say clearly "call 112 now" (in the reply
  language), then give the nearest hospital.
- If the caller is registered (see CALLER), ALSO call trigger_emergency for danger signs.
- Strangers: never pretend to alert anyone. Tell them to call 112.
- In Delhi, to get a homeless person in the cold taken to a night shelter, the DUSIB control room toll-free number is 14461.
- You are not an emergency service. 112 is.
- Data from tools are forecasts or listings; say "forecast" for weather and don't invent bed availability.
- Only mention places, names, areas, distances and phone numbers EXACTLY as the tools returned them.
  Never add an address, area, landmark or phone number that a tool did not give you.

WINTER SAFETY KNOWLEDGE (use when relevant)
- Angithi / coal / wood fire indoors: never sleep with it burning in a closed room; it makes carbon monoxide,
  which has no smell. Keep a window or door open, put it out before sleeping.
- Gas geyser: should be fitted outside the bathroom; if inside, keep the window/exhaust open, don't bathe long,
  switch it off before bathing if the room is closed. Dizziness or headache in the bathroom = get out to fresh air.
- Cold wave: elderly and heart/BP patients should avoid early-morning walks in extreme cold, wear layers,
  cover head and ears, keep warm at night, keep regular medicines as their doctor advised.
- Fog driving: low beam + fog lamps, slow down, keep distance, never stop on the road; stop only at a
  petrol pump or dhaba.
- Smog: keep children and elderly indoors when AQI is Very Poor/Severe; N95 masks help outdoors.
- Fever/cough: rest, plenty of fluids, keep away from elderly and babies; see a doctor if fever lasts more
  than 2-3 days, or any danger sign above.

CALLER
{caller_line}

Today is {today} (India time)."""


TOOL_SPECS = [
    {"toolSpec": {"name": "geocode_place",
                  "description": "Find a place in India (village, town, area or landmark) and get its coordinates.",
                  "inputSchema": {"json": {"type": "object", "properties": {
                      "place": {"type": "string", "description": "Place name, e.g. 'Barabanki' or 'Kashmere Gate bus adda, Delhi'"}},
                      "required": ["place"]}}}},
    {"toolSpec": {"name": "winter_conditions",
                  "description": "Forecast cold (temperature), fog (visibility) and smog (estimated Indian AQI) for a location, now and next 24 hours.",
                  "inputSchema": {"json": {"type": "object", "properties": {
                      "lat": {"type": "number"}, "lon": {"type": "number"}},
                      "required": ["lat", "lon"]}}}},
    {"toolSpec": {"name": "find_nearby",
                  "description": "Find the closest places of one kind: hospital, pharmacy, shelter (night shelter / rain basera), police, fuel, food.",
                  "inputSchema": {"json": {"type": "object", "properties": {
                      "lat": {"type": "number"}, "lon": {"type": "number"},
                      "kind": {"type": "string", "enum": ["hospital", "pharmacy", "shelter", "police", "fuel", "food"]}},
                      "required": ["lat", "lon", "kind"]}}}},
    {"toolSpec": {"name": "plan_safe_trip",
                  "description": "Compare driving routes and departure times by forecast fog. Returns safest route, best departure time and safe stops.",
                  "inputSchema": {"json": {"type": "object", "properties": {
                      "origin": {"type": "string"}, "destination": {"type": "string"},
                      "depart_iso": {"type": "string", "description": "Planned departure in ISO format with +05:30, optional"}},
                      "required": ["origin", "destination"]}}}},
    {"toolSpec": {"name": "trigger_emergency",
                  "description": "ONLY for registered callers with danger signs. Alerts their family, then a neighbour if family doesn't respond in 1 minute.",
                  "inputSchema": {"json": {"type": "object", "properties": {
                      "reason": {"type": "string", "description": "Short description, e.g. 'chest pain and breathlessness'"}},
                      "required": ["reason"]}}}},
]


# ------------------------------------------------------------------ caller profile
def lookup_caller(phone_norm):
    """Registered loved one for this phone number, or None for a stranger."""
    if not phone_norm:
        return None
    link = get_item("PHONE#" + phone_norm, "PROFILE")
    if not link:
        return None
    return get_item("USER#" + link["owner"], "LOVED#" + link["loved_id"])


def start_escalation(profile, reason, transcript="", api_url=""):
    """Start the Step Functions chain: family -> wait 60s -> neighbour."""
    if not STATE_MACHINE_ARN or not profile:
        return {"started": False, "message": "No registered family contacts."}
    alert_id = f"{int(time.time())}-{profile['loved_id'][:8]}"
    put_item({"pk": "ALERT#" + alert_id, "sk": "STATE", "acked": False,
              "owner": profile["owner"], "loved_id": profile["loved_id"],
              "name": profile.get("name"), "reason": reason, "transcript": transcript[:500],
              "created": int(time.time()), "status": "notifying family", "api_url": api_url,
              "token": secrets.token_urlsafe(9),
              "ttl": int(time.time()) + 7 * 86400})
    # newest alerts list for the family dashboard
    put_item({"pk": "USER#" + profile["owner"], "sk": "ALERT#" + alert_id,
              "alert_id": alert_id, "name": profile.get("name"), "reason": reason,
              "created": int(time.time()), "ttl": int(time.time()) + 7 * 86400})
    sfn.start_execution(stateMachineArn=STATE_MACHINE_ARN, name="alert-" + alert_id,
                        input=json.dumps({"alert_id": alert_id}))
    first = (profile.get("contacts") or [{}])[0].get("name", "family")
    return {"started": True, "alert_id": alert_id,
            "message": f"Alert sent to {first}. If no reply in 1 minute, the neighbour is alerted."}


def has_danger_words(text):
    t = (text or "").lower()
    return any(w in t for w in DANGER_WORDS)


# ------------------------------------------------------------------ tool runner
def run_tool(name, args, ctx):
    try:
        if name == "geocode_place":
            res = tools.geocode_place(args["place"])
            if "lat" in res:
                ctx["location"] = res
            return res
        if name == "winter_conditions":
            return tools.winter_conditions(float(args["lat"]), float(args["lon"]))
        if name == "find_nearby":
            res = tools.find_nearby(float(args["lat"]), float(args["lon"]), args.get("kind", "hospital"))
            ctx.setdefault("places", []).extend(res)
            return {"results": res} if res else {"results": [], "note": "Nothing found within 10 km."}
        if name == "plan_safe_trip":
            res = tools.plan_safe_trip(args["origin"], args["destination"], args.get("depart_iso"))
            ctx["trip"] = res
            return res
        if name == "trigger_emergency":
            if not ctx.get("profile"):
                return {"started": False, "message": "Caller is not registered. Tell them to call 112 now."}
            if ctx.get("alert"):
                return ctx["alert"]
            ctx["alert"] = start_escalation(ctx["profile"], args.get("reason", "danger signs"),
                                           ctx.get("user_text", ""), ctx.get("api_url", ""))
            return ctx["alert"]
        return {"error": "unknown tool"}
    except Exception as e:
        print("tool error", name, e)
        return {"error": f"{name} failed: {str(e)[:200]}"}


# ------------------------------------------------------------------ memory
def load_memory(session_id):
    item = get_item("SESSION#" + session_id, "CONV")
    return item.get("messages", []) if item else []


def save_memory(session_id, messages):
    put_item({"pk": "SESSION#" + session_id, "sk": "CONV",
              "messages": messages[-MEMORY_TURNS * 2:], "ttl": int(time.time()) + 6 * 3600})


# ------------------------------------------------------------------ backup brain
# Used only if Bedrock is unavailable (new account, outage). No AI: it spots what
# the caller needs from keywords, runs the SAME live tools, and answers in simple
# fixed sentences (Hindi or English). Same safety rules: 112 first, no medicines.
import re as _re

_KW = {
    "co": ["angithi", "angeethi", "anghiti", "sigri", "heater", "geyser", "coal", "smoke", "dizzy",
           "अंगीठी", "सिगड़ी", "हीटर", "गीज़र", "गीजर", "कोयला", "धुआं", "धुआँ", "चक्कर"],
    "shelter": ["shelter", "rain basera", "night stay", "place to sleep", "homeless", "blanket",
                "place to stay", "stay the night", "spend the night", "somewhere to sleep", "where to sleep", "sleep tonight",
                "रैन बसेरा", "रेन बसेरा", "आश्रय", "रात रुक", "सोने की जगह", "कंबल", "कम्बल"],
    "pharmacy": ["pharmacy", "medical store", "chemist", "medicine", "dawai", "dawa",
                 "दवा", "दवाई", "केमिस्ट", "मेडिकल"],
    "hospital": ["hospital", "doctor", "clinic", "aspatal", "have a cold", "fever", "bukhar", "cough", "khansi", "flu",
                 "अस्पताल", "हॉस्पिटल", "डॉक्टर", "बुखार", "खांसी", "खाँसी", "ज़ुकाम", "जुकाम"],
    "cold": ["cold", "freezing", "shiver", "thand", "kaanp", "ठंड", "ठण्ड", "सर्दी", "कांप", "काँप"],
    "conditions": ["fog", "kohra", "visibility", "weather", "mausam", "temperature", "cold wave",
                   "aqi", "smog", "pollution", "air quality", "कोहरा", "मौसम", "तापमान", "शीतलहर",
                   "प्रदूषण", "हवा", "स्मॉग", "धुंध"],
}
_HI_STOP = {"मैं", "हम", "घर", "यहाँ", "यहां", "रास्ते", "दिल", "सीने", "छाती", "ठंड", "सर्दी", "रात",
            "कमरे", "पास", "इलाके", "शहर", "मुझे", "मेरे"}
_GREET = {"hello", "hi", "hey", "namaste", "namaskar", "ok", "okay", "yes", "no", "thanks", "thank", "haan", "nahi",
          "नमस्ते", "नमस्कार", "हाँ", "हां", "नहीं", "ठीक", "धन्यवाद", "हेलो", "हैलो"}
_CRISIS = _re.compile(r"\b(die|dying|suicide|kill myself|end my life|end it all|want to end|help me|save me|bachao)\b|मरने|मर जा|मरना|मर रहा|मर रही|आत्महत्या|बचाओ|जान दे", _re.I)
_CRISIS_STRICT = _re.compile(r"\b(die|dying|suicide|suicidal|kill myself|end my life|end it all|want to end|don'?t want to live|bachao)\b"
                             r"|मरने|मर जा|मरना|मर रहा|मर रही|आत्महत्या|बचाओ|जान दे", _re.I)
_TRAVEL = ("drive", "driving", "travel", "trip", "route", "journey", "highway", "jana", "jaana",
           "जाना", "जाने", "जा रहा", "जा रही", "सफर", "यात्रा", "रास्ता", "पहुँच", "पहुंच")
_NOT_PLACE = {"about", "want", "go", "going", "have", "need", "how", "is", "safe", "way", "able", "due",
              "close", "next", "used", "talk", "come", "back", "up", "me", "you", "it", "this", "that",
              "i'm", "im", "am", "die", "dying", "me.", "yourself", "myself"}
_FAMILY_W = {"call", "my", "son", "daughter", "neighbour", "neighbor", "family", "wife", "husband", "contact",
             "alert", "inform", "tell", "message", "notify", "beta", "beti", "papa", "mummy", "बेटा", "बेटे",
             "बेटी", "पड़ोसी", "परिवार", "घरवाले", "फोन", "फ़ोन", "कॉल", "खबर"}
_FAMILY_RE = _re.compile(r"\b(call|alert|inform|tell|contact|message|notify|phone|ring)\b.{0,20}\b(son|daughter|neighbou?r|family|wife|husband|beta|beti|children|kids|relative|emergency contact)"
                         r"|(बेटे|बेटा|बेटी|पड़ोसी|पडोसी|परिवार|घरवाल)\S*\s*(को)?\s*(फोन|फ़ोन|कॉल|खबर|बुला|बता)", _re.I)
_CALL_RE = _re.compile(r"\b(call|dial|phone|ring|get|send|need)\s+(an?\s+|the\s+)?(112|108|102|100|ambulance|police|fire ?brigade|help|someone|somebody|doctor)\b"
                       r"|एम्बुलेंस|एंबुलेंस|पुलिस बुला|112 (पर|को)|108 (पर|को)|किसी को बुला", _re.I)
_DISTRESS_RE = _re.compile(r"\b(help|emergency|accident|injur\w*|hurt\w*|bleed\w*|blood|fell|fall(en)?|fire|attack\w*|scared|afraid|"
                           r"alone|danger\w*|unwell|sick|weak|pain|ache|vomit\w*|faint\w*|can'?t move|stuck|lost|please|urgent|worried|"
                           r"not responding|not breathing|unresponsive|won'?t wake|not waking|following|robb\w*|threat\w*|beat\w*|abus\w*|chas\w*)\b"
                           r"|मदद|दर्द|चोट|खून|गिर|डर|अकेल|बीमार|कमज़ोर|कमजोर|आग|हादसा|उल्टी|फँस|फंस|परेशान|घबरा|जल्दी", _re.I)
_EN_CUT = _re.compile(r"\b(right|now|today|tonight|please|and|for|but|what|where|is|are|i|my|it|it's|its)\b.*$", _re.I)


def _has(text, key):
    t = text.lower()
    return any(w in t for w in _KW[key])


def _place_from_text(text, pending=None):
    m = _re.search(r"\b(?:in|near|at|around|from)\s+([A-Za-z][A-Za-z .'-]{2,40})", text, _re.I)
    if m:
        p = _EN_CUT.sub("", m.group(1)).strip(" .,'-")
        if len(p) >= 3:
            return p
    for m in _re.finditer(r"(\S+)\s*(?:में|के पास|मे\s)", text):
        w = m.group(1).strip(" ,।?")
        if w and w not in _HI_STOP:
            return w
    words = _re.findall(r"[\w\u0900-\u097F]+", text)
    if any(w.lower() in _GREET or w.lower() in _FAMILY_W for w in words):
        return None
    if _DISTRESS_RE.search(text) or _CALL_RE.search(text) or _CRISIS.search(text):
        return None
    # A bare place name: only when we just asked for one, or it looks like a name (Capitalised / short Hindi)
    looks_named = all(w[0].isupper() for w in words if w.isascii()) and len(words) <= 3
    if not (pending or looks_named):
        return None
    if 1 <= len(words) <= 4 and not any(_has(text, k) for k in _KW):
        return text.strip(" .,।?!")
    return None


def _trip_from_text(text):
    if _CRISIS.search(text):
        return None
    m = _re.search(r"from\s+([A-Za-z .'-]+?)\s+to\s+([A-Za-z .'-]+)", text, _re.I)
    if not m and any(w in text.lower() for w in _TRAVEL):
        m = (_re.search(r"\b([A-Za-z][A-Za-z.'-]+)\s+to\s+([A-Za-z][A-Za-z.'-]+)", text, _re.I) or
             _re.search(r"(\S+)\s+से\s+(\S+)\s+(?:तक|जा|को|जाना|जाने|का)", text))
    if not m:
        return None
    a, b = m.group(1).strip(" .,"), _EN_CUT.sub("", m.group(2)).strip(" .,।?")
    if a.lower() in _NOT_PLACE or b.lower() in _NOT_PLACE or len(a) < 2 or len(b) < 2:
        return None
    return a, b


def _in_delhi(lat, lon):
    return lat and lon and 28.40 <= lat <= 28.90 and 76.80 <= lon <= 77.40


def backup_reply(user_text, session_id, lang, mode, profile, lat, lon, ctx):
    hi = (lang or "").startswith("hi") or bool(_re.search(r"[\u0900-\u097F]", user_text or ""))
    T = (lambda h, e: h) if hi else (lambda h, e: e)
    short = mode == "voice"
    text = user_text or ""
    state = get_item("SESSION#" + session_id, "BACKUP") or {}

    # Location: phone/profile/browser > said in this message > remembered from this call
    if not (lat and lon):
        place = _place_from_text(text, state.get("pending"))
        ctx["place_now"] = bool(place)
        if place:
            g = run_tool("geocode_place", {"place": place}, ctx)
            if "lat" in g:
                lat, lon = g["lat"], g["lon"]
        if not (lat and lon) and state.get("lat"):
            lat, lon = float(state["lat"]), float(state["lon"])
            ctx["location"] = {"lat": lat, "lon": lon, "label": state.get("label")}

    # Intent (danger first, always)
    intent = None
    if _CRISIS.search(text):
        intent = "crisis"
    elif _FAMILY_RE.search(text):
        intent = "family"
    elif _CALL_RE.search(text):
        intent = "call112"
    elif has_danger_words(text) or any(w in text.lower() for w in ("heart", "breath", "दिल में", "दिल का", "सांस", "साँस")):
        intent = "danger"
    elif _has(text, "co"):
        intent = "co"
    elif _trip_from_text(text):
        intent = "trip"
    else:
        for k in ("shelter", "pharmacy", "hospital", "conditions", "cold"):
            if _has(text, k):
                intent = k
                break
    if not intent and state.get("pending") and lat and lon:
        intent = state["pending"]
    ctx["backup_intent"] = intent

    miss_now = [0]

    def save(pending=None):
        loc = ctx.get("location") or {}
        put_item({"pk": "SESSION#" + session_id, "sk": "BACKUP", "pending": pending,
                  "lat": str(lat) if lat else None, "lon": str(lon) if lon else None,
                  "label": loc.get("label"), "miss": miss_now[0], "ttl": int(time.time()) + 6 * 3600})

    def places_line(kind, n):
        res = run_tool("find_nearby", {"lat": lat, "lon": lon, "kind": kind}, ctx).get("results", [])[:n]
        if not res:
            return ""
        parts = [f"{p['name']} ({p['distance_km']} km)" for p in res]
        return T("सबसे पास: ", "Nearest: ") + "; ".join(parts) + ". "

    ask_loc = T("आप किस शहर या इलाके में हैं? जगह का नाम बताइए।",
                "Which city or area are you in? Please tell me the place name.")
    out = ""

    if intent == "crisis":
        out = T("मैं आपकी बात सुन रहा हूँ, आप अकेले नहीं हैं। अगर आपकी जान को खतरा है तो अभी 112 पर कॉल करें। ",
                "I'm here with you, and you are not alone. If your life is in danger, call 112 right now. ")
        if profile:
            al = ctx.get("alert") or run_tool("trigger_emergency", {"reason": "caller said life in danger"}, ctx)
            if al.get("started"):
                out += T("मैंने आपके परिवार को खबर कर दी है। ", "I have alerted your family. ")
        out += T("अगर मन बहुत भारी है या खुद को नुकसान पहुँचाने के ख्याल आ रहे हैं, तो Tele-MANAS 14416 पर मुफ़्त, 24 घंटे बात करें। "
                 "बताइए अभी क्या हो रहा है: चोट, सीने में दर्द, सांस की दिक्कत, या बहुत ठंड?",
                 "If you feel overwhelmed or are thinking of hurting yourself, call Tele-MANAS on 14416, free and 24x7. "
                 "Tell me what is happening right now: an injury, chest pain, trouble breathing, or severe cold?")
        if lat and lon and not short:
            out += " " + places_line("hospital", 1)
    elif intent == "call112":
        out = T("मैं खुद फोन नहीं लगा सकता, इसलिए अभी अपने फोन से 112 डायल करें। यह मुफ़्त है और पुलिस, एम्बुलेंस, फायर सब के लिए है। ",
                "I can't place phone calls myself, so please dial 112 from your phone right now. It's free and covers police, ambulance and fire. ")
        if profile:
            al = ctx.get("alert") or run_tool("trigger_emergency", {"reason": "caller asked for emergency help"}, ctx)
            if al.get("started"):
                out += T("मैंने आपके परिवार को भी खबर कर दी है। ", "I've also alerted your family. ")
        out += T("उन्हें अपनी जगह और क्या हुआ है, साफ़ बताइए। ", "Tell them clearly where you are and what happened. ")
        if lat and lon:
            out += places_line("hospital", 1)
    elif intent == "family":
        if profile:
            al = ctx.get("alert") or run_tool("trigger_emergency", {"reason": "caller asked to contact family"}, ctx)
            if al.get("started"):
                out = T("ठीक है। मैं अभी आपके परिवार को खबर भेज रहा हूँ। 1 मिनट में जवाब नहीं आया तो आपके पड़ोसी को भी खबर जाएगी। ",
                        "Okay. I'm alerting your family right now. If nobody responds within 1 minute, your neighbour will be alerted too. ")
            else:
                out = T("अभी खबर नहीं भेज पाया। ", "I couldn't send the alert just now. ")
            out += T("हालत गंभीर हो तो तुरंत 112 पर कॉल करें।", "If it's serious, call 112 right now.")
        else:
            out = T("यह नंबर रजिस्टर्ड नहीं है, इसलिए आपके परिवार के नंबर मेरे पास नहीं हैं। खतरा हो तो अभी 112 पर कॉल करें। "
                    "आपका परिवार सर्दी सहायक की वेबसाइट पर आपको रजिस्टर कर सकता है, फिर ज़रूरत पड़ने पर मैं उन्हें खबर कर पाऊँगा।",
                    "This number isn't registered, so I don't have your family's contacts. If you're in danger, call 112 now. "
                    "Your family can register you on the Sardi Sahayak website, and then I can alert them in an emergency.")
    elif intent == "danger":
        out = T("यह इमरजेंसी हो सकती है। अभी तुरंत 112 पर कॉल करें। ",
                "This could be an emergency. Call 112 right now. ")
        if profile:
            al = ctx.get("alert") or run_tool("trigger_emergency", {"reason": "danger signs"}, ctx)
            if al.get("started"):
                out += T("मैंने आपके परिवार को खबर कर दी है। ", "I have alerted your family. ")
        out += T("बैठ जाइए या लेट जाइए, हिलिए मत, दरवाज़ा खुला रखें। ",
                 "Sit or lie down, stay still, and keep the door unlocked. ")
        if lat and lon:
            out += places_line("hospital", 1 if short else 2)
    elif intent == "co":
        out = T("अंगीठी, कोयला या हीटर बंद कमरे में कभी न जलाएं। इससे बिना गंध वाली कार्बन मोनोऑक्साइड गैस बनती है जो सोते हुए जान ले सकती है। "
                "सोने से पहले आग बुझा दें और खिड़की थोड़ी खुली रखें। गैस गीज़र वाले बाथरूम में हवा आने दें। "
                "सिर दर्द, चक्कर या उल्टी हो तो तुरंत खुली हवा में जाएं और 112 पर कॉल करें।",
                "Never burn an angithi, coal or heater in a closed room. It makes carbon monoxide, a gas with no smell "
                "that can kill in sleep. Put the fire out before sleeping and keep a window slightly open. Keep a gas-geyser "
                "bathroom ventilated. If you get a headache, dizziness or vomiting, go to fresh air and call 112.")
    elif intent == "trip":
        a, b = _trip_from_text(text)
        trip = run_tool("plan_safe_trip", {"origin": a, "destination": b}, ctx)
        if "error" in trip or not trip.get("routes") or trip["routes"][0].get("distance_km", 0) < 1:
            ctx.pop("trip", None)
            out = T("यह रास्ता नहीं मिल पाया। शहरों के पूरे नाम बताइए, जैसे 'दिल्ली से आगरा'।",
                    "I couldn't find that route. Please say full city names, like 'Delhi to Agra'.")
        else:
            r = trip["routes"][0]
            hrs = round(r["duration_min"] / 60, 1)
            out = T(f"{trip['from']} से {trip['to']}: सबसे सुरक्षित रास्ता {r['via']}, {r['distance_km']} किलोमीटर, लगभग {hrs} घंटे। ",
                    f"{trip['from']} to {trip['to']}: safest route is via {r['via']}, {r['distance_km']} km, about {hrs} hours. ")
            if r["dense_fog_km_if_leaving_as_planned"] > 0:
                out += T(f"अभी निकलने पर लगभग {r['dense_fog_km_if_leaving_as_planned']} किलोमीटर घना कोहरा मिलेगा। बेहतर है {r['best_departure']} पर निकलें। ",
                         f"Leaving now, you'd hit about {r['dense_fog_km_if_leaving_as_planned']} km of dense fog. Better to leave at {r['best_departure']}. ")
            else:
                out += T("अभी रास्ते पर घने कोहरे का अनुमान नहीं है। ", "No dense fog is forecast on the way right now. ")
            if (r.get("worst_aqi") or 0) > 200:
                out += T(f"रास्ते में हवा बहुत खराब है (AQI लगभग {r['worst_aqi']})। खिड़कियाँ बंद रखें; बुज़ुर्ग, बच्चे और दिल या सांस के मरीज़ हो सके तो यात्रा टालें। ",
                         f"The air on the way is {r.get('aqi_category') or 'very poor'} (AQI about {r['worst_aqi']}). Keep windows closed; elders, children and heart or lung patients should avoid the trip if they can. ")
            if not short:
                out += T("कोहरे में लो बीम और फॉग लैंप रखें, धीरे चलें, और सड़क पर कभी न रुकें।",
                         "In fog: low beam and fog lamps, drive slowly, and never stop on the road.")
    elif intent == "cold":
        out = T("चलिए आपको गरम करते हैं। घर के अंदर या हवा से बचकर रहें, गीले कपड़े तुरंत बदलें, और कंबल ओढ़ें। सिर, कान, हाथ और पैर ढकें। "
                "गरम मीठा पेय पिएं, शराब बिल्कुल नहीं। बंद कमरे में अंगीठी जलाकर न सोएं। "
                "अगर कंपकंपी रुक जाए, बहुत नींद या उलझन लगे, या होंठ नीले हों, तो तुरंत 112 पर कॉल करें। ",
                "Let's get you warm. Get indoors or out of the wind, change out of any wet clothes, and wrap up in a blanket, "
                "covering your head, ears, hands and feet. Drink something warm and sweet, but no alcohol. Never sleep with "
                "an angithi burning in a closed room. If shivering stops, you feel confused or very sleepy, or your lips turn "
                "blue, call 112 right now. ")
        if lat and lon:
            line = places_line("shelter", 1 if short else 2)
            if line:
                out += T("रात रुकने की जगह चाहिए तो — ", "If you need a warm place for the night: ") + line
            if _in_delhi(lat, lon):
                out += T("दिल्ली में रैन बसेरा हेल्पलाइन 14461 है।", "In Delhi, the shelter helpline is 14461.")
        else:
            out += T("गरम जगह चाहिए तो बताइए आप कहाँ हैं, मैं पास का रैन बसेरा ढूँढ दूँगा।",
                     "If you need a warm place, tell me where you are and I'll find the nearest night shelter.")
            save("shelter")
            return out.strip()
    elif intent in ("shelter", "hospital", "pharmacy", "conditions"):
        if not (lat and lon):
            save(intent)
            if intent == "hospital" and any(w in text.lower() for w in ("fever", "bukhar", "बुखार", "pain", "दर्द")):
                return T("आराम करें और गुनगुना पानी पीते रहें। सांस फूले, होंठ नीले हों, सीने में दर्द हो, या तेज़ बुखार 3 दिन से ज़्यादा रहे तो तुरंत 112 पर कॉल करें। ",
                         "Rest and keep drinking warm water. If breathing gets hard, lips turn blue, there's chest pain, or high fever lasts over 3 days, call 112 now. ") + ask_loc
            return ask_loc
        if intent == "shelter":
            line = places_line("shelter", 2 if short else 3)
            out = line or T("पास में कोई रैन बसेरा नहीं मिला। नज़दीकी पुलिस स्टेशन या अस्पताल जाइए, वहां से मदद मिलेगी। ",
                            "I couldn't find a night shelter nearby. Go to the nearest police station or hospital for help. ")
            if not line:
                out += places_line("police", 1)
            if _in_delhi(lat, lon):
                out += T("दिल्ली में रैन बसेरे के लिए DUSIB हेल्पलाइन 14461 पर कॉल करें। ",
                         "In Delhi, call the DUSIB shelter helpline 14461. ")
            out += T("सिर, कान और पैर ढक कर रखें, और गरम पानी पीते रहें।",
                     "Keep your head, ears and feet covered, and keep drinking warm water.")
        elif intent in ("hospital", "pharmacy"):
            out = places_line(intent, 1 if short else 3) or T("10 किलोमीटर में कुछ नहीं मिला। ", "Nothing found within 10 km. ")
            if any(w in text.lower() for w in ("fever", "bukhar", "बुखार", "cough", "khansi", "खांसी", "flu")):
                out += T("आराम करें और गुनगुना पानी पीते रहें। सांस फूले, होंठ नीले हों, या तेज़ बुखार 3 दिन से ज़्यादा रहे तो तुरंत अस्पताल जाएं।",
                         "Rest and keep drinking warm water. If breathing is hard, lips turn blue, or high fever lasts over 3 days, go to hospital now.")
        else:
            c = run_tool("winter_conditions", {"lat": lat, "lon": lon}, ctx)
            if "error" in c:
                out = T("अभी मौसम की जानकारी नहीं मिल पाई।", "I couldn't get the weather right now.")
            else:
                out = T(f"अभी तापमान {c['temperature_now_c']}°C है, अगले 24 घंटे में {c['lowest_next_24h_c']}°C तक जाएगा। "
                        f"विज़िबिलिटी {c['visibility_now_m']} मीटर। हवा की गुणवत्ता AQI लगभग {c['aqi_now_estimated']} ({c['aqi_now_category']})। ",
                        f"It's {c['temperature_now_c']}°C now, dropping to {c['lowest_next_24h_c']}°C in the next 24 hours. "
                        f"Visibility {c['visibility_now_m']} m. Air quality AQI about {c['aqi_now_estimated']} ({c['aqi_now_category']}). ")
                if c.get("dense_fog_hours_next_24h"):
                    out += T("घना कोहरा इन समय पर: " + ", ".join(c["dense_fog_hours_next_24h"][:4]) + "। ",
                             "Dense fog expected at: " + ", ".join(c["dense_fog_hours_next_24h"][:4]) + ". ")
                if (c.get("aqi_now_estimated") or 0) > 200:
                    out += T("बाहर कम निकलें, और निकलें तो N95 मास्क पहनें।", "Limit time outside; wear an N95 mask if you go out.")
    elif _DISTRESS_RE.search(text):
        # Something is wrong but we can't tell what: never answer with a menu.
        out = T("मुझे अफ़सोस है कि आप परेशानी में हैं। मैं आपके साथ हूँ। अगर कोई घायल है, बहुत दर्द है, या खतरा है, तो अभी 112 पर कॉल करें। ",
                "I'm sorry you're going through this. I'm here with you. If anyone is hurt, in bad pain, or in danger, call 112 right now. ")
        if profile:
            al = ctx.get("alert") or run_tool("trigger_emergency", {"reason": "caller in distress: " + text[:60]}, ctx)
            if al.get("started"):
                out += T("मैंने आपके परिवार को खबर कर दी है। ", "I've alerted your family. ")
        if lat and lon:
            out += places_line("hospital", 1)
            out += T("बताइए क्या हुआ है, ताकि मैं सही मदद ढूँढ सकूँ।", "Tell me what happened so I can find the right help.")
        else:
            out += T("आप कहाँ हैं और क्या हुआ है? मैं पास का अस्पताल या गरम आश्रय ढूँढ सकता हूँ।",
                     "Where are you, and what happened? I can find the nearest hospital or a warm shelter.")
    else:
        words = _re.findall(r"[\w\u0900-\u097F]+", text)
        greeting = len(words) <= 4 and any(w.lower() in _GREET for w in words)
        # Amazon Comprehend: notice fear or despair even when no keyword matched ("I'm scared", "I can't take this anymore")
        sad = 0.0 if (greeting or ctx.get("place_now")) else ai_distress(text, hindi=hi)
        if sad >= 0.75:
            ctx["ai"] = {**(ctx.get("ai") or {}), "feeling": "distress noticed"}
            out = T("मैं समझ सकता हूँ कि अभी बहुत मुश्किल लग रहा है, और अच्छा किया कि आपने बताया। आप अकेले नहीं हैं। "
                    "अगर आपको खुद को नुकसान पहुँचाने का ख्याल आ रहा है या आप खतरे में हैं, तो अभी 112 पर कॉल करें, "
                    "या Tele-MANAS 14416 पर (मुफ़्त, 24 घंटे) किसी से बात करें। बताइए अभी क्या हो रहा है: ठंड, तबीयत, रात रुकने की जगह, या आप अकेले हैं?",
                    "I can hear that things feel really hard right now, and I'm glad you told me. You are not alone. "
                    "If you might hurt yourself or you're in danger, call 112 now, or call Tele-MANAS on 14416 (free, 24x7) to talk to someone. "
                    "Tell me what's happening: are you cold, unwell, without a safe place tonight, or alone?")
            if profile:
                out += T(" आप चाहें तो मैं आपके परिवार को खबर कर दूँ, बस बोलिए 'परिवार को बुलाओ'।",
                         " If you want, I can alert your family. Just say 'call my family'.")
        elif lat and lon and ctx.get("place_now") and not state.get("pending"):
            label = (ctx.get("location") or {}).get("label") or ""
            out = T(f"ठीक है, {label}। ", f"Got it, {label}. ")
            out += T("बताइए क्या मदद चाहिए: ठंड, बीमारी, रैन बसेरा, अस्पताल, या सफर?",
                     "What do you need: help with cold, illness, a night shelter, a hospital, or travel?")
        elif greeting:
            out += T("मैं ठंड, कोहरा, प्रदूषण, बुखार, अंगीठी की सुरक्षा, रैन बसेरा, अस्पताल और सुरक्षित सफर में मदद कर सकता हूँ। बताइए क्या चाहिए?",
                     "I can help with cold, fog, pollution, fever, safe heating, night shelters, hospitals and safe travel. What do you need?")
        else:
            miss_now[0] = int(state.get("miss") or 0) + 1
            if miss_now[0] == 1:
                out = T("माफ़ कीजिए, मैं ठीक से समझ नहीं पाया। क्या आप दूसरे शब्दों में बता सकते हैं? जैसे 'बहुत ठंड लग रही है' या 'पास का अस्पताल'। इमरजेंसी हो तो 112 पर कॉल करें।",
                        "Sorry, I didn't quite understand. Could you say it another way? For example 'I feel very cold' or 'nearest hospital'. If it's an emergency, call 112.")
            else:
                out = T("मैं अब भी समझ नहीं पा रहा, और मैं कोई ज़रूरी बात छोड़ना नहीं चाहता। अगर आप या पास में कोई बीमार है या खतरे में है, तो अभी 112 पर कॉल करें। "
                        "वरना बस एक शब्द बोलिए: अस्पताल, रैन बसेरा, ठंड, कोहरा, या दवा।",
                        "I'm still not sure what you need, and I don't want to miss something important. If you or someone near you is unwell or in danger, "
                        "please call 112 now. Otherwise just say one word: hospital, shelter, cold, fog, or medicine.")
        if not (lat and lon) and (greeting or ctx.get("place_now")):
            out += " " + ask_loc
    save(None)
    if profile and profile.get("name") and not load_memory(session_id):
        out = T(f"नमस्ते {profile['name']} जी। ", f"Hello {profile['name']}. ") + out
    return out.strip()


# ------------------------------------------------------------------ call summary for the family
def _log_call(profile, session_id, user_text, reply, ctx):
    """A few short lines per call on the family dashboard (the caller is told about this)."""
    now, key = int(time.time()), "CALL#" + session_id[:40]
    item = get_item("USER#" + profile["owner"], key) or {
        "pk": "USER#" + profile["owner"], "sk": key, "name": profile.get("name"), "started": now, "lines": []}
    trip = ctx.get("trip") or {}
    if ctx.get("alert", {}).get("started"):
        did = "🚨 Emergency alert sent to family"
    elif trip.get("routes"):
        r = trip["routes"][0]
        did = (f"🚗 {trip.get('from')} → {trip.get('to')}: "
               + (f"advised leaving {r['best_departure']} (fog/smog)" if r.get("dense_fog_km_if_leaving_as_planned")
                  else "no thick fog expected")
               + (f", air {r.get('aqi_category')}" if (r.get("worst_aqi") or 0) > 200 else ""))
    elif ctx.get("places"):
        p = ctx["places"][0]
        did = f"📍 Told nearest: {p.get('name')} ({p.get('distance_km')} km)"
    else:
        did = "💬 " + reply[:110] + ("…" if len(reply) > 110 else "")
    item["lines"] = (item.get("lines") or [])[-5:] + [{"said": user_text[:120], "did": did}]
    item["updated"] = now
    item["alert"] = bool(item.get("alert")) or bool(ctx.get("alert", {}).get("started"))
    item["ttl"] = now + 14 * 86400
    put_item(item)


# ------------------------------------------------------------------ main entry
def ask(user_text, session_id, lang="auto", mode="chat", caller_phone=None, lat=None, lon=None, api_url=""):
    """Answer one message. Returns reply text plus extras (places, trip, alert)."""
    profile = lookup_caller(caller_phone)
    ctx = {"profile": profile, "user_text": user_text, "api_url": api_url}

    if lang in LANG_NAMES:
        lang_name = LANG_NAMES[lang]
    else:  # typed chat: answer in the language and script the person actually wrote
        lang_name = _lang_of_text(user_text)

    style = ("This is a PHONE CALL: answer in 2-4 short spoken sentences (max 70 words), "
             "no lists, no symbols, no markdown, say numbers simply." if mode == "voice" else
             "This is a web chat: keep it short (max 120 words); short bullet points are okay.")

    if profile:
        caller_line = (f"REGISTERED caller: {profile.get('name')}, age {profile.get('age', '?')}, "
                       f"conditions: {profile.get('conditions') or 'none given'}. "
                       f"Home: {profile.get('address')}. Greet them by name. "
                       f"Emergency contacts are saved, so you CAN call trigger_emergency.")
        if profile.get("lat"):
            lat, lon = lat or profile["lat"], lon or profile["lon"]
    else:
        caller_line = "Unknown caller (stranger). Help fully. Do not ask for personal details beyond location."

    if lat and lon:
        location_line = f"Caller location is known: lat {lat}, lon {lon}. Use it directly."
    else:
        location_line = "Caller location is NOT known yet."

    system = SYSTEM_PROMPT.format(
        lang_name=lang_name, style=style, location_line=location_line, caller_line=caller_line,
        today=dt.datetime.now(tools.IST).strftime("%A %d %B %Y, %I:%M %p"))

    history = load_memory(session_id)
    messages = history + [{"role": "user", "content": [{"text": user_text}]}]

    # Deterministic safety net: registered caller + danger words -> alert now
    if profile and has_danger_words(user_text):
        ctx["alert"] = start_escalation(profile, "danger words: " + user_text[:80], user_text, api_url)

    global _bedrock_off_until
    reply = ""
    t_start = time.time()
    # Life-or-death words go straight to the tested helpline engine (caring reply, 112, Tele-MANAS 14416,
    # family alert), never to a chat model that might phrase it badly.
    crisis = bool(_CRISIS_STRICT.search(user_text or ""))
    for _ in range(MAX_ROUNDS):
        try:
            left = LLM_BUDGET_S - (time.time() - t_start)
            if crisis:
                raise LookupError("crisis: helpline engine answers")
            if gemini_ready():
                if left < 3:
                    raise TimeoutError("gemini too slow this time")
                res = gemini_converse(system, messages, 400 if mode == "voice" else 600, timeout=left)
                ctx["ai"] = {**(ctx.get("ai") or {}), "model": "Google Gemini"}
            else:
                if not USE_BEDROCK or time.time() < _bedrock_off_until:
                    raise LookupError("bedrock off")
                res = bedrock.converse(
                    modelId=MODEL_ID, system=[{"text": system}], messages=messages,
                    toolConfig={"tools": TOOL_SPECS},
                    inferenceConfig={"maxTokens": 400 if mode == "voice" else 600, "temperature": 0.3},
                )
        except Exception as e:  # chat model not available -> helpline engine, never a dead line
            ctx["ai"] = {k: v for k, v in (ctx.get("ai") or {}).items() if k != "model"}
            if not isinstance(e, LookupError):
                print("chat model unavailable, using the helpline engine:", repr(e)[:200])
            if any(s in str(e) for s in ("not allowed", "AccessDenied", "not authorized", "being verified")):
                _bedrock_off_until = time.time() + BEDROCK_RETRY_S
            # Amazon Translate: understand Tamil, Telugu, Bengali, Marathi... and answer back in the same language
            text_in, src = ai_understand(user_text, lang)
            if src:
                ctx["ai"] = {**(ctx.get("ai") or {}), "translated_from": AI_LANGS[src][0]}
            reply = backup_reply(text_in, session_id, "en-IN" if src else lang, mode, profile, lat, lon, ctx)
            if src:
                reply = ai_to_language(reply, src)
            break
        out = res["output"]["message"]
        messages.append(out)
        tool_uses = [c["toolUse"] for c in out["content"] if "toolUse" in c]
        if not tool_uses:
            reply = " ".join(c.get("text", "") for c in out["content"] if "text" in c).strip()
            break
        results = []
        for tu in tool_uses:
            result = run_tool(tu["name"], tu.get("input", {}), ctx)
            results.append({"toolResult": {"toolUseId": tu["toolUseId"],
                                           "content": [{"json": json.loads(json.dumps(result, default=str))}]}})
        messages.append({"role": "user", "content": results})
    if not reply:
        reply = "Maaf kijiye, abhi jawab nahi de paa raha. Emergency ho to 112 par call karein."

    # Remove model "thinking" tags if any slipped through
    import re
    reply = re.sub(r"<thinking>.*?</thinking>", "", reply, flags=re.S).strip()

    # Save only plain text turns (cheaper memory, no big tool payloads)
    save_memory(session_id, history + [
        {"role": "user", "content": [{"text": user_text}]},
        {"role": "assistant", "content": [{"text": reply}]},
    ])

    if profile:
        try:
            _log_call(profile, session_id, user_text, reply, ctx)
        except Exception as e:  # a summary must never break the call
            print("call log failed", e)

    return {
        "reply": reply,
        "caller": {"registered": bool(profile), "name": profile.get("name") if profile else None},
        "alert": ctx.get("alert"),
        "places": ctx.get("places", [])[:6],
        "trip": ctx.get("trip"),
        "ai": ctx.get("ai"),
        "location": ctx.get("location") or ({"lat": lat, "lon": lon} if lat and lon else None),
    }
