"""Shared helpers: DynamoDB table, cache, HTTP, JSON responses, rate limiting.

Everything here is small and cheap on purpose:
- one DynamoDB table (on-demand billing, items expire automatically via TTL)
- a cache so we don't call the same weather API again within 30 minutes
"""
import json
import os
import time
import math
import urllib.request
import urllib.parse
from decimal import Decimal

import boto3

REGION = os.environ.get("AWS_REGION", "us-east-1")
TABLE_NAME = os.environ.get("TABLE_NAME", "SardiTable")

_ddb = boto3.resource("dynamodb", region_name=REGION)
table = _ddb.Table(TABLE_NAME)


# ---------- JSON helpers ----------
def _to_ddb(obj):
    """DynamoDB can't store floats, so convert them to Decimal."""
    return json.loads(json.dumps(obj), parse_float=Decimal)


def _from_ddb(obj):
    if isinstance(obj, list):
        return [_from_ddb(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _from_ddb(v) for k, v in obj.items()}
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    return obj


def put_item(item):
    table.put_item(Item=_to_ddb(item))


def get_item(pk, sk):
    res = table.get_item(Key={"pk": pk, "sk": sk})
    item = res.get("Item")
    return _from_ddb(item) if item else None


def query_pk(pk):
    from boto3.dynamodb.conditions import Key
    res = table.query(KeyConditionExpression=Key("pk").eq(pk))
    return [_from_ddb(i) for i in res.get("Items", [])]


def delete_item(pk, sk):
    table.delete_item(Key={"pk": pk, "sk": sk})


# ---------- cache ----------
def cache_get(key):
    item = get_item("CACHE#" + key, "v")
    if item and item.get("ttl", 0) > time.time():
        return item.get("data")
    return None


def cache_put(key, data, seconds=1800):
    put_item({"pk": "CACHE#" + key, "sk": "v", "data": data,
              "ttl": int(time.time()) + seconds})


# ---------- HTTP ----------
def http_get_json(url, params=None, timeout=10):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "SardiSahayak/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------- API responses ----------
CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "*",
    "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,OPTIONS",
}


def respond(status, body, content_type="application/json"):
    headers = dict(CORS)
    headers["Content-Type"] = content_type
    if content_type == "application/json":
        body = json.dumps(body, ensure_ascii=False, default=str)
    return {"statusCode": status, "headers": headers, "body": body}


def parse_body(event):
    body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        import base64
        body = base64.b64decode(body).decode("utf-8")
    try:
        return json.loads(body)
    except Exception:
        return {}


def client_ip(event):
    return (event.get("requestContext", {}).get("http", {}) or {}).get("sourceIp", "unknown")


# ---------- safety switches ----------
def ai_enabled():
    """Set the AI_ENABLED parameter to 'false' to switch the AI off instantly."""
    return os.environ.get("AI_ENABLED", "true").lower() == "true"


def rate_limited(key, per_minute=None):
    """Simple per-minute counter so a bug or a stranger can't run up your bill."""
    limit = per_minute or int(os.environ.get("RATE_LIMIT_PER_MIN", "15"))
    minute = int(time.time() // 60)
    try:
        res = table.update_item(
            Key={"pk": f"RATE#{key}#{minute}", "sk": "n"},
            UpdateExpression="ADD #c :one SET #t = :ttl",
            ExpressionAttributeNames={"#c": "count", "#t": "ttl"},
            ExpressionAttributeValues={":one": 1, ":ttl": int(time.time()) + 120},
            ReturnValues="UPDATED_NEW",
        )
        return int(res["Attributes"]["count"]) > limit
    except Exception:
        return False


# ---------- geo maths ----------
def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def normalize_phone(phone):
    """Keep the last 10 digits so '+91 98765 43210' and '9876543210' match."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits
