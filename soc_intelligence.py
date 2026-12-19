"""SOC Vision AI — Local Edition Intelligence Engine (zero new pip dependencies).
Provides:
  - MotionGate: ultra-light grayscale diff gate so 24/7 watch skips static frames
  - PersonReIDEmbedder: privacy-safe outfit/body HSV+LAB embedding (NO face recognition)
  - IntelligenceDB: persistent SQLite WAL storing learned camera topology, hourly scene
    baselines, and text-only realtime/study reports
  - PersonRelayMesh: cross-camera person relay (car exit -> doorway -> hallway/room)
"""
import json
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime

try:
    import cv2
except ImportError:
    cv2 = None

try:
    import numpy as np
except ImportError:
    np = None


def _cosine_sim(v1, v2):
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    if np is not None:
        a = np.asarray(v1, dtype=np.float32)
        b = np.asarray(v2, dtype=np.float32)
        na = float(np.linalg.norm(a))
        nb = float(np.linalg.norm(b))
        if na <= 1e-8 or nb <= 1e-8:
            return 0.0
        return max(0.0, min(1.0, float(np.dot(a, b) / (na * nb))))
    dot = 0.0
    na2 = 0.0
    nb2 = 0.0
    for x, y in zip(v1, v2):
        fx = float(x)
        fy = float(y)
        dot += fx * fy
        na2 += fx * fx
        nb2 += fy * fy
    denom = math.sqrt(na2) * math.sqrt(nb2)
    if denom <= 1e-8:
        return 0.0
    return max(0.0, min(1.0, dot / denom))


def _ema_vec(old_v, new_v, alpha=0.25):
    if not old_v or len(old_v) != len(new_v):
        return [round(float(x), 4) for x in new_v]
    if np is not None:
        a = np.asarray(old_v, dtype=np.float32)
        b = np.asarray(new_v, dtype=np.float32)
        m = (1.0 - alpha) * a + alpha * b
        n = float(np.linalg.norm(m))
        if n > 1e-8:
            m = m / n
        return [round(float(x), 4) for x in m.tolist()]
    m_list = [(1.0 - alpha) * float(a) + alpha * float(b) for a, b in zip(old_v, new_v)]
    n = math.sqrt(sum(x * x for x in m_list))
    if n > 1e-8:
        m_list = [x / n for x in m_list]
    return [round(float(x), 4) for x in m_list]


def _norm_outfit(outfit):
    return re.sub(r"\s+", "", str(outfit or "").strip().lower())


