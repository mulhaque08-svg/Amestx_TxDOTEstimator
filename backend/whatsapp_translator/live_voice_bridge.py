import asyncio
import base64
import json
import logging
import math
import os
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import aiohttp
from fastapi import WebSocket, WebSocketDisconnect

try:
    import audioop  # Built into Python <=3.12 (Cloud Run uses Python 3.11)
except ImportError:
    audioop = None

logger = logging.getLogger("amestx_live_bridge")

GEMINI_LIVE_WS_BASE = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
DEFAULT_GEMINI_LIVE_MODEL = os.environ.get(
    "GEMINI_LIVE_MODEL", "models/gemini-2.5-flash-native-audio-latest"
)
USAGE_FILE = os.path.join(os.path.dirname(__file__), "accounts_usage.json")

# Plan limits (hard caps protect carrier + AI margins)
PLAN_LIMITS = {
    "trial": {
        "name": "3-Day Free Trial",
        "price": 0.0,
        "trial_days": 3,
        "ai_minutes": 20.0,
        "direct_minutes": 30.0,
        "overage_rate": 0.15,
    },
    "standard": {
        "name": "Standard Business Line",
        "price": 19.0,
        "trial_days": 0,
        "ai_minutes": 0.0,
        "direct_minutes": 1500.0,  # Unlimited* Fair Use
        "overage_rate": 0.15,
    },
    "pro_bilingual": {
        "name": "Pro Bilingual AI",
        "price": 29.0,
        "trial_days": 0,
        "ai_minutes": 150.0,
        "direct_minutes": 1500.0,  # Unlimited* Fair Use
        "overage_rate": 0.15,
    },
}


# ============================================================
# 1. AUDIO TRANSCODING: Telnyx PCMU (8kHz) <-> Gemini PCM (16k/24k)
# ============================================================
def _build_ulaw_decode_table() -> List[int]:
    table = []
    for u in range(256):
        u_inv = ~u & 0xFF
        sign = u_inv & 0x80
        exponent = (u_inv >> 4) & 0x07
        mantissa = u_inv & 0x0F
        sample = ((mantissa << 3) + 0x84) << exponent
        sample -= 0x84
        table.append(-sample if sign else sample)
    return table


_ULAW_DECODE_TABLE = _build_ulaw_decode_table()


def _linear_to_ulaw_sample(sample: int) -> int:
    BIAS = 0x84
    CLIP = 32635
    sign = 0x80 if sample < 0 else 0
    if sample < 0:
        sample = -sample
    if sample > CLIP:
        sample = CLIP
    sample += BIAS
    exponent = 7
    exp_mask = 0x4000
    while exponent > 0 and not (sample & exp_mask):
        exponent -= 1
        exp_mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


def pcmu_8k_to_pcm16_16k(pcmu_bytes: bytes, state=None) -> Tuple[bytes, object]:
    """Decode 8kHz G.711 u-law bytes -> 16kHz 16-bit signed little-endian PCM, preserving ratecv state."""
    if not pcmu_bytes:
        return b"", state
    if audioop is not None:
        pcm8 = audioop.ulaw2lin(pcmu_bytes, 2)
        pcm16, new_state = audioop.ratecv(pcm8, 2, 1, 8000, 16000, state)
        return pcm16, new_state

    # Pure-Python linear interpolation 2x upsample (8kHz -> 16kHz)
    samples = [_ULAW_DECODE_TABLE[b] for b in pcmu_bytes]
    n = len(samples)
    out = [0] * (n * 2)
    for i in range(n):
        s0 = samples[i]
        s1 = samples[i + 1] if i + 1 < n else s0
        out[2 * i] = s0
        out[2 * i + 1] = (s0 + s1) >> 1
    return struct.pack(f"<{len(out)}h", *out), state


