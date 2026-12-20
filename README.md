<p align="center"><img src="docs/logo-512.png" width="120" alt="Sardi Sahayak logo"></p>

# Sardi Sahayak (सर्दी सहायक)

**Five winter dangers. One phone call. Any language.**

A free winter helpline for India, built on AWS (Amazon Transcribe, Translate, Comprehend, Polly, Location Service,
Step Functions and more) with Google Gemini as its chat model. Anyone, including a stranger on a basic phone, can speak to it in Hindi,
English or their own language and get help with winter illness, smog, cold waves, fog and unsafe heating,
plus the nearest night shelter, hospital or pharmacy. For elderly people living alone, families can add a
safety net: if the person mentions danger signs, family is alerted instantly, and a neighbour is alerted if
nobody responds within 60 seconds.

**Live site:** https://sardisahayak.d1zkfhuf9j45gh.amplifyapp.com
**Write-up:** https://builder.aws.com/content/3Nhug59IxSkMSkeRpUJ0wdJWOtY/sardi-sahayak-a-winter-helpline-anyone-can-call-in-any-language
**Team:** Adithya Prasad, Shradha Shivraj and Abhay K V (WeMakeDevs Winter Hacks)

> Not an emergency service. It helps **before** something becomes a 112 call, and tells people to call 112 when it does.

**🌐 Live demo:** https://sardisahayak.d1zkfhuf9j45gh.amplifyapp.com (works on phones and laptops)
**Demo video:** https://youtu.be/KZB5JLIdRy4


## Features
- 📞 **Call the helpline** (simulated basic phone): tap to talk in Hindi, English or your own language; it answers out loud.
- 💬 **Chat** by text or voice, with tap-to-send example questions grouped by service. If you ask for a nearby place
  without a location, it offers a one-tap **📍 Share my current location** button.
- 🏠 **Night shelters, hospitals, pharmacies, police** near you, on a map and as a big-print list with directions.
- 🌫️ **Fog + 😷 smog aware routes:** compares roads *and departure times*. Smog haze counts as low visibility
  (Koschmieder: extinction from fog visibility + PM2.5 × humidity growth), so "red" means you really can't see.
