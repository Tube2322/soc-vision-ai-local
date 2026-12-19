"""SOC Vision AI — Local Edition NVR6 dynamic camera discovery, viewing-angle
auto-classification (plate / hybrid / park / person), and persistent registry.
Stores discovered cameras in <data_dir>/cameras.json (zero extra pip dependencies).
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

ROLE_LABELS = {
    "plate": "เก็บป้ายทะเบียน",
    "hybrid": "ผสม ป้าย + จอด",
    "park": "ดูจุดจอด + คนลงรถ",
    "person": "จับบุคคล / ทางเดิน",
}

DEFAULT_CAMERAS = [
    # 100% inside-hospital entry points (pinned first priority — zero public-road traffic)
    {"id": "FD-OD-4-6", "ch": 25, "role": "plate",  "zone": "ทางลาดขึ้นลานจอด (โซน 4)", "label": ROLE_LABELS["plate"], "roleSource": "known_entrance", "angleNote": "ทางลาดขึ้นลานจอดภายใน รพ. → จับรถเข้าด่านแรก (ไม่ติดถนนนอก)", "enabled": True},
    {"id": "FD-OD-1-1", "ch": 1,  "role": "plate",  "zone": "ทางเข้า โซน 1", "label": ROLE_LABELS["plate"],  "roleSource": "known_entrance", "angleNote": "ทางเข้าลานจอดภายใน รพ. (ไม่ติดถนนนอก)", "enabled": True},
    # Outside-road perimeter cameras (excluded from hospital tracking by default)
    {"id": "FD-OD-5-8", "ch": 33, "role": "plate",  "zone": "ทางเข้าโรงพยาบาล (โซน 5)", "label": ROLE_LABELS["plate"], "roleSource": "known_map", "angleNote": "ติดถนนนอก รพ. (แยกออกจากผังไล่จับภายใน)", "enabled": True},
    {"id": "FD-OD-5-7", "ch": 32, "role": "plate",  "zone": "ทางเข้าโรงพยาบาล (โซน 5)", "label": ROLE_LABELS["plate"], "roleSource": "known_map", "angleNote": "ทางเข้าต่อเนื่องจาก FD-OD-5-8", "enabled": True},
    # Plate Capture (2)
    {"id": "FD-OD-2-1", "ch": 10, "role": "plate",  "zone": "ทางเข้า โซน 2", "label": ROLE_LABELS["plate"],  "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-2-2", "ch": 11, "role": "plate",  "zone": "ทางเข้า โซน 2", "label": ROLE_LABELS["plate"],  "roleSource": "known_map", "angleNote": "", "enabled": True},
    # Hybrid Plate + Parking (4)
    {"id": "FD-OD-2-7", "ch": 16, "role": "hybrid", "zone": "ลานจอด โซน 2",  "label": ROLE_LABELS["hybrid"], "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-5-2", "ch": 27, "role": "hybrid", "zone": "ลานจอด โซน 5",  "label": ROLE_LABELS["hybrid"], "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-5-5", "ch": 30, "role": "hybrid", "zone": "ลานจอด โซน 5",  "label": ROLE_LABELS["hybrid"], "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-5-6", "ch": 31, "role": "hybrid", "zone": "ลานจอด โซน 5",  "label": ROLE_LABELS["hybrid"], "roleSource": "known_map", "angleNote": "", "enabled": True},
    # Parking & Person Exit (11)
    {"id": "FD-OD-1-3", "ch": 3,  "role": "park",   "zone": "ลานจอด โซน 1",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-1-4", "ch": 4,  "role": "park",   "zone": "ลานจอด โซน 1",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-1-5", "ch": 5,  "role": "park",   "zone": "ลานจอด โซน 1",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-1-6", "ch": 6,  "role": "park",   "zone": "ลานจอด โซน 1",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-1-7", "ch": 7,  "role": "park",   "zone": "ลานจอด โซน 1",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-1-8", "ch": 8,  "role": "park",   "zone": "ลานจอด โซน 1",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-2-3", "ch": 12, "role": "park",   "zone": "ลานจอด โซน 2",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-2-4", "ch": 13, "role": "park",   "zone": "ลานจอด โซน 2",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-2-5", "ch": 14, "role": "park",   "zone": "ลานจอด โซน 2",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-2-6", "ch": 15, "role": "park",   "zone": "ลานจอด โซน 2",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
    {"id": "FD-OD-2-8", "ch": 17, "role": "park",   "zone": "ลานจอด โซน 2",  "label": ROLE_LABELS["park"],   "roleSource": "known_map", "angleNote": "", "enabled": True},
]

KNOWN_BY_CH = {c["ch"]: dict(c) for c in DEFAULT_CAMERAS}

_REGISTRY_LOCK = threading.RLock()
_GENERIC_NAME_RE = re.compile(r"^(ip\s*camera|camera|cam|channel|ch|video\s*input|d)\s*[-_]?\s*\d+$", re.IGNORECASE)
_INDOOR_KW = ("IN", "DOOR", "LOBBY", "HALL", "STAIR", "WALK", "EXIT", "ENTRANCE", "CORRIDOR", "ROOM", "OPD", "ER", "IPD", "ELEV")
_PLATE_KW = ("GATE", "BARRIER", "PLATE", "ALPR", "LPR")
_PARK_KW = ("OD", "PARK", "LOT", "GARAGE")
PINNED_ENTRANCE_CAMS = {"FD-OD-4-6", "FD-OD-1-1"}
OUTSIDE_ROAD_CAMS = {"FD-OD-5-8", "FD-OD-6-2"}


def _local_tag(tag):
    if not tag:
        return ""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def sanitize_cam_id(raw_name, ch):
    ch_i = max(1, min(64, int(ch or 1)))
    name = str(raw_name or "").strip()
    if not name or _GENERIC_NAME_RE.match(name):
        if ch_i in KNOWN_BY_CH:
            return KNOWN_BY_CH[ch_i]["id"]
        return f"NVR6-D{ch_i}"
    cleaned = re.sub(r"\s+", "-", name)
    cleaned = re.sub(r"[^A-Za-z0-9_.\-]", "", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-_.")[:32].upper()
    if not cleaned:
        if ch_i in KNOWN_BY_CH:
            return KNOWN_BY_CH[ch_i]["id"]
        return f"NVR6-D{ch_i}"
    return cleaned


def infer_zone_from_name(cam_id, ch):
    ch_i = max(1, min(64, int(ch or 1)))
    cid = str(cam_id or "").upper()
    m_od = re.match(r"^FD-OD-(\d+)-", cid)
    if m_od:
        return KNOWN_BY_CH[ch_i]["zone"] if ch_i in KNOWN_BY_CH else f"ภายนอก โซน {m_od.group(1)}"
    m_in = re.match(r"^FD-IN-(\d+)-", cid)
    if m_in:
        return f"ภายใน โซน {m_in.group(1)}"
    if ch_i in KNOWN_BY_CH:
        return KNOWN_BY_CH[ch_i]["zone"]
    return f"NVR6 ช่อง D{ch_i}"


def normalize_camera_entry(raw):
    if not isinstance(raw, dict):
        return None
    try:
        ch = int(raw.get("ch") or 0)
    except Exception:
        return None
    if ch < 1 or ch > 64:
        return None
    cid = sanitize_cam_id(raw.get("id") or raw.get("name") or "", ch)
    role = str(raw.get("role") or "hybrid").strip().lower()
    if role not in ROLE_LABELS:
        role = "hybrid"
    zone = str(raw.get("zone") or infer_zone_from_name(cid, ch)).strip()[:64]
    label = str(raw.get("label") or ROLE_LABELS[role]).strip()[:64]
    role_source = str(raw.get("roleSource") or "auto").strip()[:32]
    angle_note = str(raw.get("angleNote") or "").strip()[:160]
    enabled = bool(raw.get("enabled", True))
    return {
        "id": cid,
        "ch": ch,
        "role": role,
        "zone": zone,
        "label": label,
        "roleSource": role_source,
        "angleNote": angle_note,
        "enabled": enabled,
    }


def _registry_path(data_dir):
    return os.path.join(os.path.abspath(data_dir or "data"), "cameras.json")


def load_camera_registry(data_dir):
    """Load camera registry from <data_dir>/cameras.json or fall back to DEFAULT_CAMERAS."""
    path = _registry_path(data_dir)
    with _REGISTRY_LOCK:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    raw = json.load(f)
                if isinstance(raw, list):
                    out = []
                    seen_ids = set()
                    for item in raw:
                        norm = normalize_camera_entry(item)
                        if not norm:
                            continue
                        if norm["id"] in seen_ids:
                            norm["id"] = f"{norm['id'][:26]}-D{norm['ch']}"
                        seen_ids.add(norm["id"])
                        out.append(norm)
                    if out:
                        return out
            except Exception:
                pass
        return [dict(c) for c in DEFAULT_CAMERAS]


def save_camera_registry(data_dir, cameras):
    """Atomically save normalized camera list to <data_dir>/cameras.json."""
    out = []
    seen_ids = set()
    for item in (cameras or []):
        norm = normalize_camera_entry(item)
        if not norm:
            continue
        if norm["id"] in seen_ids:
            norm["id"] = f"{norm['id'][:26]}-D{norm['ch']}"
        seen_ids.add(norm["id"])
        out.append(norm)
    out.sort(key=lambda c: c["ch"])

    path = _registry_path(data_dir)
    with _REGISTRY_LOCK:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    return out


def parse_hikvision_channels_xml(xml_bytes):
    """Parse Hikvision ISAPI InputProxy/channels or Video/inputs/channels XML (namespace-agnostic)."""
    if not xml_bytes:
        return []
    if isinstance(xml_bytes, str):
        xml_bytes = xml_bytes.encode("utf-8", errors="ignore")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []

    by_ch = {}
    for elem in root.iter():
        tag = _local_tag(elem.tag)
        if tag not in ("InputProxyChannel", "VideoInputChannel"):
            continue
        ch_num = 0
        name = ""
        online = True
        for child in elem:
            ctag = _local_tag(child.tag)
            txt = (child.text or "").strip()
            if ctag == "id":
                try:
                    ch_num = int(txt)
                except Exception:
                    ch_num = 0
            elif ctag == "name" and txt:
                name = txt
            elif ctag == "enabled" and txt.lower() == "false":
                online = False
            elif ctag == "online" and txt.lower() == "false":
                online = False
            elif ctag == "sourceInputPortDescriptor":
                for sub in child:
                    stag = _local_tag(sub.tag)
                    stxt = (sub.text or "").strip()
                    if stag == "name" and not name and stxt:
                        name = stxt
                    elif stag == "online" and stxt.lower() == "false":
                        online = False
        if 1 <= ch_num <= 64:
            prev = by_ch.get(ch_num)
            if not prev or (name and not prev.get("name")):
                by_ch[ch_num] = {"ch": ch_num, "name": name, "online": online}

    return [by_ch[k] for k in sorted(by_ch)]


def discover_nvr_channels_isapi(nvr_ip, nvr_user, nvr_pass, timeout=4.0):
    """Query Hikvision ISAPI HTTP endpoints using Digest auth. Returns (channels, source_or_err)."""
    ip = str(nvr_ip or "").strip()
    user = str(nvr_user or "admin").strip()
    pw = str(nvr_pass or "")
    if not ip or not pw:
        return [], "missing_credentials"

    endpoints = (
        ("/ISAPI/ContentMgmt/InputProxy/channels", "isapi_proxy"),
        ("/ISAPI/System/Video/inputs/channels", "isapi_video"),
    )
    last_err = ""
    for path, src_name in endpoints:
        url = f"http://{ip}{path}"
        try:
            mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            mgr.add_password(None, url, user, pw)
            opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
            req = urllib.request.Request(url, headers={"User-Agent": "SOC-Vision-AI-Local"})
            with opener.open(req, timeout=timeout) as resp:
                xml_bytes = resp.read(2 * 1024 * 1024)
            channels = parse_hikvision_channels_xml(xml_bytes)
            if channels:
                return channels, src_name
        except Exception as e:
            last_err = f"{src_name}:{e.__class__.__name__}"
    return [], last_err or "isapi_empty"


def discover_nvr_channels_rtsp(nvr_ip, rtsp_port, nvr_user, nvr_pass, max_channels=32, timeout=2.0):
    """Probe NVR6 RTSP sub-streams ({ch}02) in parallel to discover active channels."""
    from soc_vision_reid import preflight_nvr_rtsp

    max_ch = max(1, min(64, int(max_channels or 32)))
    found = []

    def _probe(ch_i):
        try:
            res = preflight_nvr_rtsp(
                nvr_ip, int(rtsp_port or 554), nvr_user, nvr_pass,
                ch=ch_i, stream="02", timeout=timeout,
            )
            if res.get("ok"):
                known = KNOWN_BY_CH.get(ch_i)
                return {"ch": ch_i, "name": known["id"] if known else "", "online": True}
        except Exception:
            pass
        return None

    with ThreadPoolExecutor(max_workers=8) as ex:
        for item in ex.map(_probe, range(1, max_ch + 1)):
            if item:
                found.append(item)
    found.sort(key=lambda x: x["ch"])
    return found


def discover_nvr_cameras(nvr_ip, nvr_user, nvr_pass, rtsp_port=554, max_channels=64):
    """Discover all active NVR6 cameras (ISAPI first, RTSP probe fallback).
    Preserves clean known FD-OD-* IDs while adding every newly discovered channel.
    """
    channels, src = discover_nvr_channels_isapi(nvr_ip, nvr_user, nvr_pass)
    if not channels:
        channels = discover_nvr_channels_rtsp(
            nvr_ip, rtsp_port, nvr_user, nvr_pass, max_channels=max_channels
        )
        src = "rtsp_probe" if channels else src

    if not channels:
        return [dict(c) for c in DEFAULT_CAMERAS], src or "default_fallback"

    out = []
    seen_ids = set()
    for item in channels:
        ch_i = int(item["ch"])
        if ch_i < 1 or ch_i > max_channels:
            continue
        known = KNOWN_BY_CH.get(ch_i)
        cid = sanitize_cam_id(item.get("name") or (known["id"] if known else ""), ch_i)
        if cid in seen_ids:
            cid = f"{cid[:26]}-D{ch_i}"
        seen_ids.add(cid)
        role = known["role"] if known else "hybrid"
        zone = infer_zone_from_name(cid, ch_i)
        out.append({
            "id": cid,
            "ch": ch_i,
            "role": role,
            "zone": zone,
            "label": ROLE_LABELS[role],
            "roleSource": "known_map" if known else "discovered",
            "angleNote": "",
            "enabled": bool(item.get("online", True)),
        })
    out.sort(key=lambda c: c["ch"])
    return out, src


def _name_has_any(cam_name, keywords):
    up = str(cam_name or "").upper()
    if not up:
        return False
    tokens = set(re.split(r"[^A-Z0-9]+", up))
    return any((kw in tokens) or (len(kw) >= 4 and kw in up) for kw in keywords)


def classify_camera_angle(frame_bgr, yolo_model=None, plate_locator=None, cam_name="", fallback_role="", detections=None):
    """Classify a camera's viewing angle into plate / hybrid / park / person.
    Accepts optional precomputed `detections={"cars": [(x1,y1,x2,y2),...], "persons": [...], "plate_hits": int}`.
    """
    fh, fw = (frame_bgr.shape[:2] if frame_bgr is not None and hasattr(frame_bgr, "shape") else (720, 1280))
    fw = max(1, int(fw))
    fh = max(1, int(fh))

    cars = []
    persons = []
    plate_hits = 0

    if isinstance(detections, dict):
        cars = list(detections.get("cars") or [])
        persons = list(detections.get("persons") or [])
        plate_hits = int(detections.get("plate_hits") or 0)
    elif frame_bgr is not None and yolo_model is not None:
        try:
            res = yolo_model.predict(frame_bgr, classes=[0, 2, 3, 5, 7], conf=0.35, verbose=False)
            if res and res[0].boxes is not None:
                for b in res[0].boxes:
                    cls_id = int(b.cls[0])
                    x1, y1, x2, y2 = [float(v) for v in b.xyxy[0].tolist()]
                    if cls_id == 0:
                        persons.append((x1, y1, x2, y2))
                    else:
                        cars.append((x1, y1, x2, y2))
        except Exception:
            pass
        if plate_locator is not None and cars:
            for (x1, y1, x2, y2) in cars[:4]:
                ix1, iy1 = max(0, int(x1)), max(0, int(y1))
                ix2, iy2 = min(fw, int(x2)), min(fh, int(y2))
                if ix2 - ix1 < 24 or iy2 - iy1 < 24:
                    continue
                crop = frame_bgr[iy1:iy2, ix1:ix2]
                try:
                    hit = plate_locator.locate(crop)
                    if hit is not None:
                        plate_hits += 1
                except Exception:
                    pass

    car_count = len(cars)
    person_count = len(persons)
    max_car_w_ratio = 0.0
    for box in cars:
        if len(box) >= 4:
            max_car_w_ratio = max(max_car_w_ratio, max(0.0, float(box[2]) - float(box[0])) / float(fw))

    if str(cam_name or "").strip().upper() in PINNED_ENTRANCE_CAMS:
        role = "plate"
        source = "known_entrance"
        note = "ทางเข้าหลักโรงพยาบาล → จับป้ายทะเบียนด่านแรก"
    elif (plate_hits >= 1 and (max_car_w_ratio >= 0.16 or car_count <= 2)) or max_car_w_ratio >= 0.24:
        role = "plate"
        source = "auto_angle"
        note = "มุมใกล้/เห็นป้ายชัด → จับป้ายทะเบียน"
    elif (plate_hits >= 1 and car_count >= 2) or (car_count >= 2 and 0.11 <= max_car_w_ratio < 0.24):
        role = "hybrid"
        source = "auto_angle"
        note = "มุมกลางเห็นทั้งรถเข้าและลานจอด → ผสม ป้าย+จอด"
    elif car_count >= 1:
        role = "park"
        source = "auto_angle"
        note = "มุมกว้างลานจอด → ดูจุดจอด + คนลงรถ"
    elif person_count >= 1 or _name_has_any(cam_name, _INDOOR_KW):
        role = "person"
        source = "auto_angle" if person_count >= 1 else "auto_name"
        note = "มุมบุคคล/ทางเดินอาคาร → จับบุคคล"
    elif _name_has_any(cam_name, _PLATE_KW):
        role = "plate"
        source = "auto_name"
        note = "ชื่อกล้องระบุทางเข้า/ด่าน → จับป้ายทะเบียน"
    elif fallback_role in ROLE_LABELS:
        role = fallback_role
        source = "known_map"
        note = "ยังไม่พบรถ/คนในเฟรมตัวอย่าง → คงบทบาทเดิมไว้ก่อน"
    elif _name_has_any(cam_name, _PARK_KW):
        role = "park"
        source = "auto_name"
        note = "ชื่อกล้องระบุพื้นที่ภายนอก/ลานจอด → ดูจุดจอด"
    else:
        role = "hybrid"
        source = "auto_default"
        note = "ยังไม่พบรถ/คนในเฟรมตัวอย่าง → ตั้งเป็นผสม ป้าย+จอด ไว้ก่อน"

    return {
        "role": role,
        "label": ROLE_LABELS[role],
        "roleSource": source,
        "angleNote": note,
        "metrics": {
            "cars": car_count,
            "persons": person_count,
            "plateHits": plate_hits,
            "maxCarWidthRatio": round(max_car_w_ratio, 3),
        },
    }


def _grab_rtsp_frame(nvr_ip, rtsp_port, nvr_user, nvr_pass, ch, timeout_ms=3500):
    import cv2
    from urllib.parse import quote

    pw_q = quote(str(nvr_pass or ""), safe="")
    user_q = quote(str(nvr_user or "admin"), safe="")
    for stream in ("02", "01"):
        url = f"rtsp://{user_q}:{pw_q}@{nvr_ip}:{int(rtsp_port or 554)}/Streaming/Channels/{int(ch)}{stream}"
        cap = None
        try:
            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
            if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
                cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, timeout_ms)
            if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
                cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, timeout_ms)
            if not cap.isOpened():
                continue
            ok, frame = cap.read()
            if ok and frame is not None and getattr(frame, "size", 0) > 0:
                return frame
        except Exception:
            continue
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
    return None


def discover_and_classify_all_cameras(cfg, data_dir, max_channels=64, progress_cb=None):
    """Discover all NVR6 cameras, sample 1 live frame per channel, auto-classify angle, save cameras.json."""
    nvr_ip = str(cfg.get("nvr_ip") or "").strip()
    rtsp_port = int(cfg.get("rtsp_port") or 554)
    nvr_user = str(cfg.get("nvr_user") or "admin").strip()
    nvr_pass = str(cfg.get("nvr_pass") or "")

    def _prog(msg):
        if callable(progress_cb):
            try:
                progress_cb(msg)
            except Exception:
                pass

    _prog("กำลังค้นหากล้องทั้งหมดบน NVR6...")
    cams, source = discover_nvr_cameras(nvr_ip, nvr_user, nvr_pass, rtsp_port=rtsp_port, max_channels=max_channels)
    total = len(cams)
    _prog(f"พบ {total} กล้อง ({source}) · กำลังวิเคราะห์มุมกล้องอัตโนมัติ...")

    # Best-effort YOLO + ThaiPlateLocator (never fail discovery if model libs are absent)
    yolo_model = None
    plate_locator = None
    try:
        from ultralytics import YOLO
        model_name = str(cfg.get("yolo_model") or "yolo11n.pt").strip()
        yolo_model = YOLO(model_name, task="detect")
    except Exception:
        yolo_model = None
    try:
        from soc_vision_reid import ThaiPlateLocator
        plate_locator = ThaiPlateLocator(os.path.join(data_dir, "models"))
    except Exception:
        plate_locator = None

    done = [0]
    done_lock = threading.Lock()
    yolo_lock = threading.Lock()

    def _classify_one(cam):
        ch_i = cam["ch"]
        if not cam.get("enabled", True):
            return cam, False
        frame = None
        if nvr_pass:
            frame = _grab_rtsp_frame(nvr_ip, rtsp_port, nvr_user, nvr_pass, ch_i)
        has_frame = frame is not None
        with yolo_lock:
            res = classify_camera_angle(
                frame,
                yolo_model=yolo_model,
                plate_locator=plate_locator,
                cam_name=cam["id"],
                fallback_role=cam.get("role", ""),
            )
        updated = dict(cam)
        updated["role"] = res["role"]
        updated["label"] = res["label"]
        updated["roleSource"] = res["roleSource"]
        updated["angleNote"] = res["angleNote"]
        with done_lock:
            done[0] += 1
            _prog(f"วิเคราะห์มุมกล้องแล้ว {done[0]}/{total} ({updated['id']} → {updated['label']})")
        return updated, has_frame

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(_classify_one, cams))

    dropped_offline = 0
    if nvr_pass and any(hf for _, hf in results):
        classified = [c for c, hf in results if hf]
        dropped_offline = len(results) - len(classified)
        _prog(f"คัดกรองเหลือ {len(classified)} กล้องที่มีภาพจริง (ตัดช่องว่าง/ออฟไลน์ {dropped_offline} ช่อง)")
    else:
        enabled_only = [c for c, _ in results if c.get("enabled", True)]
        classified = enabled_only if enabled_only else [c for c, _ in results]

    saved = save_camera_registry(data_dir, classified)
    by_role = {"plate": 0, "hybrid": 0, "park": 0, "person": 0}
    for c in saved:
        by_role[c["role"]] = by_role.get(c["role"], 0) + 1

    return {
        "ok": True,
        "cameras": saved,
        "total": len(saved),
        "droppedOffline": dropped_offline,
        "byRole": by_role,
        "source": source,
    }


class CameraRoleLearner:
    """Thread-safe learner that auto-categorizes uncategorized cameras during live/playback tracking."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stats = {}

    def record(self, cam_id, cars=0, persons=0, plate_hits=0, max_car_w_ratio=0.0, parked_events=0):
        cid = str(cam_id or "").strip().upper()
        if not cid or (cars <= 0 and persons <= 0 and plate_hits <= 0 and parked_events <= 0):
            return
        with self._lock:
            st = self._stats.get(cid)
            if st is None:
                st = {
                    "samples": 0,
                    "cars": 0,
                    "persons": 0,
                    "plate_hits": 0,
                    "max_car_w_ratio": 0.0,
                    "parked_events": 0,
                }
                self._stats[cid] = st
            st["samples"] += 1
            st["cars"] += max(0, int(cars))
            st["persons"] += max(0, int(persons))
            st["plate_hits"] += max(0, int(plate_hits))
            st["max_car_w_ratio"] = max(float(st["max_car_w_ratio"]), float(max_car_w_ratio or 0.0))
            st["parked_events"] += max(0, int(parked_events))

    def apply_to_registry(self, data_dir):
        with self._lock:
            snapshot = {k: dict(v) for k, v in self._stats.items()}
        if not snapshot:
            return 0
        cams = load_camera_registry(data_dir)
        if not cams:
            return 0
        changed = 0
        for cam in cams:
            cid = str(cam.get("id") or "").strip().upper()
            if cam.get("roleSource") in ("known_entrance", "manual") or cid in PINNED_ENTRANCE_CAMS:
                continue
            st = snapshot.get(cid)
            if not st or st["samples"] < 2:
                continue
            if st["plate_hits"] >= 2 and st["parked_events"] == 0 and st["max_car_w_ratio"] >= 0.16:
                role = "plate"
            elif st["plate_hits"] >= 1 and (st["parked_events"] >= 1 or st["cars"] >= 4):
                role = "hybrid"
            elif st["parked_events"] >= 1 or st["cars"] >= 2:
                role = "park"
            elif st["persons"] >= 2:
                role = "person"
            else:
                continue
            note = f"AI จัดหมวดจากการติดตามจริง: ป้าย {st['plate_hits']} · รถจอด {st['parked_events']} · รถ {st['cars']} · คน {st['persons']}"
            if cam.get("role") != role or cam.get("roleSource") != "auto_learned" or cam.get("angleNote") != note:
                cam["role"] = role
                cam["label"] = ROLE_LABELS[role]
                cam["roleSource"] = "auto_learned"
                cam["angleNote"] = note
                changed += 1
        if changed > 0:
            save_camera_registry(data_dir, cams)
        return changed


