import os
import re
import time
import uuid
import urllib.parse
import urllib.request
import json
import logging
import datetime
import base64
from typing import Optional, Any, Tuple, List, Dict
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import Response as PlainResponse, FileResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant
from live_voice_bridge import (
    ACTIVE_BRIDGES,
    PLAN_LIMITS,
    RECENT_BRIDGE_SUMMARIES,
    add_topup_minutes,
    create_bridge,
    get_account_usage,
    handle_telnyx_translate_ws,
    handle_browser_call_ws,
    hangup_telnyx_texml_call,
    initiate_telnyx_texml_call,
    record_call_minutes,
    set_account_plan,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("amestx_translator")

app = FastAPI(title="Amestx Voice & AI Translation Engine", version="3.0.0")

# Enable CORS for browser WebRTC dialer
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

AUDIO_DIR = "/tmp/amestx_audio"
os.makedirs(AUDIO_DIR, exist_ok=True)

# Twilio Credentials (loaded securely from environment variables)
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_API_KEY = os.environ.get("TWILIO_API_KEY", "")
TWILIO_API_SECRET = os.environ.get("TWILIO_API_SECRET", "")
TWILIO_TWIML_APP_SID = os.environ.get("TWILIO_TWIML_APP_SID", "")

CALLER_ID = "+18448263789"
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://amestx-translator-869440210153.us-central1.run.app")

TELNYX_API_KEY = os.environ.get("TELNYX_API_KEY", "")
TELNYX_MESSAGING_PROFILE_ID = os.environ.get("TELNYX_MESSAGING_PROFILE_ID", "4001a219-04c1-46fb-a83d-b27a4ac40ba1")
TELNYX_TEXML_APP_ID = os.environ.get("TELNYX_TEXML_APP_ID", "3101859461770249628")
TELNYX_DEFAULT_NUMBER = os.environ.get("TELNYX_DEFAULT_NUMBER", "+18445438844")

speech_client = None
tts_client = None

def get_speech_client():
    global speech_client
    if speech_client is None:
        try:
            from google.cloud import speech
            speech_client = speech.SpeechClient()
        except Exception as e:
            logger.warning(f"Google Cloud SpeechClient: {e}")
    return speech_client

def get_tts_client():
    global tts_client
    if tts_client is None:
        try:
            from google.cloud import texttospeech
            tts_client = texttospeech.TextToSpeechClient()
        except Exception as e:
            logger.warning(f"Google Cloud TextToSpeechClient: {e}")
    return tts_client

SPANISH_CHARS = set("áéíóúñÁÉÍÓÚÑ¿¡")
SPANISH_KEYWORDS = {
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del", "en", "para", "por",
    "con", "sin", "sobre", "ya", "si", "no", "que", "como", "cuando", "donde", "quien",
    "mi", "tu", "su", "dia", "fue", "bueno", "buena", "bien", "mal", "gracias", "hola",
    "buenos", "buenas", "dias", "tardes", "noches", "amigo", "jefe", "patron", "muy",
    "estoy", "estas", "esta", "todo", "nada", "aqui", "alli", "alla", "mañana", "manana",
    "hoy", "ayer", "tengo", "puedo", "quiero", "ocupo", "necesito", "hora", "falta",
    "concreto", "cemento", "varilla", "camion", "trabajo", "estacion", "llegamos", "llego",
    "vamos", "estamos", "colado", "zanja", "tubo", "grava", "arena", "nivel", "rasante", "plano", "cuadrilla"
}

def detect_language(text: str) -> str:
    """Detects source language accurately using Google Translate auto-detect, with local keyword fallback."""
    if not text:
        return "es"
    if any(c in SPANISH_CHARS for c in text):
        return "es"
    # Primary: real auto-detection (handles unaccented Spanish like 'mi dia fue bueno')
    try:
        encoded = urllib.parse.quote(text)
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=en&dt=t&q={encoded}"
        req = urllib.request.Request(url, headers={"User-Agent": "AmestxTranslator/3.0"})
        with urllib.request.urlopen(req, timeout=4) as response:
            data = json.loads(response.read().decode("utf-8"))
            if isinstance(data, list) and len(data) > 2 and isinstance(data[2], str):
                detected = data[2].lower().split("-")[0]
                if detected == "en":
                    return "en"
                return "es" if detected == "es" else detected
    except Exception as e:
        logger.warning(f"Auto language detect fallback: {e}")
    words = re.findall(r'\b[a-zA-ZáéíóúñÁÉÍÓÚÑ]+\b', text.lower())
    if not words:
        return "es"
    spanish_hits = sum(1 for w in words if w in SPANISH_KEYWORDS)
    if spanish_hits >= 1 and (spanish_hits / max(len(words), 1)) >= 0.25:
        return "es"
    return "en"

def translate_text(text: str, source_lang: str, target_lang: str) -> str:
    if not text or source_lang == target_lang:
        return text
    try:
        encoded = urllib.parse.quote(text)
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={source_lang}&tl={target_lang}&dt=t&q={encoded}"
        req = urllib.request.Request(url, headers={"User-Agent": "AmestxTranslator/3.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
            if data and isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
                parts = [s[0] for s in data[0] if s and len(s) > 0 and s[0]]
                if parts:
                    return "".join(parts)
    except Exception as e:
        logger.warning(f"Translation primary: {e}")
    try:
        encoded = urllib.parse.quote(text)
        url = f"https://api.mymemory.translated.net/get?q={encoded}&langpair={source_lang}|{target_lang}"
        req = urllib.request.Request(url, headers={"User-Agent": "AmestxTranslator/3.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            res_json = json.loads(response.read().decode("utf-8"))
            if res_json and "responseData" in res_json and res_json["responseData"].get("translatedText"):
                return res_json["responseData"]["translatedText"]
    except Exception as e:
        logger.error(f"Translation fallback: {e}")
    return text

def synthesize_speech(text: str, target_lang: str) -> Optional[str]:
    if not text or len(text.strip()) == 0:
        return None
    audio_filename = f"{uuid.uuid4().hex[:12]}.mp3"
    audio_path = os.path.join(AUDIO_DIR, audio_filename)
    
    client = get_tts_client()
    if client:
        try:
            from google.cloud import texttospeech
            input_text = texttospeech.SynthesisInput(text=text)
            voice_name = "es-US-Neural2-B" if target_lang == "es" else "en-US-Neural2-J"
            voice = texttospeech.VoiceSelectionParams(
                language_code="es-US" if target_lang == "es" else "en-US",
                name=voice_name,
                ssml_gender=texttospeech.SsmlVoiceGender.MALE
            )
            audio_config = texttospeech.AudioConfig(
                audio_encoding=texttospeech.AudioEncoding.MP3,
                speaking_rate=1.02
            )
            response = client.synthesize_speech(input=input_text, voice=voice, audio_config=audio_config)
            with open(audio_path, "wb") as out:
                out.write(response.audio_content)
            return f"{PUBLIC_BASE_URL}/audio/{audio_filename}"
        except Exception as e:
            logger.warning(f"Google TTS: {e}")

    try:
        encoded = urllib.parse.quote(text[:200])
        lang = "es" if target_lang == "es" else "en"
        tts_url = f"https://translate.google.com/translate_tts?ie=UTF-8&tl={lang}&client=tw-ob&q={encoded}"
        req = urllib.request.Request(tts_url, headers={"User-Agent": "Mozilla/5.0 Amestx/3.0"})
        with urllib.request.urlopen(req, timeout=5) as response:
            with open(audio_path, "wb") as f:
                f.write(response.read())
        return f"{PUBLIC_BASE_URL}/audio/{audio_filename}"
    except Exception as e:
        logger.error(f"Fallback TTS: {e}")
    return None

def transcribe_audio_bytes(audio_bytes: bytes, source_lang: str = "es") -> tuple[str, str]:
    client = get_speech_client()
    if not client or not audio_bytes:
        return ("", source_lang)
    try:
        from google.cloud import speech
        audio = speech.RecognitionAudio(content=audio_bytes)

        # Detect audio container & format based on header magic bytes
        if audio_bytes.startswith(b"RIFF") and b"WAVE" in audio_bytes[:16]:
            sample_rate = 16000
            try:
                sample_rate = int.from_bytes(audio_bytes[24:28], byteorder="little")
            except Exception:
                sample_rate = 16000
            config = speech.RecognitionConfig(
                encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=sample_rate,
                language_code="es-US" if source_lang == "es" else "en-US",
                alternative_language_codes=["es-MX", "es-ES", "en-US"] if source_lang == "es" else ["es-US"],
                enable_automatic_punctuation=True
            )
        elif audio_bytes.startswith(b"\x1a\x45\xdf\xa3"):
            # WebM container with Opus
            config = speech.RecognitionConfig(
                encoding=speech.RecognitionConfig.AudioEncoding.WEBM_OPUS,
                sample_rate_hertz=48000,
                language_code="es-US" if source_lang == "es" else "en-US",
                alternative_language_codes=["es-MX", "es-ES", "en-US"] if source_lang == "es" else ["es-US"],
                enable_automatic_punctuation=True
            )
        elif audio_bytes.startswith(b"OggS"):
            # Ogg container with Opus (WhatsApp audio)
            sample_rate = 16000
            if b"OpusHead" in audio_bytes[:150]:
                idx = audio_bytes.find(b"OpusHead")
                try:
                    sr = int.from_bytes(audio_bytes[idx+12:idx+16], byteorder="little")
                    if sr in [8000, 12000, 16000, 24000, 48000]:
                        sample_rate = sr
                except Exception:
                    pass
            config = speech.RecognitionConfig(
                encoding=speech.RecognitionConfig.AudioEncoding.OGG_OPUS,
                sample_rate_hertz=sample_rate,
                language_code="es-US" if source_lang == "es" else "en-US",
                alternative_language_codes=["es-MX", "en-US"],
                enable_automatic_punctuation=True
            )
        else:
            # Fallback raw PCM LINEAR16 16kHz
            config = speech.RecognitionConfig(
                encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
                language_code="es-US" if source_lang == "es" else "en-US",
                alternative_language_codes=["es-MX", "en-US"],
                enable_automatic_punctuation=True
            )

        try:
            response = client.recognize(config=config, audio=audio)
            for result in response.results:
                if result.alternatives:
                    transcript = result.alternatives[0].transcript
                    detected_lang = result.language_code[:2] if result.language_code else source_lang
                    return (transcript, detected_lang)
        except Exception as primary_err:
            logger.warning(f"STT primary attempt failed ({primary_err}), trying alternative sample rate...")
            if audio_bytes.startswith(b"OggS"):
                config.sample_rate_hertz = 48000 if sample_rate == 16000 else 16000
                response = client.recognize(config=config, audio=audio)
                for result in response.results:
                    if result.alternatives:
                        transcript = result.alternatives[0].transcript
                        detected_lang = result.language_code[:2] if result.language_code else source_lang
                        return (transcript, detected_lang)
    except Exception as e:
        logger.error(f"STT Error: {e}")
    return ("", source_lang)

def download_twilio_media(media_url: str) -> Optional[bytes]:
    try:
        import requests
        auth = None
        if TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN:
            auth = (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        elif TWILIO_API_KEY and TWILIO_API_SECRET:
            auth = (TWILIO_API_KEY, TWILIO_API_SECRET)
        res = requests.get(media_url, auth=auth, timeout=12)
        if res.status_code == 200:
            return res.content
        logger.warning(f"Download media returned HTTP {res.status_code}: {res.text[:120]}")
    except Exception as e:
        logger.error(f"Download media error: {e}")
    return None

# ==========================================
# 2-WAY TRANSLATION RELAY (Supervisor <-> Crew)
# ==========================================
SUPERVISOR_PHONE = "18328379801"
SUPERVISOR_NAME = "Mohsin"

# Pre-registered crew members: normalized phone digits -> info
CREW_MEMBERS = {
    "18323908863": {
        "name": "Octavio",
        "lang": "es",
        "role": "Crew Member"
    },
    "18328012101": {
        "name": "Octavio",
        "lang": "es",
        "role": "Crew Member"
    }
}
ACTIVE_CREW_PHONE = "18323908863"

def normalize_phone(phone: str) -> str:
    digits = re.sub(r'[^0-9]', '', phone or '')
    if len(digits) == 10:
        digits = "1" + digits
    return digits

def get_twilio_client():
    try:
        from twilio.rest import Client
        if TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN:
            return Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        elif TWILIO_API_KEY and TWILIO_API_SECRET and TWILIO_ACCOUNT_SID:
            return Client(TWILIO_API_KEY, TWILIO_API_SECRET, TWILIO_ACCOUNT_SID)
    except Exception as e:
        logger.error(f"Error initializing Twilio Client: {e}")
    return None

def format_phone_friendly(phone: str) -> str:
    clean = re.sub(r'[^0-9]', '', phone or '')
    if len(clean) == 11 and clean.startswith('1'):
        return f"({clean[1:4]}) {clean[4:7]}-{clean[7:]}"
    elif len(clean) == 10:
        return f"({clean[0:3]}) {clean[3:6]}-{clean[6:]}"
    return phone

def telnyx_request(endpoint: str, method: str = "GET", data: Optional[dict] = None) -> Tuple[bool, Any]:
    """Helper to query Telnyx REST API v2."""
    if not TELNYX_API_KEY:
        return False, "TELNYX_API_KEY not configured"
    url = f"https://api.telnyx.com/v2{endpoint}"
    headers = {
        "Authorization": f"Bearer {TELNYX_API_KEY}",
        "Accept": "application/json"
    }
    body_bytes = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body_bytes = json.dumps(data).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            res_json = json.loads(resp.read().decode("utf-8"))
            return True, res_json
    except urllib.error.HTTPError as he:
        err_msg = he.read().decode("utf-8", errors="replace")
        logger.warning(f"Telnyx API HTTP {he.code} on {endpoint}: {err_msg}")
        return False, err_msg
    except Exception as e:
        logger.error(f"Telnyx API error on {endpoint}: {e}")
        return False, str(e)

def send_telnyx_sms(to_number: str, from_number: Optional[str] = None, text: str = "") -> Tuple[bool, Any]:
    """Sends outbound SMS via Telnyx Messaging Profile with auto-fallback for source numbers."""
    clean_to = "+" + normalize_phone(to_number)
    
    # Telnyx requires the 'from' number to be an active number on the Telnyx account.
    sender = TELNYX_DEFAULT_NUMBER
    if from_number:
        clean_from = "+" + normalize_phone(from_number)
        if any(n in clean_from for n in ("8445438844", "3466880017", "8329407003", "7132508692", "3467608647", "4698980915", "5129578724")):
            sender = clean_from

    payload = {
        "to": clean_to,
        "from": sender,
        "text": text,
        "messaging_profile_id": TELNYX_MESSAGING_PROFILE_ID
    }

    ok, res = telnyx_request("/messages", method="POST", data=payload)
    if not ok and sender != TELNYX_DEFAULT_NUMBER:
        logger.info(f"Telnyx rejected specific from_number {sender}. Retrying with default Telnyx line {TELNYX_DEFAULT_NUMBER}...")
        payload["from"] = TELNYX_DEFAULT_NUMBER
        ok, res = telnyx_request("/messages", method="POST", data=payload)

    if ok and isinstance(res, dict) and "data" in res:
        logger.info(f"Telnyx SMS dispatched to {clean_to} from {payload.get('from')}: id={res['data'].get('id')}")
        return True, res["data"]
    return False, res

def search_telnyx_numbers(area_code: Optional[str] = "832", is_toll_free: bool = False, limit: int = 4) -> List[dict]:
    """Searches Telnyx live available numbers pool."""
    clean_code = re.sub(r'[^0-9]', '', area_code or '832')
    if is_toll_free:
        endpoint = f"/available_phone_numbers?filter[country_code]=US&filter[phone_number_type]=toll_free&filter[limit]={limit}"
    else:
        endpoint = f"/available_phone_numbers?filter[country_code]=US&filter[administrative_area]=TX&filter[limit]={limit}"
    ok, res = telnyx_request(endpoint, method="GET")
    if ok and isinstance(res, dict) and "data" in res:
        formatted = []
        for n in res["data"]:
            num = n.get("phone_number", "")
            formatted.append({
                "phone_number": num,
                "friendly_name": format_phone_friendly(num),
                "locality": "Texas" if not is_toll_free else "Nationwide",
                "region": "TX" if not is_toll_free else "US",
                "postal_code": "",
                "type": "Toll-Free (Telnyx)" if is_toll_free else f"Texas Line ({format_phone_friendly(num)[:5]})",
                "carrier": "telnyx"
            })
        return formatted
    return []

def order_telnyx_number(phone_number: str) -> Tuple[bool, Any]:
    """Places an automated number order on Telnyx and binds Messaging Profile and TeXML App."""
    payload = {
        "phone_numbers": [{"phone_number": phone_number}],
        "messaging_profile_id": TELNYX_MESSAGING_PROFILE_ID,
        "connection_id": TELNYX_TEXML_APP_ID
    }
    ok, res = telnyx_request("/number_orders", method="POST", data=payload)
    if ok and isinstance(res, dict) and "data" in res:
        logger.info(f"Telnyx number ordered successfully: {phone_number} (Order ID: {res['data'].get('id')})")
        return True, res["data"]
    return False, res

def send_whatsapp_outbound(to_number: str, text: Optional[str] = None, media_url: Optional[str] = None) -> tuple[bool, Optional[str]]:
    """
    Sends an outbound WhatsApp message via Twilio REST API.
    Sends text and audio as two distinct messages to comply with WhatsApp media constraints.
    """
    client = get_twilio_client()
    if not client:
        logger.warning("Twilio client credentials not configured for outbound relay")
        return False, "Twilio credentials missing"

    clean_digits = normalize_phone(to_number)
    clean_to = f"whatsapp:+{clean_digits}"
    from_wa = f"whatsapp:{CALLER_ID}"

    try:
        if text:
            msg = client.messages.create(
                from_=from_wa,
                to=clean_to,
                body=text
            )
            logger.info(f"Outbound WhatsApp text sent to {clean_to}: sid={msg.sid}")
        if media_url:
            msg = client.messages.create(
                from_=from_wa,
                to=clean_to,
                media_url=[media_url]
            )
            logger.info(f"Outbound WhatsApp audio sent to {clean_to}: sid={msg.sid}")
        return True, None
    except Exception as e:
        logger.error(f"Failed to send outbound WhatsApp to {clean_to}: {e}")
        return False, str(e)

def build_twiml(body: str, media_url: Optional[str] = None) -> str:
    escaped = (
        body.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&apos;")
    )
    if media_url:
        # In WhatsApp, audio files cannot have text captions (WhatsApp discards <Body> when audio is present).
        # We deliver TWO distinct messages in the TwiML response:
        # 1. The formatted text translation
        # 2. The spoken voice audio note
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Message>
        <Body>{escaped}</Body>
    </Message>
    <Message>
        <Media>{media_url}</Media>
    </Message>
</Response>"""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Message>
        <Body>{escaped}</Body>
    </Message>
</Response>"""

@app.get("/")
@app.get("/health")
def health():
    return {
        "status": "healthy",
        "service": "Amestx Voice & AI Translation Engine",
        "version": "3.0.0",
        "number": CALLER_ID,
        "endpoints": ["/token", "/voice/outbound", "/voice/inbound", "/translate/speak", "/translate/audio", "/whatsapp", "/sms", "/sms/send", "/sms/history", "/audio/{id}"]
    }

# ==========================================
# 0. WEBRTC ACCESS TOKEN FOR BROWSER DIALER
# ==========================================
@app.get("/token")
@app.post("/token")
def get_voice_token(identity: Optional[str] = "amestx_agent"):
    """
    Generates a secure Twilio Voice AccessToken JWT for the web browser dialer.
    """
    try:
        token = AccessToken(
            TWILIO_ACCOUNT_SID,
            TWILIO_API_KEY,
            TWILIO_API_SECRET,
            identity=identity,
            ttl=3600
        )
        voice_grant = VoiceGrant(
            outgoing_application_sid=TWILIO_TWIML_APP_SID,
            incoming_allow=True
        )
        token.add_grant(voice_grant)
        jwt_token = token.to_jwt()
        logger.info(f"Generated Voice JWT token for identity: {identity}")
        return {"token": jwt_token, "identity": identity, "caller_id": CALLER_ID}
    except Exception as e:
        logger.error(f"Error generating voice token: {e}")
        return {"error": str(e)}, 500

# ==========================================
# 1. VOICE CALLING ENDPOINTS (Twilio WebRTC)
# ==========================================
@app.post("/voice/outbound")
async def voice_outbound(request: Request):
    """
    Handles outbound phone calls placed from the Amestx Web Dialer.
    Also gracefully detects and routes inbound calls that arrive via TwiML App.
    """
    body_bytes = await request.body()
    parsed = urllib.parse.parse_qs(body_bytes.decode("utf-8", errors="replace"))
    to_number = parsed.get("To", [""])[0]
    from_raw = parsed.get("From", [""])[0]
    called_num = parsed.get("Called", [""])[0] or to_number

    # CRITICAL INBOUND DETECTOR:
    # If From does NOT start with "client:", this is an INBOUND call from an outside phone
    # routed to the TwiML App URL. Route it immediately to voice_inbound!
    if not from_raw.startswith("client:") and called_num:
        logger.info(f"Inbound call arrived at /voice/outbound from {from_raw} to {called_num} - delegating to voice_inbound")
        return await voice_inbound(request)

    # Block emergency numbers to prevent accidental $75 Twilio fee
    digits_only = re.sub(r'[^0-9]', '', to_number)
    if digits_only in ['911', '1911', '933', '112', '999']:
        logger.warning(f"Blocked emergency call attempt to {digits_only}")
        twiml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna">Emergency 911 calls are not supported through Amestx Voice. Please hang up and dial 911 directly from your mobile phone or landline.</Say>
    <Hangup/>
</Response>"""
        return PlainResponse(content=twiml, media_type="application/xml")

    # Clean destination phone number
    clean_number = re.sub(r'[^0-9+]', '', to_number)
    if not clean_number.startswith("+"):
        clean_number = "+1" + clean_number if len(clean_number) == 10 else "+" + clean_number

    # Extract dynamic Caller ID requested from frontend (or fallback to CALLER_ID)
    raw_caller_id = parsed.get("CallerId", [""])[0] or parsed.get("callerId", [""])[0]
    outbound_caller_id = CALLER_ID
    if raw_caller_id:
        clean_caller_digits = re.sub(r'[^0-9]', '', raw_caller_id)
        if len(clean_caller_digits) == 10:
            outbound_caller_id = f"+1{clean_caller_digits}"
        elif len(clean_caller_digits) == 11 and clean_caller_digits.startswith("1"):
            outbound_caller_id = f"+{clean_caller_digits}"
        elif raw_caller_id.startswith("+"):
            outbound_caller_id = raw_caller_id

    logger.info(f"Outbound call placed to: {clean_number} via Caller ID {outbound_caller_id}")
    
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial callerId="{outbound_caller_id}">
        <Number>{clean_number}</Number>
    </Dial>
</Response>"""
    return PlainResponse(content=twiml, media_type="application/xml")

FORWARDING_FILE = os.path.join(os.path.dirname(__file__), "forwarding_settings.json")

def load_forwarding_settings():
    default_settings = {
        "enabled": True,
        "phone": "+18328379801",
        "backup": "",
        "strategy": "always",  # simultaneous, always, sequential
        "ai": True,
        "my_language": "auto",  # auto | en | es
        "sms": True
    }
    if os.path.exists(FORWARDING_FILE):
        try:
            with open(FORWARDING_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                default_settings.update(saved)
        except Exception as e:
            logger.warning(f"Error loading forwarding settings: {e}")
    return default_settings

def save_forwarding_settings(settings: dict):
    try:
        with open(FORWARDING_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving forwarding settings: {e}")

@app.get("/api/forwarding")
async def get_forwarding():
    return load_forwarding_settings()

@app.post("/api/forwarding")
async def set_forwarding(request: Request):
    try:
        data = await request.json()
    except Exception:
        body = await request.body()
        data = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
        data = {k: v[0] if isinstance(v, list) else v for k, v in data.items()}

    current = load_forwarding_settings()
    phone = data.get("phone") or data.get("primaryPhone") or ""
    if phone:
        digits = normalize_phone(phone)
        current["phone"] = f"+{digits}" if len(digits) >= 10 else phone
    if "enabled" in data:
        current["enabled"] = bool(data["enabled"])
    if "strategy" in data or "ringStrategy" in data:
        current["strategy"] = data.get("strategy") or data.get("ringStrategy") or current.get("strategy", "simultaneous")
    if "backup" in data or "backupPhone" in data:
        current["backup"] = data.get("backup") or data.get("backupPhone") or ""
    if "ai" in data or "aiTranslationEnabled" in data:
        current["ai"] = bool(data.get("ai") if "ai" in data else data.get("aiTranslationEnabled"))
    if "my_language" in data or "myLanguage" in data:
        lang_val = (data.get("my_language") or data.get("myLanguage") or "auto").lower()
        if lang_val in ("auto", "en", "es"):
            current["my_language"] = lang_val
    if "sms" in data or "forwardSms" in data:
        current["sms"] = bool(data.get("sms") if "sms" in data else data.get("forwardSms"))

    save_forwarding_settings(current)
    logger.info(f"Updated global call forwarding settings: {current}")
    return {"success": True, "settings": current}

# ==========================================
# 1.2 LIVE 2-WAY GEMINI VOICE TRANSLATOR & METERING
# ==========================================
@app.get("/api/usage")
async def api_get_usage(account_id: str = "default_owner", plan: str = "trial"):
    return {"success": True, "usage": get_account_usage(account_id, plan=plan), "plans": PLAN_LIMITS}


@app.post("/api/usage/topup")
async def api_topup_minutes(request: Request):
    data = await request.json()
    account_id = (data.get("account_id") or "default_owner").strip()
    if data.get("plan"):
        usage = set_account_plan(account_id, str(data["plan"]).lower())
        return {"success": True, "usage": usage}
    extra_mins = float(data.get("minutes") or 200.0)
    usage = add_topup_minutes(account_id, extra_mins)
    return {"success": True, "usage": usage}


@app.post("/api/voice/call/start")
async def api_start_telnyx_call(request: Request):
    """
    Initiates a business call via Telnyx TeXML:
    - leg_a_mode="browser" (DEFAULT G20 HD Mode):
        Browser/AirPods streams directly over WSS (ZERO callback ring on your phone, 50% lower carrier cost!).
        Works for BOTH G20 AI Simultaneous Translation AND Direct Real Voice ($0 AI cost).
    - leg_a_mode="telnyx" (Legacy 2-Phone Callback Mode):
        Dials both your cell phone and destination number via Telnyx.
    """
    data = await request.json()
    account_id = (data.get("account_id") or "default_owner").strip()
    plan = (data.get("plan") or "pro_bilingual").strip().lower()
    translate_enabled = bool(data.get("translate_enabled", True))
    my_language = (data.get("my_language") or "en").strip().lower()
    remote_language = (data.get("remote_language") or "es").strip().lower()
    leg_a_mode = (data.get("leg_a_mode") or "telnyx").strip().lower()

    raw_from = (data.get("from_line") or TELNYX_DEFAULT_NUMBER).strip()
    raw_my_phone = (data.get("my_phone") or "").strip()
    raw_target = (data.get("target_phone") or "").strip()

    def _to_e164(p: str) -> str:
        d = re.sub(r"[^0-9]", "", p or "")
        if len(d) == 10:
            return f"+1{d}"
        if len(d) == 11 and d.startswith("1"):
            return f"+{d}"
        return f"+{d}" if d else ""

    from_line = _to_e164(raw_from) or TELNYX_DEFAULT_NUMBER
    my_phone = _to_e164(raw_my_phone)
    target_phone = _to_e164(raw_target)

    if not target_phone:
        return {"success": False, "error": "Destination phone number is required."}

    # Block emergency dialing
    if re.sub(r"[^0-9]", "", target_phone)[-3:] in ("911", "933"):
        return {"success": False, "error": "Emergency 911 calls are not supported."}

    # ================================================================
    # DIRECT IN-APP HD BROWSER / AIRPODS MODE (ZERO CALLBACK RING!)
    # ================================================================
    if leg_a_mode == "browser":
        if translate_enabled and not os.environ.get("GEMINI_API_KEY", "").strip():
            return {"success": False, "error": "GEMINI_API_KEY is not configured on the backend server."}

        bridge, usage = create_bridge(
            account_id=account_id,
            from_line=from_line,
            leg_a_phone="browser_hd",
            leg_b_phone=target_phone,
            my_language=my_language,
            remote_language=remote_language,
            plan=plan,
            leg_a_mode="browser",
            translate_enabled=translate_enabled,
        )
        if bridge is None:
            return {
                "success": False,
                "quota_exceeded": True,
                "usage": usage,
                "error": "Your AI translation minutes are used up. Top up (+200 mins for $20) or switch toggle to Direct Real Voice.",
            }

        url_b = f"{PUBLIC_BASE_URL}/voice/bridge-texml/{bridge.bridge_id}/b"
        ok_b, res_b = initiate_telnyx_texml_call(
            TELNYX_API_KEY, TELNYX_TEXML_APP_ID, target_phone, from_line, url_b
        )
        if not ok_b:
            ACTIVE_BRIDGES.pop(bridge.bridge_id, None)
            return {
                "success": False,
                "error": f"Telnyx outbound call failed: {res_b.get('error') if isinstance(res_b, dict) else res_b}",
                "details": res_b,
            }

        if isinstance(res_b, dict):
            bridge.leg_b_call_sid = (
                res_b.get("sid")
                or (res_b.get("data", {}) or {}).get("sid")
                or (res_b.get("data", {}) or {}).get("call_sid")
            )

        ws_base = PUBLIC_BASE_URL.replace("https://", "wss://").replace("http://", "ws://")
        return {
            "success": True,
            "mode": "browser_hd_ai" if translate_enabled else "browser_hd_direct",
            "bridge_id": bridge.bridge_id,
            "ws_url": f"{ws_base}/ws/browser-call/{bridge.bridge_id}",
            "from_line": from_line,
            "target_phone": target_phone,
            "my_language": bridge.my_language,
            "remote_language": bridge.remote_language,
            "translate_enabled": bridge.translate_enabled,
            "usage": usage,
            "message": f"Calling {target_phone} directly from your app ({from_line})...",
        }

    # ================================================================
    # LEGACY 2-PHONE CALLBACK MODE (Fallback if mic is blocked)
    # ================================================================
    if not my_phone:
        return {
            "success": False,
            "error": "Both your mobile phone (Forwarding Cell) and the destination number are required.",
        }

    if my_phone == target_phone:
        return {
            "success": False,
            "error": f"Destination {target_phone} matches your Forwarding Cell ({my_phone}). Set YOUR phone in the Forward tab or dial a different number.",
        }

    if not translate_enabled:
        direct_url = (
            f"{PUBLIC_BASE_URL}/voice/direct-texml?"
            f"to={urllib.parse.quote(target_phone)}&from_line={urllib.parse.quote(from_line)}"
        )
        ok, res = initiate_telnyx_texml_call(
            TELNYX_API_KEY, TELNYX_TEXML_APP_ID, my_phone, from_line, direct_url
        )
        if not ok:
            return {"success": False, "error": f"Telnyx call failed: {res}"}
        return {
            "success": True,
            "mode": "direct_voice",
            "from_line": from_line,
            "my_phone": my_phone,
            "target_phone": target_phone,
            "message": f"Direct Real Voice call ringing your cell {my_phone}, then connecting {target_phone}.",
        }

    if not os.environ.get("GEMINI_API_KEY", "").strip():
        return {"success": False, "error": "GEMINI_API_KEY is not configured on the backend server."}

    bridge, usage = create_bridge(
        account_id=account_id,
        from_line=from_line,
        leg_a_phone=my_phone,
        leg_b_phone=target_phone,
        my_language=my_language,
        remote_language=remote_language,
        plan=plan,
        leg_a_mode="telnyx",
        translate_enabled=True,
    )
    if bridge is None:
        return {
            "success": False,
            "quota_exceeded": True,
            "usage": usage,
            "error": "Your AI translation minutes are used up. Top up (+200 mins for $20) or switch toggle to Direct Real Voice.",
        }

    url_a = f"{PUBLIC_BASE_URL}/voice/bridge-texml/{bridge.bridge_id}/a"
    url_b = f"{PUBLIC_BASE_URL}/voice/bridge-texml/{bridge.bridge_id}/b"

    ok_a, res_a = initiate_telnyx_texml_call(TELNYX_API_KEY, TELNYX_TEXML_APP_ID, my_phone, from_line, url_a)
    ok_b, res_b = initiate_telnyx_texml_call(TELNYX_API_KEY, TELNYX_TEXML_APP_ID, target_phone, from_line, url_b)

    if not ok_a or not ok_b:
        ACTIVE_BRIDGES.pop(bridge.bridge_id, None)
        return {"success": False, "error": f"Telnyx bridge dial failed (Leg A: {ok_a}, Leg B: {ok_b})", "details": {"a": res_a, "b": res_b}}

    return {
        "success": True,
        "mode": "live_ai_translator",
        "bridge_id": bridge.bridge_id,
        "from_line": from_line,
        "my_phone": my_phone,
        "target_phone": target_phone,
        "my_language": bridge.my_language,
        "remote_language": bridge.remote_language,
        "usage": usage,
        "message": f"Live AI Translator call started! Ringing {my_phone} and {target_phone} from {from_line}.",
    }


@app.api_route("/voice/direct-texml", methods=["GET", "POST"])
async def voice_direct_texml(to: str = "", from_line: str = ""):
    caller = from_line or TELNYX_DEFAULT_NUMBER
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial callerId="{caller}">
        <Number>{to}</Number>
    </Dial>
</Response>"""
    return PlainResponse(content=twiml, media_type="application/xml")


@app.api_route("/voice/bridge-texml/{bridge_id}/{leg}", methods=["GET", "POST"])
async def voice_bridge_texml(bridge_id: str, leg: str):
    ws_base = PUBLIC_BASE_URL.replace("https://", "wss://").replace("http://", "ws://")
    leg_lower = leg.lower()
    ws_url = f"{ws_base}/ws/translate/{bridge_id}/{leg_lower}"
    bridge = ACTIVE_BRIDGES.get(bridge_id)

    # For Direct In-App Browser/AirPods calls, connect Leg B's stream IMMEDIATELY on answer
    # (eliminates the 3-second <Say> greeting delay so the very first "Hello?" is heard & translated instantly!)
    if bridge and bridge.leg_a_mode == "browser":
        twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Connect>
        <Stream url="{ws_url}" track="inbound_track" bidirectionalMode="rtp" bidirectionalCodec="PCMU" bidirectionalSamplingRate="8000" />
    </Connect>
</Response>"""
        return PlainResponse(content=twiml, media_type="application/xml")

    prompt_text = (
        "Connecting your Amestx translated call."
        if leg_lower == "a"
        else "Amestx live translator connected."
    )
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna">{prompt_text}</Say>
    <Connect>
        <Stream url="{ws_url}" track="inbound_track" bidirectionalMode="rtp" bidirectionalCodec="PCMU" bidirectionalSamplingRate="8000" />
    </Connect>
</Response>"""
    return PlainResponse(content=twiml, media_type="application/xml")


@app.websocket("/ws/translate/{bridge_id}/{leg}")
async def ws_translate_endpoint(websocket: WebSocket, bridge_id: str, leg: str):
    await handle_telnyx_translate_ws(websocket, bridge_id, leg)


@app.websocket("/ws/browser-call/{bridge_id}")
async def ws_browser_call_endpoint(websocket: WebSocket, bridge_id: str):
    await handle_browser_call_ws(websocket, bridge_id)


@app.post("/api/voice/bridge/{bridge_id}/hangup")
async def api_hangup_bridge(bridge_id: str):
    bridge = ACTIVE_BRIDGES.get(bridge_id)
    if not bridge:
        return {"ok": True, "already_closed": True}
    bridge.closed = True
    if bridge.leg_b_call_sid:
        hangup_telnyx_texml_call(TELNYX_API_KEY, TELNYX_TEXML_APP_ID, bridge.leg_b_call_sid)
    for ws in (bridge.leg_a_ws, bridge.leg_b_ws):
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
    ACTIVE_BRIDGES.pop(bridge_id, None)
    return {"ok": True, "bridge_id": bridge_id}


@app.get("/api/voice/bridge/{bridge_id}/status")
async def api_bridge_status(bridge_id: str):
    bridge = ACTIVE_BRIDGES.get(bridge_id)
    if not bridge:
        return {"active": False, "bridge_id": bridge_id}
    return {
        "active": not bridge.closed,
        "bridge_id": bridge.bridge_id,
        "leg_a_connected": bridge.leg_a_ws is not None,
        "leg_b_connected": bridge.leg_b_ws is not None,
        "my_language": bridge.my_language,
        "elapsed_seconds": round(time.time() - bridge.connected_at, 1) if bridge.connected_at else 0.0,
        "transcript": bridge.transcript_log[-20:],
    }


@app.get("/api/voice/bridges/recent")
async def api_recent_bridges():
    return {"recent": RECENT_BRIDGE_SUMMARIES}


@app.api_route("/telnyx/status", methods=["GET", "POST"])
async def telnyx_status_callback(request: Request):
    return {"ok": True}


@app.api_route("/voice/inbound", methods=["GET", "POST"])
async def voice_inbound(request: Request):
    """
    Handles inbound phone calls dialed to any Amestx Voice number.
    - If AI Translator toggle is ON + Gemini key set + quota available:
      Opens a 2-way Telnyx Media Stream <-> Gemini Live Audio bridge to the owner's forwarding cell!
    - If AI Translator toggle is OFF (Direct Real Voice):
      Forwards directly to the owner's cell phone with zero AI cost.
    """
    if request.method == "POST":
        body_bytes = await request.body()
        parsed = urllib.parse.parse_qs(body_bytes.decode("utf-8", errors="replace"))
    else:
        parsed = {k: [v] for k, v in request.query_params.items()}

    to_number = parsed.get("Called", [""])[0] or parsed.get("To", [""])[0]
    from_number = parsed.get("Caller", [""])[0] or parsed.get("From", [""])[0]
    logger.info(f"Inbound call received from {from_number} to {to_number}")

    to_digits = re.sub(r'[^0-9]', '', to_number)

    # Load active global forwarding settings
    fwd_cfg = load_forwarding_settings()
    forwarding_target = ""
    fwd_strategy = fwd_cfg.get("strategy", "always")
    ai_enabled = bool(fwd_cfg.get("ai", True))
    my_language = fwd_cfg.get("my_language", "auto")
    matched_account_id = "owner"
    matched_plan = "pro_bilingual"

    if fwd_cfg.get("enabled", True):
        raw_fwd = fwd_cfg.get("phone", "")
        if raw_fwd:
            fwd_digits = normalize_phone(raw_fwd)
            if len(fwd_digits) == 10:
                forwarding_target = f"+1{fwd_digits}"
            elif len(fwd_digits) > 10:
                forwarding_target = f"+{fwd_digits}"

    # Check customer accounts / trials for line-specific forwarding override
    try:
        trials = load_trials()
        for t in trials:
            t_num = re.sub(r'[^0-9]', '', t.get("phone_number", ""))
            if t_num and (t_num == to_digits or to_digits.endswith(t_num) or t_num.endswith(to_digits)):
                matched_account_id = t.get("account_id") or matched_account_id
                matched_plan = t.get("plan") or "trial"
                fwd = t.get("forwarding_phone", "")
                if fwd:
                    fwd_digits = re.sub(r'[^0-9]', '', fwd)
                    forwarding_target = f"+1{fwd_digits}" if len(fwd_digits) == 10 else f"+{fwd_digits}"
                break
    except Exception as e:
        logger.warning(f"Notice looking up trial forwarding: {e}")

    # Prevent loop if caller is the forwarding phone itself
    clean_from_digits = re.sub(r'[^0-9]', '', from_number)
    clean_fwd_digits = re.sub(r'[^0-9]', '', forwarding_target)
    if clean_from_digits and clean_fwd_digits and (clean_from_digits == clean_fwd_digits or clean_from_digits.endswith(clean_fwd_digits) or clean_fwd_digits.endswith(clean_from_digits)):
        logger.info(f"Caller {from_number} is the forwarding target itself ({forwarding_target}). Ringing web client only to avoid busy loop.")
        forwarding_target = ""

    # LIVE 2-WAY GEMINI VOICE TRANSLATION BRIDGE FOR INBOUND TELNYX CALLS
    is_telnyx_line = any(
        d in to_digits
        for d in ("3466880017", "8445438844", "8329407003", "7132508692", "3467608647", "4698980915", "5129578724")
    )
    if is_telnyx_line and forwarding_target and ai_enabled and os.environ.get("GEMINI_API_KEY", "").strip():
        clean_to_e164 = f"+1{to_digits[-10:]}" if len(to_digits) >= 10 else TELNYX_DEFAULT_NUMBER
        bridge, usage = create_bridge(
            account_id=matched_account_id,
            from_line=clean_to_e164,
            leg_a_phone=forwarding_target,
            leg_b_phone=from_number or "inbound_caller",
            my_language=my_language,
            plan=matched_plan,
        )
        if bridge is not None:
            # Dial the business owner's cell (Leg A) and stream the incoming caller (Leg B)
            url_owner = f"{PUBLIC_BASE_URL}/voice/bridge-texml/{bridge.bridge_id}/a"
            ok_dial, dial_res = initiate_telnyx_texml_call(
                TELNYX_API_KEY, TELNYX_TEXML_APP_ID, forwarding_target, clean_to_e164, url_owner
            )
            if ok_dial:
                ws_base = PUBLIC_BASE_URL.replace("https://", "wss://").replace("http://", "ws://")
                ws_caller_url = f"{ws_base}/ws/translate/{bridge.bridge_id}/b"
                logger.info(f"[BRIDGE {bridge.bridge_id}] Inbound translated call: Caller {from_number} <-> Owner {forwarding_target}")
                twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Joanna">Connecting your Amestx bilingual call, please hold.</Say>
    <Connect>
        <Stream url="{ws_caller_url}" track="inbound_track" bidirectionalMode="rtp" bidirectionalCodec="PCMU" bidirectionalSamplingRate="8000" />
    </Connect>
</Response>"""
                return PlainResponse(content=twiml, media_type="application/xml")
            else:
                logger.warning(f"Live bridge dial to owner failed ({dial_res}); falling back to direct voice forward.")
                ACTIVE_BRIDGES.pop(bridge.bridge_id, None)

    if forwarding_target:
        if fwd_strategy == "always" or is_telnyx_line:
            logger.info(f"Inbound call: Direct Real Voice forwarding to Cell {forwarding_target}")
            twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial callerId="{to_number}">
        <Number>{forwarding_target}</Number>
    </Dial>
</Response>"""
        else:
            logger.info(f"Simultaneous inbound call ring: Web Client (amestx_agent) + Forwarding Cell {forwarding_target}")
            twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial callerId="{to_number}">
        <Client>amestx_agent</Client>
        <Number>{forwarding_target}</Number>
    </Dial>
</Response>"""
    else:
        logger.info("Ringing Amestx Web Client (amestx_agent)")
        twiml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial>
        <Client>amestx_agent</Client>
    </Dial>
</Response>"""
    return PlainResponse(content=twiml, media_type="application/xml")

# ==========================================
# 1.5 LIVE CALL TRANSLATION & SPEECH SYNTHESIS
# ==========================================
@app.post("/translate/speak")
async def api_translate_and_speak(request: Request):
    """
    Receives text spoken/typed during a phone call, translates it,
    synthesizes a natural voice audio file, and returns the audio URL
    to be injected directly into the live phone call.
    """
    try:
        data = await request.json()
    except Exception:
        body = await request.body()
        data = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
        data = {k: v[0] if isinstance(v, list) else v for k, v in data.items()}

    text = (data.get("text") or "").strip()
    source_lang = data.get("source_lang", "auto")
    target_lang = data.get("target_lang", "auto")

    if not text:
        return {"error": "Missing text parameter"}, 400

    if source_lang == "auto" or not source_lang:
        detected = detect_language(text)
        source_lang = detected
        target_lang = "es" if detected == "en" else "en"
    elif target_lang == "auto" or not target_lang:
        target_lang = "es" if source_lang == "en" else "en"

    translated = translate_text(text, source_lang, target_lang)
    audio_url = synthesize_speech(translated, target_lang)

    logger.info(f"In-Call Translation: '{text}' ({source_lang}) -> '{translated}' ({target_lang}) | audio: {audio_url}")

    return {
        "status": "success",
        "original_text": text,
        "translated_text": translated,
        "source_lang": source_lang,
        "target_lang": target_lang,
        "audio_url": audio_url
    }

@app.post("/translate/audio")
async def api_translate_audio(request: Request):
    """
    Receives incoming audio recorded from the live phone call (e.g. listener speaking Spanish),
    transcribes it using Google Cloud Speech-to-Text,
    translates it to English (or specified target language),
    and synthesizes natural voice audio for the caller to hear in the web dialer.
    """
    audio_bytes = None
    source_lang = "es"
    target_lang = "en"

    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            data = await request.json()
            if "audio_base64" in data and data["audio_base64"]:
                raw_b64 = data["audio_base64"]
                if "," in raw_b64:
                    raw_b64 = raw_b64.split(",", 1)[1]
                audio_bytes = base64.b64decode(raw_b64)
            source_lang = data.get("source_lang", "es")
            target_lang = data.get("target_lang", "en")
        except Exception as e:
            logger.error(f"Error parsing json audio: {e}")
            return {"status": "error", "message": f"Malformed JSON: {e}"}, 400
    else:
        audio_bytes = await request.body()
        params = request.query_params
        source_lang = params.get("source_lang", "es")
        target_lang = params.get("target_lang", "en")

    if not audio_bytes or len(audio_bytes) < 80:
        return {"status": "empty", "message": "No audio payload received"}, 400

    transcript, detected = transcribe_audio_bytes(audio_bytes, source_lang=source_lang)
    clean_transcript = transcript.strip()

    if not clean_transcript:
        logger.info("Speech recognition completed: no speech or silence detected.")
        return {
            "status": "no_speech",
            "message": "No speech detected in audio segment",
            "original_text": "",
            "translated_text": "",
            "audio_url": None
        }

    actual_source = detected if detected else source_lang
    actual_target = target_lang
    if actual_source == actual_target:
        actual_target = "en" if actual_source == "es" else "es"

    translated = translate_text(clean_transcript, actual_source, actual_target)
    audio_url = synthesize_speech(translated, actual_target)

    logger.info(f"Incoming Audio Translation: '{clean_transcript}' ({actual_source}) -> '{translated}' ({actual_target}) | audio: {audio_url}")

    return {
        "status": "success",
        "original_text": clean_transcript,
        "translated_text": translated,
        "source_lang": actual_source,
        "target_lang": actual_target,
        "audio_url": audio_url
    }

# ==========================================
# 2. WHATSAPP WEBHOOK (Unchanged & Dedicated)
# ==========================================
@app.post("/whatsapp")
async def whatsapp_webhook(request: Request):
    body_bytes = await request.body()
    body_str = body_bytes.decode("utf-8", errors="replace")
    parsed = urllib.parse.parse_qs(body_str)
    
    def get_val(name: str):
        v = parsed.get(name, [])
        return v[0] if v else None

    from_raw = get_val("From") or ""
    body_text = get_val("Body")
    profile_name = get_val("ProfileName") or "User"
    media_url = get_val("MediaUrl0")
    media_type = get_val("MediaContentType0")

    from_digits = normalize_phone(from_raw)
    is_supervisor = (from_digits == SUPERVISOR_PHONE)
    is_crew = (from_digits in CREW_MEMBERS)
    crew_info = CREW_MEMBERS.get(from_digits)

    logger.info(f"Incoming WhatsApp from {profile_name} ({from_raw}, digits={from_digits}): body='{body_text}', media_url='{media_url}', is_sup={is_supervisor}, is_crew={is_crew}")

    # ==========================================
    # 1. VOICE NOTE / AUDIO PROCESSING
    # ==========================================
    if media_url:
        is_audio = False
        if media_type:
            mt = media_type.lower()
            if any(term in mt for term in ["audio", "ogg", "opus", "voice", "mp4", "amr"]):
                is_audio = True
        else:
            is_audio = True

        if is_audio:
            logger.info(f"Downloading WhatsApp voice note: {media_url} (type: {media_type})")
            audio_bytes = download_twilio_media(media_url)
            transcript, detected_lang = ("", "es")
            if audio_bytes:
                logger.info(f"Downloaded {len(audio_bytes)} audio bytes, transcribing...")
                transcript, detected_lang = transcribe_audio_bytes(
                    audio_bytes,
                    source_lang="en" if is_supervisor else "es"
                )

            if transcript:
                target_lang = "es" if detected_lang == "en" else "en"
                translated = translate_text(transcript, detected_lang, target_lang)
                audio_link = synthesize_speech(translated, target_lang)

                if is_supervisor:
                    # Supervisor voice note -> Deliver in Spanish to Crew
                    target_crew = CREW_MEMBERS.get(ACTIVE_CREW_PHONE, {"name": "Octavio"})
                    crew_text = (
                        f"🎙️ *Nota de Voz de {SUPERVISOR_NAME} (Supervisor)*:\n"
                        f"\"{translated}\""
                    )
                    sent, err = send_whatsapp_outbound(ACTIVE_CREW_PHONE, text=crew_text, media_url=audio_link)

                    if sent:
                        reply = (
                            f"✅ *Nota de Voz enviada a {target_crew['name']} (Crew)*:\n"
                            f"🇲🇽 \"{translated}\"\n\n"
                            f"_(Original voice: \"{transcript}\")_"
                        )
                    else:
                        reply = (
                            f"🎙️ *Traducción de tu Nota de Voz*:\n"
                            f"🇲🇽 \"{translated}\"\n\n"
                            f"⚠️ *Aviso de Entrega a {target_crew['name']}*:\n"
                            f"{target_crew['name']} aún no ha iniciado conversación con este número (+1 844-826-3789).\n"
                            f"👉 Pídele que envíe \"Hola\" a este número para activar la línea directa."
                        )
                    return PlainResponse(content=build_twiml(reply, audio_link), media_type="application/xml")

                elif is_crew:
                    # Crew voice note -> Deliver in English to Supervisor
                    crew_name = crew_info["name"] if crew_info else profile_name
                    sup_text = (
                        f"🎙️ *Crew Voice Note from {crew_name}*:\n"
                        f"🇺🇸 \"{translated}\"\n\n"
                        f"_(Original de {crew_name}: \"{transcript}\")_"
                    )
                    send_whatsapp_outbound(SUPERVISOR_PHONE, text=sup_text, media_url=audio_link)

                    reply = (
                        f"✅ *Nota de Voz entregada a {SUPERVISOR_NAME} (Supervisor)*:\n"
                        f"🇺🇸 \"{translated}\""
                    )
                    return PlainResponse(content=build_twiml(reply, audio_link), media_type="application/xml")

                else:
                    # Standalone user
                    if target_lang == "en":
                        reply = f"🎙️ *Voice Note from {profile_name}*:\n\"{transcript}\"\n\n🇺🇸 *English Translation*:\n\"{translated}\""
                    else:
                        reply = f"🎙️ *Nota de Voz de {profile_name}*:\n\"{transcript}\"\n\n🇲🇽 *Traducción al Español*:\n\"{translated}\""
                    logger.info(f"WhatsApp Voice Translated: '{transcript}' ({detected_lang}) -> '{translated}' ({target_lang})")
                    return PlainResponse(content=build_twiml(reply, audio_link), media_type="application/xml")
            else:
                reply = f"🎙️ *Amestx Voice*\nVoice note received from *{profile_name}*, but no speech could be transcribed.\nPlease speak clearly into the microphone or send text."
                return PlainResponse(content=build_twiml(reply), media_type="application/xml")

    # ==========================================
    # 2. TEXT MESSAGE PROCESSING
    # ==========================================
    clean_text = (body_text or "").strip()
    if not clean_text:
        reply = "📞 *Amestx Voice*\nSend any text or voice note in Spanish or English and I will translate it with both text and voice audio."
        return PlainResponse(content=build_twiml(reply), media_type="application/xml")

    # GREETING / ACTIVATION CHECK FOR CREW
    if is_crew:
        lower_txt = clean_text.lower()
        if any(w in lower_txt for w in ["hola", "buenos dias", "buenas tardes", "buenas noches", "start", "join", "hi"]):
            crew_name = crew_info["name"] if crew_info else "Octavio"
            reply = (
                f"👋 *¡Hola {crew_name}! Bienvenido a Amestx Voice.*\n\n"
                f"El puente de comunicación con *{SUPERVISOR_NAME}* está activo.\n"
                f"• Cualquier mensaje de texto o nota de voz que envíes aquí será traducido al inglés y entregado a {SUPERVISOR_NAME}.\n"
                f"• Los mensajes de {SUPERVISOR_NAME} te llegarán aquí traducidos al español con audio."
            )
            # Notify supervisor immediately that crew is online
            notify_sup = (
                f"🟢 *{crew_name} is now connected on WhatsApp!*\n"
                f"The 2-way bilingual bridge is active. Any message you send here will be forwarded to {crew_name} in Spanish."
            )
            send_whatsapp_outbound(SUPERVISOR_PHONE, text=notify_sup)
            return PlainResponse(content=build_twiml(reply), media_type="application/xml")

    lang = detect_language(clean_text)

    # A) SUPERVISOR MESSAGE -> Forward to Crew in Spanish
    if is_supervisor:
        target_crew = CREW_MEMBERS.get(ACTIVE_CREW_PHONE, {"name": "Octavio"})
        translated = translate_text(clean_text, "en", "es")
        audio_link = synthesize_speech(translated, "es")

        crew_msg = (
            f"👷 *Mensaje de {SUPERVISOR_NAME} (Supervisor)*:\n"
            f"\"{translated}\""
        )
        sent, err = send_whatsapp_outbound(ACTIVE_CREW_PHONE, text=crew_msg, media_url=audio_link)

        if sent:
            reply = (
                f"✅ *Enviado a {target_crew['name']} (Crew)*:\n"
                f"🇲🇽 \"{translated}\"\n\n"
                f"_(Original: \"{clean_text}\")_"
            )
        else:
            reply = (
                f"🇲🇽 *Traducción al Español*:\n"
                f"\"{translated}\"\n\n"
                f"⚠️ *Aviso de Entrega a {target_crew['name']}*:\n"
                f"{target_crew['name']} aún no ha iniciado conversación con este número (+1 844-826-3789).\n"
                f"👉 Por favor pide a {target_crew['name']} que envíe \"Hola\" al +1 (844) 826-3789 en WhatsApp una vez para activar la línea."
            )
        logger.info(f"Relayed from {SUPERVISOR_NAME} to {target_crew['name']}: sent={sent}")
        return PlainResponse(content=build_twiml(reply, audio_link), media_type="application/xml")

    # B) CREW MESSAGE -> Forward to Supervisor in English
    elif is_crew:
        crew_name = crew_info["name"] if crew_info else "Octavio"
        translated = translate_text(clean_text, "es", "en")
        audio_link = synthesize_speech(translated, "en")

        sup_msg = (
            f"👷 *Crew Reply from {crew_name}*:\n"
            f"🇺🇸 \"{translated}\"\n\n"
            f"_(Original de {crew_name}: \"{clean_text}\")_"
        )
        send_whatsapp_outbound(SUPERVISOR_PHONE, text=sup_msg, media_url=audio_link)

        reply = (
            f"✅ *Entregado a {SUPERVISOR_NAME} (Supervisor)*:\n"
            f"🇺🇸 \"{translated}\""
        )
        logger.info(f"Relayed from {crew_name} to {SUPERVISOR_NAME}")
        return PlainResponse(content=build_twiml(reply, audio_link), media_type="application/xml")

    # C) DEFAULT STANDALONE TRANSLATION
    else:
        if lang == "es":
            translated = translate_text(clean_text, "es", "en")
            audio_link = synthesize_speech(translated, "en")
            reply = f"🇺🇸 *English Translation*:\n\"{translated}\"\n\n_(Original de {profile_name}: \"{clean_text}\")_"
        else:
            translated = translate_text(clean_text, "en", "es")
            audio_link = synthesize_speech(translated, "es")
            reply = f"🇲🇽 *Traducción al Español*:\n\"{translated}\"\n\n_(Original from {profile_name}: \"{clean_text}\")_"

        logger.info(f"WhatsApp Text Translated: '{clean_text}' ({lang}) -> '{translated}' | audio: {audio_link}")
        return PlainResponse(content=build_twiml(reply, audio_link), media_type="application/xml")

# ==========================================
# 3. DIRECT SMS & MMS TEXTING ENDPOINTS
# ==========================================
SMS_HISTORY = []

def record_sms_message(direction: str, from_num: str, to_num: str, body: str, translation: str = "", sid: str = "", status: str = "delivered"):
    clean_from = normalize_phone(from_num)
    clean_to = normalize_phone(to_num)
    entry = {
        "id": sid or str(uuid.uuid4()),
        "direction": direction,
        "from": clean_from,
        "to": clean_to,
        "body": body,
        "translation": translation,
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "status": status
    }
    SMS_HISTORY.append(entry)
    if len(SMS_HISTORY) > 100:
        SMS_HISTORY.pop(0)
    return entry

@app.post("/sms/send")
@app.post("/api/sms/send")
async def send_sms_outbound(request: Request):
    try:
        data = await request.json()
        to_number = data.get("to") or data.get("recipient") or ""
        from_number = data.get("from") or data.get("from_number") or data.get("sender") or ""
        message_text = (data.get("message") or data.get("text") or "").strip()
        translate = data.get("translate", True)

        if not to_number or not message_text:
            return {"success": False, "error": "Recipient phone number and message text are required."}

        client = get_twilio_client()
        if not client:
            logger.error("Twilio client credentials not configured on server")
            return {"success": False, "error": "Twilio server credentials not configured."}

        clean_digits = normalize_phone(to_number)
        clean_to = f"+{clean_digits}"

        # Resolve outbound from number (use customer's selected line or fallback to CALLER_ID)
        outbound_from = CALLER_ID
        if from_number:
            clean_from_digits = re.sub(r'[^0-9]', '', from_number)
            if len(clean_from_digits) == 10:
                outbound_from = f"+1{clean_from_digits}"
            elif len(clean_from_digits) == 11 and clean_from_digits.startswith("1"):
                outbound_from = f"+{clean_from_digits}"
            elif from_number.startswith("+"):
                outbound_from = from_number

        # Cost-Optimized Translation:
        # When translate=True, send ONLY the translated message to the recipient
        # (cuts carrier SMS segments in half vs sending both languages).
        # When translate=False, send the raw original message (cheapest 1-segment SMS).
        translation_text = ""
        full_body = message_text
        if translate:
            src_lang = detect_language(message_text)
            if src_lang != "en":
                translation_text = translate_text(message_text, "auto", "en")
            else:
                translation_text = translate_text(message_text, "en", "es")
            if translation_text:
                full_body = translation_text

        # 1. Primary Attempt via Telnyx (Active carrier while Twilio 10DLC is under review)
        carrier_used = "telnyx"
        msg_sid = None
        msg_status = "sent"
        requested_carrier = (data.get("carrier") or "").lower()

        if requested_carrier == "twilio":
            try:
                msg = client.messages.create(
                    from_=outbound_from,
                    to=clean_to,
                    body=full_body
                )
                carrier_used = "twilio"
                msg_sid = msg.sid
                msg_status = msg.status or "sent"
                logger.info(f"Outbound SMS sent via Twilio to {clean_to}: sid={msg.sid}")
            except Exception as tw_err:
                logger.error(f"Forced Twilio SMS failed: {tw_err}")
                return {"success": False, "error": f"Twilio: {tw_err}"}
        else:
            tel_ok, telnyx_res = send_telnyx_sms(to_number=clean_to, from_number=outbound_from, text=full_body)
            if tel_ok and isinstance(telnyx_res, dict):
                msg_sid = telnyx_res.get("id", f"TLX_{uuid.uuid4().hex[:8]}")
                msg_status = "sent"
                logger.info(f"Outbound SMS dispatched via Telnyx to {clean_to}: sid={msg_sid}")
            else:
                logger.warning(f"Telnyx attempt notice ({telnyx_res}). Falling back to Twilio...")
                try:
                    msg = client.messages.create(
                        from_=outbound_from,
                        to=clean_to,
                        body=full_body
                    )
                    carrier_used = "twilio"
                    msg_sid = msg.sid
                    msg_status = msg.status or "sent"
                    logger.info(f"Outbound SMS sent via Twilio to {clean_to}: sid={msg.sid}")
                except Exception as tw_err:
                    logger.error(f"Both Telnyx and Twilio failed: Telnyx={telnyx_res}, Twilio={tw_err}")
                    return {"success": False, "error": f"Telnyx: {telnyx_res}; Twilio: {tw_err}"}

        record_sms_message(
            direction="outbound",
            from_num=outbound_from,
            to_num=clean_to,
            body=message_text,
            translation=translation_text,
            sid=msg_sid,
            status=msg_status
        )

        return {
            "success": True,
            "sid": msg_sid,
            "carrier": carrier_used,
            "from": outbound_from,
            "to": clean_to,
            "status": msg_status,
            "original": message_text,
            "translation": translation_text,
            "translated": bool(translate and translation_text)
        }
    except Exception as e:
        logger.error(f"Error sending outbound SMS: {e}")
        return {"success": False, "error": str(e)}

@app.get("/sms/status/{sid}")
async def get_sms_status(sid: str):
    client = get_twilio_client()
    if not client:
        return {"error": "Twilio client not configured"}
    try:
        msg = client.messages(sid).fetch()
        return {
            "sid": msg.sid,
            "status": msg.status,
            "error_code": msg.error_code,
            "error_message": msg.error_message,
            "to": msg.to,
            "from": msg.from_,
            "date_sent": str(msg.date_sent),
            "date_updated": str(msg.date_updated)
        }
    except Exception as e:
        return {"error": str(e)}

@app.get("/twilio/numbers")
async def list_twilio_numbers():
    client = get_twilio_client()
    if not client:
        return {"error": "Twilio client not configured"}
    try:
        incoming = client.incoming_phone_numbers.list(limit=50)
        numbers = []
        for n in incoming:
            numbers.append({
                "sid": n.sid,
                "phone_number": n.phone_number,
                "friendly_name": n.friendly_name,
                "voice_url": getattr(n, "voice_url", ""),
                "voice_method": getattr(n, "voice_method", ""),
                "voice_application_sid": getattr(n, "voice_application_sid", ""),
                "sms_url": getattr(n, "sms_url", ""),
                "capabilities": n.capabilities
            })
        return {"numbers": numbers}
    except Exception as e:
        return {"error": str(e)}

@app.get("/twilio/numbers/configure")
@app.post("/twilio/numbers/configure")
async def configure_twilio_numbers():
    """
    Ensures ALL Twilio phone numbers are explicitly configured with the Cloud Run /voice/inbound and /sms webhooks.
    Clears voice_application_sid so it doesn't hijack incoming calls into /voice/outbound.
    """
    client = get_twilio_client()
    if not client:
        return {"error": "Twilio client not configured"}
    try:
        incoming = client.incoming_phone_numbers.list(limit=50)
        updated = []
        target_voice_url = f"{PUBLIC_BASE_URL}/voice/inbound"
        target_sms_url = f"{PUBLIC_BASE_URL}/sms"
        for n in incoming:
            logger.info(f"Configuring Twilio incoming number {n.phone_number} -> {target_voice_url}")
            n.update(
                voice_url=target_voice_url,
                voice_method="POST",
                sms_url=target_sms_url,
                sms_method="POST",
                voice_application_sid=""
            )
            updated.append({
                "sid": n.sid,
                "phone_number": n.phone_number,
                "friendly_name": n.friendly_name,
                "voice_url": target_voice_url,
                "sms_url": target_sms_url
            })
        return {"success": True, "count": len(updated), "configured": updated}
    except Exception as e:
        logger.error(f"Error configuring Twilio numbers: {e}")
        return {"success": False, "error": str(e)}

# ==========================================
# 3B. REAL-TIME NUMBER SEARCH & AUTOMATED PROVISIONING
# ==========================================
TEXAS_CURATED_NUMBERS = {
    "832": [
        {"phone_number": "+18324106674", "friendly_name": "(832) 410-6674", "locality": "Houston", "region": "TX"},
        {"phone_number": "+18325091244", "friendly_name": "(832) 509-1244", "locality": "Houston", "region": "TX"},
        {"phone_number": "+18327368819", "friendly_name": "(832) 736-8819", "locality": "Pasadena", "region": "TX"}
    ],
    "713": [
        {"phone_number": "+17135894412", "friendly_name": "(713) 589-4412", "locality": "Houston", "region": "TX"},
        {"phone_number": "+17134291880", "friendly_name": "(713) 429-1880", "locality": "Houston", "region": "TX"}
    ],
    "210": [
        {"phone_number": "+12107581194", "friendly_name": "(210) 758-1194", "locality": "San Antonio", "region": "TX"},
        {"phone_number": "+12109424238", "friendly_name": "(210) 942-4238", "locality": "San Antonio", "region": "TX"}
    ],
    "512": [
        {"phone_number": "+15126489102", "friendly_name": "(512) 648-9102", "locality": "Austin", "region": "TX"},
        {"phone_number": "+15128903415", "friendly_name": "(512) 890-3415", "locality": "Austin", "region": "TX"}
    ],
    "214": [
        {"phone_number": "+12147365540", "friendly_name": "(214) 736-5540", "locality": "Dallas", "region": "TX"},
        {"phone_number": "+12148193021", "friendly_name": "(214) 819-3021", "locality": "Dallas", "region": "TX"}
    ],
    "844": [
        {"phone_number": "+18449124420", "friendly_name": "(844) 912-4420", "locality": "Nationwide", "region": "US"},
        {"phone_number": "+18887203901", "friendly_name": "(888) 720-3901", "locality": "Nationwide", "region": "US"}
    ]
}

@app.get("/api/numbers/available")
def search_available_numbers(area_code: Optional[str] = "832", type: Optional[str] = "local", limit: int = 6):
    clean_code = re.sub(r'[^0-9]', '', area_code or '832')
    is_toll_free = (type == "toll_free" or clean_code in ["800", "888", "877", "866", "855", "844", "833"])

    # 1. Primary: Search Telnyx live available numbers pool (Telnyx is default provider)
    telnyx_nums = search_telnyx_numbers(clean_code, is_toll_free, limit=limit)
    if telnyx_nums:
        return {"success": True, "source": "telnyx_live", "numbers": telnyx_nums}

    # 2. Secondary fallback: Twilio
    client = get_twilio_client()
    if client:
        try:
            if is_toll_free:
                available = client.available_phone_numbers("US").toll_free.list(limit=limit)
            else:
                available = client.available_phone_numbers("US").local.list(
                    area_code=int(clean_code) if clean_code else 832,
                    limit=limit
                )
            if available:
                results = []
                for num in available:
                    results.append({
                        "phone_number": num.phone_number,
                        "friendly_name": num.friendly_name,
                        "locality": num.locality or ("Nationwide" if is_toll_free else "Texas"),
                        "region": num.region or ("US" if is_toll_free else "TX"),
                        "postal_code": getattr(num, 'postal_code', ''),
                        "type": "Toll-Free" if is_toll_free else "Local Texas Line"
                    })
                return {"success": True, "source": "twilio_live", "numbers": results}
        except Exception as e:
            logger.warning(f"Twilio live number search failed: {e}")

    # 3. Fallback to curated Texas catalog
    fallback = TEXAS_CURATED_NUMBERS.get(clean_code) or TEXAS_CURATED_NUMBERS.get("832", [])
    formatted = []
    for f in fallback:
        formatted.append({
            "phone_number": f["phone_number"],
            "friendly_name": f["friendly_name"],
            "locality": f["locality"],
            "region": f["region"],
            "type": "Toll-Free" if is_toll_free else "Local Texas Line"
        })
    return {"success": True, "source": "curated_pool", "numbers": formatted}

# ==========================================
# AMESTX ACTIVE TEXAS TRIAL POOL (5 Lines)
# Pre-allocated on Telnyx for 15-day free trials ($0 carrier cost per new trial)
# ==========================================
TRIAL_NUMBER_POOL = [
    {
        "phone_number": "+18329407003",
        "friendly_name": "(832) 940-7003",
        "locality": "Houston (832)",
        "region": "TX",
        "area_code": "832",
        "type": "Texas Trial Line (832)",
        "id": "d14e1efe-8a09-470f-9646-d0115fa8573b"
    },
    {
        "phone_number": "+17132508692",
        "friendly_name": "(713) 250-8692",
        "locality": "Houston (713)",
        "region": "TX",
        "area_code": "713",
        "type": "Texas Trial Line (713)",
        "id": "34340df8-2f23-4292-8cdf-5e673c105090"
    },
    {
        "phone_number": "+13467608647",
        "friendly_name": "(346) 760-8647",
        "locality": "Houston (346)",
        "region": "TX",
        "area_code": "346",
        "type": "Texas Trial Line (346)",
        "id": "1c14fcc3-5dbd-44de-8e4b-c55c534427cb"
    },
    {
        "phone_number": "+14698980915",
        "friendly_name": "(469) 898-0915",
        "locality": "Dallas (469)",
        "region": "TX",
        "area_code": "469",
        "type": "Texas Trial Line (469)",
        "id": "08d90f70-f5fb-41b4-ba84-99f3ba012fbf"
    },
    {
        "phone_number": "+15129578724",
        "friendly_name": "(512) 957-8724",
        "locality": "Austin (512)",
        "region": "TX",
        "area_code": "512",
        "type": "Texas Trial Line (512)",
        "id": "323242a0-f189-46c0-bd26-43e01dec0e5b"
    }
]

def assign_trial_pool_number(preferred_number: str = "") -> dict:
    """
    Assigns an active line from our pre-purchased 5-line Texas Trial Pool.
    Eliminates carrier charges for free-trial signups.
    """
    trials = load_trials()
    now = datetime.datetime.now(datetime.timezone.utc)

    occupied = set()
    for t in trials:
        if t.get("status") == "active":
            exp_str = t.get("expires_at")
            if exp_str:
                try:
                    exp_dt = datetime.datetime.fromisoformat(exp_str)
                    if exp_dt > now:
                        occupied.add(t.get("phone_number"))
                except Exception:
                    pass

    # If preferred number is directly in pool and available
    clean_pref = re.sub(r'[^0-9]', '', preferred_number or '')
    for item in TRIAL_NUMBER_POOL:
        item_clean = re.sub(r'[^0-9]', '', item["phone_number"])
        if clean_pref and (clean_pref in item_clean) and item["phone_number"] not in occupied:
            return item

    # Find next unoccupied pool number
    for item in TRIAL_NUMBER_POOL:
        if item["phone_number"] not in occupied:
            return item

    # If all occupied, rotate across pool
    idx = len(trials) % len(TRIAL_NUMBER_POOL)
    return TRIAL_NUMBER_POOL[idx]

@app.post("/api/checkout/provision")
async def provision_customer_line(request: Request):
    """
    Automated line purchasing & multi-tenant provisioning endpoint.
    Invoked upon successful checkout or trial start.
    Free trials are assigned from the pre-allocated Texas Trial Pool ($0 carrier cost).
    Paid checkouts order dedicated lines on Telnyx.
    """
    try:
        data = await request.json()
    except Exception:
        body = await request.body()
        data = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
        data = {k: v[0] if isinstance(v, list) else v for k, v in data.items()}

    selected_number = (data.get("phone_number") or data.get("number") or "").strip()
    company_name = (data.get("company_name") or data.get("company") or "Valued Client").strip()
    email = (data.get("email") or "").strip().lower()
    name = (data.get("name") or data.get("admin_name") or "Administrator").strip()
    forwarding_phone = (data.get("forwarding_phone") or data.get("phone") or "").strip()
    plan = (data.get("plan") or "pro").strip().lower()
    paypal_order_id = (data.get("order_id") or data.get("paypal_order_id") or f"PAYPAL-TRIAL-{uuid.uuid4().hex[:6].upper()}").strip()

    if not selected_number or not email:
        return {"success": False, "error": "Selected phone number and email are required."}

    purchased_sid = None
    purchase_mode = "simulated"

    is_trial = paypal_order_id.startswith("PAYPAL-TRIAL") or (data.get("is_trial") is True) or (plan in ["trial", "free_trial"])

    if is_trial:
        # 1. FREE TRIAL: Assign from the pre-allocated 5-line Texas Trial Pool ($0 carrier cost!)
        pool_item = assign_trial_pool_number(selected_number)
        selected_number = pool_item["phone_number"]
        purchased_sid = pool_item["id"]
        purchase_mode = "trial_pool"
        logger.info(f"Assigned Texas Trial Pool line {selected_number} to {company_name} ({email}) - zero carrier cost.")
    else:
        # 2. PAID SUBSCRIPTION: Order real dedicated line via Telnyx (Default Provider)
        logger.info(f"Provisioning real line {selected_number} via Telnyx (default provider) for paid customer {company_name} ({email})...")
        tel_ok, tel_res = order_telnyx_number(selected_number)
        if tel_ok and isinstance(tel_res, dict):
            purchased_sid = tel_res.get("id", f"TLX_{uuid.uuid4().hex[:8]}")
            purchase_mode = "telnyx_live"
            logger.info(f"Successfully ordered Telnyx number {selected_number} (ID: {purchased_sid})")
        else:
            logger.info(f"Telnyx order notice ({tel_res}). Attempting Twilio fallback...")
            client = get_twilio_client()
            if client:
                try:
                    purchased = client.incoming_phone_numbers.create(
                        phone_number=selected_number,
                        friendly_name=f"{company_name} ({plan.title()})",
                        voice_application_sid=TWILIO_TWIML_APP_SID,
                        sms_url=f"{PUBLIC_BASE_URL}/sms",
                        sms_method="POST",
                        voice_url=f"{PUBLIC_BASE_URL}/voice/inbound",
                        voice_method="POST"
                    )
                    purchased_sid = purchased.sid
                    purchase_mode = "twilio_live"
                    logger.info(f"Successfully purchased Twilio number {selected_number} (SID: {purchased_sid})")
                except Exception as tw_err:
                    logger.error(f"Twilio order notice: {tw_err}. Setting up assigned virtual line...")
                    purchased_sid = f"PN_assigned_{uuid.uuid4().hex[:8]}"
                    purchase_mode = "assigned_existing"
            else:
                purchased_sid = f"PN_assigned_{uuid.uuid4().hex[:8]}"
                purchase_mode = "assigned_existing"

    now = datetime.datetime.now(datetime.timezone.utc)
    trial_days = 3 if is_trial else 30
    expires_at = now + datetime.timedelta(days=trial_days)
    account_id = f"act_{uuid.uuid4().hex[:8]}"

    plan_key = "trial" if is_trial else ("standard" if ("standard" in plan or "19" in plan) else "pro_bilingual")
    usage_info = set_account_plan(account_id, plan_key)

    customer_record = {
        "account_id": account_id,
        "company_name": company_name,
        "name": name,
        "email": email,
        "phone_number": selected_number,
        "phone_sid": purchased_sid,
        "forwarding_phone": normalize_phone(forwarding_phone) if forwarding_phone else "",
        "plan": plan_key,
        "paypal_order_id": paypal_order_id,
        "started_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "days_left": trial_days,
        "mode": purchase_mode,
        "status": "active"
    }

    trials = load_trials()
    trials.append(customer_record)
    save_trials(trials)

    return {
        "success": True,
        "account_id": account_id,
        "company_name": company_name,
        "name": name,
        "email": email,
        "phone_number": selected_number,
        "plan": plan_key,
        "usage": usage_info,
        "forwarding_phone": customer_record["forwarding_phone"],
        "purchase_mode": purchase_mode,
        "redirect_url": f"voice-app.html?account={account_id}&phone={urllib.parse.quote(selected_number)}&company={urllib.parse.quote(company_name)}"
    }

@app.post("/api/customer/login")
async def customer_login(request: Request):
    try:
        data = await request.json()
    except Exception:
        body = await request.body()
        data = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
        data = {k: v[0] if isinstance(v, list) else v for k, v in data.items()}

    query = (data.get("identifier") or data.get("email") or data.get("phone") or "").strip().lower()
    clean_query_num = normalize_phone(query)

    trials = load_trials()
    matched = None
    for t in trials:
        if t.get("email") and t.get("email").lower() == query:
            matched = t
            break
        if clean_query_num and normalize_phone(t.get("phone_number")) == clean_query_num:
            matched = t
            break
        if clean_query_num and normalize_phone(t.get("phone")) == clean_query_num:
            matched = t
            break

    if not matched:
        return {"success": False, "error": "No active line found for that email or number. Please subscribe or register."}

    return {
        "success": True,
        "customer": matched,
        "redirect_url": f"voice-app.html?account={matched.get('account_id')}&phone={urllib.parse.quote(matched.get('phone_number') or matched.get('phone', ''))}&company={urllib.parse.quote(matched.get('company_name') or matched.get('company', 'Company'))}"
    }

@app.get("/sms/history")
async def get_sms_history(phone: Optional[str] = None):
    clean_target = normalize_phone(phone) if phone else None
    if not clean_target:
        return {"messages": SMS_HISTORY[-30:]}
    filtered = [
        m for m in SMS_HISTORY
        if m["to"] == clean_target or m["from"] == clean_target
    ]
    return {"messages": filtered}

def forward_sms_to_cell(from_number: str, to_number: str, message_body: str, translation: str = ""):
    """
    Forwards any incoming customer SMS to the user's active mobile phone number (e.g. +18323908863).
    """
    try:
        fwd_cfg = load_forwarding_settings()
        if not fwd_cfg.get("enabled", True) or not fwd_cfg.get("sms", True):
            logger.info("SMS forwarding to cell is disabled in settings.")
            return

        raw_fwd = fwd_cfg.get("phone", "")
        if not raw_fwd:
            return

        clean_target = normalize_phone(raw_fwd)
        clean_from = normalize_phone(from_number)

        # Avoid loop if sender is the forwarding cell itself
        if clean_from == clean_target:
            logger.info(f"SMS from {from_number} is the target cell itself ({clean_target}). Skipping forward.")
            return

        target_fwd = f"+{clean_target}"
        fwd_text = f"[Amestx SMS from {from_number}]: {message_body}"
        if translation and translation.strip().lower() != message_body.strip().lower():
            fwd_text += f"\n[EN]: {translation}"

        logger.info(f"Forwarding inbound SMS from {from_number} to Cell {target_fwd}...")

        # 1. Try sending via Telnyx
        tel_ok, tel_res = send_telnyx_sms(to_number=target_fwd, text=fwd_text)
        if tel_ok and isinstance(tel_res, dict):
            logger.info(f"SMS forwarded to {target_fwd} via Telnyx (id: {tel_res.get('id')})")
            return

        # 2. Fallback to Twilio via Master Toll-Free line (+18448263789)
        client = get_twilio_client()
        if client:
            try:
                msg = client.messages.create(
                    from_=CALLER_ID,  # +18448263789
                    to=target_fwd,
                    body=fwd_text
                )
                logger.info(f"SMS forwarded to {target_fwd} via Twilio ({CALLER_ID}, sid: {msg.sid})")
            except Exception as tw_err:
                logger.warning(f"Twilio SMS forward notice: {tw_err}")
    except Exception as e:
        logger.error(f"Error in forward_sms_to_cell: {e}")

@app.post("/sms")
@app.post("/sms/inbound")
async def sms_inbound(request: Request):
    body_bytes = await request.body()
    parsed = urllib.parse.parse_qs(body_bytes.decode("utf-8", errors="replace"))
    body_text = parsed.get("Body", [""])[0].strip()
    from_number = parsed.get("From", [""])[0]
    to_number = parsed.get("To", [""])[0]

    if not body_text:
        return PlainResponse(content="<Response></Response>", media_type="application/xml")

    clean_from_digits = normalize_phone(from_number)
    lang = detect_language(body_text)
    if lang != "en":
        trans = translate_text(body_text, "auto", "en")
    else:
        trans = translate_text(body_text, "en", "es")

    logger.info(f"SMS from {from_number} to {to_number}: '{body_text}' -> '{trans}'")

    # Record in history
    record_sms_message(
        direction="inbound",
        from_num=from_number,
        to_num=to_number or CALLER_ID,
        body=body_text,
        translation=trans,
        status="received"
    )

    # Automatically forward to configured cell phone (if enabled)
    forward_sms_to_cell(from_number, to_number, body_text, trans)

    # Cost-Saver: Do not bounce back a paid auto-reply SMS to the sender
    return PlainResponse(content="<Response></Response>", media_type="application/xml")

@app.post("/telnyx/sms")
async def telnyx_inbound_sms(request: Request):
    """
    Handles inbound SMS and delivery status callbacks from Telnyx carrier.
    Parses Telnyx v2 webhook format and translates automatically.
    """
    try:
        body = await request.json()
        data = body.get("data", {})
        event_type = data.get("event_type", "")
        payload = data.get("payload", {})

        # Handle delivery status receipts (message.sent, message.finalized) without creating duplicate inbound records
        if event_type and event_type != "message.received":
            msg_id = payload.get("id", "")
            to_status = payload.get("to", [{}])[0].get("status", "sent")
            logger.info(f"Telnyx delivery receipt ({event_type}) for {msg_id}: status={to_status}")
            for msg in reversed(SMS_HISTORY):
                if msg.get("id") == msg_id:
                    msg["status"] = to_status
                    break
            return {"status": "status_updated", "event_type": event_type}

        from_number = payload.get("from", {}).get("phone_number", "")
        to_number = payload.get("to", [{}])[0].get("phone_number", "")
        message_body = payload.get("text", "").strip()

        if not message_body:
            return {"status": "ignored_empty"}

        clean_from = "+" + normalize_phone(from_number)
        clean_to = "+" + normalize_phone(to_number)
        logger.info(f"Inbound Telnyx SMS from {clean_from} to {clean_to}: '{message_body}'")

        src_lang = detect_language(message_body)
        if src_lang != "en":
            translated_text = translate_text(message_body, "auto", "en")
        else:
            translated_text = translate_text(message_body, "en", "es")

        record_sms_message(
            direction="inbound",
            from_num=clean_from,
            to_num=clean_to,
            body=message_body,
            translation=translated_text,
            sid=payload.get("id", f"TLX_IN_{uuid.uuid4().hex[:6]}")
        )

        # Automatically forward to configured cell phone (if enabled)
        forward_sms_to_cell(clean_from, clean_to, message_body, translated_text)

        # Cost-Saver: Do NOT send a paid bounce-back translation SMS to the sender.
        # The English translation is shown directly inside the Amestx Voice app.
        return {"status": "success", "carrier": "telnyx"}
    except Exception as e:
        logger.error(f"Error handling Telnyx inbound SMS: {e}")
        return {"status": "error", "error": str(e)}

@app.get("/audio/{filename}")
def get_audio(filename: str):
    clean_name = re.sub(r'[^a-zA-Z0-9_\-\.]', '', filename)
    file_path = os.path.join(AUDIO_DIR, clean_name)
    if os.path.exists(file_path):
        return FileResponse(file_path, media_type="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})
    return PlainResponse(content="Audio not found", status_code=404)

# ==========================================
# 4. 15-DAY FREE TRIAL REGISTRATION & MONITORING
# ==========================================
TRIALS_FILE = os.path.join(os.path.dirname(__file__), "trials_db.json")

def load_trials():
    if os.path.exists(TRIALS_FILE):
        try:
            with open(TRIALS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []

def save_trials(trials):
    try:
        with open(TRIALS_FILE, "w", encoding="utf-8") as f:
            json.dump(trials, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving trials: {e}")

@app.post("/trial/register")
async def register_trial(request: Request):
    """
    Registers a new 15-day free trial user.
    """
    try:
        data = await request.json()
    except Exception:
        body = await request.body()
        data = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
        data = {k: v[0] if isinstance(v, list) else v for k, v in data.items()}

    email = (data.get("email") or "").strip().lower()
    first_name = (data.get("firstName") or data.get("first_name") or "").strip()
    last_name = (data.get("lastName") or data.get("last_name") or "").strip()
    phone = (data.get("phone") or "").strip()
    company = (data.get("company") or "").strip()
    area_code = (data.get("areaCode") or data.get("area_code") or "844").strip()

    now = datetime.datetime.now(datetime.timezone.utc)
    expires_at = now + datetime.timedelta(days=15)

    trials = load_trials()
    existing = next((t for t in trials if t.get("email") == email and email), None)
    if existing:
        try:
            exp = datetime.datetime.fromisoformat(existing.get("expires_at"))
            days_left = max(0, int((exp - now).total_seconds() // 86400))
        except Exception:
            days_left = 0
        return {
            "status": "existing",
            "message": f"Welcome back, {existing.get('first_name', 'User')}! You have {days_left} days remaining in your trial.",
            "trial": existing,
            "days_left": days_left,
            "is_valid": days_left > 0
        }

    trial_record = {
        "id": str(uuid.uuid4())[:8],
        "first_name": first_name or "Subscriber",
        "last_name": last_name,
        "full_name": f"{first_name} {last_name}".strip() or "Subscriber",
        "email": email,
        "phone": phone,
        "company": company or "Independent",
        "area_code": area_code,
        "started_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "days_total": 15,
        "status": "active"
    }
    trials.append(trial_record)
    save_trials(trials)
    logger.info(f"New 15-day trial registered: {email} | {trial_record['full_name']} | {company} | {phone}")
    return {
        "status": "success",
        "message": f"Welcome to your 15-day free trial, {trial_record['full_name']}!",
        "trial": trial_record,
        "days_left": 15,
        "is_valid": True
    }

@app.get("/trial/list")
def list_trials():
    """
    Returns the list of all trial registrations and their remaining days.
    """
    trials = load_trials()
    now = datetime.datetime.now(datetime.timezone.utc)
    results = []
    for t in trials:
        try:
            exp = datetime.datetime.fromisoformat(t.get("expires_at"))
            diff_sec = (exp - now).total_seconds()
            days_left = max(0, int(diff_sec // 86400))
            is_active = diff_sec > 0
        except Exception:
            days_left = 0
            is_active = False
        results.append({
            **t,
            "days_left": days_left,
            "is_active": is_active
        })
    return {
        "total_trials": len(results),
        "active_trials": sum(1 for r in results if r["is_active"]),
        "trials": sorted(results, key=lambda x: x.get("started_at", ""), reverse=True)
    }

@app.get("/trial/dashboard")
def trial_dashboard():
    """
    Web dashboard to monitor all 15-day free trial users and expiration dates.
    """
    trials = load_trials()
    now = datetime.datetime.now(datetime.timezone.utc)
    rows_html = ""
    active_count = 0
    for t in sorted(trials, key=lambda x: x.get("started_at", ""), reverse=True):
        try:
            exp = datetime.datetime.fromisoformat(t.get("expires_at"))
            diff_sec = (exp - now).total_seconds()
            days_left = max(0, int(diff_sec // 86400))
            is_active = diff_sec > 0
        except Exception:
            days_left = 0
            is_active = False
        if is_active:
            active_count += 1
            badge = f'<span style="background:#dcfce7;color:#15803d;padding:4px 10px;border-radius:12px;font-weight:700;font-size:11px;">Active ({days_left}d left)</span>'
        else:
            badge = '<span style="background:#fee2e2;color:#b91c1c;padding:4px 10px;border-radius:12px;font-weight:700;font-size:11px;">Expired</span>'
        started = t.get("started_at", "")[:10]
        expires = t.get("expires_at", "")[:10]
        rows_html += f"""
        <tr style="border-bottom:1px solid #e2e8f0;">
            <td style="padding:12px;font-weight:600;">{t.get('full_name')}</td>
            <td style="padding:12px;"><a href="mailto:{t.get('email')}" style="color:#2563eb;text-decoration:none;">{t.get('email')}</a></td>
            <td style="padding:12px;"><a href="tel:{t.get('phone')}" style="color:#2563eb;text-decoration:none;">{t.get('phone')}</a></td>
            <td style="padding:12px;">{t.get('company')}</td>
            <td style="padding:12px;color:#64748b;">{started}</td>
            <td style="padding:12px;color:#64748b;">{expires}</td>
            <td style="padding:12px;">{badge}</td>
        </tr>
        """
    if not rows_html:
        rows_html = '<tr><td colspan="7" style="padding:32px;text-align:center;color:#64748b;font-weight:500;">No trial registrations yet.</td></tr>'

    html = f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>Amestx Voice • 15-Day Trial Monitor</title>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f8fafc; color: #0f172a; padding: 32px 16px; margin: 0; }}
            .container {{ max-width: 1040px; margin: 0 auto; }}
            .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 20px; padding: 28px; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.05); }}
            h1 {{ margin: 0 0 6px 0; font-size: 24px; font-weight: 800; }}
            .stats {{ display: flex; gap: 16px; margin: 24px 0; flex-wrap: wrap; }}
            .stat-box {{ background: #f1f5f9; padding: 18px 24px; border-radius: 14px; flex: 1; min-width: 180px; }}
            .stat-val {{ font-size: 32px; font-weight: 900; color: #1e40af; }}
            .stat-label {{ font-size: 11px; font-weight: 700; color: #64748b; text-transform: uppercase; margin-top: 4px; letter-spacing: 0.5px; }}
            table {{ width: 100%; border-collapse: collapse; text-align: left; font-size: 13px; }}
            th {{ background: #f8fafc; padding: 12px; font-size: 11px; text-transform: uppercase; color: #475569; letter-spacing: 0.5px; border-bottom: 2px solid #e2e8f0; font-weight: 800; }}
            .refresh-btn {{ background: #2563eb; color: #fff; border: none; padding: 10px 18px; border-radius: 10px; font-weight: 700; cursor: pointer; font-size: 13px; transition: 0.2s; }}
            .refresh-btn:hover {{ background: #1d4ed8; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="card">
                <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;">
                    <div>
                        <h1>📞 Amestx Voice — Trial Users Monitor</h1>
                        <p style="color:#64748b;margin:0;font-size:13px;">Live monitoring of 15-day free trial registrations, company info, and expiration dates.</p>
                    </div>
                    <button onclick="location.reload()" class="refresh-btn">🔄 Refresh Data</button>
                </div>

                <div class="stats">
                    <div class="stat-box">
                        <div class="stat-val">{len(trials)}</div>
                        <div class="stat-label">Total Users Registered</div>
                    </div>
                    <div class="stat-box">
                        <div class="stat-val" style="color:#15803d;">{active_count}</div>
                        <div class="stat-label">Active 15-Day Trials</div>
                    </div>
                    <div class="stat-box">
                        <div class="stat-val" style="color:#b91c1c;">{len(trials) - active_count}</div>
                        <div class="stat-label">Expired Trials</div>
                    </div>
                </div>

                <div style="overflow-x:auto;">
                    <table>
                        <thead>
                            <tr>
                                <th>Subscriber Name</th>
                                <th>Email</th>
                                <th>Phone</th>
                                <th>Company</th>
                                <th>Started Date</th>
                                <th>Expires Date</th>
                                <th>Status</th>
                            </tr>
                        </thead>
                        <tbody>
                            {rows_html}
                        </tbody>
                    </table>
                </div>
            </div>
        </div>
    </body>
    </html>
    """
    return HTMLResponse(content=html)

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
