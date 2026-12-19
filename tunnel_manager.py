"""SOC Vision AI — Local Edition 1-Click Online Tunnel Manager (Cloudflare Tunnel, pure stdlib).
Zero Cloud quota / Zero port-forwarding / No Windows Admin required:
  - Finds or auto-downloads official cloudflared.exe into tools/cloudflared.exe
  - Runs Quick Tunnel (instant https://<random>.trycloudflare.com) or Named Tunnel (--token)
  - Auto-reconnects on drop and saves the active URL to data/tunnel_url.txt
"""
import ctypes
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from urllib import request as urlreq

from config_manager import APP_VERSION

CLOUDFLARED_WIN_URL = (
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
)
TRY_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACH_FLAGS = (NO_WIN | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) if os.name == "nt" else 0
MAX_BIN_BYTES = 120 * 1024 * 1024


def _token_hash(token):
    t = str(token or "").strip()
    return hashlib.sha256(t.encode("utf-8")).hexdigest()[:12] if t else ""


def _is_pid_running(pid, expect_exe=""):
    try:
        pid_int = int(pid)
    except Exception:
        return False
    if pid_int <= 0:
        return False
    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid_int)
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:
                return False
            if expect_exe:
                size = ctypes.c_ulong(1024)
                buf = ctypes.create_unicode_buffer(1024)
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    if os.path.basename(buf.value).lower() != str(expect_exe).lower():
                        return False
            return True
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _kill_pid(pid):
    try:
        pid_int = int(pid)
    except Exception:
        return
    if pid_int <= 0:
        return
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x0001, False, pid_int)
            if h:
                try:
                    k32.TerminateProcess(h, 0)
                finally:
                    k32.CloseHandle(h)
        except Exception:
            pass
    else:
        try:
            os.kill(pid_int, signal.SIGTERM)
        except Exception:
            pass


def find_cloudflared(base_dir):
    """Locate an existing cloudflared executable, or return None."""
    base_abs = os.path.abspath(base_dir)
    exe_name = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    local_bin = os.path.join(base_abs, "tools", exe_name)
    if os.path.isfile(local_bin) and os.path.getsize(local_bin) > 100_000:
        return local_bin

    on_path = shutil.which("cloudflared")
    if on_path and os.path.isfile(on_path):
        return on_path

    if os.name == "nt":
        candidates = [
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "cloudflared", "cloudflared.exe"),
            os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "cloudflared", "cloudflared.exe"),
        ]
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.extend(
                glob.glob(os.path.join(local_app, "Microsoft", "WinGet", "Packages", "Cloudflare.cloudflared*", "**", "cloudflared.exe"), recursive=True)
            )
            candidates.append(os.path.join(local_app, "Microsoft", "WinGet", "Links", "cloudflared.exe"))
        for cand in candidates:
            if cand and os.path.isfile(cand) and os.path.getsize(cand) > 100_000:
                return cand
    return None


def ensure_cloudflared(base_dir, log_cb=None):
    """Return path to cloudflared binary, downloading official binary into tools/ on Windows if missing."""
    existing = find_cloudflared(base_dir)
    if existing:
        return existing
    if os.name != "nt":
        raise RuntimeError("ไม่พบโปรแกรม cloudflared ในเครื่อง กรุณาติดตั้ง cloudflared ก่อนเปิดโหมดออนไลน์")

    tools_dir = os.path.join(os.path.abspath(base_dir), "tools")
    os.makedirs(tools_dir, exist_ok=True)
    target = os.path.join(tools_dir, "cloudflared.exe")
    tmp = target + ".downloading"

    if log_cb:
        log_cb("[TUNNEL] กำลังดาวน์โหลด Cloudflare Tunnel (cloudflared.exe) ครั้งแรก (~35 MB)...")

    req = urlreq.Request(CLOUDFLARED_WIN_URL, headers={"User-Agent": f"SOC-Vision-AI-Local/{APP_VERSION}"})
    total = 0
    try:
        with urlreq.urlopen(req, timeout=90) as resp, open(tmp, "wb") as out:
            head = resp.read(65536)
            if not head or not head.startswith(b"MZ"):
                raise RuntimeError("ไฟล์ที่ดาวน์โหลดไม่ใช่ cloudflared.exe ที่ถูกต้อง")
            out.write(head)
            total += len(head)
            while True:
                chunk = resp.read(131072)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BIN_BYTES:
                    raise RuntimeError("ขนาดไฟล์ cloudflared.exe เกินกำหนด")
                out.write(chunk)
        if total < 1_000_000:
            raise RuntimeError("ดาวน์โหลด cloudflared.exe ไม่สมบูรณ์")
        os.replace(tmp, target)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise

    if log_cb:
        log_cb(f"[TUNNEL] ดาวน์โหลด cloudflared.exe สำเร็จ ({total / (1024 * 1024):.1f} MB)")
    return target


