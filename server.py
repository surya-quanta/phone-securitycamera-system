from flask import Flask, jsonify, render_template, request, send_from_directory, abort
from flask_socketio import SocketIO, emit, join_room
from werkzeug.serving import make_server, make_ssl_devcert
from datetime import datetime
import hmac
import io
import logging
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

try:
    from PIL import Image, ImageDraw
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

logging.getLogger("werkzeug").setLevel(logging.ERROR)

# ==========================================
# CONFIGURATION
# ==========================================
VIEWER_PASSWORD = os.environ.get("CAM_VIEWER_PASSWORD", "sury-admin")
SECRET_KEY = os.environ.get("CAM_SECRET_KEY", secrets.token_hex(32))

HOST = "0.0.0.0"
PORT = int(os.environ.get("CAM_PORT", 8000))
HTTPS_PORT = int(os.environ.get("CAM_HTTPS_PORT", 8443))

VIDEO_DIR = os.path.abspath("recordings")
TEMP_DIR = os.path.abspath("temp_motion")
CERT_DIR = os.path.abspath("certs")

RECORD_TIMEOUT = 5.0          # Seconds of inactivity before finalizing a clip
MAX_CLIP_DURATION = 600.0     # Auto-split continuous recordings every 10 minutes
AUDIO_BOOST = 4.0             # FFmpeg audio volume multiplier
DEFAULT_FPS = 5.0
MIN_FPS = 1.0
MAX_FPS = 15.0

MIN_FREE_DISK_MB = 300        # Set to 0 to disable auto-pruning

MAX_AUTH_ATTEMPTS = 5
AUTH_LOCKOUT_SECONDS = 60
TOKEN_TTL_SECONDS = 86400

os.makedirs(VIDEO_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)
os.makedirs(CERT_DIR, exist_ok=True)

app = Flask(__name__)
app.config["SECRET_KEY"] = SECRET_KEY
socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode="threading",
    max_http_buffer_size=10 * 1024 * 1024,
)

# ==========================================
# AUDIO CONTAINER MAGIC-BYTE DETECTION
# ==========================================
WEBM_MAGIC = b"\x1a\x45\xdf\xa3"
OGG_MAGIC = b"OggS"


def inspect_audio_packet(blob):
    """Return (fmt, is_start_header, has_ogg_tags) for WebM/Ogg audio packets."""
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < 4:
        return None, False, False
    raw = bytes(blob)
    head = raw[:256]
    if head.startswith(WEBM_MAGIC):
        return "webm", True, True
    if head.startswith(OGG_MAGIC):
        has_head = (b"OpusHead" in raw[:512]) or (b"\x01vorbis" in raw[:512])
        has_tags = (b"OpusTags" in raw[:1024]) or (b"\x03vorbis" in raw[:1024])
        return "ogg", has_head, has_tags
    return None, False, False


# ==========================================
# SMART AUTO-EXPOSURE, YCbCr WDR & GLITCH FILTER
# ==========================================
def build_tone_lut(gamma, gain):
    """Build a 256-entry toe-bounded Reinhard + Gamma LUT for Luminance (Y)."""
    inv_gamma = 1.0 / max(0.45, float(gamma))
    g = max(0.5, float(gain))
    eps = 0.045
    base_zero = pow(eps, inv_gamma)
    denom = pow(1.0 + eps, inv_gamma) - base_zero
    if denom <= 1e-6:
        return list(range(256))

    lut = []
    for i in range(256):
        u = i / 255.0
        if g > 1.0:
            u = (u * g) / (1.0 + u * (g - 1.0))
        elif g < 1.0:
            u = u * g
        u = max(0.0, min(1.0, u))
        out = (pow(u + eps, inv_gamma) - base_zero) / denom
        lut.append(max(0, min(255, int(round(out * 255.0)))))
    return lut


def build_chroma_damp_lut(strength):
    """Pull Cb/Cr gently toward neutral 128 to suppress dark-room blue/purple noise."""
    factor = max(0.55, min(1.0, 1.0 - float(strength)))
    return [max(0, min(255, int(round(128.0 + (i - 128.0) * factor)))) for i in range(256)]


def _hist_percentile(hist, total, pct):
    target = total * pct
    acc = 0
    for idx, count in enumerate(hist):
        acc += count
        if acc >= target:
            return float(idx)
    return 255.0


def analyze_pil_luma(img):
    small = img.convert("L").resize((64, 48))
    hist = small.histogram()
    total = sum(hist) or 1
    p25 = _hist_percentile(hist, total, 0.25)
    p50 = _hist_percentile(hist, total, 0.50)
    p90 = _hist_percentile(hist, total, 0.90)
    mean = sum(i * c for i, c in enumerate(hist)) / total
    clipped_pct = (sum(hist[248:]) / total) * 100.0
    effective = 0.65 * p50 + 0.35 * p25
    return {
        "p25": round(p25, 1),
        "p50": round(p50, 1),
        "p90": round(p90, 1),
        "mean": round(mean, 1),
        "effective": round(effective, 1),
        "clipped_pct": round(clipped_pct, 1),
    }


def draw_server_overlays(img, night_active, hw_ev_enabled, hw_ev):
    draw = ImageDraw.Draw(img)
    w, h = img.size
    clock_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    box_w = min(w - 8, 128)
    box_y0 = max(0, h - 18)
    draw.rectangle([4, box_y0, 4 + box_w, h - 2], fill=(0, 0, 0))
    draw.text((8, box_y0 + 3), clock_str, fill=(245, 248, 250))

    if night_active:
        tag = f"SMART NIGHT EV{hw_ev:+.1f}" if hw_ev_enabled else "SMART WDR NIGHT"
        nv_w = min(w - 8, len(tag) * 6 + 10)
        draw.rectangle([4, 4, 4 + nv_w, 20], fill=(0, 0, 0))
        draw.text((8, 7), tag, fill=(34, 197, 94))


