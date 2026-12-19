"""SOC Vision AI — Local Edition Desktop Launcher (Tkinter stdlib, zero extra deps).
Starts the local web server (0.0.0.0:8088), enables Windows Startup, opens http://localhost:8088,
displays LAN share links, and streams live server/AI worker logs.
"""
import argparse
import os
import subprocess
import sys
import threading
import time
import webbrowser

from config_manager import APP_VERSION, ConfigManager, default_persistent_data_dir
from server import create_server
from updater import spawn_delayed_relaunch

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NO_AUTOSTART_MARKER = os.path.join(BASE_DIR, ".no_autostart")


def startup_vbs_path():
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return ""
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "SOC_Vision_AI_Local_Startup.vbs")


def is_autostart_enabled():
    p = startup_vbs_path()
    return bool(p and os.path.exists(p))


def set_autostart(enabled, online_mode=False):
    p = startup_vbs_path()
    if not p:
        return False, "ไม่พบโฟลเดอร์ Startup ของ Windows"
    if not enabled:
        try:
            if os.path.exists(p):
                os.remove(p)
            with open(NO_AUTOSTART_MARKER, "w", encoding="utf-8") as f:
                f.write("off\n")
            return True, "ปิดการเปิดอัตโนมัติพร้อม Windows แล้ว"
        except Exception as ex:
            return False, f"ปิด Startup ไม่สำเร็จ: {ex}"
    target_bat = "START_ONLINE_1CLICK.bat" if online_mode else "START_SOC_AI.bat"
    if not os.path.isfile(os.path.join(BASE_DIR, target_bat)):
        target_bat = "START_SOC_AI.bat"
    bat_path = os.path.join(BASE_DIR, target_bat).replace('"', '""')
    vbs = f'Set sh = CreateObject("WScript.Shell")\nsh.Run """{bat_path}""", 1, False\n'
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(vbs)
        if os.path.exists(NO_AUTOSTART_MARKER):
            try:
                os.remove(NO_AUTOSTART_MARKER)
            except Exception:
                pass
        return True, "เปิดอัตโนมัติเมื่อเปิดเครื่อง Windows แล้ว"
    except Exception as ex:
        return False, f"ตั้ง Startup ไม่สำเร็จ: {ex}"


