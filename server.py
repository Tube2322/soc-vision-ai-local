"""SOC Vision AI — Local Edition Web Server & AI Job Controller.
100% Local (Python stdlib ThreadingHTTPServer + SQLite + Disk Captures).
Zero Cloud / Zero Quota / Zero external web-framework dependencies.
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request as UrlRequest, urlopen as url_open

from config_manager import APP_VERSION, ConfigManager, get_lan_ips
from local_store import LocalStore, clean_cameras, clean_str, sanitize_date, sanitize_id
try:
    from nvr_cameras import discover_and_classify_all_cameras, load_camera_registry, save_camera_registry
except ImportError:
    discover_and_classify_all_cameras = None
    load_camera_registry = lambda _data_dir: []
    save_camera_registry = lambda _data_dir, cams: list(cams or [])

try:
    from soc_intelligence import IntelligenceDB
except ImportError:
    IntelligenceDB = None

try:
    from soc_vision_reid import VehicleMemoryDB, load_camera_zones, save_camera_zones
except ImportError:
    VehicleMemoryDB = None
    load_camera_zones = lambda _data_dir: {}
    save_camera_zones = lambda _data_dir, zones: {}
from tunnel_manager import TunnelManager
from updater import (
    MAX_ZIP_BYTES,
    apply_update_zip_bytes,
    check_remote_update,
    download_and_apply_update,
    spawn_delayed_relaunch,
)
from xlsx_export import build_csv_bytes, build_xlsx_bytes

HOST_NAME = socket.gethostname()[:40]
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
VALID_SPEED_MODES = ("auto", "1", "2", "4", "8", "16")
_CAM_ID_EXTRACT_RE = re.compile(r"FD-OD-\d+-\d+", re.IGNORECASE)
_CAM_ID_VALID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
_TIME_STR_RE = re.compile(r"^\d{2}:\d{2}(:\d{2})?$")
REQUIRED_AI_PKGS = [
    ("cv2", "opencv-python"),
    ("ultralytics", "ultralytics"),
    ("torchvision", "torchvision"),
    ("easyocr", "easyocr"),
    ("requests", "requests"),
]
OPTIONAL_ACCEL_PKGS = [
    ("openvino", "openvino"),
    ("onnxruntime", "onnxruntime"),
]
_B64_JPEG_RE = re.compile(r"^data:image/(jpeg|jpg|png);base64,(.+)$", re.IGNORECASE | re.DOTALL)


def find_compatible_python():
    """Return a Python 3.10-3.12 executable path (prebuilt wheels for torch/easyocr)."""
    if (3, 10) <= sys.version_info[:2] <= (3, 12):
        exe = sys.executable
        if exe.lower().endswith("pythonw.exe"):
            cand = exe[:-11] + "python.exe"
            if os.path.exists(cand):
                return cand
        return exe
    for ver in ("-3.12", "-3.11", "-3.10"):
        try:
            r = subprocess.run(
                ["py", ver, "-c", "import sys; print(sys.executable)"],
                capture_output=True, text=True, timeout=10, creationflags=NO_WIN,
            )
            lines = (r.stdout or "").strip().splitlines()
            if r.returncode == 0 and lines and os.path.exists(lines[-1]):
                return lines[-1]
        except Exception:
            pass
    local = os.environ.get("LOCALAPPDATA", "")
    for cand in (
        os.path.join(local, "Python", "pythoncore-3.12-64", "python.exe"),
        os.path.join(local, "Programs", "Python", "Python312", "python.exe"),
        os.path.join(local, "Python", "pythoncore-3.11-64", "python.exe"),
        os.path.join(local, "Programs", "Python", "Python311", "python.exe"),
    ):
        if cand and os.path.exists(cand):
            return cand
    return None


def probe_missing_ai_packages(py_exe):
    if not py_exe:
        return [pip_name for _, pip_name in REQUIRED_AI_PKGS]
    probe = (
        "import importlib.util, json; "
        "pkgs=[('cv2','opencv-python'),('ultralytics','ultralytics'),('torchvision','torchvision'),('easyocr','easyocr'),('requests','requests')]; "
        "print(json.dumps([p for m,p in pkgs if importlib.util.find_spec(m) is None]))"
    )
    try:
        r = subprocess.run([py_exe, "-c", probe], capture_output=True, text=True, timeout=20, creationflags=NO_WIN)
        if r.returncode == 0 and (r.stdout or "").strip():
            return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return [pip_name for _, pip_name in REQUIRED_AI_PKGS]


def normalize_command(raw):
    c = raw if isinstance(raw, dict) else {}
    op = c.get("op") if c.get("op") in ("start", "stop", "snapshot") else "start"
    mode = c.get("mode") if c.get("mode") in ("live", "playback", "study", "test") else ("test" if op == "snapshot" else "live")
    mission = c.get("mission") if c.get("mission") in ("plate_person", "plate_only", "person_only") else "plate_person"
    try:
        workers = max(1, min(12, int(round(float(c.get("workers") or 10)))))
    except Exception:
        workers = 10
    try:
        dur_min = max(0, min(720, int(round(float(c.get("durationMin") or 0)))))
    except Exception:
        dur_min = 0
    speed_raw = str(c.get("speedMode") or "auto").strip().lower()
    speed_mode = speed_raw if speed_raw in VALID_SPEED_MODES else "auto"
    return {
        "id": sanitize_id(c.get("id") or f"cmd_{int(time.time() * 1000):x}"),
        "op": op,
        "mode": mode,
        "mission": mission,
        "speedMode": speed_mode,
        "date": sanitize_date(c.get("date")) or datetime.now().strftime("%Y-%m-%d"),
        "startTime": clean_str(c.get("startTime"), 12) or "06:00",
        "endTime": clean_str(c.get("endTime"), 12) or "08:00",
        "cameras": clean_cameras(c.get("cameras")),
        "workers": workers,
        "durationMin": dur_min,
        "targetPlate": clean_str(c.get("targetPlate"), 32),
        "targetColor": clean_str(c.get("targetColor"), 20),
        "createdAt": int(time.time() * 1000),
    }


def clean_journeys(raw):
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        out.append({
            "vehicleKey": clean_str(item.get("vehicleKey"), 48),
            "plate": clean_str(item.get("plate"), 32),
            "vehicleType": clean_str(item.get("vehicleType"), 24),
            "vehicleColor": clean_str(item.get("vehicleColor"), 24),
            "lastCam": clean_str(item.get("lastCam"), 32),
            "zone": clean_str(item.get("zone"), 40),
            "route": clean_cameras(item.get("route")),
            "matchScore": max(0, min(100, int(round(float(item.get("matchScore") or 0))))),
            "visitCount": max(0, min(99999, int(round(float(item.get("visitCount") or 0))))),
            "state": clean_str(item.get("state") or "tracking", 24),
            "updatedAt": int(float(item.get("updatedAt") or 0)),
        })
        if len(out) >= 8:
            break
    return out


class TokenManager:
    """Persistent HMAC-SHA256 session tokens so updates/restarts don't force PIN re-entry."""

    def __init__(self, ttl_sec=86400 * 30, secret_path=None):
        self.ttl_sec = int(ttl_sec)
        self._secret_path = secret_path
        self._lock = threading.Lock()
        self._secret = self._load_or_create_secret()

    def _load_or_create_secret(self):
        if self._secret_path and os.path.isfile(self._secret_path):
            try:
                raw = open(self._secret_path, "r", encoding="utf-8").read().strip()
                if len(raw) == 64:
                    return bytes.fromhex(raw)
            except Exception:
                pass
        sec = secrets.token_bytes(32)
        self._persist_secret(sec)
        return sec

    def _persist_secret(self, sec):
        if not self._secret_path:
            return
        try:
            os.makedirs(os.path.dirname(self._secret_path), exist_ok=True)
            tmp = self._secret_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(sec.hex())
            os.replace(tmp, self._secret_path)
        except Exception:
            pass

    def rotate(self):
        with self._lock:
            self._secret = secrets.token_bytes(32)
            self._persist_secret(self._secret)

    def issue(self):
        exp = int(time.time()) + self.ttl_sec
        nonce = secrets.token_hex(8)
        payload = f"{exp}.{nonce}"
        with self._lock:
            sec = self._secret
        sig = hmac.new(sec, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify(self, token):
        tok = str(token or "").strip()
        parts = tok.split(".")
        if len(parts) != 3:
            return False
        exp_s, nonce, sig = parts
        try:
            exp = int(exp_s)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        payload = f"{exp_s}.{nonce}"
        with self._lock:
            sec = self._secret
        expected = hmac.new(sec, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)


class JobController:
    """Runs soc_parking_ai.py locally as a subprocess and tracks live status/frames."""

    def __init__(self, base_dir, data_dir, config_mgr, store, local_port, worker_key, log_cb=None):
        self.base_dir = os.path.abspath(base_dir)
        self.data_dir = os.path.abspath(data_dir)
        self.config_mgr = config_mgr
        self.store = store
        self.local_port = local_port
        self.worker_key = worker_key
        self.log_cb = log_cb

        self._lock = threading.Lock()
        self._proc = None
        self._running = False
        self._installing = False
        self._logs = deque(maxlen=120)
        self._env_cache = None
        self._env_cache_ts = 0.0

        self.agent_command = None
        self.live_frame = None
        self.live_frame_bytes = b""
        self.frame_history = deque(maxlen=120)
        self._frame_blobs = {}
        self.cam_frames = {}
        self._cam_blobs = {}
        self.ai_decisions = deque(maxlen=60)
        self.runtime_control = {
            "speedMode": "auto",
            "paused": False,
            "seekSeq": 0,
            "seekDeltaSec": 0,
            "seekCam": "",
            "seekTargetTime": "",
        }
        self.agent_status = {
            "state": "standby",
            "mode": "",
            "mission": "plate_person",
            "currentSpeed": 1,
            "speedMode": "auto",
            "aiReason": "",
            "paused": False,
            "cpuPct": 0.0,
            "speedCap": 16,
            "dedupSkipped": 0,
            "masterClock": "",
            "activeEyes": [],
            "date": datetime.now().strftime("%Y-%m-%d"),
            "startTime": "06:00",
            "endTime": "08:00",
            "currentCam": "",
            "doneCams": 0,
            "totalCams": 18,
            "eventsFound": 0,
            "device": "Local Server",
            "host": HOST_NAME,
            "agentVersion": APP_VERSION,
            "message": "พร้อมทำงานแบบ Local 100% — เลือกช่วงเวลาและกดเริ่มงานได้เลย",
            "lastCmdId": "",
            "cameras": [],
            "startedAt": 0,
            "durationMin": 0,
            "clipTime": "",
            "progressPct": 0,
            "etaSec": -1,
            "frameSeq": 0,
            "memoryCount": 0,
            "reidBackend": "",
            "activeJourneys": [],
            "huntQueue": None,
            "verifyAudit": None,
            "updatedAt": int(time.time() * 1000),
        }

    def log(self, msg):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        with self._lock:
            self._logs.append(line)
        if self.log_cb:
            try:
                self.log_cb(line)
            except Exception:
                pass

    def get_recent_logs(self, limit=40):
        with self._lock:
            return list(self._logs)[-limit:]

    def get_snapshot(self):
        with self._lock:
            st = dict(self.agent_status)
            st["updatedAt"] = int(time.time() * 1000) if st.get("state") == "standby" else st.get("updatedAt", int(time.time() * 1000))
            return st, (dict(self.agent_command) if self.agent_command else None), (dict(self.live_frame) if self.live_frame else None)

    def get_live_frame_bytes(self):
        with self._lock:
            return self.live_frame_bytes

    def get_monitor_extras(self):
        with self._lock:
            cam_frames_copy = {k: dict(v) for k, v in self.cam_frames.items()}
            return cam_frames_copy, list(self.frame_history), list(self.ai_decisions), dict(self.runtime_control)

    def get_frame_by_seq(self, seq):
        with self._lock:
            return self._frame_blobs.get(int(seq), b"")

    def get_cam_frame_bytes(self, cam_id):
        with self._lock:
            return self._cam_blobs.get(str(cam_id or "").strip().upper(), b"")

    def get_runtime_control(self):
        with self._lock:
            return dict(self.runtime_control)

    def set_runtime_control(self, patch):
        p = patch if isinstance(patch, dict) else {}
        log_msg = ""
        with self._lock:
            ctrl = self.runtime_control
            if "speedMode" in p:
                sm = str(p.get("speedMode") or "auto").strip().lower()
                if sm in VALID_SPEED_MODES:
                    ctrl["speedMode"] = sm
                    self.agent_status["speedMode"] = sm
                    log_msg = f"[CTRL] เปลี่ยนโหมดความเร็วเป็น {sm}"
            if "paused" in p:
                ctrl["paused"] = bool(p.get("paused"))
                self.agent_status["paused"] = ctrl["paused"]
                log_msg = "[CTRL] " + ("พักสแกนชั่วคราว" if ctrl["paused"] else "เล่นต่อ")
            seek_delta = 0
            if "seekDeltaSec" in p:
                try:
                    seek_delta = max(-1800, min(1800, int(round(float(p.get("seekDeltaSec") or 0)))))
                except Exception:
                    seek_delta = 0
            seek_time = str(p.get("seekTargetTime") or "").strip()
            if seek_time and not _TIME_STR_RE.match(seek_time):
                seek_time = ""
            if seek_delta != 0 or seek_time:
                ctrl["seekSeq"] = int(ctrl.get("seekSeq") or 0) + 1
                ctrl["seekDeltaSec"] = seek_delta
                ctrl["seekTargetTime"] = seek_time
                scam = clean_str(p.get("seekCam"), 24).upper()
                ctrl["seekCam"] = scam if _CAM_ID_VALID_RE.match(scam) else ""
                log_msg = f"[SEEK #{ctrl['seekSeq']}] delta={seek_delta}s target={seek_time or '-'}"
            out = dict(ctrl)
        if log_msg:
            self.log(log_msg)
        return out

    def update_heartbeat(self, raw_status):
        s = raw_status if isinstance(raw_status, dict) else {}
        now_ms = int(time.time() * 1000)
        try:
            eta_raw = s.get("etaSec")
            eta_sec = -1 if eta_raw in (None, "") else max(-1, int(round(float(eta_raw))))
        except Exception:
            eta_sec = -1
        try:
            prog = max(0, min(100, int(round(float(s.get("progressPct") or 0)))))
        except Exception:
            prog = 0
        try:
            fseq = max(0, int(round(float(s.get("frameSeq") or 0))))
        except Exception:
            fseq = 0
        clip_time = clean_str(s.get("clipTime"), 16)
        try:
            cur_speed = max(1, min(16, int(round(float(s.get("currentSpeed") or 1)))))
        except Exception:
            cur_speed = 1
        spd_mode_raw = str(s.get("speedMode") or self.runtime_control.get("speedMode") or "auto").strip().lower()
        spd_mode = spd_mode_raw if spd_mode_raw in VALID_SPEED_MODES else "auto"
        ai_reason = clean_str(s.get("aiReason"), 180)
        paused_flag = bool(s.get("paused", self.runtime_control.get("paused", False)))
        hq_raw = s.get("huntQueue")
        hq_clean = None
        if isinstance(hq_raw, dict):
            hq_items = []
            for it in (hq_raw.get("items") or [])[:20]:
                if isinstance(it, dict):
                    hq_items.append({
                        "id": clean_str(it.get("id"), 24),
                        "plate": clean_str(it.get("plate"), 32),
                        "entryCam": clean_str(it.get("entryCam"), 24),
                        "zone": clean_str(it.get("zone"), 12),
                        "entryTime": clean_str(it.get("entryTime"), 16),
                        "status": clean_str(it.get("status") or "queued", 16),
                        "parkCam": clean_str(it.get("parkCam"), 24),
                    })
            hq_clean = {
                "total": max(0, int(round(float(hq_raw.get("total") or len(hq_items))))),
                "done": max(0, int(round(float(hq_raw.get("done") or 0)))),
                "captured": max(0, int(round(float(hq_raw.get("captured") or 0)))),
                "currentId": clean_str(hq_raw.get("currentId"), 24),
                "items": hq_items,
            }
        va_raw = s.get("verifyAudit")
        va_clean = None
        if isinstance(va_raw, dict):
            va_st = clean_str(va_raw.get("state"), 16)
            if va_st not in ("idle", "running", "clean", "verified"):
                va_st = "idle"
            va_clean = {
                "state": va_st,
                "failedSlices": max(0, int(round(float(va_raw.get("failedSlices") or 0)))),
                "missedHunts": max(0, int(round(float(va_raw.get("missedHunts") or 0)))),
                "unreadablePlates": max(0, int(round(float(va_raw.get("unreadablePlates") or 0)))),
                "totalChecks": max(0, int(round(float(va_raw.get("totalChecks") or 0)))),
                "doneChecks": max(0, int(round(float(va_raw.get("doneChecks") or 0)))),
                "recovered": max(0, int(round(float(va_raw.get("recovered") or 0)))),
                "summary": clean_str(va_raw.get("summary"), 160),
            }
        new_st = {
            "state": clean_str(s.get("state") or "running", 24),
            "mode": clean_str(s.get("mode"), 24),
            "date": sanitize_date(s.get("date")) or "",
            "mission": s.get("mission") if s.get("mission") in ("plate_person", "plate_only", "person_only") else "",
            "currentSpeed": cur_speed,
            "speedMode": spd_mode,
            "aiReason": ai_reason,
            "paused": paused_flag,
            "cpuPct": round(max(0.0, min(100.0, float(s.get("cpuPct") or 0.0))), 1),
            "speedCap": max(1, min(16, int(round(float(s.get("speedCap") or 16))))),
            "dedupSkipped": max(0, int(round(float(s.get("dedupSkipped") or 0)))),
            "masterClock": clean_str(s.get("masterClock"), 16),
            "activeEyes": clean_cameras(s.get("activeEyes")),
            "startTime": clean_str(s.get("startTime"), 12),
            "endTime": clean_str(s.get("endTime"), 12),
            "currentCam": clean_str(s.get("currentCam"), 48),
            "doneCams": max(0, min(99, int(round(float(s.get("doneCams") or 0))))),
            "totalCams": max(0, min(99, int(round(float(s.get("totalCams") or 18))))),
            "eventsFound": max(0, int(round(float(s.get("eventsFound") or 0)))),
            "device": clean_str(s.get("device"), 32),
            "host": clean_str(s.get("host") or HOST_NAME, 48),
            "agentVersion": clean_str(s.get("agentVersion") or APP_VERSION, 16),
            "message": clean_str(s.get("message"), 220),
            "lastCmdId": clean_str(s.get("lastCmdId"), 48),
            "cameras": clean_cameras(s.get("cameras")),
            "startedAt": int(float(s.get("startedAt") or 0)),
            "durationMin": max(0, min(1440, int(round(float(s.get("durationMin") or 0))))),
            "clipTime": clip_time,
            "progressPct": prog,
            "etaSec": eta_sec,
            "frameSeq": fseq,
            "memoryCount": max(0, int(round(float(s.get("memoryCount") or 0)))),
            "reidBackend": clean_str(s.get("reidBackend"), 32),
            "activeJourneys": clean_journeys(s.get("activeJourneys")),
            "personJourneys": s.get("personJourneys") if isinstance(s.get("personJourneys"), list) else [],
            "studyStats": s.get("studyStats") if isinstance(s.get("studyStats"), dict) else None,
            "huntQueue": hq_clean,
            "verifyAudit": va_clean,
            "updatedAt": now_ms,
        }

        lf_out = None
        preview_img = str(s.get("previewImg") or "").strip()
        cam_id_raw = clean_str(s.get("camId"), 24).upper()
        if not cam_id_raw:
            m_cam = _CAM_ID_EXTRACT_RE.search(str(s.get("previewCam") or s.get("currentCam") or ""))
            cam_id_raw = m_cam.group(0).upper() if m_cam else ""
        if preview_img:
            m = _B64_JPEG_RE.match(preview_img)
            raw_bytes = b""
            if m:
                try:
                    raw_bytes = base64.b64decode(m.group(2), validate=True)
                except Exception:
                    raw_bytes = b""
            if raw_bytes:
                seq_key = fseq if fseq > 0 else now_ms
                img_url = f"/api/live-frame.jpg?seq={seq_key}"
                lf_out = {
                    "img": img_url,
                    "cam": clean_str(s.get("previewCam") or s.get("currentCam"), 48),
                    "camId": cam_id_raw,
                    "mode": clean_str(s.get("mode"), 24),
                    "capturedAt": int(float(s.get("previewAt") or now_ms)),
                    "cars": max(0, int(round(float(s.get("cars") or 0)))),
                    "persons": max(0, int(round(float(s.get("persons") or 0)))),
                    "clipTime": clip_time,
                    "progressPct": prog,
                    "etaSec": eta_sec,
                    "frameSeq": seq_key,
                    "currentSpeed": cur_speed,
                    "speedMode": spd_mode,
                    "aiReason": ai_reason,
                    "paused": paused_flag,
                    "message": clean_str(s.get("message"), 180),
                    "updatedAt": now_ms,
                }
                hist_entry = {
                    "seq": seq_key,
                    "cam": lf_out["cam"],
                    "camId": cam_id_raw,
                    "clipTime": clip_time,
                    "capturedAt": lf_out["capturedAt"],
                    "cars": lf_out["cars"],
                    "persons": lf_out["persons"],
                    "speed": cur_speed,
                    "speedMode": spd_mode,
                    "aiReason": ai_reason,
                    "img": f"/api/frame/{seq_key}.jpg",
                }
                with self._lock:
                    self.live_frame_bytes = raw_bytes
                    self.live_frame = lf_out
                    if len(self.frame_history) == self.frame_history.maxlen:
                        evicted = self.frame_history[0]
                        self._frame_blobs.pop(evicted["seq"], None)
                    self.frame_history.append(hist_entry)
                    self._frame_blobs[seq_key] = raw_bytes
                    if cam_id_raw and _CAM_ID_VALID_RE.match(cam_id_raw):
                        self._cam_blobs[cam_id_raw] = raw_bytes
                        self.cam_frames[cam_id_raw] = {
                            "camId": cam_id_raw,
                            "cam": lf_out["cam"],
                            "seq": seq_key,
                            "img": f"/api/cam-frame/{cam_id_raw}.jpg?seq={seq_key}",
                            "clipTime": clip_time,
                            "capturedAt": lf_out["capturedAt"],
                            "cars": lf_out["cars"],
                            "persons": lf_out["persons"],
                            "speed": cur_speed,
                            "speedMode": spd_mode,
                            "aiReason": ai_reason,
                            "updatedAt": now_ms,
                        }

        dec_raw = s.get("aiDecision")
        if isinstance(dec_raw, dict):
            dec_entry = {
                "time": clean_str(dec_raw.get("time") or clip_time or datetime.now().strftime("%H:%M:%S"), 16),
                "cam": clean_str(dec_raw.get("cam") or s.get("previewCam") or s.get("currentCam"), 48),
                "camId": clean_str(dec_raw.get("camId") or cam_id_raw, 24).upper(),
                "prevSpeed": max(1, min(16, int(round(float(dec_raw.get("prevSpeed") or 1))))),
                "speed": max(1, min(16, int(round(float(dec_raw.get("speed") or cur_speed))))),
                "cars": max(0, int(round(float(dec_raw.get("cars") or 0)))),
                "persons": max(0, int(round(float(dec_raw.get("persons") or 0)))),
                "action": clean_str(dec_raw.get("action") or "inspect", 24),
                "reason": clean_str(dec_raw.get("reason") or ai_reason, 180),
                "frameSeq": max(0, int(round(float(dec_raw.get("frameSeq") or fseq or 0)))),
            }
            with self._lock:
                last_d = self.ai_decisions[-1] if self.ai_decisions else None
                dup = last_d and (last_d["camId"], last_d["speed"], last_d["action"], last_d["time"]) == (
                    dec_entry["camId"], dec_entry["speed"], dec_entry["action"], dec_entry["time"]
                )
                if not dup:
                    self.ai_decisions.append(dec_entry)

        with self._lock:
            self.agent_status = new_st
            cur_lf = dict(self.live_frame) if self.live_frame else None
        return new_st, cur_lf

    def get_env_status(self, force=False):
        now = time.time()
        if not force and self._env_cache and (now - self._env_cache_ts) < 60.0:
            return dict(self._env_cache)
        py_exe = find_compatible_python()
        missing = probe_missing_ai_packages(py_exe) if py_exe else [p for _, p in REQUIRED_AI_PKGS]
        info = {
            "pythonReady": bool(py_exe),
            "pythonPath": py_exe or "",
            "missingPackages": missing,
            "aiReady": bool(py_exe and not missing),
            "installing": self._installing,
        }
        self._env_cache = info
        self._env_cache_ts = now
        return dict(info)

    def _run_subprocess(self, cmd, extra_env=None):
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
            cmd, cwd=self.base_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", env=env, creationflags=NO_WIN,
        )
        with self._lock:
            self._proc = proc
        last_line = ""
        err_line = ""
        if proc.stdout:
            for line in proc.stdout:
                s = line.rstrip()
                if s:
                    last_line = s
                    if re.search(r"([A-Za-z_]+(?:Error|Exception):|^\[ERR\])", s):
                        err_line = s
                    self.log(s)
        rc = proc.wait()
        with self._lock:
            if self._proc is proc:
                self._proc = None
        return rc, ((err_line or last_line) if rc != 0 else last_line)

    def _ensure_ai_env(self, cmd_id=""):
        py_exe = find_compatible_python()
        if not py_exe:
            msg = "กำลังติดตั้ง Python 3.12 อัตโนมัติ (~30 วินาที)..."
            self.log("[PYTHON] " + msg)
            self.update_heartbeat({"state": "installing", "message": msg, "lastCmdId": cmd_id})
            try:
                self._run_subprocess(["py", "install", "3.12"])
            except Exception as ex:
                self.log(f"[PYTHON] py install 3.12 ข้าม: {ex}")
            py_exe = find_compatible_python()
            if not py_exe:
                try:
                    self._run_subprocess([
                        "winget", "install", "-e", "--id", "Python.Python.3.12",
                        "--silent", "--accept-package-agreements", "--accept-source-agreements",
                    ])
                except Exception as ex:
                    self.log(f"[PYTHON] winget ข้าม: {ex}")
                py_exe = find_compatible_python()
        if not py_exe:
            return None, "ไม่พบ Python 3.10-3.12 (เปิด cmd พิมพ์: py install 3.12)"

        missing = probe_missing_ai_packages(py_exe)
        if missing:
            msg = f"กำลังติดตั้งไลบรารี AI ({', '.join(missing)})... รอ 1-3 นาที"
            self.log("[INSTALL] " + msg)
            self.update_heartbeat({"state": "installing", "message": msg, "lastCmdId": cmd_id})
            chk = subprocess.run([py_exe, "-m", "pip", "--version"], capture_output=True, text=True, creationflags=NO_WIN)
            if chk.returncode != 0:
                self._run_subprocess([py_exe, "-m", "ensurepip", "--upgrade"])
            rc, last = self._run_subprocess([py_exe, "-m", "pip", "install", "--upgrade"] + missing)
            if rc != 0:
                return None, f"ติดตั้งไลบรารีไม่สำเร็จ: {last}"
            self._env_cache = None
        # Optional CPU accelerators (non-fatal if wheel unavailable on this host)
        try:
            opt_probe = (
                "import importlib.util, json; "
                "pkgs=[('openvino','openvino'),('onnxruntime','onnxruntime')]; "
                "print(json.dumps([p for m,p in pkgs if importlib.util.find_spec(m) is None]))"
            )
            rr = subprocess.run([py_exe, "-c", opt_probe], capture_output=True, text=True, timeout=15, creationflags=NO_WIN)
            opt_missing = json.loads((rr.stdout or "").strip().splitlines()[-1]) if rr.returncode == 0 and (rr.stdout or "").strip() else []
            if opt_missing:
                self.log(f"[ACCEL] กำลังติดตั้งตัวเร่งความเร็ว CPU เสริม ({', '.join(opt_missing)})...")
                arc, alast = self._run_subprocess([py_exe, "-m", "pip", "install", "--upgrade"] + opt_missing)
                if arc == 0:
                    self.log("[ACCEL] ติดตั้ง OpenVINO/ONNX Runtime สำเร็จ")
                else:
                    self.log(f"[ACCEL] ข้ามตัวเร่งเสริม (ระบบยังทำงานปกติ): {alast}")
        except Exception as ex:
            self.log(f"[ACCEL] ข้ามตัวเร่งเสริม: {ex}")
        return py_exe, None

    def install_ai_libs_async(self):
        with self._lock:
            if self._running or self._installing:
                return False, "กำลังทำงานหรือติดตั้งอยู่แล้ว"
            self._installing = True

        def _bg():
            try:
                py_exe, err = self._ensure_ai_env()
                if err:
                    self.log("[ERROR] " + err)
                    self.update_heartbeat({"state": "error", "message": err})
                else:
                    msg = f"ติดตั้งไลบรารี AI ครบพร้อมใช้งาน ({py_exe})"
                    self.log("[READY] " + msg)
                    self.update_heartbeat({"state": "standby", "message": msg})
            finally:
                self._env_cache = None
                with self._lock:
                    self._installing = False

        threading.Thread(target=_bg, daemon=True).start()
        return True, "เริ่มตรวจสอบและติดตั้งไลบรารี AI แล้ว"

    def stop_job(self, cmd_id=""):
        with self._lock:
            self._running = False
            proc = self._proc
        if proc:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
            except Exception:
                pass
        self.log("[STOP] หยุดการทำงานของ AI แล้ว")
        self.update_heartbeat({
            "state": "standby",
            "message": "หยุดการทำงานแล้ว — พร้อมรับคำสั่งใหม่",
            "lastCmdId": cmd_id,
        })

    def dispatch_command(self, raw_cmd):
        cmd = normalize_command(raw_cmd)
        with self._lock:
            self.agent_command = cmd
        op = cmd["op"]
        if op == "stop":
            self.stop_job(cmd_id=cmd["id"])
            return cmd

        # If running, stop current job first
        if self._running:
            self.stop_job(cmd_id=cmd["id"])
            for _ in range(30):
                if not self._running:
                    break
                time.sleep(0.1)

        with self._lock:
            self._running = True
            if op == "start":
                self.runtime_control = {
                    "speedMode": cmd["speedMode"],
                    "paused": False,
                    "seekSeq": 0,
                    "seekDeltaSec": 0,
                    "seekCam": "",
                    "seekTargetTime": "",
                }
                self.frame_history.clear()
                self._frame_blobs.clear()
                self.cam_frames.clear()
                self._cam_blobs.clear()
                self.ai_decisions.clear()

        threading.Thread(target=self._worker_thread, args=(cmd,), daemon=True).start()
        return cmd

    def _worker_thread(self, cmd):
        mode = cmd["mode"]
        date_str = cmd["date"]
        start_t = cmd["startTime"]
        end_t = cmd["endTime"]
        cams = [c for c in cmd["cameras"] if c != "ALL"]
        all_enabled = [c["id"] for c in load_camera_registry(self.data_dir) if c.get("enabled", True)]
        effective_cams = cams if cams else all_enabled
        total_cams = 1 if mode == "test" else max(1, len(effective_cams))
        started_ms = int(time.time() * 1000)
        try:
            cfg = self.config_mgr.get_config()
            if not cfg.get("nvr_pass"):
                msg = "ยังไม่ได้ตั้งค่ารหัสผ่าน NVR6 — เปิด '⚙️ ตั้งค่า NVR6' บนหน้าเว็บเพื่อใส่รหัสผ่านก่อนเริ่มงาน"
                self.log("[WARN] " + msg)
                self.update_heartbeat({
                    "state": "error", "mode": mode, "date": date_str, "startTime": start_t, "endTime": end_t,
                    "totalCams": total_cams, "lastCmdId": cmd["id"], "message": msg,
                })
                return

            py_exe, err = self._ensure_ai_env(cmd_id=cmd["id"])
            if err or not py_exe:
                self.update_heartbeat({
                    "state": "error", "mode": mode, "date": date_str, "startTime": start_t, "endTime": end_t,
                    "totalCams": total_cams, "lastCmdId": cmd["id"], "message": err or "ไม่พบ Python 3.12",
                })
                return

            if not self._running:
                return

            agent_script = os.path.join(self.base_dir, "soc_parking_ai.py")
            local_url = f"http://127.0.0.1:{self.local_port}/api/cctv-ai"
            run_msg = f"กำลังเริ่มสแกน AI ({mode}) {len(effective_cams)} กล้อง..."
            self.log("[RUN] " + run_msg)
            self.update_heartbeat({
                "state": "running", "mode": mode, "mission": cmd["mission"],
                "date": date_str, "startTime": start_t, "endTime": end_t,
                "totalCams": total_cams, "startedAt": started_ms, "durationMin": cmd["durationMin"],
                "cameras": cams, "lastCmdId": cmd["id"], "message": run_msg,
            })

            cli = [
                py_exe, "-u", agent_script,
                "--config", self.config_mgr.config_path,
                "--mode", mode,
                "--mission", cmd["mission"],
                "--speed-mode", cmd["speedMode"],
                "--date", date_str,
                "--start", start_t,
                "--end", end_t,
                "--workers", str(cmd["workers"]),
                "--cmd-id", cmd["id"],
                "--local-url", local_url,
                "--data-dir", self.data_dir,
            ]
            if cams:
                cli += ["--cameras", ",".join(cams)]
            if cmd["targetPlate"]:
                cli += ["--target-plate", cmd["targetPlate"]]
            if cmd["targetColor"]:
                cli += ["--target-color", cmd["targetColor"]]
            if mode == "live" and cmd["durationMin"] > 0:
                cli += ["--duration-min", str(cmd["durationMin"])]

            rc, last = self._run_subprocess(cli, extra_env={"SOC_LOCAL_WORKER_KEY": self.worker_key})
            if not self._running:
                self.update_heartbeat({
                    "state": "standby", "mode": mode, "date": date_str,
                    "lastCmdId": cmd["id"], "message": "หยุดการทำงานแล้ว — พร้อมรับคำสั่งใหม่",
                })
            elif rc != 0:
                self.update_heartbeat({
                    "state": "error", "mode": mode, "date": date_str,
                    "lastCmdId": cmd["id"], "message": f"หยุดเพราะ error (code {rc}): {last}",
                })
        except Exception as ex:
            self.log(f"[ERROR] {ex}")
            self.update_heartbeat({"state": "error", "lastCmdId": cmd["id"], "message": f"เกิดข้อผิดพลาด: {ex}"})
        finally:
            with self._lock:
                self._running = False


