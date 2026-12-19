"""SOC Vision AI — Local Edition configuration manager (zero external deps).
Handles config.json, auto-fixes config.json.json, masks secrets, manages PIN hashing,
and discovers hospital LAN IPv4 addresses.
"""
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import threading
from urllib.parse import urlparse

APP_VERSION = "2.1.8-local"
DEFAULT_UPDATE_MANIFEST_URL = "https://github.com/Tube2322/soc-vision-ai-local/releases/latest/download/manifest.json"

DEFAULT_CONFIG = {
    "nvr_ip": "192.168.25.205",
    "rtsp_port": 554,
    "nvr_user": "admin",
    "nvr_pass": "",
    "playback_tz_shift_hours": 0,
    "sample_interval_sec": 0.7,
    "yolo_model": "yolo11n.pt",
    "port": 8088,
    "retention_days": 30,
    "preview_interval_sec": 1.0,
    "pin_hash": "",
    "update_manifest_url": DEFAULT_UPDATE_MANIFEST_URL,
    "tunnel_enabled": False,
    "tunnel_token": "",
    "tunnel_custom_url": "",
    "incoming_only": True,
    "auto_cleanup_enabled": False,
    "brain_sync_source_url": "",
    "brain_sync_interval_min": 10,
}


def _has_custom_backup_data(cfg):
    if str(cfg.get("nvr_pass") or "").strip() or str(cfg.get("tunnel_token") or "").strip():
        return True
    if str(cfg.get("brain_sync_source_url") or "").strip():
        return True
    u = str(cfg.get("update_manifest_url") or "").strip()
    return bool(u and u != DEFAULT_UPDATE_MANIFEST_URL)

_PBKDF2_ITERS = 120_000


def hash_pin(pin_str):
    pin = str(pin_str or "").strip()
    if not pin:
        return ""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt), _PBKDF2_ITERS)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_pin_hash(pin_str, stored_hash):
    pin = str(pin_str or "").strip()
    stored = str(stored_hash or "").strip()
    if not pin or not stored:
        return False
    parts = stored.split("$")
    if len(parts) == 3 and parts[0] == "pbkdf2_sha256":
        try:
            salt = bytes.fromhex(parts[1])
            expected = bytes.fromhex(parts[2])
        except ValueError:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, _PBKDF2_ITERS)
        return hmac.compare_digest(dk, expected)
    return False


def _is_private_ipv4(ip_str):
    try:
        addr = ipaddress.IPv4Address(ip_str)
        return addr.is_private and not addr.is_loopback and not addr.is_link_local
    except ValueError:
        return False


def get_lan_ips():
    """Return deduplicated private LAN IPv4 addresses (falls back to ['127.0.0.1'])."""
    found = []

    def _add(ip_s):
        ip_s = str(ip_s or "").strip()
        if ip_s and ip_s not in found and _is_private_ipv4(ip_s):
            found.append(ip_s)

    for target in (("192.168.25.205", 554), ("192.168.1.1", 80), ("10.0.0.1", 80), ("8.8.8.8", 80)):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.2)
            sock.connect(target)
            _add(sock.getsockname()[0])
        except Exception:
            pass
        finally:
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass

    try:
        _, _, ips = socket.gethostbyname_ex(socket.gethostname())
        for ip_s in ips:
            _add(ip_s)
    except Exception:
        pass

    return found if found else ["127.0.0.1"]


def _clamp_int(val, lo, hi, default):
    try:
        return max(lo, min(hi, int(round(float(val)))))
    except Exception:
        return default


def _clamp_float(val, lo, hi, default):
    try:
        return round(max(lo, min(hi, float(val))), 2)
    except Exception:
        return default


_BACKUP_KEYS = (
    "nvr_ip",
    "rtsp_port",
    "nvr_user",
    "nvr_pass",
    "playback_tz_shift_hours",
    "incoming_only",
    "auto_cleanup_enabled",
    "retention_days",
    "preview_interval_sec",
    "tunnel_enabled",
    "tunnel_token",
    "tunnel_custom_url",
    "update_manifest_url",
    "brain_sync_source_url",
    "brain_sync_interval_min",
)


def _default_backup_path():
    root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(root, "SOCVisionAI", "config_backup.json")


