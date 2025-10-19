import os, json, time, urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from dotenv import load_dotenv
import boto3

# ---- Config (env vars) ----
load_dotenv(dotenv_path="config.env")

TZ = ZoneInfo(os.getenv("TIMEZONE"))

SOLCAST_SITE_ID   = os.getenv("SOLCAST_SITE_ID")
SOLCAST_API_KEY   = os.getenv("SOLCAST_API_KEY")
DEFAULT_MODE      = os.getenv("DEFAULT_MODE")  # "forecast" or "live"
DEFAULT_HOURS     = int(os.getenv("DEFAULT_HOURS"))
PERIOD_ISO        = os.getenv("PERIOD_ISO")  # used only for meta

# Cache (S3)
CACHE_BUCKET      = os.getenv("CACHE_BUCKET")
CACHE_PREFIX      = os.getenv("CACHE_PREFIX")
TTL_FORECAST_MIN  = int(os.getenv("TTL_FORECAST_MIN"))  # default 3h → ~8 calls/day
TTL_LIVE_MIN      = int(os.getenv("TTL_LIVE_MIN"))       # live “estimated actuals” cache, 30 min

USER_AGENT        = os.getenv("USER_AGENT")

s3 = boto3.client("s3")

# Separate live vs forecast caches
def cacheKey(mode: str) -> str:
    return f"{CACHE_PREFIX}/{mode}.json"

# Loads the cached response
def loadCache(mode: str):
    try:
        obj = s3.get_object(Bucket=CACHE_BUCKET, Key=cacheKey(mode))
        body = obj["Body"].read()
        return json.loads(body)
    except s3.exceptions.NoSuchKey:
        return None
    except Exception:
        return None

def saveCache(mode: str, payload: dict):
    payload = dict(payload)  # shallow copy
    payload["_cached_at_epoch"] = time.time()
    s3.put_object(
        Bucket=CACHE_BUCKET,
        Key=cacheKey(mode),
        Body=json.dumps(payload).encode("utf-8"),
        ContentType="application/json"
    )

# Checks if the cached response is fresh
def isFresh(cache: dict, mode: str) -> bool:
    if not cache or "_cached_at_epoch" not in cache:
        return False
    age_sec = time.time() - cache["_cached_at_epoch"]
    ttl_min = TTL_LIVE_MIN if mode == "live" else TTL_FORECAST_MIN
    return age_sec < ttl_min * 60

def solcastUrl(mode: str) -> str:
    # Rooftop Sites endpoints you’re using
    # /forecasts or /estimated_actuals; API key via query param
    base = "https://api.solcast.com.au/rooftop_sites"
    path = "forecasts" if mode == "forecast" else "estimated_actuals"
    return f"{base}/{SOLCAST_SITE_ID}/{path}?format=json&api_key={SOLCAST_API_KEY}"

def callSolcast(mode: str) -> dict:
    url = solcastUrl(mode)
    req = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Solcast HTTP {resp.status}")
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        raise RuntimeError(f"Solcast HTTPError {e.code}: {e.reason}") from e
    except URLError as e:
        raise RuntimeError(f"Solcast URLError: {e.reason}") from e

def solcast_to_local_iso(ts: str) -> str:
    """
    Solcast timestamps observed as 'YYYY-MM-DDTHH:MM:SS.fffffffZ'
    - Trim fractional seconds to 6 digits (Python limit)
    - Convert Z (UTC) → Australia/Sydney
    """
    s = ts.strip()
    # Split "base.fractionZ"
    if s.endswith("Z"):
        base = s[:-1]  # drop trailing Z
        tz = "+00:00"
    else:
        base, tz = s, ""
    if "." in base:
        head, frac = base.split(".", 1)
        frac = (frac + "000000")[:6]  # pad/trim to 6
        s = f"{head}.{frac}{tz}"
    else:
        s = f"{base}{tz}"
    dt = datetime.fromisoformat(s)
    return dt.astimezone(TZ).isoformat()

def normalizeResponse(mode: str, solcast_json: dict, hours: int) -> dict:
    # Sites API returns arrays under keys that match your files:
    series = solcast_json.get("forecasts") or solcast_json.get("estimated_actuals") or []
    now_local = datetime.now(TZ)
    cutoff = now_local + timedelta(hours=max(1, hours))

    points = []
    period_seen = None

    for p in series:
        # Field names (match your samples): pv_estimate, period_end, period ("PT30M")
        t_utc = p.get("period_end")
        if not t_utc:
            continue
        t_local_iso = solcast_to_local_iso(t_utc)
        t_local = datetime.fromisoformat(t_local_iso)

        # Keep points from "now" forward up to requested horizon for forecasts;
        # for live, we include recent past up to 'hours' if desired (here we just keep forward-looking for simplicity).
        if mode == "forecast":
            if not (t_local >= now_local and t_local <= cutoff):
                continue

        est = p.get("pv_estimate")
        if est is None:
            continue

        if period_seen is None:
            period_seen = p.get("period") or PERIOD_ISO

        points.append({
            "time_iso": t_local_iso,
            "est_kw": float(est),
            "cloud_pct": None  # sites responses you shared don’t include cloud opacity
        })

    meta = {
        "period": period_seen or PERIOD_ISO,
        "mode": mode,
        "site_id": SOLCAST_SITE_ID
    }
    return {"points": points, "source": "solcast", "meta": meta}

