"""SOC Vision AI — Free 0-Token Cooperative 18-Camera Mesh, Visual Re-ID & Persistent Memory.

Uses:
  - torchvision MobileNetV3-Small (pretrained, ~10MB one-time, ~15ms CPU) for 576-dim visual Re-ID
  - Automatic offline fallback to 3-band OpenCV HSV+LAB color-spatial histogram (96-dim)
  - Python stdlib sqlite3 for persistent vehicle + driver memory (soc_vision_memory.db)
  - Strict Spawn-at-Door spatial-temporal proof to confirm exiting person belongs to that car
"""
import ctypes
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from urllib import request as urlreq

try:
    import cv2
except ImportError:
    cv2 = None

try:
    import numpy as np
except ImportError:
    np = None

# Free open-source ONNX models (auto-cached into data/models/ when online; graceful offline fallback)
THAI_PLATE_ONNX_URL = "https://huggingface.co/imsobluu/thai-plate-detector/resolve/main/plate-320-int8.onnx"
VEHICLE_REID_ONNX_URL = "https://raw.githubusercontent.com/Kazuhito00/vehicle-reid-0001-onnx-sample/main/model/osnet_ain_x1_0_vehicle_reid.onnx"


def ensure_cached_model_file(model_path, url, timeout=20, min_bytes=50000):
    """Download an open-source model once into data/models/ atomically; return '' on offline/error."""
    if not model_path:
        return ""
    if os.path.isfile(model_path):
        try:
            if os.path.getsize(model_path) >= min_bytes:
                return model_path
        except OSError:
            pass
    if not url:
        return ""
    parent = os.path.dirname(os.path.abspath(model_path))
    part_path = model_path + ".part"
    try:
        os.makedirs(parent, exist_ok=True)
        req = urlreq.Request(url, headers={"User-Agent": "SOC-Vision-AI/1.6"})
        with urlreq.urlopen(req, timeout=timeout) as resp:
            with open(part_path, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
        if os.path.isfile(part_path) and os.path.getsize(part_path) >= min_bytes:
            os.replace(part_path, model_path)
            return model_path
    except Exception:
        pass
    try:
        if os.path.exists(part_path):
            os.remove(part_path)
    except OSError:
        pass
    return ""


def enhance_plate_crop(bgr_crop):
    """Upscale tiny plate crops and apply gentle CLAHE + unsharp mask for sharper Thai OCR."""
    if bgr_crop is None or getattr(bgr_crop, "size", 0) == 0:
        return bgr_crop
    img = bgr_crop
    h, w = img.shape[:2]
    if h < 64 and h > 0 and w > 0:
        scale = min(3.0, 72.0 / float(h))
        img = cv2.resize(img, (max(1, int(round(w * scale))), max(1, int(round(h * scale)))), interpolation=cv2.INTER_CUBIC)
    try:
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
        l_ch = clahe.apply(l_ch)
        img = cv2.cvtColor(cv2.merge((l_ch, a_ch, b_ch)), cv2.COLOR_LAB2BGR)
        blur = cv2.GaussianBlur(img, (0, 0), 1.0)
        img = cv2.addWeighted(img, 1.35, blur, -0.35, 0)
    except Exception:
        pass
    return img


def sort_ocr_lines_thai(ocr_items):
    """Sort OCR tuples (bbox, text, conf) into top-to-bottom line bands, left-to-right per band.
    Ensures Thai plate numbers (top line) always precede province names (bottom line).
    """
    if not ocr_items:
        return []
    enriched = []
    for item in ocr_items:
        if not item or len(item) < 3:
            continue
        bbox = item[0]
        try:
            if len(bbox) == 4 and isinstance(bbox[0], (list, tuple, np.ndarray)):
                xs = [float(p[0]) for p in bbox]
                ys = [float(p[1]) for p in bbox]
                x1, x2, y1, y2 = min(xs), max(xs), min(ys), max(ys)
            else:
                x1, y1, x2, y2 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
        except Exception:
            x1, y1, x2, y2 = 0.0, 0.0, 0.0, 10.0
        yc = (y1 + y2) * 0.5
        xc = (x1 + x2) * 0.5
        bh = max(1.0, y2 - y1)
        enriched.append((yc, xc, bh, item))
    enriched.sort(key=lambda t: t[0])
    bands = []
    for entry in enriched:
        yc, xc, bh, item = entry
        placed = False
        for band in bands:
            b_yc, b_h = band["yc"], band["h"]
            if abs(yc - b_yc) <= max(10.0, 0.55 * min(bh, b_h)):
                band["items"].append(entry)
                n = len(band["items"])
                band["yc"] = sum(e[0] for e in band["items"]) / n
                band["h"] = sum(e[2] for e in band["items"]) / n
                placed = True
                break
        if not placed:
            bands.append({"yc": yc, "h": bh, "items": [entry]})
    bands.sort(key=lambda b: b["yc"])
    out = []
    for band in bands:
        band["items"].sort(key=lambda e: e[1])
        out.extend(e[3] for e in band["items"])
    return out


def decode_yolo_plate_output(raw_out, orig_w, orig_h, pad_x, pad_y, scale, conf_thresh=0.35):
    """Decode single-class YOLOv8 ONNX output ([1,5,N] or [1,N,5]) back to original crop box."""
    if raw_out is None:
        return None
    arr = np.asarray(raw_out, dtype=np.float32)
    if arr.ndim == 3:
        arr = arr[0]
    if arr.ndim != 2:
        return None
    if arr.shape[0] == 5 and arr.shape[1] != 5:
        arr = arr.T
    if arr.shape[1] < 5:
        return None
    scores = arr[:, 4]
    idx = int(np.argmax(scores))
    best_score = float(scores[idx])
    if best_score < float(conf_thresh):
        return None
    cx, cy, bw, bh = [float(v) for v in arr[idx, :4]]
    inv_scale = 1.0 / max(1e-6, float(scale))
    x1 = (cx - bw * 0.5 - pad_x) * inv_scale
    y1 = (cy - bh * 0.5 - pad_y) * inv_scale
    x2 = (cx + bw * 0.5 - pad_x) * inv_scale
    y2 = (cy + bh * 0.5 - pad_y) * inv_scale
    mx = max(1.0, (x2 - x1) * 0.06)
    my = max(1.0, (y2 - y1) * 0.06)
    ix1 = max(0, min(orig_w - 1, int(round(x1 - mx))))
    iy1 = max(0, min(orig_h - 1, int(round(y1 - my))))
    ix2 = max(ix1 + 1, min(orig_w, int(round(x2 + mx))))
    iy2 = max(iy1 + 1, min(orig_h, int(round(y2 + my))))
    return (ix1, iy1, ix2, iy2, round(best_score, 4))


def locate_plate_opencv(bgr_car_crop):
    """Zero-download OpenCV fallback: locate bright high-edge rectangular Thai plate in lower 65% of car."""
    if bgr_car_crop is None or getattr(bgr_car_crop, "size", 0) == 0:
        return None
    h, w = bgr_car_crop.shape[:2]
    if h < 40 or w < 60:
        return None
    y_off = int(h * 0.35)
    roi = bgr_car_crop[y_off:, :]
    roi_area = float(max(1, roi.shape[0] * roi.shape[1]))
    try:
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        grad_x = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        grad_x = cv2.convertScaleAbs(grad_x)
        _, thresh = cv2.threshold(grad_x, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 3))
        closed = cv2.morphologyEx(thresh, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    except Exception:
        return None
    best_box = None
    best_score = 0.0
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if bh < 10 or bw < 28:
            continue
        ar = float(bw) / float(bh)
        area = float(bw * bh)
        if not (1.6 <= ar <= 4.5) or area < 0.015 * roi_area or area > 0.38 * roi_area:
            continue
        edge_patch = thresh[y:y + bh, x:x + bw]
        gray_patch = gray[y:y + bh, x:x + bw]
        edge_density = float(np.mean(edge_patch > 0))
        brightness = float(np.mean(gray_patch)) / 255.0
        score = edge_density * (0.4 + brightness)
        if score > best_score:
            best_score = score
            mx = max(2, int(round(bw * 0.08)))
            my = max(2, int(round(bh * 0.08)))
            x1 = max(0, x - mx)
            y1 = max(0, y_off + y - my)
            x2 = min(w, x + bw + mx)
            y2 = min(h, y_off + y + bh + my)
            best_box = (x1, y1, x2, y2)
    return best_box


class ThaiPlateLocator:
    """Specialized Thai license plate locator (YOLOv8n ONNX INT8 with zero-download OpenCV fallback)."""

    def __init__(self, models_dir="", auto_download=True, input_size=320):
        self._lock = threading.Lock()
        self._session = None
        self._input_name = ""
        self.input_size = int(input_size)
        self.backend = "opencv-plate"
        if models_dir:
            self._try_load_onnx(models_dir, auto_download=auto_download)

    def _try_load_onnx(self, models_dir, auto_download=True):
        try:
            import onnxruntime as ort
        except Exception:
            return
        model_path = os.path.join(models_dir, "plate-320-int8.onnx")
        if not os.path.isfile(model_path) and auto_download:
            model_path = ensure_cached_model_file(model_path, THAI_PLATE_ONNX_URL, timeout=25)
        if not model_path or not os.path.isfile(model_path):
            return
        try:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            sess = ort.InferenceSession(model_path, opts, providers=["CPUExecutionProvider"])
            self._session = sess
            self._input_name = sess.get_inputs()[0].name
            self.backend = "thai-plate-onnx"
        except Exception:
            self._session = None
            self.backend = "opencv-plate"

    def locate(self, bgr_car_crop, conf_thresh=0.35):
        if bgr_car_crop is None or getattr(bgr_car_crop, "size", 0) == 0:
            return None, None, ""
        h, w = bgr_car_crop.shape[:2]
        if self._session is not None:
            try:
                sz = self.input_size
                scale = float(sz) / float(max(h, w, 1))
                nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
                resized = cv2.resize(bgr_car_crop, (nw, nh), interpolation=cv2.INTER_LINEAR)
                canvas = np.full((sz, sz, 3), 114, dtype=np.uint8)
                pad_x = (sz - nw) // 2
                pad_y = (sz - nh) // 2
                canvas[pad_y:pad_y + nh, pad_x:pad_x + nw] = resized
                rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
                blob = (rgb.astype(np.float32) / 255.0).transpose(2, 0, 1)[None, ...]
                with self._lock:
                    raw = self._session.run(None, {self._input_name: blob})[0]
                det = decode_yolo_plate_output(raw, w, h, pad_x, pad_y, scale, conf_thresh=conf_thresh)
                if det is not None:
                    x1, y1, x2, y2, _ = det
                    crop = bgr_car_crop[y1:y2, x1:x2]
                    if crop.size > 0:
                        return crop, (x1, y1, x2, y2), "thai-plate-onnx"
            except Exception:
                pass
        box = locate_plate_opencv(bgr_car_crop)
        if box is not None:
            x1, y1, x2, y2 = box
            crop = bgr_car_crop[y1:y2, x1:x2]
            if crop.size > 0:
                return crop, box, "opencv-plate"
        return None, None, ""

# 18 NVR6 cameras grouped into logical parking zones
HOSPITAL_ROUTE_SEQUENCE = (
    # 1) Entrance
    "FD-OD-5-8", "FD-OD-5-7",
    # 2) Ramp Up (continuous angles on the same slope)
    "FD-OD-4-6", "FD-OD-4-5", "FD-OD-4-4", "FD-OD-4-3", "FD-OD-4-2",
    # 3) Upper Ramp -> Parking Turn-In
    "FD-OD-3-2", "FD-OD-1-1",
    # 4) Inbound Parking Aisle (same aisle, different angles)
    "FD-OD-2-7", "FD-OD-2-6", "FD-OD-2-5", "FD-OD-2-4", "FD-OD-2-3",
    # 5) U-turn Corner to Outbound Side
    "FD-OD-2-2", "FD-OD-2-1",
    # 6) Outbound Parking Zone
    "FD-OD-1-8", "FD-OD-1-7", "FD-OD-1-6", "FD-OD-1-5", "FD-OD-1-4", "FD-OD-1-3",
    # 7) Ramp Down & Back-of-Building Roadside Parking
    "FD-OD-5-1", "FD-OD-5-2", "FD-OD-5-5", "FD-OD-5-6",
    # 8) Exit Loop (passes FD-OD-5-7 again, then exits FD-OD-6-2)
    "FD-OD-5-3", "FD-OD-6-2",
)
HOSPITAL_ROUTE_RANK = {cid: i for i, cid in enumerate(HOSPITAL_ROUTE_SEQUENCE)}

CAMERA_ZONE_MAP = {
    "FD-OD-1-1": "Z1",
    "FD-OD-1-3": "Z1", "FD-OD-1-4": "Z1", "FD-OD-1-5": "Z1",
    "FD-OD-1-6": "Z1", "FD-OD-1-7": "Z1", "FD-OD-1-8": "Z1",
    "FD-OD-2-1": "Z2", "FD-OD-2-2": "Z2",
    "FD-OD-2-3": "Z2", "FD-OD-2-4": "Z2", "FD-OD-2-5": "Z2",
    "FD-OD-2-6": "Z2", "FD-OD-2-7": "Z2", "FD-OD-2-8": "Z2",
    "FD-OD-3-2": "Z3",
    "FD-OD-4-2": "Z4", "FD-OD-4-3": "Z4", "FD-OD-4-4": "Z4", "FD-OD-4-5": "Z4", "FD-OD-4-6": "Z4",
    "FD-OD-5-1": "Z5", "FD-OD-5-2": "Z5", "FD-OD-5-3": "Z5",
    "FD-OD-5-5": "Z5", "FD-OD-5-6": "Z5", "FD-OD-5-7": "Z5", "FD-OD-5-8": "Z5",
    "FD-OD-6-2": "Z6",
}

CAMERA_GRAPH = {
    "Z1": {"Z1", "Z2", "Z3"},
    "Z2": {"Z2", "Z1", "Z5"},
    "Z3": {"Z3", "Z4", "Z1"},
    "Z4": {"Z4", "Z5", "Z3"},
    "Z5": {"Z5", "Z4", "Z2", "Z6"},
    "Z6": {"Z6", "Z5"},
}

ZONE_PARK_CAMS = {
    "Z1": ["FD-OD-1-8", "FD-OD-1-7", "FD-OD-1-6", "FD-OD-1-5", "FD-OD-1-4", "FD-OD-1-3"],
    "Z2": ["FD-OD-2-7", "FD-OD-2-6", "FD-OD-2-5", "FD-OD-2-4", "FD-OD-2-3", "FD-OD-2-2", "FD-OD-2-1", "FD-OD-2-8"],
    "Z3": ["FD-OD-3-2"],
    "Z4": ["FD-OD-4-6", "FD-OD-4-5", "FD-OD-4-4", "FD-OD-4-3", "FD-OD-4-2"],
    "Z5": ["FD-OD-5-1", "FD-OD-5-2", "FD-OD-5-5", "FD-OD-5-6", "FD-OD-5-3"],
    "Z6": ["FD-OD-6-2"],
}


def register_dynamic_cameras(cameras):
    """Expand CAMERA_ZONE_MAP, CAMERA_GRAPH, and ZONE_PARK_CAMS for all discovered NVR6 cameras."""
    if not cameras:
        return
    all_zones = set(CAMERA_GRAPH.keys()) | {"Z_NVR"}
    for c in cameras:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "").strip().upper()
        if not cid:
            continue
        zone_txt = str(c.get("zone") or "")
        role = str(c.get("role") or "hybrid").lower()
        m_id = re.match(r"^FD-(?:OD|IN)-(\d+)-", cid)
        m_z = re.search(r"โซน\s*(\d+)", zone_txt)
        if m_id:
            z = f"Z{m_id.group(1)}"
        elif m_z:
            z = f"Z{m_z.group(1)}"
        else:
            z = CAMERA_ZONE_MAP.get(cid, "Z_NVR")
        CAMERA_ZONE_MAP[cid] = z
        all_zones.add(z)
        if role in ("park", "hybrid"):
            plist = ZONE_PARK_CAMS.setdefault(z, [])
            if cid not in plist:
                plist.append(cid)
    CAMERA_GRAPH["Z_NVR"] = set(all_zones)
    for z in all_zones:
        CAMERA_GRAPH.setdefault(z, {z}).add(z)
        CAMERA_GRAPH[z].add("Z_NVR")