def _parse_utc_iso(raw):
    txt = str(raw or "").strip().replace("Z", "+00:00")
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().replace(tzinfo=None).timestamp()
    except Exception:
        return None


def parse_isapi_search_windows(xml_bytes, merge_gap_sec=20.0, pad_sec=5.0, min_ts=None, max_ts=None):
    """Parse Hikvision ISAPI ContentMgmt/search XML into merged local (start_ts, end_ts) windows."""
    if not xml_bytes:
        return []
    if isinstance(xml_bytes, str):
        xml_bytes = xml_bytes.encode("utf-8", errors="ignore")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []

    spans = []
    for elem in root.iter():
        if _local_tag(elem.tag) != "searchMatchItem":
            continue
        s_txt = ""
        e_txt = ""
        for sub in elem.iter():
            tag = _local_tag(sub.tag)
            if tag == "startTime" and not s_txt and (sub.text or "").strip():
                s_txt = sub.text.strip()
            elif tag == "endTime" and not e_txt and (sub.text or "").strip():
                e_txt = sub.text.strip()
        s_ts = _parse_utc_iso(s_txt)
        e_ts = _parse_utc_iso(e_txt)
        if s_ts is not None and e_ts is not None and e_ts >= s_ts:
            ws = s_ts - float(pad_sec)
            we = e_ts + float(pad_sec)
            if min_ts is not None:
                ws = max(float(min_ts), ws)
            if max_ts is not None:
                we = min(float(max_ts), we)
            if we > ws:
                spans.append((ws, we))

    if not spans:
        return []
    spans.sort(key=lambda x: x[0])
    merged = [spans[0]]
    for ws, we in spans[1:]:
        prev_s, prev_e = merged[-1]
        if ws <= prev_e + float(merge_gap_sec):
            merged[-1] = (prev_s, max(prev_e, we))
        else:
            merged.append((ws, we))
    return merged


