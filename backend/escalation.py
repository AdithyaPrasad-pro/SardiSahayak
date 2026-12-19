"""Emergency escalation steps, run by AWS Step Functions.

The state machine (see template.yaml) does:
  notify contact #1 -> wait 60 s -> anyone responded? -> yes: stop
                                                      -> no: notify contact #2 -> wait 60 s -> ...
  -> if nobody responds: notify everyone again, marked URGENT.

Alerts go by email (Amazon SES). For the hackathon demo, SES is in "sandbox"
mode, so every email address must be verified once (see the README).
Real SMS / automatic phone calls are the production upgrade.
"""
import os
import time
import urllib.parse

import boto3

from common import REGION, get_item, put_item

ses = boto3.client("ses", region_name=REGION)
SENDER = os.environ.get("SENDER_EMAIL", "")
API_URL = os.environ.get("API_URL", "").rstrip("/")


def _profile(alert):
    return get_item("USER#" + alert["owner"], "LOVED#" + alert["loved_id"]) or {}


def _send(contact, alert, profile, urgent=False):
    if not contact.get("email") or not SENDER:
        return False
    who = urllib.parse.quote(contact.get("name", "family"))
    base = (alert.get("api_url") or API_URL).rstrip("/")
    q = f"id={alert['pk'][6:]}&t={alert.get('token', '')}&who={who}"
    link, card = f"{base}/ack?{q}", f"{base}/card?{q}"
    maps = (f"https://www.google.com/maps?q={profile.get('lat')},{profile.get('lon')}"
            if profile.get("lat") else "")
    subject = (("URGENT: still no response - " if urgent else "EMERGENCY: ")
               + f"{profile.get('name', 'Your loved one')} needs help")
    body = (f"Sardi Sahayak alert for {profile.get('name')}\n\n"
            f"They told our helpline: \"{alert.get('transcript') or alert.get('reason')}\"\n"
            f"Phone: {profile.get('phone')}\n"
            f"Address: {profile.get('address')}\n{maps}\n\n"
            f"Please call or go to them now. If it's serious, call 112.\n\n"
            f"Tap here to tell us you're responding (stops further alerts):\n{link}\n\n"
            f"Emergency card to read to 112 (name, address, conditions):\n{card}\n")
    html_body = (f"<h2>{subject}</h2><p>They told our helpline: "
                 f"<i>&ldquo;{alert.get('transcript') or alert.get('reason')}&rdquo;</i></p>"
                 f"<p><b>Phone:</b> {profile.get('phone')}<br><b>Address:</b> {profile.get('address')}"
                 + (f"<br><a href='{maps}'>Open in Maps</a>" if maps else "") +
                 f"</p><p>Please call or go to them now. If it's serious, call <b>112</b>.</p>"
                 f"<p><a href='{link}' style='background:#c62828;color:#fff;padding:12px 18px;"
                 f"border-radius:8px;text-decoration:none'>I'm on it</a> &nbsp; "
                 f"<a href='{card}' style='background:#0b4f8a;color:#fff;padding:12px 18px;"
                 f"border-radius:8px;text-decoration:none'>Card to read to 112</a></p>")
    try:
        ses.send_email(Source=SENDER, Destination={"ToAddresses": [contact["email"]]},
                       Message={"Subject": {"Data": subject},
                                "Body": {"Text": {"Data": body}, "Html": {"Data": html_body}}})
        return True
    except Exception as e:
        print("email failed", contact.get("email"), e)
        return False


def handler(event, context):
    """Step Functions passes {action, alert_id, step}."""
    action = event.get("action")
    alert_id = event["alert_id"]
    alert = get_item("ALERT#" + alert_id, "STATE")
    if not alert:
        return {**event, "acked": True, "has_next": False}

    if action == "check":
        return {**event, "acked": bool(alert.get("acked"))}

    profile = _profile(alert)
    contacts = profile.get("contacts") or []
    step = int(event.get("step", 0))

    if action == "notify":
        if step < len(contacts):
            c = contacts[step]
            sent = _send(c, alert, profile)
            alert["status"] = f"alerted {c.get('name')} ({'email sent' if sent else 'email failed'})"
            alert.setdefault("log", []).append({"t": int(time.time()), "msg": alert["status"]})
            put_item(alert)
        return {**event, "step": step + 1, "has_next": step + 1 < len(contacts)}

    if action == "final":
        for c in contacts:
            _send(c, alert, profile, urgent=True)
        alert["status"] = "no one responded - urgent alert re-sent to everyone"
        alert.setdefault("log", []).append({"t": int(time.time()), "msg": alert["status"]})
        put_item(alert)
        return {**event, "done": True}

    return event