class SmartExposureController:
    """Closed-loop controller driving Android EV and YCbCr luminance-only WDR on KaiOS."""

    BASE_TARGET_LUMA = 102.0
    DEADBAND = 10.0
    HW_SETTLE_SEC = 0.95
    SW_STEP_SEC = 0.45
    MAX_SW_GAMMA = 2.20
    MAX_SW_GAIN = 1.75

    def __init__(self):
        self.capabilities = {
            "platform": "Unknown",
            "has_ev": False,
            "ev_min": 0.0,
            "ev_max": 0.0,
            "ev_step": 0.25,
            "has_brightness": False,
            "br_min": 0.0,
            "br_max": 0.0,
            "br_step": 1.0,
            "has_continuous_mode": False,
        }
        self.hw_ev = 0.0
        self.hw_brightness = None
        self.sw_gamma = 1.0
        self.sw_gain = 1.0
        self.state = "idle"
        self.last_hw_adjust_ts = 0.0
        self.last_sw_adjust_ts = 0.0
        self.last_metrics = {}
        self._lut_key = (1.0, 1.0)
        self._cached_lut = build_tone_lut(1.0, 1.0)
        self._chroma_lut = build_chroma_damp_lut(0.22)
        self._consecutive_blank = 0
        self._last_glitch_log_ts = 0.0

    def detect_corrupted_frame(self, img):
        """Filter out KaiOS/hardware YUV flat-gray and neon-blue block corruptions."""
        small_rgb = img.resize((64, 48))
        small_l = small_rgb.convert("L")
        hist = small_l.histogram()
        total = sum(hist) or 1

        # 1. Flat mid-gray / dropped macroblock screen (excludes true pitch-black 0..3 & white 246..255)
        max_mid_bin = max(hist[4:246])
        mid_ratio = max_mid_bin / total
        if mid_ratio > 0.36:
            return True, "flat_gray_blocks"

        mean = sum(i * c for i, c in enumerate(hist)) / total
        variance = sum(((i - mean) ** 2) * c for i, c in enumerate(hist)) / total
        if variance < 5.5 and 4.0 < mean < 248.0:
            return True, "uniform_blank_frame"

        # 2. Single-frame sudden pitch-zero hardware drop (allows real darkness after 2 frames)
        p95 = _hist_percentile(hist, total, 0.95)
        if p95 <= 2.0:
            self._consecutive_blank += 1
            if self._consecutive_blank <= 2:
                return True, "transient_zero_drop"
        else:
            self._consecutive_blank = 0

        # 3. Severe YUV chroma-plane corruption (neon blue/purple blocks + flat areas)
        pixels = list(small_rgb.getdata())
        glitch_px = 0
        for r, g, b in pixels:
            if b > 95 and (b - g) > 46 and (r < 45 or (r - g) > 44):
                glitch_px += 1
        glitch_ratio = glitch_px / (len(pixels) or 1)
        if glitch_ratio > 0.24 and mid_ratio > 0.14:
            return True, "yuv_blue_glitch"
        if glitch_ratio > 0.42:
            return True, "extreme_blue_screen"

        return False, None

    def update_capabilities(self, caps):
        if not isinstance(caps, dict):
            return
        self.capabilities.update({
            "platform": str(caps.get("platform", "Unknown")),
            "has_ev": bool(caps.get("has_ev", False)),
            "ev_min": float(caps.get("ev_min", 0.0)),
            "ev_max": float(caps.get("ev_max", 0.0)),
            "ev_step": max(0.05, float(caps.get("ev_step", 0.25) or 0.25)),
            "has_brightness": bool(caps.get("has_brightness", False)),
            "br_min": float(caps.get("br_min", 0.0)),
            "br_max": float(caps.get("br_max", 0.0)),
            "br_step": max(1.0, float(caps.get("br_step", 1.0) or 1.0)),
            "has_continuous_mode": bool(caps.get("has_continuous_mode", False)),
        })
        if self.capabilities["has_ev"]:
            self.hw_ev = max(
                self.capabilities["ev_min"],
                min(self.capabilities["ev_max"], float(caps.get("current_ev", 0.0) or 0.0)),
            )
        if self.capabilities["has_brightness"]:
            cur_br = caps.get("current_brightness")
            mid_br = (self.capabilities["br_min"] + self.capabilities["br_max"]) / 2.0
            self.hw_brightness = float(cur_br) if cur_br is not None else mid_br

    def _snap(self, val, vmin, vmax, step):
        clamped = max(vmin, min(vmax, val))
        if step > 0:
            clamped = round(clamped / step) * step
        return round(max(vmin, min(vmax, clamped)), 3)

    def get_target_luma(self, slider_brightness, clipped_pct=0.0):
        target = self.BASE_TARGET_LUMA + (float(slider_brightness) - 100.0) * 0.20
        target = max(55.0, min(170.0, target))
        if clipped_pct > 25.0:
            target = max(65.0, target - (clipped_pct - 25.0) * 0.6)
        return target

    def apply_manual_slider(self, slider_brightness):
        self.state = "manual"
        b = max(50.0, min(500.0, float(slider_brightness)))
        has_ev = self.capabilities["has_ev"]
        ev_min = self.capabilities["ev_min"]
        ev_max = self.capabilities["ev_max"]
        ev_step = self.capabilities["ev_step"]

        if has_ev and ev_max > ev_min:
            if b <= 100.0:
                frac = (100.0 - b) / 50.0
                self.hw_ev = self._snap(ev_min * frac, ev_min, ev_max, ev_step)
                self.sw_gamma = 1.0
                self.sw_gain = 1.0
            elif b <= 250.0:
                frac = (b - 100.0) / 150.0
                self.hw_ev = self._snap(ev_max * frac, ev_min, ev_max, ev_step)
                self.sw_gamma = 1.0
                self.sw_gain = 1.0
            else:
                self.hw_ev = self._snap(ev_max, ev_min, ev_max, ev_step)
                frac = (b - 250.0) / 250.0
                self.sw_gamma = round(1.0 + frac * (self.MAX_SW_GAMMA - 1.0), 2)
                self.sw_gain = round(1.0 + frac * (self.MAX_SW_GAIN - 1.0), 2)
        else:
            if b < 100.0:
                self.sw_gamma = round(0.70 + (b - 50.0) / 50.0 * 0.30, 2)
                self.sw_gain = 1.0
            else:
                frac = (b - 100.0) / 400.0
                self.sw_gamma = round(1.0 + frac * (self.MAX_SW_GAMMA - 1.0), 2)
                self.sw_gain = round(1.0 + frac * (self.MAX_SW_GAIN - 1.0), 2)

        return self.build_camera_command()

    def step_auto(self, raw_metrics, out_metrics, slider_brightness):
        now = time.time()
        effective = float(out_metrics.get("effective", raw_metrics.get("effective", 100.0)))
        clipped = float(out_metrics.get("clipped_pct", raw_metrics.get("clipped_pct", 0.0)))
        target = self.get_target_luma(slider_brightness, clipped)
        error = target - effective

        self.last_metrics = {
            "raw_effective": raw_metrics.get("effective"),
            "out_effective": round(effective, 1),
            "target": round(target, 1),
            "clipped_pct": round(clipped, 1),
        }

        if float(raw_metrics.get("p90", 20.0)) < 3.0:
            return False

        if abs(error) <= self.DEADBAND:
            self.state = "locked"
            return False

        has_ev = self.capabilities["has_ev"] and (self.capabilities["ev_max"] > self.capabilities["ev_min"])
        ev_min = self.capabilities["ev_min"]
        ev_max = self.capabilities["ev_max"]
        ev_step = self.capabilities["ev_step"]
        hw_changed = False

        if error > 0:
            self.state = "brightening"
            at_ev_ceiling = (not has_ev) or (self.hw_ev >= ev_max - (ev_step * 0.5))

            if has_ev and not at_ev_ceiling:
                if (now - self.last_hw_adjust_ts) >= self.HW_SETTLE_SEC:
                    step_ev = max(ev_step, min(0.5, (error / 100.0) * 0.6))
                    new_ev = self._snap(self.hw_ev + step_ev, ev_min, ev_max, ev_step)
                    if new_ev != self.hw_ev:
                        self.hw_ev = new_ev
                        self.last_hw_adjust_ts = now
                        hw_changed = True
            else:
                if (now - self.last_sw_adjust_ts) >= self.SW_STEP_SEC:
                    scale = min(1.0, error / 85.0)
                    new_gamma = round(min(self.MAX_SW_GAMMA, self.sw_gamma + 0.05 + 0.11 * scale), 2)
                    new_gain = round(min(self.MAX_SW_GAIN, self.sw_gain + 0.04 + 0.08 * scale), 2)
                    if new_gamma != self.sw_gamma or new_gain != self.sw_gain:
                        self.sw_gamma = new_gamma
                        self.sw_gain = new_gain
                        self.last_sw_adjust_ts = now
                        if not PIL_AVAILABLE:
                            hw_changed = True
        else:
            self.state = "darkening"
            mag = abs(error)
            if self.sw_gamma > 1.02 or self.sw_gain > 1.02:
                if (now - self.last_sw_adjust_ts) >= (self.SW_STEP_SEC * 0.6):
                    scale = min(1.0, mag / 70.0)
                    new_gamma = round(max(1.0, self.sw_gamma - (0.09 + 0.22 * scale)), 2)
                    new_gain = round(max(1.0, self.sw_gain - (0.07 + 0.16 * scale)), 2)
                    if new_gamma != self.sw_gamma or new_gain != self.sw_gain:
                        self.sw_gamma = new_gamma
                        self.sw_gain = new_gain
                        self.last_sw_adjust_ts = now
                        if not PIL_AVAILABLE:
                            hw_changed = True
            elif has_ev and self.hw_ev > ev_min + (ev_step * 0.5):
                if (now - self.last_hw_adjust_ts) >= self.HW_SETTLE_SEC:
                    step_ev = max(ev_step, min(0.5, (mag / 100.0) * 0.6))
                    new_ev = self._snap(self.hw_ev - step_ev, ev_min, ev_max, ev_step)
                    if new_ev != self.hw_ev:
                        self.hw_ev = new_ev
                        self.last_hw_adjust_ts = now
                        hw_changed = True
            elif (now - self.last_sw_adjust_ts) >= self.SW_STEP_SEC:
                new_gamma = round(max(0.70, self.sw_gamma - 0.07), 2)
                if new_gamma != self.sw_gamma:
                    self.sw_gamma = new_gamma
                    self.last_sw_adjust_ts = now
                    if not PIL_AVAILABLE:
                        hw_changed = True

        return hw_changed

    def get_lut(self):
        key = (self.sw_gamma, self.sw_gain)
        if key != self._lut_key:
            self._cached_lut = build_tone_lut(self.sw_gamma, self.sw_gain)
            self._lut_key = key
        return self._cached_lut

    def needs_software_tone_map(self):
        return abs(self.sw_gamma - 1.0) >= 0.03 or abs(self.sw_gain - 1.0) >= 0.03

    def enhance_jpeg_and_step(self, jpeg_bytes, auto_enabled, slider_brightness):
        """Return (enhanced_bytes_or_None_if_corrupted, cmd_changed)."""
        if not PIL_AVAILABLE:
            return jpeg_bytes, False

        try:
            img = Image.open(io.BytesIO(jpeg_bytes))
            if img.mode != "RGB":
                img = img.convert("RGB")
        except Exception:
            return None, False

        corrupted, reason = self.detect_corrupted_frame(img)
        if corrupted:
            now = time.time()
            if now - self._last_glitch_log_ts > 4.0:
                print(f"🛡️ Dropped corrupted camera frame ({reason})")
                self._last_glitch_log_ts = now
            return None, False

        raw_metrics = analyze_pil_luma(img)
        enhanced_img = img

        if self.needs_software_tone_map():
            # Apply WDR tone curve ONLY to Luminance (Y) so blue/purple chroma noise is never amplified
            ycbcr = img.convert("YCbCr")
            y, cb, cr = ycbcr.split()
            y = y.point(self.get_lut())
            if self.sw_gamma > 1.25:
                cb = cb.point(self._chroma_lut)
                cr = cr.point(self._chroma_lut)
            enhanced_img = Image.merge("YCbCr", (y, cb, cr)).convert("RGB")
            out_metrics = analyze_pil_luma(enhanced_img)
        else:
            out_metrics = raw_metrics

        cmd_changed = False
        if auto_enabled:
            cmd_changed = self.step_auto(raw_metrics, out_metrics, slider_brightness)

        night_active = (self.sw_gamma > 1.12) or (self.hw_ev > 0.5) or (raw_metrics["p50"] < 45)
        draw_server_overlays(
            enhanced_img,
            night_active=night_active,
            hw_ev_enabled=self.capabilities.get("has_ev", False),
            hw_ev=self.hw_ev,
        )

        out_buf = io.BytesIO()
        enhanced_img.save(out_buf, format="JPEG", quality=84, optimize=False)
        return out_buf.getvalue(), cmd_changed

    def build_camera_command(self):
        return {
            "exposureCompensation": self.hw_ev,
            "brightness": self.hw_brightness,
            "swGamma": self.sw_gamma,
            "swGain": self.sw_gain,
            "applyClientLut": not PIL_AVAILABLE,
            "serverDrawsOverlay": PIL_AVAILABLE,
            "nightBoostActive": self.sw_gamma > 1.12 or self.hw_ev > 0.5,
            "state": self.state,
        }

    def summary(self):
        return {
            "state": self.state,
            "hw_ev": self.hw_ev,
            "sw_gamma": self.sw_gamma,
            "sw_gain": self.sw_gain,
            "server_wdr_active": PIL_AVAILABLE,
            "platform": self.capabilities.get("platform"),
            "has_hw_ev": self.capabilities.get("has_ev"),
            "metrics": dict(self.last_metrics),
        }


