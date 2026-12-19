"""SOC Parking AI Vision Agent (0-Token Local RTSP + YOLO11 + EasyOCR)
Supports BOTH:
  - Playback mode: scan NVR6 historical footage (e.g., 06:00 - 08:00) across 18 cameras
  - Live mode:     realtime monitoring across 18 cameras
Sends compressed dual-evidence frames (car+plate + person exit) to /api/cctv-ai
and saves local backup in captures/<YYYY-MM-DD>/log.csv.
"""
import argparse
import base64
import csv
import json
import os
import re
import socket
import importlib.util
import shutil
import sys
import tempfile
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor

warnings.filterwarnings("ignore", message=".*pin_memory.*")
from datetime import datetime, timedelta
from urllib.parse import quote

import cv2
import requests
import torch
from ultralytics import YOLO

from nvr_cameras import (
    CameraRoleLearner,
    DEFAULT_CAMERAS,
    NvrAlertStreamListener,
    OUTSIDE_ROAD_CAMS,
    PINNED_ENTRANCE_CAMS,
    download_nvr_clip,
    filter_cams_with_motion,
    load_camera_registry,
    search_nvr_motion_windows,
)
from soc_intelligence import IntelligenceDB, MotionGate, PersonReIDEmbedder, PersonRelayMesh
from soc_vision_reid import (
    AdaptiveSpeedController,
    CaptureDedupMemory,
    CooperativeMesh,
    CpuLoadGuard,
    EntrancePairConfirmer,
    EntranceZoneFilter,
    IncomingVehicleFilter,
    PlateVoteBuffer,
    SyncClockController,
    ThaiPlateLocator,
    VehicleHuntQueue,
    VerificationAuditTracker,
    check_spawn_at_door,
    compute_crop_sharpness,
    enhance_plate_crop,
    extract_brand_model_from_ocr,
    extract_outfit_thai,
    filter_boxes_by_zones,
    format_vehicle_label,
    frame_has_motion,
    is_likely_golf_cart,
    load_camera_zones,
    merge_convoy_hunt_tasks,
    preflight_nvr_rtsp,
    register_dynamic_cameras,
    sort_ocr_lines_thai,
)

PLATE_LOCATOR = None
_THREAD_YOLO = threading.local()
_YOLO_INIT_LOCK = threading.Lock()


def _get_thread_yolo(model_path):
    """Reuse one YOLO detector per worker thread; reset predictor so ByteTrack never leaks across cameras."""
    cache = getattr(_THREAD_YOLO, "models", None)
    if cache is None:
        cache = {}
        _THREAD_YOLO.models = cache
    m = cache.get(model_path)
    if m is None:
        with _YOLO_INIT_LOCK:
            m = YOLO(model_path, task="detect")
        cache[model_path] = m
    else:
        m.predictor = None
    return m


def _extract_detections(res, fallback_tracks, sim_ts):
    """Extract person (conf>=0.40) and vehicle (conf>=0.28) detections even when ByteTrack id is None."""
    persons, person_tracks, cars, car_tracks = [], [], [], []
    if res is None or getattr(res, "boxes", None) is None:
        return persons, person_tracks, cars, car_tracks
    boxes = res.boxes
    xyxy_list = boxes.xyxy.tolist() if getattr(boxes, "xyxy", None) is not None else []
    cls_list = boxes.cls.tolist() if getattr(boxes, "cls", None) is not None else []
    conf_raw = getattr(boxes, "conf", None)
    conf_list = conf_raw.tolist() if conf_raw is not None else [1.0] * len(xyxy_list)
    id_raw = getattr(boxes, "id", None)
    id_list = id_raw.int().tolist() if id_raw is not None else [None] * len(xyxy_list)

    next_neg = int(fallback_tracks.get("_next_neg", -1))
    seen_map = fallback_tracks.setdefault("items", {})
    stale = [k for k, v in seen_map.items() if (float(sim_ts) - v[2]) > 2.5]
    for k in stale:
        seen_map.pop(k, None)

    for box, cls, conf, raw_tid in zip(xyxy_list, cls_list, conf_list, id_list):
        cls_i = int(cls)
        if cls_i not in (0, 2, 5, 7):
            continue
        conf_f = float(conf)
        if cls_i == 0 and conf_f < 0.40:
            continue
        if cls_i != 0 and conf_f < 0.28:
            continue
        if raw_tid is not None:
            tid = int(raw_tid)
        else:
            cx = (float(box[0]) + float(box[2])) * 0.5
            cy = (float(box[1]) + float(box[3])) * 0.5
            best_tid = None
            best_dist = 120.0
            for ftid, (fcx, fcy, fts, fcls) in seen_map.items():
                if fcls != cls_i or (float(sim_ts) - fts) > 2.5:
                    continue
                d = ((cx - fcx) ** 2 + (cy - fcy) ** 2) ** 0.5
                if d < best_dist:
                    best_dist = d
                    best_tid = ftid
            if best_tid is None:
                tid = next_neg
                next_neg -= 1
            else:
                tid = best_tid
            seen_map[tid] = (cx, cy, float(sim_ts), cls_i)
        if cls_i == 0:
            persons.append(box)
            person_tracks.append((tid, box))
        else:
            cars.append((tid, box))
            car_tracks.append((tid, box, cls_i))
    fallback_tracks["_next_neg"] = next_neg
    return persons, person_tracks, cars, car_tracks


def resolve_accelerated_yolo_model(model_path, data_dir, use_gpu=False):
    """Export/cache YOLO11n into OpenVINO (Intel CPU) or ONNX once for 2-3x faster CPU inference."""
    if use_gpu:
        return model_path, "CUDA"
    models_dir = os.path.join(data_dir, "models")
    stem = os.path.splitext(os.path.basename(str(model_path or "yolo11n.pt")))[0]
    try:
        os.makedirs(models_dir, exist_ok=True)
    except OSError:
        return model_path, "PyTorch CPU"
    if importlib.util.find_spec("openvino") is not None:
        ov_dir = os.path.join(models_dir, f"{stem}_openvino_model")
        if not os.path.isdir(ov_dir):
            try:
                print(f"[AI-ENGINE] กำลังแปลง {stem} เป็น OpenVINO CPU ครั้งแรก (เร่งความเร็ว 2-3x)...", flush=True)
                exported = YOLO(model_path).export(format="openvino", imgsz=640, half=False)
                if exported and os.path.isdir(exported) and os.path.abspath(exported) != os.path.abspath(ov_dir):
                    if os.path.exists(ov_dir):
                        shutil.rmtree(ov_dir, ignore_errors=True)
                    shutil.move(exported, ov_dir)
            except Exception as ex:
                print(f"[WARN] แปลง OpenVINO ข้ามไปใช้ตัวสำรอง: {ex}", flush=True)
        if os.path.isdir(ov_dir):
            return ov_dir, "OpenVINO CPU"
    if importlib.util.find_spec("onnxruntime") is not None:
        onnx_path = os.path.join(models_dir, f"{stem}.onnx")
        if not os.path.isfile(onnx_path):
            try:
                print(f"[AI-ENGINE] กำลังแปลง {stem} เป็น ONNX CPU ครั้งแรก...", flush=True)
                exported = YOLO(model_path).export(format="onnx", imgsz=640)
                if exported and os.path.isfile(exported) and os.path.abspath(exported) != os.path.abspath(onnx_path):
                    shutil.move(exported, onnx_path)
            except Exception as ex:
                print(f"[WARN] แปลง ONNX ข้ามไปใช้ PyTorch CPU: {ex}", flush=True)
        if os.path.isfile(onnx_path):
            return onnx_path, "ONNX CPU"
    return model_path, "PyTorch CPU"


class MultiBackendOCR:
    """Lazy OCR wrapper: prefers RapidOCR-ONNX, then PaddleOCR(lang='th'), else EasyOCR(['th', 'en'])."""

    def __init__(self, use_gpu=False):
        self.backend = "EasyOCR"
        self._rapid = None
        self._paddle = None
        self._easy = None
        if importlib.util.find_spec("rapidocr_onnxruntime") is not None:
            try:
                from rapidocr_onnxruntime import RapidOCR
                self._rapid = RapidOCR()
                self.backend = "RapidOCR-ONNX"
                return
            except Exception as ex:
                print(f"[WARN] โหลด RapidOCR ไม่สำเร็จ สลับใช้ตัวสำรอง: {ex}", flush=True)
        if importlib.util.find_spec("paddleocr") is not None:
            try:
                from paddleocr import PaddleOCR
                self._paddle = PaddleOCR(use_angle_cls=True, lang="th", show_log=False)
                self.backend = "PaddleOCR-TH"
                return
            except Exception as ex:
                print(f"[WARN] โหลด PaddleOCR ไม่สำเร็จ สลับใช้ EasyOCR: {ex}", flush=True)
        import easyocr
        self._easy = easyocr.Reader(["th", "en"], gpu=use_gpu)
        self.backend = "EasyOCR"

    def readtext(self, bgr_crop):
        if self._rapid is not None:
            raw, _ = self._rapid(bgr_crop)
            out = []
            for item in (raw or []):
                try:
                    bbox, text, score = item[0], item[1], item[2]
                    out.append((bbox, str(text), float(score)))
                except Exception:
                    continue
            return out
        if self._paddle is not None:
            raw = self._paddle.ocr(bgr_crop, cls=True) or []
            out = []
            for line in raw:
                if not line:
                    continue
                for word in line:
                    try:
                        bbox, info = word[0], word[1]
                        out.append((bbox, str(info[0]), float(info[1])))
                    except Exception:
                        continue
            return out
        return self._easy.readtext(bgr_crop)

# Default 18 NVR6 cameras (overridden dynamically at runtime by <data_dir>/cameras.json)
CAMERAS = [dict(c) for c in DEFAULT_CAMERAS]

os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;5000000"

csv_lock = threading.Lock()
ocr_lock = threading.Lock()
plate_pool_lock = threading.Lock()
status_lock = threading.Lock()
preview_lock = threading.Lock()
last_preview_ts = [0.0]
last_preview_by_cam = {}
_ASYNC_OCR_EX = ThreadPoolExecutor(max_workers=2, thread_name_prefix="soc-ocr")
recent_plates = []  # [{ts, plate, conf, cam, car_b64, car_path}]
MESH = None
DEDUP_MEM = None
INTEL_DB = None
PERSON_MESH = None
PERSON_EMBEDDER = None
MOTION_GATE = None
ROLE_LEARNER = None
CPU_GUARD = CpuLoadGuard()