class MotionGate:
    """Per-camera lightweight grayscale frame-diff gate to skip YOLO on static frames."""

    def __init__(self, diff_thresh=22, min_ratio=0.008, width=160, height=90):
        self.diff_thresh = int(diff_thresh)
        self.min_ratio = float(min_ratio)
        self.width = int(width)
        self.height = int(height)
        self._lock = threading.Lock()
        self._prev = {}
        self.frames_total = 0
        self.frames_skipped = 0

    def has_motion(self, cam_id, frame_bgr):
        if cv2 is None or np is None:
            return True
        if frame_bgr is None or not hasattr(frame_bgr, "size") or frame_bgr.size == 0:
            return False
        small = cv2.resize(frame_bgr, (self.width, self.height), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        key = str(cam_id or "")
        with self._lock:
            self.frames_total += 1
            prev = self._prev.get(key)
            self._prev[key] = gray
            if prev is None:
                return True
            diff = cv2.absdiff(prev, gray)
            changed = int(np.count_nonzero(diff >= self.diff_thresh))
            ratio = float(changed) / float(self.width * self.height)
            if ratio < self.min_ratio:
                self.frames_skipped += 1
                return False
            return True

    def skip_pct(self):
        with self._lock:
            if self.frames_total <= 0:
                return 0.0
            return round((self.frames_skipped / float(self.frames_total)) * 100.0, 1)


class PersonReIDEmbedder:
    """Privacy-safe body/outfit HSV+LAB descriptor (no face recognition, 96-dim L2-normalized)."""

    backend_name = "outfit-hsv-lab"

    @staticmethod
    def _part_hist(crop_bgr):
        if crop_bgr is None or crop_bgr.size == 0:
            return np.zeros(32, dtype=np.float32)
        resized = cv2.resize(crop_bgr, (64, 64), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(resized, cv2.COLOR_BGR2HSV)
        lab = cv2.cvtColor(resized, cv2.COLOR_BGR2LAB)
        h_h = cv2.calcHist([hsv], [0], None, [12], [0, 180]).flatten()
        h_s = cv2.calcHist([hsv], [1], None, [6], [0, 256]).flatten()
        h_v = cv2.calcHist([hsv], [2], None, [4], [0, 256]).flatten()
        h_a = cv2.calcHist([lab], [1], None, [5], [0, 256]).flatten()
        h_b = cv2.calcHist([lab], [2], None, [5], [0, 256]).flatten()
        vec = np.concatenate([h_h, h_s, h_v, h_a, h_b]).astype(np.float32)
        s = float(np.sum(vec))
        if s > 1e-6:
            vec /= s
        return vec

    def embed(self, crop_bgr):
        if cv2 is None or np is None:
            return None, self.backend_name
        if crop_bgr is None or not hasattr(crop_bgr, "shape") or crop_bgr.size == 0:
            return None, self.backend_name
        h, w = crop_bgr.shape[:2]
        if h < 12 or w < 8:
            return None, self.backend_name
        upper = crop_bgr[int(h * 0.15):max(int(h * 0.15) + 2, int(h * 0.52)), :]
        lower = crop_bgr[int(h * 0.52):max(int(h * 0.52) + 2, int(h * 0.90)), :]
        full = np.concatenate([
            self._part_hist(upper),
            self._part_hist(lower),
            self._part_hist(crop_bgr),
        ]).astype(np.float32)
        norm = float(np.linalg.norm(full))
        if norm > 1e-8:
            full /= norm
        return [round(float(x), 4) for x in full.tolist()], self.backend_name


class IntelligenceDB:
    """Thread-safe SQLite WAL for auto-topology, hourly baselines, and text-only reports."""

    def __init__(self, data_dir):
        self.data_dir = os.path.abspath(data_dir or "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "soc_vision_intel.db")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS camera_transitions (
                    from_cam TEXT NOT NULL,
                    to_cam TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    avg_sec REAL NOT NULL DEFAULT 0,
                    min_sec REAL NOT NULL DEFAULT 0,
                    max_sec REAL NOT NULL DEFAULT 0,
                    last_seen INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (from_cam, to_cam)
                );
                CREATE TABLE IF NOT EXISTS camera_baselines (
                    cam_id TEXT NOT NULL,
                    hour INTEGER NOT NULL,
                    samples INTEGER NOT NULL DEFAULT 0,
                    avg_cars REAL NOT NULL DEFAULT 0,
                    avg_persons REAL NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (cam_id, hour)
                );
                CREATE TABLE IF NOT EXISTS study_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at INTEGER NOT NULL,
                    cam_id TEXT NOT NULL DEFAULT '',
                    report_type TEXT NOT NULL DEFAULT 'study',
                    summary TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS false_positive_zones (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cam_id TEXT NOT NULL,
                    cx REAL NOT NULL,
                    cy REAL NOT NULL,
                    radius REAL NOT NULL DEFAULT 0.08,
                    kind TEXT NOT NULL DEFAULT 'person',
                    reason TEXT NOT NULL DEFAULT '',
                    hits INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL
                );
                """
            )
            self._conn.commit()

    def record_transition(self, from_cam, to_cam, delta_sec):
        fc = str(from_cam or "").strip().upper()
        tc = str(to_cam or "").strip().upper()
        dt = float(delta_sec or 0.0)
        if not fc or not tc or fc == tc or dt < 1.0 or dt > 300.0:
            return False
        now_ms = int(time.time() * 1000)
        with self._lock:
            row = self._conn.execute(
                "SELECT count, avg_sec, min_sec, max_sec FROM camera_transitions WHERE from_cam = ? AND to_cam = ?",
                (fc, tc),
            ).fetchone()
            if row:
                cnt = int(row["count"]) + 1
                avg_s = ((float(row["avg_sec"]) * int(row["count"])) + dt) / float(cnt)
                min_s = min(float(row["min_sec"]), dt)
                max_s = max(float(row["max_sec"]), dt)
                self._conn.execute(
                    "UPDATE camera_transitions SET count=?, avg_sec=?, min_sec=?, max_sec=?, last_seen=? WHERE from_cam=? AND to_cam=?",
                    (cnt, round(avg_s, 2), round(min_s, 2), round(max_s, 2), now_ms, fc, tc),
                )
            else:
                self._conn.execute(
                    "INSERT INTO camera_transitions (from_cam, to_cam, count, avg_sec, min_sec, max_sec, last_seen) VALUES (?, ?, 1, ?, ?, ?, ?)",
                    (fc, tc, round(dt, 2), round(dt, 2), round(dt, 2), now_ms),
                )
            self._conn.commit()
        return True

    def get_topology_score(self, cam_a, cam_b):
        ca = str(cam_a or "").strip().upper()
        cb = str(cam_b or "").strip().upper()
        if not ca or not cb:
            return 0.45
        if ca == cb:
            return 1.0
        with self._lock:
            row = self._conn.execute(
                "SELECT count FROM camera_transitions WHERE (from_cam=? AND to_cam=?) OR (from_cam=? AND to_cam=?)",
                (ca, cb, cb, ca),
            ).fetchone()
        if row and int(row["count"]) > 0:
            return round(min(0.95, 0.55 + 0.08 * int(row["count"])), 3)
        return 0.45

    def get_topology(self, limit=40):
        lim = max(1, min(200, int(limit or 40)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT from_cam, to_cam, count, avg_sec, min_sec, max_sec, last_seen FROM camera_transitions ORDER BY count DESC, last_seen DESC LIMIT ?",
                (lim,),
            ).fetchall()
        return [
            {
                "fromCam": r["from_cam"],
                "toCam": r["to_cam"],
                "count": int(r["count"]),
                "avgSec": round(float(r["avg_sec"]), 1),
                "minSec": round(float(r["min_sec"]), 1),
                "maxSec": round(float(r["max_sec"]), 1),
                "lastSeen": int(r["last_seen"]),
            }
            for r in rows
        ]

    def update_baseline(self, cam_id, hour, cars, persons):
        cid = str(cam_id or "").strip().upper()
        if not cid:
            return False, ""
        hr = max(0, min(23, int(hour)))
        cars_f = max(0.0, float(cars or 0))
        per_f = max(0.0, float(persons or 0))
        now_ms = int(time.time() * 1000)
        is_anomaly = False
        reason = ""

        with self._lock:
            row = self._conn.execute(
                "SELECT samples, avg_cars, avg_persons FROM camera_baselines WHERE cam_id=? AND hour=?",
                (cid, hr),
            ).fetchone()
            if row:
                samples = int(row["samples"])
                avg_c = float(row["avg_cars"])
                avg_p = float(row["avg_persons"])
                if samples >= 10:
                    if per_f >= max(2.0, avg_p * 3.0 + 1.5):
                        is_anomaly = True
                        reason = f"คนหนาแน่นผิดปกติที่ {cid} ({int(per_f)} คน · ปกติช่วง {hr:02d}:00 เฉลี่ย {avg_p:.1f} คน)"
                    elif avg_p < 0.25 and per_f >= 1.0 and (hr >= 22 or hr <= 5):
                        is_anomaly = True
                        reason = f"พบคนเดินช่วงกลางคืนผิดปกติที่ {cid} ({hr:02d}:00 ปกติเฉลี่ย {avg_p:.2f} คน)"
                new_n = samples + 1
                new_avg_c = ((avg_c * samples) + cars_f) / float(new_n)
                new_avg_p = ((avg_p * samples) + per_f) / float(new_n)
                self._conn.execute(
                    "UPDATE camera_baselines SET samples=?, avg_cars=?, avg_persons=?, updated_at=? WHERE cam_id=? AND hour=?",
                    (new_n, round(new_avg_c, 3), round(new_avg_p, 3), now_ms, cid, hr),
                )
            else:
                self._conn.execute(
                    "INSERT INTO camera_baselines (cam_id, hour, samples, avg_cars, avg_persons, updated_at) VALUES (?, ?, 1, ?, ?, ?)",
                    (cid, hr, round(cars_f, 3), round(per_f, 3), now_ms),
                )
            self._conn.commit()
        return is_anomaly, reason

    def add_report(self, report_type, cam_id, summary, details=None):
        sum_txt = str(summary or "").strip()[:300]
        if not sum_txt:
            return None
        now_ms = int(time.time() * 1000)
        rtype = str(report_type or "study").strip()[:32]
        cid = str(cam_id or "").strip().upper()[:32]
        det_json = json.dumps(details if isinstance(details, dict) else {}, ensure_ascii=False)[:1000]
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO study_reports (created_at, cam_id, report_type, summary, details_json) VALUES (?, ?, ?, ?, ?)",
                (now_ms, cid, rtype, sum_txt, det_json),
            )
            rid = cur.lastrowid
            self._conn.execute(
                "DELETE FROM study_reports WHERE id NOT IN (SELECT id FROM study_reports ORDER BY id DESC LIMIT 500)"
            )
            self._conn.commit()
        return {
            "id": int(rid),
            "createdAt": now_ms,
            "camId": cid,
            "type": rtype,
            "summary": sum_txt,
        }

    def list_reports(self, limit=60):
        lim = max(1, min(200, int(limit or 60)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, created_at, cam_id, report_type, summary, details_json FROM study_reports ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
        out = []
        for r in rows:
            try:
                det = json.loads(r["details_json"] or "{}")
            except Exception:
                det = {}
            out.append({
                "id": int(r["id"]),
                "createdAt": int(r["created_at"]),
                "camId": r["cam_id"],
                "type": r["report_type"],
                "summary": r["summary"],
                "details": det,
            })
        return out

    def get_outbound_weights(self, src_cam):
        cid = str(src_cam or "").strip()
        if not cid:
            return {}
        with self._lock:
            rows = self._conn.execute(
                "SELECT to_cam, count, avg_sec FROM camera_transitions WHERE from_cam = ?",
                (cid,),
            ).fetchall()
        return {str(r[0]): (int(r[1]), float(r[2])) for r in rows}

    def record_false_positive(self, cam_id, cx=0.5, cy=0.5, radius=0.08, kind="person", reason=""):
        cid = str(cam_id or "").strip()
        if not cid:
            return None
        cx_f = max(0.0, min(1.0, float(cx if cx is not None else 0.5)))
        cy_f = max(0.0, min(1.0, float(cy if cy is not None else 0.5)))
        rad_f = max(0.02, min(0.4, float(radius or 0.08)))
        k_str = str(kind or "person").strip().lower()
        r_str = str(reason or "").strip()[:160]
        now_ms = int(time.time() * 1000)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, cx, cy, radius, hits FROM false_positive_zones WHERE cam_id = ? AND kind = ?",
                (cid, k_str),
            ).fetchall()
            for r in rows:
                dist = ((cx_f - float(r["cx"])) ** 2 + (cy_f - float(r["cy"])) ** 2) ** 0.5
                if dist <= 0.06:
                    new_hits = int(r["hits"]) + 1
                    self._conn.execute(
                        "UPDATE false_positive_zones SET hits=?, reason=? WHERE id=?",
                        (new_hits, r_str or "", int(r["id"])),
                    )
                    self._conn.commit()
                    return {
                        "id": int(r["id"]), "camId": cid, "cx": float(r["cx"]),
                        "cy": float(r["cy"]), "radius": float(r["radius"]),
                        "kind": k_str, "reason": r_str, "hits": new_hits,
                    }
            cur = self._conn.execute(
                "INSERT INTO false_positive_zones (cam_id, cx, cy, radius, kind, reason, hits, created_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (cid, round(cx_f, 4), round(cy_f, 4), round(rad_f, 4), k_str, r_str, now_ms),
            )
            self._conn.commit()
            return {
                "id": int(cur.lastrowid), "camId": cid, "cx": round(cx_f, 4),
                "cy": round(cy_f, 4), "radius": round(rad_f, 4),
                "kind": k_str, "reason": r_str, "hits": 1,
            }

    def get_false_positives(self, cam_id, kind=""):
        cid = str(cam_id or "").strip()
        if not cid:
            return []
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    "SELECT id, cam_id, cx, cy, radius, kind, reason, hits FROM false_positive_zones WHERE cam_id = ? AND kind = ? ORDER BY hits DESC, id DESC",
                    (cid, str(kind).strip().lower()),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, cam_id, cx, cy, radius, kind, reason, hits FROM false_positive_zones WHERE cam_id = ? ORDER BY hits DESC, id DESC",
                    (cid,),
                ).fetchall()
        return [
            {
                "id": int(r["id"]), "camId": str(r["cam_id"]), "cx": float(r["cx"]),
                "cy": float(r["cy"]), "radius": float(r["radius"]),
                "kind": str(r["kind"]), "reason": str(r["reason"]), "hits": int(r["hits"]),
            }
            for r in rows
        ]

    def list_false_positives(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, cam_id, cx, cy, radius, kind, reason, hits FROM false_positive_zones ORDER BY hits DESC, id DESC LIMIT 500"
            ).fetchall()
        return [
            {
                "id": int(r["id"]), "camId": str(r["cam_id"]), "cx": float(r["cx"]),
                "cy": float(r["cy"]), "radius": float(r["radius"]),
                "kind": str(r["kind"]), "reason": str(r["reason"]), "hits": int(r["hits"]),
            }
            for r in rows
        ]

    def clear_false_positives(self, cam_id=""):
        cid = str(cam_id or "").strip()
        with self._lock:
            if cid:
                cur = self._conn.execute("DELETE FROM false_positive_zones WHERE cam_id = ?", (cid,))
            else:
                cur = self._conn.execute("DELETE FROM false_positive_zones")
            self._conn.commit()
            return int(cur.rowcount or 0)

    def get_summary(self):
        with self._lock:
            rep_n = int(self._conn.execute("SELECT COUNT(*) FROM study_reports").fetchone()[0])
            link_n = int(self._conn.execute("SELECT COUNT(*) FROM camera_transitions").fetchone()[0])
            base_n = int(self._conn.execute("SELECT COUNT(*) FROM camera_baselines").fetchone()[0])
            fp_n = int(self._conn.execute("SELECT COUNT(*) FROM false_positive_zones").fetchone()[0])
        return {
            "reportsCount": rep_n,
            "learnedLinks": link_n,
            "baselineCells": base_n,
            "falsePositivesCount": fp_n,
        }

    def export_snapshot(self, report_limit=300):
        lim = max(1, min(500, int(report_limit or 300)))
        with self._lock:
            t_rows = self._conn.execute(
                "SELECT from_cam, to_cam, count, avg_sec, min_sec, max_sec, last_seen FROM camera_transitions ORDER BY count DESC, last_seen DESC LIMIT 500"
            ).fetchall()
            b_rows = self._conn.execute(
                "SELECT cam_id, hour, samples, avg_cars, avg_persons, updated_at FROM camera_baselines ORDER BY cam_id ASC, hour ASC LIMIT 2000"
            ).fetchall()
            r_rows = self._conn.execute(
                "SELECT created_at, cam_id, report_type, summary, details_json FROM study_reports ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
        return {
            "transitions": [
                {
                    "from_cam": r["from_cam"],
                    "to_cam": r["to_cam"],
                    "count": int(r["count"] or 0),
                    "avg_sec": float(r["avg_sec"] or 0.0),
                    "min_sec": float(r["min_sec"] or 0.0),
                    "max_sec": float(r["max_sec"] or 0.0),
                    "last_seen": int(r["last_seen"] or 0),
                }
                for r in t_rows
            ],
            "baselines": [
                {
                    "cam_id": r["cam_id"],
                    "hour": int(r["hour"] or 0),
                    "samples": int(r["samples"] or 0),
                    "avg_cars": float(r["avg_cars"] or 0.0),
                    "avg_persons": float(r["avg_persons"] or 0.0),
                    "updated_at": int(r["updated_at"] or 0),
                }
                for r in b_rows
            ],
            "reports": [
                {
                    "created_at": int(r["created_at"] or 0),
                    "cam_id": r["cam_id"] or "",
                    "report_type": r["report_type"] or "study",
                    "summary": r["summary"] or "",
                    "details_json": r["details_json"] or "{}",
                }
                for r in r_rows
            ],
        }

    def import_snapshot(self, payload):
        if not isinstance(payload, dict):
            return {"transitions": 0, "baselines": 0, "reports": 0}
        t_items = payload.get("transitions") if isinstance(payload.get("transitions"), list) else []
        b_items = payload.get("baselines") if isinstance(payload.get("baselines"), list) else []
        r_items = payload.get("reports") if isinstance(payload.get("reports"), list) else []

        t_cnt = 0
        b_cnt = 0
        r_cnt = 0
        with self._lock:
            for item in t_items:
                if not isinstance(item, dict):
                    continue
                fc = str(item.get("from_cam") or "").strip().upper()[:32]
                tc = str(item.get("to_cam") or "").strip().upper()[:32]
                if not fc or not tc or fc == tc:
                    continue
                try:
                    cnt = max(1, int(item.get("count") or 1))
                    avg_s = float(item.get("avg_sec") or 0.0)
                    min_s = float(item.get("min_sec") or avg_s)
                    max_s = float(item.get("max_sec") or avg_s)
                    last_s = int(item.get("last_seen") or 0)
                except (TypeError, ValueError):
                    continue
                row = self._conn.execute(
                    "SELECT count, avg_sec, min_sec, max_sec, last_seen FROM camera_transitions WHERE from_cam=? AND to_cam=?",
                    (fc, tc),
                ).fetchone()
                if not row:
                    self._conn.execute(
                        "INSERT INTO camera_transitions (from_cam, to_cam, count, avg_sec, min_sec, max_sec, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (fc, tc, cnt, round(avg_s, 2), round(min_s, 2), round(max_s, 2), last_s),
                    )
                    t_cnt += 1
                else:
                    old_cnt = int(row["count"] or 0)
                    old_last = int(row["last_seen"] or 0)
                    if cnt > old_cnt or last_s > old_last:
                        new_cnt = max(old_cnt, cnt)
                        new_avg = avg_s if cnt >= old_cnt else float(row["avg_sec"] or avg_s)
                        new_min = min(float(row["min_sec"] or min_s), min_s)
                        new_max = max(float(row["max_sec"] or max_s), max_s)
                        new_last = max(old_last, last_s)
                        self._conn.execute(
                            "UPDATE camera_transitions SET count=?, avg_sec=?, min_sec=?, max_sec=?, last_seen=? WHERE from_cam=? AND to_cam=?",
                            (new_cnt, round(new_avg, 2), round(new_min, 2), round(new_max, 2), new_last, fc, tc),
                        )
                        t_cnt += 1

            for item in b_items:
                if not isinstance(item, dict):
                    continue
                cid = str(item.get("cam_id") or "").strip().upper()[:32]
                if not cid:
                    continue
                try:
                    hr = max(0, min(23, int(item.get("hour") or 0)))
                    samples = max(1, int(item.get("samples") or 1))
                    avg_c = max(0.0, float(item.get("avg_cars") or 0.0))
                    avg_p = max(0.0, float(item.get("avg_persons") or 0.0))
                    upd = int(item.get("updated_at") or 0)
                except (TypeError, ValueError):
                    continue
                row = self._conn.execute(
                    "SELECT samples, updated_at FROM camera_baselines WHERE cam_id=? AND hour=?",
                    (cid, hr),
                ).fetchone()
                if not row:
                    self._conn.execute(
                        "INSERT INTO camera_baselines (cam_id, hour, samples, avg_cars, avg_persons, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (cid, hr, samples, round(avg_c, 3), round(avg_p, 3), upd),
                    )
                    b_cnt += 1
                elif samples > int(row["samples"] or 0) or upd > int(row["updated_at"] or 0):
                    self._conn.execute(
                        "UPDATE camera_baselines SET samples=?, avg_cars=?, avg_persons=?, updated_at=? WHERE cam_id=? AND hour=?",
                        (samples, round(avg_c, 3), round(avg_p, 3), upd, cid, hr),
                    )
                    b_cnt += 1

            for item in reversed(r_items):
                if not isinstance(item, dict):
                    continue
                sum_txt = str(item.get("summary") or "").strip()[:300]
                if not sum_txt:
                    continue
                cid = str(item.get("cam_id") or "").strip().upper()[:32]
                rtype = str(item.get("report_type") or "study").strip()[:32]
                try:
                    created_at = int(item.get("created_at") or 0)
                except (TypeError, ValueError):
                    created_at = 0
                det_raw = item.get("details_json")
                det_json = det_raw if isinstance(det_raw, str) else json.dumps(det_raw if isinstance(det_raw, dict) else {}, ensure_ascii=False)
                det_json = det_json[:1000]
                exists = self._conn.execute(
                    "SELECT 1 FROM study_reports WHERE created_at=? AND cam_id=? AND summary=? LIMIT 1",
                    (created_at, cid, sum_txt),
                ).fetchone()
                if not exists:
                    self._conn.execute(
                        "INSERT INTO study_reports (created_at, cam_id, report_type, summary, details_json) VALUES (?, ?, ?, ?, ?)",
                        (created_at, cid, rtype, sum_txt, det_json),
                    )
                    r_cnt += 1

            if r_cnt > 0:
                self._conn.execute(
                    "DELETE FROM study_reports WHERE id NOT IN (SELECT id FROM study_reports ORDER BY created_at DESC, id DESC LIMIT 500)"
                )
            self._conn.commit()
        return {"transitions": t_cnt, "baselines": b_cnt, "reports": r_cnt}

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass


class PersonRelayMesh:
    """Tracks active people across building cameras (car exit -> doorway -> hallway -> room)."""

    def __init__(self, intel_db=None, match_threshold=0.72):
        self.intel_db = intel_db
        self.match_threshold = float(match_threshold)
        self._lock = threading.RLock()
        self._tracks = []
        self._seq = 0

    def observe_person(self, cam_id, ts, emb, outfit="", plate="", vehicle_key="", max_gap_sec=180.0):
        cid = str(cam_id or "").strip().upper()
        if not cid or not emb:
            return None
        now_ts = float(ts or time.time())
        outfit_clean = str(outfit or "").strip()[:48]
        outfit_norm = _norm_outfit(outfit_clean)
        plate_clean = str(plate or "").strip()[:32]
        vkey = str(vehicle_key or "").strip()[:48]

        with self._lock:
            self._tracks = [t for t in self._tracks if (now_ts - t["last_ts"]) <= max_gap_sec]
            best = None
            best_score = 0.0
            for t in self._tracks:
                if t["last_cam"] == cid and (now_ts - t["last_ts"]) < 0.8:
                    continue
                sim = _cosine_sim(t["emb"], emb)
                topo = self.intel_db.get_topology_score(t["last_cam"], cid) if self.intel_db else 0.45
                o_bonus = 0.0
                if outfit_norm and t["outfit_norm"]:
                    o_bonus = 1.0 if (outfit_norm == t["outfit_norm"] or outfit_norm in t["outfit_norm"] or t["outfit_norm"] in outfit_norm) else 0.0
                score = (0.68 * sim) + (0.20 * topo) + (0.12 * o_bonus)
                if score > best_score:
                    best_score = score
                    best = t

            relayed = False
            report_text = ""
            if best is not None and best_score >= self.match_threshold:
                prev_cam = best["last_cam"]
                delta = now_ts - best["last_ts"]
                best["emb"] = _ema_vec(best["emb"], emb, alpha=0.25)
                best["last_ts"] = now_ts
                best["match_score"] = int(round(best_score * 100))
                if outfit_clean and not best["outfit"]:
                    best["outfit"] = outfit_clean
                    best["outfit_norm"] = outfit_norm
                if plate_clean and not best["plate"]:
                    best["plate"] = plate_clean
                if vkey and not best["vehicle_key"]:
                    best["vehicle_key"] = vkey
                if prev_cam != cid and 1.0 <= delta <= max_gap_sec:
                    best["last_cam"] = cid
                    best["route"].append(cid)
                    if len(best["route"]) > 12:
                        best["route"] = best["route"][-12:]
                    relayed = True
                    if self.intel_db is not None:
                        self.intel_db.record_transition(prev_cam, cid, delta)
                        who = best["outfit"] or "บุคคล"
                        car_txt = f" (ลงจากรถ {best['plate']})" if best["plate"] else ""
                        report_text = f"🚶 ติดตามต่อเนื่อง{car_txt}: {who} เดิน {prev_cam} → {cid} ({int(round(delta))} วิ · ความตรง {best['match_score']}%)"
                        self.intel_db.add_report(
                            "person_relay", cid, report_text,
                            {"personKey": best["person_key"], "plate": best["plate"], "route": list(best["route"]), "deltaSec": round(delta, 1)},
                        )
                return {
                    "personKey": best["person_key"],
                    "plate": best["plate"],
                    "outfit": best["outfit"],
                    "route": list(best["route"]),
                    "matchScore": best["match_score"],
                    "relayed": relayed,
                    "report": report_text,
                }

            self._seq += 1
            pkey = f"P-{self._seq:04d}"
            track = {
                "person_key": pkey,
                "plate": plate_clean,
                "vehicle_key": vkey,
                "outfit": outfit_clean,
                "outfit_norm": outfit_norm,
                "emb": [round(float(x), 4) for x in emb],
                "route": [cid],
                "first_ts": now_ts,
                "last_ts": now_ts,
                "last_cam": cid,
                "match_score": 100,
            }
            self._tracks.append(track)
            if len(self._tracks) > 120:
                self._tracks = self._tracks[-120:]
            return {
                "personKey": pkey,
                "plate": plate_clean,
                "outfit": outfit_clean,
                "route": [cid],
                "matchScore": 100,
                "relayed": False,
                "report": "",
            }

    def get_active_journeys(self, limit=12):
        lim = max(1, min(40, int(limit or 12)))
        with self._lock:
            items = sorted(self._tracks, key=lambda t: t["last_ts"], reverse=True)[:lim]
            return [
                {
                    "personKey": t["person_key"],
                    "plate": t["plate"],
                    "outfit": t["outfit"] or "บุคคล",
                    "route": list(t["route"]),
                    "lastCam": t["last_cam"],
                    "matchScore": int(t["match_score"]),
                    "lastSeen": int(t["last_ts"] * 1000),
                }
                for t in items
            ]