# ==========================================
# SHARED SERVER STATE
# ==========================================
state_lock = threading.RLock()
encoding_queue = queue.Queue()
shutdown_event = threading.Event()
exposure_ctrl = SmartExposureController()

https_enabled = False
https_server_instance = None

GLOBAL_AUTO_RECORD = True
MANUAL_RECORD = False
FORCE_STREAM = False

is_recording = False
recording_start_ts = None
last_frame_ts = None
current_event_id = None
frame_count = 0
has_audio = False
recording_audio_ext = "webm"

current_audio_header = None
current_audio_header_complete = False
current_audio_header_chunks = 0
current_audio_format = "webm"
last_audio_ts = 0.0

authenticated_sids = set()
camera_sids = set()
valid_tokens = {}
failed_auth_attempts = {}

last_battery_info = {"level": None, "charging": None, "updated_at": None}
current_camera_settings = {"brightness": 100, "auto": True, "sensitivity": 50}

DATE_FOLDER_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MP4_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.mp4$")
CLIP_CROSS_RE = re.compile(r"^rec_(\d{2})-(\d{2})-(\d{2})_to_(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})")
CLIP_SAME_RE = re.compile(r"^rec_(\d{2})-(\d{2})-(\d{2})_to_(\d{2})-(\d{2})-(\d{2})")


# ==========================================
# UTILITY, RECORDINGS INDEX & THUMBNAILS
# ==========================================
def get_local_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"
    finally:
        sock.close()


def ensure_ssl_cert(local_ip):
    base_path = os.path.join(CERT_DIR, "cam_cert")
    cert_path = base_path + ".crt"
    key_path = base_path + ".key"

    if os.path.isfile(cert_path) and os.path.isfile(key_path):
        return cert_path, key_path

    try:
        return make_ssl_devcert(base_path, host=local_ip)
    except Exception:
        pass

    if shutil.which("openssl"):
        try:
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", key_path, "-out", cert_path, "-days", "365",
                    "-subj", f"/CN={local_ip}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            if os.path.isfile(cert_path) and os.path.isfile(key_path):
                return cert_path, key_path
        except Exception:
            pass

    return None, None


def start_https_server(local_ip):
    global https_enabled, https_server_instance
    cert_path, key_path = ensure_ssl_cert(local_ip)
    if not cert_path or not key_path:
        print("ℹ️  HTTPS disabled (install 'cryptography' via pip or 'openssl' for Android HTTPS).")
        return False

    try:
        https_server_instance = make_server(
            HOST,
            HTTPS_PORT,
            app,
            threaded=True,
            ssl_context=(cert_path, key_path),
        )
        t = threading.Thread(target=https_server_instance.serve_forever, daemon=True)
        t.start()
        https_enabled = True
        return True
    except Exception as e:
        print(f"⚠️  Could not start HTTPS listener on port {HTTPS_PORT}: {e}")
        return False


