"""SOC Vision AI — Local Edition safe updater (pure Python stdlib).
Supports:
  1) LAN .zip upload via Web UI (whitelist-only extraction, Zip-Slip & symlink guard,
     never touches config.json or data/)
  2) GitHub / HTTP manifest.json check + mandatory SHA-256 verification
  3) Clean delayed self-relaunch after releasing port 8088
"""
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from urllib import request as urlreq
from urllib.parse import urlparse

from config_manager import APP_VERSION

MAX_ZIP_BYTES = 25 * 1024 * 1024
MAX_MEMBER_BYTES = 10 * 1024 * 1024
MAX_MANIFEST_BYTES = 256 * 1024

UPDATABLE_FILES = frozenset({
    "START_SOC_AI.bat",
    "START_ONLINE_1CLICK.bat",
    "install_ai_libs.bat",
    "config.example.json",
    "config_manager.py",
    "local_store.py",
    "xlsx_export.py",
    "nvr_cameras.py",
    "soc_intelligence.py",
    "soc_vision_reid.py",
    "soc_parking_ai.py",
    "server.py",
    "soc_local_launcher.py",
    "tunnel_manager.py",
    "updater.py",
    "README.md",
    "CLOUDFLARE_TUNNEL_GUIDE.md",
    "web/index.html",
    "web/soc-cctv-ai.js",
})

CORE_MARKER_FILES = frozenset({"server.py", "web/soc-cctv-ai.js"})

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VER_NUM_RE = re.compile(r"\d+")


def validate_http_url(url):
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("ยังไม่ได้ระบุลิงก์ URL")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError("ลิงก์ต้องขึ้นต้นด้วย https:// หรือ http:// และมีชื่อโฮสต์ที่ถูกต้อง")
    return cleaned


def _version_key(ver_str):
    nums = _VER_NUM_RE.findall(str(ver_str or ""))
    return tuple(int(n) for n in nums) if nums else ()


def is_newer_version(remote_ver, current_ver):
    rv = str(remote_ver or "").strip()
    cv = str(current_ver or "").strip()
    if not rv:
        return False
    rk = _version_key(rv)
    ck = _version_key(cv)
    if rk and ck and rk != ck:
        return rk > ck
    return rv != cv


_FORBIDDEN_DIRS = frozenset({"data", "dist", "models", "__pycache__", "tests", ".git"})
_FORBIDDEN_FILES = frozenset({"config.json", ".session_secret"})
_SAFE_ROOT_EXTS = (".py", ".bat", ".md")
_SAFE_WEB_EXTS = (".html", ".js", ".css", ".png", ".svg", ".ico")


def _is_safe_updatable_member(rel):
    if not rel or rel.startswith(".") or ".." in rel.split("/"):
        return False
    low = rel.lower()
    if low in _FORBIDDEN_FILES:
        return False
    parts = low.split("/")
    if any(p in _FORBIDDEN_DIRS for p in parts[:-1]):
        return False
    if low.endswith((".db", ".db-wal", ".db-shm", ".pt", ".onnx", ".exe", ".zip")):
        return False
    if rel in UPDATABLE_FILES:
        return True
    if len(parts) == 1 and low.endswith(_SAFE_ROOT_EXTS):
        return True
    if len(parts) == 2 and parts[0] == "web" and low.endswith(_SAFE_WEB_EXTS):
        return True
    return False