class AppContext:
    def __init__(self, base_dir, data_dir, port, log_cb=None, on_restart=None):
        self.base_dir = os.path.abspath(base_dir)
        self.web_dir = os.path.join(self.base_dir, "web")
        self.data_dir = os.path.abspath(data_dir or os.path.join(self.base_dir, "data"))
        self.port = int(port)
        self.started_at = time.time()
        self.config_mgr = ConfigManager(self.base_dir)
        self.store = LocalStore(self.data_dir)
        self.intel_db = IntelligenceDB(self.data_dir)
        self.tokens = TokenManager(secret_path=os.path.join(self.data_dir, ".session_secret"))
        self.worker_key = secrets.token_hex(24)
        self._on_restart = on_restart
        self._restart_lock = threading.Lock()
        self._restarting = False
        self._remote_lock = threading.Lock()
        self._remote_last_seen = 0.0
        self._remote_last_ip = ""
        self._disc_lock = threading.Lock()
        self._disc_state = {
            "running": False,
            "progress": "",
            "lastAt": 0,
            "error": "",
            "total": len(load_camera_registry(self.data_dir)),
            "source": "",
        }
        self.controller = JobController(
            self.base_dir, self.data_dir, self.config_mgr, self.store,
            self.port, self.worker_key, log_cb=log_cb,
        )
        self.tunnel = TunnelManager(
            self.base_dir, self.data_dir, self.config_mgr, self.port, log_cb=self.controller.log
        )
        self._stop_evt = threading.Event()
        self._update_cache = None
        self._brain_sync_lock = threading.Lock()
        self._brain_sync_state = {
            "sourceUrl": str(self.config_mgr.get_config().get("brain_sync_source_url") or ""),
            "intervalMin": int(self.config_mgr.get_config().get("brain_sync_interval_min") or 10),
            "lastSyncAt": 0,
            "lastStatus": "",
            "lastError": "",
            "lastCounts": {},
        }
        self._cleanup_thread = threading.Thread(target=self._retention_loop, daemon=True)
        self._cleanup_thread.start()
        self._upd_thread = threading.Thread(target=self._bg_check_update, daemon=True)
        self._upd_thread.start()
        self._brain_sync_thread = threading.Thread(target=self._brain_sync_loop, daemon=True)
        self._brain_sync_thread.start()

    def _bg_check_update(self):
        if self._stop_evt.wait(4.0):
            return
        try:
            url = str(self.config_mgr.get_config().get("update_manifest_url") or "").strip()
            if not url:
                return
            info = check_remote_update(url, APP_VERSION)
            self._update_cache = info
            if info.get("hasUpdate"):
                self.controller.log(f"[UPDATE] พบเวอร์ชันใหม่ v{info.get('latestVersion')} — กดปุ่ม '⬆️ อัปเดต' บนหน้าเว็บเพื่อเปลี่ยนเวอร์ชันทันที")
        except Exception:
            pass

    def trigger_restart(self):
        if self._on_restart is None:
            return False
        with self._restart_lock:
            if self._restarting:
                return True
            self._restarting = True
        cb = self._on_restart

        def _bg():
            time.sleep(0.6)
            try:
                cb()
            except Exception:
                pass

        threading.Thread(target=_bg, daemon=True).start()
        return True

    def _retention_loop(self):
        # Auto-cleanup is OFF by default so saved job images are kept until user deletes them manually
        while not self._stop_evt.is_set():
            try:
                cfg = self.config_mgr.get_config()
                if cfg.get("auto_cleanup_enabled", False):
                    days = cfg.get("retention_days", 30)
                    res = self.store.cleanup_old_data(days)
                    if res["deletedEvents"] or res["deletedDirs"]:
                        self.controller.log(
                            f"[RETENTION] ล้างข้อมูลเก่ากว่า {days} วัน: ลบ {res['deletedEvents']} เคส, {res['deletedDirs']} โฟลเดอร์"
                        )
            except Exception:
                pass
            if self._stop_evt.wait(6 * 3600):
                break

    def lan_urls(self):
        return [f"http://{ip}:{self.port}" for ip in get_lan_ips()]

    def note_remote_client(self, client_ip=""):
        with self._remote_lock:
            self._remote_last_seen = time.time()
            self._remote_last_ip = clean_str(client_ip, 64)

    def get_remote_monitor_status(self):
        with self._remote_lock:
            last_seen = self._remote_last_seen
            last_ip = self._remote_last_ip
        seen_ever = last_seen > 0
        ago_sec = int(max(0, time.time() - last_seen)) if seen_ever else -1
        return {
            "connected": bool(seen_ever and ago_sec <= 20),
            "seenEver": seen_ever,
            "lastSeenAt": int(last_seen * 1000) if seen_ever else 0,
            "agoSec": ago_sec,
            "clientIp": last_ip,
        }

    def get_cameras(self):
        return load_camera_registry(self.data_dir)

    def get_discovery_status(self):
        with self._disc_lock:
            return dict(self._disc_state)

    def start_camera_discovery(self, max_channels=64):
        cfg = self.config_mgr.get_config()
        if not str(cfg.get("nvr_pass") or "").strip():
            return False, "ยังไม่ได้ตั้งค่ารหัสผ่าน NVR6 — เปิด '⚙️ ตั้งค่า NVR6' ก่อนสแกนกล้อง"
        with self._disc_lock:
            if self._disc_state.get("running"):
                return True, "กำลังสแกนกล้องใน NVR6 อยู่..."
            self._disc_state.update({
                "running": True,
                "progress": "กำลังเริ่มค้นหากล้องทั้งหมดบน NVR6...",
                "error": "",
            })

        def _prog(msg):
            with self._disc_lock:
                self._disc_state["progress"] = str(msg or "")[:180]

        def _run():
            try:
                res = discover_and_classify_all_cameras(
                    cfg, self.data_dir, max_channels=max_channels, progress_cb=_prog
                )
                by_r = res.get("byRole") or {}
                summary = (
                    f"พบ {res['total']} กล้อง · แบ่งมุมอัตโนมัติ: ป้าย {by_r.get('plate', 0)} / "
                    f"ผสม {by_r.get('hybrid', 0)} / จอด {by_r.get('park', 0)} / บุคคล {by_r.get('person', 0)}"
                )
                self.controller.log(f"[CAM] {summary} ({res.get('source', '')})")
                with self._disc_lock:
                    self._disc_state.update({
                        "running": False,
                        "progress": summary,
                        "lastAt": int(time.time() * 1000),
                        "error": "",
                        "total": int(res["total"]),
                        "source": str(res.get("source") or ""),
                    })
            except Exception as ex:
                err_txt = str(ex)[:200]
                self.controller.log(f"[CAM][ERR] ค้นหากล้อง NVR6 ไม่สำเร็จ: {err_txt}")
                with self._disc_lock:
                    self._disc_state.update({
                        "running": False,
                        "progress": "",
                        "error": err_txt,
                    })

        threading.Thread(target=_run, daemon=True).start()
        return True, "เริ่มค้นหากล้องทั้งหมดใน NVR6 และแบ่งมุมอัตโนมัติแล้ว"

    def get_intelligence_snapshot(self):
        try:
            return {
                "reports": self.intel_db.list_reports(25),
                "topology": self.intel_db.get_topology(20),
                "summary": self.intel_db.get_summary(),
            }
        except Exception:
            return {"reports": [], "topology": [], "summary": {"reportsCount": 0, "learnedLinks": 0, "baselineCells": 0}}

    def get_brain_sync_status(self):
        cfg = self.config_mgr.get_config()
        with self._brain_sync_lock:
            st = dict(self._brain_sync_state)
            st["lastCounts"] = dict(st.get("lastCounts") or {})
        st["sourceUrl"] = str(cfg.get("brain_sync_source_url") or "")
        st["intervalMin"] = int(cfg.get("brain_sync_interval_min") or 10)
        return st

    def _memory_db_path(self):
        return os.path.join(self.data_dir, "soc_vision_memory.db")

    def export_brain_snapshot(self):
        vdb = VehicleMemoryDB(self._memory_db_path())
        try:
            v_snap = vdb.export_snapshot(limit=2000)
        finally:
            vdb.close()
        i_snap = self.intel_db.export_snapshot(report_limit=300)
        cams = load_camera_registry(self.data_dir)
        vehicles = v_snap.get("vehicles") or []
        transitions = i_snap.get("transitions") or []
        baselines = i_snap.get("baselines") or []
        reports = i_snap.get("reports") or []
        return {
            "version": APP_VERSION,
            "exportedAt": int(time.time() * 1000),
            "sourceHost": HOST_NAME,
            "stats": {
                "vehicles": len(vehicles),
                "transitions": len(transitions),
                "baselines": len(baselines),
                "reports": len(reports),
                "cameras": len(cams),
            },
            "vehicles": vehicles,
            "intelligence": i_snap,
            "cameras": cams,
        }

    def import_brain_snapshot(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("ข้อมูลสมอง AI ต้องเป็น JSON object")
        v_payload = payload.get("vehicles")
        if v_payload is None:
            v_payload = []
        vdb = VehicleMemoryDB(self._memory_db_path())
        try:
            v_res = vdb.import_snapshot(v_payload)
        finally:
            vdb.close()
        i_payload = payload.get("intelligence")
        i_res = self.intel_db.import_snapshot(i_payload if isinstance(i_payload, dict) else {})
        cams_in = payload.get("cameras")
        cur_cams = load_camera_registry(self.data_dir)
        cams_count = len(cur_cams)
        if isinstance(cams_in, list) and len(cams_in) > 0:
            if payload.get("overwriteCameras") or len(cams_in) > len(cur_cams):
                saved = save_camera_registry(self.data_dir, cams_in)
                cams_count = len(saved)
        return {
            "ok": True,
            "vehicles": v_res,
            "intelligence": i_res,
            "camerasCount": cams_count,
        }

    def sync_brain_from_source(self, source_url=None):
        cfg = self.config_mgr.get_config()
        url = str(source_url if source_url is not None else cfg.get("brain_sync_source_url") or "").strip().rstrip("/")
        if not url:
            return False, "ยังไม่ได้ตั้งค่าลิงก์เครื่องกล้อง (brainSyncSourceUrl)", {}
        if not (url.startswith("http://") or url.startswith("https://")):
            return False, "ลิงก์เครื่องกล้องต้องขึ้นต้นด้วย http:// หรือ https://", {}
        target = url + "/api/brain/export"
        try:
            req = UrlRequest(
                target,
                headers={"X-SOC-Client": "brain-mirror", "Accept": "application/json"},
            )
            with url_open(req, timeout=20) as resp:
                raw = resp.read(12 * 1024 * 1024)
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                raise ValueError("รูปแบบข้อมูลตอบกลับไม่ถูกต้อง")
            res = self.import_brain_snapshot(data)
            now_ms = int(time.time() * 1000)
            v_tot = int((res.get("vehicles") or {}).get("total") or 0)
            i_info = res.get("intelligence") or {}
            counts = {
                "vehicles": v_tot,
                "transitions": int(i_info.get("transitions") or 0),
                "baselines": int(i_info.get("baselines") or 0),
                "reports": int(i_info.get("reports") or 0),
                "cameras": int(res.get("camerasCount") or 0),
            }
            with self._brain_sync_lock:
                self._brain_sync_state.update({
                    "sourceUrl": url,
                    "lastSyncAt": now_ms,
                    "lastStatus": "ok",
                    "lastError": "",
                    "lastCounts": counts,
                })
            self.controller.log(
                f"[BRAIN] ดูดสมอง AI จาก {url} สำเร็จ (รถ {v_tot}, ผัง +{counts['transitions']}, Baseline +{counts['baselines']})"
            )
            return True, "ซิงก์สมอง AI สำเร็จ", res
        except Exception as ex:
            err_txt = str(ex)[:200]
            with self._brain_sync_lock:
                self._brain_sync_state.update({
                    "sourceUrl": url,
                    "lastStatus": "error",
                    "lastError": err_txt,
                })
            self.controller.log(f"[BRAIN][ERR] ดูดสมอง AI ไม่สำเร็จ: {err_txt}")
            return False, err_txt, {}

    def _brain_sync_loop(self):
        if self._stop_evt.wait(15.0):
            return
        while not self._stop_evt.is_set():
            cfg = self.config_mgr.get_config()
            url = str(cfg.get("brain_sync_source_url") or "").strip().rstrip("/")
            interval_min = max(1, min(1440, int(cfg.get("brain_sync_interval_min") or 10)))
            if url:
                self.sync_brain_from_source(url)
                wait_sec = interval_min * 60
            else:
                wait_sec = 60
            if self._stop_evt.wait(wait_sec):
                break

    def get_camera_node_status(self):
        cfg = self.config_mgr.get_config()
        tun = self.tunnel.get_status()
        lan_list = self.lan_urls()
        return {
            "host": HOST_NAME,
            "version": APP_VERSION,
            "port": self.port,
            "lanUrl": lan_list[0] if lan_list else f"http://localhost:{self.port}",
            "tunnelState": tun.get("state", "stopped"),
            "tunnelUrl": tun.get("publicUrl", ""),
            "tunnelMode": tun.get("mode", "quick"),
            "tunnelError": tun.get("error", ""),
            "nvrIp": str(cfg.get("nvr_ip") or ""),
            "rtspPort": int(cfg.get("rtsp_port") or 554),
            "hasNvrPass": bool(cfg.get("nvr_pass")),
            "pinEnabled": self.config_mgr.is_pin_enabled(),
            "uptimeSec": int(max(0, time.time() - self.started_at)),
            "recentLogs": self.controller.get_recent_logs(12),
            "remoteMonitor": self.get_remote_monitor_status(),
            "latestUpdate": self._update_cache,
            "dataDir": self.data_dir,
            "cameras": self.get_cameras(),
            "cameraDiscovery": self.get_discovery_status(),
            "intelligence": self.get_intelligence_snapshot(),
            "brainSync": self.get_brain_sync_status(),
        }

    def shutdown(self, keep_tunnel=False):
        self._stop_evt.set()
        if keep_tunnel:
            self.tunnel.detach_for_restart()
        else:
            self.tunnel.shutdown()
        self.controller.stop_job()
        self.intel_db.close()
        self.store.close()


def _make_handler(ctx):
    class SocLocalHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            # Keep stdout clean; errors still logged via controller if needed
            pass

        def _send_bytes(self, status, body, content_type="application/octet-stream", extra_headers=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(self, status, obj, extra_headers=None):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8", extra_headers=extra_headers)

        def _read_json(self):
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            if length > 15 * 1024 * 1024:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8", errors="replace") or "{}")

        def _extract_token(self):
            tok = self.headers.get("X-SOC-Token", "").strip()
            if tok:
                return tok
            ck_hdr = self.headers.get("Cookie", "")
            if ck_hdr:
                c = cookies.SimpleCookie()
                try:
                    c.load(ck_hdr)
                    if "soc_local_token" in c:
                        return c["soc_local_token"].value
                except Exception:
                    pass
            return ""

        def _is_authenticated(self):
            if not ctx.config_mgr.is_pin_enabled():
                return True
            wkey = self.headers.get("X-Local-Worker-Key", "").strip()
            if wkey and hmac.compare_digest(wkey, ctx.worker_key):
                return True
            return ctx.tokens.verify(self._extract_token())

        def _require_auth(self):
            if self._is_authenticated():
                return True
            self._send_json(401, {"error": "ต้องใส่รหัส PIN ก่อนเข้าใช้งาน", "pinRequired": True})
            return False

        def _serve_static(self, rel_path, content_type):
            base_real = os.path.realpath(ctx.web_dir)
            full = os.path.realpath(os.path.join(base_real, rel_path))
            if not full.startswith(base_real + os.sep) or not os.path.isfile(full):
                self._send_json(404, {"error": "Not found"})
                return
            with open(full, "rb") as f:
                data = f.read()
            self._send_bytes(200, data, content_type)

        def _maybe_note_remote(self):
            client_tag = (self.headers.get("X-SOC-Client") or "").strip().lower()
            cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            peer_ip = (self.client_address[0] if self.client_address else "") or ""
            if client_tag == "remote" or bool(cf_ip) or (peer_ip and peer_ip not in ("127.0.0.1", "::1")):
                ctx.note_remote_client(cf_ip or xff or peer_ip)

        def _build_sync_meta(self, ag, cmd):
            meta = ctx.store.get_sync_meta()
            meta["serverTime"] = int(time.time() * 1000)
            meta["activeJobId"] = str((cmd or {}).get("id") or "")
            meta["jobState"] = str((ag or {}).get("state") or "standby")
            return meta

        def do_OPTIONS(self):
            self._send_bytes(204, b"", "text/plain")

        def do_GET(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path)

            if path in ("/", "/index.html"):
                self._serve_static("index.html", "text/html; charset=utf-8")
                return
            if path == "/soc-cctv-ai.js":
                self._serve_static("soc-cctv-ai.js", "application/javascript; charset=utf-8")
                return
            if path == "/health":
                self._send_json(200, {"ok": True, "version": APP_VERSION, "host": HOST_NAME, "port": ctx.port})
                return
            if path == "/api/auth":
                self._send_json(200, {
                    "ok": True,
                    "pinRequired": ctx.config_mgr.is_pin_enabled(),
                    "authenticated": self._is_authenticated(),
                    "host": HOST_NAME,
                    "port": ctx.port,
                    "lanUrls": ctx.lan_urls(),
                    "version": APP_VERSION,
                })
                return

            if not self._require_auth():
                return

            if path == "/api/live-frame.jpg":
                data = ctx.controller.get_live_frame_bytes()
                if not data:
                    self._send_json(404, {"error": "No live frame yet"})
                    return
                self._send_bytes(200, data, "image/jpeg")
                return

            if path.startswith("/api/frame/") and path.endswith(".jpg"):
                seq_s = path[len("/api/frame/"):-len(".jpg")]
                if not seq_s.isdigit():
                    self._send_json(400, {"error": "Invalid frame seq"})
                    return
                data = ctx.controller.get_frame_by_seq(int(seq_s))
                if not data:
                    self._send_json(404, {"error": "Frame not found"})
                    return
                self._send_bytes(200, data, "image/jpeg")
                return

            if path.startswith("/api/cam-frame/") and path.endswith(".jpg"):
                cid = path[len("/api/cam-frame/"):-len(".jpg")]
                if not _CAM_ID_VALID_RE.match(cid):
                    self._send_json(400, {"error": "Invalid camera id"})
                    return
                data = ctx.controller.get_cam_frame_bytes(cid)
                if not data:
                    self._send_json(404, {"error": "Camera frame not found"})
                    return
                self._send_bytes(200, data, "image/jpeg")
                return

            if path.startswith("/captures/"):
                parts = path[len("/captures/"):].split("/")
                if len(parts) != 2:
                    self._send_json(400, {"error": "Invalid capture path"})
                    return
                fpath = ctx.store.resolve_capture_path(parts[0], parts[1])
                if not fpath or not os.path.isfile(fpath):
                    self._send_json(404, {"error": "Capture not found"})
                    return
                ctype = "image/png" if fpath.lower().endswith(".png") else "image/jpeg"
                with open(fpath, "rb") as f:
                    self._send_bytes(200, f.read(), ctype)
                return

            if path == "/api/jobs/clear":
                self._maybe_note_remote()
                d = sanitize_date(body.get("date") or "")
                if not d:
                    self._send_json(400, {"error": "ต้องระบุวันที่รูปแบบ YYYY-MM-DD"})
                    return
                try:
                    res = ctx.store.delete_events_by_date(d)
                except ValueError as ex:
                    self._send_json(400, {"error": str(ex)})
                    return
                ctx.controller.log(f"[JOB] ลบภาพและเคสของวันที่ {d} แล้ว ({res['deletedEvents']} เคส, {res['deletedImages']} ไฟล์)")
                self._send_json(200, {"ok": True, **res})
                return

            if path == "/api/brain/import":
                self._maybe_note_remote()
                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    clen = 0
                if clen > 8 * 1024 * 1024:
                    self._send_json(400, {"error": "ไฟล์สมอง AI มีขนาดใหญ่เกิน 8 MB"})
                    return
                try:
                    res = ctx.import_brain_snapshot(body)
                    ctx.controller.log(
                        f"[BRAIN] นำเข้า/รวมสมอง AI สำเร็จ (รถ {(res.get('vehicles') or {}).get('total', 0)} คัน)"
                    )
                    self._send_json(200, res)
                except ValueError as ex:
                    self._send_json(400, {"error": str(ex)})
                except Exception as ex:
                    self._send_json(500, {"error": f"นำเข้าสมอง AI ไม่สำเร็จ: {ex}"})
                return

            if path == "/api/brain/sync-now":
                self._maybe_note_remote()
                src_url = body.get("sourceUrl") if isinstance(body, dict) else None
                ok, msg, res = ctx.sync_brain_from_source(src_url)
                if not ok:
                    self._send_json(400, {"ok": False, "error": msg, "brainSync": ctx.get_brain_sync_status()})
                    return
                self._send_json(200, {"ok": True, "message": msg, "result": res, "brainSync": ctx.get_brain_sync_status()})
                return

            if path == "/api/cameras/discover":
                self._maybe_note_remote()
                max_ch = 64
                try:
                    if body.get("maxChannels"):
                        max_ch = max(1, min(64, int(body.get("maxChannels"))))
                except Exception:
                    max_ch = 64
                ok, msg = ctx.start_camera_discovery(max_channels=max_ch)
                if not ok:
                    self._send_json(400, {"error": msg, "discovery": ctx.get_discovery_status()})
                    return
                self._send_json(200, {"ok": True, "message": msg, "discovery": ctx.get_discovery_status()})
                return

            if path == "/api/settings":
                qs = parse_qs(parsed.query)
                force_env = qs.get("check_env", ["0"])[0] == "1"
                self._send_json(200, {
                    "ok": True,
                    "settings": ctx.config_mgr.get_public_settings(),
                    "storage": ctx.store.get_storage_stats(),
                    "lanUrls": ctx.lan_urls(),
                    "host": HOST_NAME,
                    "port": ctx.port,
                    "version": APP_VERSION,
                    "envStatus": ctx.controller.get_env_status(force=force_env),
                    "recentLogs": ctx.controller.get_recent_logs(40),
                    "tunnel": ctx.tunnel.get_status(),
                })
                return

            if path == "/api/intelligence":
                self._maybe_note_remote()
                snap = ctx.get_intelligence_snapshot()
                self._send_json(200, {"ok": True, **snap})
                return

            if path == "/api/brain/export":
                self._maybe_note_remote()
                try:
                    snap = ctx.export_brain_snapshot()
                    self._send_json(200, {"ok": True, **snap})
                except Exception as ex:
                    self._send_json(500, {"error": f"ส่งออกสมอง AI ไม่สำเร็จ: {ex}"})
                return

            if path == "/api/cameras":
                self._maybe_note_remote()
                self._send_json(200, {
                    "ok": True,
                    "cameras": ctx.get_cameras(),
                    "discovery": ctx.get_discovery_status(),
                })
                return

            if path == "/api/camera-zones":
                self._maybe_note_remote()
                fps = ctx.intel_db.list_false_positives() if ctx.intel_db is not None else []
                self._send_json(200, {
                    "ok": True,
                    "zones": load_camera_zones(ctx.data_dir),
                    "falsePositives": fps,
                })
                return

            if path == "/api/staff":
                self._maybe_note_remote()
                self._send_json(200, {
                    "ok": True,
                    "staffText": ctx.store.get_staff_text(),
                    "staff": ctx.store.list_staff(),
                })
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path)

            if path == "/api/update-zip":
                if not self._require_auth():
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length <= 0:
                    self._send_json(400, {"error": "ไม่พบข้อมูลไฟล์ .zip"})
                    return
                if length > MAX_ZIP_BYTES:
                    self._send_json(400, {"error": f"ไฟล์ .zip มีขนาดใหญ่เกิน {MAX_ZIP_BYTES // (1024 * 1024)} MB"})
                    return
                raw_bytes = self.rfile.read(length)
                try:
                    res = apply_update_zip_bytes(raw_bytes, ctx.base_dir)
                except ValueError as ex:
                    self._send_json(400, {"error": str(ex)})
                    return
                except Exception as ex:
                    self._send_json(500, {"error": f"อัปเดตไม่สำเร็จ: {ex}"})
                    return
                ctx.controller.log(f"[UPDATE] อัปเดตไฟล์ผ่าน ZIP สำเร็จ ({res['updatedCount']} ไฟล์)")
                restarting = ctx.trigger_restart()
                msg = "อัปเดตไฟล์สำเร็จ" + (" — กำลังรีสตาร์ทระบบอัตโนมัติ" if restarting else "")
                self._send_json(200, {"ok": True, "restarting": restarting, "message": msg, **res})
                return

            try:
                body = self._read_json()
            except Exception as ex:
                self._send_json(400, {"error": f"Invalid JSON: {ex}"})
                return

            if path == "/api/auth":
                act = str(body.get("action") or "login")
                if act == "logout":
                    self._send_json(200, {"ok": True}, extra_headers={
                        "Set-Cookie": "soc_local_token=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
                    })
                    return
                pin = str(body.get("pin") or "")
                if not ctx.config_mgr.verify_pin(pin):
                    self._send_json(401, {"error": "รหัส PIN ไม่ถูกต้อง"})
                    return
                tok = ctx.tokens.issue()
                self._send_json(200, {"ok": True, "token": tok}, extra_headers={
                    "Set-Cookie": f"soc_local_token={tok}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax"
                })
                return

            if not self._require_auth():
                return

            if path == "/api/jobs/clear":
                self._maybe_note_remote()
                d = sanitize_date(body.get("date") or "")
                if not d:
                    self._send_json(400, {"error": "ต้องระบุวันที่รูปแบบ YYYY-MM-DD"})
                    return
                try:
                    res = ctx.store.delete_events_by_date(d)
                except ValueError as ex:
                    self._send_json(400, {"error": str(ex)})
                    return
                ctx.controller.log(f"[JOB] ลบภาพและเคสของวันที่ {d} แล้ว ({res['deletedEvents']} เคส, {res['deletedImages']} ไฟล์)")
                self._send_json(200, {"ok": True, **res})
                return

            if path == "/api/brain/import":
                self._maybe_note_remote()
                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    clen = 0
                if clen > 8 * 1024 * 1024:
                    self._send_json(400, {"error": "ไฟล์สมอง AI มีขนาดใหญ่เกิน 8 MB"})
                    return
                try:
                    res = ctx.import_brain_snapshot(body)
                    ctx.controller.log(
                        f"[BRAIN] นำเข้า/รวมสมอง AI สำเร็จ (รถ {(res.get('vehicles') or {}).get('total', 0)} คัน)"
                    )
                    self._send_json(200, res)
                except ValueError as ex:
                    self._send_json(400, {"error": str(ex)})
                except Exception as ex:
                    self._send_json(500, {"error": f"นำเข้าสมอง AI ไม่สำเร็จ: {ex}"})
                return

            if path == "/api/brain/sync-now":
                self._maybe_note_remote()
                src_url = body.get("sourceUrl") if isinstance(body, dict) else None
                ok, msg, res = ctx.sync_brain_from_source(src_url)
                if not ok:
                    self._send_json(400, {"ok": False, "error": msg, "brainSync": ctx.get_brain_sync_status()})
                    return
                self._send_json(200, {"ok": True, "message": msg, "result": res, "brainSync": ctx.get_brain_sync_status()})
                return

            if path == "/api/camera-zones":
                self._maybe_note_remote()
                act = str(body.get("action") or "save").strip().lower()
                cam_id = str(body.get("camId") or "").strip()
                if act == "clear_fp":
                    removed = ctx.intel_db.clear_false_positives(cam_id) if ctx.intel_db is not None else 0
                    ctx.controller.log(f"[ROI] ล้างจุดหลอกที่สอน AI แล้ว ({cam_id or 'ทั้งหมด'}: {removed} จุด)")
                    self._send_json(200, {"ok": True, "removed": removed, "falsePositives": ctx.intel_db.list_false_positives() if ctx.intel_db is not None else []})
                    return
                zones = load_camera_zones(ctx.data_dir)
                if act == "clear":
                    if cam_id:
                        zones.pop(cam_id, None)
                    else:
                        zones = {}
                    saved = save_camera_zones(ctx.data_dir, zones)
                    ctx.controller.log(f"[ROI] ล้างโซนกล้องแล้ว ({cam_id or 'ทั้งหมด'})")
                    self._send_json(200, {"ok": True, "zones": saved})
                    return
                if not cam_id:
                    self._send_json(400, {"error": "ต้องระบุ camId"})
                    return
                zones[cam_id] = {
                    "include": list(body.get("include") or []),
                    "exclude": list(body.get("exclude") or []),
                }
                saved = save_camera_zones(ctx.data_dir, zones)
                ctx.controller.log(f"[ROI] บันทึกโซนกล้อง {cam_id} สำเร็จ")
                self._send_json(200, {"ok": True, "zones": saved})
                return

            if path == "/api/events/feedback":
                self._maybe_note_remote()
                act = str(body.get("action") or "").strip().lower()
                ev_id = str(body.get("id") or "").strip()
                date_str = sanitize_date(body.get("date") or "")
                if act == "confirm":
                    if not ev_id:
                        self._send_json(400, {"error": "ต้องระบุ id"})
                        return
                    ev = ctx.store.update_event(ev_id, date_str, {"status": "verified"})
                    ctx.controller.log(f"[FEEDBACK] ยืนยันถูกต้อง {ev_id}")
                    self._send_json(200, {"ok": True, "action": act, "event": ev})
                    return
                if act == "correct_plate":
                    plate = clean_str(body.get("plate") or "", 40)
                    if not ev_id or not plate:
                        self._send_json(400, {"error": "ต้องระบุ id และ plate"})
                        return
                    ev = ctx.store.update_event(ev_id, date_str, {"plate": plate, "status": "verified"})
                    ctx.controller.log(f"[FEEDBACK] แก้ป้ายทะเบียน {ev_id} → {plate}")
                    self._send_json(200, {"ok": True, "action": act, "event": ev})
                    return
                if act == "false_positive":
                    cam_id = str(body.get("camId") or "").strip()
                    if not cam_id and ev_id:
                        found = ctx.store.get_event(ev_id)
                        cam_id = str((found or {}).get("parkCam") or (found or {}).get("entryCam") or "").strip()
                    fp_rec = None
                    if cam_id and ctx.intel_db is not None:
                        fp_rec = ctx.intel_db.record_false_positive(
                            cam_id,
                            cx=body.get("cx", 0.5),
                            cy=body.get("cy", 0.5),
                            radius=body.get("radius", 0.08),
                            kind=body.get("kind", "person"),
                            reason=body.get("reason", "ผู้ใช้กดแจ้งจับผิด"),
                        )
                    deleted = False
                    if ev_id and not body.get("keepEvent"):
                        deleted = bool(ctx.store.delete_event(ev_id, date_str))
                    ctx.controller.log(f"[FEEDBACK] สอน AI จับผิด {cam_id or ev_id} (ลบเคส={deleted})")
                    self._send_json(200, {"ok": True, "action": act, "falsePositive": fp_rec, "deleted": deleted})
                    return
                self._send_json(400, {"error": "action ต้องเป็น confirm, correct_plate หรือ false_positive"})
                return

            if path == "/api/cameras/discover":
                self._maybe_note_remote()
                max_ch = 64
                try:
                    if body.get("maxChannels"):
                        max_ch = max(1, min(64, int(body.get("maxChannels"))))
                except Exception:
                    max_ch = 64
                ok, msg = ctx.start_camera_discovery(max_channels=max_ch)
                if not ok:
                    self._send_json(400, {"error": msg, "discovery": ctx.get_discovery_status()})
                    return
                self._send_json(200, {"ok": True, "message": msg, "discovery": ctx.get_discovery_status()})
                return

            if path == "/api/settings":
                act = str(body.get("action") or "save")
                if act == "cleanup":
                    days = ctx.config_mgr.get_config().get("retention_days", 30)
                    res = ctx.store.cleanup_old_data(days)
                    self._send_json(200, {"ok": True, "cleanup": res, "storage": ctx.store.get_storage_stats()})
                    return
                if act == "install_ai":
                    ok, msg = ctx.controller.install_ai_libs_async()
                    self._send_json(200, {"ok": ok, "message": msg})
                    return
                if act == "start_tunnel":
                    st = ctx.tunnel.start(persist=True)
                    self._send_json(200, {
                        "ok": True,
                        "tunnel": st,
                        "settings": ctx.config_mgr.get_public_settings(),
                        "pinRequired": ctx.config_mgr.is_pin_enabled(),
                    })
                    return
                if act == "stop_tunnel":
                    st = ctx.tunnel.stop(persist=True)
                    self._send_json(200, {
                        "ok": True,
                        "tunnel": st,
                        "settings": ctx.config_mgr.get_public_settings(),
                        "pinRequired": ctx.config_mgr.is_pin_enabled(),
                    })
                    return
                if act == "check_update":
                    manifest_url = str(
                        body.get("manifestUrl") or ctx.config_mgr.get_config().get("update_manifest_url") or ""
                    ).strip()
                    if not manifest_url:
                        self._send_json(400, {"error": "ยังไม่ได้ระบุลิงก์ manifest.json"})
                        return
                    try:
                        info = check_remote_update(manifest_url, APP_VERSION)
                    except Exception as ex:
                        self._send_json(400, {"error": f"ตรวจสอบอัปเดตไม่สำเร็จ: {ex}"})
                        return
                    self._send_json(200, {"ok": True, "update": info})
                    return
                if act == "apply_update":
                    manifest_url = str(
                        body.get("manifestUrl") or ctx.config_mgr.get_config().get("update_manifest_url") or ""
                    ).strip()
                    if not manifest_url:
                        self._send_json(400, {"error": "ยังไม่ได้ระบุลิงก์ manifest.json"})
                        return
                    try:
                        res = download_and_apply_update(manifest_url, ctx.base_dir, APP_VERSION)
                    except Exception as ex:
                        self._send_json(400, {"error": f"อัปเดตจาก URL ไม่สำเร็จ: {ex}"})
                        return
                    ctx.controller.log(
                        f"[UPDATE] อัปเดตเป็น v{res['latestVersion']} จาก URL สำเร็จ ({res['updatedCount']} ไฟล์)"
                    )
                    restarting = ctx.trigger_restart()
                    msg = f"อัปเดตเป็น v{res['latestVersion']} สำเร็จ" + (
                        " — กำลังรีสตาร์ทระบบอัตโนมัติ" if restarting else ""
                    )
                    self._send_json(200, {"ok": True, "restarting": restarting, "message": msg, **res})
                    return
                settings_patch = body.get("settings") if isinstance(body.get("settings"), dict) else body
                try:
                    updated = ctx.config_mgr.update_settings(settings_patch)
                except ValueError as ex:
                    self._send_json(400, {"error": str(ex)})
                    return
                if isinstance(settings_patch, dict) and str(settings_patch.get("pin") or "").strip():
                    ctx.tokens.rotate()
                self._send_json(200, {
                    "ok": True,
                    "settings": updated,
                    "pinRequired": ctx.config_mgr.is_pin_enabled(),
                })
                return

            if path == "/api/intelligence":
                self._maybe_note_remote()
                snap = ctx.get_intelligence_snapshot()
                self._send_json(200, {"ok": True, **snap})
                return

            if path == "/api/brain/export":
                self._maybe_note_remote()
                try:
                    snap = ctx.export_brain_snapshot()
                    self._send_json(200, {"ok": True, **snap})
                except Exception as ex:
                    self._send_json(500, {"error": f"ส่งออกสมอง AI ไม่สำเร็จ: {ex}"})
                return

            if path == "/api/cameras":
                self._maybe_note_remote()
                self._send_json(200, {
                    "ok": True,
                    "cameras": ctx.get_cameras(),
                    "discovery": ctx.get_discovery_status(),
                })
                return

            if path == "/api/staff":
                self._maybe_note_remote()
                text = str(body.get("staffText") or "")
                saved = ctx.store.save_staff_text(text)
                self._send_json(200, {"ok": True, "count": len(saved), "staff": saved})
                return

            if path == "/api/export":
                fmt = "csv" if str(body.get("format") or "").lower() == "csv" else "xlsx"
                events = body.get("events") if isinstance(body.get("events"), list) else ctx.store.list_events(body.get("date") or "", limit=1000)
                day_tag = datetime.now().strftime("%Y-%m-%d")
                if fmt == "csv":
                    raw = build_csv_bytes(events)
                    self._send_bytes(200, raw, "text/csv; charset=utf-8", extra_headers={
                        "Content-Disposition": f'attachment; filename="SOC_CCTV_AI_{day_tag}.csv"'
                    })
                else:
                    raw = build_xlsx_bytes(events)
                    self._send_bytes(200, raw, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", extra_headers={
                        "Content-Disposition": f'attachment; filename="SOC_CCTV_AI_{day_tag}.xlsx"'
                    })
                return

            if path == "/api/cctv-ai":
                self._handle_cctv_ai(body)
                return

            self._send_json(404, {"error": "Not found"})

        def _handle_cctv_ai(self, body):
            action = str(body.get("action") or "")

            if action == "list":
                self._maybe_note_remote()
                events = ctx.store.list_events(body.get("date") or "", limit=200)
                ag, cmd, lf = ctx.controller.get_snapshot()
                cam_frames, timeline, decisions, ctrl = ctx.controller.get_monitor_extras()
                self._send_json(200, {
                    "ok": True,
                    "events": events,
                    "count": len(events),
                    "agentStatus": ag,
                    "agentCommand": cmd,
                    "liveFrame": lf,
                    "camFrames": cam_frames,
                    "timeline": timeline,
                    "aiDecisions": decisions,
                    "control": ctrl,
                    "cameraNode": ctx.get_camera_node_status(),
                    "syncMeta": self._build_sync_meta(ag, cmd),
                })
                return

            if action == "live_status":
                self._maybe_note_remote()
                ag, cmd, lf = ctx.controller.get_snapshot()
                cam_frames, timeline, decisions, ctrl = ctx.controller.get_monitor_extras()
                self._send_json(200, {
                    "ok": True,
                    "agentStatus": ag,
                    "agentCommand": cmd,
                    "liveFrame": lf,
                    "camFrames": cam_frames,
                    "timeline": timeline,
                    "aiDecisions": decisions,
                    "control": ctrl,
                    "cameraNode": ctx.get_camera_node_status(),
                    "syncMeta": self._build_sync_meta(ag, cmd),
                })
                return

            if action == "heartbeat":
                raw_st = body.get("status") if isinstance(body.get("status"), dict) else body
                ag, lf = ctx.controller.update_heartbeat(raw_st)
                self._send_json(200, {
                    "ok": True,
                    "agentStatus": ag,
                    "liveFrame": lf,
                    "control": ctx.controller.get_runtime_control(),
                })
                return

            if action == "control":
                self._maybe_note_remote()
                patch = body.get("control") if isinstance(body.get("control"), dict) else body
                ctrl = ctx.controller.set_runtime_control(patch)
                self._send_json(200, {"ok": True, "control": ctrl})
                return

            if action == "command":
                self._maybe_note_remote()
                cmd = ctx.controller.dispatch_command(body.get("command"))
                self._send_json(200, {"ok": True, "command": cmd})
                return

            if action == "ingest":
                ev = ctx.store.ingest_event(body.get("event"))
                self._send_json(200, {"ok": True, "event": ev})
                return

            if action == "update":
                self._maybe_note_remote()
                eid = sanitize_id(body.get("id"))
                if not eid:
                    self._send_json(400, {"error": "ต้องระบุ id"})
                    return
                updated = ctx.store.update_event(eid, body.get("date") or "", body.get("patch"))
                if not updated:
                    self._send_json(404, {"error": "ไม่พบรายการตรวจจับนี้"})
                    return
                self._send_json(200, {"ok": True, "event": updated})
                return

            if action == "delete":
                self._maybe_note_remote()
                eid = sanitize_id(body.get("id"))
                if not eid:
                    self._send_json(400, {"error": "ต้องระบุ id"})
                    return
                deleted = ctx.store.delete_event(eid, body.get("date") or "")
                self._send_json(200, {"ok": True, "deleted": deleted})
                return

            self._send_json(400, {"error": f"ไม่รู้จักคำสั่ง: {action}"})

    return SocLocalHandler