def norm_plate(raw):
    return re.sub(r"[^0-9\u0E00-\u0E7FA-Za-z]", "", str(raw or "").upper())


MAIN_ENTRANCE_CAMS = {"FD-OD-4-6", "FD-OD-1-1"}
OUTSIDE_ROAD_CAMS = {"FD-OD-5-8", "FD-OD-6-2"}
EXIT_CAMS = {"FD-OD-6-2", "FD-OD-5-3"}


def _colors_compatible(c1, c2):
    a, b = str(c1 or "").strip(), str(c2 or "").strip()
    if not a or not b or a == "ไม่ทราบ" or b == "ไม่ทราบ" or a == b:
        return True
    pair = {a, b}
    return pair in ({"ขาว", "เงิน"}, {"เทา", "เงิน"}, {"เทา", "ดำ"})


def _base_vtype(t):
    s = str(t or "")
    for cat in ("กระบะ", "SUV", "ตู้", "บัส", "บรรทุก", "เก๋ง"):
        if cat in s:
            return cat
    return ""


def _vtypes_compatible(t1, t2):
    a, b = _base_vtype(t1), _base_vtype(t2)
    if not a or not b or a == b:
        return True
    pair = {a, b}
    if pair in ({"เก๋ง", "SUV"}, {"กระบะ", "SUV"}, {"ตู้", "SUV"}, {"ตู้", "บัส"}, {"กระบะ", "บรรทุก"}):
        return True
    return False


def cameras_connected(cam_a, cam_b):
    """Returns graph adjacency score: 1.0 same cam/zone, 0.80 main entrance, 0.65 adjacent zone, 0.30 distant."""
    if not cam_a or not cam_b:
        return 0.5
    if cam_a == cam_b:
        return 1.0
    if cam_a in MAIN_ENTRANCE_CAMS or cam_b in MAIN_ENTRANCE_CAMS:
        return 0.80
    za = CAMERA_ZONE_MAP.get(cam_a, "")
    zb = CAMERA_ZONE_MAP.get(cam_b, "")
    if not za or not zb:
        return 0.5
    if za == zb:
        return 1.0
    if zb in CAMERA_GRAPH.get(za, set()):
        return 0.65
    return 0.30


def cosine_sim(v1, v2):
    """Cosine similarity clamped to [0.0, 1.0] for two equal-length float vectors."""
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    a = np.asarray(v1, dtype=np.float32)
    b = np.asarray(v2, dtype=np.float32)
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 1e-8 or nb <= 1e-8:
        return 0.0
    sim = float(np.dot(a, b) / (na * nb))
    return max(0.0, min(1.0, sim))


def _ema_vec(old_v, new_v, alpha=0.25):
    if not old_v or len(old_v) != len(new_v):
        return [round(float(x), 4) for x in new_v]
    a = np.asarray(old_v, dtype=np.float32)
    b = np.asarray(new_v, dtype=np.float32)
    m = (1.0 - alpha) * a + alpha * b
    n = float(np.linalg.norm(m))
    if n > 1e-8:
        m = m / n
    return [round(float(x), 4) for x in m.tolist()]


def _box_overlap(a, b, pad=45):
    return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])


def check_spawn_at_door(car_box, car_t0, car_stopped_sec, person_box, person_first_box, person_first_ts, pad_now=None, pad_origin=None, car_stopped_since=None, frame_wh=None, person_seen=None):
    """Strict Spawn-at-Door proof:
    Person must currently touch the car's door zone, have FIRST appeared at/inside
    the car's door zone after the car stopped/parked, not enter from a frame border,
    pass scale/ground-plane sanity, and be stepping AWAY from the car (not boarding).
    """
    if float(car_stopped_sec) < 1.0:
        return False, "car_not_parked"
    if car_stopped_since is not None and float(person_first_ts) < float(car_stopped_since) - 0.5:
        return False, "passerby_before_stop"
    if frame_wh and person_first_box:
        fw, fh = float(frame_wh[0]), float(frame_wh[1])
        px1, py1, px2, py2 = [float(v) for v in person_first_box]
        cx1, cy1, cx2, cy2 = [float(v) for v in car_box]
        m = 14.0
        if (px1 <= m and cx1 > m) or (py1 <= m and cy1 > m) or (px2 >= fw - m and cx2 < fw - m) or (py2 >= fh - m and cy2 < fh - m):
            return False, "edge_walkin_rejected"
    car_h = max(1.0, float(car_box[3]) - float(car_box[1]))
    p_h = max(1.0, float(person_box[3]) - float(person_box[1]))
    if p_h < car_h * 0.28 or p_h > car_h * 2.4:
        return False, "scale_mismatch"
    if float(person_box[3]) < float(car_box[1]) + car_h * 0.15:
        return False, "behind_car_rejected"
    car_w = max(1.0, float(car_box[2]) - float(car_box[0]))
    eff_pad_now = min(48, max(16, int(car_w * 0.28))) if pad_now is None else pad_now
    eff_pad_origin = min(30, max(10, int(car_w * 0.18))) if pad_origin is None else pad_origin
    if not _box_overlap(car_box, person_box, pad=eff_pad_now):
        return False, "not_near_car"
    if not person_first_box or not _box_overlap(car_box, person_first_box, pad=eff_pad_origin):
        return False, "passerby_rejected"
    if float(person_first_ts) < float(car_t0) - 1.5:
        return False, "passerby_rejected"
    if person_seen is not None:
        if int(person_seen) < 2:
            return False, "wait_motion_proof"
        car_cx = (float(car_box[0]) + float(car_box[2])) * 0.5
        car_cy = (float(car_box[1]) + float(car_box[3])) * 0.5
        p_fx = (float(person_first_box[0]) + float(person_first_box[2])) * 0.5
        p_fy = (float(person_first_box[1]) + float(person_first_box[3])) * 0.5
        p_nx = (float(person_box[0]) + float(person_box[2])) * 0.5
        p_ny = (float(person_box[1]) + float(person_box[3])) * 0.5
        d_first = math.hypot(p_fx - car_cx, p_fy - car_cy)
        d_now = math.hypot(p_nx - car_cx, p_ny - car_cy)
        if d_now < d_first - 4.0:
            return False, "boarding_car_rejected"
        if d_now < d_first + 1.5:
            return False, "not_exiting_away"
    return True, "spawn_at_door_parked"


def extract_outfit_thai(frame, pbox, detect_color_fn):
    """Extract upper shirt + lower pants Thai color description from a person bounding box."""
    if frame is None or frame.size == 0 or not pbox:
        return ""
    fh, fw = frame.shape[:2]
    px1, py1, px2, py2 = [int(v) for v in pbox]
    ph = max(1, py2 - py1)
    pw = max(1, px2 - px1)
    ux1 = max(0, px1 + int(pw * 0.20))
    ux2 = min(fw, px1 + int(pw * 0.80))

    top_y1 = max(0, py1 + int(ph * 0.15))
    top_y2 = min(fh, py1 + int(ph * 0.52))
    bot_y1 = max(0, py1 + int(ph * 0.52))
    bot_y2 = min(fh, py1 + int(ph * 0.88))

    shirt = detect_color_fn(frame[top_y1:top_y2, ux1:ux2]) if top_y2 > top_y1 and ux2 > ux1 else ""
    pants = detect_color_fn(frame[bot_y1:bot_y2, ux1:ux2]) if bot_y2 > bot_y1 and ux2 > ux1 else ""
    parts = []
    if shirt:
        parts.append(f"เสื้อสี{shirt}")
    if pants:
        parts.append(f"กางเกงสี{pants}")
    return " · ".join(parts)