# Standard "vanilla" response
def buildResponse(code, body):
    response = {
        "statusCode": code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    }

    # Debug
    print("\nRESPONSE:\n")
    print(response)
    print("\n")

# Bedrock Agents response format
# https://docs.aws.amazon.com/bedrock/latest/userguide/agents-lambda.html#agents-lambda-response
def buildBedrockAgentResponse(body, event):
    response_body = {
        'TEXT': {
            'body': json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        }
    }
    
    function_response = {
        'actionGroup': event['actionGroup'],
        'function': event['function'],
        'functionResponse': {
            'responseBody': response_body
        }
    }
    
    session_attributes = event['sessionAttributes']
    prompt_session_attributes = event['promptSessionAttributes']
    
    action_response = {
        'messageVersion': '1.0', 
        'response': function_response,
        'sessionAttributes': session_attributes,
        'promptSessionAttributes': prompt_session_attributes
    }

    # Debug
    print("\nRESPONSE:\n")
    print(action_response)
    print("\n")
        
    return action_response

def lambda_handler(event, context):
    
    """
    Request (all optional):
      { "mode": "forecast" | "live", "hours": 12 }
    Response:
      { "points":[{time_iso, est_kw, cloud_pct}], "source":"solcast", "meta":{...} }
    """

    # Debug
    print(event)

    # Check if it's a Bedrock Agents-style payload
    # {'messageVersion': '1.0', 'function': 'ha_get_state', 'parameters': [], 'sessionId': '956099786815120', 'agent': {'name': 'Energy_Assistant_Agent', 'version': 'DRAFT', 'id': 'FX3TRA1P0X', 'alias': 'TSTALIASID'}, 'actionGroup': 'HA_Get_State', 'sessionAttributes': {}, 'promptSessionAttributes': {}, 'inputText': 'Should I run the dishwasher now? It takes 3 hours to complete and consumes 1.5 kWh per hour.'}
    bedrockAgent = False
    if isinstance(event, dict) and "agent" in event and "actionGroup" in event:
        bedrockAgent = True

    # Check if we want the live or forecast
    mode = (event.get("mode") or DEFAULT_MODE).lower()
    if mode not in ("forecast", "live"):
        return buildResponse(400, {"error": "mode must be 'forecast' or 'live'"})
    hours = int(event.get("hours", DEFAULT_HOURS))

    # 1) Try cache
    cached = loadCache(mode)
    if isFresh(cached, mode):
        print("Cache hit - reading S3")
        if bedrockAgent == True:
            return buildBedrockAgentResponse(cached, event)
        return buildResponse(200, cached)

    # 2) If no hit from the cache, fetch from the Solcast API
    try:
        print("Cache miss - polling API")
        raw = callSolcast(mode)
        normalized = normalizeResponse(mode, raw, hours)
        # Save to the cache and return
        saveCache(mode, normalized)
        if bedrockAgent == True:
            return buildBedrockAgentResponse(normalizeResponse, event)
        return buildResponse(200, normalized)
    
    # 3) On failure, fall back to stale cache if available
    except Exception as e:
        if cached:
            cached.setdefault("meta", {})["note"] = f"serving cached due to error: {type(e).__name__}"
            if bedrockAgent == True:
                return buildBedrockAgentResponse(cached, event)
            return buildResponse(200, cached)
        return buildResponse(502, {"error": f"{type(e).__name__}: {e}"})
    
# -----------------------------
# Local driver for testing only
# -----------------------------

if __name__ == "__main__":

    # test_event = { }
    test_event = {'messageVersion': '1.0', 'function': 'ha_get_state', 'parameters': [], 'sessionId': '956099786815120', 'agent': {'name': 'Energy_Assistant_Agent', 'version': 'DRAFT', 'id': 'FX3TRA1P0X', 'alias': 'TSTALIASID'}, 'actionGroup': 'HA_Get_State', 'sessionAttributes': {}, 'promptSessionAttributes': {}, 'inputText': 'Should I run the dishwasher now? It takes 3 hours to complete and consumes 1.5 kWh per hour.'}

    class Ctx:  # minimal fake context
        function_name = "local"
        aws_request_id = "local-123"
    lambda_handler(test_event, Ctx())