def create_server(host="0.0.0.0", port=8088, base_dir=None, data_dir=None, log_cb=None, on_restart=None, auto_tunnel=False):
    base = os.path.abspath(base_dir or os.path.dirname(os.path.abspath(__file__)))
    ctx = AppContext(base, data_dir, port, log_cb=log_cb, on_restart=on_restart)
    httpd = ThreadingHTTPServer((host, int(port)), _make_handler(ctx))
    # Update actual bound port (important when port=0 in tests)
    actual_port = httpd.server_address[1]
    ctx.port = actual_port
    ctx.controller.local_port = actual_port
    ctx.tunnel.local_port = actual_port
    if auto_tunnel and ctx.config_mgr.get_config().get("tunnel_enabled"):
        ctx.tunnel.start(persist=False)
    return httpd, ctx


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    base_dir = os.path.dirname(os.path.abspath(__file__))
    cfg_port = ConfigManager(base_dir).get_config().get("port", 8088)

    ap = argparse.ArgumentParser(description="SOC Vision AI — Local Edition Server")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=cfg_port)
    ap.add_argument("--data-dir", default=os.path.join(base_dir, "data"))
    ap.add_argument("--headless", action="store_true", help="Run server in console without GUI")
    ap.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    ap.add_argument("--online", action="store_true", help="Start Cloudflare Tunnel automatically")
    args = ap.parse_args()

    httpd, ctx = create_server(
        args.host, args.port, base_dir=base_dir, data_dir=args.data_dir, log_cb=print, auto_tunnel=True
    )
    if args.online:
        ctx.tunnel.start(persist=True)

    def _restart_headless():
        print("[UPDATE] กำลังรีสตาร์ทเซิร์ฟเวอร์เพื่อใช้เวอร์ชันใหม่ (คงลิงก์ Cloudflare เดิม)...", flush=True)
        try:
            ctx.shutdown(keep_tunnel=True)
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass
        spawn_delayed_relaunch(base_dir, headless=True, port=ctx.port, data_dir=ctx.data_dir)
        os._exit(0)

    ctx._on_restart = _restart_headless
    local_url = f"http://localhost:{ctx.port}"
    print(f"=== SOC Vision AI Local Edition v{APP_VERSION} ===", flush=True)
    print(f"  Local : {local_url}", flush=True)
    for u in ctx.lan_urls():
        print(f"  LAN   : {u}", flush=True)
    print(f"  Data  : {ctx.data_dir}", flush=True)
    print("  Press Ctrl+C to stop.", flush=True)

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(local_url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[SHUTDOWN] Stopping SOC Vision AI Local Server...", flush=True)
    finally:
        httpd.shutdown()
        httpd.server_close()
        ctx.shutdown()


if __name__ == "__main__":
    main()
