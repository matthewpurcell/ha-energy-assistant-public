import os, json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# ---- Variables ----
PEAK_RATE = 0.438350
SHOULDER_RATE = 0.357500
OFFPEAK_RATE = 0.341000
TZ = ZoneInfo("Australia/Sydney")

# Fixed Canberra (ACT) residential TOU windows (local time, daily):
# Peak:     07:00–09:00, 17:00–20:00
# Shoulder: 09:00–17:00, 20:00–22:00
# Off-peak: 22:00–07:00 (next day)
# Source: ActewAGL Time-of-use pricing plan (ACT)

WINDOW_DEFS = [
    ("peak",     (7, 0),  (9, 0),  PEAK_RATE),
    ("shoulder", (9, 0),  (17, 0), SHOULDER_RATE),
    ("peak",     (17, 0), (20, 0), PEAK_RATE),
    ("shoulder", (20, 0), (22, 0), SHOULDER_RATE),
    # Off-peak splits across midnight; we emit two segments per 24h:
    ("offpeak",  (22, 0), (24, 0), OFFPEAK_RATE),  # 22:00–24:00
    ("offpeak",  (0,  0), (7,  0), OFFPEAK_RATE),  # 00:00–07:00
]

# Emits the six tariff windows for a specific, single day
def tariffWindowsFor(day_local: datetime):
    """Yield (label, start_dt_local, end_dt_local, rate) windows for the given local calendar day."""
    base = day_local.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=TZ)
    for label, (sh, sm), (eh, em), rate in WINDOW_DEFS:
        start = base + timedelta(hours=sh, minutes=sm)
        end   = base + timedelta(hours=eh, minutes=em)
        # handle 24:00 as next midnight
        if eh == 24:
            end = (base + timedelta(days=1)).replace(hour=0, minute=0)
        yield label, start, end, rate

# Emits the tariff windows between two date/times
def tariffWindowsBetween(start_local: datetime, end_local: datetime):
    """Iterate windows overlapping [start_local, end_local)."""
    cur = start_local.astimezone(TZ)
    end = end_local.astimezone(TZ)
    day = cur.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < end:
        for label, w_start, w_end, rate in tariffWindowsFor(day):
            # Intersect with requested range
            s = max(w_start, start_local)
            e = min(w_end, end)
            if s < e:
                yield {
                    "label": label,
                    "start": s.isoformat(),
                    "end":   e.isoformat(),
                    "c_per_kwh": round(rate * 100, 6)  # also handy in cents
                }
        day += timedelta(days=1)

def currentTariff(now_local: datetime):
    for w in tariffWindowsBetween(now_local, now_local + timedelta(minutes=1)):
        return w  # the single window that contains 'now'