def _effective_workers(requested, cap, n_cams):
    """Scale concurrent camera eyes up to 10, throttling automatically if CPU >= 85%."""
    req = max(1, int(requested or 10))
    cpu_pct = CPU_GUARD.sample_cpu() if hasattr(CPU_GUARD, "sample_cpu") else 0.0
    if cpu_pct >= 85.0:
        req = max(4, req // 2)
    return max(1, min(req, int(cap), max(1, int(n_cams))))


_HW_DECODE_LOCK = threading.Lock()
_HW_DECODE_STATE = {"disabled": False, "probed": False}


def _open_ffmpeg_cap(url):
    params = []
    if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
        params.extend([cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 4000])
    if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
        params.extend([cv2.CAP_PROP_READ_TIMEOUT_MSEC, 4000])
    if params:
        try:
            return cv2.VideoCapture(url, cv2.CAP_FFMPEG, params)
        except TypeError:
            pass
    return cv2.VideoCapture(url, cv2.CAP_FFMPEG)


def open_video_capture(url, hw_decode=True):
    """Try D3D11VA hardware decode on Windows once; then open RTSP streams concurrently with 5s timeout."""
    use_hw = bool(hw_decode and os.name == "nt")
    if use_hw and not _HW_DECODE_STATE["probed"]:
        with _HW_DECODE_LOCK:
            if not _HW_DECODE_STATE["probed"]:
                os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;5000000|hwaccel;d3d11va"
                cap = _open_ffmpeg_cap(url)
                if cap.isOpened():
                    _HW_DECODE_STATE["probed"] = True
                    return cap
                try:
                    cap.release()
                except Exception:
                    pass
                _HW_DECODE_STATE["disabled"] = True
                _HW_DECODE_STATE["probed"] = True
    if use_hw and not _HW_DECODE_STATE["disabled"]:
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;5000000|hwaccel;d3d11va"
    else:
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp|stimeout;5000000"
    return _open_ffmpeg_cap(url)
AGENT_STATE = {
    "done_cams": 0,
    "total_cams": len(CAMERAS),
    "events_found": 0,
    "host": socket.gethostname()[:40],
    "device": "CPU",
    "last_cmd_id": "",
    "cameras": [],
    "started_at": 0,
    "duration_min": 0,
    "clip_time": "",
    "cam_progress": {},
    "frame_seq": 0,
    "mode": "",
    "mission": "plate_person",
    "current_speed": 1,
    "speed_mode": "auto",
    "ai_reason": "",
    "paused": False,
    "cpu_pct": 0.0,
    "speed_cap": 16,
    "dedup_skipped": 0,
    "master_clock": "",
    "active_eyes": [],
    "hunt_queue": None,
    "verify_audit": None,
    "person_journeys": [],
    "study_stats": None,
    "frames_processed": 0,
    "cams_opened": 0,
    "cams_failed": 0,
    "parked_ignored": 0,
    "entrance_triggers": 0,
    "motion_skipped": 0,
    "last_error": "",
}
RUNTIME_CONTROL = {
    "speedMode": "auto",
    "paused": False,
    "seekSeq": 0,
    "seekDeltaSec": 0,
    "seekCam": "",
    "seekTargetTime": "",
}


def compute_job_metrics():
    """Called under status_lock. Returns (progress_pct, eta_sec)."""
    started = float(AGENT_STATE.get("started_at") or 0)
    elapsed_sec = max(0.0, (time.time() * 1000.0 - started) / 1000.0) if started > 0 else 0.0
    mode = AGENT_STATE.get("mode", "")
    if mode == "playback":
        total = float(max(1, AGENT_STATE.get("total_cams") or 1))
        active_sum = sum(float(v) for v in AGENT_STATE.get("cam_progress", {}).values())
        frac = (float(AGENT_STATE.get("done_cams") or 0) + active_sum) / total
        pct = int(round(max(0.0, min(100.0, frac * 100.0))))
        if pct >= 100:
            eta = 0
        elif pct >= 2 and elapsed_sec > 0:
            eta = int(round(elapsed_sec * (100.0 - pct) / float(pct)))
        else:
            eta = -1
        return pct, eta
    if mode == "live" and int(AGENT_STATE.get("duration_min") or 0) > 0:
        total_s = float(AGENT_STATE["duration_min"]) * 60.0
        pct = int(round(max(0.0, min(100.0, (elapsed_sec / total_s) * 100.0))))
        eta = max(0, int(round(total_s - elapsed_sec)))
        return pct, eta
    if mode == "test":
        pct = 100 if int(AGENT_STATE.get("done_cams") or 0) >= 1 else 15
        return pct, (0 if pct == 100 else 3)
    return 0, -1


def _local_headers():
    headers = {"Content-Type": "application/json"}
    wkey = os.environ.get("SOC_LOCAL_WORKER_KEY", "").strip()
    if wkey:
        headers["X-Local-Worker-Key"] = wkey
    return headers


def send_heartbeat(cfg, state, mode, date_str, start_t="", end_t="", current_cam="", message="", preview_img="", preview_cam="", preview_at=0, cars=0, persons=0, cam_id="", current_speed=None, speed_mode=None, ai_reason=None, ai_decision=None, paused=None):
    local_url = str(cfg.get("_local_url") or f"http://127.0.0.1:{int(cfg.get('port') or 8088)}/api/cctv-ai").strip()
    if not local_url:
        return False
    with status_lock:
        pct, eta = compute_job_metrics()
        if state == "done":
            pct, eta = 100, 0
        st_obj = {
            "state": state,
            "mode": mode,
            "mission": AGENT_STATE["mission"],
            "date": date_str,
            "startTime": start_t,
            "endTime": end_t,
            "currentCam": current_cam,
            "camId": cam_id,
            "doneCams": AGENT_STATE["done_cams"],
            "totalCams": AGENT_STATE["total_cams"],
            "eventsFound": AGENT_STATE["events_found"],
            "device": AGENT_STATE["device"],
            "host": AGENT_STATE["host"],
            "lastCmdId": AGENT_STATE["last_cmd_id"],
            "cameras": AGENT_STATE["cameras"],
            "startedAt": AGENT_STATE["started_at"],
            "durationMin": AGENT_STATE["duration_min"],
            "clipTime": AGENT_STATE["clip_time"],
            "progressPct": pct,
            "etaSec": eta,
            "frameSeq": AGENT_STATE["frame_seq"],
            "currentSpeed": int(current_speed if current_speed is not None else AGENT_STATE["current_speed"]),
            "speedMode": str(speed_mode if speed_mode is not None else AGENT_STATE["speed_mode"]),
            "aiReason": str(ai_reason if ai_reason is not None else AGENT_STATE["ai_reason"])[:180],
            "paused": bool(paused if paused is not None else AGENT_STATE["paused"]),
            "cpuPct": round(float(AGENT_STATE.get("cpu_pct") or 0.0), 1),
            "speedCap": int(AGENT_STATE.get("speed_cap") or 16),
            "dedupSkipped": int(AGENT_STATE.get("dedup_skipped") or 0),
            "masterClock": str(AGENT_STATE.get("master_clock") or ""),
            "entranceTriggers": int(AGENT_STATE.get("entrance_triggers") or 0),
            "motionSkipped": int(AGENT_STATE.get("motion_skipped") or 0),
            "activeEyes": list(AGENT_STATE.get("active_eyes") or []),
            "memoryCount": MESH.memory_db.count_vehicles() if MESH else 0,
            "reidBackend": MESH.embedder.backend if MESH else "",
            "activeJourneys": MESH.get_live_summary(6) if MESH else [],
            "personJourneys": PERSON_MESH.get_active_journeys(8) if PERSON_MESH else [],
            "studyStats": AGENT_STATE.get("study_stats"),
            "huntQueue": AGENT_STATE.get("hunt_queue"),
            "verifyAudit": AGENT_STATE.get("verify_audit"),
            "message": message[:200],
        }
        if preview_img:
            st_obj["previewImg"] = preview_img
            st_obj["previewCam"] = preview_cam or current_cam
            st_obj["previewAt"] = int(preview_at or int(time.time() * 1000))
            st_obj["cars"] = int(cars or 0)
            st_obj["persons"] = int(persons or 0)
        if isinstance(ai_decision, dict):
            st_obj["aiDecision"] = ai_decision
        payload = {"action": "heartbeat", "status": st_obj}
    try:
        r = requests.post(local_url, json=payload, headers=_local_headers(), timeout=10)
        if r.ok:
            try:
                resp = r.json()
                ctrl = resp.get("control") if isinstance(resp, dict) else None
                if isinstance(ctrl, dict):
                    with status_lock:
                        for k in ("speedMode", "paused", "seekSeq", "seekDeltaSec", "seekCam", "seekTargetTime"):
                            if k in ctrl:
                                RUNTIME_CONTROL[k] = ctrl[k]
                        AGENT_STATE["paused"] = bool(RUNTIME_CONTROL.get("paused", False))
            except Exception:
                pass
        return r.ok
    except Exception:
        return False


def load_config(path):
    if not os.path.exists(path):
        alt = path + ".json"
        if os.path.exists(alt):
            try:
                os.replace(alt, path)
                print(f"[INFO] แก้ชื่อไฟล์ {alt} -> {path} ให้อัตโนมัติแล้ว")
            except Exception:
                path = alt
        else:
            print(f"[ERROR] ไม่พบไฟล์ {path} — กรุณาก๊อป config.example.json เป็น config.json แล้วใส่รหัส NVR")
            sys.exit(1)
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def build_rtsp_url(cfg, ch, mode, stream_code, start_dt=None, end_dt=None):
    user = quote(str(cfg["nvr_user"]), safe="")
    pwd = quote(str(cfg["nvr_pass"]), safe="")
    ip = cfg["nvr_ip"]
    port = cfg.get("rtsp_port", 554)
    track = f"{ch}0{stream_code}"
    if mode == "playback" and start_dt and end_dt:
        tz_shift = int(cfg.get("playback_tz_shift_hours", 0))
        s = (start_dt + timedelta(hours=tz_shift)).strftime("%Y%m%dT%H%M%SZ")
        e = (end_dt + timedelta(hours=tz_shift)).strftime("%Y%m%dT%H%M%SZ")
        return f"rtsp://{user}:{pwd}@{ip}:{port}/Streaming/tracks/{track}?starttime={s}&endtime={e}"
    return f"rtsp://{user}:{pwd}@{ip}:{port}/Streaming/Channels/{track}"


def encode_jpg_b64(frame, max_w=720, quality=72):
    h, w = frame.shape[:2]
    if w > max_w:
        scale = max_w / float(w)
        frame = cv2.resize(frame, (max_w, int(h * scale)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")


def annotate_preview(frame, cam_label, mode, sim_ts, cars, persons, plates_by_tid=None, pct=0, car_labels_by_tid=None, exit_links=None, speed=1, speed_mode="auto"):
    h, w = frame.shape[:2]
    max_w = 640
    scale = (max_w / float(w)) if w > max_w else 1.0
    img = cv2.resize(frame, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA) if scale < 1.0 else frame.copy()
    plates_map = plates_by_tid or {}
    labels_map = car_labels_by_tid or {}

    for tid, box in cars:
        x1, y1, x2, y2 = [int(v * scale) for v in box]
        cv2.rectangle(img, (x1, y1), (x2, y2), (160, 145, 15), 2)
        extra = str(labels_map.get(tid) or "").encode("ascii", "ignore").decode("ascii").strip()[:16]
        if extra:
            tag = f"CAR #{tid} [{extra}]"
        else:
            tag = f"CAR #{tid} [OK]" if plates_map.get(tid) else f"CAR #{tid}"
        ty = max(16, y1 - 5)
        cv2.rectangle(img, (x1, ty - 14), (min(img.shape[1] - 1, x1 + len(tag) * 7 + 8), ty + 3), (160, 145, 15), -1)
        cv2.putText(img, tag, (x1 + 4, ty - 1), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1, cv2.LINE_AA)

    for box in persons:
        x1, y1, x2, y2 = [int(v * scale) for v in box]
        cv2.rectangle(img, (x1, y1), (x2, y2), (30, 140, 235), 2)
        ty = max(16, y1 - 5)
        cv2.rectangle(img, (x1, ty - 14), (min(img.shape[1] - 1, x1 + 60), ty + 3), (30, 140, 235), -1)
        cv2.putText(img, "PERSON", (x1 + 4, ty - 1), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1, cv2.LINE_AA)

    # Draw bright green connector line between parked car and confirmed exiting driver
    for cbox, pbox in (exit_links or []):
        cx = int(((cbox[0] + cbox[2]) * 0.5) * scale)
        cy = int(((cbox[1] + cbox[3]) * 0.5) * scale)
        px = int(((pbox[0] + pbox[2]) * 0.5) * scale)
        py = int(((pbox[1] + pbox[3]) * 0.5) * scale)
        cv2.line(img, (cx, cy), (px, py), (50, 220, 110), 2, cv2.LINE_AA)
        cv2.circle(img, (px, py), 5, (50, 220, 110), -1)

    # Compact ASCII HUD strip (OpenCV putText only renders ASCII cleanly)
    dt_str = datetime.fromtimestamp(sim_ts or time.time()).strftime("%H:%M:%S")
    pct_txt = f" | {pct}%" if pct > 0 else ""
    spd_tag = f" | {'AUTO' if str(speed_mode) == 'auto' else 'SPD'} x{int(speed or 1)}" if mode == "playback" else ""
    hud = f"{cam_label} | {mode.upper()} {dt_str}{spd_tag} | CAR:{len(cars)} PERSON:{len(persons)}{pct_txt}"
    cv2.rectangle(img, (0, 0), (img.shape[1], 24), (20, 26, 36), -1)
    cv2.putText(img, hud, (8, 17), cv2.FONT_HERSHEY_SIMPLEX, 0.43, (235, 248, 255), 1, cv2.LINE_AA)
    return encode_jpg_b64(img, max_w=640, quality=58)


def maybe_push_preview(cfg, frame, cam_label, mode, date_str, start_t, end_t, sim_ts, cars, persons, plates_by_tid=None, force=False, message="", car_labels_by_tid=None, exit_links=None, cam_id="", current_speed=1, speed_mode="auto", ai_reason="", ai_decision=None):
    now = time.time()
    try:
        interval = max(0.3, min(10.0, float(cfg.get("preview_interval_sec", 1.0))))
    except Exception:
        interval = 1.0
    cam_key = str(cam_id or cam_label or "")
    with preview_lock:
        if not force:
            if (now - last_preview_by_cam.get(cam_key, 0.0)) < interval:
                return False
            if (now - last_preview_ts[0]) < 0.25:
                return False
        last_preview_ts[0] = now
        last_preview_by_cam[cam_key] = now
    with status_lock:
        AGENT_STATE["frame_seq"] += 1
        cur_seq = AGENT_STATE["frame_seq"]
        pct, _ = compute_job_metrics()
    if isinstance(ai_decision, dict) and not ai_decision.get("frameSeq"):
        ai_decision = dict(ai_decision, frameSeq=cur_seq)
    b64 = annotate_preview(frame, cam_label, mode, sim_ts, cars, persons, plates_by_tid, pct=pct, car_labels_by_tid=car_labels_by_tid, exit_links=exit_links, speed=current_speed, speed_mode=speed_mode)
    if not b64:
        return False
    msg = message or ai_reason or f"กำลังตรวจ {cam_label} · พบรถ {len(cars)} คัน · คน {len(persons)} คน"
    return send_heartbeat(
        cfg, "running", mode, date_str, start_t, end_t, cam_label, msg,
        preview_img=b64, preview_cam=cam_label, preview_at=int((sim_ts or now) * 1000),
        cars=len(cars), persons=len(persons), cam_id=cam_id,
        current_speed=current_speed, speed_mode=speed_mode, ai_reason=ai_reason, ai_decision=ai_decision,
    )


def overlap(a, b, pad=45):
    return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])


OSD_NOISE_RE = re.compile(
    r"(fd[\s\-_\[\]().]*(?:od)?[\s\-_\[\]().]*\d|\bnvr\b|\bcam\d*\b|\bipcam\b|202\d[-/]\d{2}[-/]\d{2}|\d{2}:\d{2}:\d{2})",
    re.IGNORECASE,
)


def clean_ocr_plate(tokens):
    kept = []
    for raw in tokens or []:
        t = str(raw or "").strip()
        if not t or OSD_NOISE_RE.search(t):
            continue
        if re.search(r"[\u0E00-\u0E7F0-9]", t):
            kept.append(t)
    joined = " ".join(kept).strip()[:30]
    alnum = re.sub(r"[^0-9\u0E00-\u0E7FA-Za-z]", "", joined)
    return joined if len(alnum) >= 2 else ""


def vehicle_type_thai(cls_id):
    return {2: "รถยนต์", 3: "มอเตอร์ไซค์", 5: "รถตู้/บัส", 7: "รถกระบะ/บรรทุก"}.get(int(cls_id), "รถยนต์")


def detect_color_thai(bgr_crop):
    if bgr_crop is None or getattr(bgr_crop, "size", 0) == 0:
        return ""
    hsv = cv2.cvtColor(bgr_crop, cv2.COLOR_BGR2HSV)
    h = float(hsv[:, :, 0].mean())
    s = float(hsv[:, :, 1].mean())
    v = float(hsv[:, :, 2].mean())
    if v < 60:
        return "ดำ"
    if s < 42:
        return "ขาว" if v > 175 else "เทา"
    if h < 10 or h >= 165:
        return "แดง"
    if h < 22:
        return "ส้ม"
    if h < 36:
        return "เหลือง"
    if h < 86:
        return "เขียว"
    if h < 132:
        return "น้ำเงิน"
    return "ม่วง"


def _norm_plate(s):
    return re.sub(r"[\s\-]", "", str(s or "")).upper()


def _parse_ocr_results(results):
    if not results:
        return "", 0, ""
    ordered = sort_ocr_lines_thai(results)
    raw_good = [(str(r[1]).strip(), float(r[2])) for r in ordered if float(r[2]) >= 0.25 and str(r[1] or "").strip()]
    brand_model, plate_tokens = extract_brand_model_from_ocr([t for t, _ in raw_good])
    good = [(t, c) for t, c in raw_good if t in plate_tokens and clean_ocr_plate([t])]
    plate = clean_ocr_plate(plate_tokens)
    if not plate:
        return "", 0, brand_model
    conf = int(round((sum(c for _, c in good) / len(good)) * 100)) if good else 70
    return plate, conf, brand_model


def read_plate(reader, frame, box, plate_locator=None):
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = [max(0, int(v)) for v in box]
    x2, y2 = min(w, x2), min(h, y2)
    car_crop = frame[y1:y2, x1:x2]
    if car_crop.size == 0:
        return "", 0, ""
    locator = plate_locator if plate_locator is not None else PLATE_LOCATOR
    if locator is not None:
        plate_crop, _, _ = locator.locate(car_crop)
        if plate_crop is not None and plate_crop.size > 0:
            enhanced = enhance_plate_crop(plate_crop)
            with ocr_lock:
                tight_results = reader.readtext(enhanced)
            plate, conf, brand_model = _parse_ocr_results(tight_results)
            if plate:
                return plate, conf, brand_model
    # Fallback: lower 62% of vehicle box (also captures brand/model text when plate isn't tight-cropped)
    bw = max(1, x2 - x1)
    px1 = max(0, x1 + int(bw * 0.04))
    px2 = min(w, x2 - int(bw * 0.04))
    py1 = max(0, y1 + int((y2 - y1) * 0.38))
    crop = frame[py1:min(h, y2), px1:px2]
    if crop.size == 0:
        return "", 0, ""
    if crop.shape[1] < 240:
        crop = enhance_plate_crop(crop)
    with ocr_lock:
        results = reader.readtext(crop)
    return _parse_ocr_results(results)


def push_to_web(cfg, event):
    local_url = str(cfg.get("_local_url") or f"http://127.0.0.1:{int(cfg.get('port') or 8088)}/api/cctv-ai").strip()
    if not local_url:
        return False
    try:
        r = requests.post(
            local_url,
            json={"action": "ingest", "event": event},
            headers=_local_headers(),
            timeout=15,
        )
        return r.ok
    except Exception as ex:
        print(f"[WARN] ส่งเข้า Local Server ไม่สำเร็จ (เก็บ CSV ในเครื่องแล้ว): {ex}")
        return False


def save_csv(out_dir, row):
    csv_path = os.path.join(out_dir, "log.csv")
    with csv_lock:
        is_new = not os.path.exists(csv_path)
        with open(csv_path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if is_new:
                w.writerow(["time", "date", "plate", "conf", "entry_cam", "park_cam", "zone", "car_img", "person_img"])
            w.writerow(row)


def match_recent_plate(ev_ts, window_sec=240):
    with plate_pool_lock:
        best = None
        best_dt = window_sec + 1.0
        for item in recent_plates:
            dt = ev_ts - item["ts"]
            if 0 <= dt <= window_sec and dt < best_dt:
                best = item
                best_dt = dt
        return best


def _select_detect_classes(mission, cam_role, active_cars, sim_ts):
    """Vehicle-First -> Parked Door Watch Box: skip person detection until a car has stopped 2-45s."""
    if mission == "person_only":
        return [0]
    if mission == "plate_only":
        return [2, 5, 7]
    if cam_role in ("park", "hybrid") and any(
        st.get("saved_car")
        and (not st.get("saved_person"))
        and 0.8 <= (sim_ts - float(st.get("stopped_since", sim_ts))) <= 45.0
        for st in (active_cars or {}).values()
    ):
        return [0, 2, 5, 7]
    return [2, 5, 7]


def process_camera(cam, cfg, model, reader, mode, date_str, start_dt, end_dt, out_dir, start_t="", end_t="", max_sec=0, count_done=True, mission="plate_person", target_plate="", target_color="", speed_mode="auto", hunt_queue=None, hunt_task=None, stop_event=None, sync_clock=None, audit_tracker=None, save_images=None, force_main_stream=False, entrance_confirmer=None, on_confirmed_entry=None):
    if isinstance(model, str):
        model = _get_thread_yolo(model)
    if save_images is None:
        save_images = (mode in ("playback", "test"))
    # Sub-Stream (2) for fast parking scouting; Main Stream (1) for plate cameras, forced reread, plate_only, x1, or live plate/hybrid
    if mode == "playback":
        stream_code = 1 if (force_main_stream or speed_mode == "1" or mission == "plate_only" or cam["role"] == "plate") else 2
    else:
        stream_code = 1 if (force_main_stream or cam["role"] in ("plate", "hybrid")) else 2
    url = build_rtsp_url(cfg, cam["ch"], mode, stream_code, start_dt, end_dt)
    cam_label = f"{cam['id']} (D{cam['ch']})"
    print(f"[START] {cam_label} · {cam['role']} -> {mode} (s{stream_code}, speed={speed_mode})", flush=True)
    send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, f"กำลังสแกนกล้อง {cam_label}", cam_id=cam["id"])

    local_clip_path = ""
    is_local_clip = False
    cap = None
    if mode == "playback" and start_dt and end_dt and 0 < (end_dt - start_dt).total_seconds() <= 360.0 and cfg.get("fast_http_download", True):
        tmp_path = os.path.join(tempfile.gettempdir(), f"soc_clip_{cam['id']}_{os.getpid()}_{int(time.time() * 1000)}.mp4")
        dl = download_nvr_clip(
            cfg.get("nvr_ip", ""), cfg.get("nvr_user", "admin"), cfg.get("nvr_pass", ""),
            cam["ch"], stream_code, start_dt, end_dt, tmp_path,
        )
        if dl:
            try_cap = cv2.VideoCapture(dl)
            if try_cap.isOpened():
                cap = try_cap
                local_clip_path = dl
                is_local_clip = True
                print(f"[FAST-CLIP] {cam_label} โหลดคลิป HTTP สำเร็จ → สแกนเต็มสปีด", flush=True)
            else:
                try:
                    try_cap.release()
                except Exception:
                    pass
                try:
                    if os.path.exists(dl):
                        os.remove(dl)
                except Exception:
                    pass
    if cap is None:
        cap = open_video_capture(url)
        if not cap.isOpened() and stream_code == 2:
            stream_code = 1
            url = build_rtsp_url(cfg, cam["ch"], mode, stream_code, start_dt, end_dt)
            cap = open_video_capture(url)
    if not cap.isOpened():
        msg = f"เปิดกล้อง {cam_label} ไม่ได้ (เช็กรหัส NVR หรือช่วงเวลา)"
        print(f"[ERR] {msg}", flush=True)
        with status_lock:
            AGENT_STATE["cams_failed"] += 1
            AGENT_STATE["last_error"] = msg
        if mode == "playback" and audit_tracker is not None and start_dt and end_dt:
            audit_tracker.record_failed_slice(cam["id"], start_dt.timestamp(), end_dt.timestamp(), "rtsp_open_failed")
        if count_done:
            with status_lock:
                AGENT_STATE["done_cams"] += 1
        send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, msg, cam_id=cam["id"])
        return

    fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
    default_step = 0.6 if cam["role"] in ("plate", "hybrid") else 1.0
    step_sec = float(cfg.get("sample_interval_sec") or default_step)
    speed_ctrl = AdaptiveSpeedController(base_step_sec=step_sec, speed_mode=speed_mode)
    stream_start_dt = start_dt
    stream_frame_idx = 0
    frames_read = 0
    prev_sim_ts = start_dt.timestamp() if (mode == "playback" and start_dt) else time.time()
    with status_lock:
        last_seek_seq = int(RUNTIME_CONTROL.get("seekSeq") or 0)
    active_cars = {}
    active_persons = {}
    is_pinned_entrance = (cam["id"] in PINNED_ENTRANCE_CAMS)
    incoming_filter = IncomingVehicleFilter(
        enabled=bool(cfg.get("incoming_only", True)),
        cam_role=("plate" if is_pinned_entrance else cam["role"]),
        hunt_active=(hunt_task is not None),
    )
    entrance_roi = EntranceZoneFilter(cam["id"])
    plate_voter = PlateVoteBuffer()
    is_entrance_or_plate = (cam["role"] == "plate" or is_pinned_entrance)
    prev_motion_gray = None
    fallback_tracks = {}
    pending_ocr_futs = []
    last_wall = 0.0
    last_pause_hb = 0.0
    last_burst_rewind_ts = -1e9
    burst_first_ts = None
    started_wall = time.time()
    sent_first_preview = False
    if sync_clock is not None and mode == "playback" and start_dt:
        sync_clock.register_eye(cam["id"], start_dt.timestamp())

    def _reopen_playback(target_dt):
        nonlocal cap, stream_start_dt, stream_frame_idx, fps, prev_sim_ts
        if mode != "playback" or not start_dt or not end_dt:
            return False
        clamped = max(start_dt, min(end_dt - timedelta(seconds=3), target_dt))
        if is_local_clip:
            pos_ms = max(0.0, (clamped - start_dt).total_seconds() * 1000.0)
            cap.set(cv2.CAP_PROP_POS_MSEC, pos_ms)
            stream_start_dt = clamped
            stream_frame_idx = 0
            prev_sim_ts = clamped.timestamp()
            return True
        new_url = build_rtsp_url(cfg, cam["ch"], "playback", stream_code, clamped, end_dt)
        new_cap = cv2.VideoCapture(new_url, cv2.CAP_FFMPEG)
        if not new_cap.isOpened():
            try:
                new_cap.release()
            except Exception:
                pass
            return False
        try:
            cap.release()
        except Exception:
            pass
        cap = new_cap
        stream_start_dt = clamped
        stream_frame_idx = 0
        fps = cap.get(cv2.CAP_PROP_FPS) or fps
        prev_sim_ts = clamped.timestamp()
        incoming_filter.reset_stream()
        return True

    while True:
        if stop_event is not None and stop_event.is_set():
            break
        if max_sec > 0 and (time.time() - started_wall) >= max_sec:
            break
        if mode == "live" and AGENT_STATE["duration_min"] > 0 and AGENT_STATE["started_at"] > 0:
            if (time.time() * 1000.0 - AGENT_STATE["started_at"]) >= AGENT_STATE["duration_min"] * 60000.0:
                break

        # Sync live runtime control (speed mode, pause, seek)
        with status_lock:
            ctrl_snap = dict(RUNTIME_CONTROL)
        speed_ctrl.set_mode(ctrl_snap.get("speedMode") or "auto")

        if ctrl_snap.get("paused"):
            now_p = time.time()
            if (now_p - last_pause_hb) >= 1.8:
                last_pause_hb = now_p
                send_heartbeat(
                    cfg, "running", mode, date_str, start_t, end_t, cam_label,
                    f"⏸ พักชั่วคราวที่ {cam_label}", cam_id=cam["id"],
                    current_speed=speed_ctrl.current_speed, speed_mode=speed_ctrl.mode, paused=True,
                )
            time.sleep(0.35)
            continue

        cur_seek_seq = int(ctrl_snap.get("seekSeq") or 0)
        if mode == "playback" and cur_seek_seq > last_seek_seq:
            last_seek_seq = cur_seek_seq
            seek_cam = str(ctrl_snap.get("seekCam") or "").strip().upper()
            if not seek_cam or seek_cam == cam["id"]:
                seek_t = str(ctrl_snap.get("seekTargetTime") or "").strip()
                seek_delta = int(ctrl_snap.get("seekDeltaSec") or 0)
                target_dt = None
                if seek_t:
                    try:
                        fmt = "%Y-%m-%d %H:%M:%S" if len(seek_t) == 8 else "%Y-%m-%d %H:%M"
                        target_dt = datetime.strptime(f"{date_str} {seek_t}", fmt)
                    except Exception:
                        target_dt = None
                if target_dt is None and seek_delta != 0:
                    target_dt = datetime.fromtimestamp(prev_sim_ts) + timedelta(seconds=seek_delta)
                if target_dt is not None and _reopen_playback(target_dt):
                    t_label = stream_start_dt.strftime("%H:%M:%S")
                    dir_txt = f"ย้อนกลับ {abs(seek_delta)} วิ" if seek_delta < 0 else (f"ข้ามไปหน้า {seek_delta} วิ" if seek_delta > 0 else f"ไปเวลา {t_label}")
                    dec = {
                        "time": t_label, "cam": cam_label, "camId": cam["id"],
                        "prevSpeed": speed_ctrl.current_speed, "speed": speed_ctrl.current_speed,
                        "cars": 0, "persons": 0, "action": "user_seek",
                        "reason": f"{'⏪' if seek_delta < 0 else '⏩'} ผู้ใช้สั่ง{dir_txt} → {t_label}",
                        "frameSeq": AGENT_STATE["frame_seq"],
                    }
                    send_heartbeat(
                        cfg, "running", mode, date_str, start_t, end_t, cam_label,
                        dec["reason"], cam_id=cam["id"], current_speed=speed_ctrl.current_speed,
                        speed_mode=speed_ctrl.mode, ai_reason=dec["reason"], ai_decision=dec,
                    )

        if mode == "playback":
            if is_pinned_entrance:
                eff_step_sec = min(speed_ctrl.step_sec(), 0.8)
            elif hunt_task is not None:
                eff_step_sec = min(speed_ctrl.step_sec(), 1.0)
            elif cam["role"] == "plate":
                eff_step_sec = min(speed_ctrl.step_sec(), 1.5)
            else:
                eff_step_sec = speed_ctrl.step_sec()
            skip_count = max(0, int(round(fps * eff_step_sec)) - 1) if sent_first_preview else 0
            eof_hit = False
            for g_i in range(skip_count):
                if stop_event is not None and stop_event.is_set():
                    break
                if g_i > 0 and g_i % 15 == 0:
                    with status_lock:
                        if RUNTIME_CONTROL.get("paused") or int(RUNTIME_CONTROL.get("seekSeq") or 0) > last_seek_seq:
                            break
                if not cap.grab():
                    eof_hit = True
                    break
                stream_frame_idx += 1
            if stop_event is not None and stop_event.is_set():
                break
            if eof_hit:
                break

        ok, frame = cap.read()
        if not ok:
            if mode == "playback":
                break
            time.sleep(2)
            cap.release()
            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
            continue

        stream_frame_idx += 1
        frames_read += 1
        with status_lock:
            if frames_read == 1:
                AGENT_STATE["cams_opened"] += 1
            AGENT_STATE["frames_processed"] += 1
        if not sent_first_preview:
            sent_first_preview = True
            init_ts = stream_start_dt.timestamp() if (mode == "playback" and stream_start_dt) else time.time()
            maybe_push_preview(
                cfg, frame, cam_label, mode, date_str, start_t, end_t, init_ts, [], [],
                force=True, message=f"เชื่อมต่อกล้อง {cam_label} แล้ว กำลังวิเคราะห์ด้วย AI...",
                cam_id=cam["id"], current_speed=speed_ctrl.current_speed, speed_mode=speed_ctrl.mode,
            )

        if mode == "playback":
            sim_ts = (stream_start_dt + timedelta(seconds=stream_frame_idx / fps)).timestamp()
            dt_sec = max(0.2, sim_ts - prev_sim_ts)
            prev_sim_ts = sim_ts
            total_clip_sec = max(1.0, (end_dt - start_dt).total_seconds())
            cam_frac = max(0.0, min(1.0, (sim_ts - start_dt.timestamp()) / total_clip_sec))
            with status_lock:
                AGENT_STATE["cam_progress"][cam["id"]] = cam_frac
                AGENT_STATE["clip_time"] = datetime.fromtimestamp(sim_ts).strftime("%H:%M:%S")
        else:
            now = time.time()
            if now - last_wall < step_sec:
                continue
            dt_sec = max(0.2, now - prev_sim_ts)
            last_wall = now
            sim_ts = now
            prev_sim_ts = sim_ts
            with status_lock:
                AGENT_STATE["clip_time"] = datetime.fromtimestamp(sim_ts).strftime("%H:%M:%S")

        roi_min_y = float(entrance_roi.cfg.get("min_by_norm", 0.0)) if entrance_roi.cfg else 0.0
        has_mot, prev_motion_gray = frame_has_motion(prev_motion_gray, frame, roi_min_y_norm=roi_min_y)
        if (not has_mot) and frames_read > 3 and (not active_cars) and (not active_persons):
            with status_lock:
                AGENT_STATE["motion_skipped"] += 1
            cpu_info = {"maxSpeed": speed_ctrl.max_speed, "cpuPct": AGENT_STATE.get("cpu_pct", 0.0), "coolSleepSec": 0.0, "changed": False, "reason": ""}
            persons, person_tracks, cars, car_tracks = [], [], [], []
        else:
            t_inf0 = time.perf_counter()
            imgsz = 480 if stream_code == 2 else 640
            det_classes = _select_detect_classes(mission, cam["role"], active_cars, sim_ts)
            res = model.track(frame, persist=True, classes=det_classes, conf=0.28, imgsz=imgsz, verbose=False)[0]
            infer_ms = (time.perf_counter() - t_inf0) * 1000.0
            cpu_info = CPU_GUARD.recommend_max_speed(infer_ms=infer_ms)
            speed_ctrl.set_speed_cap(cpu_info["maxSpeed"])
            with status_lock:
                AGENT_STATE["cpu_pct"] = cpu_info["cpuPct"]
                AGENT_STATE["speed_cap"] = cpu_info["maxSpeed"]
            if cpu_info["coolSleepSec"] > 0:
                time.sleep(cpu_info["coolSleepSec"])
            persons, person_tracks, cars, car_tracks = _extract_detections(res, fallback_tracks, sim_ts)

        # Ignore already-parked stationary cars & outside public road / wrong-way departing cars at FD-OD-5-8
        car_tracks, _parked_ignored = incoming_filter.filter_tracks(car_tracks, stream_frame_idx, sim_ts)
        fh, fw = frame.shape[:2]
        car_tracks, _roi_ignored = entrance_roi.filter_tracks(car_tracks, fw, fh)
        _zone_dir = cfg.get("data_dir") or (INTEL_DB.data_dir if INTEL_DB is not None else "")
        _cam_zones = load_camera_zones(_zone_dir).get(cam["id"]) if _zone_dir else None
        _fp_zones = INTEL_DB.get_false_positives(cam["id"]) if INTEL_DB is not None else []
        if _cam_zones or _fp_zones:
            car_tracks, _z_car_drop = filter_boxes_by_zones(car_tracks, fw, fh, _cam_zones, _fp_zones, kind="car")
            person_tracks, _z_per_drop = filter_boxes_by_zones(person_tracks, fw, fh, _cam_zones, _fp_zones, kind="person")
            _roi_ignored += _z_car_drop + _z_per_drop
            persons = [box for _, box in person_tracks]
        _pre_cart = len(car_tracks)
        car_tracks = [(tid, box, cid) for tid, box, cid in car_tracks if not is_likely_golf_cart(box, fw, fh, cls_id=cid)]
        _parked_ignored += _roi_ignored + (_pre_cart - len(car_tracks))
        if _parked_ignored:
            with status_lock:
                AGENT_STATE["parked_ignored"] += int(_parked_ignored)
        cars = [(tid, box) for tid, box, _ in car_tracks]
        if ROLE_LEARNER is not None and (cars or persons):
            fw_obs = max(1.0, float(frame.shape[1])) if hasattr(frame, "shape") else 1280.0
            max_cw = max((max(0.0, float(b[2]) - float(b[0])) / fw_obs for _, b in cars), default=0.0)
            ROLE_LEARNER.record(cam["id"], cars=len(cars), persons=len(persons), max_car_w_ratio=max_cw)

        # Synchronize Master Clock across all active eyes + AI Adaptive Speed decision
        if mode == "playback":
            eff_cars = len(car_tracks)
            eff_persons = len(person_tracks)
            if sync_clock is not None:
                has_local = (len(person_tracks) > 0) if mission == "person_only" else (len(car_tracks) > 0)
                sync_info = sync_clock.report_and_sync(cam["id"], sim_ts, has_target=has_local, stop_event=stop_event, max_wait_sec=1.8)
                if sync_info["anyTarget"]:
                    if mission == "person_only":
                        eff_persons = max(eff_persons, 1)
                    else:
                        eff_cars = max(eff_cars, 1)
                with status_lock:
                    AGENT_STATE["master_clock"] = datetime.fromtimestamp(sync_info["masterTs"]).strftime("%H:%M:%S")
                    AGENT_STATE["active_eyes"] = sync_info["activeEyes"]
            obs = speed_ctrl.observe(sim_ts, eff_cars, eff_persons, mission=mission, dt_sec=dt_sec)
        else:
            obs = {"speed": 1, "prevSpeed": 1, "changed": False, "rewindToTs": None, "action": "live", "reason": "📡 เฝ้าดูสด x1"}
        with status_lock:
            AGENT_STATE["current_speed"] = obs["speed"]
            AGENT_STATE["speed_mode"] = speed_ctrl.mode
            AGENT_STATE["ai_reason"] = cpu_info["reason"] if cpu_info["changed"] else obs["reason"]

        # Track every person's first_seen_box, first_seen_ts & frame count for strict Spawn-at-Door proof
        for ptid, pbox in person_tracks:
            if ptid not in active_persons:
                active_persons[ptid] = {"t0": sim_ts, "first_box": list(pbox), "last_box": list(pbox), "seen": 1, "last_ts": sim_ts, "saved": False}
            else:
                pst = active_persons[ptid]
                pst["last_box"] = list(pbox)
                pst["seen"] = int(pst.get("seen", 1)) + 1
                pst["last_ts"] = sim_ts

        plates_by_tid = {tid: bool(st.get("plate")) for tid, st in active_cars.items()}
        car_labels_by_tid = {tid: (f"REID {st.get('match_score')}%" if st.get("match_score") else ("OK" if st.get("plate") else "")) for tid, st in active_cars.items()}
        ai_dec_payload = None
        if cpu_info["changed"] and mode == "playback":
            ai_dec_payload = {
                "time": datetime.fromtimestamp(sim_ts).strftime("%H:%M:%S"),
                "cam": cam_label,
                "camId": cam["id"],
                "prevSpeed": cpu_info["prevCap"],
                "speed": cpu_info["maxSpeed"],
                "cars": len(car_tracks),
                "persons": len(person_tracks),
                "action": "cpu_throttle",
                "reason": cpu_info["reason"],
            }
        elif obs["changed"]:
            ai_dec_payload = {
                "time": datetime.fromtimestamp(sim_ts).strftime("%H:%M:%S"),
                "cam": cam_label,
                "camId": cam["id"],
                "prevSpeed": obs["prevSpeed"],
                "speed": obs["speed"],
                "cars": len(car_tracks),
                "persons": len(person_tracks),
                "action": obs["action"],
                "reason": obs["reason"],
            }
        chase_preview_force = bool(hunt_task is not None and len(cars) > 0)
        chase_preview_msg = f"🎯 กำลังตามรถที่ {cam_label} (พบ {len(cars)} คัน)" if chase_preview_force else ""
        maybe_push_preview(
            cfg, frame, cam_label, mode, date_str, start_t, end_t, sim_ts, cars, persons,
            plates_by_tid=plates_by_tid, force=bool(obs["changed"] or chase_preview_force),
            message=chase_preview_msg,
            car_labels_by_tid=car_labels_by_tid, cam_id=cam["id"],
            current_speed=obs["speed"], speed_mode=speed_ctrl.mode,
            ai_reason=obs["reason"], ai_decision=ai_dec_payload,
        )
        # Forward-only playback: auto-rewind and multi-car rewind disabled so timeline flows smoothly.
        burst_first_ts = None

        t_plate_norm = _norm_plate(target_plate)
        t_color = str(target_color or "").strip()
        fh, fw = frame.shape[:2]

        if mission == "person_only":
            for ptid, pbox in person_tracks:
                pst = active_persons[ptid]
                if not pst["saved"] and (sim_ts - pst["t0"]) >= 0.5:
                    px1, py1, px2, py2 = [int(v) for v in pbox]
                    uy1 = max(0, py1 + int((py2 - py1) * 0.15))
                    uy2 = min(fh, py1 + int((py2 - py1) * 0.55))
                    ux1 = max(0, px1 + int((px2 - px1) * 0.20))
                    ux2 = min(fw, px1 + int((px2 - px1) * 0.80))
                    shirt_color = detect_color_thai(frame[uy1:uy2, ux1:ux2])
                    pst["saved"] = True
                    if t_color and shirt_color != t_color:
                        continue
                    p_crop = frame[max(0, py1):min(fh, py2), max(0, px1):min(fw, px2)]
                    p_emb = MESH.embedder.embed(p_crop) if MESH else []
                    p_outfit = extract_outfit_thai(frame, pbox, detect_color_thai)
                    if DEDUP_MEM is not None:
                        is_dup, dup_rsn = DEDUP_MEM.is_duplicate("person_only", date_str, cam["id"], sim_ts, person_outfit=p_outfit, person_emb=p_emb)
                        if is_dup:
                            with status_lock:
                                AGENT_STATE["dedup_skipped"] += 1
                            print(f"[DEDUP] ข้ามถ่ายซ้ำบุคคล {cam['id']}: {dup_rsn}", flush=True)
                            continue
                    dt_obj = datetime.fromtimestamp(sim_ts)
                    ts_tag = dt_obj.strftime("%Y%m%d_%H%M%S")
                    if PERSON_MESH is not None and PERSON_EMBEDDER is not None:
                        p_rvec, _ = PERSON_EMBEDDER.embed(p_crop)
                        if p_rvec:
                            PERSON_MESH.observe_person(cam["id"], sim_ts, p_rvec, outfit=p_outfit)
                    if not save_images:
                        color_txt = f" · เสื้อสี{shirt_color}" if shirt_color else ""
                        if INTEL_DB is not None:
                            INTEL_DB.add_report("person_live", cam["id"], f"🚶 พบบุคคล{color_txt} ที่ {cam['id']} (รายงานข้อความ · ไม่บันทึกภาพ)")
                        if DEDUP_MEM is not None:
                            DEDUP_MEM.mark_captured("person_only", date_str, cam["id"], sim_ts, event_id=f"txt_{cam['id']}_{ts_tag}_p{ptid}", person_outfit=p_outfit, person_emb=p_emb)
                        send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, f"รายงานข้อความ: พบบุคคล{color_txt} ที่ {cam_label}")
                        continue
                    p_path = os.path.join(out_dir, f"{ts_tag}_{cam['id']}_p{ptid}.jpg")
                    cv2.imwrite(p_path, frame)
                    p_b64 = encode_jpg_b64(frame)
                    color_txt = f" · เสื้อสี{shirt_color}" if shirt_color else ""
                    if not save_images:
                        if INTEL_DB is not None:
                            INTEL_DB.add_report("plate_live", cam["id"], f"🚗 พบรถ {st['plate'] or 'ไม่ชัด'} ({st['v_type']} {st['v_color']}) ที่ {cam['id']} (รายงานข้อความ)")
                        if DEDUP_MEM is not None:
                            DEDUP_MEM.mark_captured("plate_only", date_str, cam["id"], sim_ts, event_id=f"txt_{cam['id']}_{ts_tag}_{tid}", plate=st["plate"], vehicle_key=st.get("vehicle_key", ""))
                        send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, f"รายงานข้อความ: พบรถ {st['plate'] or 'ไม่ชัด'} ที่ {cam_label}")
                        continue
                    ev = {
                        "id": f"{cam['id']}_{ts_tag}_p{ptid}",
                        "date": date_str,
                        "capturedAt": int(sim_ts * 1000),
                        "plate": f"บุคคล (เสื้อสี{shirt_color})" if shirt_color else "ตรวจพบบุคคล",
                        "plateConf": 0,
                        "entryCam": cam["id"],
                        "parkCam": cam["id"],
                        "zone": cam["zone"],
                        "driverOutfit": p_outfit,
                        "status": "alert" if t_color else "pending",
                        "note": f"{'🎯 ตรงเป้าหมายสีเสื้อ · ' if t_color else ''}ตรวจจับบุคคล ({'ย้อนหลัง' if mode == 'playback' else 'สด'}){color_txt} · {cam['id']} (D{cam['ch']})",
                        "carImg": "",
                        "personImg": p_b64,
                        "source": "rtsp-" + mode,
                    }
                    save_csv(out_dir, [dt_obj.strftime("%H:%M:%S"), date_str, ev["plate"], 0, cam["id"], cam["id"], cam["zone"], "", p_path])
                    pushed = push_to_web(cfg, ev)
                    if DEDUP_MEM is not None:
                        DEDUP_MEM.mark_captured("person_only", date_str, cam["id"], sim_ts, event_id=ev["id"], person_outfit=p_outfit, person_emb=p_emb)
                    with status_lock:
                        AGENT_STATE["events_found"] += 1
                    send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, f"ตรวจพบบุคคล{color_txt} ที่ {cam_label}")
                    print(f"[{dt_obj.strftime('%H:%M:%S')}] ✓ {cam['id']} ตรวจพบบุคคล #{ptid}{color_txt} {'(ขึ้นเว็บแล้ว)' if pushed else '(เซฟในเครื่องแล้ว)'}", flush=True)
            continue

        for tid, box, cls_id in car_tracks:
            cx_now = (box[0] + box[2]) * 0.5
            cy_now = (box[1] + box[3]) * 0.5
            st = active_cars.setdefault(tid, {
                "t0": sim_ts, "saved_car": False, "saved_person": False,
                "last_cx": cx_now, "last_cy": cy_now, "stopped_since": sim_ts,
            })
            move_px = ((cx_now - st["last_cx"]) ** 2 + (cy_now - st["last_cy"]) ** 2) ** 0.5
            st["last_cx"], st["last_cy"] = cx_now, cy_now
            car_diag = ((box[2] - box[0]) ** 2 + (box[3] - box[1]) ** 2) ** 0.5
            if move_px > max(10.0, car_diag * 0.06):
                st["stopped_since"] = sim_ts
            stopped_sec = max(0.0, sim_ts - st["stopped_since"])
            elapsed = sim_ts - st["t0"]

            # 1) Plate capture + Cooperative Mesh Re-ID registration (with multi-frame OCR retry if plate still blank)
            need_sec = 0.0 if (mission == "plate_only" or is_entrance_or_plate) else 1.2
            can_retry_ocr = (
                bool(st.get("saved_car"))
                and (not st.get("ocr_in_flight"))
                and (not is_pinned_entrance)
                and cam["role"] in ("plate", "hybrid")
                and (mission in ("plate_only", "plate_person"))
                and (not _norm_plate(st.get("plate", "")))
                and int(st.get("ocr_retries", 0)) < 2
                and (sim_ts - float(st.get("last_ocr_ts", 0.0))) >= 0.8
            )
            if (not st["saved_car"] and elapsed >= need_sec) or can_retry_ocr:
                if can_retry_ocr:
                    st["ocr_retries"] = int(st.get("ocr_retries", 0)) + 1
                should_ocr = (mission == "plate_only") or (cam["role"] in ("plate", "hybrid"))
                bx1, by1, bx2, by2 = [int(v) for v in box]
                car_crop = frame[max(0, by1):min(fh, by2), max(0, bx1):min(fw, bx2)]
                sharpness = compute_crop_sharpness(car_crop) if should_ocr else 100.0
                if should_ocr and (not is_entrance_or_plate) and sharpness < 28.0 and elapsed < 2.0 and mission != "plate_only":
                    continue
                # Non-blocking async OCR + Rule 2 Shot #1 emit for non-entrance plate/hybrid cameras
                async_ocr = bool(should_ocr and (not is_pinned_entrance) and (mission in ("plate_only", "plate_person")) and cam["role"] in ("plate", "hybrid"))
                if async_ocr:
                    st["last_ocr_ts"] = sim_ts
                    st["ocr_in_flight"] = True
                    frame_snap = frame.copy()
                    box_snap = list(box)
                    sim_ts_snap = float(sim_ts)
                    cls_id_snap = int(cls_id)
                    tid_snap = int(tid)
                    sharp_snap = float(sharpness)
                    st_ref = st
                    want_img_snap = bool(save_images)
                    def _run_ocr_and_emit(
                        _frame=frame_snap, _box=box_snap, _ts=sim_ts_snap, _cls=cls_id_snap,
                        _tid=tid_snap, _sharp=sharp_snap, _st=st_ref, _want_img=want_img_snap,
                    ):
                        _plate, _conf, _brand = read_plate(reader, _frame, _box)
                        if _plate:
                            plate_voter.add(_tid, _plate, _conf, _sharp)
                            _vp, _vc = plate_voter.best(_tid)
                            if _vp:
                                _plate, _conf = _vp, _vc
                        _h, _w = _frame.shape[:2]
                        _bx1, _by1, _bx2, _by2 = [int(v) for v in _box]
                        _crop = _frame[max(0, _by1):min(_h, _by2), max(0, _bx1):min(_w, _bx2)]
                        _cy1 = max(0, _by1 + int((_by2 - _by1) * 0.25))
                        _cy2 = min(_h, _by1 + int((_by2 - _by1) * 0.75))
                        _cx1 = max(0, _bx1 + int((_bx2 - _bx1) * 0.20))
                        _cx2 = min(_w, _bx1 + int((_bx2 - _bx1) * 0.80))
                        _vtype = format_vehicle_label(_cls, _box, brand_model=_brand)
                        _vcolor = detect_color_thai(_frame[_cy1:_cy2, _cx1:_cx2])
                        _dt = datetime.fromtimestamp(_ts)
                        _ttag = _dt.strftime("%Y%m%d_%H%M%S")
                        _cpath, _cb64 = "", ""
                        if _want_img and _norm_plate(_plate):
                            _cpath = os.path.join(out_dir, f"{_ttag}_{cam['id']}_id{_tid}_car.jpg")
                            cv2.imwrite(_cpath, _frame)
                            _cb64 = encode_jpg_b64(_frame)
                        _j = MESH.report_vehicle(
                            cam["id"], cam["zone"], cam["role"], _ts,
                            _plate, _conf, _vtype, _vcolor, _crop,
                            car_b64=_cb64, car_path=_cpath,
                        ) if MESH else None
                        _rvtype = format_vehicle_label(_cls, _box, brand_model=_brand, remembered_type=(_j.get("v_type", "") if _j else ""))
                        _res_plate = _j["plate"] if _j and _j.get("plate") else _plate
                        _res_conf = _j["conf"] if _j and _j.get("conf") else _conf
                        _res_entry = _j["entry_cam"] if _j and _j.get("entry_cam") else cam["id"]
                        _res_route = list(_j["route"]) if _j else [cam["id"]]
                        _res_ms = int(_j.get("match_score") or 0) if _j else 0
                        _res_mr = _j.get("match_reason", "") if _j else ""
                        _res_vc = int(_j.get("visit_count") or 1) if _j else 1
                        _res_vk = _j["vehicle_key"] if _j else ""
                        _st["ocr_in_flight"] = False
                        _st.update({
                            "saved_car": True, "ts": _ts, "ts_tag": _ttag,
                            "plate": _res_plate, "conf": _res_conf, "entry_cam": _res_entry,
                            "car_path": (_j["car_path"] if _j and _j.get("car_path") else _cpath),
                            "car_b64": (_j["car_b64"] if _j and _j.get("car_b64") else _cb64),
                            "v_type": _rvtype, "v_color": (_j["v_color"] if _j and _j.get("v_color") else _vcolor),
                            "vehicle_key": _res_vk, "route": _res_route,
                            "match_score": _res_ms, "match_reason": _res_mr, "visit_count": _res_vc,
                        })
                        if _plate:
                            if ROLE_LEARNER is not None:
                                ROLE_LEARNER.record(cam["id"], cars=1, plate_hits=1)
                            with plate_pool_lock:
                                recent_plates.append({"ts": _ts, "plate": _plate, "conf": _conf, "cam": cam["id"], "car_b64": _cb64, "car_path": _cpath, "v_type": _rvtype, "v_color": _vcolor})
                                if len(recent_plates) > 3000:
                                    recent_plates.pop(0)
                            print(f"[{_dt.strftime('%H:%M:%S')}] {cam['id']} ป้าย='{_plate}' ({_conf}%) {_rvtype} สี{_vcolor} · เส้นทาง={'->'.join(_res_route)}", flush=True)
                        if hunt_queue is not None and hunt_task is None:
                            hunt_queue.add_sighting(_res_plate, cam["id"], _ts, vehicle_key=_res_vk, v_type=_rvtype, v_color=_st["v_color"])
                            with status_lock:
                                AGENT_STATE["hunt_queue"] = hunt_queue.get_summary()
                        if audit_tracker is not None and hunt_task is None and not _norm_plate(_res_plate):
                            audit_tracker.record_unreadable_plate(cam["id"], _ts, _res_vk)
                        _plate_ok = bool(_norm_plate(_res_plate))
                        if mission != "plate_only" and not _plate_ok:
                            return
                        _matched = bool(t_plate_norm and _res_plate and t_plate_norm in _norm_plate(_res_plate))
                        if mission == "plate_only" and t_plate_norm and not _matched:
                            return
                        _scope = "plate_only" if mission == "plate_only" else "plate_confirmed"
                        if DEDUP_MEM is not None:
                            _dup, _rsn = DEDUP_MEM.is_duplicate(_scope, date_str, cam["id"], _ts, plate=_res_plate, vehicle_key=_res_vk)
                            if _dup:
                                with status_lock:
                                    AGENT_STATE["dedup_skipped"] += 1
                                return
                        if not _want_img:
                            if INTEL_DB is not None:
                                INTEL_DB.add_report("plate_live", cam["id"], f"🚗 พบรถ {_res_plate or 'ไม่ชัด'} ({_rvtype} {_st['v_color']}) ที่ {cam['id']} (รายงานข้อความ)")
                            if DEDUP_MEM is not None:
                                DEDUP_MEM.mark_captured(_scope, date_str, cam["id"], _ts, event_id=f"txt_{cam['id']}_{_ttag}_{_tid}", plate=_res_plate, vehicle_key=_res_vk)
                            return
                        _note = "📸 คอนเฟิร์มป้ายทะเบียนแล้ว" if mission != "plate_only" else f"จับป้ายทะเบียน ({'ย้อนหลัง' if mode == 'playback' else 'สด'})"
                        _ev = {
                            "id": f"{cam['id']}_{_ttag}_{_tid}", "date": date_str, "capturedAt": int(_ts * 1000),
                            "plate": _res_plate or "รอตรวจสอบป้าย", "plateConf": _res_conf,
                            "vehicleType": _rvtype, "vehicleColor": _st["v_color"],
                            "entryCam": _res_entry, "parkCam": cam["id"], "zone": cam["zone"],
                            "routePath": _res_route, "matchScore": _res_ms, "matchReason": _res_mr, "visitCount": _res_vc,
                            "status": "alert" if _matched else "pending",
                            "note": f"{'🎯 ตรงทะเบียนเป้าหมาย · ' if _matched else ''}{_note} · {cam['id']} (D{cam['ch']})",
                            "carImg": _st["car_b64"], "personImg": "", "source": "rtsp-" + mode,
                        }
                        save_csv(out_dir, [_dt.strftime("%H:%M:%S"), date_str, _ev["plate"], _res_conf, _res_entry, cam["id"], cam["zone"], _st["car_path"], ""])
                        _pushed = push_to_web(cfg, _ev)
                        if DEDUP_MEM is not None:
                            DEDUP_MEM.mark_captured(_scope, date_str, cam["id"], _ts, event_id=_ev["id"], plate=_res_plate, vehicle_key=_res_vk)
                        with status_lock:
                            AGENT_STATE["events_found"] += 1
                        send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, f"{_note} · {_ev['plate']} ({cam_label})")
                        print(f"[{_dt.strftime('%H:%M:%S')}] ✓ {cam['id']} {_note}='{_ev['plate']}' {'(ขึ้นเว็บแล้ว)' if _pushed else '(เซฟในเครื่องแล้ว)'}", flush=True)
                    st["saved_car"] = True
                    pending_ocr_futs.append(_ASYNC_OCR_EX.submit(_run_ocr_and_emit))
                    continue

                plate, conf, brand_model = read_plate(reader, frame, box) if should_ocr else ("", 0, "")
                if should_ocr and plate:
                    plate_voter.add(tid, plate, conf, sharpness)
                    v_plate, v_conf = plate_voter.best(tid)
                    if v_plate:
                        plate, conf = v_plate, v_conf
                cy1 = max(0, by1 + int((by2 - by1) * 0.25))
                cy2 = min(fh, by1 + int((by2 - by1) * 0.75))
                cx1 = max(0, bx1 + int((bx2 - bx1) * 0.20))
                cx2 = min(fw, bx1 + int((bx2 - bx1) * 0.80))
                v_type = format_vehicle_label(cls_id, box, brand_model=brand_model)
                v_color = detect_color_thai(frame[cy1:cy2, cx1:cx2])
                dt_obj = datetime.fromtimestamp(sim_ts)
                ts_tag = dt_obj.strftime("%Y%m%d_%H%M%S")
                car_path = ""
                car_b64 = ""
                want_car_img = bool(save_images) and bool(_norm_plate(plate))
                if want_car_img:
                    car_path = os.path.join(out_dir, f"{ts_tag}_{cam['id']}_id{tid}_car.jpg")
                    cv2.imwrite(car_path, frame)
                    car_b64 = encode_jpg_b64(frame)

                journey = MESH.report_vehicle(
                    cam["id"], cam["zone"], cam["role"], sim_ts,
                    plate, conf, v_type, v_color, car_crop,
                    car_b64=car_b64, car_path=car_path,
                ) if MESH else None

                resolved_vtype = format_vehicle_label(
                    cls_id, box, brand_model=brand_model,
                    remembered_type=(journey.get("v_type", "") if journey else ""),
                )
                st.update({
                    "saved_car": True,
                    "ts": sim_ts,
                    "ts_tag": ts_tag,
                    "plate": (journey["plate"] if journey and journey.get("plate") else plate),
                    "conf": (journey["conf"] if journey and journey.get("conf") else conf),
                    "entry_cam": (journey["entry_cam"] if journey and journey.get("entry_cam") else cam["id"]),
                    "car_path": (journey["car_path"] if journey and journey.get("car_path") else car_path),
                    "car_b64": (journey["car_b64"] if journey and journey.get("car_b64") else car_b64),
                    "v_type": resolved_vtype,
                    "v_color": (journey["v_color"] if journey and journey.get("v_color") else v_color),
                    "vehicle_key": (journey["vehicle_key"] if journey else ""),
                    "route": (list(journey["route"]) if journey else [cam["id"]]),
                    "match_score": (int(journey.get("match_score") or 0) if journey else 0),
                    "match_reason": (journey.get("match_reason", "") if journey else ""),
                    "visit_count": (int(journey.get("visit_count") or 1) if journey else 1),
                })

                if should_ocr and plate:
                    if ROLE_LEARNER is not None:
                        ROLE_LEARNER.record(cam["id"], cars=1, plate_hits=1)
                    with plate_pool_lock:
                        recent_plates.append({"ts": sim_ts, "plate": plate, "conf": conf, "cam": cam["id"], "car_b64": car_b64, "car_path": car_path, "v_type": v_type, "v_color": v_color})
                        if len(recent_plates) > 3000:
                            recent_plates.pop(0)
                    print(f"[{dt_obj.strftime('%H:%M:%S')}] {cam['id']} ป้าย='{plate}' ({conf}%) {v_type} สี{v_color} · เส้นทาง={'->'.join(st['route'])}")

                # Rule 1: Pinned entrances (FD-OD-5-8 + FD-OD-5-7) in plate_person mode are Trigger-Only (no evidence JPG/card)
                if is_pinned_entrance and mission == "plate_person":
                    if entrance_confirmer is not None and hunt_task is None:
                        confirmed = entrance_confirmer.record(
                            cam["id"], sim_ts,
                            vehicle_key=st.get("vehicle_key", ""),
                            plate=st.get("plate") or plate,
                            v_type=st.get("v_type", v_type),
                            v_color=st.get("v_color", v_color),
                        )
                        if confirmed is None:
                            print(f"[{dt_obj.strftime('%H:%M:%S')}] [ENTRANCE-WAIT] พบรถที่ {cam['id']} รอคอนเฟิร์มจากกล้องทางเข้าคู่อีกตัว...", flush=True)
                            continue
                        if hunt_queue is not None:
                            hunt_queue.add_sighting(
                                confirmed["plate"], confirmed["entryCam"], confirmed["entryTs"],
                                vehicle_key=confirmed["vehicleKey"], v_type=confirmed["vType"], v_color=confirmed["vColor"],
                            )
                            with status_lock:
                                AGENT_STATE["hunt_queue"] = hunt_queue.get_summary()
                        with status_lock:
                            AGENT_STATE["entrance_triggers"] += 1
                        trig_msg = "✅ คอนเฟิร์มรถเข้า รพ. (ผ่านทั้ง FD-OD-5-8 + FD-OD-5-7) → ปล่อยกล้องอื่นไล่ตามทันที!"
                        send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, trig_msg)
                        print(f"[{dt_obj.strftime('%H:%M:%S')}] [CONFIRMED-ENTRY] {trig_msg} ({confirmed['vType']} สี{confirmed['vColor']})", flush=True)
                        if on_confirmed_entry is not None:
                            on_confirmed_entry(confirmed)
                        continue
                    if hunt_queue is not None and hunt_task is None:
                        hunt_queue.add_sighting(
                            st.get("plate") or plate, cam["id"], sim_ts,
                            vehicle_key=st.get("vehicle_key", ""), v_type=st.get("v_type", v_type), v_color=st.get("v_color", v_color),
                        )
                        with status_lock:
                            AGENT_STATE["hunt_queue"] = hunt_queue.get_summary()
                    with status_lock:
                        AGENT_STATE["entrance_triggers"] += 1
                    trig_msg = f"🚗 พบรถเข้าทางเข้า {cam_label} → ส่งต่อ 10 ตาไล่จับป้ายและจุดจอด"
                    send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, trig_msg)
                    print(f"[{dt_obj.strftime('%H:%M:%S')}] [TRIGGER] {trig_msg} ({st['v_type']} สี{st['v_color']})", flush=True)
                    if on_confirmed_entry is not None:
                        on_confirmed_entry({
                            "plate": st.get("plate") or plate,
                            "entryCam": cam["id"],
                            "entryTs": sim_ts,
                            "vehicleKey": st.get("vehicle_key", ""),
                            "vType": st.get("v_type", v_type),
                            "vColor": st.get("v_color", v_color),
                            "cams": [cam["id"]],
                        })
                    if not _norm_plate(st.get("plate") or plate):
                        continue

                if hunt_queue is not None and hunt_task is None and cam["role"] in ("plate", "hybrid"):
                    hunt_queue.add_sighting(
                        st.get("plate") or plate, cam["id"], sim_ts,
                        vehicle_key=st.get("vehicle_key", ""), v_type=st.get("v_type", v_type), v_color=st.get("v_color", v_color),
                    )
                    with status_lock:
                        AGENT_STATE["hunt_queue"] = hunt_queue.get_summary()
                if audit_tracker is not None and hunt_task is None and cam["role"] in ("plate", "hybrid"):
                    if not _norm_plate(st.get("plate") or plate):
                        audit_tracker.record_unreadable_plate(cam["id"], sim_ts, st.get("vehicle_key", ""))

                # Rule 2: Plate/Hybrid cameras capture Shot #1 only when Thai plate is confirmed (or in plate_only mode)
                if mission == "plate_only" or (mission == "plate_person" and cam["role"] in ("plate", "hybrid")):
                    plate_confirmed = bool(_norm_plate(st["plate"]))
                    if mission != "plate_only" and not plate_confirmed:
                        if cam["role"] == "plate":
                            continue
                    else:
                        matched_target = bool(t_plate_norm and st["plate"] and t_plate_norm in _norm_plate(st["plate"]))
                        if mission == "plate_only" and t_plate_norm and not matched_target:
                            continue
                        dedup_scope = "plate_only" if mission == "plate_only" else "plate_confirmed"
                        skip_plate_emit = False
                        if DEDUP_MEM is not None:
                            is_dup, dup_rsn = DEDUP_MEM.is_duplicate(dedup_scope, date_str, cam["id"], sim_ts, plate=st["plate"], vehicle_key=st.get("vehicle_key", ""))
                            if is_dup:
                                with status_lock:
                                    AGENT_STATE["dedup_skipped"] += 1
                                print(f"[DEDUP] ข้ามถ่ายป้ายซ้ำ {cam['id']}: {dup_rsn}", flush=True)
                                skip_plate_emit = True
                        if not skip_plate_emit:
                            if not save_images:
                                if INTEL_DB is not None:
                                    INTEL_DB.add_report("plate_live", cam["id"], f"🚗 พบรถ {st['plate'] or 'ไม่ชัด'} ({st['v_type']} {st['v_color']}) ที่ {cam['id']} (รายงานข้อความ)")
                                if DEDUP_MEM is not None:
                                    DEDUP_MEM.mark_captured(dedup_scope, date_str, cam["id"], sim_ts, event_id=f"txt_{cam['id']}_{ts_tag}_{tid}", plate=st["plate"], vehicle_key=st.get("vehicle_key", ""))
                                send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, f"รายงานข้อความ: พบรถ {st['plate'] or 'ไม่ชัด'} ที่ {cam_label}")
                            else:
                                base_note = "📸 คอนเฟิร์มป้ายทะเบียนแล้ว" if mission != "plate_only" else f"จับป้ายทะเบียน ({'ย้อนหลัง' if mode == 'playback' else 'สด'})"
                                ev = {
                                    "id": f"{cam['id']}_{ts_tag}_{tid}",
                                    "date": date_str,
                                    "capturedAt": int(sim_ts * 1000),
                                    "plate": st["plate"] or "รอตรวจสอบป้าย",
                                    "plateConf": st["conf"],
                                    "vehicleType": st["v_type"],
                                    "vehicleColor": st["v_color"],
                                    "entryCam": st["entry_cam"],
                                    "parkCam": cam["id"],
                                    "zone": cam["zone"],
                                    "routePath": st["route"],
                                    "matchScore": st["match_score"],
                                    "matchReason": st["match_reason"],
                                    "visitCount": st["visit_count"],
                                    "status": "alert" if matched_target else "pending",
                                    "note": f"{'🎯 ตรงทะเบียนเป้าหมาย · ' if matched_target else ''}{base_note} · {cam['id']} (D{cam['ch']})",
                                    "carImg": st["car_b64"],
                                    "personImg": "",
                                    "source": "rtsp-" + mode,
                                }
                                save_csv(out_dir, [dt_obj.strftime("%H:%M:%S"), date_str, ev["plate"], st["conf"], st["entry_cam"], cam["id"], cam["zone"], st["car_path"], ""])
                                pushed = push_to_web(cfg, ev)
                                if DEDUP_MEM is not None:
                                    DEDUP_MEM.mark_captured(dedup_scope, date_str, cam["id"], sim_ts, event_id=ev["id"], plate=st["plate"], vehicle_key=st.get("vehicle_key", ""))
                                with status_lock:
                                    AGENT_STATE["events_found"] += 1
                                send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, f"{base_note} · {ev['plate']} ({cam_label})")
                                print(f"[{dt_obj.strftime('%H:%M:%S')}] ✓ {cam['id']} {base_note}='{ev['plate']}' {'(ขึ้นเว็บแล้ว)' if pushed else '(เซฟในเครื่องแล้ว)'}", flush=True)
                        if mission == "plate_only" or cam["role"] != "hybrid":
                            continue

            # 2) Strict Spawn-at-Door Person Exit + Driver Re-ID Verification (park & hybrid cams)
            if mission == "plate_person" and cam["role"] in ("park", "hybrid") and st["saved_car"] and not st["saved_person"] and 1.0 <= stopped_sec <= 45.0:
                exiting_pbox = None
                exit_proof = ""
                for ptid, pbox in person_tracks:
                    pst = active_persons.get(ptid)
                    if not pst:
                        continue
                    ok_spawn, proof_code = check_spawn_at_door(
                        box, st["t0"], stopped_sec, pbox, pst["first_box"], pst["t0"],
                        car_stopped_since=st["stopped_since"],
                        frame_wh=(fw, fh),
                        person_seen=pst.get("seen", 1),
                    )
                    if ok_spawn:
                        exiting_pbox = pbox
                        exit_proof = proof_code
                        break
                if exiting_pbox is not None:
                    dt_obj = datetime.fromtimestamp(sim_ts)
                    p_path = ""
                    p_b64 = ""
                    if save_images:
                        p_path = os.path.join(out_dir, f"{st['ts_tag']}_{cam['id']}_id{tid}_person.jpg")
                        cv2.imwrite(p_path, frame)
                        p_b64 = encode_jpg_b64(frame)
                    st["saved_person"] = True

                    px1, py1, px2, py2 = [int(v) for v in exiting_pbox]
                    p_crop = frame[max(0, py1):min(fh, py2), max(0, px1):min(fw, px2)]
                    driver_outfit = extract_outfit_thai(frame, exiting_pbox, detect_color_thai)
                    driver_emb = MESH.embedder.embed(p_crop) if MESH else []

                    plate = st.get("plate", "")
                    conf = st.get("conf", 0)
                    entry_cam = st.get("entry_cam", cam["id"])
                    car_b64 = st.get("car_b64", "")
                    car_path = st.get("car_path", "")
                    v_type = st.get("v_type", "")
                    v_color = st.get("v_color", "")
                    route_path = list(st.get("route") or [cam["id"]])
                    match_score = int(st.get("match_score") or 0)
                    match_reason = st.get("match_reason", "")
                    visit_count = int(st.get("visit_count") or 1)
                    if not plate:
                        matched = match_recent_plate(st["ts"])
                        if matched:
                            plate, conf, entry_cam, car_b64, car_path = matched["plate"], matched["conf"], matched["cam"], matched["car_b64"], matched["car_path"]
                            v_type = v_type or matched.get("v_type", "")
                            v_color = v_color or matched.get("v_color", "")
                            if entry_cam and (not route_path or route_path[0] != entry_cam):
                                route_path = [entry_cam] + route_path
                            if match_score == 0:
                                match_score = 72
                                match_reason = "จับคู่ช่วงเวลาเข้าลานจอด"

                    driver_match = ""
                    if MESH and st.get("vehicle_key"):
                        _, driver_match, _ = MESH.memory_db.verify_driver_owner(st["vehicle_key"], driver_emb, driver_outfit)
                        MESH.mark_driver_exited(st["vehicle_key"], cam["id"])
                    if PERSON_MESH is not None and PERSON_EMBEDDER is not None:
                        p_rvec, _ = PERSON_EMBEDDER.embed(p_crop)
                        if p_rvec:
                            PERSON_MESH.observe_person(
                                cam["id"], sim_ts, p_rvec,
                                outfit=driver_outfit, plate=plate, vehicle_key=st.get("vehicle_key", ""),
                            )

                    matched_target = bool(t_plate_norm and plate and t_plate_norm in _norm_plate(plate))
                    if t_plate_norm and plate and not matched_target:
                        continue
                    if not save_images:
                        if INTEL_DB is not None:
                            INTEL_DB.add_report(
                                "vehicle_exit_live", cam["id"],
                                f"🚪 คนลงจากรถ {plate or 'ไม่ชัด'} ({driver_outfit or 'บุคคล'}) ที่ {cam['id']} · {driver_match or 'บันทึกความจำแล้ว'} (รายงานข้อความ)",
                                {"plate": plate, "outfit": driver_outfit, "route": route_path},
                            )
                        if DEDUP_MEM is not None:
                            DEDUP_MEM.mark_captured("vehicle_exit", date_str, cam["id"], sim_ts, event_id=f"txt_{cam['id']}_{st['ts_tag']}_{tid}", plate=plate, vehicle_key=st.get("vehicle_key", ""))
                        send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, f"รายงานข้อความ: คนลงจากรถ {plate or 'ไม่ชัด'} ที่ {cam_label}")
                        continue
                    if DEDUP_MEM is not None:
                        is_dup, dup_rsn = DEDUP_MEM.is_duplicate("vehicle_exit", date_str, cam["id"], sim_ts, plate=plate, vehicle_key=st.get("vehicle_key", ""))
                        if is_dup:
                            with status_lock:
                                AGENT_STATE["dedup_skipped"] += 1
                            print(f"[DEDUP] ข้ามถ่ายรถ+คนซ้ำ {cam['id']}: {dup_rsn}", flush=True)
                            continue
                    ev_id = f"{cam['id']}_{st['ts_tag']}_{tid}"
                    ev = {
                        "id": ev_id,
                        "date": date_str,
                        "capturedAt": int(sim_ts * 1000),
                        "plate": plate or "รอตรวจสอบป้าย",
                        "plateConf": conf,
                        "vehicleType": v_type,
                        "vehicleColor": v_color,
                        "entryCam": entry_cam,
                        "parkCam": cam["id"],
                        "zone": cam["zone"],
                        "routePath": route_path,
                        "matchScore": match_score,
                        "matchReason": match_reason,
                        "exitProof": exit_proof,
                        "visitCount": visit_count,
                        "driverMatch": driver_match,
                        "driverOutfit": driver_outfit,
                        "status": "alert" if matched_target else "pending",
                        "note": f"{'🎯 ตรงทะเบียนเป้าหมาย · ' if matched_target else ''}โหมด{'ย้อนหลัง' if mode == 'playback' else 'สด'} · {cam['id']} (D{cam['ch']})",
                        "carImg": car_b64,
                        "personImg": p_b64,
                        "source": "rtsp-" + mode,
                    }
                    save_csv(out_dir, [dt_obj.strftime("%H:%M:%S"), date_str, ev["plate"], conf, entry_cam, cam["id"], cam["zone"], car_path, p_path])
                    pushed = push_to_web(cfg, ev)
                    if DEDUP_MEM is not None:
                        DEDUP_MEM.mark_captured("vehicle_exit", date_str, cam["id"], sim_ts, event_id=ev_id, plate=plate, vehicle_key=st.get("vehicle_key", ""))
                    with status_lock:
                        AGENT_STATE["events_found"] += 1
                    maybe_push_preview(
                        cfg, frame, cam_label, mode, date_str, start_t, end_t, sim_ts,
                        cars, persons, plates_by_tid=plates_by_tid, force=True,
                        message=f"✓ ยืนยันคนลงจากรถ {ev['plate']} ที่ {cam_label}",
                        car_labels_by_tid=car_labels_by_tid, exit_links=[(box, exiting_pbox)],
                        cam_id=cam["id"], current_speed=obs["speed"], speed_mode=speed_ctrl.mode,
                    )
                    if ROLE_LEARNER is not None:
                        ROLE_LEARNER.record(cam["id"], parked_events=1, persons=1)
                    print(f"[{dt_obj.strftime('%H:%M:%S')}] ✓ {cam['id']} ยืนยันคนลงจากรถ ({exit_proof}) ทะเบียน='{ev['plate']}' {driver_match} {'(ขึ้นเว็บแล้ว)' if pushed else '(เซฟในเครื่องแล้ว)'}", flush=True)
                    if hunt_queue is not None and hunt_task is not None:
                        ev_pnorm = _norm_plate(ev["plate"])
                        targets = hunt_task.get("targets") or [hunt_task]
                        captured_map = hunt_task.setdefault("_captured_ids", set())
                        matched_any = False
                        for tgt in targets:
                            if tgt["id"] in captured_map:
                                continue
                            matches_hunt = (
                                (not tgt.get("plateNorm"))
                                or (ev_pnorm and (tgt["plateNorm"] in ev_pnorm or ev_pnorm in tgt["plateNorm"]))
                                or (tgt.get("vehicleKey") and st.get("vehicle_key") == tgt["vehicleKey"])
                            )
                            if matches_hunt:
                                captured_map.add(tgt["id"])
                                hunt_queue.mark_status(tgt["id"], "captured", cam["id"])
                                matched_any = True
                                with status_lock:
                                    AGENT_STATE["hunt_queue"] = hunt_queue.get_summary(tgt["id"])
                        if matched_any and len(captured_map) >= len(targets):
                            if stop_event is not None:
                                stop_event.set()
                            break

    cap.release()
    if local_clip_path:
        try:
            if os.path.exists(local_clip_path):
                os.remove(local_clip_path)
        except Exception:
            pass
    if frames_read == 0:
        with status_lock:
            AGENT_STATE["cams_failed"] += 1
            if not AGENT_STATE["last_error"]:
                AGENT_STATE["last_error"] = f"เปิดช่อง {cam_label} ได้แต่ไม่ได้รับภาพ (0 เฟรม)"
    for _ofut in pending_ocr_futs:
        try:
            _ofut.result()
        except Exception as _oe:
            print(f"[OCR-ERR] {cam_label}: {_oe}", flush=True)
    if mode == "playback" and frames_read == 0 and audit_tracker is not None and start_dt and end_dt:
        audit_tracker.record_failed_slice(cam["id"], start_dt.timestamp(), end_dt.timestamp(), "zero_frames")
    if sync_clock is not None and mode == "playback":
        sync_clock.unregister_eye(cam["id"])
    if count_done:
        with status_lock:
            AGENT_STATE["cam_progress"].pop(cam["id"], None)
            AGENT_STATE["done_cams"] += 1
        print(f"[DONE] {cam_label}", flush=True)
        send_heartbeat(cfg, "running", mode, date_str, start_t, end_t, cam_label, f"สแกน {cam_label} เสร็จแล้ว")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="SOC Parking AI Vision Agent (18 NVR6 cameras)")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--mode", choices=["playback", "live", "study", "test"], default="playback")
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"), help="YYYY-MM-DD (ค.ศ.)")
    ap.add_argument("--start", default="06:00", help="HH:MM")
    ap.add_argument("--end", default="08:00", help="HH:MM")
    ap.add_argument("--workers", type=int, default=10, help="จำนวนกล้องที่สแกนพร้อมกันในโหมดย้อนหลัง")
    ap.add_argument("--cameras", default="", help="รายการรหัสกล้องคั่นด้วยคอมมา เช่น FD-OD-2-7,FD-OD-1-1 (ว่าง = ครบ 18 กล้อง)")
    ap.add_argument("--cmd-id", default="", help="รหัสคำสั่งจากหน้าเว็บ (สำหรับยืนยันรับคำสั่ง)")
    ap.add_argument("--duration-min", type=int, default=0, help="ระยะเวลาดูสดเป็นนาที (0 = ต่อเนื่องจนกว่าจะหยุด)")
    ap.add_argument("--mission", choices=["plate_person", "plate_only", "person_only"], default="plate_person", help="ภารกิจ AI: จับทะเบียน+คนลงจากรถ / จับป้ายอย่างเดียว / จับบุคคล")
    ap.add_argument("--speed-mode", choices=["auto", "1", "2", "4", "8", "16"], default="auto", help="โหมดความเร็วกรอภาพย้อนหลัง (auto = AI ตัดสินใจเอง)")
    ap.add_argument("--target-plate", default="", help="ตามหาเลขทะเบียนเฉพาะ (ว่าง = จับทุกคัน)")
    ap.add_argument("--target-color", default="", help="ตามหาสีเสื้อเป้าหมายในโหมดจับบุคคล (ว่าง = ทุกสี)")
    ap.add_argument("--local-url", default="", help="Local Server API URL (default: http://127.0.0.1:<port>/api/cctv-ai)")
    ap.add_argument("--data-dir", default="data", help="โฟลเดอร์เก็บฐานข้อมูลและภาพหลักฐานในเครื่อง")
    args = ap.parse_args()

    data_dir = os.path.abspath(args.data_dir)
    os.makedirs(data_dir, exist_ok=True)
    active_cams = [c for c in load_camera_registry(data_dir) if c.get("enabled", True)]
    if not active_cams:
        active_cams = [dict(c) for c in DEFAULT_CAMERAS]
    register_dynamic_cameras(active_cams)

    wanted = [c.strip().upper() for c in str(args.cameras or "").split(",") if c.strip()]
    if wanted and wanted != ["ALL"]:
        selected_cams = [c for c in active_cams if c["id"] in wanted]
    else:
        selected_cams = list(active_cams)
    if not selected_cams:
        selected_cams = list(active_cams)

    start_dt = datetime.strptime(f"{args.date} {args.start}", "%Y-%m-%d %H:%M") if args.mode == "playback" else None
    end_dt = datetime.strptime(f"{args.date} {args.end}", "%Y-%m-%d %H:%M") if args.mode == "playback" else None
    if start_dt and end_dt and end_dt <= start_dt:
        end_dt = end_dt + timedelta(days=1)

    cfg = load_config(args.config)
    cfg["_local_url"] = args.local_url.strip() or f"http://127.0.0.1:{int(cfg.get('port') or 8088)}/api/cctv-ai"
    use_gpu = torch.cuda.is_available()
    AGENT_STATE["device"] = "NVIDIA GPU" if use_gpu else "CPU"
    AGENT_STATE["mode"] = args.mode
    AGENT_STATE["mission"] = args.mission
    AGENT_STATE["speed_mode"] = args.speed_mode
    RUNTIME_CONTROL["speedMode"] = args.speed_mode
    AGENT_STATE["started_at"] = int(time.time() * 1000)
    AGENT_STATE["total_cams"] = 1 if args.mode == "test" else len(selected_cams)
    AGENT_STATE["last_cmd_id"] = str(args.cmd_id or "").strip()
    AGENT_STATE["cameras"] = [c["id"] for c in selected_cams]
    if args.mode == "playback" and start_dt and end_dt:
        AGENT_STATE["duration_min"] = max(1, int(round((end_dt - start_dt).total_seconds() / 60.0)))
    elif args.mode == "live":
        AGENT_STATE["duration_min"] = max(0, int(args.duration_min or 0))
    else:
        AGENT_STATE["duration_min"] = 0
    print(f"=== SOC Parking AI Vision ({args.mode.upper()}) | Device: {AGENT_STATE['device']} | Cams: {len(selected_cams)} | Duration: {AGENT_STATE['duration_min']}m ===", flush=True)
    send_heartbeat(cfg, "running", args.mode, args.date, args.start, args.end, "", f"กำลังเตรียมระบบ AI ({len(selected_cams)} กล้อง)...")

    out_dir = os.path.join(data_dir, "captures", args.date)
    os.makedirs(out_dir, exist_ok=True)

    # Pre-flight NVR6 RTSP check: fail fast with exact Thai diagnostic instead of faking "done" in 10s
    probe_cam = selected_cams[0]
    pf_start_s = ""
    pf_end_s = ""
    if args.mode == "playback" and start_dt and end_dt:
        tz_s = int(cfg.get("playback_tz_shift_hours", 0))
        pf_start_s = (start_dt + timedelta(hours=tz_s)).strftime("%Y%m%dT%H%M%SZ")
        pf_end_s = (end_dt + timedelta(hours=tz_s)).strftime("%Y%m%dT%H%M%SZ")
    pf = preflight_nvr_rtsp(
        cfg.get("nvr_ip"), cfg.get("rtsp_port", 554), cfg.get("nvr_user", "admin"), cfg.get("nvr_pass", ""),
        cam_ch=probe_cam["ch"], mode=("playback" if args.mode == "playback" else "live"),
        start_str=pf_start_s, end_str=pf_end_s, timeout=4.0,
    )
    if not pf["ok"] and args.mode == "playback" and pf.get("code") == "NO_RECORDING_404" and int(cfg.get("playback_tz_shift_hours", 0)) == 0:
        utc_s = (start_dt + timedelta(hours=-7)).strftime("%Y%m%dT%H%M%SZ")
        utc_e = (end_dt + timedelta(hours=-7)).strftime("%Y%m%dT%H%M%SZ")
        pf_utc = preflight_nvr_rtsp(
            cfg.get("nvr_ip"), cfg.get("rtsp_port", 554), cfg.get("nvr_user", "admin"), cfg.get("nvr_pass", ""),
            cam_ch=probe_cam["ch"], mode="playback", start_str=utc_s, end_str=utc_e, timeout=4.0,
        )
        if pf_utc["ok"]:
            cfg["playback_tz_shift_hours"] = -7
            pf = pf_utc
            print("[AUTO-TZ] NVR6 ใช้เวลา UTC → ปรับชดเชย -7 ชม. อัตโนมัติ", flush=True)
    preflight_hint = ""
    if not pf["ok"]:
        if pf.get("code") in ("NO_PASS", "NO_IP", "TCP_UNREACHABLE"):
            err_msg = f"❌ {pf['message']}"
            print(f"[ERR] {err_msg}", flush=True)
            send_heartbeat(cfg, "error", args.mode, args.date, args.start, args.end, f"{probe_cam['id']} (D{probe_cam['ch']})", err_msg)
            return
        preflight_hint = str(pf.get("message") or "")
        print(f"[WARN] Pre-flight: {preflight_hint} — กำลังให้ FFmpeg ลองเปิดสตรีมจริง...", flush=True)

    if args.mode == "test":
        cam = selected_cams[0] if (wanted and wanted != ["ALL"]) else next((c for c in active_cams if c["ch"] == 16), active_cams[0])
        cam_label = f"{cam['id']} (D{cam['ch']})"
        url = build_rtsp_url(cfg, cam["ch"], "live", 1)
        print(f"[TEST] กำลังทดสอบเชื่อมต่อกล้อง {cam_label} ที่ NVR {cfg.get('nvr_ip')}...", flush=True)
        send_heartbeat(cfg, "running", "test", args.date, "", "", cam_label, f"กำลังดึงภาพสดจากกล้อง {cam_label}...")
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        if not cap.isOpened():
            msg = f"ต่อกล้อง {cam_label} ไม่สำเร็จ — เช็กรหัส nvr_user / nvr_pass ใน config.json หรือ RTSP port 554"
            print(f"[ERR] {msg}", flush=True)
            send_heartbeat(cfg, "error", "test", args.date, "", "", cam_label, msg)
            sys.exit(2)
        ok, frame = cap.read()
        cap.release()
        if not ok or frame is None:
            msg = f"เปิดช่อง {cam_label} ได้ แต่ดึงภาพเฟรมแรกไม่สำเร็จ"
            print(f"[ERR] {msg}", flush=True)
            send_heartbeat(cfg, "error", "test", args.date, "", "", cam_label, msg)
            sys.exit(3)
        h, w = frame.shape[:2]
        test_path = os.path.join(out_dir, f"test_{cam['id']}.jpg")
        cv2.imwrite(test_path, frame)
        now_ts = time.time()
        with status_lock:
            AGENT_STATE["frame_seq"] += 1
            AGENT_STATE["clip_time"] = datetime.fromtimestamp(now_ts).strftime("%H:%M:%S")
            AGENT_STATE["done_cams"] = 1
        preview_b64 = annotate_preview(frame, cam_label, "snapshot", now_ts, [], [], pct=100)
        msg = f"ดึงภาพสดจากกล้อง {cam_label} สำเร็จ ({w}x{h}) — แสดงบนจอมอนิเตอร์เว็บแล้ว"
        print(f"[OK] {msg}", flush=True)
        send_heartbeat(cfg, "done", "test", args.date, "", "", cam_label, msg, preview_img=preview_b64, preview_cam=cam_label, preview_at=int(now_ts * 1000), cam_id=cam["id"])
        return

    global MESH, DEDUP_MEM, PLATE_LOCATOR, ROLE_LEARNER
    model_path = cfg.get("yolo_model", "yolo11n.pt")
    models_dir = os.path.join(data_dir, "models")
    resolved_model_path, yolo_backend = resolve_accelerated_yolo_model(model_path, data_dir, use_gpu=use_gpu)
    PLATE_LOCATOR = ThaiPlateLocator(models_dir, auto_download=True) if args.mode != "study" else None
    reader = MultiBackendOCR(use_gpu=use_gpu) if args.mode != "study" else None
    mem_db_path = os.path.join(data_dir, "soc_vision_memory.db")
    MESH = CooperativeMesh(mem_db_path, use_deep=True, models_dir=models_dir)
    DEDUP_MEM = CaptureDedupMemory(mem_db_path)
    INTEL_DB = IntelligenceDB(data_dir)
    PERSON_EMBEDDER = PersonReIDEmbedder()
    PERSON_MESH = PersonRelayMesh(INTEL_DB)
    MOTION_GATE = MotionGate()
    ROLE_LEARNER = CameraRoleLearner()
    engine_label = f"{yolo_backend} · {PLATE_LOCATOR.backend} · {reader.backend} · {MESH.embedder.backend}"
    with status_lock:
        AGENT_STATE["device"] = engine_label
    print(f"[AI-ENGINE] {engine_label}", flush=True)
    print(f"[RE-ID] Backend: {MESH.embedder.backend} | จำรถสะสม: {MESH.memory_db.count_vehicles()} คัน | จำกันซ้ำวันนี้: {DEDUP_MEM.count_today(args.date)} รายการ (0 โทเค้น)", flush=True)
    if cfg.get("incoming_only", True):
        print("[FILTER] โหมดจับเฉพาะรถที่ขับเข้ามาใหม่ (เมินรถที่จอดนิ่งอยู่แล้ว)", flush=True)

    if args.mode == "playback":
        sync_clock = SyncClockController(start_dt.timestamp(), end_dt.timestamp(), slice_sec=180.0, max_skew_sec=6.0)
        slices = list(sync_clock.iter_slices()) or [(start_dt.timestamp(), end_dt.timestamp())]
        total_slices = len(slices)
        audit_tracker = VerificationAuditTracker()

        if args.mission == "plate_person":
            inside_cams = [c for c in selected_cams if c["id"] not in OUTSIDE_ROAD_CAMS] if len(selected_cams) > 1 else list(selected_cams)
            pool_cams = inside_cams if inside_cams else list(selected_cams)
            if len(pool_cams) < len(selected_cams):
                excluded_ids = sorted(c["id"] for c in selected_cams if c["id"] in OUTSIDE_ROAD_CAMS)
                print(f"[FILTER] แยกกล้องติดถนนนอกออกจากการไล่จับภายใน รพ.: {', '.join(excluded_ids)}", flush=True)
            pinned_entrances = [c for c in pool_cams if c["id"] in PINNED_ENTRANCE_CAMS]
            if pinned_entrances:
                pinned_ids = {p["id"] for p in pinned_entrances}
                stage1 = pinned_entrances
                stage2 = [c for c in pool_cams if c["id"] not in pinned_ids]
                motion_slices = search_nvr_motion_windows(
                    cfg.get("nvr_ip", ""), cfg.get("nvr_user", "admin"), cfg.get("nvr_pass", ""),
                    pinned_entrances[0]["ch"], start_dt, end_dt,
                )
                if motion_slices:
                    slices = motion_slices
                    total_slices = len(slices)
                    print(f"[ISAPI-VMD] พบช่วงความเคลื่อนไหว {total_slices} ช่วงบน {pinned_entrances[0]['id']} (ข้ามช่วงถนนว่างอัตโนมัติ)", flush=True)
            else:
                stage1 = [c for c in pool_cams if c["role"] in ("plate", "hybrid")]
                stage2 = [c for c in pool_cams if c["role"] == "park"]
            if not stage1 and not stage2:
                stage1 = list(pool_cams)
            hunt_queue = VehicleHuntQueue()
            if stage1:
                for s_idx, (sl_s, sl_e) in enumerate(slices, start=1):
                    sl_s_dt = datetime.fromtimestamp(sl_s)
                    sl_e_dt = datetime.fromtimestamp(sl_e)
                    sync_clock.reset_slice(sl_s)
                    epoch_queue = VehicleHuntQueue()
                    with status_lock:
                        AGENT_STATE["master_clock"] = sl_s_dt.strftime("%H:%M:%S")
                    s_msg = f"🕐 ช่วงเวลาที่ {s_idx}/{total_slices} ({sl_s_dt.strftime('%H:%M')}–{sl_e_dt.strftime('%H:%M')}) · ดักรถเข้าทาง {len(stage1)} กล้องหลัก (กรอไว) · พร้อมส่งต่อ {len(stage2)} กล้อง (สูงสุด 10 ตาพร้อมกัน)"
                    print(f"[SYNC] {s_msg}", flush=True)
                    send_heartbeat(cfg, "running", "playback", args.date, args.start, args.end, "", s_msg, ai_reason=s_msg)

                    pair_confirmer = None
                    topo_w = INTEL_DB.get_outbound_weights(stage1[0]["id"]) if (INTEL_DB is not None and stage1) else None
                    instant_ex = ThreadPoolExecutor(max_workers=1) if stage2 else None
                    instant_futs = []
                    dispatched_lock = threading.Lock()
                    dispatched_windows = []

                    def _on_confirmed_entry(conf_item):
                        if not stage2 or instant_ex is None:
                            return
                        e_ts = float(conf_item["entryTs"])
                        w_end = min(end_dt.timestamp(), e_ts + 120.0)
                        with dispatched_lock:
                            if any(ws - 5.0 <= e_ts <= we for ws, we in dispatched_windows):
                                return
                            dispatched_windows.append((e_ts, w_end))

                        def _run_instant():
                            tmp_q = VehicleHuntQueue()
                            tmp_q.add_sighting(
                                conf_item.get("plate", ""), conf_item.get("entryCam", "FD-OD-5-8"), e_ts,
                                vehicle_key=conf_item.get("vehicleKey", ""), v_type=conf_item.get("vType", ""), v_color=conf_item.get("vColor", ""),
                            )
                            i_tasks = tmp_q.build_hunt_plan(
                                stage2, e_ts, w_end,
                                lead_sec=0.0, follow_sec=120.0, target_plate=args.target_plate,
                                topology_weights=topo_w,
                            )
                            if not i_tasks:
                                return
                            itask = i_tasks[0]
                            t_ws = datetime.fromtimestamp(itask["winStartTs"])
                            t_we = datetime.fromtimestamp(itask["winEndTs"])
                            chase_cams = filter_cams_with_motion(
                                cfg.get("nvr_ip", ""), cfg.get("nvr_user", "admin"), cfg.get("nvr_pass", ""),
                                itask["parkCams"], t_ws, t_we,
                            )[:12]
                            i_workers = _effective_workers(args.workers, 6, len(chase_cams))
                            i_msg = f"⚡ ไล่ตามทันที ({itask['plate']}) · {t_ws.strftime('%H:%M:%S')}–{t_we.strftime('%H:%M:%S')} ({i_workers} ตา จาก {len(chase_cams)}/{len(itask['parkCams'])} กล้อง)"
                            print(f"[INSTANT-HUNT] {i_msg}", flush=True)
                            send_heartbeat(
                                cfg, "running", "playback", args.date, args.start, args.end, itask["entryCam"], i_msg,
                                ai_reason=i_msg, ai_decision={"time": t_ws.strftime("%H:%M:%S"), "cam": itask["entryCam"], "camId": itask["entryCam"], "prevSpeed": 16, "speed": 1, "cars": 1, "persons": 0, "action": "hunt_jump", "reason": i_msg},
                            )
                            i_stop = threading.Event()
                            i_clock = SyncClockController(itask["winStartTs"], itask["winEndTs"], slice_sec=120.0, max_skew_sec=5.0)
                            with ThreadPoolExecutor(max_workers=i_workers) as lex:
                                lfuts = [lex.submit(process_camera, cam, cfg, resolved_model_path, reader, "playback", args.date, t_ws, t_we, out_dir, t_ws.strftime("%H:%M"), t_we.strftime("%H:%M"), 0, False, args.mission, args.target_plate, args.target_color, args.speed_mode, epoch_queue, itask, i_stop, i_clock, None) for cam in chase_cams]
                                for lf in lfuts:
                                    lf.result()
                        with dispatched_lock:
                            instant_futs.append(instant_ex.submit(_run_instant))

                    workers = _effective_workers(args.workers, 10, len(stage1))
                    try:
                        with ThreadPoolExecutor(max_workers=workers) as ex:
                            futs = [ex.submit(process_camera, cam, cfg, resolved_model_path, reader, "playback", args.date, sl_s_dt, sl_e_dt, out_dir, sl_s_dt.strftime("%H:%M"), sl_e_dt.strftime("%H:%M"), 0, False, args.mission, args.target_plate, args.target_color, args.speed_mode, epoch_queue, None, None, sync_clock, audit_tracker, None, False, pair_confirmer, (_on_confirmed_entry if stage2 else None)) for cam in stage1]
                            for f in futs:
                                f.result()
                        for inf in list(instant_futs):
                            inf.result()
                    finally:
                        if instant_ex is not None:
                            instant_ex.shutdown(wait=True)

                    # Hunt any remaining vehicles in this slice that were NOT already dispatched by instant chase
                    if stage2:
                        raw_tasks = epoch_queue.build_hunt_plan(
                            stage2, sl_s, min(end_dt.timestamp(), sl_e + 120.0),
                            lead_sec=0.0, follow_sec=120.0, target_plate=args.target_plate,
                            topology_weights=topo_w,
                        )
                        for t_item in raw_tasks:
                            hunt_queue.add_sighting(t_item["plate"], t_item["entryCam"], t_item["entryTs"], vehicle_key=t_item["vehicleKey"])
                        pending_tasks = [t for t in raw_tasks if not any(ws - 5.0 <= t["entryTs"] <= we for ws, we in dispatched_windows)]
                        convoy_tasks = merge_convoy_hunt_tasks(pending_tasks)
                        for task in convoy_tasks:
                            targets = task.get("targets") or [task]
                            for tgt in targets:
                                epoch_queue.mark_status(tgt["id"], "hunting")
                            with status_lock:
                                AGENT_STATE["hunt_queue"] = epoch_queue.get_summary(targets[0]["id"])
                            t_ws = datetime.fromtimestamp(task["winStartTs"])
                            t_we = datetime.fromtimestamp(task["winEndTs"])
                            act = "hunt_rewind" if task["needsRewind"] else "hunt_jump"
                            prefix = "⏪ ย้อนเวลา" if task["needsRewind"] else "🎯 เจาะเวลา"
                            convoy_lbl = f" ({len(targets)} คันพร้อมกัน)" if len(targets) > 1 else ""
                            chase_cams = filter_cams_with_motion(
                                cfg.get("nvr_ip", ""), cfg.get("nvr_user", "admin"), cfg.get("nvr_pass", ""),
                                task["parkCams"], t_ws, t_we,
                            )
                            h_workers = _effective_workers(args.workers, 8, len(chase_cams))
                            h_msg = f"{prefix} ไล่จับชุดที่ {task['index']}/{task['total']}{convoy_lbl} ({task['plate']}) · {t_ws.strftime('%H:%M:%S')}–{t_we.strftime('%H:%M:%S')} ({h_workers} ตา จาก {len(chase_cams)}/{len(task['parkCams'])} กล้อง)"
                            print(f"[HUNT] {h_msg}", flush=True)
                            send_heartbeat(
                                cfg, "running", "playback", args.date, args.start, args.end, task["entryCam"], h_msg,
                                ai_reason=h_msg, ai_decision={"time": t_ws.strftime("%H:%M:%S"), "cam": task["entryCam"], "camId": task["entryCam"], "prevSpeed": 16, "speed": 1, "cars": len(targets), "persons": 0, "action": act, "reason": h_msg},
                            )
                            stop_evt = threading.Event()
                            park_clock = SyncClockController(task["winStartTs"], task["winEndTs"], slice_sec=120.0, max_skew_sec=5.0)
                            with ThreadPoolExecutor(max_workers=h_workers) as ex:
                                futs = [ex.submit(process_camera, cam, cfg, resolved_model_path, reader, "playback", args.date, t_ws, t_we, out_dir, t_ws.strftime("%H:%M"), t_we.strftime("%H:%M"), 0, False, args.mission, args.target_plate, args.target_color, args.speed_mode, epoch_queue, task, stop_evt, park_clock, None) for cam in chase_cams]
                                for f in futs:
                                    f.result()
                            cur_items = {x["id"]: x for x in epoch_queue.get_summary()["items"]}
                            for tgt in targets:
                                cur_it = cur_items.get(tgt["id"])
                                if cur_it and cur_it["status"] == "hunting":
                                    epoch_queue.mark_status(tgt["id"], "missed")
                                    audit_tracker.record_missed_hunt(tgt)
                            with status_lock:
                                AGENT_STATE["hunt_queue"] = epoch_queue.get_summary()

                    with status_lock:
                        AGENT_STATE["done_cams"] = int(round((s_idx / float(total_slices)) * AGENT_STATE["total_cams"]))
            elif stage2:
                for s_idx, (sl_s, sl_e) in enumerate(slices, start=1):
                    sl_s_dt = datetime.fromtimestamp(sl_s)
                    sl_e_dt = datetime.fromtimestamp(sl_e)
                    sync_clock.reset_slice(sl_s)
                    workers = _effective_workers(args.workers, 10, len(stage2))
                    with ThreadPoolExecutor(max_workers=workers) as ex:
                        futs = [ex.submit(process_camera, cam, cfg, resolved_model_path, reader, "playback", args.date, sl_s_dt, sl_e_dt, out_dir, sl_s_dt.strftime("%H:%M"), sl_e_dt.strftime("%H:%M"), 0, False, args.mission, args.target_plate, args.target_color, args.speed_mode, None, None, None, sync_clock, audit_tracker) for cam in stage2]
                        for f in futs:
                            f.result()
                    with status_lock:
                        AGENT_STATE["done_cams"] = int(round((s_idx / float(total_slices)) * AGENT_STATE["total_cams"]))
        else:
            scan_cams = list(selected_cams)
            if args.mission == "plate_only":
                plate_cams = [c for c in selected_cams if c["role"] in ("plate", "hybrid")]
                if plate_cams:
                    scan_cams = plate_cams
            elif args.mission == "person_only":
                role_rank = {"person": 0, "park": 1, "hybrid": 2, "plate": 3}
                scan_cams = sorted(selected_cams, key=lambda c: (role_rank.get(c.get("role", "hybrid"), 2), int(c.get("ch", 0))))
            for s_idx, (sl_s, sl_e) in enumerate(slices, start=1):
                sl_s_dt = datetime.fromtimestamp(sl_s)
                sl_e_dt = datetime.fromtimestamp(sl_e)
                sync_clock.reset_slice(sl_s)
                workers = _effective_workers(args.workers, 10, len(scan_cams))
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    futs = [ex.submit(process_camera, cam, cfg, resolved_model_path, reader, "playback", args.date, sl_s_dt, sl_e_dt, out_dir, sl_s_dt.strftime("%H:%M"), sl_e_dt.strftime("%H:%M"), 0, False, args.mission, args.target_plate, args.target_color, args.speed_mode, None, None, None, sync_clock, audit_tracker) for cam in scan_cams]
                    for f in futs:
                        f.result()
                with status_lock:
                    AGENT_STATE["done_cams"] = int(round((s_idx / float(total_slices)) * AGENT_STATE["total_cams"]))

        # Pass 2: Automatic Double-Check / Re-Verification Audit (ระบบตรวจทวนงานซ้ำอัตโนมัติเผื่อตกหล่น)
        recheck_tasks = audit_tracker.build_recheck_plan(selected_cams, start_dt.timestamp(), end_dt.timestamp())
        if not recheck_tasks:
            audit_tracker.finish_pass()
            with status_lock:
                AGENT_STATE["verify_audit"] = audit_tracker.get_summary()
            print(f"[VERIFY] {AGENT_STATE['verify_audit']['summary']}", flush=True)
        else:
            audit_tracker.start_pass(len(recheck_tasks))
            with status_lock:
                AGENT_STATE["verify_audit"] = audit_tracker.get_summary()
            v_start_msg = f"🔍 เริ่มตรวจทวนงานซ้ำอัตโนมัติ {len(recheck_tasks)} จุด (กล้องหลุด/ป้ายเบลอ/คันตกหล่น)"
            print(f"[VERIFY] {v_start_msg}", flush=True)
            send_heartbeat(
                cfg, "running", "playback", args.date, args.start, args.end, "", v_start_msg,
                ai_reason=v_start_msg,
                ai_decision={"time": datetime.now().strftime("%H:%M:%S"), "cam": "VERIFY", "camId": "", "prevSpeed": 16, "speed": 4, "cars": 0, "persons": 0, "action": "verify_recheck", "reason": v_start_msg},
            )
            for v_idx, rt in enumerate(recheck_tasks, start=1):
                with status_lock:
                    ev_before = AGENT_STATE["events_found"]
                v_ws = datetime.fromtimestamp(rt["winStartTs"])
                v_we = datetime.fromtimestamp(rt["winEndTs"])
                kind_lbl = {"retry_slice": "ซ้ำช่วงกล้องหลุด", "reread_plate": "ย้อนอ่านป้าย x1", "missed_hunt_wide": "กวาดลานจอดเพิ่ม"}.get(rt["kind"], "ตรวจทวน")
                v_msg = f"🔍 ตรวจทวน {v_idx}/{len(recheck_tasks)} ({kind_lbl} · {rt['camId']} {v_ws.strftime('%H:%M:%S')}–{v_we.strftime('%H:%M:%S')})"
                print(f"[VERIFY] {v_msg}", flush=True)
                send_heartbeat(cfg, "running", "playback", args.date, args.start, args.end, rt["camId"], v_msg, ai_reason=v_msg)
                if rt["kind"] in ("retry_slice", "reread_plate"):
                    process_camera(
                        rt["cams"][0], cfg, resolved_model_path, reader, "playback", args.date,
                        v_ws, v_we, out_dir, v_ws.strftime("%H:%M"), v_we.strftime("%H:%M"),
                        0, False, args.mission, args.target_plate, args.target_color,
                        rt["speedMode"], None, None, None, None, None, None,
                        (rt["kind"] == "reread_plate"),
                    )
                elif rt["kind"] == "missed_hunt_wide":
                    v_stop = threading.Event()
                    v_clock = SyncClockController(rt["winStartTs"], rt["winEndTs"], slice_sec=360.0, max_skew_sec=6.0)
                    v_workers = _effective_workers(args.workers, 6, len(rt["cams"]))
                    with ThreadPoolExecutor(max_workers=v_workers) as ex:
                        futs = [ex.submit(
                            process_camera, cam, cfg, resolved_model_path, reader, "playback", args.date,
                            v_ws, v_we, out_dir, v_ws.strftime("%H:%M"), v_we.strftime("%H:%M"),
                            0, False, args.mission, args.target_plate, args.target_color,
                            rt["speedMode"], None, rt["huntTask"], v_stop, v_clock, None,
                        ) for cam in rt["cams"]]
                        for f in futs:
                            f.result()
                with status_lock:
                    ev_delta = max(0, AGENT_STATE["events_found"] - ev_before)
                audit_tracker.mark_item_done(recovered_delta=ev_delta)
                with status_lock:
                    AGENT_STATE["verify_audit"] = audit_tracker.get_summary()
                send_heartbeat(cfg, "running", "playback", args.date, args.start, args.end, rt["camId"], AGENT_STATE["verify_audit"]["summary"], ai_reason=AGENT_STATE["verify_audit"]["summary"])
            audit_tracker.finish_pass()
            with status_lock:
                AGENT_STATE["verify_audit"] = audit_tracker.get_summary()
            print(f"[VERIFY] {AGENT_STATE['verify_audit']['summary']}", flush=True)

        with status_lock:
            AGENT_STATE["done_cams"] = AGENT_STATE["total_cams"]
            f_proc = int(AGENT_STATE["frames_processed"])
            c_open = int(AGENT_STATE["cams_opened"])
            c_fail = int(AGENT_STATE["cams_failed"])
            l_err = str(AGENT_STATE["last_error"] or "")
        if f_proc == 0:
            reason_txt = preflight_hint or l_err or "ตรวจรหัสผ่าน NVR6 / ช่วงเวลาคลิปย้อนหลัง / ชดเชยเวลา -7 ชม."
            err_msg = f"❌ ตรวจจับไม่ได้: เปิดภาพจาก NVR6 ไม่สำเร็จ (0 เฟรม, ล้มเหลว {c_fail} ช่วง) — {reason_txt}"
            print(f"[ERR] {err_msg}", flush=True)
            send_heartbeat(cfg, "error", "playback", args.date, args.start, args.end, "", err_msg)
            return
        if ROLE_LEARNER is not None:
            updated_roles = ROLE_LEARNER.apply_to_registry(data_dir)
            if updated_roles > 0:
                print(f"[CAM-LEARN] จัดหมวดหมู่กล้องอัตโนมัติจากการติดตามจริง {updated_roles} กล้อง", flush=True)
        va_summary = (AGENT_STATE.get("verify_audit") or {}).get("summary", "")
        fail_note = f" · กล้องหลุด {c_fail} ช่วง" if c_fail else ""
        done_msg = f"สแกนภาพจริงแล้ว {f_proc:,} เฟรม ({c_open} กล้อง) พบ {AGENT_STATE['events_found']} รายการ{fail_note}" + (f" · {va_summary}" if va_summary else "")
        print(f"=== {done_msg} ===", flush=True)
        send_heartbeat(cfg, "done", "playback", args.date, args.start, args.end, "", done_msg)
    elif args.mode == "study":
        run_study_loop(selected_cams, cfg, resolved_model_path, args.date, duration_min=int(args.duration_min or 0), workers=int(args.workers or 10), data_dir=data_dir)
    else:
        cam_desc = f"{len(selected_cams)} กล้อง" if len(selected_cams) > 1 else f"{selected_cams[0]['id']} (D{selected_cams[0]['ch']})"
        dur_txt = f" · ตั้งเวลา {AGENT_STATE['duration_min']} นาที" if AGENT_STATE["duration_min"] > 0 else " · ต่อเนื่อง"
        send_heartbeat(cfg, "running", "live", args.date, "", "", cam_desc, f"กำลังดูสดแบบรายงานข้อความ ({cam_desc}{dur_txt})...")
        if len(selected_cams) <= 4 or use_gpu:
            with ThreadPoolExecutor(max_workers=len(selected_cams)) as ex:
                futs = [ex.submit(process_camera, cam, cfg, resolved_model_path, reader, "live", args.date, None, None, out_dir, "", "", 0, True, args.mission, args.target_plate, args.target_color, args.speed_mode, None, None, None, None, None, False) for cam in selected_cams]
                for f in futs:
                    f.result()
        else:
            # Event-Driven ISAPI alertStream scheduler on CPU (with round-robin fallback if alertStream offline)
            ch_to_cam = {int(c["ch"]): c["id"] for c in selected_cams}
            cam_by_id = {c["id"]: c for c in selected_cams}
            alert_wake = threading.Event()
            pending_lock = threading.Lock()
            pending_alerts = {}
            alert_listener = None
            if cfg.get("nvr_pass"):
                def _on_nvr_alert(ch_num, ev_type):
                    cid = ch_to_cam.get(int(ch_num))
                    if cid:
                        if MESH is not None:
                            MESH.record_alert(cid)
                        with pending_lock:
                            pending_alerts[cid] = time.time() + 20.0
                        alert_wake.set()
                alert_listener = NvrAlertStreamListener(
                    cfg.get("nvr_ip", ""), cfg.get("nvr_user", "admin"), cfg.get("nvr_pass", ""), _on_nvr_alert
                )
                alert_listener.start()
            patrol_workers = _effective_workers(args.workers, 10, len(selected_cams))
            patrol_sec = 12
            cursor = 0
            last_idle_hb = 0.0
            last_patrol_t = 0.0
            try:
                with ThreadPoolExecutor(max_workers=patrol_workers) as ex:
                    while True:
                        if AGENT_STATE["duration_min"] > 0 and (time.time() * 1000.0 - AGENT_STATE["started_at"]) >= AGENT_STATE["duration_min"] * 60000.0:
                            break
                        now_t = time.time()
                        if alert_listener is not None and alert_listener.connected:
                            with pending_lock:
                                active_cids = [cid for cid, exp in list(pending_alerts.items()) if exp > now_t and cid in cam_by_id]
                                for cid in active_cids[:patrol_workers]:
                                    pending_alerts.pop(cid, None)
                            if active_cids:
                                batch = [cam_by_id[cid] for cid in active_cids[:patrol_workers]]
                                burst_sec = 15
                            elif (now_t - last_patrol_t) >= 12.0:
                                batch, cursor = MESH.pick_priority_batch(selected_cams, batch_size=patrol_workers, cursor=cursor)
                                burst_sec = 8
                                last_patrol_t = now_t
                            else:
                                alert_wake.wait(timeout=2.0)
                                alert_wake.clear()
                                if (time.time() - last_idle_hb) >= 15.0:
                                    last_idle_hb = time.time()
                                    st_a = alert_listener.get_stats()
                                    send_heartbeat(
                                        cfg, "running", "live", args.date, "", "", cam_desc,
                                        f"⚡ โหมด Event-Driven: NVR6 เฝ้าให้แทน CPU (รับสัญญาณ {st_a['eventsReceived']} ครั้ง)",
                                    )
                                continue
                        else:
                            batch, cursor = MESH.pick_priority_batch(selected_cams, batch_size=patrol_workers, cursor=cursor)
                            burst_sec = patrol_sec
                        if not batch:
                            continue
                        futs = [ex.submit(process_camera, cam, cfg, resolved_model_path, reader, "live", args.date, None, None, out_dir, "", "", burst_sec, False, args.mission, args.target_plate, args.target_color, args.speed_mode, None, None, None, None, None, False) for cam in batch]
                        for f in futs:
                            f.result()
            finally:
                if alert_listener is not None:
                    alert_listener.stop()
        if AGENT_STATE["duration_min"] > 0:
            if int(AGENT_STATE["frames_processed"]) == 0:
                err_msg = f"❌ ดูสดไม่ได้: เปิดภาพจาก NVR6 ไม่สำเร็จ (0 เฟรม, ล้มเหลว {AGENT_STATE['cams_failed']} ครั้ง) — {AGENT_STATE['last_error'] or 'ตรวจสาย LAN / รหัสผ่าน NVR6'}"
                print(f"[ERR] {err_msg}", flush=True)
                send_heartbeat(cfg, "error", "live", args.date, "", "", cam_desc, err_msg)
                return
            done_msg = f"ดูสดครบ {AGENT_STATE['duration_min']} นาทีแล้ว ({cam_desc}, {AGENT_STATE['frames_processed']:,} เฟรม) พบ {AGENT_STATE['events_found']} รายการ"
            print(f"=== {done_msg} ===", flush=True)
            send_heartbeat(cfg, "done", "live", args.date, "", "", cam_desc, done_msg)