def split_windows_max_span(windows, max_span_sec=180.0):
    """Split any (start_ts, end_ts) window longer than max_span_sec into consecutive chunks."""
    cap = max(30.0, float(max_span_sec or 180.0))
    out = []
    for ws, we in windows or []:
        cur = float(ws)
        end = float(we)
        while cur < end:
            nxt = min(end, cur + cap)
            if nxt > cur:
                out.append((cur, nxt))
            cur = nxt
    return out


def search_nvr_motion_windows(nvr_ip, nvr_user, nvr_pass, ch, start_dt, end_dt, timeout=4.0):
    """Query Hikvision ISAPI ContentMgmt/search for VMD/motion recording segments.
    Returns [] if unsupported, empty, or continuous recording (>=85% coverage) so caller uses normal slices.
    """
    ip = str(nvr_ip or "").strip()
    pw = str(nvr_pass or "")
    user = str(nvr_user or "admin").strip()
    if not ip or not pw or start_dt is None or end_dt is None:
        return []
    total_span = max(0.0, (end_dt - start_dt).total_seconds())
    if total_span < 30.0:
        return []

    s_utc = (start_dt - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    e_utc = (end_dt - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    track_id = int(ch) * 100 + 1
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<CMSearchDescription>'
        '<searchID>SOC-VISION-VMD</searchID>'
        f'<trackIDList><trackID>{track_id}</trackID></trackIDList>'
        f'<timeSpanList><timeSpan><startTime>{s_utc}</startTime><endTime>{e_utc}</endTime></timeSpan></timeSpanList>'
        '<metadataList><metadataDescriptor>//recordType.meta.std-cgi.com/VMD</metadataDescriptor></metadataList>'
        '<maxResults>200</maxResults>'
        '<searchResultPostion>0</searchResultPostion>'
        '</CMSearchDescription>'
    ).encode("utf-8")

    url = f"http://{ip}/ISAPI/ContentMgmt/search"
    try:
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, url, user, pw)
        opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/xml", "User-Agent": "SOC-Vision-AI-Local"},
            method="POST",
        )
        with opener.open(req, timeout=timeout) as resp:
            xml_bytes = resp.read(2 * 1024 * 1024)
        windows = parse_isapi_search_windows(
            xml_bytes, min_ts=start_dt.timestamp(), max_ts=end_dt.timestamp()
        )
        if not windows:
            return []
        covered = sum(we - ws for ws, we in windows)
        if covered >= total_span * 0.85:
            return []
        return split_windows_max_span(windows, max_span_sec=180.0)
    except Exception:
        return []