def _safe_normalize_zip_members(zf):
    raw_entries = []
    for info in zf.infolist():
        if ((info.external_attr >> 16) & 0o170000) == 0o120000:
            raise ValueError("ไฟล์ ZIP ไม่ปลอดภัย (พบ path traversal หรือ symlink)")
        raw_name = info.filename or ""
        if raw_name.startswith(("/", "\\")) or ":" in raw_name:
            raise ValueError("ไฟล์ ZIP ไม่ปลอดภัย (พบ path traversal หรือ symlink)")
        parts = [p for p in re.split(r"[/\\]+", raw_name) if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ValueError("ไฟล์ ZIP ไม่ปลอดภัย (พบ path traversal หรือ symlink)")
        if info.is_dir() or not parts:
            continue
        raw_entries.append((info, parts))

    if raw_entries:
        first_seg = raw_entries[0][1][0]
        if (
            first_seg != "web"
            and all(len(parts) >= 2 and parts[0] == first_seg for _, parts in raw_entries)
        ):
            raw_entries = [(info, parts[1:]) for info, parts in raw_entries]

    return [(info, "/".join(parts)) for info, parts in raw_entries]


def apply_update_zip_bytes(zip_bytes, base_dir):
    if not zip_bytes:
        raise ValueError("ไฟล์ ZIP ว่างเปล่า")
    if len(zip_bytes) > MAX_ZIP_BYTES:
        raise ValueError(f"ไฟล์ ZIP มีขนาดใหญ่เกิน {MAX_ZIP_BYTES // (1024 * 1024)} MB")

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile:
        raise ValueError("ไฟล์ไม่ใช่ .zip ที่ถูกต้อง")

    base_real = os.path.realpath(base_dir)
    os.makedirs(base_real, exist_ok=True)

    with zf:
        entries = _safe_normalize_zip_members(zf)
        matched = []
        skipped = []
        for info, rel in entries:
            if _is_safe_updatable_member(rel):
                matched.append((info, rel))
            else:
                skipped.append(rel)

        if not any(rel in CORE_MARKER_FILES for _, rel in matched):
            raise ValueError("ไฟล์ ZIP นี้ไม่ใช่แพ็กเกจ SOC Vision AI Local")

        stage_dir = tempfile.mkdtemp(prefix=".update_stage_", dir=base_real)
        try:
            staged_pairs = []
            for info, rel in matched:
                with zf.open(info, "r") as src:
                    data = src.read(MAX_MEMBER_BYTES + 1)
                if len(data) > MAX_MEMBER_BYTES:
                    raise ValueError(f"ไฟล์ {rel} ใน ZIP มีขนาดใหญ่เกินกำหนด")

                rel_os = os.path.join(*rel.split("/"))
                dst_path = os.path.realpath(os.path.join(base_real, rel_os))
                if not dst_path.startswith(base_real + os.sep):
                    raise ValueError("ไฟล์ ZIP ไม่ปลอดภัย (เส้นทางออกนอกโฟลเดอร์โปรแกรม)")

                staged_path = os.path.join(stage_dir, rel_os)
                os.makedirs(os.path.dirname(staged_path), exist_ok=True)
                with open(staged_path, "wb") as out:
                    out.write(data)
                staged_pairs.append((staged_path, dst_path, rel))

            updated = []
            for staged_path, dst_path, rel in staged_pairs:
                os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                os.replace(staged_path, dst_path)
                updated.append(rel)
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    return {
        "updatedFiles": sorted(set(updated)),
        "skippedFiles": sorted(set(skipped)),
        "updatedCount": len(set(updated)),
    }


def _http_get_bytes(url, max_bytes, timeout=15):
    req = urlreq.Request(url, headers={"User-Agent": f"SOC-Vision-AI-Local/{APP_VERSION}"})
    buf = bytearray()
    with urlreq.urlopen(req, timeout=timeout) as resp:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError("ขนาดข้อมูลจากเซิร์ฟเวอร์อัปเดตเกินกำหนด")
    return bytes(buf)


def check_remote_update(manifest_url, current_version=APP_VERSION, timeout=10):
    url = validate_http_url(manifest_url)
    raw = _http_get_bytes(url, MAX_MANIFEST_BYTES, timeout=timeout)
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except Exception:
        raise ValueError("ไฟล์ manifest.json ไม่ใช่รูปแบบ JSON ที่ถูกต้อง")
    if not isinstance(data, dict):
        raise ValueError("รูปแบบ manifest.json ไม่ถูกต้อง")

    ver = str(data.get("version") or "").strip()[:64]
    if not ver:
        raise ValueError("manifest.json ไม่มีฟิลด์ version")
    zip_url = validate_http_url(data.get("zip_url") or data.get("zipUrl") or "")
    sha_raw = str(data.get("sha256") or "").strip()
    sha_ok = bool(_SHA256_RE.match(sha_raw))
    notes = str(data.get("notes") or "").strip()[:500]

    return {
        "currentVersion": str(current_version),
        "latestVersion": ver,
        "hasUpdate": is_newer_version(ver, current_version),
        "zipUrl": zip_url,
        "sha256": sha_raw.lower() if sha_ok else "",
        "hasSha256": sha_ok,
        "notes": notes,
    }


def download_and_apply_update(manifest_url, base_dir, current_version=APP_VERSION, timeout=30):
    info = check_remote_update(manifest_url, current_version=current_version, timeout=10)
    if not info["hasSha256"]:
        raise ValueError("manifest.json ต้องระบุค่า sha256 64 หลักเพื่อความปลอดภัย")

    zip_bytes = _http_get_bytes(info["zipUrl"], MAX_ZIP_BYTES, timeout=timeout)
    actual_sha = hashlib.sha256(zip_bytes).hexdigest().lower()
    if not hmac.compare_digest(actual_sha, info["sha256"]):
        raise ValueError("ค่า SHA-256 ของไฟล์อัปเดตไม่ตรงกับ manifest — ยกเลิกการอัปเดต")

    res = apply_update_zip_bytes(zip_bytes, base_dir)
    res["latestVersion"] = info["latestVersion"]
    res["notes"] = info["notes"]
    return res


def spawn_delayed_relaunch(base_dir, headless=False, port=None, data_dir=None, delay_sec=2.0):
    base_abs = os.path.abspath(base_dir)
    launcher_py = os.path.join(base_abs, "soc_local_launcher.py")
    server_py = os.path.join(base_abs, "server.py")
    use_gui = (not headless) and os.path.isfile(launcher_py)
    target_script = launcher_py if use_gui else server_py

    target_args = [sys.executable, target_script, "--no-browser"]
    if not use_gui:
        target_args.append("--headless")
    if port:
        target_args += ["--port", str(int(port))]
    if data_dir:
        target_args += ["--data-dir", os.path.abspath(data_dir)]

    # Pure-Python detached helper: zero cmd.exe / shell-quoting issues on paths with spaces (e.g. "CCTV Workstation")
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        helper = (
            "import subprocess,sys,time; "
            "time.sleep(float(sys.argv[1])); "
            "flags=subprocess.CREATE_NEW_PROCESS_GROUP|subprocess.DETACHED_PROCESS; "
            "subprocess.Popen(sys.argv[3:], cwd=sys.argv[2], creationflags=flags, close_fds=True)"
        )
        subprocess.Popen(
            [sys.executable, "-c", helper, str(float(delay_sec)), base_abs, *target_args],
            cwd=base_abs,
            creationflags=flags,
            close_fds=True,
        )
    else:
        helper = (
            "import subprocess,sys,time; "
            "time.sleep(float(sys.argv[1])); "
            "subprocess.Popen(sys.argv[3:], cwd=sys.argv[2], start_new_session=True, close_fds=True)"
        )
        subprocess.Popen(
            [sys.executable, "-c", helper, str(float(delay_sec)), base_abs, *target_args],
            cwd=base_abs,
            start_new_session=True,
            close_fds=True,
        )