def run_study_loop(selected_cams, cfg, resolved_model_path, date_str, duration_min=0, workers=10, data_dir=""):
    """24/7 low-CPU study mode: motion-gated sub-stream round-robin, NO JPEG saved to disk.
    Continuously updates Online Memory, Hourly Scene Baselines, Auto-Topology, and text reports.
    """
    if not selected_cams:
        return
    cam_desc = f"{len(selected_cams)} กล้อง"
    start_ms = time.time() * 1000.0
    send_heartbeat(cfg, "running", "study", date_str, "", "", cam_desc, f"🧠 เริ่มโหมดเฝ้าเรียนรู้ 24 ชม. ({cam_desc} · รายงานข้อความอย่างเดียว ไม่เก็บภาพ)")
    model = YOLO(resolved_model_path, task="detect")
    model_lock = threading.Lock()
    cursor = 0
    last_hb = 0.0
    last_role_save = time.time()

    def _study_one(cam):
        url = build_rtsp_url(cfg, cam["ch"], "live", 2)
        cap = None
        try:
            cap = open_video_capture(url, hw_decode=False)
            if not cap.isOpened():
                with status_lock:
                    AGENT_STATE["cams_failed"] += 1
                return
            ok, frame = cap.read()
            if not ok or frame is None or getattr(frame, "size", 0) == 0:
                return
            with status_lock:
                AGENT_STATE["frames_processed"] += 1
            cam_label = f"{cam['id']} (D{cam['ch']})"
            if MOTION_GATE is not None and not MOTION_GATE.has_motion(cam["id"], frame):
                maybe_push_preview(
                    cfg, frame, cam_label, "study", date_str, "", "", time.time(),
                    [], [], cam_id=cam["id"], message=f"🧠 เฝ้าเรียนรู้ 24 ชม. · {cam_label}",
                )
                return

            with model_lock:
                res = model.predict(frame, classes=[0, 2, 5, 7], conf=0.35, verbose=False)
            cars = []
            persons = []
            if res and res[0].boxes is not None:
                for b in res[0].boxes:
                    cid = int(b.cls[0])
                    xyxy = [float(v) for v in b.xyxy[0].tolist()]
                    if cid == 0:
                        persons.append(xyxy)
                    else:
                        cars.append((xyxy, cid))

            now_ts = time.time()
            preview_cars = [(idx + 1, b) for idx, (b, _) in enumerate(cars)]
            maybe_push_preview(
                cfg, frame, cam_label, "study", date_str, "", "", now_ts,
                preview_cars, persons, cam_id=cam["id"], message=f"🧠 เฝ้าเรียนรู้ 24 ชม. · {cam_label}",
            )
            hr = datetime.fromtimestamp(now_ts).hour
            if ROLE_LEARNER is not None and (cars or persons):
                fw_s = max(1.0, float(frame.shape[1])) if hasattr(frame, "shape") else 1280.0
                max_cw_s = max((max(0.0, float(b[2]) - float(b[0])) / fw_s for b, _ in cars), default=0.0)
                ROLE_LEARNER.record(cam["id"], cars=len(cars), persons=len(persons), max_car_w_ratio=max_cw_s)
            if INTEL_DB is not None:
                is_anom, anom_msg = INTEL_DB.update_baseline(cam["id"], hr, len(cars), len(persons))
                if is_anom and anom_msg:
                    INTEL_DB.add_report("anomaly", cam["id"], f"⚠️ {anom_msg}")

            fh, fw = frame.shape[:2]
            if PERSON_MESH is not None and PERSON_EMBEDDER is not None:
                for pbox in persons[:4]:
                    px1, py1, px2, py2 = max(0, int(pbox[0])), max(0, int(pbox[1])), min(fw, int(pbox[2])), min(fh, int(pbox[3]))
                    if px2 - px1 < 16 or py2 - py1 < 24:
                        continue
                    pcrop = frame[py1:py2, px1:px2]
                    pvec, _ = PERSON_EMBEDDER.embed(pcrop)
                    if pvec:
                        outfit = extract_outfit_thai(frame, pbox, detect_color_thai)
                        PERSON_MESH.observe_person(cam["id"], now_ts, pvec, outfit=outfit)

            if MESH is not None and cars:
                for cbox, cls_id in cars[:2]:
                    bx1, by1, bx2, by2 = max(0, int(cbox[0])), max(0, int(cbox[1])), min(fw, int(cbox[2])), min(fh, int(cbox[3]))
                    if bx2 - bx1 < 24 or by2 - by1 < 24:
                        continue
                    ccrop = frame[by1:by2, bx1:bx2]
                    v_type = format_vehicle_label(cls_id, cbox)
                    v_col = detect_color_thai(ccrop)
                    MESH.report_vehicle(cam["id"], cam["zone"], cam["role"], now_ts, "", 0, v_type, v_col, ccrop, car_b64="", car_path="")
        except Exception:
            pass
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass

    batch_size = _effective_workers(workers, 10, len(selected_cams))
    with ThreadPoolExecutor(max_workers=batch_size) as ex:
        while True:
            if duration_min > 0 and (time.time() * 1000.0 - start_ms) >= duration_min * 60000.0:
                break
            batch = []
            for _ in range(batch_size):
                batch.append(selected_cams[cursor % len(selected_cams)])
                cursor += 1
            list(ex.map(_study_one, batch))

            now_s = time.time()
            if data_dir and ROLE_LEARNER is not None and (now_s - last_role_save) >= 120.0:
                last_role_save = now_s
                ROLE_LEARNER.apply_to_registry(data_dir)
            cpu_now = CPU_GUARD.sample_cpu() if hasattr(CPU_GUARD, "sample_cpu") else 0.0
            if now_s - last_hb >= 3.0:
                last_hb = now_s
                isum = INTEL_DB.get_summary() if INTEL_DB is not None else {}
                st_stats = {
                    "motionSkipPct": MOTION_GATE.skip_pct() if MOTION_GATE is not None else 0.0,
                    "learnedLinks": int(isum.get("learnedLinks") or 0),
                    "reportsCount": int(isum.get("reportsCount") or 0),
                    "baselineCells": int(isum.get("baselineCells") or 0),
                    "activePersons": len(PERSON_MESH.get_active_journeys(20)) if PERSON_MESH is not None else 0,
                    "cpuPct": round(float(cpu_now or 0.0), 1),
                }
                with status_lock:
                    AGENT_STATE["study_stats"] = st_stats
                    AGENT_STATE["cpu_pct"] = st_stats["cpuPct"]
                    f_proc = int(AGENT_STATE["frames_processed"])
                hb_msg = (
                    "⚠️ ยังเปิดภาพจาก NVR6 ไม่ได้ (0 เฟรม) — ตรวจรหัสผ่าน/สาย LAN"
                    if f_proc == 0
                    else f"🧠 เฝ้าเรียนรู้ 24 ชม. · ประหยัด CPU {st_stats['motionSkipPct']}% · เส้นทางกล้อง {st_stats['learnedLinks']} เส้น · รายงาน {st_stats['reportsCount']} ข้อความ"
                )
                send_heartbeat(cfg, "running", "study", date_str, "", "", cam_desc, hb_msg)
            time.sleep(1.5 if cpu_now > 75.0 else 0.3)

    if duration_min > 0:
        send_heartbeat(cfg, "done", "study", date_str, "", "", cam_desc, f"จบโหมดเฝ้าเรียนรู้ครบ {duration_min} นาทีแล้ว")


if __name__ == "__main__":
    main()