_ISAPI_DOWNLOAD_DISABLED = {"flag": False}


def download_nvr_clip(nvr_ip, nvr_user, nvr_pass, ch, stream_code, start_dt, end_dt, out_path, timeout=20.0):
    """Download a Hikvision recording slice via ISAPI ContentMgmt/download over LAN HTTP.
    Returns out_path on success, or "" if unsupported/failed (caller falls back to RTSP).
    """
    if _ISAPI_DOWNLOAD_DISABLED["flag"]:
        return ""
    ip = str(nvr_ip or "").strip()
    pw = str(nvr_pass or "")
    user = str(nvr_user or "admin").strip()
    if not ip or not pw or start_dt is None or end_dt is None or not out_path:
        return ""
    s_utc = (start_dt - timedelta(hours=7)).strftime("%Y%m%dT%H%M%SZ")
    e_utc = (end_dt - timedelta(hours=7)).strftime("%Y%m%dT%H%M%SZ")
    track_id = int(ch) * 100 + int(stream_code)
    playback_uri = f"rtsp://{ip}/Streaming/tracks/{track_id}/?starttime={s_utc}&amp;endtime={e_utc}"
    body = f"<downloadRequest><playbackURI>{playback_uri}</playbackURI></downloadRequest>".encode("utf-8")
    url = f"http://{ip}/ISAPI/ContentMgmt/download"
    max_bytes = 80 * 1024 * 1024
    written = 0
    try:
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, url, user, pw)
        opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/xml", "User-Agent": "SOC-Vision-AI-Local"},
            method="POST",
        )
        with opener.open(req, timeout=timeout) as resp, open(out_path, "wb") as f:
            while written < max_bytes:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
        if written >= 4096:
            return out_path
    except urllib.error.HTTPError as ex:
        if ex.code in (403, 404, 405, 501):
            _ISAPI_DOWNLOAD_DISABLED["flag"] = True
    except Exception:
        pass
    try:
        if os.path.exists(out_path):
            os.remove(out_path)
    except Exception:
        pass
    return ""