def pcm16_24k_to_pcmu_8k(pcm24_bytes: bytes, state=None) -> Tuple[bytes, object]:
    """Downsample 24kHz 16-bit PCM -> 8kHz G.711 u-law bytes for Telnyx RTP, preserving ratecv state."""
    if not pcm24_bytes:
        return b"", state
    # Ensure even byte count (16-bit samples)
    if len(pcm24_bytes) % 2 == 1:
        pcm24_bytes = pcm24_bytes[:-1]
    if not pcm24_bytes:
        return b"", state

    if audioop is not None:
        pcm8, new_state = audioop.ratecv(pcm24_bytes, 2, 1, 24000, 8000, state)
        return audioop.lin2ulaw(pcm8, 2), new_state

    # Pure-Python 3x box-filter downsample (24kHz -> 8kHz) + u-law encode
    count = len(pcm24_bytes) // 2
    samples = struct.unpack(f"<{count}h", pcm24_bytes)
    out = bytearray()
    for i in range(0, count - 2, 3):
        avg = (samples[i] + samples[i + 1] + samples[i + 2]) // 3
        out.append(_linear_to_ulaw_sample(avg))
    return bytes(out), state


# ============================================================
# 1.5 STANDARD US TELEPHONE RINGBACK TONE (440 Hz + 480 Hz)
#     2.0s ON / 4.0s OFF in 8kHz G.711 u-law, 100ms (800-byte) chunks
# ============================================================
def _build_us_ringback_frames() -> List[str]:
    """Pre-computes a 6.0s North American ringback cycle as 60 base64 100ms PCMU frames."""
    sample_rate = 8000
    chunk_samples = 800  # 100ms per frame
    on_samples = int(sample_rate * 2.0)  # 2.0s ringing tone
    off_samples = int(sample_rate * 4.0)  # 4.0s silence
    fade_samples = int(sample_rate * 0.015)  # 15ms click-free fade
    amp = 0.18 * 32767.0  # Comfortable telephony ringback level (~ -19 dBm0)

    ulaw_on = bytearray(on_samples)
    for i in range(on_samples):
        t = i / sample_rate
        env = 1.0
        if i < fade_samples:
            env = i / fade_samples
        elif i > on_samples - fade_samples:
            env = max(0.0, (on_samples - i) / fade_samples)
        val = int(
            (math.sin(2.0 * math.pi * 440.0 * t) + math.sin(2.0 * math.pi * 480.0 * t))
            * 0.5
            * amp
            * env
        )
        ulaw_on[i] = _linear_to_ulaw_sample(val)

    # 0xFF is digital silence in G.711 u-law
    ulaw_cycle = bytes(ulaw_on) + (b"\xff" * off_samples)
    frames: List[str] = []
    for off in range(0, len(ulaw_cycle), chunk_samples):
        chunk = ulaw_cycle[off : off + chunk_samples]
        frames.append(base64.b64encode(chunk).decode("ascii"))
    return frames


_US_RINGBACK_FRAMES_B64 = _build_us_ringback_frames()