def default_persistent_data_dir(base_dir):
    """Store DB, captures, staff list, and AI models outside the app folder so re-extracts keep everything."""
    local_root = os.environ.get("LOCALAPPDATA") or ""
    if not local_root:
        return os.path.join(os.path.abspath(base_dir), "data")
    pdir = os.path.join(local_root, "SOCVisionAI", "data")
    try:
        os.makedirs(pdir, exist_ok=True)
        legacy_dir = os.path.join(os.path.abspath(base_dir), "data")
        if os.path.abspath(legacy_dir) != os.path.abspath(pdir) and os.path.isdir(legacy_dir):
            import shutil
            for fn in ("soc_vision_local.db", "soc_vision_memory.db"):
                src = os.path.join(legacy_dir, fn)
                dst = os.path.join(pdir, fn)
                if os.path.isfile(src) and not os.path.isfile(dst):
                    shutil.copy2(src, dst)
    except Exception:
        pass
    return pdir


class ConfigManager:
    """Thread-safe local config.json manager with auto-backup outside app dir and PIN lock disabled."""

    def __init__(self, base_dir, backup_path=None):
        self.base_dir = os.path.abspath(base_dir)
        self.config_path = os.path.join(self.base_dir, "config.json")
        self._backup_path = _default_backup_path() if backup_path is None else str(backup_path or "")
        self._lock = threading.RLock()
        self._cfg = dict(DEFAULT_CONFIG)
        self.reload()

    def _sync_backup_unlocked(self):
        if not self._backup_path:
            return
        if not _has_custom_backup_data(self._cfg):
            return
        try:
            bdir = os.path.dirname(self._backup_path)
            if bdir:
                os.makedirs(bdir, exist_ok=True)
            data = {k: self._cfg.get(k) for k in _BACKUP_KEYS}
            tmp = self._backup_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._backup_path)
        except Exception:
            pass

    def _restore_from_backup_unlocked(self, merged):
        if not self._backup_path or not os.path.isfile(self._backup_path):
            return False
        try:
            with open(self._backup_path, "r", encoding="utf-8-sig") as f:
                braw = json.load(f)
            if not isinstance(braw, dict):
                return False
            changed = False
            if not str(merged.get("nvr_pass") or "").strip() and str(braw.get("nvr_pass") or "").strip():
                for k in _BACKUP_KEYS:
                    if k in braw and braw[k] is not None:
                        merged[k] = braw[k]
                changed = True
            else:
                for k in ("tunnel_token", "tunnel_custom_url", "update_manifest_url"):
                    cur_val = str(merged.get(k) or "").strip()
                    bak_val = str(braw.get(k) or "").strip()
                    is_unset = (not cur_val) or (k == "update_manifest_url" and cur_val == DEFAULT_UPDATE_MANIFEST_URL)
                    if is_unset and bak_val:
                        merged[k] = braw[k]
                        changed = True
            return changed
        except Exception:
            return False

    def _discover_legacy_config_unlocked(self, merged):
        """One-time auto-migrate config.json from sibling SOC-Vision-AI* folders when extracting a fresh zip."""
        if not self._backup_path or str(merged.get("nvr_pass") or "").strip():
            return False
        parent = os.path.dirname(self.base_dir)
        if not parent or not os.path.isdir(parent):
            return False
        cands = []
        try:
            for entry in os.listdir(parent):
                if not entry.lower().startswith("soc-vision-ai"):
                    continue
                full = os.path.abspath(os.path.join(parent, entry))
                if full == self.base_dir or not os.path.isdir(full):
                    continue
                cfg_p = os.path.join(full, "config.json")
                if os.path.isfile(cfg_p):
                    cands.append((os.path.getmtime(cfg_p), cfg_p))
                if len(cands) >= 15:
                    break
        except Exception:
            return False
        cands.sort(key=lambda t: t[0], reverse=True)
        for _, cfg_p in cands:
            try:
                with open(cfg_p, "r", encoding="utf-8-sig") as f:
                    raw = json.load(f)
                if isinstance(raw, dict) and str(raw.get("nvr_pass") or "").strip():
                    for k in _BACKUP_KEYS:
                        if k in raw and raw[k] is not None:
                            merged[k] = raw[k]
                    return True
            except Exception:
                continue
        return False

    def _fix_double_json(self):
        alt = self.config_path + ".json"
        if not os.path.exists(self.config_path) and os.path.exists(alt):
            try:
                os.replace(alt, self.config_path)
            except Exception:
                return alt
        return self.config_path

    def reload(self):
        with self._lock:
            path = self._fix_double_json()
            merged = dict(DEFAULT_CONFIG)
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8-sig") as f:
                        raw = json.load(f)
                    if isinstance(raw, dict):
                        for k in DEFAULT_CONFIG:
                            if k in raw and raw[k] is not None:
                                merged[k] = raw[k]
                        # Support manually-edited plaintext "pin" in config.json (convert to hash)
                        if raw.get("pin") and not merged.get("pin_hash"):
                            merged["pin_hash"] = hash_pin(str(raw["pin"]).strip())
                except Exception:
                    pass
            merged["nvr_ip"] = str(merged.get("nvr_ip") or DEFAULT_CONFIG["nvr_ip"]).strip()[:64]
            merged["rtsp_port"] = _clamp_int(merged.get("rtsp_port"), 1, 65535, 554)
            merged["nvr_user"] = str(merged.get("nvr_user") or "admin").strip()[:64]
            merged["nvr_pass"] = str(merged.get("nvr_pass") or "")
            merged["playback_tz_shift_hours"] = _clamp_int(merged.get("playback_tz_shift_hours"), -12, 12, 0)
            merged["sample_interval_sec"] = _clamp_float(merged.get("sample_interval_sec"), 0.2, 10.0, 0.7)
            merged["yolo_model"] = str(merged.get("yolo_model") or "yolo11n.pt").strip()[:80]
            merged["port"] = _clamp_int(merged.get("port"), 1024, 65535, 8088)
            merged["retention_days"] = _clamp_int(merged.get("retention_days"), 1, 365, 30)
            merged["preview_interval_sec"] = _clamp_float(merged.get("preview_interval_sec"), 0.3, 10.0, 1.0)
            merged["incoming_only"] = bool(merged.get("incoming_only", True))
            merged["auto_cleanup_enabled"] = bool(merged.get("auto_cleanup_enabled", False))
            # PIN lock permanently removed by user preference
            merged["pin_hash"] = ""
            merged["update_manifest_url"] = str(merged.get("update_manifest_url") or DEFAULT_UPDATE_MANIFEST_URL).strip()[:512]
            merged["tunnel_enabled"] = bool(merged.get("tunnel_enabled"))
            merged["tunnel_token"] = str(merged.get("tunnel_token") or "").strip()[:2048]
            merged["tunnel_custom_url"] = str(merged.get("tunnel_custom_url") or "").strip()[:512]
            merged["brain_sync_source_url"] = str(merged.get("brain_sync_source_url") or "").strip().rstrip("/")[:300]
            merged["brain_sync_interval_min"] = _clamp_int(merged.get("brain_sync_interval_min"), 1, 1440, 10)
            restored = self._restore_from_backup_unlocked(merged)
            if not restored and not str(merged.get("nvr_pass") or "").strip():
                restored = self._discover_legacy_config_unlocked(merged)
            self._cfg = merged
            if restored:
                self._cfg["nvr_ip"] = str(self._cfg.get("nvr_ip") or DEFAULT_CONFIG["nvr_ip"]).strip()[:64]
                self._cfg["rtsp_port"] = _clamp_int(self._cfg.get("rtsp_port"), 1, 65535, 554)
                self._cfg["nvr_user"] = str(self._cfg.get("nvr_user") or "admin").strip()[:64]
                self._cfg["nvr_pass"] = str(self._cfg.get("nvr_pass") or "")
                self._cfg["playback_tz_shift_hours"] = _clamp_int(self._cfg.get("playback_tz_shift_hours"), -12, 12, 0)
                self._cfg["incoming_only"] = bool(self._cfg.get("incoming_only", True))
                self._cfg["auto_cleanup_enabled"] = bool(self._cfg.get("auto_cleanup_enabled", False))
                self._cfg["retention_days"] = _clamp_int(self._cfg.get("retention_days"), 1, 365, 30)
                self._cfg["preview_interval_sec"] = _clamp_float(self._cfg.get("preview_interval_sec"), 0.3, 10.0, 1.0)
                self._cfg["update_manifest_url"] = str(self._cfg.get("update_manifest_url") or DEFAULT_UPDATE_MANIFEST_URL).strip()[:512]
                self._cfg["tunnel_enabled"] = bool(self._cfg.get("tunnel_enabled"))
                self._cfg["tunnel_token"] = str(self._cfg.get("tunnel_token") or "").strip()[:2048]
                self._cfg["tunnel_custom_url"] = str(self._cfg.get("tunnel_custom_url") or "").strip()[:512]
                self._cfg["brain_sync_source_url"] = str(self._cfg.get("brain_sync_source_url") or "").strip().rstrip("/")[:300]
                self._cfg["brain_sync_interval_min"] = _clamp_int(self._cfg.get("brain_sync_interval_min"), 1, 1440, 10)
                self._cfg["pin_hash"] = ""
                try:
                    self._save_unlocked()
                except Exception:
                    pass
            elif _has_custom_backup_data(self._cfg):
                self._sync_backup_unlocked()
            return dict(self._cfg)

    def get_config(self):
        with self._lock:
            return dict(self._cfg)

    def get_public_settings(self):
        with self._lock:
            c = self._cfg
            return {
                "nvrIp": c["nvr_ip"],
                "rtspPort": c["rtsp_port"],
                "nvrUser": c["nvr_user"],
                "hasNvrPass": bool(c.get("nvr_pass")),
                "playbackTzShiftHours": c["playback_tz_shift_hours"],
                "sampleIntervalSec": c["sample_interval_sec"],
                "yoloModel": c["yolo_model"],
                "port": c["port"],
                "retentionDays": c["retention_days"],
                "previewIntervalSec": c["preview_interval_sec"],
                "hasPin": self._is_pin_enabled_unlocked(),
                "updateManifestUrl": c["update_manifest_url"],
                "tunnelEnabled": bool(c.get("tunnel_enabled")),
                "hasTunnelToken": bool(c.get("tunnel_token")),
                "tunnelCustomUrl": c.get("tunnel_custom_url") or "",
                "incomingOnly": bool(c.get("incoming_only", True)),
                "autoCleanupEnabled": bool(c.get("auto_cleanup_enabled", False)),
                "brainSyncSourceUrl": c.get("brain_sync_source_url") or "",
                "brainSyncIntervalMin": _clamp_int(c.get("brain_sync_interval_min"), 1, 1440, 10),
            }

    def _is_pin_enabled_unlocked(self):
        return False

    def is_pin_enabled(self):
        return False

    def verify_pin(self, pin_str):
        return True

    def _save_unlocked(self):
        os.makedirs(self.base_dir, exist_ok=True)
        to_write = {k: self._cfg[k] for k in DEFAULT_CONFIG}
        tmp_path = self.config_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(to_write, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.config_path)
        self._sync_backup_unlocked()

    def update_settings(self, patch):
        if not isinstance(patch, dict):
            return self.get_public_settings()
        with self._lock:
            c = self._cfg
            if "nvrIp" in patch or "nvr_ip" in patch:
                val = str(patch.get("nvrIp", patch.get("nvr_ip", "")) or "").strip()[:64]
                if val:
                    c["nvr_ip"] = val
            if "rtspPort" in patch or "rtsp_port" in patch:
                c["rtsp_port"] = _clamp_int(patch.get("rtspPort", patch.get("rtsp_port")), 1, 65535, c["rtsp_port"])
            if "nvrUser" in patch or "nvr_user" in patch:
                val = str(patch.get("nvrUser", patch.get("nvr_user", "")) or "").strip()[:64]
                if val:
                    c["nvr_user"] = val
            if patch.get("clearNvrPass"):
                c["nvr_pass"] = ""
            elif "nvrPass" in patch or "nvr_pass" in patch:
                pw = str(patch.get("nvrPass", patch.get("nvr_pass", "")) or "")
                if pw != "":
                    c["nvr_pass"] = pw
            if "playbackTzShiftHours" in patch or "playback_tz_shift_hours" in patch:
                c["playback_tz_shift_hours"] = _clamp_int(
                    patch.get("playbackTzShiftHours", patch.get("playback_tz_shift_hours")), -12, 12, c["playback_tz_shift_hours"]
                )
            if "sampleIntervalSec" in patch or "sample_interval_sec" in patch:
                c["sample_interval_sec"] = _clamp_float(
                    patch.get("sampleIntervalSec", patch.get("sample_interval_sec")), 0.2, 10.0, c["sample_interval_sec"]
                )
            if "yoloModel" in patch or "yolo_model" in patch:
                val = str(patch.get("yoloModel", patch.get("yolo_model", "")) or "").strip()[:80]
                if val:
                    c["yolo_model"] = val
            if "port" in patch:
                c["port"] = _clamp_int(patch.get("port"), 1024, 65535, c["port"])
            if "retentionDays" in patch or "retention_days" in patch:
                c["retention_days"] = _clamp_int(
                    patch.get("retentionDays", patch.get("retention_days")), 1, 365, c["retention_days"]
                )
            if "previewIntervalSec" in patch or "preview_interval_sec" in patch:
                c["preview_interval_sec"] = _clamp_float(
                    patch.get("previewIntervalSec", patch.get("preview_interval_sec")), 0.3, 10.0, c["preview_interval_sec"]
                )
            if "incomingOnly" in patch or "incoming_only" in patch:
                raw_inc = patch.get("incomingOnly", patch.get("incoming_only"))
                c["incoming_only"] = bool(raw_inc) if isinstance(raw_inc, bool) else str(raw_inc).strip().lower() not in ("0", "false", "no", "off")
            if "autoCleanupEnabled" in patch or "auto_cleanup_enabled" in patch:
                raw_ac = patch.get("autoCleanupEnabled", patch.get("auto_cleanup_enabled"))
                c["auto_cleanup_enabled"] = bool(raw_ac) if isinstance(raw_ac, bool) else str(raw_ac).strip().lower() not in ("0", "false", "no", "off")
            # PIN lock permanently removed
            c["pin_hash"] = ""
            c.pop("pin", None)
            if "updateManifestUrl" in patch or "update_manifest_url" in patch:
                raw_url = str(patch.get("updateManifestUrl", patch.get("update_manifest_url", "")) or "").strip()[:512]
                if raw_url:
                    parsed = urlparse(raw_url)
                    if parsed.scheme not in ("https", "http") or not parsed.netloc:
                        raise ValueError("ลิงก์ manifest.json ต้องขึ้นต้นด้วย https:// หรือ http://")
                c["update_manifest_url"] = raw_url
            if "tunnelEnabled" in patch or "tunnel_enabled" in patch:
                c["tunnel_enabled"] = bool(patch.get("tunnelEnabled", patch.get("tunnel_enabled")))
            if patch.get("clearTunnelToken"):
                c["tunnel_token"] = ""
            elif "tunnelToken" in patch or "tunnel_token" in patch:
                tok = str(patch.get("tunnelToken", patch.get("tunnel_token", "")) or "").strip()[:2048]
                if tok != "":
                    c["tunnel_token"] = tok
            if "tunnelCustomUrl" in patch or "tunnel_custom_url" in patch:
                curl = str(patch.get("tunnelCustomUrl", patch.get("tunnel_custom_url", "")) or "").strip()[:512]
                if curl:
                    parsed = urlparse(curl)
                    if parsed.scheme not in ("https", "http") or not parsed.netloc:
                        raise ValueError("โดเมนถาวรต้องขึ้นต้นด้วย https:// หรือ http://")
                c["tunnel_custom_url"] = curl
            if "brainSyncSourceUrl" in patch or "brain_sync_source_url" in patch:
                burl = str(patch.get("brainSyncSourceUrl", patch.get("brain_sync_source_url", "")) or "").strip().rstrip("/")[:300]
                if burl:
                    parsed = urlparse(burl)
                    if parsed.scheme not in ("https", "http") or not parsed.netloc:
                        raise ValueError("ลิงก์เครื่องกล้องสำหรับดูดสมอง AI ต้องขึ้นต้นด้วย https:// หรือ http://")
                c["brain_sync_source_url"] = burl
            if "brainSyncIntervalMin" in patch or "brain_sync_interval_min" in patch:
                c["brain_sync_interval_min"] = _clamp_int(
                    patch.get("brainSyncIntervalMin", patch.get("brain_sync_interval_min")),
                    1, 1440, c.get("brain_sync_interval_min", 10),
                )
            self._save_unlocked()
            return self.get_public_settings()