def has_nvr_motion(nvr_ip, nvr_user, nvr_pass, ch, start_dt, end_dt, timeout=2.5):
    """Quick ISAPI VMD check for a single camera window.
    Returns True if motion recorded, False if explicitly empty, or None if unknown/unsupported.
    """
    ip = str(nvr_ip or "").strip()
    pw = str(nvr_pass or "")
    user = str(nvr_user or "admin").strip()
    if not ip or not pw or start_dt is None or end_dt is None:
        return None
    s_utc = (start_dt - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    e_utc = (end_dt - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    track_id = int(ch) * 100 + 1
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<CMSearchDescription>'
        '<searchID>SOC-VISION-VMD</searchID>'
        f'<trackIDList><trackID>{track_id}</trackID></trackIDList>'
        f'<timeSpanList><timeSpan><startTime>{s_utc}</startTime><endTime>{e_utc}</endTime></timeSpan></timeSpanList>'
        '<metadataList><metadataDescriptor>//recordType.meta.std-cgi.com/VMD</metadataDescriptor></metadataList>'
        '<maxResults>20</maxResults>'
        '<searchResultPostion>0</searchResultPostion>'
        '</CMSearchDescription>'
    ).encode("utf-8")
    url = f"http://{ip}/ISAPI/ContentMgmt/search"
    try:
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, url, user, pw)
        opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/xml", "User-Agent": "SOC-Vision-AI-Local"},
            method="POST",
        )
        with opener.open(req, timeout=timeout) as resp:
            xml_bytes = resp.read(512 * 1024)
        if b"<CMSearchResult" not in xml_bytes:
            return None
        windows = parse_isapi_search_windows(
            xml_bytes, min_ts=start_dt.timestamp(), max_ts=end_dt.timestamp()
        )
        return bool(windows)
    except Exception:
        return None


