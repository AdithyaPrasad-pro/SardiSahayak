# Sardi Sahayak: a winter helpline anyone can call, in any language

**Live demo:** https://sardisahayak.d1zkfhuf9j45gh.amplifyapp.com · **Article:** https://builder.aws.com/content/3Nhug59IxSkMSkeRpUJ0wdJWOtY/sardi-sahayak-a-winter-helpline-anyone-can-call-in-any-language

## The problem
Every winter, Indian families face five dangers at once:

1. **Winter illness:** flu, viral fever and pneumonia spread through almost every household.
2. **Smog:** PM2.5 pollution is linked to about **1.72 million deaths a year in India** (Lancet Countdown 2025), and it is worst in North Indian winters.
3. **Cold waves:** they raise heart-attack and stroke risk for older people.
4. **Fog:** the road ministry's *Road Accidents in India 2024* counts **33,955 crashes in fog or mist and 15,115 deaths**.
5. **Unsafe heating:** angithi smoke killed **15 people in Delhi in January 2024 alone** (IANS), and bathroom gas geysers keep causing carbon-monoxide deaths.

The information that could protect people exists, but it is scattered across apps and government PDFs, mostly in
English, and needs a smartphone and the ability to read. **The people most at risk (elderly people living alone,
rural families, daily-wage workers) are exactly the ones who can't use it.**

## Who it's for
- **Anyone with a phone**, including strangers. No app, no login, any language.
- **Elderly people living alone**, whose families live far away.

## What we built
One helpline, two ways in, plus a safety net for families and a way for anyone to help a stranger:

- **📞 Call (simulated in the browser):** a basic keypad phone. You speak, and the helpline answers by voice.
  Amazon Transcribe turns speech into text and detects the language, Amazon Translate handles other Indian languages,
  **Google Gemini** understands the request and calls our tools (forecasts, places, routes), and Amazon Polly speaks it back.
  Life-or-death messages always go to our own tested helpline engine, which also takes over if Gemini is down.
- **🌐 Website:** chat (text or voice, with tap-to-send example questions, and a one-tap "share my location" button
  when someone asks for the nearest place), a **fog & smog forecast map**, a **fog-and-smog-safe route planner**
  (compares routes *and* departure times, suggests safe places to stop), and **nearby help** (night shelters, hospitals,
  pharmacies, police) as a big-print list with directions.