class ReIDEmbedder:
    """Free 0-token visual Re-ID embedder:
    Tier 1: OSNet-AIN vehicle-reid-0001 (ONNX CPU, specialized for vehicles across cameras)
    Tier 2: torchvision MobileNetV3-Small (pretrained, ~10MB)
    Tier 3: 3-band OpenCV HSV+LAB color-spatial histogram (offline zero-dep fallback)
    """

    def __init__(self, use_deep=True, models_dir="", auto_download=True):
        self._lock = threading.Lock()
        self.backend = "opencv-hsv-lab"
        self._onnx_sess = None
        self._onnx_input_name = ""
        self._onnx_hw = (256, 128)
        self._torch = None
        self._model = None
        self._device = "cpu"
        self._mean = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(3, 1, 1)
        self._std = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(3, 1, 1)
        if use_deep:
            if models_dir:
                self._try_load_onnx_vehicle_reid(models_dir, auto_download=auto_download)
            if self.backend == "opencv-hsv-lab":
                self._try_load_mobilenet()

    def _try_load_onnx_vehicle_reid(self, models_dir, auto_download=True):
        try:
            import onnxruntime as ort
        except Exception:
            return
        model_path = os.path.join(models_dir, "osnet_ain_x1_0_vehicle_reid.onnx")
        if not os.path.isfile(model_path) and auto_download:
            model_path = ensure_cached_model_file(model_path, VEHICLE_REID_ONNX_URL, timeout=25)
        if not model_path or not os.path.isfile(model_path):
            return
        try:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            sess = ort.InferenceSession(model_path, opts, providers=["CPUExecutionProvider"])
            inp = sess.get_inputs()[0]
            shape = inp.shape
            ih = int(shape[2]) if len(shape) >= 4 and isinstance(shape[2], int) and shape[2] > 0 else 256
            iw = int(shape[3]) if len(shape) >= 4 and isinstance(shape[3], int) and shape[3] > 0 else 128
            self._onnx_sess = sess
            self._onnx_input_name = inp.name
            self._onnx_hw = (ih, iw)
            self.backend = "onnx-vehicle-reid"
        except Exception:
            self._onnx_sess = None

    def _try_load_mobilenet(self):
        try:
            import torch
            import torchvision.models as tv_models
            weights = tv_models.MobileNet_V3_Small_Weights.DEFAULT
            net = tv_models.mobilenet_v3_small(weights=weights)
            net.classifier = torch.nn.Identity()
            net.eval()
            device = "cuda" if torch.cuda.is_available() else "cpu"
            net.to(device)
            self._torch = torch
            self._model = net
            self._device = device
            self._mean = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(3, 1, 1)
            self._std = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(3, 1, 1)
            self.backend = "mobilenetv3"
        except Exception:
            self.backend = "opencv-hsv-lab"
            self._model = None

    def _embed_opencv(self, bgr_crop):
        img = cv2.resize(bgr_crop, (64, 96), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
        feats = []
        band_h = 32
        for i in range(3):
            y1, y2 = i * band_h, (i + 1) * band_h
            bhsv = hsv[y1:y2, :]
            blab = lab[y1:y2, :]
            # Mask out low-saturation pixels when histogramming Hue so white/silver/black cars don't jitter across Hue bins
            sat_mask = cv2.inRange(bhsv[:, :, 1], 30, 255)
            h_hist = cv2.calcHist([bhsv], [0], sat_mask, [16], [0, 180]).flatten()
            s_hist = cv2.calcHist([bhsv], [1], None, [8], [0, 256]).flatten()
            l_hist = cv2.calcHist([blab], [0], None, [8], [0, 256]).flatten()
            for hist in (h_hist, s_hist, l_hist):
                total = float(hist.sum())
                if total > 1e-6:
                    hist = hist / total
                feats.append(hist)
        vec = np.concatenate(feats).astype(np.float32)
        norm = float(np.linalg.norm(vec))
        if norm > 1e-8:
            vec = vec / norm
        return [round(float(x), 4) for x in vec.tolist()]

    def embed(self, bgr_crop):
        if bgr_crop is None or getattr(bgr_crop, "size", 0) == 0:
            return []
        if bgr_crop.shape[0] < 8 or bgr_crop.shape[1] < 8:
            return []
        if self._onnx_sess is not None:
            try:
                ih, iw = self._onnx_hw
                rgb = cv2.cvtColor(cv2.resize(bgr_crop, (iw, ih), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
                arr = rgb.astype(np.float32).transpose(2, 0, 1) / 255.0
                arr = (arr - self._mean) / self._std
                with self._lock:
                    out = self._onnx_sess.run(None, {self._onnx_input_name: arr[None, ...]})[0]
                vec = np.asarray(out, dtype=np.float32).reshape(-1)
                norm = float(np.linalg.norm(vec))
                if norm > 1e-8:
                    vec = vec / norm
                return [round(float(x), 4) for x in vec.tolist()]
            except Exception:
                pass
        if self._model is not None and self._torch is not None:
            try:
                rgb = cv2.cvtColor(cv2.resize(bgr_crop, (160, 160), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
                arr = rgb.astype(np.float32).transpose(2, 0, 1) / 255.0
                arr = (arr - self._mean) / self._std
                with self._lock, self._torch.no_grad():
                    t = self._torch.from_numpy(arr).unsqueeze(0).to(self._device)
                    out = self._model(t).squeeze(0).detach().cpu().numpy().astype(np.float32)
                norm = float(np.linalg.norm(out))
                if norm > 1e-8:
                    out = out / norm
                return [round(float(x), 4) for x in out.tolist()]
            except Exception:
                pass
        return self._embed_opencv(bgr_crop)


class VehicleMemoryDB:
    """Persistent SQLite memory for vehicles & their regular drivers (0-token, stdlib sqlite3)."""

    def __init__(self, db_path, backend="opencv-hsv-lab"):
        self.db_path = db_path
        self.backend = backend
        self._lock = threading.Lock()
        parent_dir = os.path.dirname(os.path.abspath(db_path)) if db_path and db_path != ":memory:" else ""
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS known_vehicles (
                    vehicle_key TEXT PRIMARY KEY,
                    plate TEXT DEFAULT '',
                    vehicle_type TEXT DEFAULT '',
                    vehicle_color TEXT DEFAULT '',
                    car_emb TEXT DEFAULT '[]',
                    driver_emb TEXT DEFAULT '[]',
                    driver_outfit TEXT DEFAULT '',
                    visit_count INTEGER DEFAULT 1,
                    last_cam TEXT DEFAULT '',
                    last_zone TEXT DEFAULT '',
                    last_seen_ts REAL DEFAULT 0,
                    last_route TEXT DEFAULT '[]'
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vehicle_sightings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL,
                    vehicle_key TEXT,
                    cam_id TEXT,
                    role TEXT,
                    match_score INTEGER DEFAULT 0,
                    driver_match TEXT DEFAULT ''
                )
            """)
            self._conn.commit()

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def count_vehicles(self):
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM known_vehicles").fetchone()
            return int(row[0]) if row else 0

    def _make_key(self, plate, car_emb, ev_ts):
        np_str = norm_plate(plate)
        if np_str:
            return "P_" + np_str
        sig = ",".join(f"{x:.2f}" for x in (car_emb or [])[:16]) + f"_{int(ev_ts)}"
        return "R_" + hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]

    def remember_vehicle(self, plate, v_type, v_color, car_emb, cam_id, zone, route, ev_ts, matched_key="", role="", match_score=0):
        with self._lock:
            key = matched_key or self._make_key(plate, car_emb, ev_ts)
            row = self._conn.execute(
                "SELECT plate, vehicle_type, vehicle_color, car_emb, visit_count, last_seen_ts FROM known_vehicles WHERE vehicle_key = ?",
                (key,),
            ).fetchone()
            route_json = json.dumps(list(route or []), ensure_ascii=False)
            if row:
                old_plate, old_type, old_color, old_emb_j, old_visits, old_ts = row
                final_plate = plate or old_plate or ""
                final_type = v_type or old_type or ""
                final_color = v_color or old_color or ""
                try:
                    old_emb = json.loads(old_emb_j or "[]")
                except Exception:
                    old_emb = []
                merged_emb = _ema_vec(old_emb, car_emb, alpha=0.25) if car_emb else old_emb
                # Increment visit_count only if returning after >180s gap
                visits = int(old_visits or 1) + (1 if (ev_ts - float(old_ts or 0)) > 180.0 else 0)
                self._conn.execute(
                    """UPDATE known_vehicles
                       SET plate=?, vehicle_type=?, vehicle_color=?, car_emb=?, visit_count=?,
                           last_cam=?, last_zone=?, last_seen_ts=?, last_route=?
                       WHERE vehicle_key=?""",
                    (final_plate, final_type, final_color, json.dumps(merged_emb), visits, cam_id, zone, float(ev_ts), route_json, key),
                )
            else:
                visits = 1
                self._conn.execute(
                    """INSERT INTO known_vehicles
                       (vehicle_key, plate, vehicle_type, vehicle_color, car_emb, visit_count, last_cam, last_zone, last_seen_ts, last_route)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (key, plate or "", v_type or "", v_color or "", json.dumps(car_emb or []), visits, cam_id, zone, float(ev_ts), route_json),
                )
            self._conn.execute(
                "INSERT INTO vehicle_sightings (ts, vehicle_key, cam_id, role, match_score) VALUES (?, ?, ?, ?, ?)",
                (float(ev_ts), key, cam_id, role or "", int(match_score or 0)),
            )
            self._conn.commit()
            return key, visits

    def search_memory(self, car_emb, v_type="", v_color="", min_sim=0.72):
        if not car_emb:
            return None
        with self._lock:
            rows = self._conn.execute(
                "SELECT vehicle_key, plate, vehicle_type, vehicle_color, car_emb, visit_count FROM known_vehicles ORDER BY last_seen_ts DESC LIMIT 400"
            ).fetchall()
        best = None
        best_score = min_sim
        for key, plate, r_type, r_color, emb_j, visits in rows:
            try:
                emb = json.loads(emb_j or "[]")
            except Exception:
                continue
            sim = cosine_sim(car_emb, emb)
            if sim < min_sim:
                continue
            bonus = 0.0
            if v_type and r_type and v_type == r_type:
                bonus += 0.05
            if v_color and r_color and v_color == r_color:
                bonus += 0.05
            score = min(1.0, sim + bonus)
            if score >= best_score:
                best_score = score
                best = {
                    "vehicle_key": key,
                    "plate": plate or "",
                    "vehicle_type": r_type or "",
                    "vehicle_color": r_color or "",
                    "visit_count": int(visits or 1),
                    "sim": round(sim, 3),
                }
        return best

    def verify_driver_owner(self, vehicle_key, driver_emb, driver_outfit=""):
        """Compare exiting person against stored regular driver of this vehicle."""
        if not vehicle_key:
            return "first_record", "บันทึกผู้ขับครั้งแรกของรถคันนี้", 100
        thresh = 0.68 if self.backend == "onnx-vehicle-reid" else (0.72 if self.backend == "mobilenetv3" else 0.78)
        with self._lock:
            row = self._conn.execute(
                "SELECT driver_emb, driver_outfit FROM known_vehicles WHERE vehicle_key = ?",
                (vehicle_key,),
            ).fetchone()
            if not row:
                return "first_record", "บันทึกผู้ขับครั้งแรกของรถคันนี้", 100
            old_emb_j, old_outfit = row
            try:
                old_emb = json.loads(old_emb_j or "[]")
            except Exception:
                old_emb = []
            if not old_emb:
                if driver_emb:
                    self._conn.execute(
                        "UPDATE known_vehicles SET driver_emb=?, driver_outfit=? WHERE vehicle_key=?",
                        (json.dumps(driver_emb), driver_outfit or "", vehicle_key),
                    )
                    self._conn.commit()
                return "first_record", "บันทึกผู้ขับครั้งแรกของรถคันนี้", 100

            sim = cosine_sim(old_emb, driver_emb) if driver_emb else 0.0
            # Small bonus if exact same upper/lower outfit description
            if driver_outfit and old_outfit and driver_outfit == old_outfit:
                sim = min(1.0, sim + 0.06)
            pct = int(round(sim * 100))
            if sim >= thresh:
                merged = _ema_vec(old_emb, driver_emb, alpha=0.20)
                self._conn.execute(
                    "UPDATE known_vehicles SET driver_emb=?, driver_outfit=? WHERE vehicle_key=?",
                    (json.dumps(merged), driver_outfit or old_outfit or "", vehicle_key),
                )
                self._conn.commit()
                return "matched_owner", f"ตรงผู้ขับเดิม {pct}%", pct
            return "new_driver", f"ผู้ขับลักษณะต่างจากเดิม ({pct}%)", pct

    def export_snapshot(self, limit=2000):
        lim = max(1, min(10000, int(limit or 2000)))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT vehicle_key, plate, vehicle_type, vehicle_color, car_emb, driver_emb,
                       driver_outfit, visit_count, last_cam, last_zone, last_seen_ts, last_route
                FROM known_vehicles
                ORDER BY last_seen_ts DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        vehicles = []
        for r in rows:
            vehicles.append({
                "vehicle_key": r[0] or "",
                "plate": r[1] or "",
                "vehicle_type": r[2] or "",
                "vehicle_color": r[3] or "",
                "car_emb": r[4] or "[]",
                "driver_emb": r[5] or "[]",
                "driver_outfit": r[6] or "",
                "visit_count": int(r[7] or 1),
                "last_cam": r[8] or "",
                "last_zone": r[9] or "",
                "last_seen_ts": float(r[10] or 0.0),
                "last_route": r[11] or "[]",
            })
        return {"vehicles": vehicles}

    def import_snapshot(self, payload):
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            items = payload.get("vehicles") if isinstance(payload.get("vehicles"), list) else []
        else:
            return {"imported": 0, "merged": 0, "total": self.count_vehicles()}

        def _non_empty_emb(val):
            s = val if isinstance(val, str) else json.dumps(val if isinstance(val, list) else [])
            s = (s or "[]").strip()
            return s if s not in ("", "[]", "null") else ""

        imported = 0
        merged = 0
        with self._lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                vkey = str(item.get("vehicle_key") or "").strip()[:80]
                if not vkey:
                    continue
                in_plate = str(item.get("plate") or "").strip()[:40]
                in_type = str(item.get("vehicle_type") or "").strip()[:40]
                in_color = str(item.get("vehicle_color") or "").strip()[:40]
                in_car_emb = _non_empty_emb(item.get("car_emb"))
                in_drv_emb = _non_empty_emb(item.get("driver_emb"))
                in_outfit = str(item.get("driver_outfit") or "").strip()[:120]
                try:
                    in_visits = max(1, int(item.get("visit_count") or 1))
                except (TypeError, ValueError):
                    in_visits = 1
                in_cam = str(item.get("last_cam") or "").strip()[:32]
                in_zone = str(item.get("last_zone") or "").strip()[:32]
                try:
                    in_ts = float(item.get("last_seen_ts") or 0.0)
                except (TypeError, ValueError):
                    in_ts = 0.0
                raw_route = item.get("last_route")
                in_route = raw_route if isinstance(raw_route, str) else json.dumps(raw_route if isinstance(raw_route, list) else [], ensure_ascii=False)
                if not in_route:
                    in_route = "[]"

                row = self._conn.execute(
                    """
                    SELECT plate, vehicle_type, vehicle_color, car_emb, driver_emb,
                           driver_outfit, visit_count, last_cam, last_zone, last_seen_ts, last_route
                    FROM known_vehicles WHERE vehicle_key = ?
                    """,
                    (vkey,),
                ).fetchone()
                if not row:
                    self._conn.execute(
                        """
                        INSERT INTO known_vehicles (
                            vehicle_key, plate, vehicle_type, vehicle_color, car_emb, driver_emb,
                            driver_outfit, visit_count, last_cam, last_zone, last_seen_ts, last_route
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            vkey, in_plate, in_type, in_color, in_car_emb or "[]", in_drv_emb or "[]",
                            in_outfit, in_visits, in_cam, in_zone, in_ts, in_route,
                        ),
                    )
                    imported += 1
                else:
                    (old_plate, old_type, old_color, old_car_emb, old_drv_emb,
                     old_outfit, old_visits, old_cam, old_zone, old_ts, old_route) = row
                    old_ts_f = float(old_ts or 0.0)
                    newer = in_ts >= old_ts_f
                    final_plate = in_plate if (newer and in_plate) else (old_plate or in_plate or "")
                    final_type = in_type if (newer and in_type) else (old_type or in_type or "")
                    final_color = in_color if (newer and in_color) else (old_color or in_color or "")
                    final_car_emb = in_car_emb if (newer and in_car_emb) else (_non_empty_emb(old_car_emb) or in_car_emb or "[]")
                    final_drv_emb = in_drv_emb if (newer and in_drv_emb) else (_non_empty_emb(old_drv_emb) or in_drv_emb or "[]")
                    final_outfit = in_outfit if (newer and in_outfit) else (old_outfit or in_outfit or "")
                    final_visits = max(int(old_visits or 1), in_visits)
                    final_cam = in_cam if newer else (old_cam or in_cam or "")
                    final_zone = in_zone if newer else (old_zone or in_zone or "")
                    final_ts = max(old_ts_f, in_ts)
                    final_route = in_route if newer else (old_route or in_route or "[]")
                    self._conn.execute(
                        """
                        UPDATE known_vehicles
                        SET plate=?, vehicle_type=?, vehicle_color=?, car_emb=?, driver_emb=?,
                            driver_outfit=?, visit_count=?, last_cam=?, last_zone=?, last_seen_ts=?, last_route=?
                        WHERE vehicle_key=?
                        """,
                        (
                            final_plate, final_type, final_color, final_car_emb, final_drv_emb,
                            final_outfit, final_visits, final_cam, final_zone, final_ts, final_route, vkey,
                        ),
                    )
                    merged += 1
            self._conn.commit()
        return {"imported": imported, "merged": merged, "total": self.count_vehicles()}


class CooperativeMesh:
    """Shared real-time 18-camera relay bus connecting entry, corridor, and parking cameras."""

    def __init__(self, db_path, use_deep=True, models_dir=""):
        if not models_dir and db_path and db_path != ":memory:":
            models_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), "models")
        self.embedder = ReIDEmbedder(use_deep=use_deep, models_dir=models_dir)
        self.memory_db = VehicleMemoryDB(db_path, backend=self.embedder.backend)
        self._lock = threading.Lock()
        self.active_journeys = {}  # vehicle_key -> dict
        self.zone_alerts = {}      # "Z1"|"Z2"|"Z5" -> wall_ts

    def _prune(self, now_ts):
        expired = [k for k, j in self.active_journeys.items() if (now_ts - float(j.get("last_ts", 0))) > 240.0]
        for k in expired:
            self.active_journeys.pop(k, None)
        if len(self.active_journeys) > 120:
            oldest = sorted(self.active_journeys.items(), key=lambda kv: kv[1].get("last_ts", 0))
            for k, _ in oldest[: len(self.active_journeys) - 120]:
                self.active_journeys.pop(k, None)

    def report_vehicle(self, cam_id, zone, role, ev_ts, plate, conf, v_type, v_color, car_crop, car_b64="", car_path=""):
        car_emb = self.embedder.embed(car_crop)
        p_norm = norm_plate(plate)
        now_wall = time.time()

        with self._lock:
            self._prune(ev_ts)
            best_key = ""
            best_score = 0.0
            best_reason = ""

            # 1) Exact plate match in active journeys
            if p_norm:
                for k, j in self.active_journeys.items():
                    if j.get("plate_norm") and j["plate_norm"] == p_norm and 0 <= (ev_ts - j["last_ts"]) <= 240.0:
                        best_key = k
                        best_score = 0.98
                        best_reason = "ตรงเลขทะเบียนข้ามกล้อง"
                        break

            # 2) Visual Re-ID + Camera Graph + Vehicle Type/Color match across active journeys
            if not best_key and car_emb:
                for k, j in self.active_journeys.items():
                    if j.get("state") == "exited_no_park":
                        continue
                    dt = ev_ts - float(j.get("last_ts", 0))
                    if dt < -5.0 or dt > 240.0:
                        continue
                    emb_sim = cosine_sim(car_emb, j.get("car_emb") or [])
                    if emb_sim < 0.68:
                        continue
                    if not _colors_compatible(v_color, j.get("v_color", "")) or not _vtypes_compatible(v_type, j.get("v_type", "")):
                        continue
                    last_cam = j.get("last_cam", "")
                    g_bonus = cameras_connected(last_cam, cam_id)
                    if last_cam in HOSPITAL_ROUTE_RANK and cam_id in HOSPITAL_ROUTE_RANK and HOSPITAL_ROUTE_RANK[cam_id] < HOSPITAL_ROUTE_RANK[last_cam]:
                        g_bonus *= 0.70
                    t_bonus = 1.0 if (v_type and j.get("v_type") and v_type == j["v_type"]) else 0.4
                    c_bonus = 1.0 if (v_color and j.get("v_color") and v_color == j["v_color"]) else 0.3
                    score = 0.50 * emb_sim + 0.25 * g_bonus + 0.15 * t_bonus + 0.10 * c_bonus
                    if score >= 0.70 and score > best_score:
                        best_key = k
                        best_score = score
                        best_reason = f"Re-ID ภาพรถ {int(round(emb_sim * 100))}% + ผังกล้องต่อเนื่อง"

            # 3) Fallback: recall returning vehicle from SQLite persistent memory if OCR missed plate
            recalled = None
            if not best_key and not p_norm and car_emb:
                recalled = self.memory_db.search_memory(car_emb, v_type=v_type, v_color=v_color, min_sim=0.72)
                if recalled and _colors_compatible(v_color, recalled.get("vehicle_color", "")) and _vtypes_compatible(v_type, recalled.get("vehicle_type", "")):
                    best_key = recalled["vehicle_key"]
                    best_score = recalled["sim"]
                    best_reason = f"จำรถเดิมจากความจำ AI ({int(round(recalled['sim'] * 100))}%)"
                else:
                    recalled = None

            match_pct = int(round(best_score * 100)) if best_score > 0 else 0

            if best_key and best_key in self.active_journeys:
                j = self.active_journeys[best_key]
                route = list(j["route"])
                if not route or route[-1] != cam_id:
                    route.append(cam_id)
                j["route"] = route[-12:]
                j["last_cam"] = cam_id
                j["zone"] = zone or j["zone"]
                j["last_ts"] = float(ev_ts)
                j["updated_wall"] = now_wall
                if car_emb:
                    j["car_emb"] = _ema_vec(j.get("car_emb") or [], car_emb, alpha=0.30)
                if plate and (not j["plate"] or int(conf or 0) > int(j["conf"] or 0)):
                    j["plate"] = plate
                    j["plate_norm"] = p_norm
                    j["conf"] = int(conf or 0)
                    if car_b64:
                        j["car_b64"] = car_b64
                        j["car_path"] = car_path
                if v_type and not j["v_type"]:
                    j["v_type"] = v_type
                if v_color and not j["v_color"]:
                    j["v_color"] = v_color
                j["match_score"] = max(int(j.get("match_score") or 0), match_pct)
                if best_reason:
                    j["match_reason"] = best_reason
                if cam_id in EXIT_CAMS and j.get("state") != "exited_driver":
                    j["state"] = "exited_no_park"
                else:
                    j["state"] = "parked" if role == "park" else "tracking"
                vkey, visits = self.memory_db.remember_vehicle(
                    j["plate"], j["v_type"], j["v_color"], j["car_emb"],
                    cam_id, j["zone"], j["route"], ev_ts, matched_key=best_key, role=role, match_score=j["match_score"],
                )
                j["visit_count"] = visits
                result = dict(j)
            else:
                final_plate = plate or (recalled["plate"] if recalled else "")
                final_type = v_type or (recalled["vehicle_type"] if recalled else "")
                final_color = v_color or (recalled["vehicle_color"] if recalled else "")
                route = [cam_id]
                vkey, visits = self.memory_db.remember_vehicle(
                    final_plate, final_type, final_color, car_emb,
                    cam_id, zone, route, ev_ts, matched_key=best_key, role=role, match_score=match_pct,
                )
                j = {
                    "vehicle_key": vkey,
                    "plate": final_plate,
                    "plate_norm": norm_plate(final_plate),
                    "conf": int(conf or 0),
                    "v_type": final_type,
                    "v_color": final_color,
                    "car_emb": car_emb,
                    "entry_cam": cam_id,
                    "last_cam": cam_id,
                    "zone": zone,
                    "car_b64": car_b64,
                    "car_path": car_path,
                    "route": route,
                    "match_score": match_pct,
                    "match_reason": best_reason,
                    "visit_count": visits,
                    "last_ts": float(ev_ts),
                    "updated_wall": now_wall,
                    "state": "parked" if role == "park" else "entry",
                }
                self.active_journeys[vkey] = j
                result = dict(j)

            # Trigger zone relay alert so parking cameras in this zone activate immediately
            zk = CAMERA_ZONE_MAP.get(cam_id)
            if zk and role in ("plate", "hybrid"):
                self.zone_alerts[zk] = now_wall

        return result

    def mark_driver_exited(self, vehicle_key, park_cam):
        with self._lock:
            j = self.active_journeys.get(vehicle_key)
            if j:
                if park_cam and (not j["route"] or j["route"][-1] != park_cam):
                    j["route"].append(park_cam)
                j["last_cam"] = park_cam or j["last_cam"]
                j["state"] = "exited"
                j["updated_wall"] = time.time()

    def get_live_summary(self, limit=6):
        now_wall = time.time()
        with self._lock:
            items = [j for j in self.active_journeys.values() if (now_wall - float(j.get("updated_wall", 0))) <= 180.0]
            items.sort(key=lambda j: float(j.get("updated_wall", 0)), reverse=True)
            out = []
            for j in items[:limit]:
                out.append({
                    "vehicleKey": j["vehicle_key"],
                    "plate": j["plate"] or "กำลังติดตาม",
                    "vehicleType": j["v_type"],
                    "vehicleColor": j["v_color"],
                    "lastCam": j["last_cam"],
                    "zone": j["zone"],
                    "route": list(j["route"]),
                    "matchScore": int(j.get("match_score") or 0),
                    "visitCount": int(j.get("visit_count") or 1),
                    "state": j.get("state", "tracking"),
                    "updatedAt": int(float(j.get("updated_wall", now_wall)) * 1000),
                })
            return out

    def record_alert(self, cam_id):
        zk = CAMERA_ZONE_MAP.get(str(cam_id or "").strip().upper())
        if zk:
            with self._lock:
                self.zone_alerts[zk] = time.time()

    def pick_priority_batch(self, selected_cams, batch_size=3, cursor=0):
        """Cooperative scheduler: prioritizes parking cameras of recently alerted zones alongside entry/hybrid cams."""
        if not selected_cams:
            return [], 0
        now_wall = time.time()
        with self._lock:
            hot_zones = [zk for zk, ts in self.zone_alerts.items() if (now_wall - ts) <= 90.0]
        by_id = {c["id"]: c for c in selected_cams}
        priority_ids = []
        for zk in hot_zones:
            for cid in ZONE_PARK_CAMS.get(zk, []):
                if cid in by_id and cid not in priority_ids:
                    priority_ids.append(cid)

        # Always keep at least 1 entry/hybrid watch cam in the batch when available
        entry_cams = [c for c in selected_cams if c.get("role") in ("plate", "hybrid")]
        picked = []
        picked_ids = set()

        if priority_ids:
            # Take up to (batch_size - 1) alerted parking cams + 1 rotating entry/hybrid cam
            park_slots = max(1, batch_size - 1) if entry_cams and batch_size > 1 else batch_size
            start = cursor % len(priority_ids)
            for i in range(min(park_slots, len(priority_ids))):
                cid = priority_ids[(start + i) % len(priority_ids)]
                picked.append(by_id[cid])
                picked_ids.add(cid)
            if entry_cams and len(picked) < batch_size:
                ec = entry_cams[cursor % len(entry_cams)]
                if ec["id"] not in picked_ids:
                    picked.append(ec)
                    picked_ids.add(ec["id"])
        else:
            # No active alert: prioritize entry/hybrid cams, then rotate parking cams
            ordered = entry_cams + [c for c in selected_cams if c.get("role") not in ("plate", "hybrid")]
            start = cursor % len(ordered)
            for i in range(min(batch_size, len(ordered))):
                c = ordered[(start + i) % len(ordered)]
                if c["id"] not in picked_ids:
                    picked.append(c)
                    picked_ids.add(c["id"])

        return picked, cursor + 1


class AdaptiveSpeedController:
    """AI-driven adaptive playback speed controller (pure stdlib, 0 deps).
    Cruises at x2 -> x4 -> x8 -> x16 during empty stretches, brakes immediately
    to x1 on vehicle/person detection, holds x1 briefly for exiting drivers,
    and triggers a 12s auto-rewind (with cooldown) when a target appears during >=x8 fast-forward.
    """

    VALID_SPEED_MODES = ("auto", "1", "2", "4", "8", "16")

    def __init__(self, base_step_sec=0.6, speed_mode="auto", hold_sec=8.0, rewind_sec=12.0, rewind_cooldown_sec=30.0):
        self.base_step_sec = max(0.2, float(base_step_sec or 0.6))
        self.hold_sec = max(0.0, float(hold_sec))
        self.rewind_sec = max(0.0, float(rewind_sec))
        self.rewind_cooldown_sec = max(1.0, float(rewind_cooldown_sec))
        self.mode = "auto"
        self.max_speed = 16
        self.current_speed = 1
        self.empty_sec = 0.0
        self.hold_until_ts = 0.0
        self.last_rewind_clip_ts = -1e9
        self.set_mode(speed_mode)

    def set_mode(self, speed_mode):
        m = str(speed_mode or "auto").strip().lower()
        if m not in self.VALID_SPEED_MODES:
            m = "auto"
        self.mode = m
        if m != "auto":
            self.current_speed = min(int(m), self.max_speed)
        return self.mode

    def set_speed_cap(self, max_speed):
        try:
            v = int(max_speed)
        except Exception:
            v = 16
        cap = 16
        for allowed in (1, 2, 4, 8, 16):
            if v <= allowed:
                cap = allowed
                break
        self.max_speed = cap
        self.current_speed = min(self.current_speed, self.max_speed)
        return self.max_speed

    def step_sec(self):
        return round(self.base_step_sec * self.current_speed, 2)

    def observe(self, clip_ts, cars_count, persons_count, mission="plate_person", dt_sec=0.0):
        clip_ts = float(clip_ts)
        cars = max(0, int(cars_count or 0))
        persons = max(0, int(persons_count or 0))
        prev_speed = self.current_speed
        target_found = (persons > 0) if mission == "person_only" else (cars > 0)

        if mission == "plate_person" and persons > 0 and clip_ts < self.hold_until_ts:
            self.hold_until_ts = max(self.hold_until_ts, clip_ts + 4.0)

        rewind_to_ts = None
        if self.mode != "auto":
            raw_spd = int(self.mode)
            self.current_speed = min(raw_spd, self.max_speed)
            action = "manual"
            cap_note = f" (จำกัด CPU ≤x{self.max_speed})" if self.current_speed < raw_spd else ""
            reason = f"⚡ โหมดกำหนดเอง x{self.current_speed}{cap_note}"
        elif target_found:
            self.empty_sec = 0.0
            self.hold_until_ts = clip_ts + self.hold_sec
            self.current_speed = 1
            if prev_speed >= 8 and self.rewind_sec > 0 and (clip_ts - self.last_rewind_clip_ts) >= self.rewind_cooldown_sec:
                self.last_rewind_clip_ts = clip_ts
                rewind_to_ts = clip_ts - self.rewind_sec
                action = "rewind_slow"
                if mission == "person_only":
                    reason = f"🚶 พบบุคคล {persons} คนขณะกรอ x{prev_speed} → ย้อนกลับ {int(self.rewind_sec)} วิ ชะลอ x1"
                else:
                    reason = f"🚗 พบรถ {cars} คันขณะกรอ x{prev_speed} → ย้อนกลับ {int(self.rewind_sec)} วิ ชะลอ x1 อ่านป้าย"
            else:
                action = "slow_down" if prev_speed > 1 else "inspect"
                if mission == "person_only":
                    reason = f"🚶 พบบุคคล {persons} คน → ชะลอ x1 ตรวจละเอียด"
                else:
                    reason = f"🚗 พบรถ {cars} คัน → ชะลอ x1 ตรวจละเอียด"
        else:
            if clip_ts < self.hold_until_ts:
                self.current_speed = 1
                action = "hold"
                reason = "👀 รอตรวจคนลงจากรถ/รถจอดนิ่ง (คง x1)"
            else:
                self.empty_sec += max(0.0, float(dt_sec))
                if self.empty_sec >= 90.0:
                    next_spd = 16
                elif self.empty_sec >= 45.0:
                    next_spd = 8
                elif self.empty_sec >= 20.0:
                    next_spd = 4
                elif self.empty_sec >= 8.0:
                    next_spd = 2
                else:
                    next_spd = 1
                capped_spd = min(next_spd, self.max_speed)
                self.current_speed = capped_spd
                action = "speed_up" if capped_spd > prev_speed else "cruise"
                cap_note = f" (จำกัด CPU ≤x{self.max_speed})" if capped_spd < next_spd else ""
                reason = f"⚡ ลานว่าง {int(self.empty_sec)} วิ → AI กรอ x{capped_spd}{cap_note}" if capped_spd > 1 else "🔍 สแกนปกติ x1"

        return {
            "speed": self.current_speed,
            "prevSpeed": prev_speed,
            "changed": (self.current_speed != prev_speed) or (rewind_to_ts is not None),
            "stepSec": self.step_sec(),
            "rewindToTs": rewind_to_ts,
            "action": action,
            "reason": reason,
        }


class VehicleHuntQueue:
    """Entry-stakeout queue for targeted one-by-one vehicle hunting across 18 cameras.
    Records every distinct vehicle seen on entry/plate/hybrid cameras (including >=2-car convoys),
    then builds tight per-vehicle parking windows [entry_ts - 5s, entry_ts + 180s] scoped to the
    vehicle's zone so Stage 2 rewinds/jumps one car at a time instead of scanning empty hours.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._items = []
        self._next_id = 1

    def add_sighting(self, plate, entry_cam, ts, vehicle_key="", v_type="", v_color=""):
        p_str = str(plate or "").strip()
        pnorm = norm_plate(p_str)
        ecam = str(entry_cam or "").strip().upper()
        vkey = str(vehicle_key or "").strip()
        ts_f = float(ts)
        with self._lock:
            for item in reversed(self._items):
                if item["entryCam"] == ecam and abs(ts_f - item["entryTs"]) <= 25.0:
                    same_plate = bool(pnorm and item["plateNorm"] and (pnorm == item["plateNorm"]))
                    same_vkey = bool(vkey and item["vehicleKey"] and (vkey == item["vehicleKey"]))
                    if same_plate or same_vkey:
                        if p_str and not item["plateNorm"]:
                            item["plate"] = p_str
                            item["plateNorm"] = pnorm
                        if v_type and not item["vType"]:
                            item["vType"] = str(v_type)
                        if v_color and not item["vColor"]:
                            item["vColor"] = str(v_color)
                        return dict(item)
            hid = f"hunt_{self._next_id}"
            self._next_id += 1
            entry = {
                "id": hid,
                "plate": p_str or f"รถ#{self._next_id - 1}",
                "plateNorm": pnorm,
                "vehicleKey": vkey,
                "entryCam": ecam,
                "zone": CAMERA_ZONE_MAP.get(ecam, ""),
                "entryTs": ts_f,
                "vType": str(v_type or ""),
                "vColor": str(v_color or ""),
                "status": "queued",
                "parkCam": "",
            }
            self._items.append(entry)
            return dict(entry)

    def build_hunt_plan(self, stage2_cams, clip_start_ts, clip_end_ts, lead_sec=5.0, follow_sec=180.0, target_plate="", topology_weights=None):
        t_norm = norm_plate(target_plate)
        s2_list = list(stage2_cams or [])
        s2_by_id = {c["id"]: c for c in s2_list}
        topo = topology_weights if isinstance(topology_weights, dict) else {}
        with self._lock:
            candidates = [dict(it) for it in self._items]
        if t_norm:
            candidates = [
                it for it in candidates
                if (not it["plateNorm"] and it.get("entryCam") in MAIN_ENTRANCE_CAMS)
                or (it["plateNorm"] and (t_norm in it["plateNorm"] or it["plateNorm"] in t_norm))
            ]
        candidates.sort(key=lambda it: it["entryTs"])

        total = len(candidates)
        tasks = []
        prev_win_end = None
        c_start = float(clip_start_ts)
        c_end = float(clip_end_ts)
        role_rank = {"park": 0, "hybrid": 1, "plate": 2, "person": 3}

        def _topo_sort_key(c):
            cid = c["id"]
            if cid in topo:
                cnt, avg_s = topo[cid]
                return (0, float(avg_s), -int(cnt), int(c.get("ch", 0)))
            if cid in HOSPITAL_ROUTE_RANK:
                return (1, float(HOSPITAL_ROUTE_RANK[cid]), 0, int(c.get("ch", 0)))
            return (2, float(role_rank.get(c.get("role", "hybrid"), 2)), 0, int(c.get("ch", 0)))

        for idx, it in enumerate(candidates, start=1):
            zone = it["zone"]
            if it.get("entryCam") in MAIN_ENTRANCE_CAMS:
                park_cams = sorted(s2_list, key=_topo_sort_key)
            else:
                park_ids = [cid for cid in ZONE_PARK_CAMS.get(zone, []) if cid in s2_by_id]
                if not park_ids and zone:
                    for adj_z in CAMERA_GRAPH.get(zone, set()):
                        if adj_z == zone:
                            continue
                        for cid in ZONE_PARK_CAMS.get(adj_z, []):
                            if cid in s2_by_id and cid not in park_ids:
                                park_ids.append(cid)
                base_cams = [s2_by_id[cid] for cid in park_ids] if park_ids else list(s2_list)
                park_cams = sorted(base_cams, key=_topo_sort_key) if topo else base_cams

            win_s = max(c_start, it["entryTs"] - float(lead_sec))
            win_e = min(c_end, it["entryTs"] + float(follow_sec))
            if win_e <= win_s + 5.0:
                win_e = min(c_end, win_s + 15.0)
            needs_rewind = (prev_win_end is not None) and (win_s < prev_win_end)
            prev_win_end = win_e

            tasks.append({
                "id": it["id"],
                "index": idx,
                "total": total,
                "plate": it["plate"],
                "plateNorm": it["plateNorm"],
                "vehicleKey": it["vehicleKey"],
                "entryCam": it["entryCam"],
                "zone": zone,
                "entryTs": it["entryTs"],
                "winStartTs": win_s,
                "winEndTs": win_e,
                "needsRewind": needs_rewind,
                "parkCams": park_cams,
            })
        return tasks

    def mark_status(self, hunt_id, status, park_cam=""):
        with self._lock:
            for it in self._items:
                if it["id"] == hunt_id:
                    it["status"] = str(status or "queued")
                    if park_cam:
                        it["parkCam"] = str(park_cam)
                    return dict(it)
        return None

    def get_summary(self, current_id=""):
        from datetime import datetime as _dt
        with self._lock:
            total = len(self._items)
            captured = sum(1 for it in self._items if it["status"] == "captured")
            done = sum(1 for it in self._items if it["status"] in ("captured", "missed"))
            items = []
            for it in self._items[:20]:
                try:
                    t_str = _dt.fromtimestamp(it["entryTs"]).strftime("%H:%M:%S")
                except Exception:
                    t_str = ""
                items.append({
                    "id": it["id"],
                    "plate": it["plate"],
                    "entryCam": it["entryCam"],
                    "zone": it["zone"],
                    "entryTime": t_str,
                    "status": it["status"],
                    "parkCam": it["parkCam"],
                })
        return {
            "total": total,
            "done": done,
            "captured": captured,
            "currentId": str(current_id or ""),
            "items": items,
        }


def merge_convoy_hunt_tasks(tasks):
    """Merge overlapping multi-car hunt windows into convoy sweeps so 10 eyes chase all together."""
    if not tasks:
        return []
    ordered = sorted(tasks, key=lambda t: float(t.get("winStartTs") or 0.0))
    groups = []
    for t in ordered:
        ws = float(t.get("winStartTs") or 0.0)
        we = float(t.get("winEndTs") or 0.0)
        if groups and ws <= groups[-1]["winEndTs"]:
            g = groups[-1]
            g["targets"].append(t)
            g["winStartTs"] = min(g["winStartTs"], ws)
            g["winEndTs"] = max(g["winEndTs"], we)
            seen = {c["id"] for c in g["parkCams"]}
            for c in t.get("parkCams") or []:
                if c["id"] not in seen:
                    seen.add(c["id"])
                    g["parkCams"].append(c)
        else:
            groups.append({
                "id": t["id"],
                "entryCam": t.get("entryCam", ""),
                "zone": t.get("zone", ""),
                "winStartTs": ws,
                "winEndTs": we,
                "needsRewind": bool(t.get("needsRewind")),
                "parkCams": list(t.get("parkCams") or []),
                "targets": [t],
            })
    total = len(groups)
    for idx, g in enumerate(groups, start=1):
        plates = []
        for t in g["targets"]:
            p = str(t.get("plate") or "").strip()
            if p and p not in plates:
                plates.append(p)
        g["index"] = idx
        g["total"] = total
        g["plate"] = " + ".join(plates[:4]) or "ไม่ทราบป้าย"
        g["plateNorm"] = g["targets"][0].get("plateNorm", "") if len(g["targets"]) == 1 else ""
        g["vehicleKey"] = g["targets"][0].get("vehicleKey", "") if len(g["targets"]) == 1 else ""
    return groups


ENTRANCE_ROI_CONFIG = {
    "FD-OD-5-8": {"min_by_norm": 0.28, "dir": "rtl", "apron_by_norm": 0.56},
}
_THAI_PLATE_RE = re.compile(r"^\d?[ก-ฮ]{1,2}\d{1,4}$")


class EntranceZoneFilter:
    """Filters out outside public-road traffic and wrong-way departing cars at pinned entrances."""

    def __init__(self, cam_id):
        self.cfg = ENTRANCE_ROI_CONFIG.get(str(cam_id or "").strip().upper())
        self._first_pos = {}

    def filter_tracks(self, car_tracks, fw, fh):
        if not self.cfg or not car_tracks:
            return car_tracks, 0
        fw_f = max(1.0, float(fw or 1))
        fh_f = max(1.0, float(fh or 1))
        min_by = float(self.cfg.get("min_by_norm", 0.0))
        want_dir = self.cfg.get("dir", "")
        kept = []
        ignored = 0
        for item in car_tracks:
            tid, box = item[0], item[1]
            cx_n = ((float(box[0]) + float(box[2])) * 0.5) / fw_f
            by_n = float(box[3]) / fh_f
            if by_n < min_by:
                ignored += 1
                continue
            prev = self._first_pos.get(tid)
            if prev is None:
                self._first_pos[tid] = (cx_n, by_n)
            elif want_dir == "rtl" and (cx_n - prev[0]) >= 0.045:
                ignored += 1
                continue
            elif want_dir == "ltr" and (prev[0] - cx_n) >= 0.045:
                ignored += 1
                continue
            kept.append(item)
        return kept, ignored


class EntrancePairConfirmer:
    """Confirms hospital entry ONLY when a vehicle is seen by BOTH pinned entrance cameras (FD-OD-5-8 & FD-OD-5-7) within max_gap_sec."""

    def __init__(self, required_cams=("FD-OD-5-8", "FD-OD-5-7"), max_gap_sec=45.0, dedup_window_sec=15.0):
        self.required = [str(c).strip().upper() for c in required_cams]
        self.max_gap_sec = max(5.0, float(max_gap_sec))
        self.dedup_window_sec = max(1.0, float(dedup_window_sec))
        self._lock = threading.Lock()
        self._sightings = {c: [] for c in self.required}
        self._last_confirmed_ts = -1e9

    def record(self, cam_id, ts, vehicle_key="", plate="", v_type="", v_color=""):
        cid = str(cam_id or "").strip().upper()
        ts_f = float(ts)
        with self._lock:
            if cid not in self._sightings:
                return None
            item = {
                "cam": cid, "ts": ts_f, "vehicleKey": str(vehicle_key or ""),
                "plate": str(plate or ""), "vType": str(v_type or ""),
                "vColor": str(v_color or ""), "used": False,
            }
            self._sightings[cid].append(item)
            for k in self._sightings:
                self._sightings[k] = [x for x in self._sightings[k] if (ts_f - x["ts"]) <= 180.0]
            partners = [c for c in self.required if c != cid]
            if not partners:
                return None
            best_other = None
            best_score = -1.0
            for pcam in partners:
                for o in self._sightings.get(pcam, []):
                    if o["used"]:
                        continue
                    # Enforce directional entry order (FD-OD-5-8 -> FD-OD-5-7) so exiting cars
                    # passing FD-OD-5-7 (5-3 -> 5-7 -> 6-2) don't pair backwards with a later entry.
                    if len(self.required) == 2:
                        delta = (ts_f - o["ts"]) if cid == self.required[1] else (o["ts"] - ts_f)
                        if delta < -3.0 or delta > self.max_gap_sec:
                            continue
                        gap = abs(delta)
                    else:
                        gap = abs(ts_f - o["ts"])
                        if gap > self.max_gap_sec:
                            continue
                    score = (self.max_gap_sec - gap)
                    if item["vehicleKey"] and o["vehicleKey"] and item["vehicleKey"] == o["vehicleKey"]:
                        score += 100.0
                    elif item["vColor"] and o["vColor"] and item["vColor"] == o["vColor"]:
                        score += 20.0
                    if score > best_score:
                        best_score = score
                        best_other = o
            if best_other is None:
                return None
            if abs(ts_f - self._last_confirmed_ts) < self.dedup_window_sec:
                item["used"] = True
                return None
            item["used"] = True
            best_other["used"] = True
            self._last_confirmed_ts = max(ts_f, best_other["ts"])
            return {
                "confirmed": True,
                "entryCam": self.required[0],
                "cams": list(self.required),
                "entryTs": min(ts_f, best_other["ts"]),
                "confirmedTs": max(ts_f, best_other["ts"]),
                "vehicleKey": item["vehicleKey"] or best_other["vehicleKey"],
                "plate": item["plate"] or best_other["plate"],
                "vType": item["vType"] or best_other["vType"],
                "vColor": item["vColor"] or best_other["vColor"],
            }


def is_likely_golf_cart(box, fw, fh, cls_id=2, plate=""):
    """Exclude motorcycles (cls 3) and small boxy foreground hospital golf carts."""
    if norm_plate(plate):
        return False
    if int(cls_id) == 3:
        return True
    w = max(1.0, float(box[2]) - float(box[0]))
    h = max(1.0, float(box[3]) - float(box[1]))
    w_n = w / max(1.0, float(fw or 1))
    by_n = float(box[3]) / max(1.0, float(fh or 1))
    aspect = w / h
    # shortcut: geometry+no-plate filter for standard golf carts; upgrade to custom YOLO class if 8-seat shuttle carts mimic vans
    return by_n >= 0.42 and w_n < 0.15 and aspect < 1.18


def compute_crop_sharpness(crop_bgr):
    """Laplacian variance sharpness score; returns 100.0 if cv2/crop unavailable."""
    if cv2 is None or crop_bgr is None or not hasattr(crop_bgr, "size") or crop_bgr.size == 0:
        return 100.0
    try:
        gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY) if crop_bgr.ndim == 3 else crop_bgr
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())
    except Exception:
        return 100.0


class PlateVoteBuffer:
    """Weighted multi-frame Thai license plate consensus voter per track ID."""

    def __init__(self, max_samples=5):
        self.max_samples = max(1, int(max_samples))
        self._buf = {}

    def add(self, tid, plate, conf, sharpness=100.0):
        pn = norm_plate(plate)
        if not pn:
            return
        lst = self._buf.setdefault(tid, [])
        lst.append((str(plate).strip(), pn, float(conf or 0.0), float(sharpness or 100.0)))
        if len(lst) > self.max_samples:
            lst.sort(key=lambda x: x[2] * min(2.0, max(0.5, x[3] / 100.0)), reverse=True)
            del lst[self.max_samples:]

    def best(self, tid):
        lst = self._buf.get(tid) or []
        if not lst:
            return "", 0
        scores = {}
        display = {}
        max_conf = {}
        for raw, pn, conf, sharp in lst:
            w = max(10.0, conf) * min(2.0, max(0.5, sharp / 100.0))
            scores[pn] = scores.get(pn, 0.0) + w
            if pn not in display or conf >= max_conf.get(pn, -1.0):
                display[pn] = raw
                max_conf[pn] = conf
        for pn in list(scores.keys()):
            if _THAI_PLATE_RE.match(pn):
                scores[pn] += 35.0
        win_pn = max(scores, key=lambda k: scores[k])
        return display[win_pn], int(round(max_conf[win_pn]))


class _WinFileTime(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class CpuLoadGuard:
    """Pure-stdlib Windows/POSIX CPU load + inference latency guard.
    Dynamically caps fast-forward speed to <=x8 or <=x4 when CPU load is high,
    and restores x16 with hysteresis once load subsides.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._prev_idle = None
        self._prev_total = None
        self.last_cpu_pct = 0.0
        self.infer_ema_ms = 0.0
        self.current_cap = 16
        self._last_sample_ts = 0.0

    def sample_cpu_pct(self, force=False):
        now = time.time()
        with self._lock:
            if not force and self._last_sample_ts > 0 and (now - self._last_sample_ts) < 1.5:
                return self.last_cpu_pct
            self._last_sample_ts = now
            pct = self.last_cpu_pct
            if os.name == "nt":
                try:
                    idle_ft, kern_ft, user_ft = _WinFileTime(), _WinFileTime(), _WinFileTime()
                    if ctypes.windll.kernel32.GetSystemTimes(
                        ctypes.byref(idle_ft), ctypes.byref(kern_ft), ctypes.byref(user_ft)
                    ):
                        idle = (idle_ft.dwHighDateTime << 32) | idle_ft.dwLowDateTime
                        kern = (kern_ft.dwHighDateTime << 32) | kern_ft.dwLowDateTime
                        user = (user_ft.dwHighDateTime << 32) | user_ft.dwLowDateTime
                        total = kern + user
                        if self._prev_total is not None and total > self._prev_total:
                            d_idle = max(0, idle - self._prev_idle)
                            d_total = max(1, total - self._prev_total)
                            pct = max(0.0, min(100.0, (1.0 - (d_idle / float(d_total))) * 100.0))
                        self._prev_idle = idle
                        self._prev_total = total
                except Exception:
                    pass
            elif hasattr(os, "getloadavg"):
                try:
                    cores = max(1, os.cpu_count() or 1)
                    pct = max(0.0, min(100.0, (os.getloadavg()[0] / float(cores)) * 100.0))
                except Exception:
                    pass
            self.last_cpu_pct = round(pct, 1)
            return self.last_cpu_pct

    def recommend_max_speed(self, cpu_pct=None, infer_ms=None):
        cpu = float(self.sample_cpu_pct() if cpu_pct is None else cpu_pct)
        with self._lock:
            if infer_ms is not None and float(infer_ms) > 0:
                ms = float(infer_ms)
                self.infer_ema_ms = ms if self.infer_ema_ms <= 0 else (0.7 * self.infer_ema_ms + 0.3 * ms)
            prev_cap = self.current_cap
            if cpu >= 88.0 or self.infer_ema_ms >= 450.0:
                next_cap = 4
            elif cpu >= 72.0 or self.infer_ema_ms >= 260.0:
                next_cap = 8
            elif cpu < 65.0 and self.infer_ema_ms < 220.0:
                next_cap = 16
            else:
                next_cap = prev_cap
            self.current_cap = next_cap
            cool_sleep = 0.06 if cpu >= 93.0 else (0.02 if cpu >= 85.0 else 0.0)
            changed = (next_cap != prev_cap)
            if next_cap == 4:
                reason = f"🌡️ CPU สูง ({cpu:.0f}%) → จำกัดสปีดกรอไม่เกิน x4 กันเครื่องค้าง"
            elif next_cap == 8:
                reason = f"🌡️ CPU ทำงานหนัก ({cpu:.0f}%) → จำกัดสปีดกรอไม่เกิน x8"
            else:
                reason = f"✓ CPU ปกติ ({cpu:.0f}%) → ปลดล็อกเพดานกรอ x16"
            return {
                "maxSpeed": next_cap,
                "prevCap": prev_cap,
                "changed": changed,
                "cpuPct": round(cpu, 1),
                "inferMs": round(self.infer_ema_ms, 1),
                "coolSleepSec": cool_sleep,
                "reason": reason,
            }


class CaptureDedupMemory:
    """Persistent SQLite deduplication memory (inside soc_vision_memory.db) so the AI
    remembers which vehicles, plates, or persons were already captured and skips duplicates.
    """

    def __init__(self, db_path):
        self.db_path = db_path
        self._lock = threading.Lock()
        parent_dir = os.path.dirname(os.path.abspath(db_path)) if db_path and db_path != ":memory:" else ""
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS captured_dedup (
                    dedup_key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    date_str TEXT NOT NULL,
                    cam_id TEXT DEFAULT '',
                    plate_norm TEXT DEFAULT '',
                    vehicle_key TEXT DEFAULT '',
                    person_outfit TEXT DEFAULT '',
                    person_emb TEXT DEFAULT '[]',
                    captured_ts REAL DEFAULT 0,
                    event_id TEXT DEFAULT ''
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_dedup_lookup ON captured_dedup(kind, date_str, captured_ts)")
            self._conn.commit()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    def is_duplicate(self, kind, date_str, cam_id, ts, plate="", vehicle_key="", person_outfit="", person_emb=None, vehicle_cooldown_sec=900.0, person_cooldown_sec=300.0):
        k = str(kind or "").strip()
        d = str(date_str or "").strip()
        cid = str(cam_id or "").strip().upper()
        ts_f = float(ts)
        pnorm = norm_plate(plate)
        vkey = str(vehicle_key or "").strip()
        outfit = str(person_outfit or "").strip()

        with self._lock:
            cur = self._conn.cursor()
            if k in ("vehicle_exit", "plate_only"):
                if not pnorm and not vkey:
                    return False, ""
                cur.execute(
                    "SELECT plate_norm, vehicle_key, cam_id, captured_ts FROM captured_dedup WHERE kind=? AND date_str=? AND ABS(captured_ts - ?) <= ?",
                    (k, d, ts_f, float(vehicle_cooldown_sec)),
                )
                for r_plate, r_vkey, r_cam, _ in cur.fetchall():
                    if pnorm and r_plate and (pnorm == r_plate):
                        return True, f"ถ่ายทะเบียน {plate} ไปแล้วที่ {r_cam or cid}"
                    if vkey and r_vkey and (vkey == r_vkey):
                        return True, f"ถ่ายรถคันนี้ ({vkey}) ไปแล้วที่ {r_cam or cid}"
                return False, ""

            if k == "person_only":
                cur.execute(
                    "SELECT person_outfit, person_emb, captured_ts FROM captured_dedup WHERE kind=? AND date_str=? AND cam_id=? AND ABS(captured_ts - ?) <= ?",
                    (k, d, cid, ts_f, float(person_cooldown_sec)),
                )
                for r_outfit, r_emb_json, _ in cur.fetchall():
                    if person_emb and r_emb_json:
                        try:
                            prev_emb = json.loads(r_emb_json)
                        except Exception:
                            prev_emb = []
                        if prev_emb and len(prev_emb) == len(person_emb) and cosine_sim(person_emb, prev_emb) >= 0.86:
                            return True, f"ถ่ายบุคคลลักษณะเดียวกันไปแล้วที่ {cid}"
                    if outfit and r_outfit and outfit == r_outfit:
                        return True, f"ถ่ายบุคคล ({outfit}) ไปแล้วที่ {cid}"
        return False, ""

    def mark_captured(self, kind, date_str, cam_id, ts, event_id="", plate="", vehicle_key="", person_outfit="", person_emb=None):
        k = str(kind or "").strip()
        d = str(date_str or "").strip()
        cid = str(cam_id or "").strip().upper()
        ts_f = float(ts)
        pnorm = norm_plate(plate)
        vkey = str(vehicle_key or "").strip()
        outfit = str(person_outfit or "").strip()
        emb_s = json.dumps([round(float(x), 4) for x in person_emb]) if person_emb else "[]"
        seed = event_id or f"{k}:{d}:{cid}:{pnorm or vkey or outfit}:{int(ts_f)}"
        dkey = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:20]
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO captured_dedup
                (dedup_key, kind, date_str, cam_id, plate_norm, vehicle_key, person_outfit, person_emb, captured_ts, event_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (dkey, k, d, cid, pnorm, vkey, outfit, emb_s, ts_f, str(event_id or "")),
            )
            self._conn.commit()
        return dkey

    def count_today(self, date_str):
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM captured_dedup WHERE date_str=?", (str(date_str or ""),)).fetchone()
            return int(row[0]) if row else 0


VEHICLE_BRAND_MAP = {
    "TOYOTA": "Toyota", "HONDA": "Honda", "ISUZU": "Isuzu", "MITSUBISHI": "Mitsubishi",
    "MAZDA": "Mazda", "FORD": "Ford", "NISSAN": "Nissan", "SUZUKI": "Suzuki",
    "MG": "MG", "BYD": "BYD", "HAVAL": "Haval", "ORA": "ORA", "NETA": "NETA",
    "TESLA": "Tesla", "BMW": "BMW", "MERCEDES": "Mercedes-Benz", "BENZ": "Mercedes-Benz",
    "VOLVO": "Volvo", "HYUNDAI": "Hyundai", "KIA": "Kia", "SUBARU": "Subaru",
    "CHEVROLET": "Chevrolet", "LEXUS": "Lexus", "DEEPAL": "Deepal", "AION": "AION",
}

VEHICLE_MODEL_MAP = {
    "VIOS": ("Toyota", "Vios"), "YARIS": ("Toyota", "Yaris"), "ATIV": ("Toyota", "Yaris Ativ"),
    "ALTIS": ("Toyota", "Corolla Altis"), "CAMRY": ("Toyota", "Camry"),
    "FORTUNER": ("Toyota", "Fortuner"), "HILUX": ("Toyota", "Hilux Revo"), "REVO": ("Toyota", "Hilux Revo"),
    "VELOZ": ("Toyota", "Veloz"), "CROSS": ("Toyota", "Corolla Cross"), "ALPHARD": ("Toyota", "Alphard"),
    "COMMUTER": ("Toyota", "Commuter"), "INNOVA": ("Toyota", "Innova"),
    "CITY": ("Honda", "City"), "CIVIC": ("Honda", "Civic"), "JAZZ": ("Honda", "Jazz"),
    "HRV": ("Honda", "HR-V"), "CRV": ("Honda", "CR-V"), "ACCORD": ("Honda", "Accord"), "BRV": ("Honda", "BR-V"),
    "DMAX": ("Isuzu", "D-Max"), "MUX": ("Isuzu", "MU-X"),
    "TRITON": ("Mitsubishi", "Triton"), "PAJERO": ("Mitsubishi", "Pajero Sport"),
    "XPANDER": ("Mitsubishi", "Xpander"), "ATTRAGE": ("Mitsubishi", "Attrage"), "MIRAGE": ("Mitsubishi", "Mirage"),
    "CX3": ("Mazda", "CX-3"), "CX5": ("Mazda", "CX-5"), "CX30": ("Mazda", "CX-30"), "BT50": ("Mazda", "BT-50"),
    "RANGER": ("Ford", "Ranger"), "EVEREST": ("Ford", "Everest"),
    "ALMERA": ("Nissan", "Almera"), "NAVARA": ("Nissan", "Navara"), "KICKS": ("Nissan", "Kicks"), "TERRA": ("Nissan", "Terra"),
    "SWIFT": ("Suzuki", "Swift"), "CIAZ": ("Suzuki", "Ciaz"), "ERTIGA": ("Suzuki", "Ertiga"),
    "ATTO": ("BYD", "Atto 3"), "ATTO3": ("BYD", "Atto 3"), "DOLPHIN": ("BYD", "Dolphin"), "SEAL": ("BYD", "Seal"),
    "ZS": ("MG", "ZS"), "HS": ("MG", "HS"), "EP": ("MG", "EP"), "JOLION": ("Haval", "Jolion"), "H6": ("Haval", "H6"),
}


def extract_brand_model_from_ocr(tokens):
    """Separate Thai-market vehicle brand/model rear-badge words from license plate OCR tokens.
    Returns (brand_model_str, remaining_plate_tokens).
    """
    found_brand = ""
    found_model = ""
    remaining = []
    for raw in tokens or []:
        t = str(raw or "").strip()
        if not t:
            continue
        words = re.split(r"[\s/|,]+", t)
        kept_words = []
        for w in words:
            if not w:
                continue
            key = re.sub(r"[^A-Z0-9]", "", w.upper())
            if key and key in VEHICLE_MODEL_MAP:
                b_m, m_name = VEHICLE_MODEL_MAP[key]
                found_brand = found_brand or b_m
                found_model = m_name
            elif key and key in VEHICLE_BRAND_MAP:
                found_brand = VEHICLE_BRAND_MAP[key]
            else:
                kept_words.append(w)
        if kept_words:
            remaining.append(" ".join(kept_words))
    if found_brand and found_model:
        return f"{found_brand} {found_model}", remaining
    if found_model:
        return found_model, remaining
    return found_brand, remaining


def classify_vehicle_style(cls_id, box):
    """Estimate Thai vehicle body style from YOLO class + bounding-box aspect ratio."""
    cid = int(cls_id)
    if cid == 3:
        return "มอเตอร์ไซค์"
    if cid == 5:
        return "รถตู้/บัส"
    try:
        bw = max(1.0, float(box[2]) - float(box[0]))
        bh = max(1.0, float(box[3]) - float(box[1]))
        ratio = bh / bw
    except Exception:
        ratio = 0.7
    if cid == 7:
        return "รถกระบะ (Pickup)" if ratio < 0.95 else "รถบรรทุก/ตู้ทึบ"
    if ratio < 0.62:
        return "เก๋งซีดาน"
    if ratio < 0.78:
        return "แฮทช์แบ็ก/อีโคคาร์"
    if ratio < 1.05:
        return "SUV / PPV"
    return "รถตู้ (Van)"


def format_vehicle_label(cls_id, box, brand_model="", remembered_type=""):
    """Combine detected/remembered make-model with body style cleanly."""
    style = classify_vehicle_style(cls_id, box)
    bm = str(brand_model or "").strip()
    if not bm and remembered_type:
        rem = str(remembered_type).strip()
        if "(" in rem and rem.endswith(")"):
            bm = rem.split("(", 1)[0].strip()
    return f"{bm} ({style})" if bm else style


class SyncClockController:
    """Shared Master Clock across multiple cameras ('1 unified clock x many eyes').
    Keeps concurrent playback cameras within max_skew_sec of each other, advances in
    synchronized time slices, and broadcasts target presence across all active eyes so
    every eye slows down together when any camera spots a vehicle and accelerates together
    when all eyes see empty roads.
    """

    def __init__(self, start_ts, end_ts, slice_sec=300.0, max_skew_sec=6.0):
        self.start_ts = float(start_ts)
        self.end_ts = float(end_ts)
        self.slice_sec = max(30.0, float(slice_sec))
        self.max_skew_sec = max(1.0, float(max_skew_sec))
        self._cond = threading.Condition()
        self.cam_ts = {}
        self.cam_has_target = {}
        self.master_ts = self.start_ts

    def iter_slices(self):
        if self.end_ts <= self.start_ts:
            return
        t = self.start_ts
        while t < self.end_ts:
            t_next = min(t + self.slice_sec, self.end_ts)
            yield (t, t_next)
            if t_next <= t:
                break
            t = t_next

    def reset_slice(self, slice_start_ts):
        with self._cond:
            self.cam_ts.clear()
            self.cam_has_target.clear()
            self.master_ts = float(slice_start_ts)
            self._cond.notify_all()

    def register_eye(self, cam_id, init_ts):
        cid = str(cam_id or "").strip().upper()
        with self._cond:
            self.cam_ts[cid] = float(init_ts)
            self.cam_has_target[cid] = False
            self.master_ts = min(self.cam_ts.values())
            self._cond.notify_all()

    def unregister_eye(self, cam_id):
        cid = str(cam_id or "").strip().upper()
        with self._cond:
            self.cam_ts.pop(cid, None)
            self.cam_has_target.pop(cid, None)
            if self.cam_ts:
                self.master_ts = min(self.cam_ts.values())
            self._cond.notify_all()

    def report_and_sync(self, cam_id, sim_ts, has_target=False, stop_event=None, max_wait_sec=2.0):
        cid = str(cam_id or "").strip().upper()
        ts_f = float(sim_ts)
        deadline = time.time() + max(0.05, float(max_wait_sec))
        with self._cond:
            self.cam_ts[cid] = ts_f
            self.cam_has_target[cid] = bool(has_target)
            self._cond.notify_all()

            while len(self.cam_ts) > 1:
                if stop_event is not None and stop_event.is_set():
                    break
                min_ts = min(self.cam_ts.values())
                if (ts_f - min_ts) <= self.max_skew_sec:
                    break
                rem = deadline - time.time()
                if rem <= 0:
                    break
                self._cond.wait(timeout=min(0.25, rem))

            min_ts = min(self.cam_ts.values()) if self.cam_ts else ts_f
            self.master_ts = min_ts
            return {
                "masterTs": min_ts,
                "anyTarget": any(self.cam_has_target.values()),
                "activeEyes": sorted(self.cam_ts.keys()),
                "skewSec": round(max(0.0, ts_f - min_ts), 1),
            }

    def get_state(self):
        with self._cond:
            return {
                "masterTs": self.master_ts,
                "anyTarget": any(self.cam_has_target.values()),
                "activeEyes": sorted(self.cam_ts.keys()),
            }


class VerificationAuditTracker:
    """Automatic post-playback double-check tracker (ระบบตรวจทวนงานซ้ำอัตโนมัติเผื่อตกหล่น).

    Tracks three classes of potential misses during Pass 1:
      1. Failed/dropped RTSP slices (retry sequentially at <=x4)
      2. Unreadable-plate vehicle sightings on entry cameras (tight +-8s rewind at x1)
      3. Missed parking-exit hunts (wider non-primary + full parking sweep up to +360s at <=x4)
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._failed_slices = []
        self._failed_keys = set()
        self._unreadable_plates = []
        self._missed_hunts = []
        self._missed_keys = set()
        self.state = "idle"
        self.total_checks = 0
        self.done_checks = 0
        self.recovered = 0

    def record_failed_slice(self, cam_id, start_ts, end_ts, reason="rtsp_error"):
        cid = str(cam_id or "").strip().upper()
        if not cid or float(end_ts) <= float(start_ts):
            return
        key = (cid, int(start_ts), int(end_ts))
        with self._lock:
            if key in self._failed_keys:
                return
            self._failed_keys.add(key)
            self._failed_slices.append({
                "camId": cid,
                "startTs": float(start_ts),
                "endTs": float(end_ts),
                "reason": str(reason or "rtsp_error")[:40],
            })

    def record_unreadable_plate(self, cam_id, ts, vehicle_key=""):
        cid = str(cam_id or "").strip().upper()
        if not cid:
            return
        ts_f = float(ts)
        vkey = str(vehicle_key or "").strip()
        with self._lock:
            for item in self._unreadable_plates:
                if item["camId"] == cid and (abs(item["ts"] - ts_f) <= 25.0 or (vkey and item["vehicleKey"] == vkey)):
                    return
            self._unreadable_plates.append({
                "camId": cid,
                "ts": ts_f,
                "vehicleKey": vkey,
            })

    def record_missed_hunt(self, task):
        if not isinstance(task, dict):
            return
        pnorm = str(task.get("plateNorm") or "").strip().upper()
        vkey = str(task.get("vehicleKey") or "").strip()
        entry_ts = float(task.get("entryTs") or 0.0)
        if entry_ts <= 0:
            return
        dedup_id = pnorm or vkey or str(task.get("id") or "")
        key = (dedup_id, int(entry_ts // 30))
        with self._lock:
            if key in self._missed_keys:
                return
            self._missed_keys.add(key)
            self._missed_hunts.append({
                "id": str(task.get("id") or f"verify_{len(self._missed_hunts) + 1}"),
                "plate": str(task.get("plate") or "ไม่ทราบทะเบียน"),
                "plateNorm": pnorm,
                "vehicleKey": vkey,
                "entryCam": str(task.get("entryCam") or "").strip().upper(),
                "zone": str(task.get("zone") or ""),
                "entryTs": entry_ts,
            })

    def build_recheck_plan(self, all_cams, job_start_ts, job_end_ts, max_items=24):
        cam_map = {str(c.get("id") or "").upper(): c for c in (all_cams or []) if isinstance(c, dict)}
        park_cams = [c for c in (all_cams or []) if isinstance(c, dict) and c.get("role") == "park"]
        if not park_cams:
            park_cams = [c for c in (all_cams or []) if isinstance(c, dict) and c.get("role") == "hybrid"]
        j_start = float(job_start_ts)
        j_end = float(job_end_ts)
        tasks = []

        with self._lock:
            failed_copy = list(self._failed_slices)
            unread_copy = list(self._unreadable_plates)
            missed_copy = list(self._missed_hunts)

        for fs in failed_copy:
            cam = cam_map.get(fs["camId"])
            if not cam:
                continue
            ws = max(j_start, fs["startTs"])
            we = min(j_end, fs["endTs"])
            if we <= ws:
                continue
            tasks.append({
                "kind": "retry_slice",
                "camId": fs["camId"],
                "cams": [cam],
                "winStartTs": ws,
                "winEndTs": we,
                "speedMode": "4",
                "reason": fs["reason"],
            })

        for up in unread_copy:
            cam = cam_map.get(up["camId"])
            if not cam:
                continue
            ws = max(j_start, up["ts"] - 8.0)
            we = min(j_end, up["ts"] + 8.0)
            if we <= ws:
                continue
            tasks.append({
                "kind": "reread_plate",
                "camId": up["camId"],
                "cams": [cam],
                "winStartTs": ws,
                "winEndTs": we,
                "speedMode": "1",
                "vehicleKey": up["vehicleKey"],
            })

        for mh in missed_copy:
            if not park_cams:
                continue
            primary_zone = mh.get("zone") or ""
            ordered_parks = (
                [c for c in park_cams if c.get("zone") != primary_zone]
                + [c for c in park_cams if c.get("zone") == primary_zone]
            )
            ws = max(j_start, mh["entryTs"] - 5.0)
            we = min(j_end, mh["entryTs"] + 360.0)
            if we <= ws:
                continue
            tasks.append({
                "kind": "missed_hunt_wide",
                "camId": mh["entryCam"],
                "cams": ordered_parks,
                "winStartTs": ws,
                "winEndTs": we,
                "speedMode": "4",
                "huntTask": {
                    "id": mh["id"],
                    "plate": mh["plate"],
                    "plateNorm": mh["plateNorm"],
                    "vehicleKey": mh["vehicleKey"],
                    "entryCam": mh["entryCam"],
                    "zone": primary_zone,
                    "entryTs": mh["entryTs"],
                    "winStartTs": ws,
                    "winEndTs": we,
                    "parkCams": ordered_parks,
                    "needsRewind": True,
                },
            })

        return tasks[:max(1, int(max_items))]

    def start_pass(self, total_checks):
        with self._lock:
            self.total_checks = max(0, int(total_checks))
            self.done_checks = 0
            self.recovered = 0
            self.state = "running" if self.total_checks > 0 else "clean"

    def mark_item_done(self, recovered_delta=0):
        with self._lock:
            self.done_checks = min(self.total_checks, self.done_checks + 1)
            self.recovered += max(0, int(recovered_delta or 0))

    def finish_pass(self):
        with self._lock:
            if self.total_checks <= 0:
                self.state = "clean"
            else:
                self.done_checks = self.total_checks
                self.state = "verified"

    def get_summary(self):
        with self._lock:
            if self.state == "running":
                summary = f"🔍 กำลังตรวจทวนซ้ำเผื่อตกหล่น {self.done_checks}/{self.total_checks} จุด (เก็บตกเพิ่ม {self.recovered})"
            elif self.state == "clean":
                summary = "✓ ตรวจทวนงานครบแล้ว: ไม่พบจุดตกหล่น"
            elif self.state == "verified":
                if self.recovered > 0:
                    summary = f"✓ ตรวจทวนซ้ำครบ {self.total_checks} จุด · เก็บตกเพิ่ม {self.recovered} เคส"
                else:
                    summary = f"✓ ตรวจทวนซ้ำครบ {self.total_checks} จุด · ไม่พบเคสตกหล่นเพิ่ม"
            else:
                summary = ""
            return {
                "state": self.state,
                "failedSlices": len(self._failed_slices),
                "missedHunts": len(self._missed_hunts),
                "unreadablePlates": len(self._unreadable_plates),
                "totalChecks": self.total_checks,
                "doneChecks": self.done_checks,
                "recovered": self.recovered,
                "summary": summary,
            }


def _box_iou_xyxy(b1, b2):
    ix1 = max(float(b1[0]), float(b2[0]))
    iy1 = max(float(b1[1]), float(b2[1]))
    ix2 = min(float(b1[2]), float(b2[2]))
    iy2 = min(float(b1[3]), float(b2[3]))
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    a1 = max(0.0, (float(b1[2]) - float(b1[0])) * (float(b1[3]) - float(b1[1])))
    a2 = max(0.0, (float(b2[2]) - float(b2[0])) * (float(b2[3]) - float(b2[1])))
    denom = a1 + a2 - inter
    return (inter / denom) if denom > 0.0 else 0.0


def frame_has_motion(prev_gray_small, frame_bgr, roi_min_y_norm=0.0, diff_thresh=18, min_changed_ratio=0.0035):
    """Fast 160x90 grayscale frame-diff pre-filter to skip YOLO on empty static frames."""
    if cv2 is None or frame_bgr is None or not hasattr(frame_bgr, "shape"):
        return True, None
    try:
        fh = int(frame_bgr.shape[0])
        y0 = max(0, min(fh - 2, int(fh * max(0.0, float(roi_min_y_norm or 0.0)))))
        crop = frame_bgr[y0:, :] if y0 > 0 else frame_bgr
        small = cv2.resize(crop, (160, 90), interpolation=cv2.INTER_AREA)
        cur_gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
        if prev_gray_small is None or getattr(prev_gray_small, "shape", None) != cur_gray.shape:
            return True, cur_gray
        diff = cv2.absdiff(prev_gray_small, cur_gray)
        changed = int((diff >= int(diff_thresh)).sum())
        ratio = changed / float(cur_gray.size or 1)
        return (ratio >= float(min_changed_ratio)), cur_gray
    except Exception:
        return True, None


class IncomingVehicleFilter:
    """Filter out already-parked stationary vehicles so AI only tracks newly entering cars.

    - Baseline opening frames (frame <= baseline_frames) & long-stationary bays are recorded in
      `stationary_boxes` so even after YOLO tracker ID switches or rewinds, parked cars stay ignored.
    - A newly arriving car that moves >= max(24px, 0.18 * diag) (ignoring <6px bbox jitter) is marked
      `ever_moved=True` and stays tracked even after it stops to park (so Spawn-at-Door still works).
    """

    def __init__(self, enabled=True, cam_role="park", baseline_frames=8, iou_thresh=0.60, hunt_active=False):
        self.enabled = bool(enabled)
        self.cam_role = str(cam_role or "park").lower()
        self.baseline_frames = max(1, int(baseline_frames))
        self.iou_thresh = float(iou_thresh)
        self.hunt_active = bool(hunt_active)
        self.tracks = {}
        self.stationary_boxes = []
        self._ignored_tids = set()

    @property
    def ignored_count(self):
        return len(self._ignored_tids)

    def reset_stream(self):
        """Reset per-track state on seek/rewind while keeping learned parked-bay boxes."""
        self.tracks.clear()

    def _matches_stationary_slot(self, box):
        for sb in self.stationary_boxes:
            if _box_iou_xyxy(box, sb) >= self.iou_thresh:
                return True
        return False

    def _remember_stationary_slot(self, box):
        if self._matches_stationary_slot(box):
            return
        self.stationary_boxes.append([float(box[0]), float(box[1]), float(box[2]), float(box[3])])
        if len(self.stationary_boxes) > 80:
            self.stationary_boxes.pop(0)

    def filter_tracks(self, car_tracks, frame_idx, sim_ts):
        if not self.enabled:
            return list(car_tracks), 0

        f_idx = int(frame_idx or 0)
        ts_f = float(sim_ts or 0.0)
        incoming = []
        ignored_now = 0

        for tid, box, cls_id in car_tracks:
            bx1, by1, bx2, by2 = float(box[0]), float(box[1]), float(box[2]), float(box[3])
            cx = (bx1 + bx2) * 0.5
            cy = (by1 + by2) * 0.5
            diag = math.hypot(max(1.0, bx2 - bx1), max(1.0, by2 - by1))
            if self.hunt_active:
                move_thresh = max(28.0, diag * 0.18)
                required_hits = 1
            else:
                move_thresh = max(36.0, diag * 0.24)
                required_hits = 2

            tr = self.tracks.get(tid)
            if tr is None:
                in_slot = self._matches_stationary_slot(box)
                is_pre = (f_idx <= self.baseline_frames) or in_slot
                if f_idx <= self.baseline_frames:
                    self._remember_stationary_slot(box)
                tr = {
                    "first_box": [bx1, by1, bx2, by2],
                    "first_cx": cx,
                    "first_cy": cy,
                    "last_cx": cx,
                    "last_cy": cy,
                    "first_ts": ts_f,
                    "last_ts": ts_f,
                    "cum_move": 0.0,
                    "max_disp": 0.0,
                    "move_hits": 0,
                    "ever_moved": False,
                    "is_pre_parked": is_pre,
                }
                self.tracks[tid] = tr
            else:
                step_px = math.hypot(cx - tr["last_cx"], cy - tr["last_cy"])
                if step_px >= 6.0:
                    tr["cum_move"] += step_px
                disp_px = math.hypot(cx - tr["first_cx"], cy - tr["first_cy"])
                if disp_px > tr["max_disp"]:
                    tr["max_disp"] = disp_px
                tr["last_cx"] = cx
                tr["last_cy"] = cy
                tr["last_ts"] = ts_f
                if disp_px >= move_thresh:
                    tr["move_hits"] += 1
                    if tr["move_hits"] >= required_hits:
                        tr["ever_moved"] = True
                elif (not tr["ever_moved"]) and (ts_f - tr["first_ts"]) >= 3.0:
                    tr["is_pre_parked"] = True
                    self._remember_stationary_slot(box)

            if self.cam_role == "plate":
                keep = (not tr["is_pre_parked"]) or tr["ever_moved"]
            else:
                keep = (not tr["is_pre_parked"]) and tr["ever_moved"]

            if keep:
                incoming.append((tid, box, cls_id))
            else:
                ignored_now += 1
                self._ignored_tids.add(tid)

        # Prune stale tracks not seen for > 120s
        stale = [k for k, v in self.tracks.items() if (ts_f - v["last_ts"]) > 120.0]
        for k in stale:
            self.tracks.pop(k, None)

        return incoming, ignored_now


def _parse_rtsp_status(raw_text):
    first = (raw_text or "").splitlines()[0] if raw_text else ""
    m = re.match(r"RTSP/\d\.\d\s+(\d{3})", first.strip())
    return int(m.group(1)) if m else 0


def _build_rtsp_auth_header(www_auth, user, pwd, method, uri):
    import base64 as _b64
    import hashlib as _hl

    hdr = str(www_auth or "").strip()
    if hdr.lower().startswith("basic"):
        tok = _b64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        return f"Authorization: Basic {tok}\r\n"
    if hdr.lower().startswith("digest"):
        rm = re.search(r'realm="([^"]+)"', hdr, re.I)
        nm = re.search(r'nonce="([^"]+)"', hdr, re.I)
        qm = re.search(r'qop="([^"]+)"', hdr, re.I)
        if rm and nm:
            realm, nonce = rm.group(1), nm.group(1)
            ha1 = _hl.md5(f"{user}:{realm}:{pwd}".encode("utf-8")).hexdigest()
            ha2 = _hl.md5(f"{method}:{uri}".encode("utf-8")).hexdigest()
            qop_vals = [q.strip().lower() for q in (qm.group(1).split(",") if qm else [])]
            if "auth" in qop_vals:
                nc = "00000001"
                cnonce = "0a4f113b"
                resp = _hl.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}".encode("utf-8")).hexdigest()
                return (
                    f'Authorization: Digest username="{user}", realm="{realm}", '
                    f'nonce="{nonce}", uri="{uri}", qop=auth, nc={nc}, '
                    f'cnonce="{cnonce}", response="{resp}"\r\n'
                )
            resp = _hl.md5(f"{ha1}:{nonce}:{ha2}".encode("utf-8")).hexdigest()
            return (
                f'Authorization: Digest username="{user}", realm="{realm}", '
                f'nonce="{nonce}", uri="{uri}", response="{resp}"\r\n'
            )
    return ""


def preflight_nvr_rtsp(nvr_ip, rtsp_port, nvr_user, nvr_pass, cam_ch=1, mode="live", start_str="", end_str="", timeout=4.0):
    """Pure-stdlib RTSP pre-flight check so bad passwords, unreachable NVR, or missing clips fail fast with clear Thai reasons."""
    import socket as _sock

    ip = str(nvr_ip or "").strip()
    port = int(rtsp_port or 554)
    user = str(nvr_user or "admin").strip()
    pwd = str(nvr_pass or "")
    if not pwd.strip():
        return {"ok": False, "code": "NO_PASS", "message": "ยังไม่ได้ตั้งรหัสผ่าน NVR6 — เข้า ⚙️ ตั้งค่า NVR6 เพื่อใส่รหัสผ่าน"}
    if not ip:
        return {"ok": False, "code": "NO_IP", "message": "ยังไม่ได้ตั้งค่า IP ของ NVR6 — เข้า ⚙️ ตั้งค่า NVR6"}

    track = f"{int(cam_ch or 1)}01"
    if mode == "playback" and start_str and end_str:
        uri = f"rtsp://{ip}:{port}/Streaming/tracks/{track}?starttime={start_str}&endtime={end_str}"
    else:
        uri = f"rtsp://{ip}:{port}/Streaming/Channels/{track}"

    try:
        sock = _sock.create_connection((ip, port), timeout=float(timeout))
    except OSError:
        return {
            "ok": False,
            "code": "TCP_UNREACHABLE",
            "message": f"เชื่อมต่อ NVR6 ไม่ได้ ({ip}:{port}) — ตรวจสาย LAN/ไฟ NVR6 หรือเช็กว่าเครื่องกล้องอยู่วงเดียวกับ NVR6",
        }

    def _recv_resp(s):
        s.settimeout(float(timeout))
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 8192:
            chunk = s.recv(2048)
            if not chunk:
                break
            buf += chunk
        return buf.decode("latin1", errors="replace")

    try:
        req1 = f"DESCRIBE {uri} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\nUser-Agent: SOCVisionAI\r\n\r\n"
        sock.sendall(req1.encode("ascii", errors="replace"))
        resp = _recv_resp(sock)
        code = _parse_rtsp_status(resp)
        if code == 401:
            auth_lines = [ln.split(":", 1)[1].strip() for ln in resp.splitlines() if ln.lower().startswith("www-authenticate:")]
            www_auth = auth_lines[0] if auth_lines else ""
            # Prefer Digest if server offered multiple challenges
            for al in auth_lines:
                if al.lower().startswith("digest"):
                    www_auth = al
                    break
            auth_hdr = _build_rtsp_auth_header(www_auth, user, pwd, "DESCRIBE", uri)
            if auth_hdr:
                req2 = f"DESCRIBE {uri} RTSP/1.0\r\nCSeq: 2\r\nAccept: application/sdp\r\n{auth_hdr}User-Agent: SOCVisionAI\r\n\r\n"
                try:
                    sock.sendall(req2.encode("ascii", errors="replace"))
                    resp2 = _recv_resp(sock)
                    code2 = _parse_rtsp_status(resp2)
                    if code2:
                        code = code2
                    else:
                        # Clean EOF after 401: NVR closed TCP socket, retry on a fresh socket
                        raise OSError("clean EOF after 401")
                except OSError:
                    # Many NVRs close the TCP socket after 401 — retry on a fresh socket
                    try:
                        sock.close()
                    except Exception:
                        pass
                    sock = _sock.create_connection((ip, port), timeout=float(timeout))
                    sock.sendall(req2.encode("ascii", errors="replace"))
                    resp2 = _recv_resp(sock)
                    code = _parse_rtsp_status(resp2) or code
    except Exception:
        return {"ok": True, "code": "TCP_OK", "message": "TCP เชื่อมต่อ NVR6 ได้ (กำลังเปิดภาพผ่าน FFmpeg)"}
    finally:
        try:
            sock.close()
        except Exception:
            pass

    if code == 200:
        return {"ok": True, "code": "OK", "message": "เชื่อมต่อ NVR6 สำเร็จ"}
    if code == 401:
        return {"ok": False, "code": "AUTH_401", "message": "รหัสผ่านหรือชื่อผู้ใช้ NVR6 ไม่ถูกต้อง (RTSP 401) — ตรวจ User/Pass ใน ⚙️ ตั้งค่า NVR6"}
    if code in (404, 454):
        return {"ok": False, "code": "NO_RECORDING_404", "message": "ไม่พบคลิปย้อนหลังช่วงเวลาที่เลือกบน NVR6 (RTSP 404) — ตรวจวัน/เวลา หรือลองตั้ง 'ชดเชยเวลา Playback NVR (ชม.)' เป็น -7"}
    if code == 503:
        return {"ok": False, "code": "BUSY_503", "message": "NVR6 ช่องสตรีมเต็ม (RTSP 503) — ลดจำนวนกล้องหรือลองใหม่สักครู่"}
    return {"ok": True, "code": "TCP_OK", "message": "TCP เชื่อมต่อ NVR6 ได้ (กำลังเปิดภาพผ่าน FFmpeg)"}


def point_in_polygon(px, py, polygon):
    """Ray-casting check for normalized point (px, py) inside polygon [[x, y], ...]."""
    if not polygon or len(polygon) < 3:
        return False
    inside = False
    n = len(polygon)
    j = n - 1
    for i in range(n):
        xi, yi = float(polygon[i][0]), float(polygon[i][1])
        xj, yj = float(polygon[j][0]), float(polygon[j][1])
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _normalize_polygon(poly):
    out = []
    for pt in (poly or []):
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            try:
                x = max(0.0, min(1.0, float(pt[0])))
                y = max(0.0, min(1.0, float(pt[1])))
                out.append([round(x, 4), round(y, 4)])
            except (TypeError, ValueError):
                continue
    return out if len(out) >= 3 else []


def load_camera_zones(data_dir):
    if not data_dir:
        return {}
    path = os.path.join(str(data_dir), "camera_zones.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_camera_zones(data_dir, zones):
    os.makedirs(str(data_dir), exist_ok=True)
    clean = {}
    for cid, z in (zones or {}).items():
        if not isinstance(z, dict):
            continue
        inc = [p for p in (_normalize_polygon(p) for p in (z.get("include") or [])) if p]
        exc = [p for p in (_normalize_polygon(p) for p in (z.get("exclude") or [])) if p]
        if inc or exc:
            clean[str(cid).strip()] = {"include": inc, "exclude": exc}
    path = os.path.join(str(data_dir), "camera_zones.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return clean


def filter_boxes_by_zones(tracks, fw, fh, cam_zones=None, fp_zones=None, kind="car"):
    """Filter (tid, box[, cls_id]) tracks using exclude/include polygons and learned false-positive spots."""
    if not tracks or (not cam_zones and not fp_zones):
        return list(tracks or []), 0
    w = max(1.0, float(fw or 1))
    h = max(1.0, float(fh or 1))
    inc_polys = (cam_zones or {}).get("include") or []
    exc_polys = (cam_zones or {}).get("exclude") or []
    fps = [z for z in (fp_zones or []) if int(z.get("hits", 1)) >= 1 and (not z.get("kind") or z.get("kind") == kind)]
    kept = []
    dropped = 0
    for item in tracks:
        box = item[1]
        cx_n = ((float(box[0]) + float(box[2])) * 0.5) / w
        by_n = float(box[3]) / h
        if any(point_in_polygon(cx_n, by_n, p) for p in exc_polys):
            dropped += 1
            continue
        if any(((cx_n - float(z.get("cx", -1))) ** 2 + (by_n - float(z.get("cy", -1))) ** 2) ** 0.5 <= float(z.get("radius", 0.08)) for z in fps):
            dropped += 1
            continue
        if inc_polys and not any(point_in_polygon(cx_n, by_n, p) for p in inc_polys):
            dropped += 1
            continue
        kept.append(item)
    return kept, dropped
