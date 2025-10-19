import json, os, time, ast
from urllib import request, error
import boto3
from botocore.exceptions import ClientError

# Get credentials from secrets manager
def get_secret():
    secret_name = "Home_Assistant"
    region_name = "us-east-1"

    # Create a Secrets Manager client
    session = boto3.session.Session()
    client = session.client(
        service_name='secretsmanager',
        region_name=region_name
    )

    try:
        get_secret_value_response = client.get_secret_value(
            SecretId=secret_name
        )
    except ClientError as e:
        # For a list of exceptions thrown, see
        # https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_GetSecretValue.html
        raise e

    return get_secret_value_response['SecretString']

# Fetch entity state
def fetch_entity(entity_id):
    """GET /api/states/<entity_id>; return normalized dict or {'missing': True}."""
    
    url = f"{HA_BASE_URL}/api/states/{entity_id}"
    headers = {
        "Authorization": f"Bearer {HA_SECRET}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "energy-coach-lambda/1.0"
    }
    
    backoff = 0.25
    for attempt in range(MAX_RETRIES + 1):
        try:
            req = request.Request(url, headers=headers, method="GET")
            with request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    # Normalize
                    state = payload.get("state")
                    attrs = payload.get("attributes", {}) or {}
                    unit  = attrs.get("unit_of_measurement")
                    label = attrs.get("friendly_name")
                    ts    = payload.get("last_changed") or payload.get("last_updated")
                    return {
                        "state": state,
                        "unit": unit,
                        "label": label,
                        "ts": ts
                    }
                elif resp.status == 404:
                    return {"missing": True}
                else:
                    # Other status -> treat as transient unless last try
                    body = resp.read().decode("utf-8", errors="ignore")
                    raise RuntimeError(f"HTTP {resp.status}: {body[:200]}")
        except error.HTTPError as e:
            if e.code == 404:
                return {"missing": True}
            if attempt >= MAX_RETRIES:
                return {"error": f"HTTPError {e.code}"}
        except Exception as e:
            if attempt >= MAX_RETRIES:
                return {"error": f"{type(e).__name__}: {e}"}
        time.sleep(backoff)
        backoff *= 2.0
    return {"error": "unknown"}

# Standard "vanilla" response
def buildResponse(code, body):
    response = {
        "statusCode": code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    }

    # Debug
    print("\nRESPONSE:\n")
    print(response)
    print("\n")

    return response

# Bedrock Agents response format
# https://docs.aws.amazon.com/bedrock/latest/userguide/agents-lambda.html#agents-lambda-response
def buildBedrockAgentResponse(body, event):
    response_body = {
        'TEXT': {
            'body': json.dumps(body, separators=(",", ":"), ensure_ascii=False)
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

# Get the secret
secret = json.loads(get_secret())
HA_BASE_URL = secret['BaseURL']
HA_SECRET = secret['LLT']

# Set variables
HTTP_TIMEOUT_SECS = 4.0
MAX_RETRIES = 2

def lambda_handler(event, context):
    """
    Expected event:
      {
        "entity_ids": ["sensor.battery_soc","sensor.solar_kw","sensor.grid_kw","sensor.grid_price_cents"]
      }
    Returns 200 with:
      {
        "entities": { "<entity_id>": { ...normalized... } },
        "fetched_at": "<iso8601>"
      }
    """
    response = ""

    # Debug
    print(event)

    # Check if it's a Bedrock Flow-style payload
    if (isinstance(event, dict) and "node" in event and "inputs" in event["node"] and isinstance(event["node"]["inputs"], list)):
        event_input = next((item["value"] for item in event['node']['inputs'] if item["name"] == "event"), None)
        if not event_input:
            return None
        event = event_input

    # Check if it's a Bedrock Agents-style payload
    # {'messageVersion': '1.0', 'function': 'ha_get_state', 'parameters': [{'name': 'entity_ids', 'type': 'array', 'value': "['sensor.sigenergy_ess_plant_battery_state_of_charge', 'sensor.sigenergy_ess_plant_pv_power', 'sensor.sigenergy_ess_plant_consumed_power']"}], 'sessionId': '956099786815120', 'agent': {'name': 'Energy_Assistant_Agent', 'version': 'DRAFT', 'id': 'FX3TRA1P0X', 'alias': 'TSTALIASID'}, 'actionGroup': 'HA_Get_State', 'sessionAttributes': {}, 'promptSessionAttributes': {}, 'inputText': 'Should I run the dishwasher now? It takes 3 hours to complete and consumes 1.5 kWh per hour.'}
    bedrockAgent = False
    if (isinstance(event, dict) and "agent" in event and "actionGroup" in event and "parameters" in event and isinstance(event["parameters"], list)):
        event_input = next((item["value"] for item in event['parameters'] if item["name"] == "entity_ids"), None)
        if not event_input:
            return None
        bedrockAgent = True
        event["entity_ids"] = ast.literal_eval(event_input) # because the list is actually a string, sigh...

    # Validate input
    entity_ids = event.get("entity_ids") or []
    if not isinstance(entity_ids, list) or not entity_ids:
        response = buildResponse(400, {"error": "entity_ids (list) is required"})
        return response
    
    out = {}
    for eid in entity_ids:
        # Basic allowlist (optional): prevent arbitrary browsing
        if not isinstance(eid, str) or not eid.startswith(("sensor.", "binary_sensor.", "input_number.", "input_datetime.")):
            out[eid] = {"error": "disallowed_entity"}
            continue
        out[eid] = fetch_entity(eid)

    if bedrockAgent == True:
        response = buildBedrockAgentResponse({"entities": out, "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}, event)
    else:
        response = buildResponse(200, {"entities": out, "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})

    return response

# -----------------------------
# Local driver for testing only
# -----------------------------

if __name__ == "__main__":

    # Normal event
    test_event = { "entity_ids": ["sensor.sigenergy_ess_plant_pv_power", "sensor.sigenergy_ess_plant_battery_state_of_charge"] }
    
    # Bedrock agents event
    test_event = {'messageVersion': '1.0', 'function': 'ha_get_state', 'parameters': [{'name': 'entity_ids', 'type': 'array', 'value': "['sensor.sigenergy_ess_plant_battery_state_of_charge', 'sensor.sigenergy_ess_plant_pv_power', 'sensor.sigenergy_ess_plant_consumed_power']"}], 'sessionId': '956099786815120', 'agent': {'name': 'Energy_Assistant_Agent', 'version': 'DRAFT', 'id': 'FX3TRA1P0X', 'alias': 'TSTALIASID'}, 'actionGroup': 'HA_Get_State', 'sessionAttributes': {}, 'promptSessionAttributes': {}, 'inputText': 'Should I run the dishwasher now? It takes 3 hours to complete and consumes 1.5 kWh per hour.'}

    class Ctx:  # minimal fake context
        function_name = "local"
        aws_request_id = "local-123"
    
    lambda_handler(test_event, Ctx())