def filter_cams_with_motion(nvr_ip, nvr_user, nvr_pass, cams, start_dt, end_dt, timeout=2.5):
    """Filter Stage 2 cameras to only those with VMD motion (or unknown status).
    Falls back to the full list if NVR returns False for every camera (e.g. VMD disabled).
    """
    cam_list = list(cams or [])
    if len(cam_list) <= 2 or not str(nvr_ip or "").strip() or not str(nvr_pass or "") or start_dt is None or end_dt is None:
        return cam_list
    from concurrent.futures import ThreadPoolExecutor as _TPE

    with _TPE(max_workers=min(8, len(cam_list))) as ex:
        results = list(ex.map(
            lambda c: has_nvr_motion(nvr_ip, nvr_user, nvr_pass, c["ch"], start_dt, end_dt, timeout=timeout),
            cam_list,
        ))
    kept = [c for c, r in zip(cam_list, results) if r is not False]
    return kept if kept else cam_list


class NvrAlertStreamListener:
    """Background daemon listening to Hikvision ISAPI alertStream for VMD/LineCrossing/Vehicle wakes."""

    _ACTIVE_TYPES = {"vmd", "linedetection", "fielddetection", "vehicledetection", "anpr"}

    def __init__(self, nvr_ip, nvr_user, nvr_pass, on_event):
        self.nvr_ip = str(nvr_ip or "").strip()
        self.nvr_user = str(nvr_user or "admin").strip()
        self.nvr_pass = str(nvr_pass or "")
        self.on_event = on_event
        self._stop = threading.Event()
        self._thread = None
        self.connected = False
        self.events_received = 0
        self.last_alert_ch = 0
        self.last_alert_type = ""
        self.last_alert_ts = 0.0

    def get_stats(self):
        return {
            "connected": bool(self.connected),
            "eventsReceived": int(self.events_received),
            "lastAlertCh": int(self.last_alert_ch),
            "lastAlertType": str(self.last_alert_type),
            "lastAlertTs": float(self.last_alert_ts),
        }

    def start(self):
        if not self.nvr_ip or not self.nvr_pass or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="nvr-alert-stream", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        url = f"http://{self.nvr_ip}/ISAPI/Event/notification/alertStream"
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, url, self.nvr_user, self.nvr_pass)
        opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
        ch_re = re.compile(r"<channelID>\s*(\d+)\s*</channelID>", re.IGNORECASE)
        ev_re = re.compile(r"<eventType>\s*([A-Za-z0-9_]+)\s*</eventType>", re.IGNORECASE)
        st_re = re.compile(r"<eventState>\s*([A-Za-z]+)\s*</eventState>", re.IGNORECASE)

        while not self._stop.is_set():
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "SOC-Vision-AI-Local"})
                with opener.open(req, timeout=20.0) as resp:
                    self.connected = True
                    cur_ch = 0
                    cur_ev = ""
                    cur_state = ""
                    for raw_line in resp:
                        if self._stop.is_set():
                            break
                        line = raw_line.decode("utf-8", errors="ignore").strip()
                        if not line:
                            continue
                        m_ch = ch_re.search(line)
                        if m_ch:
                            cur_ch = int(m_ch.group(1))
                        m_ev = ev_re.search(line)
                        if m_ev:
                            cur_ev = m_ev.group(1).lower()
                        m_st = st_re.search(line)
                        if m_st:
                            cur_state = m_st.group(1).lower()
                        if "</EventNotificationAlert>" in line:
                            if cur_ch >= 1 and cur_ev in self._ACTIVE_TYPES and cur_state != "inactive":
                                self.events_received += 1
                                self.last_alert_ch = cur_ch
                                self.last_alert_type = cur_ev
                                self.last_alert_ts = time.time()
                                try:
                                    self.on_event(cur_ch, cur_ev)
                                except Exception:
                                    pass
                            cur_ch = 0
                            cur_ev = ""
                            cur_state = ""
            except Exception:
                self.connected = False
                self._stop.wait(10.0)
            finally:
                self.connected = False