def get_client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def prune_expired_tokens():
    now = time.time()
    expired = [tok for tok, exp in valid_tokens.items() if exp <= now]
    for tok in expired:
        valid_tokens.pop(tok, None)


def issue_auth_token():
    with state_lock:
        prune_expired_tokens()
        token = secrets.token_urlsafe(32)
        valid_tokens[token] = time.time() + TOKEN_TTL_SECONDS
        return token


def is_http_authorized():
    token = (
        request.args.get("token")
        or request.headers.get("X-Auth-Token")
        or request.cookies.get("cam_auth_token")
    )
    if not token:
        return False
    with state_lock:
        prune_expired_tokens()
        return token in valid_tokens


def parse_clip_times(filename):
    m = CLIP_CROSS_RE.match(filename)
    if m:
        start_t = f"{m.group(1)}:{m.group(2)}:{m.group(3)}"
        end_t = f"{m.group(4)} {m.group(5)}:{m.group(6)}:{m.group(7)}"
        return start_t, end_t
    m = CLIP_SAME_RE.match(filename)
    if m:
        start_t = f"{m.group(1)}:{m.group(2)}:{m.group(3)}"
        end_t = f"{m.group(4)}:{m.group(5)}:{m.group(6)}"
        return start_t, end_t
    return "", ""


def normalize_time_filter(t_str, is_end=False):
    t_str = (t_str or "").strip()
    if not t_str:
        return ""
    parts = t_str.split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        sec = "59" if is_end else "00"
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}:{sec}"
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}:{int(parts[2]):02d}"
    return ""


def get_thumb_path(date_folder, filename):
    thumb_dir = os.path.join(VIDEO_DIR, date_folder, ".thumbs")
    return os.path.join(thumb_dir, f"{filename}.jpg")


def save_thumbnail_from_frame(frame_path, date_folder, filename):
    if not os.path.isfile(frame_path):
        return
    thumb_path = get_thumb_path(date_folder, filename)
    os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
    try:
        if PIL_AVAILABLE:
            with Image.open(frame_path) as im:
                im = im.convert("RGB")
                im.thumbnail((320, 240))
                im.save(thumb_path, format="JPEG", quality=75)
        else:
            shutil.copy2(frame_path, thumb_path)
    except Exception:
        pass


def ensure_thumbnail_for_mp4(date_folder, filename, mp4_path):
    thumb_path = get_thumb_path(date_folder, filename)
    if os.path.isfile(thumb_path) and os.path.getsize(thumb_path) > 0:
        return thumb_path

    os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-ss", "0.3", "-i", mp4_path,
                "-vframes", "1", "-vf", "scale=320:-2", "-q:v", "5", thumb_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=6,
        )
        if os.path.isfile(thumb_path) and os.path.getsize(thumb_path) > 0:
            return thumb_path
    except Exception:
        pass
    return None


def cleanup_clip_and_thumb(mp4_path):
    try:
        parent = os.path.dirname(mp4_path)
        fname = os.path.basename(mp4_path)
        thumb_path = os.path.join(parent, ".thumbs", f"{fname}.jpg")
        os.remove(mp4_path)
        if os.path.isfile(thumb_path):
            os.remove(thumb_path)
        thumb_dir = os.path.join(parent, ".thumbs")
        if os.path.isdir(thumb_dir) and not os.listdir(thumb_dir):
            os.rmdir(thumb_dir)
        if parent != os.path.realpath(VIDEO_DIR) and os.path.isdir(parent) and not os.listdir(parent):
            os.rmdir(parent)
        return True
    except OSError:
        return False


def build_output_path(start_ts, end_ts):
    start_dt = datetime.fromtimestamp(start_ts)
    end_dt = datetime.fromtimestamp(max(end_ts, start_ts))

    date_folder = start_dt.strftime("%Y-%m-%d")
    day_dir = os.path.join(VIDEO_DIR, date_folder)
    os.makedirs(day_dir, exist_ok=True)

    start_stamp = start_dt.strftime("%H-%M-%S")
    if end_dt.date() == start_dt.date():
        end_stamp = end_dt.strftime("%H-%M-%S")
    else:
        end_stamp = end_dt.strftime("%Y-%m-%d_%H-%M-%S")

    base_name = f"rec_{start_stamp}_to_{end_stamp}"
    filename = f"{base_name}.mp4"
    full_path = os.path.join(day_dir, filename)

    counter = 1
    while os.path.exists(full_path):
        filename = f"{base_name}_{counter}.mp4"
        full_path = os.path.join(day_dir, filename)
        counter += 1

    return date_folder, filename, full_path


def get_storage_stats():
    total_bytes = 0
    total_clips = 0
    for root, _, files in os.walk(VIDEO_DIR):
        for fname in files:
            if fname.lower().endswith(".mp4"):
                fpath = os.path.join(root, fname)
                try:
                    total_bytes += os.path.getsize(fpath)
                    total_clips += 1
                except OSError:
                    pass

    try:
        usage = shutil.disk_usage(VIDEO_DIR)
        free_mb = round(usage.free / (1024 * 1024), 1)
        total_disk_mb = round(usage.total / (1024 * 1024), 1)
    except OSError:
        free_mb = None
        total_disk_mb = None

    return {
        "recordings_mb": round(total_bytes / (1024 * 1024), 2),
        "total_clips": total_clips,
        "free_disk_mb": free_mb,
        "total_disk_mb": total_disk_mb,
    }


def list_folders_summary():
    """Lightweight folder-only index for fast sidebar rendering."""
    folders = []
    if not os.path.exists(VIDEO_DIR):
        return folders

    date_entries = sorted(
        [d for d in os.listdir(VIDEO_DIR) if DATE_FOLDER_RE.match(d)],
        reverse=True,
    )

    for date_folder in date_entries:
        folder_path = os.path.join(VIDEO_DIR, date_folder)
        if not os.path.isdir(folder_path):
            continue

        mp4s = sorted(
            [f for f in os.listdir(folder_path) if MP4_FILENAME_RE.match(f)],
            reverse=True,
        )
        if not mp4s:
            continue

        total_bytes = 0
        valid_names = []
        for fname in mp4s:
            fpath = os.path.join(folder_path, fname)
            try:
                if os.path.isfile(fpath):
                    total_bytes += os.path.getsize(fpath)
                    valid_names.append(fname)
            except OSError:
                continue

        if not valid_names:
            continue

        newest_start, newest_end = parse_clip_times(valid_names[0])
        oldest_start, _ = parse_clip_times(valid_names[-1])
        folders.append({
            "date": date_folder,
            "count": len(valid_names),
            "total_mb": round(total_bytes / (1024 * 1024), 2),
            "first_time": oldest_start[:5] if oldest_start else "",
            "last_time": (newest_end[-8:-3] if newest_end else newest_start[:5]) if (newest_end or newest_start) else "",
        })

    return folders


