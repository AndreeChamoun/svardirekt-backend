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
ELKS_NUMBER = os.getenv("ELKS_NUMBER", "")          # e.g. +4681234567
OWNER_PHONE = os.getenv("OWNER_PHONE", "")          # Your mobile now; client's later
COMPANY_NAME = os.getenv("COMPANY_NAME", "Nordisk VVS")
SMS_SENDER = os.getenv("SMS_SENDER", "SvarDirekt")  # Max 11 alphanumeric chars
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


async def process_call(payload: dict) -> None:
    data = payload.get("data", {})
    conv_id = data.get("conversation_id")
    if not conv_id or conv_id in PROCESSED_CALLS:
        return
    PROCESSED_CALLS.add(conv_id)

    analysis = data.get("analysis", {})
    fields = analysis.get("data_collection_results", {})
    get_val = lambda k, default="Ej angett": (fields.get(k) or {}).get("value") or default

    name = get_val("caller_name")
    phone = get_val("caller_phone")
    address = get_val("address")
    job = get_val("job_description", analysis.get("transcript_summary", "Se transkript"))
    urgent = bool((fields.get("is_urgent") or {}).get("value"))

    prefix = "[AKUT] " if urgent else ""
    owner_msg = (
        f"{prefix}Nytt samtal ({COMPANY_NAME})\n"
        f"Kund: {name} ({phone})\n"
        f"Adress: {address}\n"
        f"Arende: {job}"
    )
    await send_sms(OWNER_PHONE, owner_msg[:300])

    caller_e164 = normalize_se_phone(phone)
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