# ============================================================
# 2. MINUTE METERING & QUOTA STORE (WALLET PROTECTION)
# ============================================================
def _load_usage_store() -> Dict[str, dict]:
    if os.path.exists(USAGE_FILE):
        try:
            with open(USAGE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Could not read usage store: {e}")
    return {}


def _save_usage_store(store: Dict[str, dict]) -> None:
    try:
        with open(USAGE_FILE, "w", encoding="utf-8") as f:
            json.dump(store, f, indent=2)
    except Exception as e:
        logger.error(f"Could not save usage store: {e}")


def get_account_usage(account_id: str, plan: str = "trial") -> dict:
    """Returns live minute usage & remaining allowance for an account."""
    acct_key = (account_id or "default_owner").strip() or "default_owner"
    plan_key = plan if plan in PLAN_LIMITS else "trial"
    store = _load_usage_store()

    if acct_key not in store:
        cfg = PLAN_LIMITS[plan_key]
        now = datetime.now(timezone.utc)
        expires = (
            (now + timedelta(days=cfg["trial_days"])).isoformat()
            if cfg["trial_days"] > 0
            else (now + timedelta(days=30)).isoformat()
        )
        store[acct_key] = {
            "account_id": acct_key,
            "plan": plan_key,
            "ai_minutes_limit": cfg["ai_minutes"],
            "ai_minutes_used": 0.0,
            "ai_topup_minutes": 0.0,
            "direct_minutes_limit": cfg["direct_minutes"],
            "direct_minutes_used": 0.0,
            "overage_rate": cfg["overage_rate"],
            "created_at": now.isoformat(),
            "period_expires_at": expires,
        }
        _save_usage_store(store)

    rec = store[acct_key]
    total_ai = float(rec.get("ai_minutes_limit", 20.0)) + float(rec.get("ai_topup_minutes", 0.0))
    used_ai = float(rec.get("ai_minutes_used", 0.0))
    rem_ai = max(0.0, round(total_ai - used_ai, 2))

    total_dir = float(rec.get("direct_minutes_limit", 1500.0))
    used_dir = float(rec.get("direct_minutes_used", 0.0))
    rem_dir = max(0.0, round(total_dir - used_dir, 2))

    pct_ai = round((used_ai / total_ai * 100.0), 1) if total_ai > 0 else 100.0

    # Check expiry for 3-day trials
    expired = False
    exp_str = rec.get("period_expires_at")
    if rec.get("plan") == "trial" and exp_str:
        try:
            exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
            if datetime.now(timezone.utc) > exp_dt:
                expired = True
        except Exception:
            pass

    return {
        "account_id": acct_key,
        "plan": rec.get("plan", plan_key),
        "plan_name": PLAN_LIMITS.get(rec.get("plan", plan_key), PLAN_LIMITS["trial"])["name"],
        "ai_minutes_limit": total_ai,
        "ai_minutes_used": round(used_ai, 2),
        "ai_minutes_remaining": 0.0 if expired else rem_ai,
        "ai_percent_used": min(100.0, pct_ai),
        "direct_minutes_limit": total_dir,
        "direct_minutes_used": round(used_dir, 2),
        "direct_minutes_remaining": rem_dir,
        "overage_rate": rec.get("overage_rate", 0.15),
        "period_expires_at": exp_str,
        "trial_expired": expired,
        "warning_80": pct_ai >= 80.0,
        "quota_exceeded": expired or (rem_ai <= 0.05),
    }


def set_account_plan(account_id: str, plan: str) -> dict:
    """Upgrades or initializes an account plan (trial / standard / pro_bilingual)."""
    acct_key = (account_id or "default_owner").strip() or "default_owner"
    plan_key = plan if plan in PLAN_LIMITS else "pro_bilingual"
    cfg = PLAN_LIMITS[plan_key]
    store = _load_usage_store()
    now = datetime.now(timezone.utc)
    days = cfg["trial_days"] if cfg["trial_days"] > 0 else 30

    existing = store.get(acct_key, {})
    store[acct_key] = {
        "account_id": acct_key,
        "plan": plan_key,
        "ai_minutes_limit": cfg["ai_minutes"],
        "ai_minutes_used": 0.0,
        "ai_topup_minutes": float(existing.get("ai_topup_minutes", 0.0)),
        "direct_minutes_limit": cfg["direct_minutes"],
        "direct_minutes_used": 0.0,
        "overage_rate": cfg["overage_rate"],
        "created_at": existing.get("created_at", now.isoformat()),
        "period_expires_at": (now + timedelta(days=days)).isoformat(),
    }
    _save_usage_store(store)
    return get_account_usage(acct_key, plan_key)


def add_topup_minutes(account_id: str, extra_ai_minutes: float) -> dict:
    acct_key = (account_id or "default_owner").strip() or "default_owner"
    get_account_usage(acct_key)
    store = _load_usage_store()
    store[acct_key]["ai_topup_minutes"] = float(store[acct_key].get("ai_topup_minutes", 0.0)) + float(extra_ai_minutes)
    _save_usage_store(store)
    return get_account_usage(acct_key)


def record_call_minutes(account_id: str, duration_seconds: float, is_ai: bool = True) -> dict:
    acct_key = (account_id or "default_owner").strip() or "default_owner"
    mins = max(0.1, round(duration_seconds / 60.0, 2))
    get_account_usage(acct_key)
    store = _load_usage_store()
    field_name = "ai_minutes_used" if is_ai else "direct_minutes_used"
    store[acct_key][field_name] = round(float(store[acct_key].get(field_name, 0.0)) + mins, 2)
    _save_usage_store(store)
    logger.info(f"[METER] Recorded {mins} {'AI' if is_ai else 'Direct'} mins for {acct_key}")
    return get_account_usage(acct_key)


# ============================================================
# 3. TELNYX OUTBOUND TEXML CALL INITIATOR
# ============================================================
def initiate_telnyx_texml_call(
    telnyx_api_key: str,
    texml_app_id: str,
    to_number: str,
    from_number: str,
    texml_url: str,
) -> Tuple[bool, dict]:
    """Starts an outbound Telnyx TeXML call pointing to texml_url."""
    if not telnyx_api_key:
        return False, {"error": "TELNYX_API_KEY not configured"}

    endpoint = f"https://api.telnyx.com/v2/texml/calls/{texml_app_id}"
    form_data = urllib.parse.urlencode(
        {
            "To": to_number,
            "From": from_number,
            "Url": texml_url,
            "UrlMethod": "POST",
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        endpoint,
        data=form_data,
        headers={
            "Authorization": f"Bearer {telnyx_api_key}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return True, json.loads(raw) if raw else {"status": resp.status}
    except urllib.error.HTTPError as he:
        err = he.read().decode("utf-8", errors="replace")
        logger.error(f"Telnyx TeXML call HTTP {he.code}: {err}")
        return False, {"status": he.code, "error": err}
    except Exception as e:
        logger.error(f"Telnyx TeXML call error: {e}")
        return False, {"error": str(e)}


# ============================================================
# 4. LIVE 2-WAY BRIDGE REGISTRY & GEMINI LIVE INTERPRETER
# ============================================================
@dataclass
class CallBridge:
    bridge_id: str
    account_id: str
    plan: str
    from_line: str
    leg_a_phone: str
    leg_b_phone: str
    my_language: str = "auto"  # "auto" | "en" | "es"
    max_ai_seconds: float = 1200.0
    created_at: float = field(default_factory=time.time)
    connected_at: Optional[float] = None
    leg_a_ws: Optional[WebSocket] = None
    leg_b_ws: Optional[WebSocket] = None
    leg_a_stream_id: Optional[str] = None
    leg_b_stream_id: Optional[str] = None
    closed: bool = False
    metered: bool = False
    transcript_log: List[dict] = field(default_factory=list)
    pending_for_a: List[bytes] = field(default_factory=list)
    pending_for_b: List[bytes] = field(default_factory=list)
    a_frames_in: int = 0
    b_frames_in: int = 0
    a_frames_out: int = 0
    b_frames_out: int = 0


ACTIVE_BRIDGES: Dict[str, CallBridge] = {}
RECENT_BRIDGE_SUMMARIES: List[dict] = []


def create_bridge(
    account_id: str,
    from_line: str,
    leg_a_phone: str,
    leg_b_phone: str,
    my_language: str = "auto",
    plan: str = "pro_bilingual",
) -> Tuple[Optional[CallBridge], dict]:
    """Creates a live bridge if the account has remaining AI translation minutes."""
    usage = get_account_usage(account_id, plan=plan)
    # Allow admin/owner bypass for demo line testing if needed, otherwise enforce quota
    is_owner = account_id in ("owner", "admin", "amestx_owner")
    if usage["quota_exceeded"] and not is_owner:
        return None, usage

    max_secs = 3600.0 if is_owner else max(60.0, usage["ai_minutes_remaining"] * 60.0)
    bridge_id = uuid.uuid4().hex[:12]
    bridge = CallBridge(
        bridge_id=bridge_id,
        account_id=account_id,
        plan=usage["plan"],
        from_line=from_line,
        leg_a_phone=leg_a_phone,
        leg_b_phone=leg_b_phone,
        my_language=my_language if my_language in ("auto", "en", "es") else "auto",
        max_ai_seconds=max_secs,
    )
    ACTIVE_BRIDGES[bridge_id] = bridge

    # Cleanup stale bridges older than 2 hours
    cutoff = time.time() - 7200
    for bid in list(ACTIVE_BRIDGES.keys()):
        if ACTIVE_BRIDGES[bid].created_at < cutoff:
            ACTIVE_BRIDGES.pop(bid, None)

    return bridge, usage


def _build_interpreter_instruction(leg: str, my_language: str) -> str:
    """
    Returns strict real-time phone interpreter instructions for Gemini Live Audio.
    Leg A = Account Owner / Caller 1.
    Leg B = Remote Recipient / Caller 2.
    """
    base_rules = (
        "You are a professional real-time phone call voice interpreter for Amestx Voice. "
        "NEVER answer questions, NEVER have a conversation with the speaker, NEVER add commentary, "
        "greetings, or prefixes like 'Translation:'. ONLY speak the exact spoken translation "
        "naturally and concisely, preserving names, phone numbers, dollar amounts, addresses, and "
        "construction/business terminology."
    )
    if my_language == "en":
        if leg == "a":
            return (
                f"{base_rules} The speaker on this line is an English-speaking business user. "
                "Translate everything they say immediately into natural Latin American / US Spanish."
            )
        return (
            f"{base_rules} The speaker on this line may speak Spanish or English. "
            "If they speak Spanish, translate immediately into clear natural American English. "
            "If they already speak English, simply repeat their exact words clearly in English."
        )
    if my_language == "es":
        if leg == "a":
            return (
                f"{base_rules} The speaker on this line is a Spanish-speaking business user. "
                "Translate everything they say immediately into clear natural American English."
            )
        return (
            f"{base_rules} The speaker on this line may speak English or Spanish. "
            "If they speak English, translate immediately into natural Latin American / US Spanish. "
            "If they already speak Spanish, simply repeat their exact words clearly in Spanish."
        )
    # Default: 100% Automatic bidirectional English <-> Spanish detection
    return (
        f"{base_rules} Automatically detect the language of every utterance: "
        "if the speaker speaks English, immediately speak ONLY the natural Spanish translation; "
        "if the speaker speaks Spanish, immediately speak ONLY the natural English translation."
    )


async def handle_telnyx_translate_ws(websocket: WebSocket, bridge_id: str, leg: str):
    """
    Handles one leg ('a' or 'b') of a 2-way Telnyx bidirectional Media Stream,
    streaming inbound speech -> Gemini Live Audio -> translated PCMU audio -> peer leg's WebSocket.
    """
    await websocket.accept()
    leg = leg.lower()
    bridge = ACTIVE_BRIDGES.get(bridge_id)
    if not bridge or leg not in ("a", "b"):
        logger.warning(f"[BRIDGE] Unknown bridge {bridge_id} or leg {leg}")
        await websocket.close(code=1008)
        return

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not gemini_key:
        logger.error("[BRIDGE] GEMINI_API_KEY missing in environment!")
        await websocket.close(code=1011)
        return

    if leg == "a":
        bridge.leg_a_ws = websocket
    else:
        bridge.leg_b_ws = websocket

    if bridge.leg_a_ws and bridge.leg_b_ws and bridge.connected_at is None:
        bridge.connected_at = time.time()
        logger.info(f"[BRIDGE {bridge_id}] Both legs connected! Live 2-way translation started.")

    voice_name = "Puck" if leg == "a" else "Aoede"
    system_prompt = _build_interpreter_instruction(leg, bridge.my_language)
    gemini_uri = f"{GEMINI_LIVE_WS_BASE}?key={gemini_key}"
    model_id = os.environ.get("GEMINI_LIVE_MODEL", DEFAULT_GEMINI_LIVE_MODEL)

    audio_in_queue: asyncio.Queue = asyncio.Queue(maxsize=250)
    stop_event = asyncio.Event()
    stream_started_event = asyncio.Event()
    in_ratecv_state = None
    out_ratecv_state = None

    async def ringback_worker():
        """Plays standard US telephone ringback (440+480Hz, 2s ON / 4s OFF) to Leg A while Leg B is still ringing."""
        if leg != "a":
            return
        try:
            await asyncio.wait_for(stream_started_event.wait(), timeout=10.0)
        except asyncio.TimeoutError:
            return
        if bridge.leg_b_ws is not None or stop_event.is_set() or bridge.closed:
            return

        logger.info(f"[BRIDGE {bridge_id}] Streaming US ringback tone to Leg A while waiting for Leg B...")
        frame_idx = 0
        sent_any = False
        try:
            while bridge.leg_b_ws is None and not stop_event.is_set() and not bridge.closed:
                payload_b64 = _US_RINGBACK_FRAMES_B64[frame_idx]
                frame_idx = (frame_idx + 1) % len(_US_RINGBACK_FRAMES_B64)
                await websocket.send_text(
                    json.dumps({"event": "media", "media": {"payload": payload_b64}})
                )
                sent_any = True
                await asyncio.sleep(0.1)
        except Exception as rb_err:
            logger.debug(f"[BRIDGE {bridge_id}] Ringback stopped: {rb_err}")
        finally:
            if sent_any and not stop_event.is_set() and not bridge.closed:
                try:
                    await websocket.send_text(json.dumps({"event": "clear"}))
                except Exception:
                    pass
                logger.info(f"[BRIDGE {bridge_id}] Leg B answered — cleared Leg A ringback tone.")

    async def send_pcmu_to_peer(pcmu_bytes: bytes):
        """Sends PCMU 8kHz audio cleanly in 800-byte (100ms) RTP frames to the peer leg, or buffers if peer is still answering."""
        if not pcmu_bytes or bridge.closed:
            return
        peer_ws = bridge.leg_b_ws if leg == "a" else bridge.leg_a_ws
        pending_buf = bridge.pending_for_b if leg == "a" else bridge.pending_for_a
        if peer_ws is None:
            if len(pending_buf) < 80:
                pending_buf.append(pcmu_bytes)
            return
        try:
            # Flush any buffered speech from before peer answered
            while pending_buf:
                old_chunk = pending_buf.pop(0)
                for off in range(0, len(old_chunk), 800):
                    part = old_chunk[off:off + 800]
                    await peer_ws.send_text(
                        json.dumps({"event": "media", "media": {"payload": base64.b64encode(part).decode("ascii")}})
                    )
            for off in range(0, len(pcmu_bytes), 800):
                part = pcmu_bytes[off:off + 800]
                await peer_ws.send_text(
                    json.dumps({"event": "media", "media": {"payload": base64.b64encode(part).decode("ascii")}})
                )
                if leg == "a":
                    bridge.b_frames_out += 1
                else:
                    bridge.a_frames_out += 1
        except Exception as send_err:
            logger.warning(f"[BRIDGE {bridge_id}] Peer send error: {send_err}")

    async def telnyx_reader():
        """Reads PCMU frames from Telnyx WebSocket and queues smooth click-free 16kHz PCM for Gemini."""
        nonlocal in_ratecv_state
        pcm_buffer = bytearray()
        try:
            while not stop_event.is_set():
                raw_msg = await websocket.receive_text()
                evt = json.loads(raw_msg)
                etype = evt.get("event")

                if etype == "start":
                    sid = evt.get("stream_id") or evt.get("start", {}).get("stream_id")
                    if leg == "a":
                        bridge.leg_a_stream_id = sid
                    else:
                        bridge.leg_b_stream_id = sid
                    stream_started_event.set()
                    logger.info(f"[BRIDGE {bridge_id}] Leg {leg.upper()} stream started (stream_id={sid})")
                    # Flush any audio already waiting for this leg!
                    my_buf = bridge.pending_for_a if leg == "a" else bridge.pending_for_b
                    while my_buf:
                        queued = my_buf.pop(0)
                        for off in range(0, len(queued), 800):
                            part = queued[off:off + 800]
                            await websocket.send_text(
                                json.dumps({"event": "media", "media": {"payload": base64.b64encode(part).decode("ascii")}})
                            )

                elif etype == "media":
                    if bridge.connected_at and (time.time() - bridge.connected_at) > bridge.max_ai_seconds:
                        logger.warning(f"[BRIDGE {bridge_id}] Hard AI minute cap reached ({bridge.max_ai_seconds}s). Ending call.")
                        stop_event.set()
                        break

                    payload_b64 = evt.get("media", {}).get("payload", "")
                    if not payload_b64:
                        continue
                    if leg == "a":
                        bridge.a_frames_in += 1
                    else:
                        bridge.b_frames_in += 1

                    pcmu = base64.b64decode(payload_b64)
                    pcm16, in_ratecv_state = pcmu_8k_to_pcm16_16k(pcmu, in_ratecv_state)
                    pcm_buffer.extend(pcm16)

                    # Flush every ~100ms (16000 samples/sec * 2 bytes * 0.1s = 3200 bytes)
                    if len(pcm_buffer) >= 3200:
                        chunk = bytes(pcm_buffer)
                        pcm_buffer.clear()
                        try:
                            audio_in_queue.put_nowait(chunk)
                        except asyncio.QueueFull:
                            pass

                elif etype == "stop":
                    logger.info(f"[BRIDGE {bridge_id}] Leg {leg.upper()} received stop event.")
                    stop_event.set()
                    break

        except WebSocketDisconnect:
            logger.info(f"[BRIDGE {bridge_id}] Leg {leg.upper()} disconnected.")
            stop_event.set()
        except Exception as e:
            logger.error(f"[BRIDGE {bridge_id}] Leg {leg.upper()} telnyx_reader error: {e}")
            stop_event.set()

    async def gemini_session_worker():
        """Streams Leg's audio to Gemini Live Audio (fast telephony VAD) and relays translated speech to the PEER leg."""
        nonlocal out_ratecv_state
        try:
            async with aiohttp.ClientSession() as http_sess:
                async with http_sess.ws_connect(gemini_uri, heartbeat=20, timeout=20) as gws:
                    setup_msg = {
                        "setup": {
                            "model": model_id,
                            "generationConfig": {
                                "responseModalities": ["AUDIO"],
                                "speechConfig": {
                                    "voiceConfig": {
                                        "prebuiltVoiceConfig": {"voiceName": voice_name}
                                    }
                                },
                            },
                            "realtimeInputConfig": {
                                "automaticActivityDetection": {
                                    "disabled": False,
                                    "startOfSpeechSensitivity": "START_SENSITIVITY_HIGH",
                                    "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
                                    "prefixPaddingMs": 150,
                                    "silenceDurationMs": 450,
                                }
                            },
                            "inputAudioTranscription": {},
                            "outputAudioTranscription": {},
                            "systemInstruction": {"parts": [{"text": system_prompt}]},
                        }
                    }
                    await gws.send_json(setup_msg)
                    setup_ack = await gws.receive(timeout=15)
                    logger.info(f"[BRIDGE {bridge_id}] Leg {leg.upper()} Gemini Live ready ({setup_ack.type})")

                    async def push_to_gemini():
                        while not stop_event.is_set():
                            try:
                                chunk = await asyncio.wait_for(audio_in_queue.get(), timeout=0.5)
                            except asyncio.TimeoutError:
                                continue
                            # Wait until both legs are connected before translating Leg A speech (prevents translating while Leg B is still ringing)
                            if leg == "a" and bridge.leg_b_ws is None:
                                continue
                            b64_pcm = base64.b64encode(chunk).decode("ascii")
                            await gws.send_json(
                                {
                                    "realtimeInput": {
                                        "mediaChunks": [
                                            {
                                                "mimeType": "audio/pcm;rate=16000",
                                                "data": b64_pcm,
                                            }
                                        ]
                                    }
                                }
                            )

                    async def pull_from_gemini():
                        nonlocal out_ratecv_state
                        async for gmsg in gws:
                            if stop_event.is_set():
                                break
                            if gmsg.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                                continue
                            raw_txt = gmsg.data.decode("utf-8", errors="replace") if isinstance(gmsg.data, bytes) else gmsg.data
                            data = json.loads(raw_txt)
                            sc = data.get("serverContent", {})

                            if "inputTranscription" in sc and sc["inputTranscription"].get("text"):
                                bridge.transcript_log.append(
                                    {"leg": leg, "kind": "heard", "text": sc["inputTranscription"]["text"], "ts": time.time()}
                                )
                            if "outputTranscription" in sc and sc["outputTranscription"].get("text"):
                                bridge.transcript_log.append(
                                    {"leg": leg, "kind": "translated", "text": sc["outputTranscription"]["text"], "ts": time.time()}
                                )

                            mt = sc.get("modelTurn", {})
                            for part in mt.get("parts", []):
                                inline = part.get("inlineData")
                                if inline and "audio/pcm" in inline.get("mimeType", ""):
                                    pcm24 = base64.b64decode(inline["data"])
                                    pcmu_8k, out_ratecv_state = pcm16_24k_to_pcmu_8k(pcm24, out_ratecv_state)
                                    await send_pcmu_to_peer(pcmu_8k)

                    push_task = asyncio.create_task(push_to_gemini())
                    pull_task = asyncio.create_task(pull_from_gemini())
                    done, pending = await asyncio.wait(
                        [push_task, pull_task], return_when=asyncio.FIRST_COMPLETED
                    )
                    for t in pending:
                        t.cancel()
        except Exception as e:
            logger.error(f"[BRIDGE {bridge_id}] Leg {leg.upper()} Gemini worker error: {e}")
            stop_event.set()

    t_telnyx = asyncio.create_task(telnyx_reader())
    t_gemini = asyncio.create_task(gemini_session_worker())
    t_ringback = asyncio.create_task(ringback_worker()) if leg == "a" else None

    try:
        await asyncio.wait([t_telnyx, t_gemini], return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop_event.set()
        for t in (t_telnyx, t_gemini, t_ringback):
            if t is not None and not t.done():
                t.cancel()

        # Record exact AI translated call minutes & save diagnostic summary once per bridge
        if not bridge.metered:
            bridge.metered = True
            elapsed = time.time() - (bridge.connected_at or bridge.created_at)
            if elapsed >= 2.0:
                record_call_minutes(bridge.account_id, elapsed, is_ai=True)
            RECENT_BRIDGE_SUMMARIES.insert(
                0,
                {
                    "bridge_id": bridge.bridge_id,
                    "account_id": bridge.account_id,
                    "leg_a_phone": bridge.leg_a_phone,
                    "leg_b_phone": bridge.leg_b_phone,
                    "my_language": bridge.my_language,
                    "elapsed_seconds": round(elapsed, 1),
                    "a_frames_in": bridge.a_frames_in,
                    "b_frames_in": bridge.b_frames_in,
                    "a_frames_out": bridge.a_frames_out,
                    "b_frames_out": bridge.b_frames_out,
                    "transcript": bridge.transcript_log[-30:],
                    "ended_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            del RECENT_BRIDGE_SUMMARIES[15:]

        # Mark bridge closed and close peer leg cleanly
        bridge.closed = True
        peer_ws = bridge.leg_b_ws if leg == "a" else bridge.leg_a_ws
        if leg == "a":
            bridge.leg_a_ws = None
        else:
            bridge.leg_b_ws = None
        if peer_ws is not None:
            try:
                await peer_ws.close()
            except Exception:
                pass
        if bridge.leg_a_ws is None and bridge.leg_b_ws is None:
            ACTIVE_BRIDGES.pop(bridge_id, None)
            logger.info(f"[BRIDGE {bridge_id}] Cleaned up.")
