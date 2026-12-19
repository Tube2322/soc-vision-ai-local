"""Automated test suite for SOC Vision AI — Local Edition.
Covers:
  - ConfigManager (config.json.json fix, legacy compatibility, masking, PBKDF2 PIN)
  - LocalStore (SQLite CRUD, base64 JPEG -> disk, path traversal guard, staff CRUD, retention cleanup)
  - Cooperative 18-Camera Mesh, ReIDEmbedder (OpenCV HSV+LAB), VehicleMemoryDB, Spawn-at-Door, Driver Re-ID
  - Live ThreadingHTTPServer API (/health, /api/auth, /api/settings, /api/staff, /api/cctv-ai,
    /api/live-frame.jpg, /captures/..., /api/export .xlsx + .csv, PIN 401 & X-Local-Worker-Key)
"""
import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error as urlerr
from urllib import request as urlreq

import cv2
import numpy as np

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config_manager import ConfigManager, DEFAULT_UPDATE_MANIFEST_URL
from local_store import LocalStore
from server import create_server
from tunnel_manager import TunnelManager
from updater import (
    apply_update_zip_bytes,
    check_remote_update,
    download_and_apply_update,
)
from soc_vision_reid import (
    CooperativeMesh,
    ReIDEmbedder,
    VehicleMemoryDB,
    cameras_connected,
    check_spawn_at_door,
    cosine_sim,
    extract_outfit_thai,
)
from xlsx_export import build_csv_bytes, build_xlsx_bytes


def _make_sample_jpeg_b64(color_bgr=(40, 140, 200)):
    img = np.full((64, 96, 3), color_bgr, dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")


def _http_json(url, method="GET", body=None, headers=None):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urlreq.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urlreq.urlopen(req, timeout=8) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8")), dict(resp.headers)
    except urlerr.HTTPError as ex:
        raw = ex.read()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            parsed = {"raw": raw.decode("utf-8", errors="replace")}
        return ex.code, parsed, dict(ex.headers)


def _http_bytes(url, method="GET", body=None, headers=None):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urlreq.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urlreq.urlopen(req, timeout=8) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urlerr.HTTPError as ex:
        return ex.code, ex.read(), dict(ex.headers)


class TestConfigManager(unittest.TestCase):
    def test_double_json_autofix_and_legacy_compat(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = {
                "nvr_ip": "192.168.25.205",
                "rtsp_port": 554,
                "nvr_user": "admin",
                "nvr_pass": "secret_nvr_pw",
                "api_url": "https://old-cloud.example/api/cctv-ai",
                "cctv_ai_key": "old-key",
            }
            with open(os.path.join(td, "config.json.json"), "w", encoding="utf-8") as f:
                json.dump(legacy, f)

            cm = ConfigManager(td, backup_path="")
            self.assertTrue(os.path.exists(os.path.join(td, "config.json")))
            self.assertFalse(os.path.exists(os.path.join(td, "config.json.json")))

            pub = cm.get_public_settings()
            self.assertEqual(pub["nvrIp"], "192.168.25.205")
            self.assertTrue(pub["hasNvrPass"])
            self.assertNotIn("nvr_pass", pub)
            self.assertNotIn("nvrPass", pub)
            self.assertEqual(pub["retentionDays"], 30)
            self.assertFalse(pub["hasPin"])

            # Updating other fields must preserve existing nvr_pass; PIN lock stays permanently disabled
            cm.update_settings({"retentionDays": 45, "pin": "2468"})
            self.assertEqual(cm.get_config()["nvr_pass"], "secret_nvr_pw")
            self.assertFalse(cm.is_pin_enabled())
            self.assertTrue(cm.verify_pin("any-or-empty"))
            self.assertEqual(cm.get_config()["pin_hash"], "")

    def test_nvr_password_backup_and_auto_restore(self):
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2, tempfile.TemporaryDirectory() as bdir:
            bpath = os.path.join(bdir, "config_backup.json")
            cm1 = ConfigManager(td1, backup_path=bpath)
            cm1.update_settings({
                "nvrIp": "192.168.25.205",
                "nvrPass": "persist_me_99",
                "playbackTzShiftHours": -7,
                "tunnelToken": "tok_persist_abc",
                "updateManifestUrl": "https://example.com/manifest.json",
            })
            self.assertTrue(os.path.isfile(bpath))

            # Fresh app directory (e.g. re-extracted ZIP with missing config.json) auto-restores all credentials & URLs
            cm2 = ConfigManager(td2, backup_path=bpath)
            self.assertEqual(cm2.get_config()["nvr_pass"], "persist_me_99")
            self.assertEqual(cm2.get_config()["nvr_ip"], "192.168.25.205")
            self.assertEqual(cm2.get_config()["playback_tz_shift_hours"], -7)
            self.assertEqual(cm2.get_config()["tunnel_token"], "tok_persist_abc")
            self.assertEqual(cm2.get_config()["update_manifest_url"], "https://example.com/manifest.json")
            self.assertTrue(cm2.get_public_settings()["hasNvrPass"])
            self.assertTrue(os.path.isfile(os.path.join(td2, "config.json")))

        # Legacy sibling folder auto-migration when extracted to a brand-new folder name
        with tempfile.TemporaryDirectory() as parent:
            old_dir = os.path.join(parent, "SOC-Vision-AI-Local-old")
            new_dir = os.path.join(parent, "SOC-Vision-AI-Local-new")
            os.makedirs(old_dir)
            os.makedirs(new_dir)
            with open(os.path.join(old_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"nvr_ip": "192.168.25.205", "nvr_pass": "OLD_SIBLING_PASS", "playback_tz_shift_hours": -7}, f)
            bpath2 = os.path.join(parent, "backup", "config_backup.json")
            cm_new = ConfigManager(new_dir, backup_path=bpath2)
            self.assertEqual(cm_new.get_config()["nvr_pass"], "OLD_SIBLING_PASS")
            self.assertEqual(cm_new.get_config()["playback_tz_shift_hours"], -7)
            self.assertTrue(os.path.isfile(bpath2))

        # Fresh default install gets DEFAULT_UPDATE_MANIFEST_URL and must NOT create/overwrite backup file
        with tempfile.TemporaryDirectory() as td_fresh, tempfile.TemporaryDirectory() as bdir_fresh:
            bpath_fresh = os.path.join(bdir_fresh, "config_backup.json")
            cm_fresh = ConfigManager(td_fresh, backup_path=bpath_fresh)
            self.assertEqual(cm_fresh.get_config()["update_manifest_url"], DEFAULT_UPDATE_MANIFEST_URL)
            self.assertFalse(os.path.exists(bpath_fresh))


class TestLocalStoreAndRetention(unittest.TestCase):
    def test_crud_disk_images_traversal_and_retention(self):
        with tempfile.TemporaryDirectory() as td:
            store = LocalStore(td)
            try:
                car_b64 = _make_sample_jpeg_b64((20, 120, 220))
                per_b64 = _make_sample_jpeg_b64((200, 120, 40))

                ev = store.ingest_event({
                    "id": "ev_test_01",
                    "date": "2026-12-18",
                    "capturedAt": 1797577200000,
                    "plate": "ฉจ 8794",
                    "plateConf": 96,
                    "entryCam": "FD-OD-2-1",
                    "parkCam": "FD-OD-2-7",
                    "routePath": ["FD-OD-2-1", "FD-OD-2-7"],
                    "zone": "ลานจอด โซน 2",
                    "carImg": car_b64,
                    "personImg": per_b64,
                })
                self.assertEqual(ev["carImg"], "/captures/2026-12-18/ev_test_01_car.jpg")
                self.assertEqual(ev["personImg"], "/captures/2026-12-18/ev_test_01_person.jpg")
                self.assertTrue(os.path.isfile(os.path.join(td, "captures", "2026-12-18", "ev_test_01_car.jpg")))

                # Path traversal blocked
                self.assertIsNone(store.resolve_capture_path("../etc", "passwd.jpg"))
                self.assertIsNone(store.resolve_capture_path("2026-12-18", "..\\soc_vision_local.db"))
                self.assertIsNotNone(store.resolve_capture_path("2026-12-18", "ev_test_01_car.jpg"))

                # Update preserves image paths
                upd = store.update_event("ev_test_01", "2026-12-18", {"status": "verified", "staffName": "คุณสมชาย"})
                self.assertEqual(upd["status"], "verified")
                self.assertTrue(upd["isStaff"])
                self.assertEqual(upd["carImg"], "/captures/2026-12-18/ev_test_01_car.jpg")

                # Staff list CRUD
                saved = store.save_staff_text("ฉจ 8794, คุณสมชาย ใจดี, วิศวกรรม\nกข 1234, พญ.วิภา, OPD\n")
                self.assertEqual(len(saved), 2)
                self.assertIn("ฉจ 8794", store.get_staff_text())

                # Retention cleanup: add an old event (45 days older)
                store.ingest_event({
                    "id": "ev_old_01",
                    "date": "2026-10-01",
                    "capturedAt": 1790812800000,
                    "plate": "กก 1111",
                    "carImg": car_b64,
                })
                self.assertTrue(os.path.isdir(os.path.join(td, "captures", "2026-10-01")))
                cl = store.cleanup_old_data(retention_days=30, today_date="2026-12-18")
                self.assertEqual(cl["deletedEvents"], 1)
                self.assertEqual(cl["deletedDirs"], 1)
                self.assertFalse(os.path.isdir(os.path.join(td, "captures", "2026-10-01")))
                self.assertEqual(len(store.list_events()), 1)

                # Delete removes DB row + capture JPEGs
                self.assertEqual(store.delete_event("ev_test_01"), 1)
                self.assertFalse(os.path.isfile(os.path.join(td, "captures", "2026-12-18", "ev_test_01_car.jpg")))
                self.assertEqual(len(store.list_events()), 0)

                # Sync metadata reflects events + staff updates for Control PC catch-up resync
                m0 = store.get_sync_meta()
                self.assertEqual(m0["totalEvents"], 0)
                store.ingest_event({
                    "id": "ev_sync_01",
                    "date": "2026-12-18",
                    "capturedAt": 1797555600000,
                    "plate": "ขข 2222",
                })
                m1 = store.get_sync_meta()
                self.assertEqual(m1["totalEvents"], 1)
                self.assertGreater(m1["latestEventAt"], m0["latestEventAt"])
                store.save_staff_text("ขข 2222, ทดสอบ ซิงก์, OPD")
                m2 = store.get_sync_meta()
                self.assertGreater(m2["latestStaffAt"], m0["latestStaffAt"])
            finally:
                store.close()


class TestCooperativeMeshAndReID(unittest.TestCase):
    def test_spawn_at_door_reid_and_18cam_mesh(self):
        # Spawn-at-door proof
        car_box = (100, 100, 300, 220)
        ok_exit, code_exit = check_spawn_at_door(car_box, 10.0, 3.0, (280, 130, 330, 210), (260, 130, 310, 210), 14.0)
        self.assertTrue(ok_exit)
        self.assertEqual(code_exit, "spawn_at_door_parked")

        # Passerby starting far away on sidewalk rejected
        ok_pass, code_pass = check_spawn_at_door(car_box, 10.0, 3.0, (280, 130, 330, 210), (500, 130, 550, 210), 14.0)
        self.assertFalse(ok_pass)
        self.assertEqual(code_pass, "passerby_rejected")

        # Graph adjacency
        self.assertEqual(cameras_connected("FD-OD-2-1", "FD-OD-2-7"), 1.0)
        self.assertEqual(cameras_connected("FD-OD-1-3", "FD-OD-2-7"), 0.65)
        self.assertEqual(cameras_connected("FD-OD-1-3", "FD-OD-5-5"), 0.30)

        # Synthetic car & driver crops for OpenCV HSV+LAB Re-ID
        car_crop = np.zeros((80, 120, 3), dtype=np.uint8)
        car_crop[:, :, 0] = 180
        car_crop[20:60, 30:90, 2] = 220

        driver_crop = np.zeros((100, 50, 3), dtype=np.uint8)
        driver_crop[15:52, :, :] = (200, 80, 30)   # blue shirt
        driver_crop[52:88, :, :] = (30, 30, 30)    # dark pants

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "sub", "soc_vision_memory.db")
            mesh = CooperativeMesh(db_path, use_deep=False)
            try:
                self.assertEqual(mesh.embedder.backend, "opencv-hsv-lab")
                emb1 = mesh.embedder.embed(car_crop)
                self.assertGreater(len(emb1), 0)
                self.assertAlmostEqual(cosine_sim(emb1, emb1), 1.0, places=4)

                # Entry cam captures plate
                j1 = mesh.report_vehicle("FD-OD-2-1", "ทางเข้า โซน 2", "plate", 1000.0, "ฉจ 8794", 95, "SUV", "ขาว", car_crop)
                # Park cam sees same car visually without plate OCR -> matched via Re-ID + graph!
                j2 = mesh.report_vehicle("FD-OD-2-7", "ลานจอด โซน 2", "park", 1025.0, "", 0, "SUV", "ขาว", car_crop)
                self.assertEqual(j1["vehicle_key"], j2["vehicle_key"])
                self.assertEqual(j2["plate"], "ฉจ 8794")
                self.assertEqual(j2["route"], ["FD-OD-2-1", "FD-OD-2-7"])
                self.assertGreaterEqual(j2["match_score"], 60)

                # Driver owner registration & verification
                d_emb = mesh.embedder.embed(driver_crop)
                st1, _, _ = mesh.memory_db.verify_driver_owner(j2["vehicle_key"], d_emb, "เสื้อสีน้ำเงิน")
                self.assertEqual(st1, "first_record")
                st2, _, pct2 = mesh.memory_db.verify_driver_owner(j2["vehicle_key"], d_emb, "เสื้อสีน้ำเงิน")
                self.assertEqual(st2, "matched_owner")
                self.assertGreaterEqual(pct2, 95)

                # Priority batch includes alerted Z2 parking cams
                cams = [
                    {"id": "FD-OD-1-1", "role": "plate"},
                    {"id": "FD-OD-2-1", "role": "plate"},
                    {"id": "FD-OD-2-4", "role": "park"},
                    {"id": "FD-OD-2-7", "role": "hybrid"},
                    {"id": "FD-OD-5-2", "role": "hybrid"},
                ]
                batch, _ = mesh.pick_priority_batch(cams, batch_size=3, cursor=0)
                batch_ids = [c["id"] for c in batch]
                self.assertIn("FD-OD-2-4", batch_ids)

                # Outfit extraction helper
                outfit = extract_outfit_thai(driver_crop, (0, 0, 50, 100), lambda _: "น้ำเงิน")
                self.assertIn("เสื้อสีน้ำเงิน", outfit)
            finally:
                mesh.memory_db.close()


def _make_zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


def _start_manifest_server(manifest_obj, zip_bytes):
    class _H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if self.path == "/manifest.json":
                raw = json.dumps(manifest_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/SOC-Vision-AI-Local.zip":
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(zip_bytes)))
                self.end_headers()
                self.wfile.write(zip_bytes)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{port}"


