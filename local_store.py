"""SOC Vision AI — Local SQLite + Disk Capture Storage (zero cloud deps).
Stores detection events, hospital staff whitelist, and dual-shot JPEGs under data/.
"""
import base64
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from datetime import date as dt_date, datetime, timedelta, timezone

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CAM_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
_ID_CLEAN_RE = re.compile(r"[^a-zA-Z0-9_-]")
_FILE_RE = re.compile(r"^[a-zA-Z0-9._-]+\.(jpg|jpeg|png)$", re.IGNORECASE)
_B64_IMG_RE = re.compile(r"^data:image/(jpeg|jpg|png);base64,(.+)$", re.IGNORECASE | re.DOTALL)
_PLATE_NORM_RE = re.compile(r"[\s\-_.,]+")
_BKK_TZ = timezone(timedelta(hours=7))


def sanitize_date(raw):
    s = str(raw or "").strip()
    return s if _DATE_RE.match(s) else ""


def sanitize_id(raw):
    s = _ID_CLEAN_RE.sub("", str(raw or "").strip())[:48]
    if s:
        return s
    return f"ev_{int(time.time() * 1000):x}_{secrets.token_hex(2)}"


def clean_str(raw, max_len=120):
    if raw is None:
        return ""
    return str(raw).strip()[:max_len]


def clean_cameras(raw):
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        c = str(item or "").strip().upper()
        if _CAM_RE.match(c) and c not in out:
            out.append(c)
        if len(out) >= 64:
            break
    return out


def normalize_plate(raw):
    return _PLATE_NORM_RE.sub("", str(raw or "")).upper()


def parse_staff_lines(text):
    out = []
    for line in str(text or "").splitlines():
        trimmed = line.strip()
        if not trimmed or trimmed.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[,\t|]+", trimmed)]
        if not parts or not parts[0]:
            continue
        plate = parts[0][:32]
        out.append({
            "plate": plate,
            "norm": normalize_plate(plate),
            "name": (parts[1] if len(parts) > 1 and parts[1] else "เจ้าหน้าที่")[:80],
            "dept": (parts[2] if len(parts) > 2 else "")[:60],
        })
    return out


def normalize_event(raw):
    e = raw if isinstance(raw, dict) else {}
    now_ms = int(time.time() * 1000)
    try:
        captured_at = int(float(e.get("capturedAt") or now_ms))
    except Exception:
        captured_at = now_ms
    iso_date = sanitize_date(e.get("date"))
    if not iso_date:
        iso_date = datetime.fromtimestamp(captured_at / 1000.0, tz=_BKK_TZ).strftime("%Y-%m-%d")
    status = e.get("status") if e.get("status") in ("pending", "verified", "alert", "ignored") else "pending"
    staff_name = clean_str(e.get("staffName"), 80)

    def _clamp(val, lo, hi):
        try:
            return max(lo, min(hi, int(round(float(val or 0)))))
        except Exception:
            return lo

    return {
        "id": sanitize_id(e.get("id")),
        "date": iso_date,
        "capturedAt": captured_at,
        "plate": clean_str(e.get("plate"), 32),
        "province": clean_str(e.get("province"), 40),
        "plateConf": _clamp(e.get("plateConf"), 0, 100),
        "entryCam": clean_str(e.get("entryCam") or e.get("cameraId"), 32),
        "parkCam": clean_str(e.get("parkCam"), 32),
        "zone": clean_str(e.get("zone"), 40),
        "vehicleType": clean_str(e.get("vehicleType") or "รถยนต์", 24),
        "vehicleColor": clean_str(e.get("vehicleColor"), 24),
        "routePath": clean_cameras(e.get("routePath")),
        "matchScore": _clamp(e.get("matchScore"), 0, 100),
        "matchReason": clean_str(e.get("matchReason"), 120),
        "exitProof": clean_str(e.get("exitProof"), 40),
        "visitCount": _clamp(e.get("visitCount"), 0, 99999),
        "driverMatch": clean_str(e.get("driverMatch"), 80),
        "driverOutfit": clean_str(e.get("driverOutfit"), 80),
        "staffName": staff_name,
        "staffDept": clean_str(e.get("staffDept"), 60),
        "isStaff": bool(e.get("isStaff")) or bool(staff_name),
        "status": status,
        "note": clean_str(e.get("note"), 240),
        "carImg": str(e.get("carImg") or "").strip(),
        "personImg": str(e.get("personImg") or "").strip(),
        "source": clean_str(e.get("source") or "rtsp-agent", 32),
    }