def search_recordings_paginated(folder="", date_from="", date_to="", time_from="", time_to="", q="", page=1, per_page=60):
    """Folder-wise and date/time-wise filtered pagination."""
    page = max(1, int(page))
    per_page = max(10, min(100, int(per_page)))
    folder = (folder or "").strip()
    date_from = (date_from or "").strip()
    date_to = (date_to or "").strip()
    t_from = normalize_time_filter(time_from, is_end=False)
    t_to = normalize_time_filter(time_to, is_end=True)
    q_low = (q or "").strip().lower()

    if not os.path.exists(VIDEO_DIR):
        return {"items": [], "page": page, "per_page": per_page, "total": 0, "has_more": False}

    date_entries = sorted(
        [d for d in os.listdir(VIDEO_DIR) if DATE_FOLDER_RE.match(d)],
        reverse=True,
    )

    matched = []
    for date_folder in date_entries:
        if folder and date_folder != folder:
            continue
        if date_from and DATE_FOLDER_RE.match(date_from) and date_folder < date_from:
            continue
        if date_to and DATE_FOLDER_RE.match(date_to) and date_folder > date_to:
            continue

        folder_path = os.path.join(VIDEO_DIR, date_folder)
        if not os.path.isdir(folder_path):
            continue

        for fname in sorted(os.listdir(folder_path), reverse=True):
            if not MP4_FILENAME_RE.match(fname):
                continue

            start_t, end_t = parse_clip_times(fname)
            if t_from or t_to:
                clip_start = start_t or "00:00:00"
                clip_end = end_t[-8:] if len(end_t) >= 8 else clip_start
                if t_from and clip_end < t_from and clip_start < t_from:
                    continue
                if t_to and clip_start > t_to:
                    continue

            if q_low:
                haystack = f"{date_folder} {fname} {start_t} {end_t}".lower()
                if q_low not in haystack:
                    continue

            matched.append((date_folder, fname, start_t, end_t))

    total = len(matched)
    offset = (page - 1) * per_page
    slice_rows = matched[offset : offset + per_page]

    items = []
    for date_folder, fname, start_t, end_t in slice_rows:
        fpath = os.path.join(VIDEO_DIR, date_folder, fname)
        try:
            stat = os.stat(fpath)
        except OSError:
            continue
        items.append({
            "date": date_folder,
            "filename": fname,
            "start_time": start_t,
            "end_time": end_t,
            "size_bytes": stat.st_size,
            "size_mb": round(stat.st_size / (1024 * 1024), 2),
            "modified": stat.st_mtime,
            "url": f"/api/recordings/{date_folder}/{fname}",
            "thumb_url": f"/api/recordings/{date_folder}/{fname}/thumb",
        })

    return {
        "items": items,
        "page": page,
        "per_page": per_page,
        "total": total,
        "has_more": (offset + len(items)) < total,
    }


def enforce_disk_retention():
    if MIN_FREE_DISK_MB <= 0:
        return
    try:
        free_mb = shutil.disk_usage(VIDEO_DIR).free / (1024 * 1024)
    except OSError:
        return
    if free_mb >= MIN_FREE_DISK_MB:
        return

    all_clips = []
    for root, _, files in os.walk(VIDEO_DIR):
        for fname in files:
            if fname.lower().endswith(".mp4"):
                fpath = os.path.join(root, fname)
                try:
                    all_clips.append((os.path.getmtime(fpath), fpath))
                except OSError:
                    pass

    all_clips.sort(key=lambda item: item[0])
    for _, fpath in all_clips:
        if cleanup_clip_and_thumb(fpath):
            try:
                free_mb = shutil.disk_usage(VIDEO_DIR).free / (1024 * 1024)
                if free_mb >= MIN_FREE_DISK_MB:
                    break
            except OSError:
                break


def resolve_safe_recording_path(date_folder, filename):
    if not DATE_FOLDER_RE.match(date_folder) or not MP4_FILENAME_RE.match(filename):
        return None
    candidate = os.path.realpath(os.path.join(VIDEO_DIR, date_folder, filename))
    base = os.path.realpath(VIDEO_DIR)
    if not candidate.startswith(base + os.sep):
        return None
    if not os.path.isfile(candidate):
        return None
    return candidate


def build_system_status_payload():
    with state_lock:
        return {
            "auto_record": GLOBAL_AUTO_RECORD,
            "manual_record": MANUAL_RECORD,
            "force_stream": FORCE_STREAM,
            "is_recording": is_recording,
            "recording_started_at": recording_start_ts,
            "camera_online": len(camera_sids) > 0,
            "camera_count": len(camera_sids),
            "battery": dict(last_battery_info),
            "camera_settings": dict(current_camera_settings),
            "exposure": exposure_ctrl.summary(),
            "pending_encodes": encoding_queue.qsize(),
            "storage": get_storage_stats(),
        }


def register_camera_sid(sid):
    global current_audio_header, current_audio_header_complete, current_audio_header_chunks
    newly_connected = False
    with state_lock:
        if sid not in camera_sids:
            camera_sids.add(sid)
            newly_connected = True
            current_audio_header = None
            current_audio_header_complete = False
            current_audio_header_chunks = 0
            join_room("cameras")
        cam_settings = dict(current_camera_settings)
        force_stream = FORCE_STREAM or MANUAL_RECORD
        exp_cmd = exposure_ctrl.build_camera_command()

    if newly_connected:
        print(f"📷 Camera Node Connected: {sid}")
        socketio.emit("update_camera_settings", cam_settings, to=sid)
        socketio.emit("set_force_stream", {"enabled": force_stream}, to=sid)
        socketio.emit("auto_exposure_adjust", exp_cmd, to=sid)
        socketio.emit(
            "camera_status",
            {"online": True, "count": len(camera_sids)},
            to="authenticated_viewers",
        )


# ==========================================
# RECORDING LIFECYCLE & FFMPEG WORKER
# ==========================================
def finalize_active_recording_locked(reason="timeout"):
    global is_recording, recording_start_ts, last_frame_ts
    global current_event_id, frame_count, has_audio, recording_audio_ext

    if not is_recording or not current_event_id:
        return None

    job = {
        "event_id": current_event_id,
        "temp_path": os.path.join(TEMP_DIR, current_event_id),
        "start_ts": recording_start_ts or time.time(),
        "end_ts": last_frame_ts or time.time(),
        "frame_count": frame_count,
        "has_audio": has_audio,
        "audio_ext": recording_audio_ext,
        "reason": reason,
    }

    is_recording = False
    recording_start_ts = None
    last_frame_ts = None
    current_event_id = None
    frame_count = 0
    has_audio = False
    recording_audio_ext = "webm"

    encoding_queue.put(job)
    return job