class TestUpdater(unittest.TestCase):
    def test_apply_zip_whitelist_preserves_config_and_data(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.json")
            data_dir = os.path.join(td, "data")
            os.makedirs(data_dir, exist_ok=True)
            db_path = os.path.join(data_dir, "soc_vision_local.db")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write('{"nvr_pass":"KEEP_ME"}')
            with open(db_path, "wb") as f:
                f.write(b"ORIGINAL_DB_BYTES")

            # Prefixed ZIP containing both valid files AND forbidden config.json + data/db
            zbytes = _make_zip_bytes({
                "SOC-Vision-AI-Local/server.py": "# updated server v1.2\n",
                "SOC-Vision-AI-Local/web/index.html": "<html>v1.2</html>",
                "SOC-Vision-AI-Local/config.json": '{"nvr_pass":"HACKED"}',
                "SOC-Vision-AI-Local/data/soc_vision_local.db": b"WIPED",
                "SOC-Vision-AI-Local/extra_ignored.txt": "ignore me",
            })
            res = apply_update_zip_bytes(zbytes, td)
            self.assertEqual(res["updatedFiles"], ["server.py", "web/index.html"])
            self.assertIn("config.json", res["skippedFiles"])
            self.assertIn("data/soc_vision_local.db", res["skippedFiles"])
            self.assertEqual(open(cfg_path, encoding="utf-8").read(), '{"nvr_pass":"KEEP_ME"}')
            self.assertEqual(open(db_path, "rb").read(), b"ORIGINAL_DB_BYTES")
            self.assertEqual(open(os.path.join(td, "server.py"), encoding="utf-8").read(), "# updated server v1.2\n")
            self.assertEqual(open(os.path.join(td, "web", "index.html"), encoding="utf-8").read(), "<html>v1.2</html>")

            # Flat ZIP also works
            flat_zip = _make_zip_bytes({"web/soc-cctv-ai.js": "// flat v1.3\n"})
            res2 = apply_update_zip_bytes(flat_zip, td)
            self.assertEqual(res2["updatedFiles"], ["web/soc-cctv-ai.js"])
            self.assertEqual(open(os.path.join(td, "web", "soc-cctv-ai.js"), encoding="utf-8").read(), "// flat v1.3\n")

    def test_rejects_zip_slip_and_non_soc_zip(self):
        with tempfile.TemporaryDirectory() as td:
            for bad_name in ("../evil.py", "/abs.py", "C:\\bad.py"):
                zbytes = _make_zip_bytes({
                    "server.py": "# ok\n",
                    bad_name: "evil",
                })
                with self.assertRaises(ValueError):
                    apply_update_zip_bytes(zbytes, td)
                self.assertFalse(os.path.exists(os.path.join(td, "server.py")))

            # Non-SOC ZIP (no core marker file)
            non_soc = _make_zip_bytes({"README.md": "# random zip"})
            with self.assertRaises(ValueError):
                apply_update_zip_bytes(non_soc, td)

    def test_remote_manifest_sha256_verify_and_mismatch(self):
        zbytes = _make_zip_bytes({
            "SOC-Vision-AI-Local/server.py": "# remote v1.2\n",
            "SOC-Vision-AI-Local/README.md": "# v1.2\n",
        })
        good_sha = hashlib.sha256(zbytes).hexdigest()
        manifest = {"version": "1.2-local", "zip_url": "", "sha256": good_sha, "notes": "Remote test"}
        srv, base_url = _start_manifest_server(manifest, zbytes)
        manifest["zip_url"] = f"{base_url}/SOC-Vision-AI-Local.zip"
        try:
            info = check_remote_update(f"{base_url}/manifest.json", current_version="1.1-local")
            self.assertTrue(info["hasUpdate"])
            self.assertEqual(info["latestVersion"], "1.2-local")
            self.assertEqual(info["sha256"], good_sha)

            with tempfile.TemporaryDirectory() as td:
                res = download_and_apply_update(f"{base_url}/manifest.json", td, current_version="1.1-local")
                self.assertEqual(res["latestVersion"], "1.2-local")
                self.assertIn("server.py", res["updatedFiles"])
                self.assertEqual(open(os.path.join(td, "server.py"), encoding="utf-8").read(), "# remote v1.2\n")

            # Tampered SHA-256 must fail and leave directory untouched
            manifest["sha256"] = "0" * 64
            with tempfile.TemporaryDirectory() as td:
                with self.assertRaises(ValueError):
                    download_and_apply_update(f"{base_url}/manifest.json", td, current_version="1.1-local")
                self.assertFalse(os.path.exists(os.path.join(td, "server.py")))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_spawn_delayed_relaunch_with_spaces_in_path(self):
        import time as _time
        from updater import spawn_delayed_relaunch

        with tempfile.TemporaryDirectory() as root_td:
            spaced_dir = os.path.join(root_td, "CCTV Workstation Test")
            os.makedirs(spaced_dir, exist_ok=True)
            marker = os.path.join(spaced_dir, "relaunch_marker.json")
            with open(os.path.join(spaced_dir, "server.py"), "w", encoding="utf-8") as f:
                f.write(
                    "import json, sys\n"
                    f"with open({marker!r}, 'w', encoding='utf-8') as mf:\n"
                    "    json.dump({'ok': True, 'argv': sys.argv}, mf)\n"
                )
            spawn_delayed_relaunch(spaced_dir, headless=True, port=19088, delay_sec=0.2)
            deadline = _time.time() + 5.0
            while not os.path.isfile(marker) and _time.time() < deadline:
                _time.sleep(0.1)
            self.assertTrue(os.path.isfile(marker), "Relaunched server.py did not execute from path with spaces")
            with open(marker, encoding="utf-8") as mf:
                data = json.load(mf)
            self.assertTrue(data["ok"])
            self.assertIn("--port", data["argv"])
            self.assertIn("19088", data["argv"])
            _time.sleep(0.2)


class TestTunnelManager(unittest.TestCase):
    def test_auto_pin_quick_tunnel_and_token_masking(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = os.path.join(td, "data")
            cm = ConfigManager(td, backup_path="")
            self.assertFalse(cm.is_pin_enabled())

            # Mock cloudflared using a tiny Python script that prints a trycloudflare URL and waits
            mock_script = os.path.join(td, "mock_cf.py")
            with open(mock_script, "w", encoding="utf-8") as f:
                f.write(
                    "import sys, time\n"
                    "print('INF |  https://demo-soc-test.trycloudflare.com  |', flush=True)\n"
                    "time.sleep(10)\n"
                )

            tm = TunnelManager(td, data_dir, cm, 8088, bin_resolver=lambda: sys.executable)
            tm._build_cmd = lambda bin_path: ([bin_path, mock_script], "quick", "")
            try:
                tm.start(persist=True)
                # Tunnel must NOT auto-generate a PIN (user opts in via Settings)
                self.assertFalse(cm.is_pin_enabled())

                # Wait up to 4s for mock process to print URL
                import time as _time
                deadline = _time.time() + 4.0
                while _time.time() < deadline and tm.get_status()["state"] != "online":
                    _time.sleep(0.05)

                st = tm.get_status()
                self.assertEqual(st["state"], "online")
                self.assertEqual(st["publicUrl"], "https://demo-soc-test.trycloudflare.com")
                self.assertTrue(os.path.isfile(os.path.join(data_dir, "tunnel_url.txt")))
                with open(os.path.join(data_dir, "tunnel_url.txt"), encoding="utf-8") as f:
                    self.assertEqual(f.read().strip(), "https://demo-soc-test.trycloudflare.com")

                # Token masking in ConfigManager
                pub = cm.update_settings({"tunnelToken": "ey_secret_cf_token", "tunnelCustomUrl": "https://cctv.example.com"})
                self.assertTrue(pub["hasTunnelToken"])
                self.assertNotIn("tunnelToken", pub)
                self.assertNotIn("tunnel_token", pub)
                self.assertEqual(pub["tunnelCustomUrl"], "https://cctv.example.com")
            finally:
                tm.stop(persist=True)
            self.assertEqual(tm.get_status()["state"], "stopped")
            self.assertFalse(cm.get_config()["tunnel_enabled"])

    def test_detach_for_restart_and_adopt_same_url(self):
        from tunnel_manager import _is_pid_running
        import time as _time

        with tempfile.TemporaryDirectory() as td:
            data_dir = os.path.join(td, "data")
            cm = ConfigManager(td, backup_path="")
            mock_script = os.path.join(td, "mock_cf_keep.py")
            with open(mock_script, "w", encoding="utf-8") as f:
                f.write(
                    "import time\n"
                    "print('INF |  https://keep-same-url.trycloudflare.com  |', flush=True)\n"
                    "time.sleep(30)\n"
                )

            tm1 = TunnelManager(td, data_dir, cm, 8088, bin_resolver=lambda: sys.executable)
            tm1._build_cmd = lambda bin_path: ([bin_path, mock_script], "quick", "")
            tm2 = None
            pid1 = 0
            try:
                tm1.start(persist=True)
                deadline = _time.time() + 4.0
                while _time.time() < deadline and tm1.get_status()["state"] != "online":
                    _time.sleep(0.05)
                st1 = tm1.get_status()
                self.assertEqual(st1["state"], "online")
                self.assertEqual(st1["publicUrl"], "https://keep-same-url.trycloudflare.com")

                state_file = os.path.join(data_dir, "tunnel_state.json")
                self.assertTrue(os.path.isfile(state_file))
                with open(state_file, encoding="utf-8") as sf:
                    saved = json.load(sf)
                pid1 = int(saved["pid"])
                self.assertTrue(_is_pid_running(pid1, saved.get("exeName", "")))

                # Simulate self-update restart: detach without killing tunnel
                tm1.detach_for_restart()
                _time.sleep(0.25)
                self.assertTrue(_is_pid_running(pid1, saved.get("exeName", "")))
                self.assertTrue(os.path.isfile(state_file))

                # New TunnelManager after restart must adopt pid1 without invoking bin_resolver
                def _must_not_spawn():
                    raise AssertionError("Should adopt existing tunnel instead of spawning new one")

                tm2 = TunnelManager(td, data_dir, cm, 8088, bin_resolver=_must_not_spawn)
                tm2.start(persist=False)
                deadline = _time.time() + 3.0
                while _time.time() < deadline and tm2.get_status()["state"] != "online":
                    _time.sleep(0.05)

                st2 = tm2.get_status()
                self.assertEqual(st2["state"], "online")
                self.assertEqual(st2["publicUrl"], "https://keep-same-url.trycloudflare.com")
                self.assertEqual(tm2._adopted_pid, pid1)
            finally:
                if tm2 is not None:
                    tm2.stop(persist=False)
                else:
                    tm1.stop(persist=False)

            _time.sleep(0.2)
            self.assertFalse(_is_pid_running(pid1))
            self.assertFalse(os.path.isfile(os.path.join(data_dir, "tunnel_state.json")))


class TestLocalHttpServer(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base_dir = ROOT_DIR
        self.data_dir = os.path.join(self._td.name, "data")
        # Create an isolated temp base dir with symlink/copy of web/ so config.json stays isolated
        self.iso_base = os.path.join(self._td.name, "app")
        os.makedirs(os.path.join(self.iso_base, "web"), exist_ok=True)
        for fn in ("index.html", "soc-cctv-ai.js"):
            with open(os.path.join(ROOT_DIR, "web", fn), "rb") as src, open(os.path.join(self.iso_base, "web", fn), "wb") as dst:
                dst.write(src.read())

        self.httpd, self.ctx = create_server("127.0.0.1", 0, base_dir=self.iso_base, data_dir=self.data_dir)
        self.port = self.ctx.port
        self.url = f"http://127.0.0.1:{self.port}"
        self._th = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._th.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.ctx.shutdown()
        self._td.cleanup()

    def test_full_local_api_export_and_pin_security(self):
        # 1) Health & static index
        code, health, _ = _http_json(f"{self.url}/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])

        code, html_bytes, _ = _http_bytes(f"{self.url}/")
        self.assertEqual(code, 200)
        self.assertIn(b"SOC Vision AI", html_bytes)
        self.assertIn(b"is-remote-console", html_bytes)
        self.assertIn("ศูนย์ควบคุมหลัก".encode("utf-8"), html_bytes)
        self.assertIn("เครื่องกล้องหน้างาน".encode("utf-8"), html_bytes)

        code, js_bytes, _ = _http_bytes(f"{self.url}/soc-cctv-ai.js")
        self.assertEqual(code, 200)
        self.assertIn(b"swapImageSeamless", js_bytes)
        self.assertIn(b"patchLiveDomInPlace", js_bytes)
        self.assertIn(b"tabular-nums", js_bytes)
        self.assertIn(b"scai-node-panel", js_bytes)
        self.assertIn(b"node-logs", js_bytes)

        # 2) Heartbeat with live JPEG preview + AI decision -> /api/live-frame.jpg, /api/frame/<seq>.jpg, /api/cam-frame/<cam>.jpg
        b64_img = _make_sample_jpeg_b64((50, 180, 90))
        code, hb, _ = _http_json(f"{self.url}/api/cctv-ai", "POST", {
            "action": "heartbeat",
            "status": {
                "state": "running",
                "mode": "playback",
                "currentCam": "FD-OD-2-7 (D16)",
                "camId": "FD-OD-2-7",
                "frameSeq": 7,
                "previewImg": b64_img,
                "cars": 2,
                "persons": 1,
                "currentSpeed": 1,
                "speedMode": "auto",
                "aiReason": "🚗 พบรถ 2 คัน → ชะลอ x1",
                "aiDecision": {
                    "time": "06:12:00",
                    "cam": "FD-OD-2-7 (D16)",
                    "camId": "FD-OD-2-7",
                    "prevSpeed": 16,
                    "speed": 1,
                    "cars": 2,
                    "persons": 1,
                    "action": "rewind_slow",
                    "reason": "🚗 พบรถ 2 คันขณะกรอ x16 → ย้อนกลับ 12 วิ ชะลอ x1",
                    "frameSeq": 7,
                },
                "verifyAudit": {
                    "state": "verified",
                    "failedSlices": 1,
                    "missedHunts": 1,
                    "unreadablePlates": 1,
                    "totalChecks": 3,
                    "doneChecks": 3,
                    "recovered": 1,
                    "summary": "✓ ตรวจทวนซ้ำครบ 3 จุด · เก็บตกเพิ่ม 1 เคส",
                },
            },
        })
        self.assertEqual(code, 200)
        self.assertEqual(hb["liveFrame"]["img"], "/api/live-frame.jpg?seq=7")
        self.assertIn("control", hb)

        code, jpg_bytes, hdrs = _http_bytes(f"{self.url}/api/live-frame.jpg?seq=7")
        self.assertEqual(code, 200)
        self.assertTrue(jpg_bytes.startswith(b"\xff\xd8"))

        code, seq_bytes, _ = _http_bytes(f"{self.url}/api/frame/7.jpg")
        self.assertEqual(code, 200)
        self.assertTrue(seq_bytes.startswith(b"\xff\xd8"))

        code, cam_bytes, _ = _http_bytes(f"{self.url}/api/cam-frame/FD-OD-2-7.jpg")
        self.assertEqual(code, 200)
        self.assertTrue(cam_bytes.startswith(b"\xff\xd8"))

        code, _, _ = _http_bytes(f"{self.url}/api/frame/notanumber.jpg")
        self.assertEqual(code, 400)
        code, _, _ = _http_bytes(f"{self.url}/api/cam-frame/UNKNOWN-99.jpg")
        self.assertEqual(code, 404)

        # 2b) Runtime control (speedMode, paused, seekDeltaSec)
        code, ctrl_res, _ = _http_json(f"{self.url}/api/cctv-ai", "POST", {
            "action": "control",
            "control": {"speedMode": "8", "paused": True, "seekDeltaSec": -60},
        })
        self.assertEqual(code, 200)
        self.assertEqual(ctrl_res["control"]["speedMode"], "8")
        self.assertTrue(ctrl_res["control"]["paused"])
        self.assertEqual(ctrl_res["control"]["seekDeltaSec"], -60)
        self.assertGreaterEqual(ctrl_res["control"]["seekSeq"], 1)

        code, ls_res, _ = _http_json(f"{self.url}/api/cctv-ai", "POST", {"action": "live_status"})
        self.assertEqual(code, 200)
        self.assertIn("FD-OD-2-7", ls_res["camFrames"])
        self.assertGreaterEqual(len(ls_res["timeline"]), 1)
        self.assertGreaterEqual(len(ls_res["aiDecisions"]), 1)
        self.assertEqual(ls_res["aiDecisions"][-1]["action"], "rewind_slow")
        cn = ls_res.get("cameraNode")
        self.assertIsInstance(cn, dict)
        self.assertEqual(cn["version"], "2.3.4-local")
        va = (ls_res.get("agentStatus") or {}).get("verifyAudit")
        self.assertIsInstance(va, dict)
        self.assertEqual(va["state"], "verified")
        self.assertEqual(va["recovered"], 1)
        self.assertIn("ตรวจทวนซ้ำ", va["summary"])
        self.assertIn("tunnelState", cn)
        self.assertIn("nvrIp", cn)
        self.assertIsInstance(cn["recentLogs"], list)

        # 3) Ingest, List, Serve Capture, Update, Delete
        code, ing, _ = _http_json(f"{self.url}/api/cctv-ai", "POST", {
            "action": "ingest",
            "event": {
                "id": "api_ev_1",
                "date": "2026-12-18",
                "plate": "กข 5555",
                "entryCam": "FD-OD-1-1",
                "parkCam": "FD-OD-1-4",
                "carImg": b64_img,
            },
        })
        self.assertEqual(code, 200)
        cap_url = ing["event"]["carImg"]
        self.assertTrue(cap_url.startswith("/captures/2026-12-18/"))

        code, cap_bytes, _ = _http_bytes(f"{self.url}{cap_url}")
        self.assertEqual(code, 200)
        self.assertTrue(cap_bytes.startswith(b"\xff\xd8"))

        code, lst, _ = _http_json(f"{self.url}/api/cctv-ai", "POST", {"action": "list"})
        self.assertEqual(code, 200)
        self.assertEqual(lst["count"], 1)

        # 4) Export native .xlsx and .csv
        code, xlsx_bytes, _ = _http_bytes(f"{self.url}/api/export", "POST", {"format": "xlsx", "events": lst["events"]})
        self.assertEqual(code, 200)
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
            names = zf.namelist()
            self.assertIn("xl/worksheets/sheet1.xml", names)
            xml_txt = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertIn("กข 5555", xml_txt)

        code, csv_bytes, _ = _http_bytes(f"{self.url}/api/export", "POST", {"format": "csv", "events": lst["events"]})
        self.assertEqual(code, 200)
        self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))
        self.assertIn("กข 5555", csv_bytes.decode("utf-8-sig"))

        # 5) Settings update: PIN lock permanently disabled, NVR password saved & never exposed
        code, saved, _ = _http_json(f"{self.url}/api/settings", "POST", {
            "settings": {"nvrIp": "192.168.25.205", "nvrPass": "myNvrPass123", "pin": "1357", "retentionDays": 14}
        })
        self.assertEqual(code, 200)
        self.assertFalse(saved["pinRequired"])
        self.assertTrue(saved["settings"]["hasNvrPass"])
        self.assertNotIn("nvrPass", saved["settings"])

        # List and live_status stay directly accessible without PIN lock
        code, lst2, _ = _http_json(f"{self.url}/api/cctv-ai", "POST", {"action": "list"})
        self.assertEqual(code, 200)
        self.assertEqual(lst2["count"], 1)

        # Internal worker key still works
        code, _, _ = _http_json(
            f"{self.url}/api/cctv-ai", "POST", {"action": "live_status"},
            headers={"X-Local-Worker-Key": self.ctx.worker_key},
        )
        self.assertEqual(code, 200)

        # 6) Remote update applies safely to isolated base_dir without overwriting config.json
        update_zip = _make_zip_bytes({
            "SOC-Vision-AI-Local/web/index.html": "<html>updated-via-lan</html>",
            "SOC-Vision-AI-Local/server.py": "# updated-via-lan\n",
            "SOC-Vision-AI-Local/config.json": '{"nvr_pass":"OVERWRITE_ATTEMPT"}',
        })
        req_auth = urlreq.Request(
            f"{self.url}/api/update-zip",
            data=update_zip,
            headers={"Content-Type": "application/zip"},
            method="POST",
        )
        with urlreq.urlopen(req_auth, timeout=8) as resp:
            self.assertEqual(resp.status, 200)
            up_res = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(up_res["ok"])
        self.assertFalse(up_res["restarting"])
        self.assertIn("web/index.html", up_res["updatedFiles"])
        # Original NVR password in config.json must be preserved
        self.assertEqual(self.ctx.config_mgr.reload()["nvr_pass"], "myNvrPass123")

        # 7) Manifest check_update & apply_update via /api/settings
        remote_zip = _make_zip_bytes({
            "SOC-Vision-AI-Local/server.py": "# updated-via-manifest\n",
            "SOC-Vision-AI-Local/README.md": "# v1.2\n",
        })
        manifest = {
            "version": "9.9-local",
            "zip_url": "",
            "sha256": hashlib.sha256(remote_zip).hexdigest(),
            "notes": "Loopback release",
        }
        msrv, murl = _start_manifest_server(manifest, remote_zip)
        manifest["zip_url"] = f"{murl}/SOC-Vision-AI-Local.zip"
        try:
            code, chk, _ = _http_json(
                f"{self.url}/api/settings", "POST",
                {"action": "check_update", "manifestUrl": f"{murl}/manifest.json"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(chk["update"]["hasUpdate"])
            self.assertEqual(chk["update"]["latestVersion"], "9.9-local")

            code, app_res, _ = _http_json(
                f"{self.url}/api/settings", "POST",
                {"action": "apply_update", "manifestUrl": f"{murl}/manifest.json"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(app_res["ok"])
            self.assertEqual(app_res["latestVersion"], "9.9-local")
            self.assertEqual(
                open(os.path.join(self.iso_base, "server.py"), encoding="utf-8").read(),
                "# updated-via-manifest\n",
            )

            # Remote Control PC presence tracking & syncMeta in live_status
            code, ls_cam, _ = _http_json(
                f"{self.url}/api/cctv-ai", "POST",
                {"action": "live_status"},
                headers={"X-SOC-Client": "camera"},
            )
            self.assertEqual(code, 200)
            self.assertIn("syncMeta", ls_cam)
            self.assertIn("totalEvents", ls_cam["syncMeta"])
            self.assertFalse(ls_cam["cameraNode"]["remoteMonitor"]["connected"])

            code, ls_rem, _ = _http_json(
                f"{self.url}/api/cctv-ai", "POST",
                {"action": "live_status"},
                headers={"X-SOC-Client": "remote"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(ls_rem["cameraNode"]["remoteMonitor"]["connected"])
            self.assertTrue(ls_rem["cameraNode"]["remoteMonitor"]["seenEver"])
        finally:
            msrv.shutdown()
            msrv.server_close()


class TestAdaptiveSpeedController(unittest.TestCase):
    def test_auto_escalation_brake_rewind_cooldown_and_manual(self):
        from soc_vision_reid import AdaptiveSpeedController

        ctrl = AdaptiveSpeedController(base_step_sec=0.6, speed_mode="auto", hold_sec=8.0, rewind_sec=12.0, rewind_cooldown_sec=30.0)
        t = 1000.0
        # Empty stretches escalate x1 -> x2 -> x4 -> x8 -> x16
        r1 = ctrl.observe(t, 0, 0, dt_sec=10.0)
        self.assertEqual(r1["speed"], 2)
        self.assertTrue(r1["changed"])
        t += 15.0
        r2 = ctrl.observe(t, 0, 0, dt_sec=15.0)
        self.assertEqual(r2["speed"], 4)
        t += 25.0
        r3 = ctrl.observe(t, 0, 0, dt_sec=25.0)
        self.assertEqual(r3["speed"], 8)
        t += 50.0
        r4 = ctrl.observe(t, 0, 0, dt_sec=50.0)
        self.assertEqual(r4["speed"], 16)

        # Vehicle appears at x16 -> instant brake to x1 + 12s auto-rewind
        t += 10.0
        rb = ctrl.observe(t, 1, 0, dt_sec=10.0)
        self.assertEqual(rb["speed"], 1)
        self.assertEqual(rb["action"], "rewind_slow")
        self.assertAlmostEqual(rb["rewindToTs"], t - 12.0, places=2)

        # Hold window keeps x1 for 8s after vehicle leaves
        rh = ctrl.observe(t + 4.0, 0, 0, dt_sec=4.0)
        self.assertEqual(rh["speed"], 1)
        self.assertEqual(rh["action"], "hold")

        # Rewind cooldown prevents loop if speed escalates and car appears within 30s
        ctrl.current_speed = 8
        rc = ctrl.observe(t + 10.0, 1, 0, dt_sec=1.0)
        self.assertEqual(rc["speed"], 1)
        self.assertIsNone(rc["rewindToTs"])
        self.assertEqual(rc["action"], "slow_down")

        # person_only mission slows on person
        ctrl.current_speed = 4
        rp = ctrl.observe(t + 50.0, 0, 1, mission="person_only", dt_sec=1.0)
        self.assertEqual(rp["speed"], 1)
        self.assertEqual(rp["action"], "slow_down")

        # Manual override ignores empty escalation
        ctrl.set_mode("4")
        rm = ctrl.observe(t + 200.0, 0, 0, dt_sec=100.0)
        self.assertEqual(rm["speed"], 4)
        self.assertEqual(rm["action"], "manual")


class TestVehicleHuntQueue(unittest.TestCase):
    def test_multicar_convoy_dedup_rewind_plan_and_capture(self):
        from soc_vision_reid import VehicleHuntQueue

        hq = VehicleHuntQueue()
        base = 1700000000.0
        # Car 1 arrives at Z2 entry, seen twice within 10s (must dedup to 1)
        h1 = hq.add_sighting("ฉจ 8794", "FD-OD-2-1", base + 60.0, vehicle_key="v1")
        h1_dup = hq.add_sighting("ฉจ 8794", "FD-OD-2-1", base + 68.0, vehicle_key="v1")
        self.assertEqual(h1["id"], h1_dup["id"])

        # Car 2 arrives 4 seconds after Car 1 (multi-car convoy -> must stay distinct!)
        h2 = hq.add_sighting("กข 4521", "FD-OD-2-1", base + 64.0, vehicle_key="v2")
        self.assertNotEqual(h1["id"], h2["id"])

        # Car 3 arrives 10 minutes later at Z1 entry
        h3 = hq.add_sighting("ขค 9012", "FD-OD-1-1", base + 660.0, vehicle_key="v3")

        stage2 = [
            {"id": "FD-OD-1-3", "ch": 3, "role": "park"},
            {"id": "FD-OD-2-4", "ch": 13, "role": "park"},
            {"id": "FD-OD-2-5", "ch": 14, "role": "park"},
        ]
        tasks = hq.build_hunt_plan(stage2, base, base + 7200.0, lead_sec=5.0, follow_sec=180.0)
        self.assertEqual(len(tasks), 3)

        # Task 1 (Car 1): tight 185s window on Z2 park cams only (not Z1!)
        self.assertEqual(tasks[0]["plate"], "ฉจ 8794")
        self.assertFalse(tasks[0]["needsRewind"])
        self.assertEqual([c["id"] for c in tasks[0]["parkCams"]], ["FD-OD-2-5", "FD-OD-2-4"])
        self.assertAlmostEqual(tasks[0]["winEndTs"] - tasks[0]["winStartTs"], 185.0, places=1)

        # Task 2 (Car 2, 4s after Car 1): overlapping window -> MUST flag needsRewind=True
        self.assertEqual(tasks[1]["plate"], "กข 4521")
        self.assertTrue(tasks[1]["needsRewind"])

        # Task 3 (Car 3, 10m later at inside entrance FD-OD-1-1): spans route cams, no rewind needed
        self.assertEqual(tasks[2]["plate"], "ขค 9012")
        self.assertFalse(tasks[2]["needsRewind"])
        self.assertEqual([c["id"] for c in tasks[2]["parkCams"]], ["FD-OD-2-5", "FD-OD-2-4", "FD-OD-1-3"])

        # Target plate filter
        filtered = hq.build_hunt_plan(stage2, base, base + 7200.0, target_plate="4521")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["plate"], "กข 4521")

        # Mark captured updates summary counts cleanly
        hq.mark_status(h1["id"], "captured", "FD-OD-2-4")
        summary = hq.get_summary(h2["id"])
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["captured"], 1)
        self.assertEqual(summary["done"], 1)


class TestCpuGuardDedupAndVehicleModel(unittest.TestCase):
    def test_cpu_guard_caps_speed_and_hysteresis(self):
        from soc_vision_reid import AdaptiveSpeedController, CpuLoadGuard

        cg = CpuLoadGuard()
        r_hi = cg.recommend_max_speed(cpu_pct=90.0, infer_ms=120.0)
        self.assertEqual(r_hi["maxSpeed"], 4)
        self.assertTrue(r_hi["changed"])

        r_mid = cg.recommend_max_speed(cpu_pct=76.0, infer_ms=120.0)
        self.assertEqual(r_mid["maxSpeed"], 8)

        # Hysteresis at 68% keeps cap at 8 (does not thrash back to 16)
        r_hyst = cg.recommend_max_speed(cpu_pct=68.0, infer_ms=120.0)
        self.assertEqual(r_hyst["maxSpeed"], 8)

        # Below 65% & fast infer unlocks full x16
        r_ok = cg.recommend_max_speed(cpu_pct=50.0, infer_ms=100.0)
        self.assertEqual(r_ok["maxSpeed"], 16)

        # AdaptiveSpeedController respects set_speed_cap(4) even during long empty stretch
        ctrl = AdaptiveSpeedController(base_step_sec=0.6, speed_mode="auto")
        ctrl.set_speed_cap(4)
        obs = ctrl.observe(1000.0, 0, 0, dt_sec=120.0)
        self.assertEqual(obs["speed"], 4)
        self.assertIn("CPU", obs["reason"])

    def test_persistent_capture_dedup_memory(self):
        from soc_vision_reid import CaptureDedupMemory

        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "mem.db")
            dm = CaptureDedupMemory(db_p)
            try:
                is_dup, _ = dm.is_duplicate("vehicle_exit", "2026-12-18", "FD-OD-2-4", 1000.0, plate="ฉจ 8794", vehicle_key="vk1")
                self.assertFalse(is_dup)
                dm.mark_captured("vehicle_exit", "2026-12-18", "FD-OD-2-4", 1000.0, event_id="ev1", plate="ฉจ 8794", vehicle_key="vk1")

                # Same plate within 15 min -> duplicate!
                is_dup2, _ = dm.is_duplicate("vehicle_exit", "2026-12-18", "FD-OD-2-7", 1200.0, plate="ฉจ8794")
                self.assertTrue(is_dup2)

                # Same vehicle_key (even with unread plate) -> duplicate!
                is_dup3, _ = dm.is_duplicate("vehicle_exit", "2026-12-18", "FD-OD-2-7", 1200.0, plate="", vehicle_key="vk1")
                self.assertTrue(is_dup3)

                # Different vehicle -> NOT duplicate
                is_dup4, _ = dm.is_duplicate("vehicle_exit", "2026-12-18", "FD-OD-2-4", 1200.0, plate="กข 4521", vehicle_key="vk2")
                self.assertFalse(is_dup4)

                # Person dedup by visual embedding + outfit on same camera
                emb_a = [1.0, 0.0, 0.0, 0.0]
                emb_same = [0.99, 0.05, 0.0, 0.0]
                emb_diff = [0.0, 1.0, 0.0, 0.0]
                dm.mark_captured("person_only", "2026-12-18", "FD-OD-1-4", 2000.0, event_id="p1", person_outfit="เสื้อสีขาว", person_emb=emb_a)
                self.assertTrue(dm.is_duplicate("person_only", "2026-12-18", "FD-OD-1-4", 2060.0, person_outfit="", person_emb=emb_same)[0])
                self.assertFalse(dm.is_duplicate("person_only", "2026-12-18", "FD-OD-1-4", 2060.0, person_outfit="เสื้อสีแดง", person_emb=emb_diff)[0])
            finally:
                dm.close()

            # Reopen DB -> persistence check
            dm2 = CaptureDedupMemory(db_p)
            try:
                self.assertTrue(dm2.is_duplicate("vehicle_exit", "2026-12-18", "FD-OD-2-4", 1300.0, plate="ฉจ 8794")[0])
                self.assertEqual(dm2.count_today("2026-12-18"), 2)
            finally:
                dm2.close()

    def test_brand_model_ocr_and_body_style(self):
        from soc_vision_reid import classify_vehicle_style, extract_brand_model_from_ocr, format_vehicle_label

        bm1, rem1 = extract_brand_model_from_ocr(["TOYOTA", "FORTUNER", "ฉจ 8794"])
        self.assertEqual(bm1, "Toyota Fortuner")
        self.assertEqual(rem1, ["ฉจ 8794"])

        bm2, rem2 = extract_brand_model_from_ocr(["ISUZU", "D-MAX", "กข 4521"])
        self.assertEqual(bm2, "Isuzu D-Max")
        self.assertEqual(rem2, ["กข 4521"])

        self.assertEqual(classify_vehicle_style(2, [0, 0, 200, 100]), "เก๋งซีดาน")
        self.assertEqual(classify_vehicle_style(2, [0, 0, 150, 140]), "SUV / PPV")
        self.assertEqual(classify_vehicle_style(7, [0, 0, 200, 140]), "รถกระบะ (Pickup)")
        self.assertEqual(classify_vehicle_style(3, [0, 0, 60, 110]), "มอเตอร์ไซค์")

        lbl = format_vehicle_label(2, [0, 0, 150, 140], brand_model="Toyota Fortuner")
        self.assertEqual(lbl, "Toyota Fortuner (SUV / PPV)")
        # Preserves remembered brand/model when current frame badge isn't legible
        lbl2 = format_vehicle_label(2, [0, 0, 150, 140], brand_model="", remembered_type=lbl)
        self.assertEqual(lbl2, "Toyota Fortuner (SUV / PPV)")


class TestSyncClockController(unittest.TestCase):
    def test_slices_shared_master_clock_target_broadcast_and_unblock(self):
        from soc_vision_reid import SyncClockController
        import threading as _th
        import time as _time

        sc = SyncClockController(1000.0, 2200.0, slice_sec=300.0, max_skew_sec=5.0)
        slices = list(sc.iter_slices())
        self.assertEqual(len(slices), 4)
        self.assertEqual(slices[0], (1000.0, 1300.0))
        self.assertEqual(slices[-1], (1900.0, 2200.0))

        sc.register_eye("FD-OD-1-1", 1000.0)
        sc.register_eye("FD-OD-2-1", 1000.0)

        # Eye 1 spots a car -> broadcasts anyTarget=True to sibling Eye 2
        r1 = sc.report_and_sync("FD-OD-1-1", 1002.0, has_target=True, max_wait_sec=0.2)
        self.assertTrue(r1["anyTarget"])
        self.assertEqual(r1["masterTs"], 1000.0)

        r2 = sc.report_and_sync("FD-OD-2-1", 1003.0, has_target=False, max_wait_sec=0.2)
        self.assertTrue(r2["anyTarget"])
        self.assertEqual(r2["masterTs"], 1002.0)

        # When Eye 1 clears target -> both eyes empty (anyTarget=False)
        r3 = sc.report_and_sync("FD-OD-1-1", 1004.0, has_target=False, max_wait_sec=0.2)
        self.assertFalse(r3["anyTarget"])

        # Fast eye waits for slow eye, then unblocks immediately when slow eye unregisters (zero deadlock)
        done_flag = []

        def _fast_eye():
            info = sc.report_and_sync("FD-OD-2-1", 1050.0, has_target=False, max_wait_sec=3.0)
            done_flag.append(info)

        t = _th.Thread(target=_fast_eye)
        t.start()
        _time.sleep(0.15)
        self.assertEqual(len(done_flag), 0)  # Still waiting for slow eye
        sc.unregister_eye("FD-OD-1-1")
        t.join(timeout=1.5)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(done_flag), 1)
        self.assertEqual(done_flag[0]["masterTs"], 1050.0)


class TestVerificationAuditTracker(unittest.TestCase):
    def test_dedup_priority_recheck_plan_and_clean_vs_verified_summary(self):
        from soc_vision_reid import VerificationAuditTracker

        # 1) Clean pass (no misses recorded)
        clean_tr = VerificationAuditTracker()
        self.assertEqual(clean_tr.build_recheck_plan([], 1000.0, 2000.0), [])
        clean_tr.finish_pass()
        cs = clean_tr.get_summary()
        self.assertEqual(cs["state"], "clean")
        self.assertIn("ไม่พบจุดตกหล่น", cs["summary"])

        # 2) Mixed misses: failed slice + unreadable plate + missed hunt (with deduplication)
        tr = VerificationAuditTracker()
        tr.record_failed_slice("FD-OD-1-1", 1000.0, 1300.0, "rtsp_open_failed")
        tr.record_failed_slice("FD-OD-1-1", 1000.0, 1300.0, "rtsp_open_failed")  # duplicate ignored
        tr.record_unreadable_plate("FD-OD-2-1", 1100.0, "vkey_1")
        tr.record_unreadable_plate("FD-OD-2-1", 1110.0, "vkey_1")  # within 25s ignored
        tr.record_missed_hunt({
            "id": "hunt_1", "plate": "ฉจ 8794", "plateNorm": "ฉจ8794",
            "vehicleKey": "veh_a", "entryCam": "FD-OD-2-1", "zone": "Z2", "entryTs": 1200.0,
        })
        tr.record_missed_hunt({
            "id": "hunt_1_dup", "plate": "ฉจ 8794", "plateNorm": "ฉจ8794",
            "vehicleKey": "veh_a", "entryCam": "FD-OD-2-1", "zone": "Z2", "entryTs": 1210.0,
        })  # same 30s bucket ignored

        cams = [
            {"id": "FD-OD-1-1", "ch": 1, "role": "plate", "zone": "Z1"},
            {"id": "FD-OD-2-1", "ch": 10, "role": "plate", "zone": "Z2"},
            {"id": "FD-OD-1-4", "ch": 4, "role": "park", "zone": "Z1"},
            {"id": "FD-OD-2-4", "ch": 13, "role": "park", "zone": "Z2"},
        ]
        plan = tr.build_recheck_plan(cams, 1000.0, 2000.0)
        self.assertEqual([t["kind"] for t in plan], ["retry_slice", "reread_plate", "missed_hunt_wide"])
        self.assertEqual(plan[0]["speedMode"], "4")
        self.assertEqual(plan[1]["speedMode"], "1")
        self.assertEqual(plan[1]["winStartTs"], 1092.0)
        self.assertEqual(plan[1]["winEndTs"], 1108.0)
        # Wide hunt expands to +360s and prioritizes non-primary zone (Z1) before Z2
        self.assertEqual(plan[2]["speedMode"], "4")
        self.assertEqual(plan[2]["winEndTs"], 1560.0)
        self.assertEqual([c["id"] for c in plan[2]["cams"]], ["FD-OD-1-4", "FD-OD-2-4"])

        tr.start_pass(len(plan))
        self.assertEqual(tr.get_summary()["state"], "running")
        tr.mark_item_done(recovered_delta=0)
        tr.mark_item_done(recovered_delta=1)
        tr.mark_item_done(recovered_delta=1)
        tr.finish_pass()
        vs = tr.get_summary()
        self.assertEqual(vs["state"], "verified")
        self.assertEqual(vs["totalChecks"], 3)
        self.assertEqual(vs["doneChecks"], 3)
        self.assertEqual(vs["recovered"], 2)
        self.assertIn("เก็บตกเพิ่ม 2 เคส", vs["summary"])


class TestIncomingVehicleFilter(unittest.TestCase):
    def test_ignores_parked_and_id_switch_but_keeps_entering_car_even_after_parking(self):
        from soc_vision_reid import IncomingVehicleFilter

        flt = IncomingVehicleFilter(enabled=True, cam_role="park", baseline_frames=4, iou_thresh=0.60)
        # 1) Opening baseline frame: parked car #1 sits at [100,100,220,200] with small 2-3px YOLO jitter
        inc, ign = flt.filter_tracks([(1, [100, 100, 220, 200], 2)], frame_idx=1, sim_ts=1000.0)
        self.assertEqual(inc, [])
        self.assertEqual(ign, 1)
        for fi, jitter in enumerate([2, -2, 3, -1, 2], start=2):
            inc, ign = flt.filter_tracks([(1, [100 + jitter, 100, 220 + jitter, 200], 2)], frame_idx=fi, sim_ts=1000.0 + fi)
            self.assertEqual(inc, [])
            self.assertEqual(ign, 1)

        # 2) YOLO ID switch on the exact same parked car later (tid=99 at frame 50) -> STILL ignored!
        inc, ign = flt.filter_tracks([(99, [102, 101, 221, 199], 2)], frame_idx=50, sim_ts=1050.0)
        self.assertEqual(inc, [])
        self.assertEqual(ign, 1)

        # 3) Pre-parked car #99 later drives OUT of its bay -> still ignored on park cam (not an incoming car)
        inc, ign = flt.filter_tracks([(99, [260, 101, 380, 199], 2)], frame_idx=60, sim_ts=1060.0)
        self.assertEqual(inc, [])
        self.assertEqual(ign, 1)

        # 4) Brand-new car #200 drives IN from road (2 consecutive frames moving > 36px net), then stops to park (frame 80)
        inc0, _ = flt.filter_tracks([(200, [10, 300, 110, 380], 2)], frame_idx=70, sim_ts=1070.0)
        self.assertEqual(inc0, [])  # 1st frame hasn't proven motion yet
        inc0b, _ = flt.filter_tracks([(200, [55, 300, 155, 380], 2)], frame_idx=71, sim_ts=1071.0)
        self.assertEqual(inc0b, [])  # 1st displacement hit waits for 2nd hit to filter YOLO spikes
        inc1, ign1 = flt.filter_tracks([(200, [75, 300, 175, 380], 2)], frame_idx=72, sim_ts=1072.0)
        self.assertEqual(len(inc1), 1)
        self.assertEqual(inc1[0][0], 200)
        self.assertEqual(ign1, 0)
        # Car #200 now parks and sits completely still -> MUST stay kept so Spawn-at-Door catches driver!
        inc2, _ = flt.filter_tracks([(200, [75, 300, 175, 380], 2)], frame_idx=80, sim_ts=1085.0)
        self.assertEqual(len(inc2), 1)
        self.assertEqual(inc2[0][0], 200)

        # 4b) Parked car #300 with +-8px jitter across 10 frames must NEVER trigger ever_moved
        for fi in range(90, 100):
            jx = 8 if fi % 2 == 0 else -8
            inc_j, ign_j = flt.filter_tracks([(300, [400 + jx, 200, 500 + jx, 280], 2)], frame_idx=fi, sim_ts=1000.0 + fi)
            self.assertEqual(inc_j, [])
            self.assertEqual(ign_j, 1)

        # 5) Disabled mode passes everything through + ConfigManager incomingOnly persistence
        flt_off = IncomingVehicleFilter(enabled=False, cam_role="park")
        inc_all, ign_all = flt_off.filter_tracks([(1, [100, 100, 220, 200], 2)], frame_idx=1, sim_ts=1000.0)
        self.assertEqual(len(inc_all), 1)
        self.assertEqual(ign_all, 0)

        with tempfile.TemporaryDirectory() as td:
            cm = ConfigManager(td, backup_path="")
            self.assertTrue(cm.get_public_settings()["incomingOnly"])
            cm.update_settings({"incomingOnly": False})
            self.assertFalse(ConfigManager(td, backup_path="").get_public_settings()["incomingOnly"])


class TestTokenPersistence(unittest.TestCase):
    def test_token_survives_restart_and_rotates_on_pin_change(self):
        from server import TokenManager

        with tempfile.TemporaryDirectory() as td:
            sec_path = os.path.join(td, ".session_secret")
            tm1 = TokenManager(secret_path=sec_path)
            tok1 = tm1.issue()
            self.assertTrue(tm1.verify(tok1))
            self.assertTrue(os.path.isfile(sec_path))

            # Simulates server restart after self-update: new TokenManager loads same secret
            tm2 = TokenManager(secret_path=sec_path)
            self.assertTrue(tm2.verify(tok1))

            # Rotating secret (e.g. when user changes PIN) invalidates old token & persists new secret
            tm2.rotate()
            self.assertFalse(tm2.verify(tok1))
            tok2 = tm2.issue()
            self.assertTrue(TokenManager(secret_path=sec_path).verify(tok2))


class TestPreflightRtsp(unittest.TestCase):
    def test_no_pass_unreachable_and_mock_rtsp_codes(self):
        import socket as _sock
        from soc_vision_reid import preflight_nvr_rtsp

        r_np = preflight_nvr_rtsp("127.0.0.1", 554, "admin", "")
        self.assertFalse(r_np["ok"])
        self.assertEqual(r_np["code"], "NO_PASS")

        # Guaranteed closed ephemeral port
        s0 = _sock.socket()
        s0.bind(("127.0.0.1", 0))
        closed_port = s0.getsockname()[1]
        s0.close()
        r_tc = preflight_nvr_rtsp("127.0.0.1", closed_port, "admin", "pw", timeout=0.5)
        self.assertFalse(r_tc["ok"])
        self.assertEqual(r_tc["code"], "TCP_UNREACHABLE")

        # Mock RTSP responder for 200, 401, 404
        for rtsp_code, expect_ok, expect_tag in [
            (200, True, "OK"),
            (401, False, "AUTH_401"),
            (404, False, "NO_RECORDING_404"),
        ]:
            srv = _sock.socket()
            srv.bind(("127.0.0.1", 0))
            srv.listen(2)
            port = srv.getsockname()[1]

            def _serve(s=srv, c=rtsp_code):
                try:
                    for _ in range(2):
                        s.settimeout(1.5)
                        conn, _ = s.accept()
                        conn.recv(2048)
                        if c == 401:
                            conn.sendall(b'RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: Basic realm="NVR"\r\n\r\n')
                        elif c == 404:
                            conn.sendall(b"RTSP/1.0 404 Not Found\r\nCSeq: 1\r\n\r\n")
                        else:
                            conn.sendall(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\nContent-Length: 0\r\n\r\n")
                        conn.close()
                except Exception:
                    pass
                finally:
                    s.close()

            th = threading.Thread(target=_serve, daemon=True)
            th.start()
            res = preflight_nvr_rtsp("127.0.0.1", port, "admin", "secret", cam_ch=1, mode="playback", start_str="20261218T060000Z", end_str="20261218T080000Z", timeout=1.5)
            th.join(timeout=2.0)
            self.assertEqual(res["ok"], expect_ok, f"rtsp_code={rtsp_code}: {res}")
            self.assertEqual(res["code"], expect_tag)

    def test_digest_qop_auth_and_clean_eof_retry(self):
        import socket as _sock
        import threading
        from soc_vision_reid import _build_rtsp_auth_header, preflight_nvr_rtsp

        hdr = _build_rtsp_auth_header(
            'Digest realm="Hikvision", nonce="abc123", qop="auth"',
            "admin", "secret", "DESCRIBE", "rtsp://127.0.0.1/Streaming/Channels/101",
        )
        self.assertIn("qop=auth", hdr)
        self.assertIn("nc=00000001", hdr)
        self.assertIn("cnonce=", hdr)

        srv = _sock.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]

        def _serve_eof():
            try:
                srv.settimeout(1.5)
                # 1st socket: return 401 and immediately close (clean EOF)
                c1, _ = srv.accept()
                c1.recv(2048)
                c1.sendall(b'RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\nWWW-Authenticate: Digest realm="NVR", nonce="xyz", qop="auth"\r\n\r\n')
                c1.close()
                # 2nd socket: accept retried DESCRIBE with Authorization and return 200 OK
                c2, _ = srv.accept()
                data = c2.recv(2048).decode("latin1", errors="replace")
                if "Authorization: Digest" in data and "qop=auth" in data:
                    c2.sendall(b"RTSP/1.0 200 OK\r\nCSeq: 2\r\nContent-Length: 0\r\n\r\n")
                else:
                    c2.sendall(b"RTSP/1.0 401 Unauthorized\r\nCSeq: 2\r\n\r\n")
                c2.close()
            except Exception:
                pass
            finally:
                srv.close()

        th = threading.Thread(target=_serve_eof, daemon=True)
        th.start()
        res = preflight_nvr_rtsp("127.0.0.1", port, "admin", "secret", cam_ch=1, mode="live", timeout=1.5)
        th.join(timeout=2.0)
        self.assertTrue(res["ok"], f"Expected clean-EOF retry success, got: {res}")
        self.assertEqual(res["code"], "OK")


class TestAiEnginesUpgrade(unittest.TestCase):
    def test_enhance_plate_crop_and_opencv_locator(self):
        from soc_vision_reid import ThaiPlateLocator, enhance_plate_crop, locate_plate_opencv

        # Dark car with bright high-contrast rectangular license plate + dark vertical strokes
        car = np.full((220, 260, 3), 35, dtype=np.uint8)
        cv2.rectangle(car, (75, 130), (185, 178), (240, 240, 240), -1)
        for sx in range(88, 176, 12):
            cv2.rectangle(car, (sx, 140), (sx + 5, 168), (20, 20, 20), -1)
        box = locate_plate_opencv(car)
        self.assertIsNotNone(box)
        x1, y1, x2, y2 = box
        self.assertTrue(x2 > x1 and y2 > y1)
        self.assertGreaterEqual(y1, 100)

        tiny = car[130:155, 75:185]  # 25px tall
        enh = enhance_plate_crop(tiny)
        self.assertGreaterEqual(enh.shape[0], 64)

        loc = ThaiPlateLocator(models_dir="", auto_download=False)
        self.assertEqual(loc.backend, "opencv-plate")
        crop, lbox, src = loc.locate(car)
        self.assertIsNotNone(crop)
        self.assertIsNotNone(lbox)
        self.assertEqual(src, "opencv-plate")

    def test_decode_yolo_plate_output_and_thai_ocr_line_sort(self):
        from soc_vision_reid import decode_yolo_plate_output, sort_ocr_lines_thai

        # Mock (1, 5, 3) letterboxed YOLOv8 output (orig 200x100 scaled into 320x320 -> scale=1.6, pad_x=0, pad_y=80)
        raw = np.zeros((1, 5, 3), dtype=np.float32)
        raw[0, :, 1] = [160.0, 180.0, 80.0, 32.0, 0.87]
        det = decode_yolo_plate_output(raw, orig_w=200, orig_h=100, pad_x=0, pad_y=80, scale=1.6, conf_thresh=0.35)
        self.assertIsNotNone(det)
        x1, y1, x2, y2, score = det
        self.assertAlmostEqual(score, 0.87, places=2)
        self.assertTrue(0 <= x1 < x2 <= 200)
        self.assertTrue(0 <= y1 < y2 <= 100)

        # Jumbled Thai plate tokens: province (bottom) before digits (top)
        items = [
            ([[10, 50], [90, 50], [90, 70], [10, 70]], "กรุงเทพมหานคร", 0.90),
            ([[55, 10], [95, 10], [95, 35], [55, 35]], "8794", 0.95),
            ([[10, 12], [50, 12], [50, 35], [10, 35]], "ฉจ", 0.92),
        ]
        ordered = [t for _, t, _ in sort_ocr_lines_thai(items)]
        self.assertEqual(ordered, ["ฉจ", "8794", "กรุงเทพมหานคร"])

    def test_reid_embedder_fallback_and_vehicle_reid_threshold(self):
        from soc_vision_reid import ReIDEmbedder, VehicleMemoryDB

        emb = ReIDEmbedder(use_deep=False, models_dir="", auto_download=False)
        self.assertEqual(emb.backend, "opencv-hsv-lab")
        car_img = np.full((80, 120, 3), (30, 150, 220), dtype=np.uint8)
        vec = emb.embed(car_img)
        self.assertGreater(len(vec), 10)

        db = VehicleMemoryDB(":memory:", backend="onnx-vehicle-reid")
        try:
            key, visits = db.remember_vehicle("กข1234", "รถยนต์", "ส้ม", vec, "FD-OD-2-1", "Z2", ["FD-OD-2-1"], 1797555600.0)
            self.assertGreaterEqual(visits, 1)
            status, _, pct = db.verify_driver_owner(key, vec, "เสื้อสีขาว")
            self.assertEqual(status, "first_record")
            status2, _, pct2 = db.verify_driver_owner(key, vec, "เสื้อสีขาว")
            self.assertEqual(status2, "matched_owner")
            self.assertGreaterEqual(pct2, 68)
        finally:
            db.close()


class TestLauncherWatchdog(unittest.TestCase):
    def test_watchdog_stops_on_clean_exit_and_restarts_on_crash(self):
        from types import SimpleNamespace
        from soc_local_launcher import run_watchdog

        calls_clean = []

        def _run_clean(cmd):
            calls_clean.append(cmd)
            return SimpleNamespace(returncode=0)

        self.assertEqual(run_watchdog(["--online"], restart_delay_sec=0, runner=_run_clean), 0)
        self.assertEqual(len(calls_clean), 1)
        self.assertNotIn("--watchdog", calls_clean[0])

        seq = [1, 2, 0]
        calls_retry = []

        def _run_retry(cmd):
            calls_retry.append(cmd)
            return SimpleNamespace(returncode=seq.pop(0))

        self.assertEqual(run_watchdog(["--online"], max_restarts_per_min=5, restart_delay_sec=0, runner=_run_retry), 0)
        self.assertEqual(len(calls_retry), 3)


class TestNvrCameraDiscoveryAndAngle(unittest.TestCase):
    def test_xml_parse_25plus_channels_and_clean_cameras_cap(self):
        from local_store import clean_cameras
        from nvr_cameras import parse_hikvision_channels_xml

        items = []
        for ch in range(1, 27):
            name = f"FD-IN-3-{ch}" if ch > 18 else f"FD-OD-1-{ch}"
            items.append(
                f"<InputProxyChannel><id>{ch}</id><name>{name}</name><enabled>true</enabled></InputProxyChannel>"
            )
        xml_bytes = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<InputProxyChannelList xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            + "".join(items)
            + "</InputProxyChannelList>"
        ).encode("utf-8")

        parsed = parse_hikvision_channels_xml(xml_bytes)
        self.assertEqual(len(parsed), 26)
        self.assertEqual(parsed[0]["ch"], 1)
        self.assertEqual(parsed[-1]["name"], "FD-IN-3-26")

        mixed = [f"FD-OD-1-{i}" for i in range(1, 20)] + [f"NVR6-D{i}" for i in range(20, 35)]
        cleaned = clean_cameras(mixed)
        self.assertEqual(len(cleaned), 34)
        self.assertIn("NVR6-D34", cleaned)

    def test_classify_all_four_angles_and_empty_name_fallback(self):
        from nvr_cameras import classify_camera_angle

        dummy = np.zeros((720, 1280, 3), dtype=np.uint8)
        # 1. plate: close car / plate visible
        r_plate = classify_camera_angle(
            dummy, detections={"cars": [(100, 200, 460, 500)], "persons": [], "plate_hits": 1}
        )
        self.assertEqual(r_plate["role"], "plate")

        # 2. hybrid: multiple mid-distance cars
        r_hybrid = classify_camera_angle(
            dummy,
            detections={"cars": [(100, 200, 300, 380), (400, 220, 620, 400)], "persons": [], "plate_hits": 0},
        )
        self.assertEqual(r_hybrid["role"], "hybrid")

        # 3. park: distant car in wide parking lot
        r_park = classify_camera_angle(
            dummy, detections={"cars": [(100, 200, 190, 270)], "persons": [], "plate_hits": 0}
        )
        self.assertEqual(r_park["role"], "park")

        # 4. person: no cars, people walking
        r_person = classify_camera_angle(
            dummy, detections={"cars": [], "persons": [(300, 150, 380, 420)], "plate_hits": 0}
        )
        self.assertEqual(r_person["role"], "person")

        # 5. empty scene name fallback
        self.assertEqual(classify_camera_angle(dummy, cam_name="FD-IN-LOBBY-1", detections={"cars": [], "persons": [], "plate_hits": 0})["role"], "person")
        self.assertEqual(classify_camera_angle(dummy, cam_name="MAIN-GATE-A", detections={"cars": [], "persons": [], "plate_hits": 0})["role"], "plate")

    def test_registry_persistence_and_api_cameras_endpoint(self):
        from nvr_cameras import load_camera_registry, save_camera_registry
        from soc_vision_reid import CAMERA_ZONE_MAP, register_dynamic_cameras

        with tempfile.TemporaryDirectory() as td:
            cams = [
                {"id": "FD-OD-1-1", "ch": 1, "role": "plate", "zone": "ทางเข้า โซน 1", "enabled": True},
                {"id": "FD-IN-LOBBY-1", "ch": 22, "role": "person", "zone": "ภายใน โซน 3", "enabled": True, "angleNote": "ทางเดิน"},
                {"id": "NVR6-D25", "ch": 25, "role": "park", "zone": "NVR6 ช่อง D25", "enabled": True},
            ]
            save_camera_registry(td, cams)
            loaded = load_camera_registry(td)
            self.assertEqual(len(loaded), 3)
            self.assertEqual(loaded[1]["role"], "person")
            register_dynamic_cameras(loaded)
            self.assertEqual(CAMERA_ZONE_MAP.get("NVR6-D25"), "Z_NVR")

            srv, ctx = create_server(host="127.0.0.1", port=0, base_dir=td, data_dir=td)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                with urlreq.urlopen(f"{base}/api/cameras", timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(len(data["cameras"]), 3)
                self.assertIn("discovery", data)
            finally:
                srv.shutdown()
                ctx.shutdown()
                srv.server_close()

    def test_sanitize_collapses_spaces_and_hyphens(self):
        from nvr_cameras import infer_zone_from_name, sanitize_cam_id

        cid = sanitize_cam_id("FD-OD- 2-1", 10)
        self.assertEqual(cid, "FD-OD-2-1")
        self.assertIn("2", infer_zone_from_name(cid, 10))

    def test_discover_filters_ghost_channels_and_preserves_on_total_failure(self):
        from unittest import mock
        import nvr_cameras

        cams_64 = [
            {"id": f"FD-OD-{i}", "ch": i, "role": "hybrid", "zone": f"Z{i}", "enabled": True}
            if i <= 37
            else {"id": f"NVR6-D{i}", "ch": i, "role": "hybrid", "zone": f"NVR6 ช่อง D{i}", "enabled": True}
            for i in range(1, 65)
        ]
        cfg = {"nvr_ip": "192.168.25.205", "rtsp_port": 554, "nvr_user": "admin", "nvr_pass": "secret"}

        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.object(nvr_cameras, "discover_nvr_cameras", return_value=(cams_64, "isapi_proxy")),
                mock.patch.object(
                    nvr_cameras,
                    "_grab_rtsp_frame",
                    side_effect=lambda *args, **kwargs: (object() if args[4] <= 37 else None),
                ),
                mock.patch.object(
                    nvr_cameras,
                    "classify_camera_angle",
                    return_value={"role": "park", "label": "ลานจอด", "roleSource": "auto", "angleNote": ""},
                ),
            ):
                res = nvr_cameras.discover_and_classify_all_cameras(cfg, td, max_channels=64)

            self.assertEqual(res["total"], 37)
            self.assertEqual(res["droppedOffline"], 27)
            saved = nvr_cameras.load_camera_registry(td)
            self.assertEqual([c["ch"] for c in saved], list(range(1, 38)))

            # Safety fallback: if 0 channels return a frame, do not wipe registry to 0
            with (
                mock.patch.object(nvr_cameras, "discover_nvr_cameras", return_value=(cams_64[:5], "isapi_proxy")),
                mock.patch.object(nvr_cameras, "_grab_rtsp_frame", return_value=None),
                mock.patch.object(
                    nvr_cameras,
                    "classify_camera_angle",
                    return_value={"role": "park", "label": "ลานจอด", "roleSource": "auto", "angleNote": ""},
                ),
            ):
                res_empty = nvr_cameras.discover_and_classify_all_cameras(cfg, td, max_channels=64)

            self.assertEqual(res_empty["total"], 5)
            self.assertEqual(res_empty["droppedOffline"], 0)

    def test_pinned_entrance_and_fallback_role_preserved(self):
        from nvr_cameras import classify_camera_angle
        from soc_vision_reid import CAMERA_ZONE_MAP, cameras_connected

        ent = classify_camera_angle(
            None,
            cam_name="FD-OD-4-6",
            detections={"cars": [], "persons": [], "plate_hits": 0},
        )
        self.assertEqual(ent["role"], "plate")
        self.assertEqual(ent["roleSource"], "known_entrance")

        kept = classify_camera_angle(
            None,
            cam_name="FD-OD-2-1",
            fallback_role="plate",
            detections={"cars": [], "persons": [], "plate_hits": 0},
        )
        self.assertEqual(kept["role"], "plate")
        self.assertEqual(kept["roleSource"], "known_map")

        self.assertEqual(CAMERA_ZONE_MAP.get("FD-OD-5-8"), "Z5")
        self.assertEqual(cameras_connected("FD-OD-4-6", "FD-OD-1-3"), 0.80)
        from nvr_cameras import OUTSIDE_ROAD_CAMS, PINNED_ENTRANCE_CAMS
        from soc_vision_reid import MAIN_ENTRANCE_CAMS
        self.assertEqual(PINNED_ENTRANCE_CAMS, {"FD-OD-4-6", "FD-OD-1-1"})
        self.assertEqual(MAIN_ENTRANCE_CAMS, {"FD-OD-4-6", "FD-OD-1-1"})
        self.assertEqual(OUTSIDE_ROAD_CAMS, {"FD-OD-5-8", "FD-OD-6-2"})
        self.assertEqual(CAMERA_ZONE_MAP.get("FD-OD-5-7"), "Z5")
        self.assertEqual(cameras_connected("FD-OD-1-1", "FD-OD-5-3"), 0.80)

    def test_main_entrance_all_zone_hunt_convoy_merge_and_role_learner(self):
        from nvr_cameras import CameraRoleLearner, load_camera_registry, save_camera_registry
        from server import normalize_command
        from soc_vision_reid import VehicleHuntQueue, merge_convoy_hunt_tasks

        # 1. Server defaults to 10 workers and clamps to 12
        self.assertEqual(normalize_command({})["workers"], 10)
        self.assertEqual(normalize_command({"workers": 20})["workers"], 12)

        # 2. Inside-hospital entrance (FD-OD-4-6) hunt plan spans ALL zones and merges overlapping multi-car convoys
        q = VehicleHuntQueue()
        q.add_sighting("1กก1111", "FD-OD-4-6", 1000.0)
        q.add_sighting("2ขข2222", "FD-OD-4-6", 1040.0)
        q.add_sighting("3คค3333", "FD-OD-4-6", 1400.0)
        s2_cams = [
            {"id": "FD-OD-1-3", "ch": 3, "role": "park", "zone": "Z1"},
            {"id": "FD-OD-3-1", "ch": 18, "role": "park", "zone": "Z3"},
            {"id": "FD-OD-6-1", "ch": 34, "role": "hybrid", "zone": "Z6"},
        ]
        raw_tasks = q.build_hunt_plan(s2_cams, 900.0, 1700.0, lead_sec=0.0, follow_sec=180.0)
        self.assertEqual(len(raw_tasks), 3)
        self.assertEqual({c["id"] for c in raw_tasks[0]["parkCams"]}, {"FD-OD-1-3", "FD-OD-3-1", "FD-OD-6-1"})
        merged = merge_convoy_hunt_tasks(raw_tasks)
        self.assertEqual(len(merged), 2)
        self.assertEqual(len(merged[0]["targets"]), 2)
        self.assertIn("1กก1111", merged[0]["plate"])
        self.assertIn("2ขข2222", merged[0]["plate"])
        self.assertEqual(len(merged[1]["targets"]), 1)

        # 3. CameraRoleLearner updates uncategorized cameras, never overwrites known_entrance
        with tempfile.TemporaryDirectory() as td:
            save_camera_registry(td, [
                {"id": "FD-OD-5-8", "ch": 33, "role": "plate", "roleSource": "known_entrance", "enabled": True},
                {"id": "FD-OD-4-1", "ch": 20, "role": "hybrid", "roleSource": "discovered", "enabled": True},
                {"id": "FD-OD-6-2", "ch": 35, "role": "hybrid", "roleSource": "discovered", "enabled": True},
                {"id": "FD-OD-3-3", "ch": 36, "role": "hybrid", "roleSource": "discovered", "enabled": True},
            ])
            learner = CameraRoleLearner()
            # Try to misclassify FD-OD-5-8 as park -> must stay known_entrance plate
            learner.record("FD-OD-5-8", cars=5, parked_events=2)
            learner.record("FD-OD-5-8", cars=5, parked_events=2)
            # FD-OD-4-1 sees parked driver exits -> park
            learner.record("FD-OD-4-1", cars=2, parked_events=1, persons=1)
            learner.record("FD-OD-4-1", cars=1, persons=1)
            # FD-OD-6-2 sees close plates only -> plate
            learner.record("FD-OD-6-2", cars=1, plate_hits=1, max_car_w_ratio=0.22)
            learner.record("FD-OD-6-2", cars=1, plate_hits=1, max_car_w_ratio=0.20)
            # FD-OD-3-3 sees people only -> person
            learner.record("FD-OD-3-3", persons=1)
            learner.record("FD-OD-3-3", persons=2)

            changed = learner.apply_to_registry(td)
            self.assertEqual(changed, 3)
            by_id = {c["id"]: c for c in load_camera_registry(td)}
            self.assertEqual(by_id["FD-OD-5-8"]["role"], "plate")
            self.assertEqual(by_id["FD-OD-5-8"]["roleSource"], "known_entrance")
            self.assertEqual(by_id["FD-OD-4-1"]["role"], "park")
            self.assertEqual(by_id["FD-OD-4-1"]["roleSource"], "auto_learned")
            self.assertEqual(by_id["FD-OD-6-2"]["role"], "plate")
            self.assertEqual(by_id["FD-OD-6-2"]["roleSource"], "auto_learned")
            self.assertEqual(by_id["FD-OD-3-3"]["role"], "person")
            self.assertEqual(by_id["FD-OD-3-3"]["roleSource"], "auto_learned")

    def test_v200_isapi_vmd_roi_direction_plate_vote_and_topology_dispatch(self):
        from nvr_cameras import parse_isapi_search_windows
        from soc_intelligence import IntelligenceDB
        from soc_vision_reid import EntranceZoneFilter, PlateVoteBuffer, VehicleHuntQueue

        # 1. ISAPI VMD search XML parsing & window merge
        sample_xml = b"""
        <CMSearchResult>
          <matchList>
            <searchMatchItem><timeSpan><startTime>2026-12-18T00:00:10Z</startTime><endTime>2026-12-18T00:00:25Z</endTime></timeSpan></searchMatchItem>
            <searchMatchItem><timeSpan><startTime>2026-12-18T00:00:35Z</startTime><endTime>2026-12-18T00:00:50Z</endTime></timeSpan></searchMatchItem>
            <searchMatchItem><timeSpan><startTime>2026-12-18T00:10:00Z</startTime><endTime>2026-12-18T00:10:20Z</endTime></timeSpan></searchMatchItem>
          </matchList>
        </CMSearchResult>
        """
        wins = parse_isapi_search_windows(sample_xml, merge_gap_sec=20.0, pad_sec=5.0)
        self.assertEqual(len(wins), 2)
        self.assertGreater(wins[0][1] - wins[0][0], 40.0)

        # 2. FD-OD-5-8 ROI excludes outside public road (by_n < 0.28) & departing cars (left-to-right)
        roi = EntranceZoneFilter("FD-OD-5-8")
        kept, ign = roi.filter_tracks([
            (1, [200, 80, 350, 180], 2),    # by_n = 180/720 = 0.25 -> public road (ignored)
            (2, [800, 320, 960, 480], 2),   # by_n = 480/720 = 0.667 -> hospital ramp (kept, first pos)
            (3, [400, 320, 560, 480], 2),   # departing car start
        ], 1280, 720)
        self.assertEqual([t[0] for t in kept], [2, 3])
        self.assertEqual(ign, 1)
        kept2, ign2 = roi.filter_tracks([
            (2, [650, 320, 810, 480], 2),   # moving RTL -> entering hospital (kept)
            (3, [500, 320, 660, 480], 2),   # moving LTR (dx = +100/1280 = +0.078) -> departing (ignored)
        ], 1280, 720)
        self.assertEqual([t[0] for t in kept2], [2])
        self.assertEqual(ign2, 1)

        # 3. Multi-frame weighted Thai PlateVoteBuffer
        voter = PlateVoteBuffer()
        voter.add(9, "1กX12", 55, sharpness=40.0)
        voter.add(9, "1กข1234", 82, sharpness=140.0)
        voter.add(9, "1กข1234", 78, sharpness=120.0)
        best_p, best_c = voter.best(9)
        self.assertEqual(best_p, "1กข1234")
        self.assertEqual(best_c, 82)

        # 4. Topology Priority Dispatch orders learned fast/frequent destination cameras first
        with tempfile.TemporaryDirectory() as td:
            idb = IntelligenceDB(td)
            try:
                idb.record_transition("FD-OD-4-6", "FD-OD-6-1", 22.0)
                idb.record_transition("FD-OD-4-6", "FD-OD-2-3", 65.0)
                topo_w = idb.get_outbound_weights("FD-OD-4-6")
                self.assertIn("FD-OD-6-1", topo_w)
                q = VehicleHuntQueue()
                q.add_sighting("1กข1234", "FD-OD-4-6", 1000.0)
                cams = [
                    {"id": "FD-OD-1-3", "ch": 3, "role": "park", "zone": "Z1"},
                    {"id": "FD-OD-2-3", "ch": 12, "role": "park", "zone": "Z2"},
                    {"id": "FD-OD-6-1", "ch": 34, "role": "hybrid", "zone": "Z6"},
                ]
                plan = q.build_hunt_plan(cams, 900.0, 1400.0, topology_weights=topo_w)
                ordered_ids = [c["id"] for c in plan[0]["parkCams"]]
                self.assertEqual(ordered_ids, ["FD-OD-6-1", "FD-OD-2-3", "FD-OD-1-3"])
            finally:
                idb.close()


class TestIntelligenceAndPersonRelay(unittest.TestCase):
    def test_motion_gate_and_person_embedder(self):
        from soc_intelligence import MotionGate, PersonReIDEmbedder

        gate = MotionGate(diff_thresh=22, min_ratio=0.01)
        static_a = np.full((180, 320, 3), 40, dtype=np.uint8)
        self.assertTrue(gate.has_motion("CAM-1", static_a))  # first frame initializes
        self.assertFalse(gate.has_motion("CAM-1", static_a.copy()))  # identical frame skipped
        moving = static_a.copy()
        cv2.rectangle(moving, (40, 40), (140, 140), (240, 240, 240), -1)
        self.assertTrue(gate.has_motion("CAM-1", moving))
        self.assertGreater(gate.skip_pct(), 0.0)

        emb = PersonReIDEmbedder()
        red_person = np.zeros((120, 60, 3), dtype=np.uint8)
        red_person[15:65, :] = (20, 20, 220)   # red upper
        red_person[65:110, :] = (30, 30, 30)   # dark pants
        blue_person = np.zeros((120, 60, 3), dtype=np.uint8)
        blue_person[15:65, :] = (220, 80, 20)  # blue upper
        blue_person[65:110, :] = (180, 180, 180)
        v_r1, b1 = emb.embed(red_person)
        v_r2, _ = emb.embed(np.clip(red_person.astype(np.int16) + 6, 0, 255).astype(np.uint8))
        v_b, _ = emb.embed(blue_person)
        self.assertEqual(b1, "outfit-hsv-lab")
        self.assertGreater(cosine_sim(v_r1, v_r2), cosine_sim(v_r1, v_b))

    def test_person_relay_topology_and_baseline_anomaly(self):
        from soc_intelligence import IntelligenceDB, PersonRelayMesh

        with tempfile.TemporaryDirectory() as td:
            db = IntelligenceDB(td)
            try:
                mesh = PersonRelayMesh(db, match_threshold=0.72)
                vec = [0.1] * 96
                r1 = mesh.observe_person("FD-OD-2-7", 1000.0, vec, outfit="เสื้อสีขาว", plate="ฉจ 8794", vehicle_key="v1")
                self.assertFalse(r1["relayed"])
                r2 = mesh.observe_person("FD-IN-LOBBY-1", 1018.0, vec, outfit="เสื้อสีขาว")
                self.assertTrue(r2["relayed"])
                self.assertEqual(r2["plate"], "ฉจ 8794")
                self.assertEqual(r2["route"], ["FD-OD-2-7", "FD-IN-LOBBY-1"])
                self.assertIn("ฉจ 8794", r2["report"])

                topo = db.get_topology()
                self.assertEqual(len(topo), 1)
                self.assertEqual(topo[0]["fromCam"], "FD-OD-2-7")
                self.assertEqual(topo[0]["toCam"], "FD-IN-LOBBY-1")

                # Baseline learns quiet night hour, then flags unexpected person
                for _ in range(12):
                    anom, _ = db.update_baseline("FD-IN-LOBBY-1", 2, 0, 0)
                    self.assertFalse(anom)
                anom2, msg2 = db.update_baseline("FD-IN-LOBBY-1", 2, 0, 2)
                self.assertTrue(anom2)
                self.assertIn("FD-IN-LOBBY-1", msg2)
            finally:
                db.close()

    def test_manual_job_delete_and_intelligence_api(self):
        with tempfile.TemporaryDirectory() as td:
            cm = ConfigManager(td, backup_path="")
            self.assertFalse(cm.get_public_settings()["autoCleanupEnabled"])

            srv, ctx = create_server(host="127.0.0.1", port=0, base_dir=td, data_dir=td)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                ctx.intel_db.add_report("study", "FD-OD-2-7", "รายงานทดสอบข้อความ")
                with urlreq.urlopen(f"{base}/api/intelligence", timeout=5) as resp:
                    idata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(idata["ok"])
                self.assertEqual(len(idata["reports"]), 1)

                car_b64 = _make_sample_jpeg_b64((20, 120, 220))
                ctx.store.ingest_event({
                    "id": "job_clear_1",
                    "date": "2026-12-19",
                    "capturedAt": 1797645000000,
                    "plate": "กข 9999",
                    "carImg": car_b64,
                })
                self.assertEqual(len(ctx.store.list_events("2026-12-19")), 1)
                req = urlreq.Request(
                    f"{base}/api/jobs/clear",
                    data=json.dumps({"date": "2026-12-19"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlreq.urlopen(req, timeout=5) as resp:
                    cdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(cdata["ok"])
                self.assertEqual(cdata["deletedEvents"], 1)
                self.assertEqual(len(ctx.store.list_events("2026-12-19")), 0)
            finally:
                srv.shutdown()
                ctx.shutdown()
                srv.server_close()


class TestBrainSyncAndVault(unittest.TestCase):
    def test_vehicle_memory_export_import_merge(self):
        from soc_vision_reid import VehicleMemoryDB

        with tempfile.TemporaryDirectory() as td:
            db1 = VehicleMemoryDB(os.path.join(td, "m1.db"))
            db2 = VehicleMemoryDB(os.path.join(td, "m2.db"))
            try:
                db1.remember_vehicle("ฉจ 8794", "Toyota Fortuner", "ขาว", [0.1, 0.2, 0.3], "FD-OD-2-1", "Z2", ["FD-OD-2-1"], 1000.0)
                db1.remember_vehicle("ฉจ 8794", "Toyota Fortuner", "ขาว", [0.1, 0.2, 0.3], "FD-OD-2-7", "Z2", ["FD-OD-2-1", "FD-OD-2-7"], 1700.0, matched_key="P_ฉจ8794")
                db2.remember_vehicle("กข 4521", "Isuzu D-Max", "ดำ", [0.4, 0.5, 0.6], "FD-OD-1-1", "Z1", ["FD-OD-1-1"], 1100.0)
                # Older partial entry for same key on db2 must preserve higher visit_count & newer route from db1
                db2.remember_vehicle("", "", "", [], "FD-OD-1-1", "Z1", ["FD-OD-1-1"], 900.0, matched_key="P_ฉจ8794")

                snap = db1.export_snapshot()
                self.assertEqual(len(snap["vehicles"]), 1)
                res = db2.import_snapshot(snap)
                self.assertEqual(res["total"], 2)
                self.assertEqual(res["merged"], 1)

                merged = db2.export_snapshot()["vehicles"]
                by_key = {v["vehicle_key"]: v for v in merged}
                self.assertIn("P_ฉจ8794", by_key)
                self.assertIn("P_กข4521", by_key)
                self.assertEqual(by_key["P_ฉจ8794"]["plate"], "ฉจ 8794")
                self.assertEqual(by_key["P_ฉจ8794"]["visit_count"], 2)
                self.assertEqual(by_key["P_ฉจ8794"]["last_cam"], "FD-OD-2-7")
                self.assertNotEqual(by_key["P_ฉจ8794"]["car_emb"], "[]")
            finally:
                db1.close()
                db2.close()

    def test_intelligence_export_import_merge(self):
        from soc_intelligence import IntelligenceDB

        with tempfile.TemporaryDirectory() as td:
            d1 = IntelligenceDB(os.path.join(td, "i1"))
            d2 = IntelligenceDB(os.path.join(td, "i2"))
            try:
                d1.record_transition("FD-OD-2-7", "FD-IN-LOBBY-1", 18.0)
                d1.record_transition("FD-OD-2-7", "FD-IN-LOBBY-1", 22.0)
                d1.update_baseline("FD-IN-LOBBY-1", 8, 1, 3)
                d1.add_report("study", "FD-IN-LOBBY-1", "รายงานเดินเข้าโถง")

                snap = d1.export_snapshot()
                r1 = d2.import_snapshot(snap)
                self.assertEqual(r1["transitions"], 1)
                self.assertEqual(r1["baselines"], 1)
                self.assertEqual(r1["reports"], 1)

                # Re-importing same snapshot must deduplicate reports and keep counts stable
                r2 = d2.import_snapshot(snap)
                self.assertEqual(r2["reports"], 0)
                self.assertEqual(len(d2.list_reports(10)), 1)
                self.assertEqual(d2.get_topology()[0]["count"], 2)
            finally:
                d1.close()
                d2.close()

    def test_brain_http_export_import_and_pull_sync(self):
        from soc_vision_reid import VehicleMemoryDB

        with tempfile.TemporaryDirectory() as td_cam, tempfile.TemporaryDirectory() as td_ctrl:
            srv_cam, ctx_cam = create_server(host="127.0.0.1", port=0, base_dir=td_cam, data_dir=td_cam)
            srv_ctrl, ctx_ctrl = create_server(host="127.0.0.1", port=0, base_dir=td_ctrl, data_dir=td_ctrl)
            t1 = threading.Thread(target=srv_cam.serve_forever, daemon=True)
            t2 = threading.Thread(target=srv_ctrl.serve_forever, daemon=True)
            t1.start()
            t2.start()
            try:
                cam_url = f"http://127.0.0.1:{srv_cam.server_address[1]}"
                ctrl_url = f"http://127.0.0.1:{srv_ctrl.server_address[1]}"

                vdb = VehicleMemoryDB(os.path.join(td_cam, "soc_vision_memory.db"))
                try:
                    vdb.remember_vehicle("ขค 1234", "Honda CR-V", "เงิน", [0.2, 0.3], "FD-OD-2-2", "Z2", ["FD-OD-2-2"], 2000.0)
                finally:
                    vdb.close()
                ctx_cam.intel_db.record_transition("FD-OD-2-2", "FD-OD-2-7", 15.0)
                ctx_cam.intel_db.update_baseline("FD-OD-2-2", 9, 2, 1)
                ctx_cam.intel_db.add_report("study", "FD-OD-2-2", "รายงานทดสอบซิงก์")

                with urlreq.urlopen(f"{cam_url}/api/brain/export", timeout=5) as resp:
                    exp = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(exp["ok"])
                self.assertEqual(exp["stats"]["vehicles"], 1)
                self.assertEqual(exp["stats"]["transitions"], 1)

                # Control PC pulls from Camera PC automatically
                ok, msg, res = ctx_ctrl.sync_brain_from_source(cam_url)
                self.assertTrue(ok, msg)
                self.assertEqual(res["vehicles"]["total"], 1)

                # Verify Control PC /api/brain/export now holds the synced brain
                with urlreq.urlopen(f"{ctrl_url}/api/brain/export", timeout=5) as resp:
                    cexp = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(cexp["stats"]["vehicles"], 1)
                self.assertEqual(cexp["stats"]["transitions"], 1)
                self.assertEqual(cexp["stats"]["baselines"], 1)
                self.assertEqual(cexp["stats"]["reports"], 1)

                # Verify POST /api/brain/import works directly
                req = urlreq.Request(
                    f"{cam_url}/api/brain/import",
                    data=json.dumps(cexp).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlreq.urlopen(req, timeout=5) as resp:
                    imp = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(imp["ok"])
                self.assertEqual(imp["vehicles"]["total"], 1)
            finally:
                srv_cam.shutdown()
                srv_ctrl.shutdown()
                ctx_cam.shutdown()
                ctx_ctrl.shutdown()
                srv_cam.server_close()
                srv_ctrl.server_close()

    def test_server_imports_without_cv2_or_numpy(self):
        import subprocess as _sp
        import sys as _sys

        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import sys; sys.path.insert(0, " + repr(root_dir) + "); "
            "sys.modules['cv2']=None; sys.modules['numpy']=None; "
            "import server; "
            "assert server.IntelligenceDB is not None; "
            "assert server.VehicleMemoryDB is not None"
        )
        proc = _sp.run([_sys.executable, "-c", code], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_updater_allows_future_root_py_and_blocks_secrets(self):
        import io as _io
        import zipfile as _zf
        from updater import apply_update_zip_bytes

        buf = _io.BytesIO()
        with _zf.ZipFile(buf, "w") as z:
            z.writestr("server.py", "# core\n")
            z.writestr("new_future_module.py", "# future\n")
            z.writestr("config.json", '{"nvr_pass":"LEAK"}')
            z.writestr("data/soc_vision_local.db", b"BAD_DB")
            z.writestr("evil.exe", b"MZ")
        with tempfile.TemporaryDirectory() as td:
            res = apply_update_zip_bytes(buf.getvalue(), td)
            self.assertIn("new_future_module.py", res["updatedFiles"])
            self.assertTrue(os.path.isfile(os.path.join(td, "new_future_module.py")))
            self.assertFalse(os.path.exists(os.path.join(td, "config.json")))
            self.assertFalse(os.path.exists(os.path.join(td, "data", "soc_vision_local.db")))
            self.assertFalse(os.path.exists(os.path.join(td, "evil.exe")))

    def test_index_html_inline_script_has_no_unguarded_missing_ids(self):
        import re as _re
        import subprocess as _sp

        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        html_path = os.path.join(root_dir, "web", "index.html")
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()

        scripts = _re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=_re.DOTALL | _re.IGNORECASE)
        inline_js = "\n".join(s for s in scripts if s.strip())
        self.assertTrue(inline_js)
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(inline_js)
            tmp_js = tf.name
        try:
            proc = _sp.run(["node", "--check", tmp_js], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        finally:
            try:
                os.remove(tmp_js)
            except OSError:
                pass

        html_ids = set(_re.findall(r'\bid=["\']([^"\']+)["\']', html))
        for var_name, elem_id in _re.findall(r"var\s+(\w+)\s*=\s*document\.getElementById\(['\"]([^'\"]+)['\"]\)", inline_js):
            if elem_id not in html_ids:
                # Must never call unguarded var.addEventListener( at top-level
                for line in inline_js.splitlines():
                    if _re.match(rf"^\s*{_re.escape(var_name)}\.addEventListener\(", line):
                        # Verify line is inside an `if (var_name)` guard
                        idx = inline_js.index(line)
                        preceding = inline_js[max(0, idx - 80):idx]
                        self.assertRegex(
                            preceding,
                            rf"if\s*\(\s*{_re.escape(var_name)}\s*\)",
                            msg=f"Unguarded {var_name}.addEventListener for missing #{elem_id}",
                        )

    def test_v210_split_windows_max_span_chunks_40min(self):
        from nvr_cameras import split_windows_max_span

        chunks = split_windows_max_span([(1000.0, 3400.0)], max_span_sec=180.0)
        self.assertEqual(len(chunks), 14)  # 2400s / 180s = 13.33 -> 14 chunks
        self.assertAlmostEqual(chunks[0][0], 1000.0)
        self.assertAlmostEqual(chunks[-1][1], 3400.0)
        for ws, we in chunks:
            self.assertGreater(we, ws)
            self.assertLessEqual(we - ws, 180.0 + 1e-6)

    def test_v210_frame_has_motion_and_roi_crop(self):
        import numpy as np
        from soc_vision_reid import frame_has_motion

        base = np.zeros((360, 640, 3), dtype=np.uint8)
        mot0, g0 = frame_has_motion(None, base, roi_min_y_norm=0.28)
        self.assertTrue(mot0)  # First frame always runs

        mot1, g1 = frame_has_motion(g0, base, roi_min_y_norm=0.28)
        self.assertFalse(mot1)  # Identical static frame skipped

        # Motion ONLY on outside public road (y < 0.28 * 360 = 100) must be ignored
        top_only = base.copy()
        top_only[10:60, 100:260] = 220
        mot_top, _ = frame_has_motion(g1, top_only, roi_min_y_norm=0.28)
        self.assertFalse(mot_top)

        # Car entering hospital ramp ROI (y >= 100) triggers motion
        roi_car = base.copy()
        roi_car[180:290, 220:380] = 220
        mot_roi, _ = frame_has_motion(g1, roi_car, roi_min_y_norm=0.28)
        self.assertTrue(mot_roi)

    def _import_spa(self):
        import types
        from unittest.mock import MagicMock, patch
        fake_torch = types.ModuleType("torch")
        fake_ultra = types.ModuleType("ultralytics")
        fake_ultra.YOLO = MagicMock()
        stub = {}
        if "torch" not in sys.modules:
            stub["torch"] = fake_torch
        if "ultralytics" not in sys.modules:
            stub["ultralytics"] = fake_ultra
        with patch.dict(sys.modules, stub):
            import soc_parking_ai as spa
        return spa

    def test_v210_extract_detections_without_track_id_and_conf_thresholds(self):
        from unittest.mock import MagicMock
        spa = self._import_spa()

        class _Arr:
            def __init__(self, data):
                self._data = data
            def tolist(self):
                return self._data
            def int(self):
                return self

        boxes = MagicMock()
        boxes.xyxy = _Arr([
            [100, 100, 260, 220],  # car conf 0.30 (keep)
            [300, 150, 340, 260],  # person conf 0.35 (drop < 0.40)
            [400, 150, 440, 260],  # person conf 0.55 (keep)
        ])
        boxes.cls = _Arr([2, 0, 0])
        boxes.conf = _Arr([0.30, 0.35, 0.55])
        boxes.id = None  # ByteTrack returned no IDs
        res = MagicMock()
        res.boxes = boxes

        fb = {}
        persons, p_tracks, cars, c_tracks = spa._extract_detections(res, fb, 1000.0)
        self.assertEqual(len(c_tracks), 1)
        self.assertLess(c_tracks[0][0], 0)  # assigned negative fallback ID
        self.assertEqual(len(p_tracks), 1)
        self.assertLess(p_tracks[0][0], 0)

        # Next frame shifted slightly keeps the SAME fallback negative ID
        boxes.xyxy = _Arr([
            [120, 105, 280, 225],
            [300, 150, 340, 260],
            [405, 150, 445, 260],
        ])
        _, p_tracks2, _, c_tracks2 = spa._extract_detections(res, fb, 1000.8)
        self.assertEqual(c_tracks2[0][0], c_tracks[0][0])
        self.assertEqual(p_tracks2[0][0], p_tracks[0][0])

    def test_v210_incoming_filter_hunt_active_accepts_first_move(self):
        from soc_vision_reid import IncomingVehicleFilter

        filt = IncomingVehicleFilter(enabled=True, cam_role="park", baseline_frames=1, hunt_active=True)
        # Frame 1 establishes baseline empty scene
        filt.filter_tracks([], 1, 1000.0)
        # Frame 2 sees newly arrived car
        kept1, _ = filt.filter_tracks([(7, [100, 100, 260, 200], 2)], 2, 1001.0)
        self.assertEqual(len(kept1), 0)  # not moved yet
        # Frame 3 car moves >= 0.14 * diag (~27px) -> accepted immediately with required_hits=1
        kept2, _ = filt.filter_tracks([(7, [135, 100, 295, 200], 2)], 3, 1002.0)
        self.assertEqual(len(kept2), 1)
        self.assertEqual(kept2[0][0], 7)

    def test_v210_capture_rules_entrance_trigger_only_and_confirmed_plate(self):
        from datetime import datetime
        from unittest.mock import MagicMock, patch
        import numpy as np
        spa = self._import_spa()
        from soc_vision_reid import VehicleHuntQueue

        class _Arr:
            def __init__(self, data):
                self._data = data
            def tolist(self):
                return self._data
            def int(self):
                return self

        def _fake_model_for_frames(car_boxes):
            m = MagicMock()
            seq = []
            for cb in car_boxes:
                boxes = MagicMock()
                boxes.xyxy = _Arr([cb])
                boxes.cls = _Arr([2])
                boxes.conf = _Arr([0.85])
                boxes.id = _Arr([101])
                r = MagicMock()
                r.boxes = boxes
                seq.append([r])
            m.track.side_effect = lambda *a, **kw: seq.pop(0) if len(seq) > 1 else seq[0]
            return m

        class _FakeCap:
            def __init__(self, total=6):
                self.i = 0
                self.total = total
            def isOpened(self):
                return True
            def get(self, _prop):
                return 1.0  # 1 fps -> skip_count = 0 so every read frame is evaluated
            def grab(self):
                if self.i >= self.total:
                    return False
                self.i += 1
                return True
            def read(self):
                if self.i >= self.total:
                    return False, None
                self.i += 1
                img = np.full((360, 640, 3), 25 + 25 * self.i, dtype=np.uint8)
                return True, img
            def release(self):
                pass

        with tempfile.TemporaryDirectory() as td:
            hq = VehicleHuntQueue()
            pushed = []
            cfg = {"nvr_ip": "127.0.0.1", "nvr_user": "admin", "nvr_pass": "x", "rtsp_port": 554, "incoming_only": True}
            cam_ent = {"id": "FD-OD-4-6", "ch": 25, "role": "plate", "zone": "ทางลาดขึ้นลานจอด (โซน 4)"}
            s_dt = datetime(2026, 12, 19, 6, 30, 0)
            e_dt = datetime(2026, 12, 19, 6, 30, 10)
            spa.AGENT_STATE["entrance_triggers"] = 0
            spa.AGENT_STATE["events_found"] = 0
            moving_rtl = [
                [420, 150, 580, 260],
                [350, 150, 510, 260],
                [280, 150, 440, 260],
                [210, 150, 370, 260],
            ]

            # Rule 1: FD-OD-5-8 in plate_person triggers hunt_queue, NEVER writes car jpg or pushes to web
            with patch.object(spa, "open_video_capture", return_value=_FakeCap(6)), \
                 patch.object(spa, "push_to_web", side_effect=lambda _c, ev: pushed.append(ev) or True), \
                 patch.object(spa, "send_heartbeat"), \
                 patch.object(spa, "read_plate", return_value=("", 0, "")), \
                 patch.object(spa, "MESH", None), \
                 patch.object(spa, "DEDUP_MEM", None), \
                 patch.object(spa, "ROLE_LEARNER", None):
                spa.process_camera(
                    cam_ent, cfg, _fake_model_for_frames(moving_rtl), None,
                    "playback", "2026-12-19", s_dt, e_dt, td, "06:30", "06:30",
                    count_done=False, mission="plate_person", hunt_queue=hq, save_images=True,
                )
            self.assertEqual(spa.AGENT_STATE["entrance_triggers"], 1)
            self.assertEqual(len(hq.get_summary()["items"]), 1)
            self.assertEqual(len(pushed), 0)
            self.assertEqual([f for f in os.listdir(td) if f.endswith("_car.jpg")], [])

            # Rule 2: Plate camera (NOT entrance) in plate_person pushes ONLY when plate is confirmed
            cam_plate = {"id": "FD-OD-2-1", "ch": 10, "role": "plate", "zone": "ทางเข้า โซน 2"}
            with patch.object(spa, "open_video_capture", return_value=_FakeCap(6)), \
                 patch.object(spa, "push_to_web", side_effect=lambda _c, ev: pushed.append(ev) or True), \
                 patch.object(spa, "send_heartbeat"), \
                 patch.object(spa, "read_plate", return_value=("", 0, "")), \
                 patch.object(spa, "MESH", None), \
                 patch.object(spa, "DEDUP_MEM", None), \
                 patch.object(spa, "ROLE_LEARNER", None):
                spa.process_camera(
                    cam_plate, cfg, _fake_model_for_frames(moving_rtl), None,
                    "playback", "2026-12-19", s_dt, e_dt, td, "06:30", "06:30",
                    count_done=False, mission="plate_person", save_images=True,
                )
            self.assertEqual(len(pushed), 0)  # unconfirmed plate must NOT be pushed

            with patch.object(spa, "open_video_capture", return_value=_FakeCap(6)), \
                 patch.object(spa, "push_to_web", side_effect=lambda _c, ev: pushed.append(ev) or True), \
                 patch.object(spa, "send_heartbeat"), \
                 patch.object(spa, "read_plate", return_value=("กข 1234", 92, "Toyota")), \
                 patch.object(spa, "MESH", None), \
                 patch.object(spa, "DEDUP_MEM", None), \
                 patch.object(spa, "ROLE_LEARNER", None):
                spa.process_camera(
                    cam_plate, cfg, _fake_model_for_frames(moving_rtl), None,
                    "playback", "2026-12-19", s_dt, e_dt, td, "06:30", "06:30",
                    count_done=False, mission="plate_person", save_images=True,
                )
            self.assertEqual(len(pushed), 1)
            self.assertEqual(pushed[0]["plate"], "กข 1234")

    def test_v211_automobile_only_excludes_motorcycle_and_golf_cart(self):
        from unittest.mock import MagicMock
        from soc_vision_reid import is_likely_golf_cart

        # Motorcycle class always excluded
        self.assertTrue(is_likely_golf_cart([200, 150, 380, 260], 640, 360, cls_id=3))
        # Small foreground boxy golf cart excluded when no plate
        self.assertTrue(is_likely_golf_cart([260, 180, 340, 260], 640, 360, cls_id=2, plate=""))
        # Normal foreground automobile kept
        self.assertFalse(is_likely_golf_cart([200, 150, 380, 260], 640, 360, cls_id=2, plate=""))
        # Any vehicle with confirmed Thai plate kept
        self.assertFalse(is_likely_golf_cart([260, 180, 340, 260], 640, 360, cls_id=2, plate="กข 1234"))

        # _extract_detections must drop cls == 3 while keeping cls in (0, 2, 5, 7)
        spa = self._import_spa()

        class _Arr:
            def __init__(self, data):
                self._data = data
            def tolist(self):
                return self._data
            def int(self):
                return self

        boxes = MagicMock()
        boxes.xyxy = _Arr([
            [100, 100, 260, 220],  # car (cls 2) keep
            [260, 120, 320, 220],  # motorcycle (cls 3) drop
            [350, 100, 520, 230],  # truck (cls 7) keep
            [540, 140, 580, 240],  # person (cls 0) keep
        ])
        boxes.cls = _Arr([2, 3, 7, 0])
        boxes.conf = _Arr([0.6, 0.9, 0.6, 0.6])
        boxes.id = _Arr([1, 2, 3, 4])
        res = MagicMock()
        res.boxes = boxes
        _, p_tracks, _, c_tracks = spa._extract_detections(res, {}, 1000.0)
        self.assertEqual([t[0] for t in p_tracks], [4])
        self.assertEqual([t[0] for t in c_tracks], [1, 3])

    def test_v212_motion_skip_branch_uses_max_speed(self):
        from datetime import datetime
        from unittest.mock import MagicMock, patch
        import numpy as np
        spa = self._import_spa()

        class _StaticCap:
            def __init__(self, total=5):
                self.i = 0
                self.total = total
            def isOpened(self):
                return True
            def get(self, _prop):
                return 1.0
            def grab(self):
                return self.i < self.total
            def read(self):
                if self.i >= self.total:
                    return False, None
                self.i += 1
                return True, np.zeros((360, 640, 3), dtype=np.uint8)
            def release(self):
                pass

        m = MagicMock()
        r = MagicMock()
        r.boxes = None
        m.track.return_value = [r]
        cfg = {"nvr_ip": "127.0.0.1", "nvr_user": "admin", "nvr_pass": "x", "rtsp_port": 554, "incoming_only": True}
        cam = {"id": "FD-OD-5-8", "ch": 33, "role": "plate", "zone": "ลานจอด โซน 5"}
        s_dt = datetime(2026, 12, 19, 6, 30, 0)
        e_dt = datetime(2026, 12, 19, 6, 30, 10)
        spa.AGENT_STATE["motion_skipped"] = 0
        with tempfile.TemporaryDirectory() as td, \
             patch.object(spa, "open_video_capture", return_value=_StaticCap(5)), \
             patch.object(spa, "send_heartbeat"), \
             patch.object(spa, "MESH", None), \
             patch.object(spa, "DEDUP_MEM", None), \
             patch.object(spa, "ROLE_LEARNER", None):
            spa.process_camera(
                cam, cfg, m, None, "playback", "2026-12-19", s_dt, e_dt, td,
                "06:30", "06:30", count_done=False, mission="plate_person", save_images=False,
            )
        self.assertGreaterEqual(spa.AGENT_STATE["motion_skipped"], 1)

    def test_v214_entrance_pair_confirmer_and_target_plate_unplated_entrance(self):
        from soc_vision_reid import EntrancePairConfirmer, VehicleHuntQueue

        pc = EntrancePairConfirmer(("FD-OD-5-8", "FD-OD-5-7"), max_gap_sec=45.0)
        # Single sighting on FD-OD-5-8 must wait for partner FD-OD-5-7
        self.assertIsNone(pc.record("FD-OD-5-8", 1000.0, v_type="เก๋ง", v_color="ขาว"))
        # Sighting > 45s later (90s) must NOT confirm
        self.assertIsNone(pc.record("FD-OD-5-7", 1090.0, v_type="เก๋ง", v_color="ขาว"))
        # Partner sighting 12s after a fresh FD-OD-5-8 sighting confirms entry
        self.assertIsNone(pc.record("FD-OD-5-8", 1200.0, v_type="SUV", v_color="ดำ"))
        conf = pc.record("FD-OD-5-7", 1212.0, v_type="SUV", v_color="ดำ")
        self.assertIsNotNone(conf)
        self.assertTrue(conf["confirmed"])
        self.assertEqual(conf["cams"], ["FD-OD-5-8", "FD-OD-5-7"])
        self.assertAlmostEqual(conf["entryTs"], 1200.0)

        # Target-plate filter must KEEP unplated entrance sightings so Stage 2 reads the plate
        hq = VehicleHuntQueue()
        hq.add_sighting("", "FD-OD-4-6", 1200.0)
        s2 = [{"id": "FD-OD-2-7", "ch": 16, "role": "park", "zone": "Z2"}]
        plan = hq.build_hunt_plan(s2, 1190.0, 1400.0, target_plate="8794")
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["entryCam"], "FD-OD-4-6")

    def test_v215_per_cam_preview_does_not_starve_chase_camera(self):
        from unittest.mock import patch
        import numpy as np
        spa = self._import_spa()

        sent = []
        img = np.zeros((180, 320, 3), dtype=np.uint8)
        cfg = {"preview_interval_sec": 5.0}
        with patch.object(spa, "send_heartbeat", side_effect=lambda *a, **kw: sent.append(kw.get("cam_id")) or True), \
             patch.object(spa, "annotate_preview", return_value="dGVzdA=="):
            spa.last_preview_ts[0] = 0.0
            spa.last_preview_by_cam.clear()
            ok1 = spa.maybe_push_preview(cfg, img, "FD-OD-5-8 (D33)", "playback", "2026-12-19", "06:30", "06:35", 1000.0, [], [], cam_id="FD-OD-5-8", force=False)
            ok2 = spa.maybe_push_preview(cfg, img, "FD-OD-1-1 (D1)", "playback", "2026-12-19", "06:30", "06:35", 1000.0, [(1, [10, 10, 80, 80])], [], cam_id="FD-OD-1-1", force=True)
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(sent, ["FD-OD-5-8", "FD-OD-1-1"])

    def test_v216_spawn_at_door_rejects_moving_car_and_aisle_guard(self):
        car_box = (100, 140, 220, 220)  # 120px wide on 640x360 Sub-Stream -> eff_pad_now=16, eff_pad_origin=9
        # Car still moving (stopped_sec < 1.0) -> rejected
        ok_mv, code_mv = check_spawn_at_door(
            car_box, 10.0, 0.4, (200, 135, 232, 215), (200, 135, 232, 215), 14.0, car_stopped_since=13.6
        )
        self.assertFalse(ok_mv)
        self.assertEqual(code_mv, "car_not_parked")

        # Person already walking in aisle before car stopped -> rejected
        ok_bef, code_bef = check_spawn_at_door(
            car_box, 10.0, 3.0, (200, 135, 232, 215), (200, 135, 232, 215), 11.0, car_stopped_since=12.0
        )
        self.assertFalse(ok_bef)
        self.assertEqual(code_bef, "passerby_before_stop")

        # Security guard walking ~45px away in aisle -> rejected with proportional pad
        ok_guard, code_guard = check_spawn_at_door(
            car_box, 10.0, 3.0, (265, 135, 295, 215), (265, 135, 295, 215), 14.0, car_stopped_since=12.0
        )
        self.assertFalse(ok_guard)
        self.assertEqual(code_guard, "not_near_car")

        # Real driver spawning right at parked car's door after stop -> accepted
        ok_drv, code_drv = check_spawn_at_door(
            car_box, 10.0, 3.0, (215, 135, 245, 215), (205, 135, 235, 215), 14.0, car_stopped_since=12.0
        )
        self.assertTrue(ok_drv)
        self.assertEqual(code_drv, "spawn_at_door_parked")

    def test_v216_park_cam_without_plate_does_not_save_shot1(self):
        from datetime import datetime
        from unittest.mock import MagicMock, patch
        import numpy as np
        spa = self._import_spa()

        class _Arr:
            def __init__(self, data):
                self._data = data
            def tolist(self):
                return self._data
            def int(self):
                return self

        class _FakeBoxes:
            def __init__(self, xyxy, ids, clss):
                self.xyxy = _Arr(xyxy)
                self.id = _Arr(ids) if ids is not None else None
                self.cls = _Arr(clss)
                self.conf = _Arr([0.9] * len(xyxy))

        class _FakeRes:
            def __init__(self, boxes):
                self.boxes = boxes

        class _MovingCarCap:
            def __init__(self):
                self.idx = 0
            def isOpened(self):
                return True
            def read(self):
                self.idx += 1
                if self.idx > 6:
                    return False, None
                img = np.zeros((360, 640, 3), dtype=np.uint8)
                x = 120 + self.idx * 25
                img[140:220, x:x + 80] = 220
                return True, img
            def grab(self):
                return True
            def get(self, _):
                return 10.0
            def release(self):
                pass

        m = MagicMock()
        seq = {"i": 0}
        def _fake_track(*args, **kwargs):
            seq["i"] += 1
            if seq["i"] == 1:
                return [_FakeRes(_FakeBoxes([], [], []))]
            x1 = 100 + min(seq["i"], 4) * 45
            return [_FakeRes(_FakeBoxes([[x1, 140, x1 + 120, 220]], [11], [2]))]
        m.track.side_effect = _fake_track
        m.predict.side_effect = _fake_track

        mesh_calls = []
        fake_mesh = MagicMock()
        fake_mesh.report_vehicle.side_effect = lambda *a, **kw: mesh_calls.append(kw) or {
            "plate": "", "conf": 0, "entry_cam": "FD-OD-2-8", "car_path": kw.get("car_path", ""),
            "car_b64": kw.get("car_b64", ""), "v_type": "เก๋ง", "v_color": "ขาว",
            "vehicle_key": "vk1", "route": ["FD-OD-2-8"], "match_score": 0, "match_reason": "", "visit_count": 1,
        }
        cam = {"id": "FD-OD-2-8", "ch": 17, "role": "park", "zone": "ลานจอด โซน 2", "label": "ลานจอด"}
        cfg = {"nvr_ip": "127.0.0.1", "nvr_user": "a", "nvr_pass": "b", "rtsp_port": 554, "stream_code": 2, "only_incoming": True}
        s_dt = datetime(2026, 12, 19, 6, 30, 0)
        e_dt = datetime(2026, 12, 19, 6, 30, 15)
        with tempfile.TemporaryDirectory() as td, \
             patch.object(spa, "open_video_capture", return_value=_MovingCarCap()), \
             patch.object(spa, "send_heartbeat"), \
             patch.object(spa, "push_to_web"), \
             patch.object(spa, "MESH", fake_mesh), \
             patch.object(spa, "DEDUP_MEM", None), \
             patch.object(spa, "ROLE_LEARNER", None):
            spa.process_camera(
                cam, cfg, m, None, "playback", "2026-12-19", s_dt, e_dt, td,
                "06:30", "06:30", count_done=False, mission="plate_person", save_images=True,
            )
            saved_car_jpgs = [f for f in os.listdir(td) if f.endswith("_car.jpg")]
        self.assertEqual(saved_car_jpgs, [])
        self.assertTrue(all(not c.get("car_b64") and not c.get("car_path") for c in mesh_calls))

    def test_v217_hospital_route_order_and_directional_entry(self):
        from soc_vision_reid import EntrancePairConfirmer, VehicleHuntQueue, cameras_connected

        # Graph adjacency matches real hospital route
        self.assertEqual(cameras_connected("FD-OD-4-6", "FD-OD-3-2"), 0.80)
        self.assertEqual(cameras_connected("FD-OD-3-2", "FD-OD-1-1"), 0.80)
        self.assertEqual(cameras_connected("FD-OD-5-3", "FD-OD-6-2"), 0.65)

        # Stage 2 chase follows exact physical driving route
        hq = VehicleHuntQueue()
        hq.add_sighting("", "FD-OD-4-6", 1000.0)
        shuffled = [
            {"id": "FD-OD-6-2", "ch": 35, "role": "hybrid", "zone": "Z6"},
            {"id": "FD-OD-1-8", "ch": 8, "role": "park", "zone": "Z1"},
            {"id": "FD-OD-2-3", "ch": 12, "role": "park", "zone": "Z2"},
            {"id": "FD-OD-5-3", "ch": 28, "role": "park", "zone": "Z5"},
            {"id": "FD-OD-4-2", "ch": 21, "role": "hybrid", "zone": "Z4"},
            {"id": "FD-OD-1-1", "ch": 1, "role": "plate", "zone": "Z1"},
            {"id": "FD-OD-5-6", "ch": 31, "role": "hybrid", "zone": "Z5"},
            {"id": "FD-OD-2-7", "ch": 16, "role": "park", "zone": "Z2"},
            {"id": "FD-OD-4-6", "ch": 25, "role": "park", "zone": "Z4"},
            {"id": "FD-OD-5-1", "ch": 26, "role": "hybrid", "zone": "Z5"},
            {"id": "FD-OD-3-2", "ch": 19, "role": "park", "zone": "Z3"},
            {"id": "FD-OD-2-1", "ch": 10, "role": "plate", "zone": "Z2"},
        ]
        plan = hq.build_hunt_plan(shuffled, 990.0, 1300.0)
        ordered = [c["id"] for c in plan[0]["parkCams"]]
        self.assertEqual(ordered, [
            "FD-OD-4-6", "FD-OD-4-2", "FD-OD-3-2", "FD-OD-1-1",
            "FD-OD-2-7", "FD-OD-2-3", "FD-OD-2-1", "FD-OD-1-8",
            "FD-OD-5-1", "FD-OD-5-6", "FD-OD-5-3", "FD-OD-6-2",
        ])

        # Directional entry: reverse order (FD-OD-5-7 exit pass before FD-OD-5-8) must NOT confirm
        pc = EntrancePairConfirmer(("FD-OD-5-8", "FD-OD-5-7"), max_gap_sec=45.0)
        self.assertIsNone(pc.record("FD-OD-5-7", 1000.0))
        self.assertIsNone(pc.record("FD-OD-5-8", 1015.0))
        # Forward order (FD-OD-5-8 then FD-OD-5-7 within 45s) confirms entry
        self.assertIsNotNone(pc.record("FD-OD-5-7", 1028.0))

    def test_v218_exit_vs_boarding_edge_walkin_and_strict_reid(self):
        car_box = (180, 140, 320, 220)  # 140x80 on 640x360
        # 1) Only 1 frame seen -> wait for motion proof
        ok1, c1 = check_spawn_at_door(
            car_box, 10.0, 3.0, (315, 130, 345, 215), (305, 130, 335, 215), 14.0,
            car_stopped_since=12.0, frame_wh=(640, 360), person_seen=1,
        )
        self.assertFalse(ok1)
        self.assertEqual(c1, "wait_motion_proof")

        # 2) Boarding person walking TOWARD the car -> rejected
        ok2, c2 = check_spawn_at_door(
            car_box, 10.0, 3.0, (300, 130, 330, 215), (318, 130, 348, 215), 14.0,
            car_stopped_since=12.0, frame_wh=(640, 360), person_seen=3,
        )
        self.assertFalse(ok2)
        self.assertEqual(c2, "boarding_car_rejected")

        # 3) Person entering from left frame edge while car is away from edge -> rejected
        edge_car = (15, 140, 155, 220)
        ok3, c3 = check_spawn_at_door(
            edge_car, 10.0, 3.0, (12, 130, 42, 215), (2, 130, 32, 215), 14.0,
            car_stopped_since=12.0, frame_wh=(640, 360), person_seen=3,
        )
        self.assertFalse(ok3)
        self.assertEqual(c3, "edge_walkin_rejected")

        # 4) Tiny distant person behind car -> rejected
        ok4, c4 = check_spawn_at_door(
            car_box, 10.0, 3.0, (240, 125, 250, 145), (240, 125, 250, 145), 14.0,
            car_stopped_since=12.0, frame_wh=(640, 360), person_seen=3,
        )
        self.assertFalse(ok4)
        self.assertIn(c4, ("scale_mismatch", "behind_car_rejected"))

        # 5) Real driver exiting parked car and stepping away -> accepted
        ok5, c5 = check_spawn_at_door(
            car_box, 10.0, 3.0, (320, 130, 350, 215), (305, 130, 335, 215), 14.0,
            car_stopped_since=12.0, frame_wh=(640, 360), person_seen=3,
        )
        self.assertTrue(ok5)
        self.assertEqual(c5, "spawn_at_door_parked")

        # 6) Re-ID color/type veto & pass-through exit state
        car_crop = np.zeros((80, 120, 3), dtype=np.uint8)
        car_crop[:, :, :] = (200, 200, 200)
        with tempfile.TemporaryDirectory() as td:
            mesh = CooperativeMesh(os.path.join(td, "mem.db"), use_deep=False)
            try:
                j1 = mesh.report_vehicle("FD-OD-1-1", "Z1", "plate", 1000.0, "กข 1111", 92, "เก๋ง", "ขาว", car_crop)
                j_other = mesh.report_vehicle("FD-OD-2-7", "Z2", "park", 1015.0, "", 0, "กระบะ", "ดำ", car_crop)
                self.assertNotEqual(j1["vehicle_key"], j_other["vehicle_key"])
                j_exit = mesh.report_vehicle("FD-OD-6-2", "Z6", "hybrid", 1060.0, "กข 1111", 92, "เก๋ง", "ขาว", car_crop)
                self.assertEqual(j_exit["state"], "exited_no_park")
            finally:
                mesh.memory_db.close()

    def test_v219_fast_clip_motion_filter_and_rapidocr(self):
        from datetime import datetime
        from unittest.mock import MagicMock, patch
        import io
        import urllib.error
        import nvr_cameras as nc

        # 1) has_nvr_motion & filter_cams_with_motion
        s_dt = datetime(2026, 12, 19, 6, 30, 0)
        e_dt = datetime(2026, 12, 19, 6, 32, 0)
        cams = [
            {"id": "FD-OD-4-6", "ch": 25},
            {"id": "FD-OD-2-7", "ch": 16},
            {"id": "FD-OD-6-2", "ch": 35},
        ]
        with patch.object(nc, "has_nvr_motion", side_effect=[True, False, None]):
            kept = nc.filter_cams_with_motion("127.0.0.1", "admin", "pw", cams, s_dt, e_dt)
            self.assertEqual([c["id"] for c in kept], ["FD-OD-4-6", "FD-OD-6-2"])
        # All False -> safe fallback keeps all cameras
        with patch.object(nc, "has_nvr_motion", return_value=False):
            kept_all = nc.filter_cams_with_motion("127.0.0.1", "admin", "pw", cams, s_dt, e_dt)
            self.assertEqual([c["id"] for c in kept_all], ["FD-OD-4-6", "FD-OD-2-7", "FD-OD-6-2"])

        # 2) download_nvr_clip HTTP 200 & HTTP 404 circuit breaker
        nc._ISAPI_DOWNLOAD_DISABLED["flag"] = False
        try:
            class _FakeResp:
                def __init__(self, data):
                    self._bio = io.BytesIO(data)
                def read(self, n=-1):
                    return self._bio.read(n)
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            fake_opener = MagicMock()
            fake_opener.open.return_value = _FakeResp(b"X" * 8192)
            with tempfile.TemporaryDirectory() as td, \
                 patch("urllib.request.build_opener", return_value=fake_opener):
                out_mp4 = os.path.join(td, "clip.mp4")
                res = nc.download_nvr_clip("127.0.0.1", "admin", "pw", 25, 2, s_dt, e_dt, out_mp4)
                self.assertEqual(res, out_mp4)
                self.assertTrue(os.path.isfile(out_mp4))

            fake_opener_404 = MagicMock()
            fake_opener_404.open.side_effect = urllib.error.HTTPError("http://x", 404, "Not Found", {}, None)
            with tempfile.TemporaryDirectory() as td, \
                 patch("urllib.request.build_opener", return_value=fake_opener_404):
                res404 = nc.download_nvr_clip("127.0.0.1", "admin", "pw", 25, 2, s_dt, e_dt, os.path.join(td, "c2.mp4"))
                self.assertEqual(res404, "")
                self.assertTrue(nc._ISAPI_DOWNLOAD_DISABLED["flag"])
        finally:
            nc._ISAPI_DOWNLOAD_DISABLED["flag"] = False

        # 3) MultiBackendOCR prefers RapidOCR-ONNX when installed
        spa = self._import_spa()
        fake_rapid_mod = MagicMock()
        fake_rapid_instance = MagicMock()
        fake_rapid_instance.return_value = ([[[[0, 0], [10, 0], [10, 10], [0, 10]], "กข 1234", 0.96]], 0.01)
        fake_rapid_mod.RapidOCR.return_value = fake_rapid_instance
        with patch.dict(sys.modules, {"rapidocr_onnxruntime": fake_rapid_mod}), \
             patch("importlib.util.find_spec", side_effect=lambda name: object() if name == "rapidocr_onnxruntime" else None):
            ocr = spa.MultiBackendOCR(use_gpu=False)
            self.assertEqual(ocr.backend, "RapidOCR-ONNX")
            parsed = ocr.readtext(np.zeros((20, 40, 3), dtype=np.uint8))
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0][1], "กข 1234")
            self.assertAlmostEqual(parsed[0][2], 0.96, places=2)

    def test_v220_forward_only_vehicle_first_and_inside_entry(self):
        import inspect
        import nvr_cameras as nc
        import soc_vision_reid as svr
        spa = self._import_spa()

        # 1) Inside-hospital entry & outside-road exclusion constants
        self.assertEqual(nc.PINNED_ENTRANCE_CAMS, {"FD-OD-4-6", "FD-OD-1-1"})
        self.assertEqual(svr.MAIN_ENTRANCE_CAMS, {"FD-OD-4-6", "FD-OD-1-1"})
        self.assertEqual(nc.OUTSIDE_ROAD_CAMS, {"FD-OD-5-8", "FD-OD-6-2"})
        self.assertEqual(svr.OUTSIDE_ROAD_CAMS, {"FD-OD-5-8", "FD-OD-6-2"})

        # 2) Vehicle-First -> Parked Door Watch Box class selection
        self.assertEqual(spa._select_detect_classes("person_only", "park", {}, 100.0), [0])
        self.assertEqual(spa._select_detect_classes("plate_only", "park", {}, 100.0), [2, 5, 7])
        # Moving car (stopped 0.5s) -> vehicles only (no person detection)
        moving = {1: {"saved_car": True, "saved_person": False, "stopped_since": 99.5}}
        self.assertEqual(spa._select_detect_classes("plate_person", "park", moving, 100.0), [2, 5, 7])
        # Parked car (stopped 5.0s, no person saved) -> enable person detection on park/hybrid only
        parked = {1: {"saved_car": True, "saved_person": False, "stopped_since": 95.0}}
        self.assertEqual(spa._select_detect_classes("plate_person", "park", parked, 100.0), [0, 2, 5, 7])
        self.assertEqual(spa._select_detect_classes("plate_person", "hybrid", parked, 100.0), [0, 2, 5, 7])
        self.assertEqual(spa._select_detect_classes("plate_person", "plate", parked, 100.0), [2, 5, 7])
        # Already captured person or parked > 45s -> back to vehicles only
        done_car = {1: {"saved_car": True, "saved_person": True, "stopped_since": 95.0}}
        expired = {1: {"saved_car": True, "saved_person": False, "stopped_since": 40.0}}
        self.assertEqual(spa._select_detect_classes("plate_person", "park", done_car, 100.0), [2, 5, 7])
        self.assertEqual(spa._select_detect_classes("plate_person", "park", expired, 100.0), [2, 5, 7])

        # 3) Forward-only playback: no auto-rewind or multi_car_rewind in process_camera
        src = inspect.getsource(spa.process_camera)
        self.assertNotIn("multi_car_rewind", src)
        self.assertNotIn('obs["rewindToTs"]', src)

    def test_v230_roi_zones_event_driven_and_feedback_api(self):
        import json
        import urllib.request
        import nvr_cameras as nc
        import soc_vision_reid as svr
        from soc_intelligence import IntelligenceDB
        from server import create_server

        # 1) Polygon ROI + learned false-positive zone filtering
        self.assertTrue(svr.point_in_polygon(0.5, 0.5, [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]))
        self.assertFalse(svr.point_in_polygon(0.95, 0.5, [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]))
        with tempfile.TemporaryDirectory() as td:
            saved = svr.save_camera_zones(td, {
                "FD-OD-4-6": {
                    "include": [[[0.0, 0.3], [1.0, 0.3], [1.0, 1.0], [0.0, 1.0]]],
                    "exclude": [[[0.7, 0.3], [1.0, 0.3], [1.0, 1.0], [0.7, 1.0]]],
                }
            })
            loaded = svr.load_camera_zones(td)
            self.assertEqual(loaded, saved)
            tracks = [
                (1, [100, 200, 200, 300], 2),   # bottom-center (0.23, 0.83) -> inside include, outside exclude
                (2, [500, 200, 600, 300], 2),   # bottom-center (0.86, 0.83) -> inside exclude (drop)
                (3, [100, 10, 200, 80], 2),     # bottom-center (0.23, 0.22) -> outside include (drop)
            ]
            kept, dropped = svr.filter_boxes_by_zones(tracks, 640, 360, loaded["FD-OD-4-6"], [], kind="car")
            self.assertEqual([t[0] for t in kept], [1])
            self.assertEqual(dropped, 2)

            # Learned false-positive spot drops nearby person track
            fp_list = [{"camId": "FD-OD-4-6", "cx": 0.23, "cy": 0.83, "radius": 0.08, "kind": "person", "hits": 1}]
            p_kept, p_drop = svr.filter_boxes_by_zones([(9, [100, 200, 200, 300])], 640, 360, None, fp_list, kind="person")
            self.assertEqual(p_kept, [])
            self.assertEqual(p_drop, 1)

            # 2) NvrAlertStreamListener telemetry stats
            al = nc.NvrAlertStreamListener("127.0.0.1", "admin", "pw", lambda *_a: None)
            st = al.get_stats()
            self.assertFalse(st["connected"])
            self.assertEqual(st["eventsReceived"], 0)

            # 3) IntelligenceDB false-positive merge-nearby
            idb = IntelligenceDB(td)
            try:
                r1 = idb.record_false_positive("FD-OD-2-5", 0.40, 0.50, kind="person", reason="guard")
                r2 = idb.record_false_positive("FD-OD-2-5", 0.42, 0.51, kind="person", reason="guard")
                self.assertEqual(r1["id"], r2["id"])
                self.assertEqual(r2["hits"], 2)
                self.assertEqual(idb.get_summary()["falsePositivesCount"], 1)
                self.assertEqual(idb.clear_false_positives("FD-OD-2-5"), 1)
            finally:
                idb.close()

            # 4) HTTP API: GET/POST /api/camera-zones & POST /api/events/feedback
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=base_dir, data_dir=td)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                port = httpd.server_address[1]
                tok = ctx.tokens.issue()
                hdrs = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
                # Seed one event
                ctx.store.ingest_event({
                    "id": "ev_fb_1", "date": "2026-12-19", "capturedAt": 1000,
                    "plate": "กข 1111", "entryCam": "FD-OD-4-6", "parkCam": "FD-OD-2-5",
                })
                # POST /api/camera-zones
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/camera-zones",
                    data=json.dumps({"camId": "FD-OD-2-5", "include": [], "exclude": [[[0.0, 0.0], [0.2, 0.0], [0.2, 0.2]]]}).encode(),
                    headers=hdrs, method="POST",
                )
                with urllib.request.urlopen(req) as resp:
                    self.assertTrue(json.loads(resp.read())["ok"])
                # GET /api/camera-zones
                req_g = urllib.request.Request(f"http://127.0.0.1:{port}/api/camera-zones", headers=hdrs)
                with urllib.request.urlopen(req_g) as resp:
                    self.assertIn("FD-OD-2-5", json.loads(resp.read())["zones"])
                # POST /api/events/feedback correct_plate
                req_cp = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/events/feedback",
                    data=json.dumps({"id": "ev_fb_1", "date": "2026-12-19", "action": "correct_plate", "plate": "ขค 9999"}).encode(),
                    headers=hdrs, method="POST",
                )
                with urllib.request.urlopen(req_cp) as resp:
                    jcp = json.loads(resp.read())
                    self.assertTrue(jcp["ok"])
                    self.assertEqual(jcp["event"]["plate"], "ขค 9999")
                # POST /api/events/feedback false_positive
                req_fp = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/events/feedback",
                    data=json.dumps({"id": "ev_fb_1", "date": "2026-12-19", "action": "false_positive", "camId": "FD-OD-2-5", "kind": "person"}).encode(),
                    headers=hdrs, method="POST",
                )
                with urllib.request.urlopen(req_fp) as resp:
                    jfp = json.loads(resp.read())
                    self.assertTrue(jfp["ok"])
                    self.assertTrue(jfp["deleted"])
                    self.assertEqual(jfp["falsePositive"]["camId"], "FD-OD-2-5")
                # Ensure web UI references CAMERAS (never undefined lowercase cameras)
                js_path = os.path.join(base_dir, "web", "soc-cctv-ai.js")
                with open(js_path, "r", encoding="utf-8") as jfh:
                    js_src = jfh.read()
                self.assertNotIn("Array.isArray(cameras)", js_src)
                self.assertIn("Array.isArray(CAMERAS)", js_src)
            finally:
                httpd.shutdown()
                httpd.server_close()
                ctx.shutdown()

    def test_v232_plate_main_stream_and_door_exit_sensitivity(self):
        import inspect
        import soc_vision_reid as svr
        spa = self._import_spa()

        # 1) Playback uses Main-Stream (1) for plate cameras
        src = inspect.getsource(spa.process_camera)
        self.assertIn('cam["role"] == "plate"', src)
        self.assertIn('if not _norm_plate(st.get("plate") or plate):', src)

        # 2) Vehicle-First enables person detection at 0.8s stopped (still vehicle-only at 0.3s)
        just_stopped = {1: {"saved_car": True, "saved_person": False, "stopped_since": 99.7}}
        parked_1s = {1: {"saved_car": True, "saved_person": False, "stopped_since": 99.0}}
        self.assertEqual(spa._select_detect_classes("plate_person", "park", just_stopped, 100.0), [2, 5, 7])
        self.assertEqual(spa._select_detect_classes("plate_person", "park", parked_1s, 100.0), [0, 2, 5, 7])

        # 3) check_spawn_at_door accepts driver stepping out at 1.2s within 18% door padding, rejects far aisle guard
        car_box = (180, 140, 320, 220)  # w=140 -> pad_origin=25, pad_now=39
        ok_drv, code_drv = svr.check_spawn_at_door(
            car_box, 10.0, 1.2, (345, 130, 385, 220), (338, 130, 378, 220), 11.2,
            car_stopped_since=10.0, frame_wh=(640, 360), person_seen=2,
        )
        self.assertTrue(ok_drv, f"expected driver accepted, got {code_drv}")
        ok_grd, code_grd = svr.check_spawn_at_door(
            car_box, 10.0, 3.0, (460, 130, 500, 220), (455, 130, 495, 220), 13.0,
            car_stopped_since=10.0, frame_wh=(640, 360), person_seen=2,
        )
        self.assertFalse(ok_grd)
        self.assertEqual(code_grd, "not_near_car")

    def test_v233_roi_persons_format_and_error_extraction(self):
        import inspect
        import sys
        import tempfile
        import numpy as np
        import server
        import soc_vision_reid as svr
        spa = self._import_spa()

        # 1) After ROI filtering, `persons` must hold raw boxes (not (tid, box) tuples) for draw_live_overlay
        src = inspect.getsource(spa.process_camera)
        self.assertIn("persons = [box for _, box in person_tracks]", src)
        self.assertNotIn("persons = [(tid, box) for tid, box in person_tracks]", src)
        raw_tracks = [(7, (100, 120, 160, 260))]
        filtered, _ = svr.filter_boxes_by_zones(raw_tracks, 640, 360, None, [], kind="person")
        persons = [box for _, box in filtered]
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        rendered = spa.annotate_preview(frame, "FD-OD-4-6", "live", 100.0, [], persons)
        self.assertTrue(rendered.startswith("data:image/jpeg;base64,"))

        # 2) _run_subprocess must keep real exception line instead of trailing warning line
        with tempfile.TemporaryDirectory() as td:
            runner = server.JobController(td, td, None, None, 0, "k")
            code = "print('ValueError: boom'); print('  super().__init__(loader)'); raise SystemExit(1)"
            rc, msg = runner._run_subprocess([sys.executable, "-c", code])
            self.assertEqual(rc, 1)
            self.assertEqual(msg, "ValueError: boom")

        # 3) Live loop must reuse ThreadPoolExecutor across batches
        main_src = inspect.getsource(spa.main)
        self.assertIn("with ThreadPoolExecutor(max_workers=patrol_workers) as ex:", main_src)

    def test_v234_live_patrol_fallback_and_study_preview(self):
        import inspect
        import os
        spa = self._import_spa()

        # 1) RTSP timeout & one-shot HW decode probe (no global lock after probe)
        self.assertIn("probed", spa._HW_DECODE_STATE)
        open_src = inspect.getsource(spa.open_video_capture)
        self.assertIn("stimeout;5000000", open_src)
        self.assertIn('_HW_DECODE_STATE["probed"] = True', open_src)

        # 2) main() skips EasyOCR / PlateLocator in study mode & live has periodic patrol fallback
        main_src = inspect.getsource(spa.main)
        self.assertIn('MultiBackendOCR(use_gpu=use_gpu) if args.mode != "study" else None', main_src)
        self.assertIn("elif (now_t - last_patrol_t) >= 12.0:", main_src)

        # 3) run_study_loop uses open_video_capture, pushes live preview, and reuses ThreadPoolExecutor
        study_src = inspect.getsource(spa.run_study_loop)
        self.assertIn("open_video_capture(url, hw_decode=False)", study_src)
        self.assertIn("maybe_push_preview(", study_src)
        self.assertIn("with ThreadPoolExecutor(max_workers=batch_size) as ex:", study_src)


if __name__ == "__main__":
    unittest.main()