def run_gui(port, data_dir, no_browser=False, online_mode=False):
    import tkinter as tk
    from tkinter import scrolledtext

    root = tk.Tk()
    root.title(f"SOC Vision AI Local Edition v{APP_VERSION} · พอร์ต {port}")
    root.geometry("820x540")
    root.configure(bg="#0b1522")

    # Auto-enable Windows Startup on first run (or upgrade to START_ONLINE_1CLICK.bat in --online mode)
    if not os.path.exists(NO_AUTOSTART_MARKER) and (not is_autostart_enabled() or online_mode):
        set_autostart(True, online_mode=online_mode)

    log_box = None

    def append_log(text):
        if log_box is None:
            return
        def _do():
            try:
                log_box.insert("end", str(text) + "\n")
                log_box.see("end")
            except Exception:
                pass
        try:
            root.after(0, _do)
        except Exception:
            pass

    try:
        httpd, ctx = create_server(
            "0.0.0.0", port, base_dir=BASE_DIR, data_dir=data_dir, log_cb=append_log, auto_tunnel=True
        )
    except OSError as ex:
        err_lbl = tk.Label(
            root,
            text=f"ไม่สามารถเปิดพอร์ต {port} ได้ (อาจมีโปรแกรมรันอยู่แล้ว):\n{ex}\n\nลองเปิด http://localhost:{port} ในเบราว์เซอร์",
            bg="#0b1522", fg="#f87171", font=("Segoe UI", 11), justify="left", padx=20, pady=24,
        )
        err_lbl.pack(fill="both", expand=True)
        if not no_browser:
            webbrowser.open(f"http://localhost:{port}")
        root.mainloop()
        return

    local_url = f"http://localhost:{ctx.port}"
    lan_urls = ctx.lan_urls()
    primary_lan = lan_urls[0] if lan_urls else local_url

    def _restart_gui():
        append_log("[UPDATE] กำลังรีสตาร์ทโปรแกรมเพื่อใช้เวอร์ชันใหม่ (คงลิงก์ Cloudflare เดิม)...")
        try:
            ctx.shutdown(keep_tunnel=True)
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass
        spawn_delayed_relaunch(BASE_DIR, headless=False, port=ctx.port, data_dir=ctx.data_dir)
        try:
            root.after(0, root.destroy)
        except Exception:
            pass
        os._exit(0)

    ctx._on_restart = _restart_gui

    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    # Header
    hdr = tk.Frame(root, bg="#0f1f33", padx=14, pady=12)
    hdr.pack(fill="x")
    tk.Label(
        hdr, text=f"📹 SOC Vision AI — Local Edition (v{APP_VERSION})",
        bg="#0f1f33", fg="#e2f3ff", font=("Segoe UI", 12, "bold"),
    ).pack(anchor="w")
    status_lbl = tk.Label(
        hdr, text=f"● ออนไลน์ 100% ในวง LAN (0 Cloud / 0 โควต้า) · Local: {local_url} · LAN: {primary_lan}",
        bg="#0f1f33", fg="#34d399", font=("Segoe UI", 9.5),
    )
    status_lbl.pack(anchor="w", pady=(4, 0))

    # Action bar
    btns = tk.Frame(root, bg="#0b1522", padx=14, pady=10)
    btns.pack(fill="x")

    tk.Button(
        btns, text="🌐 เปิดหน้าเว็บ", command=lambda: webbrowser.open(local_url),
        bg="#0f8a99", fg="#ffffff", activebackground="#14b8a6", relief="flat",
        padx=12, pady=7, font=("Segoe UI", 9.5, "bold"), cursor="hand2",
    ).pack(side="left", padx=(0, 8))

    def copy_lan():
        root.clipboard_clear()
        root.clipboard_append(primary_lan)
        status_lbl.config(text=f"✓ คัดลอกลิงก์ LAN แล้ว: {primary_lan} (เปิดจากคอมในวง LAN เดียวกันได้เลย)")
        append_log(f"[LAN] คัดลอกลิงก์: {primary_lan}")

    tk.Button(
        btns, text=f"📋 คัดลอกลิงก์ LAN ({primary_lan})", command=copy_lan,
        bg="#1e3a5f", fg="#e0f2fe", activebackground="#0284c7", relief="flat",
        padx=11, pady=7, font=("Segoe UI", 9.5, "bold"), cursor="hand2",
    ).pack(side="left", padx=(0, 8))

    btn_auto = tk.Button(
        btns, text="", relief="flat", padx=10, pady=7, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_auto.pack(side="right")

    def refresh_auto():
        on = is_autostart_enabled()
        btn_auto.config(
            text="⚡ เปิดพร้อม Windows: เปิดอยู่" if on else "⚡ เปิดพร้อม Windows: ปิด",
            bg="#065f46" if on else "#1e293b",
            fg="#ecfdf5" if on else "#cbd5e1",
        )

    def toggle_auto():
        want_online = online_mode or bool(ctx.config_mgr.get_config().get("tunnel_enabled"))
        ok, msg = set_autostart(not is_autostart_enabled(), online_mode=want_online)
        refresh_auto()
        status_lbl.config(text=msg, fg="#34d399" if ok else "#f87171")
        append_log(f"[STARTUP] {msg}")

    btn_auto.config(command=toggle_auto)
    refresh_auto()

    tk.Button(
        btns, text="📦 ติดตั้งไลบรารี AI",
        command=lambda: append_log("[INSTALL] " + ctx.controller.install_ai_libs_async()[1]),
        bg="#334155", fg="#f1f5f9", activebackground="#475569", relief="flat",
        padx=10, pady=7, font=("Segoe UI", 9, "bold"), cursor="hand2",
    ).pack(side="right", padx=(0, 8))

    # Online Cloudflare Tunnel Panel (1-Click Remote Access)
    tbar = tk.Frame(root, bg="#0d233a", padx=14, pady=9)
    tbar.pack(fill="x", padx=14, pady=(0, 8))

    tunnel_lbl = tk.Label(
        tbar,
        text="☁️ โหมดออนไลน์ (Cloudflare Tunnel): ปิดอยู่ — กดปุ่มขวาเพื่อสร้างลิงก์ให้เครื่องหลักเชื่อมต่อ",
        bg="#0d233a", fg="#cbd5e1", font=("Segoe UI", 9.5, "bold"), anchor="w", justify="left",
    )
    tunnel_lbl.pack(side="left", fill="x", expand=True)

    btn_copy_online = tk.Button(
        tbar, text="📋 คัดลอกลิงก์ออนไลน์", relief="flat",
        bg="#047857", fg="#ffffff", activebackground="#059669",
        padx=10, pady=5, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )

    def copy_online():
        st = ctx.tunnel.get_status()
        url = st.get("publicUrl") or ""
        if not url:
            return
        root.clipboard_clear()
        root.clipboard_append(url)
        status_lbl.config(text=f"✓ คัดลอกลิงก์ออนไลน์แล้ว: {url}", fg="#34d399")
        append_log(f"[ONLINE] คัดลอกลิงก์สำหรับเครื่องหลัก: {url}")

    btn_copy_online.config(command=copy_online)

    btn_tunnel = tk.Button(
        tbar, text="☁️ เปิดลิงก์ออนไลน์", relief="flat",
        bg="#0284c7", fg="#ffffff", activebackground="#0369a1",
        padx=11, pady=5, font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    btn_tunnel.pack(side="right")

    def toggle_tunnel():
        st = ctx.tunnel.get_status()
        if st["state"] in ("online", "starting", "installing"):
            ctx.tunnel.stop(persist=True)
        else:
            ctx.tunnel.start(persist=True)
            if not os.path.exists(NO_AUTOSTART_MARKER):
                set_autostart(True, online_mode=True)
                refresh_auto()
        poll_tunnel_ui(schedule_next=False)

    btn_tunnel.config(command=toggle_tunnel)

    def poll_tunnel_ui(schedule_next=True):
        try:
            st = ctx.tunnel.get_status()
            state = st["state"]
            url = st.get("publicUrl") or ""
            pin_txt = "  |  🔒 ล็อก PIN อยู่" if ctx.config_mgr.is_pin_enabled() else ""
            if state == "online":
                tunnel_lbl.config(
                    text=f"☁️ ออนไลน์พร้อมรับเครื่องหลักแล้ว: {url}{pin_txt}",
                    fg="#34d399",
                )
                btn_tunnel.config(text="⏹ ปิดลิงก์ออนไลน์", bg="#b91c1c", activebackground="#dc2626")
                if url and not btn_copy_online.winfo_ismapped():
                    btn_copy_online.pack(side="right", padx=(0, 8))
            elif state in ("installing", "starting"):
                msg = "กำลังดาวน์โหลด cloudflared.exe ครั้งแรก..." if state == "installing" else "กำลังเปิดอุโมงค์ Cloudflare Tunnel..."
                tunnel_lbl.config(text=f"⏳ โหมดออนไลน์: {msg}", fg="#fbbf24")
                btn_tunnel.config(text="⏹ ยกเลิก", bg="#b91c1c", activebackground="#dc2626")
                if btn_copy_online.winfo_ismapped():
                    btn_copy_online.pack_forget()
            elif state == "error":
                tunnel_lbl.config(text=f"⚠️ โหมดออนไลน์ขัดข้อง: {st.get('error') or 'กำลังลองใหม่'}", fg="#f87171")
                btn_tunnel.config(text="⏹ ปิดลิงก์ออนไลน์", bg="#b91c1c", activebackground="#dc2626")
                if btn_copy_online.winfo_ismapped():
                    btn_copy_online.pack_forget()
            else:
                tunnel_lbl.config(
                    text="☁️ โหมดออนไลน์ (Cloudflare Tunnel): ปิดอยู่ — กดปุ่มขวาเพื่อสร้างลิงก์ให้เครื่องหลักเชื่อมต่อ",
                    fg="#cbd5e1",
                )
                btn_tunnel.config(text="☁️ เปิดลิงก์ออนไลน์", bg="#0284c7", activebackground="#0369a1")
                if btn_copy_online.winfo_ismapped():
                    btn_copy_online.pack_forget()
            ag, _, _ = ctx.controller.get_snapshot()
            ag_state = str((ag or {}).get("state") or "standby")
            st_map = {
                "running": ("● กำลังทำงาน", "#38bdf8"),
                "standby": ("● สแตนด์บายพร้อมรับคำสั่ง", "#34d399"),
                "done": ("✓ สแกนเสร็จสิ้น", "#34d399"),
                "error": ("✕ แจ้งข้อผิดพลาด", "#f87171"),
                "installing": ("⏳ กำลังติดตั้งไลบรารี", "#fbbf24"),
            }
            st_txt, st_fg = st_map.get(ag_state, ("● พร้อมทำงาน", "#e2f3ff"))
            ag_mode = str((ag or {}).get("mode") or "")
            ag_cam = str((ag or {}).get("currentCam") or "")
            ag_spd = (ag or {}).get("currentSpeed") or 1
            ag_spd_prefix = "AI " if (ag or {}).get("speedMode") == "auto" else ""
            ag_done = int((ag or {}).get("doneCams") or 0)
            ag_tot = int((ag or {}).get("totalCams") or 18)
            ag_pct = int(round(float((ag or {}).get("progressPct") or 0)))
            ag_ev = int((ag or {}).get("eventsFound") or 0)
            ag_clip = str((ag or {}).get("clipTime") or "")
            ag_eta = int((ag or {}).get("etaSec") if (ag or {}).get("etaSec") is not None else -1)
            parts = [f"🤖 AI: {st_txt}" + (f" ({ag_mode})" if ag_mode else "")]
            if ag_cam:
                parts.append(ag_cam)
            if ag_state == "running":
                parts.append(f"{ag_spd_prefix}x{ag_spd}")
            parts.append(f"{ag_done}/{ag_tot} กล้อง ({ag_pct}%) · พบ {ag_ev} เคส")
            if ag_clip:
                parts.append(f"คลิป {ag_clip}")
            if ag_state == "running" and ag_eta > 0:
                parts.append(f"เหลือ ~{ag_eta} วิ")
            ai_state_lbl.config(text=" · ".join(parts), fg=st_fg)
            rm = ctx.get_remote_monitor_status()
            ag_msg = str((ag or {}).get("message") or "").strip()
            if rm.get("connected"):
                rm_txt = f"🖥️ เครื่องคอนโทรลหลัก: เชื่อมต่ออยู่ (ซิงก์สด · {rm.get('clientIp') or 'remote'})"
                rm_fg = "#34d399"
            elif rm.get("seenEver"):
                rm_txt = f"🟡 เครื่องคอนโทรลหลัก: ขาดการเชื่อมต่อ ({rm.get('agoSec', 0)} วิ) — เก็บข้อมูลรอซิงก์อัตโนมัติ"
                rm_fg = "#fbbf24"
            else:
                rm_txt = "⚪ เครื่องคอนโทรลหลัก: ยังไม่ได้เชื่อมต่อ — เครื่องกล้องทำงานต่อและเก็บข้อมูลรอซิงก์อัตโนมัติ"
                rm_fg = "#94a3b8"
            if ag_msg:
                rm_txt += f"  |  ▸ {ag_msg[:90]}"
            ai_sync_lbl.config(text=rm_txt, fg=rm_fg)
        except Exception:
            pass
        if schedule_next:
            root.after(1500, poll_tunnel_ui)

    if online_mode:
        ctx.tunnel.start(persist=True)
    poll_tunnel_ui(schedule_next=True)

    # Live AI Status & Control PC Sync Panel (mirrors Control PC status)
    ai_bar = tk.Frame(root, bg="#0f1f33", padx=14, pady=9)
    ai_bar.pack(fill="x", padx=14, pady=(0, 8))

    ai_state_lbl = tk.Label(
        ai_bar,
        text="🤖 สถานะ AI: ● สแตนด์บายพร้อมรับคำสั่ง",
        bg="#0f1f33", fg="#e2f3ff", font=("Segoe UI", 9.5, "bold"), anchor="w", justify="left",
    )
    ai_state_lbl.pack(fill="x")

    ai_sync_lbl = tk.Label(
        ai_bar,
        text="⚪ เครื่องคอนโทรลหลัก: ยังไม่ได้เชื่อมต่อ — เครื่องกล้องทำงานต่อและเก็บข้อมูลรอซิงก์อัตโนมัติ",
        bg="#0f1f33", fg="#94a3b8", font=("Segoe UI", 9), anchor="w", justify="left",
    )
    ai_sync_lbl.pack(fill="x", pady=(3, 0))

    # Log box
    log_box = scrolledtext.ScrolledText(
        root, bg="#050c14", fg="#bae6fd", insertbackground="#ffffff",
        font=("Consolas", 9), relief="flat", padx=10, pady=8,
    )
    log_box.pack(fill="both", expand=True, padx=14, pady=(0, 14))

    append_log(f"[READY] SOC Vision AI Local Edition v{APP_VERSION} เริ่มทำงานแล้ว")
    append_log(f"[WEB]   เปิดหน้าเว็บเครื่องนี้ : {local_url}")
    for u in lan_urls:
        append_log(f"[LAN]   เปิดจากคอมในวง LAN   : {u}")
    append_log(f"[DATA]  ฐานข้อมูล & ภาพหลักฐาน: {ctx.data_dir}")
    append_log("[TIP]   ย่อหน้าต่างนี้ทิ้งไว้ได้เลย — ปิดหน้าต่างนี้จะหยุดเว็บเซิร์ฟเวอร์")

    if not no_browser:
        root.after(700, lambda: webbrowser.open(local_url))

    def on_close():
        try:
            httpd.shutdown()
            httpd.server_close()
            ctx.shutdown()
        except Exception:
            pass
        try:
            root.destroy()
        except Exception:
            pass
        os._exit(0)

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


def run_watchdog(child_args, max_restarts_per_min=5, restart_delay_sec=3.0, runner=None):
    """Lightweight crash-only watchdog: exits cleanly on rc==0 (user close or self-update),
    and auto-restarts only on unexpected crashes (bounded to prevent restart storms).
    """
    run_fn = runner or subprocess.run
    script = os.path.abspath(__file__)
    cmd = [sys.executable, script] + list(child_args or [])
    crash_times = []
    while True:
        res = run_fn(cmd)
        rc = int(getattr(res, "returncode", res) or 0)
        if rc == 0:
            return 0
        now = time.time()
        crash_times = [t for t in crash_times if (now - t) <= 60.0]
        crash_times.append(now)
        if len(crash_times) > max_restarts_per_min:
            return rc
        if restart_delay_sec > 0:
            time.sleep(restart_delay_sec)


def main():
    cfg_port = ConfigManager(BASE_DIR).get_config().get("port", 8088)
    ap = argparse.ArgumentParser(description="SOC Vision AI — Local Edition Launcher")
    ap.add_argument("--port", type=int, default=cfg_port)
    ap.add_argument("--data-dir", default=default_persistent_data_dir(BASE_DIR))
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--online", action="store_true", help="Auto-start Cloudflare Tunnel 1-click online mode")
    ap.add_argument("--watchdog", action="store_true", help="Auto-restart launcher on abnormal crash")
    args = ap.parse_args()

    if args.watchdog:
        child_args = ["--port", str(args.port), "--data-dir", str(args.data_dir)]
        if args.headless:
            child_args.append("--headless")
        if args.no_browser:
            child_args.append("--no-browser")
        if args.online:
            child_args.append("--online")
        sys.exit(run_watchdog(child_args))

    if args.headless:
        from server import main as server_main
        sys.argv = [sys.argv[0], "--port", str(args.port), "--data-dir", args.data_dir]
        if args.no_browser:
            sys.argv.append("--no-browser")
        if args.online:
            sys.argv.append("--online")
        server_main()
        return

    try:
        run_gui(args.port, args.data_dir, no_browser=args.no_browser, online_mode=args.online)
    except Exception as ex:
        print(f"[INFO] Tkinter GUI ไม่พร้อมใช้งาน ({ex}) — สลับไปโหมดคอนโซล...", flush=True)
        from server import main as server_main
        sys.argv = [sys.argv[0], "--port", str(args.port), "--data-dir", args.data_dir]
        if args.no_browser:
            sys.argv.append("--no-browser")
        if args.online:
            sys.argv.append("--online")
        server_main()


if __name__ == "__main__":
    main()