def encode_recording_job(job):
    temp_path = job["temp_path"]
    frames = job["frame_count"]
    start_ts = job["start_ts"]
    end_ts = job["end_ts"]
    audio_ext = job.get("audio_ext", "webm")

    if not os.path.exists(temp_path) or frames <= 0:
        shutil.rmtree(temp_path, ignore_errors=True)
        return

    date_folder, filename, output_file = build_output_path(start_ts, end_ts)
    duration = max(end_ts - start_ts, 0.2)
    fps = DEFAULT_FPS if frames <= 2 else max(MIN_FPS, min(MAX_FPS, frames / duration))

    frame_pattern = os.path.join(temp_path, "frame_%06d.jpg")
    mid_idx = max(1, frames // 2)
    mid_frame_path = os.path.join(temp_path, f"frame_{mid_idx:06d}.jpg")

    audio_path = os.path.join(temp_path, f"audio.{audio_ext}")
    if not os.path.isfile(audio_path):
        alt_ext = "ogg" if audio_ext == "webm" else "webm"
        alt_path = os.path.join(temp_path, f"audio.{alt_ext}")
        if os.path.isfile(alt_path):
            audio_path = alt_path

    audio_available = os.path.isfile(audio_path) and os.path.getsize(audio_path) > 0

    print(
        f"🎬 Encoding clip ({frames} frames @ {fps:.2f} fps, "
        f"audio={'yes (' + os.path.basename(audio_path) + ')' if audio_available else 'no'}) -> {date_folder}/{filename}"
    )

    encoded_ok = False
    try:
        if audio_available:
            cmd_av = [
                "ffmpeg", "-y",
                "-framerate", f"{fps:.2f}",
                "-i", frame_pattern,
                "-i", audio_path,
                "-filter:a", f"volume={AUDIO_BOOST}",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "23",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac",
                "-b:a", "128k",
                "-movflags", "+faststart",
                output_file,
            ]
            result = subprocess.run(cmd_av, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            if result.returncode == 0 and os.path.isfile(output_file) and os.path.getsize(output_file) > 0:
                encoded_ok = True
            else:
                err_tail = (result.stderr or "").strip().splitlines()[-3:]
                print(f"⚠️ A/V FFmpeg failed, retrying video-only: {' | '.join(err_tail)}")

        if not encoded_ok:
            cmd_v = [
                "ffmpeg", "-y",
                "-framerate", f"{fps:.2f}",
                "-i", frame_pattern,
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "23",
                "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                output_file,
            ]
            result = subprocess.run(cmd_v, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            if result.returncode == 0 and os.path.isfile(output_file) and os.path.getsize(output_file) > 0:
                encoded_ok = True
            else:
                err_tail = (result.stderr or "").strip().splitlines()[-3:]
                print(f"❌ FFmpeg video-only error: {' | '.join(err_tail)}")

        if encoded_ok:
            save_thumbnail_from_frame(mid_frame_path, date_folder, filename)
            size_bytes = os.path.getsize(output_file)
            print(f"💾 Saved Recording: {date_folder}/{filename} ({size_bytes / (1024 * 1024):.2f} MB)")
            enforce_disk_retention()
            socketio.emit(
                "new_recording",
                {
                    "date": date_folder,
                    "filename": filename,
                    "size_bytes": size_bytes,
                    "size_mb": round(size_bytes / (1024 * 1024), 2),
                    "duration_sec": round(end_ts - start_ts, 1),
                    "url": f"/api/recordings/{date_folder}/{filename}",
                    "thumb_url": f"/api/recordings/{date_folder}/{filename}/thumb",
                    "storage": get_storage_stats(),
                },
                to="authenticated_viewers",
            )
    except FileNotFoundError:
        print("❌ FFmpeg executable not found in PATH! Cannot encode recordings.")
    except Exception as e:
        print(f"❌ Unexpected encoding error: {e}")
    finally:
        shutil.rmtree(temp_path, ignore_errors=True)
        socketio.emit("encoding_status", {"pending": encoding_queue.qsize()}, to="authenticated_viewers")


def encoding_worker():
    while not shutdown_event.is_set() or not encoding_queue.empty():
        try:
            job = encoding_queue.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            encode_recording_job(job)
        finally:
            encoding_queue.task_done()


def check_recording_timeout():
    while not shutdown_event.is_set():
        socketio.sleep(1)
        job = None
        with state_lock:
            if (
                is_recording
                and last_frame_ts is not None
                and (time.time() - last_frame_ts > RECORD_TIMEOUT)
            ):
                job = finalize_active_recording_locked(reason="timeout")

        if job:
            socketio.emit(
                "recording_status",
                {"status": "idle", "pending_encodes": encoding_queue.qsize()},
                to="authenticated_viewers",
            )
            print(f"✅ Motion ended. Queued clip {job['event_id']} for encoding...")


# ==========================================
# HTTP ROUTES & PAGINATED RECORDINGS API
# ==========================================
@app.route("/")
def index():
    return render_template("viewer.html")


@app.route("/phone")
def phone():
    return render_template("phone_camera.html")


@app.route("/api/health")
def api_health():
    return jsonify({
        "status": "ok",
        "version": "V7.4",
        "https_port": HTTPS_PORT if https_enabled else None,
        "server_wdr": PIL_AVAILABLE,
    })


@app.route("/api/recordings/folders", methods=["GET"])
def api_list_folders():
    if not is_http_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify({
        "folders": list_folders_summary(),
        "storage": get_storage_stats(),
    })


@app.route("/api/recordings/search", methods=["GET"])
def api_search_recordings():
    if not is_http_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    result = search_recordings_paginated(
        folder=request.args.get("folder", ""),
        date_from=request.args.get("date_from", ""),
        date_to=request.args.get("date_to", ""),
        time_from=request.args.get("time_from", ""),
        time_to=request.args.get("time_to", ""),
        q=request.args.get("q", ""),
        page=request.args.get("page", 1),
        per_page=request.args.get("per_page", 60),
    )
    result["storage"] = get_storage_stats()
    return jsonify(result)


@app.route("/api/recordings/<date_folder>/<filename>/thumb", methods=["GET"])
def api_serve_thumbnail(date_folder, filename):
    if not is_http_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    safe_mp4 = resolve_safe_recording_path(date_folder, filename)
    if not safe_mp4:
        abort(404)
    thumb_path = ensure_thumbnail_for_mp4(date_folder, filename, safe_mp4)
    if not thumb_path:
        abort(404)
    return send_from_directory(
        os.path.dirname(thumb_path),
        os.path.basename(thumb_path),
        mimetype="image/jpeg",
        max_age=86400,
    )


@app.route("/api/recordings/<date_folder>/<filename>", methods=["GET"])
def api_serve_recording(date_folder, filename):
    if not is_http_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    safe_path = resolve_safe_recording_path(date_folder, filename)
    if not safe_path:
        abort(404)
    download = request.args.get("download") == "1"
    return send_from_directory(
        os.path.dirname(safe_path),
        os.path.basename(safe_path),
        as_attachment=download,
        conditional=True,
        mimetype="video/mp4",
    )


@app.route("/api/recordings/<date_folder>/<filename>", methods=["DELETE"])
def api_delete_recording(date_folder, filename):
    if not is_http_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    safe_path = resolve_safe_recording_path(date_folder, filename)
    if not safe_path:
        return jsonify({"error": "Recording not found"}), 404
    if not cleanup_clip_and_thumb(safe_path):
        return jsonify({"error": "Failed to delete recording"}), 500

    storage = get_storage_stats()
    socketio.emit(
        "recording_deleted",
        {"date": date_folder, "filename": filename, "storage": storage},
        to="authenticated_viewers",
    )
    return jsonify({"deleted": True, "storage": storage})


# ==========================================
# SOCKET.IO AUTHENTICATION & DISCONNECT
# ==========================================
@socketio.on("authenticate")
def handle_auth(data):
    data = data or {}
    client_ip = get_client_ip()
    now = time.time()

    with state_lock:
        record = failed_auth_attempts.get(client_ip, {"count": 0, "locked_until": 0.0})
        if record["locked_until"] > now:
            remaining = int(record["locked_until"] - now) + 1
            emit("auth_fail", {"reason": "locked", "retry_after": remaining})
            return

    provided_pwd = str(data.get("password", ""))
    if hmac.compare_digest(provided_pwd, VIEWER_PASSWORD):
        with state_lock:
            failed_auth_attempts.pop(client_ip, None)
            authenticated_sids.add(request.sid)
            join_room("authenticated_viewers")
            battery_snapshot = dict(last_battery_info)

        token = issue_auth_token()
        emit("auth_success", {"token": token, "version": "V7.4"})
        emit("system_status", build_system_status_payload(), to=request.sid)
        if battery_snapshot["level"] is not None:
            emit("battery_update", battery_snapshot, to=request.sid)
        print(f"✅ Viewer Authenticated: {request.sid} ({client_ip})")
    else:
        with state_lock:
            record = failed_auth_attempts.get(client_ip, {"count": 0, "locked_until": 0.0})
            record["count"] += 1
            if record["count"] >= MAX_AUTH_ATTEMPTS:
                record["locked_until"] = now + AUTH_LOCKOUT_SECONDS
                record["count"] = 0
                print(f"🚫 IP locked out for {AUTH_LOCKOUT_SECONDS}s: {client_ip}")
            failed_auth_attempts[client_ip] = record
        emit("auth_fail", {"reason": "invalid_password"})
        print(f"❌ Failed Login Attempt from: {request.sid} ({client_ip})")


@socketio.on("disconnect")
def handle_disconnect():
    global current_audio_header, current_audio_header_complete, current_audio_header_chunks
    was_camera = False
    remaining_cameras = 0
    with state_lock:
        authenticated_sids.discard(request.sid)
        if request.sid in camera_sids:
            camera_sids.discard(request.sid)
            was_camera = True
            remaining_cameras = len(camera_sids)
            if remaining_cameras == 0:
                current_audio_header = None
                current_audio_header_complete = False
                current_audio_header_chunks = 0

    if was_camera:
        print(f"📴 Camera Node Disconnected: {request.sid}")
        socketio.emit(
            "camera_status",
            {"online": remaining_cameras > 0, "count": remaining_cameras},
            to="authenticated_viewers",
        )


# ==========================================
# VIEWER CONTROLS (SECURED)
# ==========================================
@socketio.on("toggle_auto_record")
def handle_toggle_auto_record(data):
    if request.sid not in authenticated_sids:
        return
    global GLOBAL_AUTO_RECORD
    enabled = bool((data or {}).get("enabled", True))
    with state_lock:
        GLOBAL_AUTO_RECORD = enabled
    emit("auto_record_status", {"enabled": GLOBAL_AUTO_RECORD}, to="authenticated_viewers")


@socketio.on("request_auto_record_status")
def send_auto_record_status():
    if request.sid not in authenticated_sids:
        return
    with state_lock:
        enabled = GLOBAL_AUTO_RECORD
    emit("auto_record_status", {"enabled": enabled}, to=request.sid)


@socketio.on("toggle_manual_record")
def handle_toggle_manual_record(data):
    if request.sid not in authenticated_sids:
        return
    global MANUAL_RECORD
    enabled = bool((data or {}).get("enabled", False))
    job = None
    with state_lock:
        MANUAL_RECORD = enabled
        force_stream = FORCE_STREAM or MANUAL_RECORD
        if not enabled and not GLOBAL_AUTO_RECORD and is_recording:
            job = finalize_active_recording_locked(reason="manual_stop")

    emit("manual_record_status", {"enabled": enabled}, to="authenticated_viewers")
    emit("set_force_stream", {"enabled": force_stream}, to="cameras")

    if job:
        emit(
            "recording_status",
            {"status": "idle", "pending_encodes": encoding_queue.qsize()},
            to="authenticated_viewers",
        )


@socketio.on("toggle_force_stream")
def handle_toggle_force_stream(data):
    if request.sid not in authenticated_sids:
        return
    global FORCE_STREAM
    enabled = bool((data or {}).get("enabled", False))
    with state_lock:
        FORCE_STREAM = enabled
        effective = FORCE_STREAM or MANUAL_RECORD

    emit("force_stream_status", {"enabled": enabled}, to="authenticated_viewers")
    emit("set_force_stream", {"enabled": effective}, to="cameras")


@socketio.on("request_system_status")
def handle_request_system_status():
    if request.sid not in authenticated_sids:
        return
    emit("system_status", build_system_status_payload(), to=request.sid)


@socketio.on("request_folders_list")
def handle_request_folders_list():
    if request.sid not in authenticated_sids:
        return
    emit(
        "folders_list",
        {"folders": list_folders_summary(), "storage": get_storage_stats()},
        to=request.sid,
    )


@socketio.on("set_camera_settings")
def handle_cam_settings(data):
    if request.sid not in authenticated_sids:
        return
    data = data or {}
    brightness = max(50, min(500, int(data.get("brightness", 100))))
    auto_night = bool(data.get("auto", True))
    updated = {"brightness": brightness, "auto": auto_night}
    if "sensitivity" in data:
        updated["sensitivity"] = max(10, min(100, int(data["sensitivity"])))

    exp_cmd = None
    with state_lock:
        current_camera_settings.update(updated)
        settings_copy = dict(current_camera_settings)
        if not auto_night:
            exp_cmd = exposure_ctrl.apply_manual_slider(brightness)
        else:
            exp_cmd = exposure_ctrl.build_camera_command()

    emit("update_camera_settings", settings_copy, to="cameras")
    if exp_cmd:
        emit("auto_exposure_adjust", exp_cmd, to="cameras")


@socketio.on("request_audio_header")
def send_audio_header():
    if request.sid not in authenticated_sids:
        return
    with state_lock:
        header = current_audio_header
        complete = current_audio_header_complete
        recent = (time.time() - last_audio_ts) < 4.0
    if header and complete and recent:
        emit("audio_header", header, to=request.sid)


# ==========================================
# PHONE CAMERA HANDLERS & SMART METERING
# ==========================================
@socketio.on("register_camera")
def handle_register_camera(data=None):
    register_camera_sid(request.sid)
    if isinstance(data, dict) and "battery" in data:
        handle_battery(data["battery"])


@socketio.on("camera_capabilities")
def handle_camera_capabilities(caps):
    register_camera_sid(request.sid)
    with state_lock:
        exposure_ctrl.update_capabilities(caps or {})
        auto_on = current_camera_settings.get("auto", True)
        slider_b = current_camera_settings.get("brightness", 100)
        if not auto_on:
            cmd = exposure_ctrl.apply_manual_slider(slider_b)
        else:
            cmd = exposure_ctrl.build_camera_command()
        summary = exposure_ctrl.summary()

    print(
        f"🎛️ Camera Capabilities ({summary['platform']}): "
        f"HW_EV={summary['has_hw_ev']} | Server_WDR={summary['server_wdr_active']}"
    )
    emit("auto_exposure_adjust", cmd, to=request.sid)


@socketio.on("exposure_telemetry")
def handle_exposure_telemetry(data):
    if not isinstance(data, dict):
        return
    register_camera_sid(request.sid)
    cmd_to_send = None
    with state_lock:
        auto_on = current_camera_settings.get("auto", True)
        slider_b = current_camera_settings.get("brightness", 100)
        if auto_on and (not PIL_AVAILABLE or not data.get("is_streaming")):
            raw_m = {
                "effective": float(data.get("raw_effective", 100.0)),
                "p90": float(data.get("raw_p90", 50.0)),
                "clipped_pct": float(data.get("raw_clipped_pct", 0.0)),
            }
            out_m = {
                "effective": float(data.get("out_effective", raw_m["effective"])),
                "clipped_pct": float(data.get("out_clipped_pct", raw_m["clipped_pct"])),
            }
            if exposure_ctrl.step_auto(raw_m, out_m, slider_b):
                cmd_to_send = exposure_ctrl.build_camera_command()

    if cmd_to_send:
        emit("auto_exposure_adjust", cmd_to_send, to=request.sid)


@socketio.on("battery_status")
def handle_battery(payload):
    register_camera_sid(request.sid)
    if isinstance(payload, dict):
        level = payload.get("level")
        charging = payload.get("charging")
    else:
        level = payload
        charging = None

    with state_lock:
        last_battery_info["level"] = level
        last_battery_info["charging"] = charging
        last_battery_info["updated_at"] = time.time()
        snapshot = dict(last_battery_info)

    emit("battery_update", snapshot, to="authenticated_viewers")


@socketio.on("motion_frame")
def handle_motion(data):
    global is_recording, recording_start_ts, last_frame_ts
    global current_event_id, frame_count, has_audio, recording_audio_ext

    if not data:
        return

    register_camera_sid(request.sid)

    frame_bytes = data
    exp_cmd_to_send = None
    with state_lock:
        auto_on = current_camera_settings.get("auto", True)
        slider_b = current_camera_settings.get("brightness", 100)
        if PIL_AVAILABLE:
            frame_bytes, cmd_changed = exposure_ctrl.enhance_jpeg_and_step(
                data, auto_on, slider_b
            )
            if cmd_changed:
                exp_cmd_to_send = exposure_ctrl.build_camera_command()

    if exp_cmd_to_send:
        emit("auto_exposure_adjust", exp_cmd_to_send, to=request.sid)

    # Drop corrupted / blue-glitch frames before broadcasting or saving
    if frame_bytes is None:
        return

    emit("live_stream", frame_bytes, to="authenticated_viewers")

    now = time.time()
    started_new = False
    split_job = None

    with state_lock:
        should_record = GLOBAL_AUTO_RECORD or MANUAL_RECORD
        if should_record:
            if (
                is_recording
                and recording_start_ts is not None
                and (now - recording_start_ts >= MAX_CLIP_DURATION)
            ):
                split_job = finalize_active_recording_locked(reason="max_duration_split")

            if not is_recording:
                is_recording = True
                recording_start_ts = now
                last_frame_ts = now
                frame_count = 0
                has_audio = False
                recording_audio_ext = current_audio_format
                ts_tag = datetime.fromtimestamp(now).strftime("%Y-%m-%d_%H-%M-%S")
                current_event_id = f"{ts_tag}_{secrets.token_hex(2)}"
                os.makedirs(os.path.join(TEMP_DIR, current_event_id), exist_ok=True)
                started_new = True
                print(f"🚨 Recording Started: {current_event_id}")

            frame_count += 1
            last_frame_ts = now
            frame_path = os.path.join(
                TEMP_DIR, current_event_id, f"frame_{frame_count:06d}.jpg"
            )
            try:
                with open(frame_path, "wb") as f:
                    f.write(frame_bytes)
            except OSError as e:
                print(f"⚠️ Failed writing frame: {e}")

    if split_job:
        print(f"✂️ Max clip duration reached. Split and queued {split_job['event_id']}")

    if started_new:
        socketio.emit(
            "recording_status",
            {"status": "recording", "started_at": now},
            to="authenticated_viewers",
        )


@socketio.on("audio_chunk")
def handle_audio(audio_blob):
    global current_audio_header, current_audio_header_complete, current_audio_header_chunks
    global current_audio_format, last_audio_ts, has_audio, recording_audio_ext

    if not audio_blob:
        return

    raw_bytes = bytes(audio_blob) if isinstance(audio_blob, (bytes, bytearray)) else audio_blob
    now = time.time()
    detected_fmt, is_start_hdr, has_tags = inspect_audio_packet(raw_bytes)
    broadcast_header = None

    with state_lock:
        gap_reset = (now - last_audio_ts) > 2.0
        if detected_fmt:
            current_audio_format = detected_fmt

        if is_start_hdr or (gap_reset and detected_fmt is not None) or current_audio_header is None:
            current_audio_header = raw_bytes
            current_audio_header_chunks = 1
            current_audio_header_complete = (detected_fmt == "webm") or has_tags or (detected_fmt is None)
            print(
                f"🎙️ Audio stream started: format={current_audio_format}, "
                f"chunk={len(raw_bytes)}B, complete={current_audio_header_complete}"
            )
            if current_audio_header_complete:
                broadcast_header = current_audio_header
        elif not current_audio_header_complete and current_audio_format == "ogg":
            # Accumulate split Ogg OpusTags page into complete header
            current_audio_header = current_audio_header + raw_bytes
            current_audio_header_chunks += 1
            if has_tags or current_audio_header_chunks >= 2:
                current_audio_header_complete = True
                broadcast_header = current_audio_header

        last_audio_ts = now

        if is_recording and current_event_id:
            if not has_audio and detected_fmt:
                recording_audio_ext = detected_fmt
            audio_path = os.path.join(TEMP_DIR, current_event_id, f"audio.{recording_audio_ext}")
            try:
                with open(audio_path, "ab") as f:
                    if not has_audio and current_audio_header is not None and not is_start_hdr:
                        f.write(current_audio_header)
                    f.write(raw_bytes)
                has_audio = True
            except OSError as e:
                print(f"⚠️ Failed writing audio chunk: {e}")

    if broadcast_header is not None:
        emit("audio_header", broadcast_header, to="authenticated_viewers")
    emit("live_audio", raw_bytes, to="authenticated_viewers")


# ==========================================
# GRACEFUL SHUTDOWN & ENTRYPOINT
# ==========================================
def handle_shutdown(signum, frame):
    print("\n🛑 Shutting down server gracefully...")
    shutdown_event.set()
    if https_server_instance:
        try:
            https_server_instance.shutdown()
        except Exception:
            pass
    with state_lock:
        job = finalize_active_recording_locked(reason="shutdown")
    if job:
        print(f"💾 Finalizing active recording {job['event_id']} before exit...")
    encoding_queue.join()
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)

    local_ip = get_local_ip()
    ffmpeg_ok = shutil.which("ffmpeg") is not None
    start_https_server(local_ip)

    print("==========================================================")
    print(f"🚨 Security Camera Server V7.4 running:")
    print(f"   HTTP Viewer  (PC/KaiOS) : http://{local_ip}:{PORT}/")
    print(f"   HTTP Camera  (KaiOS)    : http://{local_ip}:{PORT}/phone")
    if https_enabled:
        print(f"   HTTPS Viewer (Android)  : https://{local_ip}:{HTTPS_PORT}/")
        print(f"   HTTPS Camera (Android)  : https://{local_ip}:{HTTPS_PORT}/phone")
    print(f"   Storage                 : {VIDEO_DIR}")
    print(f"   Server WDR + AntiGlitch : {'ENABLED (Pillow YCbCr)' if PIL_AVAILABLE else 'Client Fallback (pip install pillow)'}")
    if not ffmpeg_ok:
        print("⚠️  WARNING: 'ffmpeg' not found in PATH! Recordings cannot be encoded.")
    print("==========================================================")

    if os.path.exists(TEMP_DIR):
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    os.makedirs(TEMP_DIR, exist_ok=True)

    worker_thread = threading.Thread(target=encoding_worker, daemon=True)
    worker_thread.start()
    socketio.start_background_task(check_recording_timeout)

    socketio.run(app, host=HOST, port=PORT, allow_unsafe_werkzeug=True)