class LocalStore:
    """SQLite + disk capture storage under data/."""

    def __init__(self, data_dir):
        self.data_dir = os.path.abspath(data_dir)
        self.captures_dir = os.path.join(self.data_dir, "captures")
        self.db_path = os.path.join(self.data_dir, "soc_vision_local.db")
        os.makedirs(self.captures_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    id TEXT PRIMARY KEY,
                    date TEXT NOT NULL,
                    captured_at INTEGER NOT NULL,
                    plate TEXT DEFAULT '',
                    province TEXT DEFAULT '',
                    plate_conf INTEGER DEFAULT 0,
                    entry_cam TEXT DEFAULT '',
                    park_cam TEXT DEFAULT '',
                    zone TEXT DEFAULT '',
                    vehicle_type TEXT DEFAULT 'รถยนต์',
                    vehicle_color TEXT DEFAULT '',
                    route_path TEXT DEFAULT '[]',
                    match_score INTEGER DEFAULT 0,
                    match_reason TEXT DEFAULT '',
                    exit_proof TEXT DEFAULT '',
                    visit_count INTEGER DEFAULT 0,
                    driver_match TEXT DEFAULT '',
                    driver_outfit TEXT DEFAULT '',
                    staff_name TEXT DEFAULT '',
                    staff_dept TEXT DEFAULT '',
                    is_staff INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'pending',
                    note TEXT DEFAULT '',
                    car_img TEXT DEFAULT '',
                    person_img TEXT DEFAULT '',
                    source TEXT DEFAULT 'rtsp-agent',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_date_cap ON events(date, captured_at DESC);
                CREATE INDEX IF NOT EXISTS idx_events_cap ON events(captured_at DESC);

                CREATE TABLE IF NOT EXISTS staff_plates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plate TEXT NOT NULL,
                    norm TEXT NOT NULL,
                    name TEXT NOT NULL,
                    dept TEXT DEFAULT '',
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_staff_norm ON staff_plates(norm);
            """)
            self._conn.commit()

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _row_to_event(self, row):
        try:
            rp = json.loads(row["route_path"] or "[]")
            if not isinstance(rp, list):
                rp = []
        except Exception:
            rp = []
        return {
            "id": row["id"],
            "date": row["date"],
            "capturedAt": int(row["captured_at"]),
            "plate": row["plate"] or "",
            "province": row["province"] or "",
            "plateConf": int(row["plate_conf"] or 0),
            "entryCam": row["entry_cam"] or "",
            "parkCam": row["park_cam"] or "",
            "zone": row["zone"] or "",
            "vehicleType": row["vehicle_type"] or "รถยนต์",
            "vehicleColor": row["vehicle_color"] or "",
            "routePath": rp,
            "matchScore": int(row["match_score"] or 0),
            "matchReason": row["match_reason"] or "",
            "exitProof": row["exit_proof"] or "",
            "visitCount": int(row["visit_count"] or 0),
            "driverMatch": row["driver_match"] or "",
            "driverOutfit": row["driver_outfit"] or "",
            "staffName": row["staff_name"] or "",
            "staffDept": row["staff_dept"] or "",
            "isStaff": bool(row["is_staff"]),
            "status": row["status"] or "pending",
            "note": row["note"] or "",
            "carImg": row["car_img"] or "",
            "personImg": row["person_img"] or "",
            "source": row["source"] or "rtsp-agent",
        }

    def _persist_image(self, img_val, iso_date, ev_id, suffix):
        s = str(img_val or "").strip()
        if not s:
            return ""
        if s.startswith("/captures/") or s.startswith("data:image/svg+xml"):
            return s
        m = _B64_IMG_RE.match(s)
        if not m:
            return ""
        ext = "png" if m.group(1).lower() == "png" else "jpg"
        try:
            raw_bytes = base64.b64decode(m.group(2), validate=True)
        except Exception:
            return ""
        if not raw_bytes or len(raw_bytes) > 5 * 1024 * 1024:
            return ""
        day_dir = os.path.join(self.captures_dir, iso_date)
        os.makedirs(day_dir, exist_ok=True)
        fname = f"{ev_id}_{suffix}.{ext}"
        fpath = os.path.join(day_dir, fname)
        with open(fpath, "wb") as f:
            f.write(raw_bytes)
        return f"/captures/{iso_date}/{fname}"

    def _delete_capture_url(self, url):
        s = str(url or "").strip()
        if not s.startswith("/captures/"):
            return
        parts = s[len("/captures/"):].split("/")
        if len(parts) != 2:
            return
        path = self.resolve_capture_path(parts[0], parts[1])
        if path and os.path.isfile(path):
            try:
                os.remove(path)
            except Exception:
                pass

    def resolve_capture_path(self, date_str, filename):
        if not _DATE_RE.match(str(date_str or "")) or not _FILE_RE.match(str(filename or "")):
            return None
        base_real = os.path.realpath(self.captures_dir)
        cand = os.path.realpath(os.path.join(base_real, date_str, filename))
        if not cand.startswith(base_real + os.sep):
            return None
        return cand

    def ingest_event(self, raw):
        ev = normalize_event(raw)
        ev["carImg"] = self._persist_image(ev["carImg"], ev["date"], ev["id"], "car")
        ev["personImg"] = self._persist_image(ev["personImg"], ev["date"], ev["id"], "person")
        now_ms = int(time.time() * 1000)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO events (
                    id, date, captured_at, plate, province, plate_conf,
                    entry_cam, park_cam, zone, vehicle_type, vehicle_color,
                    route_path, match_score, match_reason, exit_proof, visit_count,
                    driver_match, driver_outfit, staff_name, staff_dept, is_staff,
                    status, note, car_img, person_img, source, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?
                )
                ON CONFLICT(id) DO UPDATE SET
                    date=excluded.date,
                    captured_at=excluded.captured_at,
                    plate=excluded.plate,
                    province=excluded.province,
                    plate_conf=excluded.plate_conf,
                    entry_cam=excluded.entry_cam,
                    park_cam=excluded.park_cam,
                    zone=excluded.zone,
                    vehicle_type=excluded.vehicle_type,
                    vehicle_color=excluded.vehicle_color,
                    route_path=excluded.route_path,
                    match_score=excluded.match_score,
                    match_reason=excluded.match_reason,
                    exit_proof=excluded.exit_proof,
                    visit_count=excluded.visit_count,
                    driver_match=excluded.driver_match,
                    driver_outfit=excluded.driver_outfit,
                    staff_name=excluded.staff_name,
                    staff_dept=excluded.staff_dept,
                    is_staff=excluded.is_staff,
                    status=excluded.status,
                    note=excluded.note,
                    car_img=CASE WHEN excluded.car_img != '' THEN excluded.car_img ELSE events.car_img END,
                    person_img=CASE WHEN excluded.person_img != '' THEN excluded.person_img ELSE events.person_img END,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                (
                    ev["id"], ev["date"], ev["capturedAt"], ev["plate"], ev["province"], ev["plateConf"],
                    ev["entryCam"], ev["parkCam"], ev["zone"], ev["vehicleType"], ev["vehicleColor"],
                    json.dumps(ev["routePath"], ensure_ascii=False), ev["matchScore"], ev["matchReason"],
                    ev["exitProof"], ev["visitCount"], ev["driverMatch"], ev["driverOutfit"],
                    ev["staffName"], ev["staffDept"], 1 if ev["isStaff"] else 0,
                    ev["status"], ev["note"], ev["carImg"], ev["personImg"], ev["source"], now_ms, now_ms,
                ),
            )
            self._conn.commit()
        return ev

    def get_event(self, event_id):
        eid = sanitize_id(event_id)
        with self._lock:
            row = self._conn.execute("SELECT * FROM events WHERE id = ?", (eid,)).fetchone()
            return self._row_to_event(row) if row else None

    def list_events(self, date="", limit=200):
        d = sanitize_date(date)
        lim = max(1, min(1000, int(limit or 200)))
        with self._lock:
            if d:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE date = ? ORDER BY captured_at DESC LIMIT ?", (d, lim)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM events ORDER BY captured_at DESC LIMIT ?", (lim,)
                ).fetchall()
            return [self._row_to_event(r) for r in rows]

    def update_event(self, event_id, date, patch):
        cur = self.get_event(event_id)
        if not cur:
            return None
        merged = dict(cur)
        if isinstance(patch, dict):
            merged.update(patch)
        merged["id"] = cur["id"]
        merged["date"] = cur["date"]
        merged["capturedAt"] = cur["capturedAt"]
        if "staffName" in (patch or {}) and not patch.get("staffName") and "isStaff" not in (patch or {}):
            merged["isStaff"] = False
        return self.ingest_event(merged)

    def delete_event(self, event_id, date=""):
        cur = self.get_event(event_id)
        if not cur:
            return 0
        with self._lock:
            self._conn.execute("DELETE FROM events WHERE id = ?", (cur["id"],))
            self._conn.commit()
        self._delete_capture_url(cur.get("carImg"))
        self._delete_capture_url(cur.get("personImg"))
        return 1

    def delete_events_by_date(self, date_str):
        """Manually delete all saved events and captured JPEGs for a job date."""
        d = sanitize_date(date_str)
        if not d:
            raise ValueError("รูปแบบวันที่ไม่ถูกต้อง (ต้องเป็น YYYY-MM-DD)")
        deleted_images = 0
        with self._lock:
            rows = self._conn.execute("SELECT car_img, person_img FROM events WHERE date = ?", (d,)).fetchall()
            cur = self._conn.execute("DELETE FROM events WHERE date = ?", (d,))
            deleted_events = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            self._conn.commit()
        for r in rows:
            for url in (r["car_img"], r["person_img"]):
                if url:
                    self._delete_capture_url(url)
                    deleted_images += 1
        day_dir = os.path.join(self.captures_dir, d)
        if os.path.isdir(day_dir):
            try:
                for fn in os.listdir(day_dir):
                    fp = os.path.join(day_dir, fn)
                    if os.path.isfile(fp) and fn.lower().endswith((".jpg", ".jpeg", ".png")):
                        os.remove(fp)
                        deleted_images += 1
                if not os.listdir(day_dir):
                    os.rmdir(day_dir)
            except Exception:
                pass
        return {"date": d, "deletedEvents": int(deleted_events), "deletedImages": int(deleted_images)}

    def list_staff(self):
        with self._lock:
            rows = self._conn.execute("SELECT plate, norm, name, dept FROM staff_plates ORDER BY id ASC").fetchall()
            return [{"plate": r["plate"], "norm": r["norm"], "name": r["name"], "dept": r["dept"]} for r in rows]

    def get_staff_text(self):
        items = self.list_staff()
        lines = []
        for s in items:
            parts = [s["plate"], s["name"]]
            if s["dept"]:
                parts.append(s["dept"])
            lines.append(", ".join(parts))
        return "\n".join(lines)

    def save_staff_text(self, text):
        parsed = parse_staff_lines(text)
        now_ms = int(time.time() * 1000)
        with self._lock:
            self._conn.execute("DELETE FROM staff_plates")
            self._conn.executemany(
                "INSERT INTO staff_plates (plate, norm, name, dept, updated_at) VALUES (?, ?, ?, ?, ?)",
                [(s["plate"], s["norm"], s["name"], s["dept"], now_ms) for s in parsed],
            )
            self._conn.commit()
        return parsed

    def cleanup_old_data(self, retention_days=30, today_date=None):
        days = max(1, min(365, int(retention_days or 30)))
        if isinstance(today_date, str) and _DATE_RE.match(today_date):
            base_day = dt_date.fromisoformat(today_date)
        elif isinstance(today_date, dt_date):
            base_day = today_date
        else:
            base_day = datetime.now(_BKK_TZ).date()
        cutoff = (base_day - timedelta(days=days)).isoformat()

        deleted_events = 0
        with self._lock:
            cur = self._conn.execute("DELETE FROM events WHERE date < ?", (cutoff,))
            deleted_events = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            self._conn.commit()

        deleted_dirs = 0
        deleted_files = 0
        if os.path.isdir(self.captures_dir):
            for entry in os.listdir(self.captures_dir):
                if not _DATE_RE.match(entry):
                    continue
                if entry < cutoff:
                    full = os.path.join(self.captures_dir, entry)
                    if os.path.isdir(full):
                        for _, _, files in os.walk(full):
                            deleted_files += len(files)
                        shutil.rmtree(full, ignore_errors=True)
                        deleted_dirs += 1

        return {
            "deletedEvents": deleted_events,
            "deletedDirs": deleted_dirs,
            "deletedFiles": deleted_files,
            "cutoffDate": cutoff,
        }

    def get_storage_stats(self):
        with self._lock:
            ev_cnt = int(self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
            st_cnt = int(self._conn.execute("SELECT COUNT(*) FROM staff_plates").fetchone()[0])
        db_bytes = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0
        mem_db = os.path.join(self.data_dir, "soc_vision_memory.db")
        if os.path.exists(mem_db):
            db_bytes += os.path.getsize(mem_db)
        cap_files = 0
        cap_bytes = 0
        if os.path.isdir(self.captures_dir):
            for root_dir, _, files in os.walk(self.captures_dir):
                for fn in files:
                    cap_files += 1
                    try:
                        cap_bytes += os.path.getsize(os.path.join(root_dir, fn))
                    except OSError:
                        pass
        return {
            "eventCount": ev_cnt,
            "staffCount": st_cnt,
            "captureFiles": cap_files,
            "captureBytes": cap_bytes,
            "dbBytes": db_bytes,
            "totalBytes": db_bytes + cap_bytes,
        }

    def get_sync_meta(self):
        with self._lock:
            ev_row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(updated_at), 0) FROM events"
            ).fetchone()
            st_row = self._conn.execute(
                "SELECT COALESCE(MAX(updated_at), 0) FROM staff_plates"
            ).fetchone()
        return {
            "totalEvents": int(ev_row[0] or 0),
            "latestEventAt": int(ev_row[1] or 0),
            "latestStaffAt": int(st_row[0] or 0),
        }
