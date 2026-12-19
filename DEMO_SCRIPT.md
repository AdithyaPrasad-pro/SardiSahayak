# Demo video script (2:50, under 3 minutes)

Record on your **phone** (screen recording, sound on) at **https://sardisahayak.d1zkfhuf9j45gh.amplifyapp.com**.
Record each part separately and join them. Do one practice run first.

**Before recording**
- On the Family page, register "Dadaji" with his phone number, a landmark, and two emergency contacts whose emails
  you can open (both verified in SES).
- Open the son's and neighbour's inboxes in another tab.
- Clear old test reports from the map.

---

**0:00–0:20 · The problem** (Home page, scroll slowly)
"Every winter in India, fog, smog, cold waves, winter illness and unsafe heaters kill thousands. The help exists,
but it's in English apps and government PDFs. The people most at risk, an elderly man living alone or someone
sleeping on the street, can't use any of it. This is Sardi Sahayak, a winter helpline anyone can call."

**0:20–0:50 · A stranger calls** (Call page)
Press the green button. Tap the orange button and say: *"Mujhe bahut thand lag rahi hai."*
It answers out loud with how to warm up and the warning signs.
Then go to **Chat** and type in Tamil: *"எனக்கு காய்ச்சல் இருக்கிறது, என்ன செய்வது?"* → it answers in Tamil, tagged
"🌐 Amazon Translate" (ask a friend to say it on the call for extra effect). Tap **"Nearest night shelter near me"**, tap **📍 Share my current location** → shelters appear.
Say: "No app, no login, no reading, any language. Just talk."

**0:50–1:15 · Fog and smog on the road** (Map page)
Type Delhi → Agra, tap **Check fog on my route**. Show the red stretches, the smog banner and the best time to leave.
Say: "It checks fog and smog along the road, because in heavy smog you can't see either, and tells you when it's safer to leave."

**1:15–2:10 · The family safety net** (Call page, then the email inbox, then Family page)
Call from Dadaji's number → *"Namaste Dadaji!"* Say: *"Seene mein dard ho raha hai."* → red banner.
Show the son's email arriving. Open **📋 Card to read to 112**: big name, address, landmark and what he said.
Cut ahead: the neighbour's email arrives 60 seconds later. Tap **"I'm on it"** → the dashboard shows who's responding,
plus the **call summary**.
Then tap **🔔 Ring check-in now** and show the Call page ringing: "Sab theek hai? Press 1."
Say: "Step Functions escalates automatically, every morning EventBridge rings him to check in, and a human always decides."

**2:10–2:35 · Help a stranger** (Home → "Saw someone out in the cold?")
Type "old man, no blanket, bus stop", tap **Report**. A pin pulses on the map. Tap **✅ Mark helped**:
"Taken to rain basera" → it turns green.
Say: "Anyone can help someone who doesn't even own a phone."

**2:35–2:50 · How it's built + close** (architecture slide or the README table)
"Amazon Transcribe, Translate, Comprehend, Polly, Location Service, Step Functions, EventBridge, SES, Cognito, DynamoDB, Lambda and Amplify.
Serverless, and it costs almost nothing when idle. Sardi Sahayak: five winter dangers, one call, any language."

---

**Say honestly on screen:** the phone call is simulated in the browser (Amazon Connect would give it a real number),
and the chat model is Google Gemini, with our own helpline engine handling crisis messages and taking over if Gemini fails.

**Tips:** speak clearly for 3+ seconds before tapping send, keep the phone on A+ text size so text is readable in the
video, and use light mode if you're recording in daylight.