- **😷 Smog counts as fog.** Heavy smog blinds drivers too, so visibility on a route combines fog with smog haze
  (Koschmieder's law: extinction from PM2.5, grown by humidity). A road isn't "safe" just because there's no fog.
- **🧍 Report someone out in the cold:** anyone who sees a person sleeping outside on a freezing night drops a pin with a
  short note. Volunteers and shelter teams see it on the map, get directions, and mark it ✅ helped. No names or photos;
  pins expire after 2 days. This helps people who don't own a phone at all.
- **👴 Family safety net:** a son registers his father's phone number and an emergency chain. When the father calls,
  he's greeted by name. If he says "seene mein dard hai" (chest pain), **AWS Step Functions** emails the son with an
  "I'm on it" button. If nobody responds in **60 seconds**, the neighbour is alerted with the address, and so on.
  - **📋 Read-to-112 card:** every alert links to a big bilingual page with his name, address, landmark, age and exactly
    what he said, so the son can read it straight to the 112 operator in a panic.
  - **🔔 Morning check-in call:** **Amazon EventBridge** wakes the system every minute; at the chosen time the helpline
    rings him ("Sab theek hai? Press 1"). Press 2, or no answer in 2 minutes, and the family chain starts. It can be
    set to ring only on cold mornings.
  - **📝 Call summary:** after each call the family dashboard shows what he said and what the helpline did.
- **♿ Built for elders:** A / A+ / A++ text size, light and dark mode, big buttons, Hindi and English side by side,
  a 🚨 112 button on every page, and it works on cheap Android phones and iPhones.

## How we used AWS
| Service | Why |
|---|---|
| Amazon Transcribe Streaming | Speech-to-text with **automatic language identification** (Hindi, English, Tamil, Bengali, Marathi) |
| Google Gemini API (not AWS) | Chat model that understands the caller and calls our tools; our helpline engine is the fallback |
| Amazon Translate | Tamil, Telugu, Bengali, Marathi, Punjabi, Gujarati, Kannada, Malayalam, Urdu: understood and answered in the same language |
| Amazon Comprehend | Sentiment notices fear or despair that keywords miss, and replies with care (112, Tele-MANAS 14416) |
| Amazon Polly (Kajal, neural) | Natural Hindi / Indian-English voice |
| Amazon Location Service | Geocoding, nearby places, routes with alternatives, map tiles (Indian political view) |
| AWS Step Functions | The 60-second escalation chain: a real workflow, not a cron hack |
| Amazon SES | Alert emails with a one-tap acknowledgement link |
| Amazon Cognito | Family login |
| DynamoDB (TTL) | Profiles, short conversation memory, cache; old data deletes itself |
| Amazon EventBridge | Runs the morning check-in calls on a schedule |
| Lambda + API Gateway + Amplify | Serverless backend and hosting |

## Design decisions
- **Voice-first and language-agnostic**, because the people most at risk may not read.
- **Prevention, not emergency:** "Before it becomes a 112 call." The helpline always sends real emergencies to 112.
- **Strangers get full help without registering.** Location is asked in words ("Aap kahaan se bol rahe hain?").
- **Human in the loop:** the helpline never acts on its own for serious things. It alerts people, and a person decides.
- **Safety:** it never diagnoses or names medicines, and danger signs always get "call 112". A keyword safety net triggers family alerts even if the model forgets.
- **Privacy:** strangers' details aren't stored. Conversation memory expires in 6 hours. Only family-entered details are kept.
- **Cost:** serverless, a free-tier chat model with our own engine as backup, caching, rate limits and a one-switch kill-switch.

## Honest limits
- The phone line is **simulated** in the browser. Next step: **Amazon Connect** for a real number, and **Nova 2 Sonic** for natural speech-to-speech.
- Polly speaks only Hindi and Indian English. Other languages are understood and answered, and spoken by the device's voice.
- Weather, fog and AQI are **forecast models**, not live sensors. AQI is estimated from PM2.5.
- **Chat model on a free tier:** Gemini's free tier may use messages to improve Google's products; a real launch would use a paid tier or Amazon Bedrock.
- Cold reports are public and unverified, so they are rate-limited and expire after 2 days.
- Alerts are email in the demo. Production would use SMS (needs India DLT registration) or automatic calls.
- No public live data exists for free shelter beds, so we show the nearest shelters, not availability.

## What broke / what we learned
- **We planned a generative model on Amazon Bedrock, but couldn't get access** on our account. Instead of stopping, we
  built our own **helpline engine**: it spots a crisis ("I'm about to die"), danger signs, requests to call family or 112,
  trips, places and the cold, keeps short memory of the call, and never repeats the same "I didn't understand". Then we
  made it smarter with **Amazon Translate** (a Tamil or Bengali caller is understood and answered in their own language)
  and **Amazon Comprehend** ("I can't take this anymore" gets a caring reply even though no keyword matched). For an
  emergency line this turned out to be a strength: its answers are predictable and it never invents medical advice.
  Lesson: an emergency helpline must never go silent. Late on the last night we plugged in **Google Gemini** as the chat
  model, on top of the engine: Gemini handles normal conversation and tools, while crisis messages and any Gemini
  failure still go to the engine. Our first Gemini test pasted Hindi phrases into English answers and skipped the route
  check, so we tightened its instructions and kept the safety-critical path deterministic.
- **"I'm about to die" was routed to Diu.** Our first place-finder treated words as town names. We added crisis
  detection first and only parse places when travel words are present.
- **Shelter search found restaurants** called "Rain Forest". We filter results by shelter words (rain basera, ashray, homeless…).
- **Phones block sound and the mic** until the user taps. We unlock audio on every tap, fall back to the phone's own
  voice when needed, use tap-to-talk instead of hold-to-talk, and show browser-specific steps when the mic or location is blocked.
- **Smog is fog's twin on the road.** We first scored routes by fog alone, then added smog haze to visibility.

## What's next
A generative model on Amazon Bedrock for open-ended conversation, a real phone number (Amazon Connect + Nova 2 Sonic),
WhatsApp (AWS End User Messaging Social), SMS alerts after DLT registration, sharing cold reports directly with city
shelter boards, and official outbreak reports (IDSP PDFs read with Textract) on the map.

## Team
Built by **Adithya Prasad**, **Shradha Shivraj** and **Abhay K V** for WeMakeDevs Winter Hacks (Bharat Builds Tour, with AWS Builder Center).

## Credits and tools used
Google Gemini API, Open-Meteo, MapLibre GL JS, amazon-cognito-identity-js, Mukta font. AI coding tools: Claude (Anthropic).

## Sources
- Lancet Countdown on Health and Climate Change, 2025 report (PM2.5 deaths in India)
- Ministry of Road Transport & Highways, *Road Accidents in India 2024* (fog/mist crashes)
- IANS, 30 Jan 2024: "Deadly winter: 15 died in Jan after inhaling angithi smoke in Delhi"
- The Tribune, "Beware of gas geysers" (gas-geyser CO deaths)
- Delhi Urban Shelter Improvement Board (DUSIB), toll-free 14461