# Standard "vanilla" response
def buildResponse(code, body):
    response = {
        "statusCode": code,
        "headers": {"Content-Type":"application/json"},
        "body": json.dumps(body)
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
            'body': json.dumps(body)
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
    Request (either):
      {}                                   -> returns current tariff window for 'now'
      {"start_iso":"...", "end_iso":"..."} -> returns list of windows overlapping that range
    Response:
      {"now": {...}} or {"windows":[...]}
    """

    # Debug
    print(event)

    # Variables
    bedrockAgent = False
    start_iso = ''
    end_iso = ''

    # Check if it's a normal "vanilla" payload
    if "start_iso" in event and "end_iso" in event:
        start_iso = event["start_iso"]
        end_iso = event["end_iso"]
    
    # Check if it's a Bedrock Agents-style payload (with or without time window)
    # {'messageVersion': '1.0', 'function': 'energy_get_tariff', 'parameters': [{'name': 'start_iso', 'type': 'string', 'value': '2023-05-23T17:00:00+10:00'}, {'name': 'end_iso', 'type': 'string', 'value': '2023-05-23T20:00:00+10:00'}], 'inputText': 'Should I run the dishwasher this evening at 5pm? It takes 3 hours to complete and consumes 1.5 kWh per hour.\n', 'sessionId': '956099786815834', 'agent': {'name': 'Energy_Assistant_Agent', 'version': 'DRAFT', 'id': 'FX3TRA1P0X', 'alias': 'TSTALIASID'}, 'actionGroup': 'Energy_Get_Tariff', 'sessionAttributes': {}, 'promptSessionAttributes': {}}
    # {'messageVersion': '1.0', 'function': 'energy_get_tariff', 'inputText': 'Should I run the dishwasher now? It takes 3 hours to complete and consumes 1.5 kWh per hour.', 'sessionId': '956099786815149', 'agent': {'name': 'Energy_Assistant_Agent', 'version': 'DRAFT', 'id': 'FX3TRA1P0X', 'alias': 'TSTALIASID'}, 'actionGroup': 'Energy_Get_Tariff', 'sessionAttributes': {}, 'promptSessionAttributes': {}}
    else:
        if isinstance(event, dict) and "agent" in event and "actionGroup" in event:
            bedrockAgent = True
            if "parameters" in event and isinstance(event["parameters"], list):
                temp_event = {}
                for param in event["parameters"]:
                    if param["name"] == "start_iso":
                        temp_event["start_iso"] = param["value"]
                    elif param["name"] == "end_iso":
                        temp_event["end_iso"] = param["value"]
                if temp_event["start_iso"] and temp_event["end_iso"]:
                    start_iso = temp_event["start_iso"]
                    end_iso = temp_event["end_iso"]

    try:
        if start_iso and end_iso:
            start = datetime.fromisoformat(start_iso).astimezone(TZ)
            end   = datetime.fromisoformat(end_iso).astimezone(TZ)
            if end <= start:
                return buildResponse(400, {"error":"end_iso must be after start_iso"})
            if bedrockAgent == True:
                return buildBedrockAgentResponse({"windows": list(tariffWindowsBetween(start, end))}, event)
            return buildResponse(200, {"windows": list(tariffWindowsBetween(start, end))})
        else:
            now = datetime.now(TZ)
            if bedrockAgent == True:
                return buildBedrockAgentResponse({"now": currentTariff(now)}, event)
            return buildResponse(200, {"now": currentTariff(now)})
    except Exception as e:
        return buildResponse(500, {"error": f"{type(e).__name__}: {e}"})

# -----------------------------
# Local driver for testing only
# -----------------------------

if __name__ == "__main__":

    # Vanilla test event
    # test_event = { "start_iso":"2025-10-14T00:00:00+11:00", "end_iso":"2025-10-15T00:00:00+11:00" }

    # Bedrock Agents test event with time window
    # test_event = {'messageVersion': '1.0', 'function': 'energy_get_tariff', 'parameters': [{'name': 'start_iso', 'type': 'string', 'value': '2023-05-23T17:00:00+10:00'}, {'name': 'end_iso', 'type': 'string', 'value': '2023-05-23T20:00:00+10:00'}], 'inputText': 'Should I run the dishwasher this evening at 5pm? It takes 3 hours to complete and consumes 1.5 kWh per hour.\n', 'sessionId': '956099786815834', 'agent': {'name': 'Energy_Assistant_Agent', 'version': 'DRAFT', 'id': 'FX3TRA1P0X', 'alias': 'TSTALIASID'}, 'actionGroup': 'Energy_Get_Tariff', 'sessionAttributes': {}, 'promptSessionAttributes': {}}

    # Bedrock Agente test event without time window
    test_event = {'messageVersion': '1.0', 'function': 'energy_get_tariff', 'inputText': 'Should I run the dishwasher now? It takes 3 hours to complete and consumes 1.5 kWh per hour.', 'sessionId': '956099786815149', 'agent': {'name': 'Energy_Assistant_Agent', 'version': 'DRAFT', 'id': 'FX3TRA1P0X', 'alias': 'TSTALIASID'}, 'actionGroup': 'Energy_Get_Tariff', 'sessionAttributes': {}, 'promptSessionAttributes': {}}
    
    # Empty test event
    # test_event = {}

    class Ctx:  # minimal fake context
        function_name = "local"
        aws_request_id = "local-123"
    lambda_handler(test_event, Ctx())