class TunnelManager:
    """Manages a local Cloudflare Tunnel subprocess pointing to http://127.0.0.1:<port>."""

    def __init__(self, base_dir, data_dir, config_mgr, local_port, log_cb=None, bin_resolver=None):
        self.base_dir = os.path.abspath(base_dir)
        self.data_dir = os.path.abspath(data_dir)
        self.config_mgr = config_mgr
        self.local_port = int(local_port)
        self._log_cb = log_cb
        self._bin_resolver = bin_resolver or (lambda: ensure_cloudflared(self.base_dir, log_cb=self._log))

        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._proc = None
        self._adopted_pid = None
        self._thread = None
        self._state = "stopped"
        self._public_url = ""
        self._mode = "quick"
        self._error = ""
        self._generated_pin = ""
        self._started_at = 0.0

    def _log(self, msg):
        if self._log_cb:
            try:
                self._log_cb(msg)
            except Exception:
                pass

    def _state_path(self):
        return os.path.join(self.data_dir, "tunnel_state.json")

    def _log_path(self):
        return os.path.join(self.data_dir, "tunnel.log")

    def _write_state(self, pid, url, mode, token_hash, exe_name):
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            tmp = self._state_path() + ".tmp"
            payload = {
                "pid": int(pid),
                "url": str(url or "").strip(),
                "mode": str(mode or "quick"),
                "port": int(self.local_port),
                "tokenHash": str(token_hash or ""),
                "exeName": str(exe_name or ""),
                "startedAt": int(self._started_at * 1000) if self._started_at else int(time.time() * 1000),
            }
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, self._state_path())
        except Exception:
            pass

    def _read_state(self):
        try:
            with open(self._state_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _clear_state(self):
        try:
            if os.path.isfile(self._state_path()):
                os.remove(self._state_path())
        except Exception:
            pass

    def _write_url_file(self, url_str):
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            path = os.path.join(self.data_dir, "tunnel_url.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write((url_str or "").strip() + "\n")
        except Exception:
            pass

    def get_status(self):
        cfg = self.config_mgr.get_config()
        with self._lock:
            return {
                "state": self._state,
                "publicUrl": self._public_url,
                "mode": self._mode,
                "error": self._error,
                "enabled": bool(cfg.get("tunnel_enabled")),
                "hasToken": bool(cfg.get("tunnel_token")),
                "customUrl": str(cfg.get("tunnel_custom_url") or ""),
                "generatedPin": self._generated_pin,
                "startedAt": int(self._started_at * 1000) if self._started_at else 0,
            }

    def start(self, persist=True):
        with self._lock:
            if self._thread and self._thread.is_alive() and not self._stop_evt.is_set():
                return self.get_status()
            self._stop_evt.clear()
            self._error = ""
            self._state = "starting"
            self._started_at = time.time()

        if persist:
            try:
                self.config_mgr.update_settings({"tunnelEnabled": True})
            except Exception:
                pass

        self._thread = threading.Thread(target=self._runner_loop, daemon=True)
        self._thread.start()
        return self.get_status()

    def _terminate_proc(self):
        with self._lock:
            proc = self._proc
            self._proc = None
            adopted = self._adopted_pid
            self._adopted_pid = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if adopted:
            _kill_pid(adopted)

    def stop(self, persist=True):
        self._stop_evt.set()
        self._terminate_proc()
        with self._lock:
            self._state = "stopped"
            self._public_url = ""
            self._error = ""
            self._started_at = 0.0
        self._clear_state()
        self._write_url_file("")
        if persist:
            try:
                self.config_mgr.update_settings({"tunnelEnabled": False})
            except Exception:
                pass
        self._log("[TUNNEL] ปิดลิงก์ออนไลน์ Cloudflare Tunnel แล้ว")
        return self.get_status()

    def detach_for_restart(self):
        """Stop only the monitor thread while leaving cloudflared alive so the URL stays unchanged."""
        self._stop_evt.set()
        with self._lock:
            self._proc = None
            self._adopted_pid = None
        self._log("[TUNNEL] คงลิงก์ Cloudflare Tunnel เดิมไว้ระหว่างรีสตาร์ทอัปเดต...")

    def shutdown(self):
        """Stop tunnel cleanly on server exit without disabling tunnel_enabled for next boot."""
        self.stop(persist=False)

    def _build_cmd(self, bin_path):
        cfg = self.config_mgr.get_config()
        token = str(cfg.get("tunnel_token") or "").strip()
        if token:
            return [bin_path, "tunnel", "--no-autoupdate", "run", "--token", token], "named", str(cfg.get("tunnel_custom_url") or "").strip()
        return [bin_path, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.local_port}"], "quick", ""

    def _try_adopt_existing(self):
        st = self._read_state()
        if not st:
            return None
        cfg = self.config_mgr.get_config()
        token = str(cfg.get("tunnel_token") or "").strip()
        desired_mode = "named" if token else "quick"
        if int(st.get("port") or 0) != self.local_port:
            return None
        if str(st.get("mode") or "") != desired_mode:
            return None
        if str(st.get("tokenHash") or "") != _token_hash(token):
            return None
        pid = int(st.get("pid") or 0)
        exe_name = str(st.get("exeName") or "")
        if not _is_pid_running(pid, exe_name):
            self._clear_state()
            return None
        url = str(st.get("url") or "").strip()
        with self._lock:
            self._adopted_pid = pid
            self._mode = desired_mode
            self._public_url = url
            self._state = "online" if url else "starting"
            self._error = ""
            if st.get("startedAt"):
                self._started_at = float(st["startedAt"]) / 1000.0
        if url:
            self._write_url_file(url)
            self._log(f"[TUNNEL] ✓ เชื่อมต่ออุโมงค์เดิมต่ออัตโนมัติ (ลิงก์ไม่เปลี่ยน): {url}")
        return st

    def _scan_log_line(self, line, mode, custom_url, pid, token_hash, exe_name):
        m = TRY_URL_RE.search(line)
        if m:
            url = m.group(0)
            with self._lock:
                changed = (self._public_url != url or self._state != "online")
                self._public_url = url
                self._state = "online"
                self._error = ""
            if changed:
                self._write_url_file(url)
                self._write_state(pid, url, mode, token_hash, exe_name)
                self._log(f"[TUNNEL] ✓ ออนไลน์พร้อมใช้งานแล้ว: {url}")
        elif mode == "named" and ("Registered tunnel connection" in line or ("Connection " in line and "registered" in line.lower())):
            with self._lock:
                changed = (self._state != "online")
                self._state = "online"
                self._error = ""
                if custom_url:
                    self._public_url = custom_url
            if changed:
                if custom_url:
                    self._write_url_file(custom_url)
                self._write_state(pid, custom_url, mode, token_hash, exe_name)
                self._log(f"[TUNNEL] ✓ Named Tunnel ออนไลน์แล้ว{(': ' + custom_url) if custom_url else ''}")

    def _runner_loop(self):
        while not self._stop_evt.is_set():
            adopted = self._try_adopt_existing()
            if adopted:
                pid = int(adopted["pid"])
                exe_name = str(adopted.get("exeName") or "")
                mode = str(adopted.get("mode") or "quick")
                token_hash = str(adopted.get("tokenHash") or "")
                custom_url = str(self.config_mgr.get_config().get("tunnel_custom_url") or "").strip()
                log_pos = 0
                while not self._stop_evt.is_set() and _is_pid_running(pid, exe_name):
                    if not self._public_url and os.path.isfile(self._log_path()):
                        try:
                            with open(self._log_path(), "r", encoding="utf-8", errors="replace") as rf:
                                rf.seek(log_pos)
                                for raw_line in rf:
                                    line = (raw_line or "").strip()
                                    if line:
                                        self._scan_log_line(line, mode, custom_url, pid, token_hash, exe_name)
                                log_pos = rf.tell()
                        except Exception:
                            pass
                    if self._stop_evt.wait(0.5):
                        break
                if self._stop_evt.is_set():
                    break
                with self._lock:
                    self._adopted_pid = None
                self._clear_state()

            try:
                with self._lock:
                    self._state = "installing"
                    self._error = ""
                bin_path = self._bin_resolver()
            except Exception as ex:
                with self._lock:
                    self._state = "error"
                    self._error = f"เตรียม cloudflared ไม่สำเร็จ: {ex}"
                self._log(f"[TUNNEL] {self._error}")
                if self._stop_evt.wait(10):
                    break
                continue

            if self._stop_evt.is_set():
                break

            cmd, mode, custom_url = self._build_cmd(bin_path)
            cfg = self.config_mgr.get_config()
            token_hash = _token_hash(cfg.get("tunnel_token") or "")
            exe_name = os.path.basename(bin_path) if (os.name == "nt" and str(bin_path).lower().endswith(".exe")) else ""
            with self._lock:
                self._mode = mode
                self._state = "starting"
                self._public_url = custom_url if mode == "named" else ""

            self._log(
                f"[TUNNEL] กำลังเปิดลิงก์ออนไลน์ ({'Named Tunnel ถาวร' if mode == 'named' else 'Quick Tunnel อัตโนมัติ'}) -> http://127.0.0.1:{self.local_port}"
            )
            log_file_path = self._log_path()
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                log_f = open(log_file_path, "wb")
                try:
                    popen_kw = {
                        "stdout": log_f,
                        "stderr": subprocess.STDOUT,
                        "close_fds": True,
                    }
                    if os.name == "nt":
                        popen_kw["creationflags"] = DETACH_FLAGS
                    else:
                        popen_kw["start_new_session"] = True
                    proc = subprocess.Popen(cmd, **popen_kw)
                finally:
                    log_f.close()
                with self._lock:
                    self._proc = proc
                self._write_state(proc.pid, custom_url if mode == "named" else "", mode, token_hash, exe_name)
            except Exception as ex:
                with self._lock:
                    self._state = "error"
                    self._error = f"เปิด cloudflared ไม่สำเร็จ: {ex}"
                self._log(f"[TUNNEL] {self._error}")
                if self._stop_evt.wait(8):
                    break
                continue

            try:
                log_pos = 0
                while not self._stop_evt.is_set():
                    try:
                        with open(log_file_path, "r", encoding="utf-8", errors="replace") as rf:
                            rf.seek(log_pos)
                            for raw_line in rf:
                                line = (raw_line or "").strip()
                                if line:
                                    self._scan_log_line(line, mode, custom_url, proc.pid, token_hash, exe_name)
                            log_pos = rf.tell()
                    except Exception:
                        pass
                    if proc.poll() is not None:
                        break
                    if self._stop_evt.wait(0.15):
                        break
            except Exception:
                pass
            finally:
                still_owned = False
                with self._lock:
                    if self._proc is proc:
                        still_owned = True
                        self._proc = None
                if still_owned:
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
                    if proc.poll() is not None:
                        self._clear_state()

            if self._stop_evt.is_set():
                break

            with self._lock:
                self._state = "starting"
                self._error = "การเชื่อมต่อหลุด — กำลังเชื่อมต่อใหม่อัตโนมัติ..."
            self._log("[TUNNEL] การเชื่อมต่อหลุด กำลังเชื่อมต่อใหม่ใน 5 วินาที...")
            if self._stop_evt.wait(5):
                break
