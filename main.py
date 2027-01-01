import hashlib
import hmac
import json
import os
import re
from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
import httpx

app = FastAPI()

ELKS_USER = os.getenv("ELKS_API_USER", "")
ELKS_PASS = os.getenv("ELKS_API_PASS", "")
ELKS_NUMBER = os.getenv("ELKS_NUMBER", "")
OWNER_PHONE = os.getenv("OWNER_PHONE", "")
COMPANY_NAME = os.getenv("COMPANY_NAME", "Nordisk VVS")
SMS_SENDER = os.getenv("SMS_SENDER", "SvarDirekt")
WEBHOOK_SECRET = os.getenv("ELEVENLABS_WEBHOOK_SECRET", "")

PROCESSED_CALLS: set[str] = set()


def verify_signature(sig_header: str | None, raw_body: bytes) -> bool:
    if not WEBHOOK_SECRET:
        return True
    if not sig_header:
        return False
    parts = dict(p.split("=", 1) for p in sig_header.split(",") if "=" in p)
    ts, sig = parts.get("t"), parts.get("v0")
    if not ts or not sig:
        return False
    signed = f"{ts}.{raw_body.decode('utf-8')}"
    expected = hmac.new(WEBHOOK_SECRET.encode(), signed.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def normalize_se_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = re.sub(r"[^\d+]", "", raw)
    if digits.startswith("07") and len(digits) == 10:
        return "+46" + digits[1:]
    if digits.startswith("+467") and len(digits) == 12:
        return digits
    return None


async def send_sms(to: str, message: str) -> None:
    if not (ELKS_USER and ELKS_PASS and to):
        print(f"[DRY-RUN SMS to {to}]: {message}")
        return
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            "https://api.46elks.com/a1/sms",
            auth=(ELKS_USER, ELKS_PASS),
            data={"from": SMS_SENDER[:11], "to": to, "message": message},
        )
        print("46elks SMS:", resp.status_code, resp.text)


def extract_fields(analysis: dict) -> dict:
    out: dict = {}

    def ingest(item: dict, fallback_key: str = "") -> None:
        if not isinstance(item, dict) or item.get("value") is None:
            return
        for k in (item.get("name"), item.get("data_collection_id"), fallback_key):
            if k:
                out[k] = item["value"]

    for k, v in (analysis.get("data_collection_results") or {}).items():
        ingest(v, k)
    for item in analysis.get("data_collection_results_list") or []:
        ingest(item)
    for scope in analysis.get("scoped") or []:
        for k, v in (scope.get("data_collection_results") or {}).items():
            ingest(v, k)
        for item in scope.get("data_collection_results_list") or []:
            ingest(item)
    return out


async def process_call(payload: dict) -> None:
    data = payload.get("data", {})
    conv_id = data.get("conversation_id")
    if not conv_id or conv_id in PROCESSED_CALLS:
        return
    PROCESSED_CALLS.add(conv_id)

    analysis = data.get("analysis") or {}
    fields = extract_fields(analysis)
    if not fields:
        print("[DEBUG ANALYSIS PAYLOAD]:", json.dumps(analysis, ensure_ascii=False)[:1000])

    dyn = (data.get("conversation_initiation_client_data") or {}).get("dynamic_variables") or {}
    caller_id = str(dyn.get("system__caller_id") or "")

    name = fields.get("caller_name") or "Ej angett"
    raw_phone = str(fields.get("caller_phone") or caller_id or "Ej angett")
    caller_e164 = normalize_se_phone(raw_phone) or normalize_se_phone(caller_id)
    phone = caller_e164 or raw_phone

    address = fields.get("address") or "Ej angett"
    job = fields.get("job_description") or analysis.get("transcript_summary") or "Se transkript"
    urgent_raw = fields.get("is_urgent")
    urgent = urgent_raw is True or str(urgent_raw).lower() == "true"

    prefix = "[AKUT] " if urgent else ""
    owner_msg = (
        f"{prefix}Nytt samtal ({COMPANY_NAME})\n"
        f"Kund: {name} ({phone})\n"
        f"Adress: {address}\n"
        f"Arende: {job}"
    )
    await send_sms(OWNER_PHONE, owner_msg[:300])

    if caller_e164:
        caller_msg = (
            f"Tack for ditt samtal till {COMPANY_NAME}! "
            f"Vi har noterat ditt arende och aterkommer sa snart vi ar loss."
        )
        await send_sms(caller_e164, caller_msg)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/46elks/voice-start")
async def voice_start(
    to: str = Form(default=""),
    from_num: str = Form(default="", alias="from"),
):
    target_number = to or ELKS_NUMBER
    return {
        "connect": f"sip:{target_number}@sip.rtc.elevenlabs.io:5060;transport=tcp"
    }


@app.post("/elevenlabs/webhook")
async def elevenlabs_webhook(request: Request, bg: BackgroundTasks):
    raw_body = await request.body()
    if not verify_signature(request.headers.get("elevenlabs-signature"), raw_body):
        raise HTTPException(status_code=401, detail="Invalid signature")

    payload = json.loads(raw_body)
    if payload.get("type") == "post_call_transcription":
        bg.add_task(process_call, payload)

    return {"received": True}