- 🧍 **Report someone out in the cold:** drop a pin for a person sleeping outside; volunteers see it and mark it ✅ helped.
- 👨‍👩‍👧 **Family safety net** for an elder living alone:
  - danger words (chest pain, can't breathe, "about to die") → family emailed at once → neighbour after 60 s if nobody responds
  - **📋 Read-to-112 card:** a big bilingual page with name, address, landmark and what was said, to read to the 112 operator
  - **🔔 Morning check-in call:** the helpline rings them every morning (or only on cold days); no answer → family alerted
  - **Call summary:** after every call the family sees what was said and what the helpline did
- ♿ **Elder-friendly:** A / A+ / A++ text sizes, ☀️/🌙 light and dark mode, big buttons, Hindi + English everywhere, 🚨 112 always one tap away.

---

## What's inside

```
sardi-sahayak/
├── template.yaml        # all AWS resources (AWS SAM)
├── deploy.sh            # one-command deploy from AWS CloudShell
├── backend/
│   ├── api.py           # HTTP routes (chat, voice, map, family, alerts, 112 card, check-ins, cold reports)
│   ├── brain.py         # the brain: Gemini chat model + tools, our helpline engine (fallback + crisis), safety rules
│   ├── tools.py         # weather/fog/AQI, places, fog-safe routes, map grid
│   ├── voice.py         # Transcribe (ears, language detection) + Polly (voice)
│   ├── escalation.py    # emergency chain steps (run by Step Functions)
│   ├── common.py        # DynamoDB, cache, rate limits, helpers
│   └── shelters.json    # official night-shelter list (you fill this in)
├── frontend/            # the website (plain HTML/JS, no build step)
│   ├── index.html       # home
│   ├── call.html        # phone-call simulator (basic keypad phone)
│   ├── chat.html        # web chat (text or voice)
│   ├── map.html         # fog & smog map, fog-safe routes, nearby help
│   └── family.html      # login, register loved ones, alerts dashboard
└── tests/test_local.py  # offline tests (no AWS needed, costs nothing)
```

## How it works (in plain words)

```
 📞 Call simulator ─┐                          ┌─► Open-Meteo: cold, fog (visibility), smog (PM2.5)
                    ├─► API Gateway ─► Lambda ─┤─► Amazon Location: places, geocoding, routes
 🌐 Web chat / map ─┘        │                 └─► DynamoDB: profiles, memory, cache
                             │
             voice:  Transcribe (speech → text) → Gemini + tools (or our helpline engine) → Polly (text → speech)
             danger: Step Functions → email son → wait 60 s → email neighbour → ...
```

| Part | AWS service | What it does |
|---|---|---|
| Ears | **Amazon Transcribe** (streaming) | Turns speech into text and **detects the language** automatically: Hindi, English, Tamil, Bengali, Marathi, Malayalam, Telugu, Kannada |
| Brain | **Google Gemini** (3.5 Flash-Lite, via its API) + our **helpline engine** (on AWS Lambda) | Gemini understands the caller in their own language and calls our tools (forecasts, places, fog-safe routes, family alert). Life-or-death messages ("I'm about to die") always go to our tested helpline engine instead, and so does everything if Gemini is slow, over its free limit or down, so the line never goes silent |
| Languages | **Amazon Translate** | Understands Tamil, Telugu, Bengali, Marathi, Punjabi, Gujarati, Kannada, Malayalam and Urdu, and answers back in the same language |
| Feelings | **Amazon Comprehend** | Sentiment (English and Hindi) notices fear or despair that no keyword caught, and replies with care plus 112 / Tele-MANAS 14416; also tells Marathi from Hindi |
| Voice | **Amazon Polly** (Kajal, neural) | Speaks Hindi and Indian English. Other languages use the device's voice |
| Maps & places | **Amazon Location Service** | Geocoding, nearby hospitals/pharmacies/shelters, routes, map tiles |
| Emergency chain | **AWS Step Functions** | Alert family → wait 60 s → alert neighbour → final urgent alert |
| Alerts | **Amazon SES** | Emails with an "I'm on it" button |
| Login | **Amazon Cognito** | Family accounts |
| Data | **Amazon DynamoDB** | Profiles, conversation memory, cache (auto-expires with TTL) |
| Backend | **AWS Lambda + API Gateway** | Serverless: costs ~nothing when idle |
| Morning check-ins | **Amazon EventBridge** | Wakes the API once a minute to ring anyone whose check-in is due |
| Website | **AWS Amplify Hosting** | The live link for judges |

### The helpline's tools
1. `geocode_place`: "Barabanki" or "Kashmere Gate bus adda" → a map point
2. `winter_conditions`: cold-wave status, visibility (fog), estimated Indian AQI, next 24 h
3. `find_nearby`: hospital / pharmacy / night shelter / police / fuel / food
4. `plan_safe_trip`: compares routes **and departure times** by forecast fog, suggests safe stops
5. `trigger_emergency`: only for registered callers; starts the alert chain

### Safety rules
- Never diagnoses, never names medicines or doses
- Danger signs → "call 112 now" + nearest hospital
- Registered callers → family alerted the moment danger words are heard
- Strangers → never pretends to alert anyone
- Weather is labelled as forecast; it never invents shelter bed availability

---

## Deploy (about 15 minutes, needs a laptop)

You'll use **AWS CloudShell**, a terminal inside the AWS website. Nothing to install.

### 0. Before you start (once)
1. Log in to the AWS Console. Switch the region (top right) to **US East (N. Virginia) us-east-1**.
2. **Set a budget alert:** Billing → Budgets → Create budget → *Monthly cost budget* → $10 → your email.

### 1. Upload the project
1. Open **CloudShell** (the `>_` icon at the top of the console).
2. Click **Actions → Upload file** and upload `sardi-sahayak.zip`.
3. Run:
   ```bash
   unzip -o sardi-sahayak.zip && cd sardi-sahayak
   ```

### 2. (Optional, free) run the offline tests
```bash
pip3 install -q boto3 amazon-transcribe && python3 tests/test_local.py
```
You should see `ALL PASSED`.

### 3. Deploy
```bash
bash deploy.sh your-email@example.com
```
This email is the **sender** of emergency alerts. AWS emails you a verification link. Click it.

At the end, you'll see your **website link** (`https://main.xxxx.amplifyapp.com`).

### 4. Verify the emergency-contact emails (SES sandbox)
New AWS accounts can only email **verified** addresses. For each contact you'll use in the demo:
```bash
aws ses verify-email-identity --email-address son@example.com
aws ses verify-email-identity --email-address neighbour@example.com
```
Each person clicks the link in their inbox once.

### 5. Add real night shelters (recommended for the demo)
Open `backend/shelters.json` and add a few real shelters from the official list for your demo city
(e.g. Delhi's DUSIB directory). Each needs `name`, `address`, `lat`, `lon`. Then run `bash deploy.sh ...` again.
**Don't add made-up shelters.** Live search through Amazon Location is used as a backup.

### Updating after changes
Just run `bash deploy.sh your-email@example.com` again.

---

## Test checklist (do this before recording)

- [ ] **Home page** opens from the Amplify link
- [ ] **Call → Unknown number →** "Raat ko sone ki jagah chahiye, Kashmere Gate Delhi" → nearest shelter, spoken in Hindi
- [ ] **Call → language Auto →** speak English, then Tamil/Bengali → detected language shown, reply in that language
- [ ] **Chat →** "Is it safe to drive Delhi to Agra tonight?" → route table + best time to leave
- [ ] **Map →** fog/smog squares appear, the slider changes them, route planner draws red/yellow fog stretches
- [ ] **Map → 🏥 / 💊 / 🏠** chips show pins
- [ ] **Family →** create account → add "Dadaji" with his phone + 2 contacts (verified emails)
- [ ] **Call → "A registered number…" →** Dadaji's number → greeted by name
- [ ] Say "Seene mein dard ho raha hai" → red banner → son's email arrives → wait 60 s → neighbour's email arrives
- [ ] Tap "I'm on it" in an email → Family dashboard shows who responded, no more emails

If something fails, open **CloudWatch → Log groups → /aws/lambda/sardi-sahayak-ApiFunction...** and read the latest error.

---

## Cost safety

- Serverless only: Lambda, API Gateway, DynamoDB on-demand, Step Functions. **No always-on servers.**
- No generative model in the loop, so each answer costs a fraction of a cent.
- Weather/places results are cached (30 min to 7 days) in DynamoDB.
- Rate limit: 15 messages per minute per IP (`RateLimitPerMin` parameter).
- **Kill switch:** switch the helpline off instantly:
  ```bash
  sam deploy --template-file template.yaml --stack-name sardi-sahayak --resolve-s3 \
    --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND \
    --parameter-overrides SenderEmail=you@example.com AiEnabled=false
  ```
- **After the hackathon:** delete everything:
  ```bash
  aws cloudformation delete-stack --stack-name sardi-sahayak
  aws amplify delete-app --app-id $(aws amplify list-apps --query "apps[?name=='sardi-sahayak'].appId|[0]" --output text)
  ```
- Expected cost for the whole hackathon: a few dollars of your credits.

## Honest limits
- **Phone line is simulated in the browser.** The same backend can plug into **Amazon Connect** for a real
  number (and **Amazon Nova 2 Sonic** for natural speech-to-speech). Not done yet.
- **Voice output:** Polly speaks Hindi and Indian English. Other languages are understood and answered,
  and spoken by the device's built-in voice.
- **Location on a real basic-phone call** can't be detected automatically, so the helpline asks. The web version uses GPS with permission.
- **Weather, fog and AQI are forecasts** (Open-Meteo models), not live sensors. AQI is estimated from PM2.5.
- **Alerts are email** (SES sandbox). Production: SMS (needs Indian DLT registration) or automatic calls via Connect.
- **Shelter data** must come from official lists; there's no public live bed-availability data.
- **Chat model:** Google Gemini on Google's free tier, where Google may use messages to improve its products. For a
  real launch we'd use a paid tier or Amazon Bedrock (wired in via `UseBedrock`, but switched off: we couldn't get
  Bedrock access on our hackathon account). The Gemini key is set by hand in the Lambda console, never in code.

## Credits
- **Google Gemini API** (chat model) · **Open-Meteo** (weather, fog and air-quality forecasts) · **MapLibre GL JS** (map)
  · **amazon-cognito-identity-js** (login) · Mukta font (Google Fonts)
- **AI coding tools:** built with help from Claude (Anthropic).
- **Cold reports** are public and unverified (no login, so anyone can help). They expire after 2 days and are rate-limited.
