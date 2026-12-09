import asyncio
import ctypes
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

import mss
import pyatv
from PIL import Image, ImageTk
from pyatv.const import Protocol

# Portable layout:
# Portable/Airplay.py (or Airplay.exe)
# Portable/open-airplay.exe
# Portable/ffmpeg/ffmpeg.exe + ffprobe.exe
# Portable/VirtualDisplay/Dependencies/devcon.exe
# Portable/VirtualDisplay/SignedDrivers/x86/VDD/MttVDD.inf
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
ENGINE_EXE = APP_DIR / "open-airplay.exe"
FFMPEG_DIR = APP_DIR / "ffmpeg"
FFMPEG_EXE = FFMPEG_DIR / "ffmpeg.exe"
FFPROBE_EXE = FFMPEG_DIR / "ffprobe.exe"
VIRTUAL_DIR = APP_DIR / "VirtualDisplay"
DEVCON_EXE = VIRTUAL_DIR / "Dependencies" / "devcon.exe"
DRIVER_INF = VIRTUAL_DIR / "SignedDrivers" / "x86" / "VDD" / "MttVDD.inf"
SCAN_TIMEOUT = 4
PREVIEW_INTERVAL = 1000
BG, PANEL, PANEL2, BORDER = "#080808", "#111111", "#191919", "#292929"
WHITE, MUTED, GREEN, RED = "#F5F5F5", "#858585", "#A8E6B0", "#FF7777"

RESOLUTION_OPTIONS = ("1280x720", "1600x900", "1920x1080", "2560x1440", "3840x2160")


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("DeviceName", ctypes.c_wchar * 32),
        ("DeviceString", ctypes.c_wchar * 128),
        ("StateFlags", ctypes.c_uint32),
        ("DeviceID", ctypes.c_wchar * 128),
        ("DeviceKey", ctypes.c_wchar * 128),
    ]


class POINTL(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class DEVMODE_UNION1(ctypes.Union):
    _fields_ = [
        ("display", ctypes.c_byte * 16),
        ("dmDisplayFlags", ctypes.c_uint32),
        ("dmNup", ctypes.c_uint32),
    ]


class DEVMODE_UNION2(ctypes.Union):
    _fields_ = [("dmDisplayFlags", ctypes.c_uint32), ("dmNup", ctypes.c_uint32)]


class DEVMODEW(ctypes.Structure):
    _anonymous_ = ("u1", "u2")
    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", ctypes.c_uint16),
        ("dmDriverVersion", ctypes.c_uint16),
        ("dmSize", ctypes.c_uint16),
        ("dmDriverExtra", ctypes.c_uint16),
        ("dmFields", ctypes.c_uint32),
        ("u1", DEVMODE_UNION1),
        ("dmColor", ctypes.c_int16),
        ("dmDuplex", ctypes.c_int16),
        ("dmYResolution", ctypes.c_int16),
        ("dmTTOption", ctypes.c_int16),
        ("dmCollate", ctypes.c_int16),
        ("dmFormName", ctypes.c_wchar * 32),
        ("dmLogPixels", ctypes.c_uint16),
        ("dmBitsPerPel", ctypes.c_uint32),
        ("dmPelsWidth", ctypes.c_uint32),
        ("dmPelsHeight", ctypes.c_uint32),
        ("u2", DEVMODE_UNION2),
        ("dmDisplayFrequency", ctypes.c_uint32),
        ("dmICMMethod", ctypes.c_uint32),
        ("dmICMIntent", ctypes.c_uint32),
        ("dmMediaType", ctypes.c_uint32),
        ("dmDitherType", ctypes.c_uint32),
        ("dmReserved1", ctypes.c_uint32),
        ("dmReserved2", ctypes.c_uint32),
        ("dmPanningWidth", ctypes.c_uint32),
        ("dmPanningHeight", ctypes.c_uint32),
    ]


DM_PELSWIDTH = 0x00080000
DM_PELSHEIGHT = 0x00100000
ENUM_CURRENT_SETTINGS = -1
CDS_UPDATEREGISTRY = 0x00000001
CDS_FULLSCREEN = 0x00000004
DISP_CHANGE_SUCCESSFUL = 0


def ensure_admin():
    """Restart the application elevated once; canceling UAC exits cleanly."""
    if os.name != "nt":
        return True
    try:
        if ctypes.windll.shell32.IsUserAnAdmin():
            return True
    except Exception:
        pass
    if getattr(sys, "frozen", False):
        params = subprocess.list2cmdline(sys.argv[1:])
    else:
        params = subprocess.list2cmdline([str(Path(__file__).resolve()), *sys.argv[1:]])
    result = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, str(APP_DIR), 1)
    if result <= 32:
        return False
    return False  # The elevated copy is starting; this unelevated copy must exit.


def relaunch_without_console():
    if os.name != "nt" or os.environ.get("AIRPLAY_NO_CONSOLE") == "1" or Path(sys.executable).name.lower() == "pythonw.exe":
        return
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        return
    env = os.environ.copy(); env["AIRPLAY_NO_CONSOLE"] = "1"
    flags = getattr(subprocess, "DETACHED_PROCESS", 0x08) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    subprocess.Popen([str(pythonw), str(Path(__file__).resolve())], cwd=str(APP_DIR), env=env,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, creationflags=flags)
    os._exit(0)


class AirPlayApp:
    def __init__(self, root):
        self.root = root
        root.title("AirPlay Desktop"); root.geometry("1180x740"); root.minsize(1000, 650); root.configure(bg=BG)
        self.events = queue.Queue(); self.devices = []; self.selected_device = None
        self.scanning = False; self.scan_generation = 0; self.mirroring = False; self.stop_requested = False
        self.engine_process = None; self.process_lock = threading.Lock(); self.monitors = []; self.monitor_index = 0
        self.preview_image = None; self.virtual_busy = False; self.virtual_created_this_session = False
        self.build_ui(); self.refresh_monitors(); self.refresh_devices()
        # Detect MttVDD leftovers at every launch, including devices left by a crash.
        self.root.after(250, self.refresh_virtual_status)
        root.after(100, self.process_events); root.after(PREVIEW_INTERVAL, self.update_preview)
        root.protocol("WM_DELETE_WINDOW", self.close)

    def label(self, parent, text, size=10, color=WHITE, bold=False, bg=PANEL):
        return tk.Label(parent, text=text, bg=bg, fg=color, font=("Segoe UI", size, "bold" if bold else "normal"))

    def panel(self, parent):
        return tk.Frame(parent, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)

    def button(self, parent, text, command, primary=False):
        return tk.Button(parent, text=text, command=command, bg=WHITE if primary else PANEL2,
                         fg="#080808" if primary else WHITE, activebackground="#D0D0D0" if primary else "#333333",
                         activeforeground="#080808" if primary else WHITE, relief="flat", bd=0, cursor="hand2",
                         font=("Segoe UI", 9, "bold"), padx=13, pady=8)

    def log(self, message):
        if not hasattr(self, "log_box") or not self.log_box.winfo_exists(): return
        self.log_box.configure(state="normal"); self.log_box.insert("end", f"[{datetime.now():%H:%M:%S}] {message}\n")
        self.log_box.see("end"); self.log_box.configure(state="disabled")

    def set_status(self, text, color=WHITE): self.status_label.configure(text=f"● {text}", fg=color)

    def build_ui(self):
        outer = tk.Frame(self.root, bg=BG); outer.pack(fill="both", expand=True, padx=18, pady=14)
        header = tk.Frame(outer, bg=BG); header.pack(fill="x", pady=(0, 12))
        title = tk.Frame(header, bg=BG); title.pack(side="left")
        self.label(title, "AIRPLAY", 23, WHITE, True, BG).pack(anchor="w")
        self.label(title, "WIRELESS DESKTOP STREAMING", 9, MUTED, True, BG).pack(anchor="w")
        self.status_label = tk.Label(header, text="● READY", bg=PANEL2, fg=GREEN, font=("Segoe UI", 9, "bold"), padx=15, pady=9)
        self.status_label.pack(side="right", pady=4)
        style = ttk.Style(); style.theme_use("default"); style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background=PANEL2, foreground=WHITE, padding=(18, 9), font=("Segoe UI", 9, "bold"))
        style.map("TNotebook.Tab", background=[("selected", "#333333")], foreground=[("selected", WHITE)])
        self.notebook = ttk.Notebook(outer); self.notebook.pack(fill="both", expand=True)
        self.main_tab = tk.Frame(self.notebook, bg=BG); self.virtual_tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(self.main_tab, text="AirPlay"); self.notebook.add(self.virtual_tab, text="Virtual Monitor Manager")
        self.build_main_tab(); self.build_virtual_tab()

    def build_main_tab(self):
        page = tk.Frame(self.main_tab, bg=BG); page.pack(fill="both", expand=True, padx=10, pady=10)
        columns = tk.Frame(page, bg=BG); columns.pack(fill="both", expand=True)
        columns.grid_columnconfigure(0, weight=3); columns.grid_columnconfigure(1, weight=2); columns.grid_rowconfigure(0, weight=1)
        left = tk.Frame(columns, bg=BG); left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        right = tk.Frame(columns, bg=BG); right.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        mp = self.panel(left); mp.pack(fill="x")
        mh = tk.Frame(mp, bg=PANEL); mh.pack(fill="x", padx=14, pady=11)
        self.label(mh, "Monitor Preview", 12, WHITE, True).pack(side="left")
        self.monitor_count_label = self.label(mh, "DETECTING", 8, MUTED, True); self.monitor_count_label.pack(side="right")
        self.preview_frame = tk.Frame(mp, bg="#050505", highlightbackground=BORDER, highlightthickness=1, width=440, height=220)
        self.preview_frame.pack(anchor="center", padx=14, pady=(0, 10)); self.preview_frame.pack_propagate(False)
        self.preview_label = tk.Label(self.preview_frame, text="Detecting displays...", bg="#050505", fg=MUTED, font=("Segoe UI", 10)); self.preview_label.pack(fill="both", expand=True)
        controls = tk.Frame(mp, bg=PANEL); controls.pack(fill="x", padx=14, pady=(0, 12))
        self.label(controls, "STREAM DISPLAY", 8, MUTED, True).pack(side="left", padx=(0, 10))
        self.monitor_var = tk.StringVar()
        self.monitor_combo = ttk.Combobox(controls, textvariable=self.monitor_var, state="readonly", width=35)
        self.monitor_combo.pack(side="left", fill="x", expand=True); self.monitor_combo.bind("<<ComboboxSelected>>", self.on_monitor_selected)
        self.button(controls, "↻", self.refresh_monitors).pack(side="right", padx=(8, 0))
        self.button(controls, "Manage", lambda: self.notebook.select(self.virtual_tab)).pack(side="right")
        rp = self.panel(right); rp.pack(fill="both", expand=True)
        rh = tk.Frame(rp, bg=PANEL); rh.pack(fill="x", padx=14, pady=11)
        self.label(rh, "Available AirPlay TVs", 12, WHITE, True).pack(side="left")
        self.device_count_label = self.label(rh, "0 DEVICES", 8, MUTED, True); self.device_count_label.pack(side="right")
        lf = tk.Frame(rp, bg=PANEL2, highlightbackground=BORDER, highlightthickness=1); lf.pack(fill="both", expand=True, padx=14, pady=(0, 10))
        self.device_list = tk.Listbox(lf, bg=PANEL2, fg=WHITE, selectbackground="#3A3A3A", selectforeground=WHITE,
                                      activestyle="none", relief="flat", bd=0, highlightthickness=0, font=("Segoe UI", 10))
        self.device_list.pack(fill="both", expand=True, padx=8, pady=8); self.device_list.bind("<<ListboxSelect>>", self.on_device_selected)
        rc = tk.Frame(rp, bg=PANEL); rc.pack(fill="x", padx=14, pady=(0, 12))
        self.refresh_button = self.button(rc, "↻ Refresh TVs", self.refresh_devices); self.refresh_button.pack(side="left")
        self.search_label = self.label(rc, "Discovery ready", 8, MUTED); self.search_label.pack(side="right", pady=7)
        selected = tk.Frame(page, bg=PANEL2, highlightbackground=BORDER, highlightthickness=1); selected.pack(fill="x", pady=(10, 8))
        self.selected_var = tk.StringVar(value="No receiver selected")
        si = tk.Frame(selected, bg=PANEL2); si.pack(fill="x", padx=14, pady=9)
        self.label(si, "RECEIVER", 8, MUTED, True, PANEL2).pack(side="left")
        tk.Label(si, textvariable=self.selected_var, bg=PANEL2, fg=WHITE, font=("Segoe UI", 9, "bold")).pack(side="left", padx=12)
        actions = tk.Frame(page, bg=BG); actions.pack(fill="x", pady=(0, 8))
        self.start_button = self.button(actions, "▶  START STREAM", self.start_mirroring, True); self.start_button.pack(side="left", fill="x", expand=True)
        self.stop_button = self.button(actions, "■  STOP", self.stop_mirroring); self.stop_button.pack(side="left", padx=(10, 0))
        ap = self.panel(page); ap.pack(fill="both", expand=True)
        ah = tk.Frame(ap, bg=PANEL); ah.pack(fill="x", padx=12, pady=(8, 4))
        self.label(ah, "ACTIVITY LOG", 8, MUTED, True).pack(side="left")
        logframe = tk.Frame(ap, bg="#090909"); logframe.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        sb = tk.Scrollbar(logframe); sb.pack(side="right", fill="y")
        self.log_box = tk.Text(logframe, height=7, bg="#090909", fg="#BBBBBB", insertbackground=WHITE, relief="flat", bd=0,
                               highlightthickness=0, font=("Consolas", 9), wrap="word", state="disabled", yscrollcommand=sb.set)
        self.log_box.pack(side="left", fill="both", expand=True, padx=7, pady=7); sb.configure(command=self.log_box.yview)
        self.log("AirPlay initialized. Select a display and receiver, then start streaming.")

    def build_virtual_tab(self):
        page = tk.Frame(self.virtual_tab, bg=BG); page.pack(fill="both", expand=True, padx=18, pady=18)
        intro = self.panel(page); intro.pack(fill="x", pady=(0, 12))
        self.label(intro, "Windows Virtual Monitor", 14, WHITE, True).pack(anchor="w", padx=16, pady=(14, 5))
        self.label(intro, "Manage MttVDD virtual display devices. Existing devices are detected whenever the app launches.", 9, MUTED).pack(anchor="w", padx=16, pady=(0, 14))

        paths = self.panel(page); paths.pack(fill="x", pady=(0, 12))
        self.label(paths, "PORTABLE DRIVER FILES", 9, MUTED, True).pack(anchor="w", padx=14, pady=(12, 6))
        self.driver_status = self.label(paths, "Checking driver files...", 9, WHITE); self.driver_status.pack(anchor="w", padx=14, pady=(0, 12))

        row = tk.Frame(page, bg=BG); row.pack(fill="x", pady=(0, 12))
        self.create_virtual_button = self.button(row, "＋  CREATE VIRTUAL MONITOR", self.create_virtual_monitor, True); self.create_virtual_button.pack(side="left")
        self.button(row, "↻  REFRESH LIST", self.refresh_virtual_status).pack(side="left", padx=8)
        self.button(row, "OPEN DISPLAY SETTINGS", self.open_display_settings).pack(side="left")
        self.remove_virtual_button = self.button(row, "REMOVE VIRTUAL DEVICES", self.remove_virtual_monitor); self.remove_virtual_button.pack(side="right")

        resolution_row = tk.Frame(page, bg=BG); resolution_row.pack(fill="x", pady=(0, 12))
        self.label(resolution_row, "VIRTUAL MONITOR RESOLUTION", 8, MUTED, True, BG).pack(side="left", padx=(0, 10))
        self.resolution_var = tk.StringVar(value="1920x1080")
        self.resolution_combo = ttk.Combobox(resolution_row, textvariable=self.resolution_var, state="readonly", width=14, values=RESOLUTION_OPTIONS)
        self.resolution_combo.pack(side="left")
        self.button(resolution_row, "APPLY RESOLUTION", self.apply_selected_resolution).pack(side="left", padx=8)

        inventory = self.panel(page); inventory.pack(fill="both", expand=True, pady=(0, 12))
        inv_header = tk.Frame(inventory, bg=PANEL); inv_header.pack(fill="x", padx=14, pady=(11, 7))
        self.label(inv_header, "CURRENT MttVDD VIRTUAL DEVICES", 9, MUTED, True).pack(side="left")
        self.virtual_count_label = self.label(inv_header, "SCANNING", 8, MUTED, True); self.virtual_count_label.pack(side="right")
        list_frame = tk.Frame(inventory, bg=PANEL2, highlightbackground=BORDER, highlightthickness=1)
        list_frame.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        self.virtual_device_list = tk.Listbox(list_frame, bg=PANEL2, fg=WHITE, selectbackground="#3A3A3A", selectforeground=WHITE,
                                              activestyle="none", relief="flat", bd=0, highlightthickness=0,
                                              font=("Consolas", 9), height=8)
        self.virtual_device_list.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        vscroll = tk.Scrollbar(list_frame, command=self.virtual_device_list.yview); vscroll.pack(side="right", fill="y", padx=(0, 8), pady=8)
        self.virtual_device_list.configure(yscrollcommand=vscroll.set)

        status = self.panel(page); status.pack(fill="x")
        self.virtual_status_label = self.label(status, "Checking for existing virtual monitor devices...", 9, WHITE)
        self.virtual_status_label.pack(anchor="w", padx=14, pady=12)

    # ---------------- Display enumeration and preview ----------------
    def refresh_monitors(self, select_new=False, previous_signatures=None):
        try:
            with mss.mss() as s: detected = s.monitors[1:]
            old = self.monitor_index
            old_signature = None
            if 0 <= old < len(self.monitors):
                m = self.monitors[old]
                old_signature = (m["left"], m["top"], m["width"], m["height"])
            self.monitors = [{"left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"]} for m in detected]
            if not self.monitors:
                self.monitor_combo["values"] = []; self.monitor_var.set(""); self.monitor_info_text = "No displays detected"
                self.monitor_count_label.configure(text="0 DISPLAYS"); self.preview_label.configure(image="", text="No displays detected"); return
            signatures = [(m["left"], m["top"], m["width"], m["height"]) for m in self.monitors]
            if select_new and previous_signatures is not None:
                new_indices = [i for i, sig in enumerate(signatures) if sig not in previous_signatures]
                self.monitor_index = new_indices[-1] if new_indices else min(old, len(self.monitors)-1)
            elif old_signature in signatures:
                self.monitor_index = signatures.index(old_signature)
            else:
                self.monitor_index = min(old, len(self.monitors)-1)
            values = [f"Display {i+1} — {m['width']} × {m['height']}  ({m['left']}, {m['top']})" for i, m in enumerate(self.monitors)]
            self.monitor_combo["values"] = values; self.monitor_var.set(values[self.monitor_index])
            self.monitor_count_label.configure(text=f"{len(self.monitors)} DISPLAYS")
            self.log(f"Detected {len(self.monitors)} Windows display(s).")
            self.show_preview()
        except Exception as e: self.log(f"Display detection error: {e}")

    def refresh_monitors_after_creation(self, attempt=0):
        """Wait for Windows/MSS to enumerate the new display, then select it."""
        previous = getattr(self, "pre_create_monitor_signatures", set())
        before_count = len(previous)
        self.refresh_monitors(select_new=True, previous_signatures=previous)
        current_signatures = {(m["left"], m["top"], m["width"], m["height"]) for m in self.monitors}
        new_count = len(current_signatures - previous)
        if new_count:
            self.log("Monitor list refreshed; the newly created virtual display is selected.")
            self.pre_create_monitor_signatures = set()
            return
        if attempt < 10:
            self.root.after(1000, lambda: self.refresh_monitors_after_creation(attempt + 1))
        else:
            self.log("Windows has not exposed a new monitor to MSS yet. Use Refresh to check again.")

    def on_monitor_selected(self, _event=None):
        idx = self.monitor_combo.current()
        if 0 <= idx < len(self.monitors): self.monitor_index = idx; self.show_preview()

    def show_preview(self):
        if not self.monitors: return
        try:
            m = self.monitors[self.monitor_index]
            with mss.mss() as s: shot = s.grab(m)
            image = Image.frombytes("RGB", shot.size, shot.rgb); image.thumbnail((420, 200), Image.Resampling.LANCZOS)
            self.preview_image = ImageTk.PhotoImage(image); self.preview_label.configure(image=self.preview_image, text="")
        except Exception as e: self.preview_label.configure(image="", text=f"Preview unavailable: {e}")

    def update_preview(self):
        if not self.root.winfo_exists(): return
        if not self.mirroring: self.show_preview()
        self.root.after(PREVIEW_INTERVAL, self.update_preview)

    # ---------------- Virtual display manager ----------------
    def virtual_files_ok(self):
        missing = [str(p) for p in (DEVCON_EXE, DRIVER_INF) if not p.is_file()]
        if missing:
            raise FileNotFoundError("Required portable virtual display files are missing:\n\n" + "\n".join(missing))

    def run_elevated(self, executable, args):
        """Run one process elevated and wait for its real exit code."""
        if os.name != "nt":
            raise RuntimeError("Windows is required.")
        import ctypes.wintypes as wt

        class SHELLEXECUTEINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wt.HWND),
                ("lpVerb", wt.LPCWSTR), ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR),
                ("lpDirectory", wt.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wt.HINSTANCE),
                ("lpIDList", ctypes.c_void_p), ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HKEY),
                ("dwHotKey", wt.DWORD), ("hIconOrMonitor", wt.HANDLE), ("hProcess", wt.HANDLE),
            ]

        params = subprocess.list2cmdline([str(a) for a in args])
        info = SHELLEXECUTEINFO()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
        info.lpVerb = "runas"
        info.lpFile = str(executable)
        info.lpParameters = params
        info.lpDirectory = str(APP_DIR)
        info.nShow = 0
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFO)]
        shell32.ShellExecuteExW.restype = ctypes.c_int
        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            err = ctypes.get_last_error()
            if err == 1223:
                raise RuntimeError("Administrator permission was cancelled.")
            raise ctypes.WinError(err)
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
            kernel32.WaitForSingleObject.restype = wt.DWORD
            kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [wt.HANDLE]
            kernel32.CloseHandle.restype = ctypes.c_int
            kernel32.WaitForSingleObject(info.hProcess, 0xFFFFFFFF)
            exit_code = wt.DWORD()
            if not kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code)):
                raise ctypes.WinError(ctypes.get_last_error())
            if exit_code.value != 0:
                raise RuntimeError(f"Elevated command failed with exit code {exit_code.value}: {executable} {params}")
        finally:
            kernel32.CloseHandle(info.hProcess)

    @staticmethod
    def ps_quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    def send_vdd_command(self, command):
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel32.CreateFileW
        create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        create.restype = ctypes.c_void_p
        handle = create(r"\\.\pipe\MTTVirtualDisplayPipe", 0x40000000, 0, None, 3, 0, None)
        invalid = ctypes.c_void_p(-1).value
        if handle == invalid:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            data = (command + "\n").encode("ascii"); written = ctypes.c_uint32()
            kernel32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
            kernel32.WriteFile.restype = ctypes.c_int
            buffer = ctypes.create_string_buffer(data)
            if not kernel32.WriteFile(ctypes.c_void_p(handle), buffer, len(data), ctypes.byref(written), None):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))

    def query_virtual_inventory(self):
        'Find MttVDD root nodes and the exact display adapter created by it.'
        if os.name != "nt":
            return {"devices": []}
        ps = r'''
$ErrorActionPreference = 'Stop'
Import-Module PnpDevice -ErrorAction SilentlyContinue
$all = @(Get-PnpDevice -PresentOnly:$false -ErrorAction SilentlyContinue)
$devices = @()
foreach ($dev in $all) {
    $id = [string]$dev.InstanceId
    $name = [string]$dev.FriendlyName
    if (-not $id) { continue }
    $isRoot = $id -match '(?i)^ROOT\\MTTVDD(?:\\|$)'
    $isAdapter = ($name -ceq 'Virtual Display Driver')
    if ($isRoot -or $isAdapter) {
        $parent = ''
        try {
            $prop = Get-PnpDeviceProperty -InstanceId $id -KeyName 'DEVPKEY_Device_Parent' -ErrorAction Stop
            if ($prop -and $prop.Data) { $parent = [string]$prop.Data }
        } catch {}
        $devices += [pscustomobject]@{ FriendlyName=$name; InstanceId=$id; Class=[string]$dev.Class; Status=[string]$dev.Status; Parent=$parent }
    }
}
$devices = @($devices | Sort-Object InstanceId -Unique)
[pscustomobject]@{ devices = $devices } | ConvertTo-Json -Depth 4 -Compress
'''
        result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "Could not query Windows Plug and Play devices.")
        output = result.stdout.strip()
        if not output:
            return {"devices": []}
        import json
        data = json.loads(output)
        devices = data.get("devices") or []
        if isinstance(devices, dict): devices = [devices]
        return {"devices": devices}

    def remove_all_mttvdd_components_elevated(self):
        'Remove MttVDD root and its exact display adapter, without touching other displays or INF packages.'
        cleanup_ps = r'''
$ErrorActionPreference = 'Stop'
Import-Module PnpDevice -ErrorAction SilentlyContinue
$removed = @()
for ($pass = 0; $pass -lt 3; $pass++) {
    $all = @(Get-PnpDevice -PresentOnly:$false -ErrorAction SilentlyContinue)
    $targets = @($all | Where-Object {
        $id = [string]$_.InstanceId
        $name = [string]$_.FriendlyName
        ($id -match '(?i)^ROOT\\MTTVDD(?:\\|$)') -or ($name -ceq 'Virtual Display Driver')
    } | ForEach-Object { [string]$_.InstanceId } | Sort-Object -Unique)
    if ($targets.Count -eq 0) { break }
    foreach ($id in $targets) {
        Write-Output "Removing MttVDD device tree: $id"
        & pnputil.exe /remove-device "$id" /subtree
        $code = $LASTEXITCODE
        if ($code -ne 0) {
            # Some Windows builds reject /subtree for a leaf adapter; retry without it.
            & pnputil.exe /remove-device "$id"
            $code = $LASTEXITCODE
        }
        if ($code -ne 0) { throw "pnputil could not remove '$id' (exit code $code)." }
        $removed += $id
    }
    Start-Sleep -Seconds 2
}
$remaining = @(Get-PnpDevice -PresentOnly:$false -ErrorAction SilentlyContinue | Where-Object {
    ([string]$_.InstanceId) -match '(?i)^ROOT\\MTTVDD(?:\\|$)' -or ([string]$_.FriendlyName) -ceq 'Virtual Display Driver'
})
if ($remaining.Count -gt 0) {
    $ids = ($remaining | ForEach-Object { [string]$_.InstanceId }) -join ', '
    throw "MttVDD device(s) remain after removal: $ids"
}
Write-Output ("Verified removal of {0} MttVDD PnP device instance(s)." -f $removed.Count)
# Deliberately do not delete any oem*.inf driver package.
'''
        encoded = __import__('base64').b64encode(cleanup_ps.encode('utf-16le')).decode('ascii')
        self.run_elevated("powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded])

    def find_virtual_display_name(self):
        'Return the Windows display name for the adapter whose string is exactly Virtual Display Driver.'
        if os.name != "nt":
            raise RuntimeError("Windows display APIs are only available on Windows.")
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum = user32.EnumDisplayDevicesW
        enum.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(DISPLAY_DEVICEW), ctypes.c_uint32]
        enum.restype = ctypes.c_int
        index = 0
        while True:
            dev = DISPLAY_DEVICEW(); dev.cb = ctypes.sizeof(DISPLAY_DEVICEW)
            if not enum(None, index, ctypes.byref(dev), 0):
                break
            if dev.DeviceString == "Virtual Display Driver":
                return dev.DeviceName
            index += 1
        raise RuntimeError("Windows has not enumerated the Virtual Display Driver adapter yet.")

    def set_virtual_resolution(self, resolution):
        'Apply a supported mode to the MttVDD adapter using ChangeDisplaySettingsExW.'
        try:
            width, height = (int(v) for v in resolution.lower().split("x", 1))
        except Exception:
            raise ValueError("Choose a resolution such as 1920x1080.")
        device_name = self.find_virtual_display_name()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_mode = user32.EnumDisplaySettingsW
        enum_mode.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(DEVMODEW)]
        enum_mode.restype = ctypes.c_int
        change = user32.ChangeDisplaySettingsExW
        change.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(DEVMODEW), ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
        change.restype = ctypes.c_long

        supported = None
        mode_index = 0
        while True:
            mode = DEVMODEW(); mode.dmSize = ctypes.sizeof(DEVMODEW)
            if not enum_mode(device_name, mode_index, ctypes.byref(mode)):
                break
            if mode.dmPelsWidth == width and mode.dmPelsHeight == height:
                supported = mode
                break
            mode_index += 1
        if supported is None:
            available = []
            for i in range(min(mode_index, 80)):
                mode = DEVMODEW(); mode.dmSize = ctypes.sizeof(DEVMODEW)
                if enum_mode(device_name, i, ctypes.byref(mode)):
                    item = f"{mode.dmPelsWidth}x{mode.dmPelsHeight}"
                    if item not in available: available.append(item)
            raise RuntimeError(f"MttVDD does not currently advertise {width}x{height}. Available modes: {', '.join(available) or 'none reported'}. The driver must expose this mode before Windows can apply it.")

        supported.dmSize = ctypes.sizeof(DEVMODEW)
        supported.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT
        supported.dmPelsWidth = width
        supported.dmPelsHeight = height
        result = change(device_name, ctypes.byref(supported), None, CDS_UPDATEREGISTRY | CDS_FULLSCREEN, None)
        if result != DISP_CHANGE_SUCCESSFUL:
            meanings = { -1: "display driver rejected the settings", -2: "graphics mode is not supported", -3: "Windows could not apply the mode", -4: "settings could not be saved", -5: "settings could not be written to the registry", -6: "invalid display flags" }
            raise RuntimeError(f"Windows failed to apply {width}x{height}: {meanings.get(result, 'ChangeDisplaySettingsEx returned ' + str(result))}.")
        return device_name

    def apply_selected_resolution(self):
        resolution = self.resolution_var.get().strip()
        if not resolution:
            return
        self.log(f"Applying virtual monitor resolution {resolution}...")
        self.set_virtual_busy(True)
        threading.Thread(target=self.resolution_worker, args=(resolution,), daemon=True).start()

    def resolution_worker(self, resolution):
        try:
            device = None
            last_error = None
            for attempt in range(8):
                try:
                    device = self.set_virtual_resolution(resolution)
                    break
                except Exception as exc:
                    last_error = exc
                    time.sleep(1)
            if device:
                self.events.put(("log", f"Applied {resolution} to {device}."))
                self.events.put(("resolution_done", f"Virtual monitor resolution set to {resolution}."))
            else:
                raise RuntimeError(str(last_error))
        except Exception as exc:
            self.events.put(("resolution_error", str(exc)))

    def open_display_settings(self):
        try:
            os.startfile("ms-settings:display")
        except Exception as e:
            messagebox.showerror("Display Settings", f"Could not open Windows Display Settings:\n\n{e}", parent=self.root)

    def set_virtual_busy(self, busy):
        self.virtual_busy = busy
        state = "disabled" if busy else "normal"
        self.create_virtual_button.configure(state=state)
        self.remove_virtual_button.configure(state=state)

    def refresh_virtual_status(self):
        if not hasattr(self, "driver_status"):
            return
        missing = [p.name for p in (DEVCON_EXE, DRIVER_INF) if not p.is_file()]
        self.driver_status.configure(
            text="Missing: " + ", ".join(missing) if missing else f"Found DevCon and MttVDD INF in {VIRTUAL_DIR}",
            fg=RED if missing else GREEN
        )
        self.virtual_count_label.configure(text="SCANNING...")
        self.virtual_status_label.configure(text="Scanning Windows for actual MttVDD Plug-and-Play devices...")
        threading.Thread(target=self.virtual_inventory_worker, daemon=True).start()

    def virtual_inventory_worker(self):
        try:
            inventory = self.query_virtual_inventory()
            self.events.put(("virtual_inventory", inventory))
        except Exception as e:
            self.events.put(("virtual_inventory_error", str(e)))

    def display_virtual_inventory(self, inventory):
        devices = inventory.get("devices", [])
        self.virtual_device_list.delete(0, "end")
        for device in devices:
            name = device.get("FriendlyName") or device.get("Class") or "MttVDD device"
            instance = device.get("InstanceId") or "Unknown device instance"
            status = device.get("Status") or "Unknown status"
            self.virtual_device_list.insert("end", f"{name}  |  {status}  |  {instance}")
            parent = device.get("Parent")
            if parent: self.virtual_device_list.insert("end", f"    Parent: {parent}")
        self.virtual_count_label.configure(text=f"{len(devices)} DEVICE{'S' if len(devices) != 1 else ''}")
        if devices:
            self.virtual_status_label.configure(text=f"Found {len(devices)} actual MttVDD device instance(s). Installed driver packages are kept separately.", fg=RED)
            self.log(f"Virtual-device scan found {len(devices)} actual MttVDD PnP device(s).")
        else:
            self.virtual_device_list.insert("end", "No MttVDD virtual monitor devices detected.")
            self.virtual_status_label.configure(text="No MttVDD device instances detected. Any installed MttVDD driver package is retained for future creation.", fg=GREEN)

    def create_virtual_monitor(self):
        if self.virtual_busy:
            return
        try:
            self.virtual_files_ok()
        except Exception as e:
            messagebox.showerror("Virtual display files missing", str(e), parent=self.root)
            return
        self.pre_create_monitor_signatures = {(m["left"], m["top"], m["width"], m["height"]) for m in self.monitors}
        self.pending_virtual_resolution = self.resolution_var.get().strip() or "1920x1080"
        self.set_virtual_busy(True)
        self.virtual_status_label.configure(text="Requesting administrator permission...")
        threading.Thread(target=self.virtual_create_worker, daemon=True).start()

    def mttvdd_driver_package_is_staged(self):
        """Check Driver Store metadata without treating packages as devices."""
        result = subprocess.run(["pnputil.exe", "/enum-drivers"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=20)
        if result.returncode != 0: return False
        return bool(re.search(r"(?im)^\s*Original Name\s*:\s*MttVDD\.inf\s*$", result.stdout))

    def virtual_create_worker(self):
        try:
            self.events.put(("log", f"Using DevCon: {DEVCON_EXE}"))
            self.events.put(("log", f"Using driver INF: {DRIVER_INF}"))
            # Stage the driver once, only when it is not already in the Driver Store.
            if not self.mttvdd_driver_package_is_staged():
                self.events.put(("log", "MttVDD driver package not found; staging it now."))
                self.run_elevated("pnputil.exe", ["/add-driver", DRIVER_INF, "/install"])
            else:
                self.events.put(("log", "MttVDD driver package already staged; keeping the existing package."))
            self.run_elevated(DEVCON_EXE, ["install", DRIVER_INF, r"Root\MttVDD"])
            self.virtual_created_this_session = True
            self.events.put(("log", "MttVDD device installation command completed."))
            time.sleep(2)
            self.send_vdd_command("SETDISPLAYCOUNT 1")
            self.events.put(("log", "Requested one virtual display from MttVDD."))
            time.sleep(3)
            resolution = getattr(self, "pending_virtual_resolution", "1920x1080")
            # The adapter and its display mode can appear a few seconds after DevCon returns.
            last_resolution_error = None
            for attempt in range(10):
                try:
                    device_name = self.set_virtual_resolution(resolution)
                    self.events.put(("log", f"Applied virtual display resolution {resolution} to {device_name}."))
                    last_resolution_error = None
                    break
                except Exception as exc:
                    last_resolution_error = exc
                    time.sleep(1)
            if last_resolution_error:
                self.events.put(("log", f"Resolution was not applied: {last_resolution_error}"))
            self.events.put(("virtual_done", "Virtual monitor creation completed.", "created", str(last_resolution_error) if last_resolution_error else ""))
        except Exception as e:
            self.events.put(("virtual_error", str(e)))

    def remove_virtual_monitor(self):
        if self.virtual_busy: return
        if not messagebox.askyesno("Remove MttVDD virtual devices",
            "Remove the MttVDD virtual monitor device and its child display devices? The installed oem*.inf driver package will remain in the Driver Store so you can create a monitor again later.",
            parent=self.root): return
        self.set_virtual_busy(True)
        self.virtual_status_label.configure(text="Removing MttVDD device instances and child displays...")
        threading.Thread(target=self.virtual_remove_worker, daemon=True).start()

    def virtual_remove_worker(self):
        try:
            try:
                self.send_vdd_command("SETDISPLAYCOUNT 0")
                self.events.put(("log", "Disabled the MttVDD virtual display."))
            except Exception as e:
                self.events.put(("log", f"Display-count command unavailable; continuing with PnP removal: {e}"))
            self.remove_all_mttvdd_components_elevated()
            self.virtual_created_this_session = False
            time.sleep(2)
            remaining = self.query_virtual_inventory()
            if remaining["devices"]:
                ids = ", ".join(d.get("InstanceId", "unknown") for d in remaining["devices"])
                raise RuntimeError(f"Windows still reports {len(remaining['devices'])} MttVDD device(s): {ids}.")
            self.events.put(("virtual_done", "All detected MttVDD device instances and child displays were removed. Driver Store packages were retained."))
        except Exception as e:
            self.events.put(("virtual_error", str(e)))

    # ---------------- Queue/event handling ----------------
    def process_events(self):
        try:
            while True:
                ev = self.events.get_nowait(); kind = ev[0]
                if kind == "log": self.log(ev[1])
                elif kind == "status": self.set_status(ev[1], ev[2])
                elif kind == "devices": self.handle_devices(ev[1], ev[2])
                elif kind == "scan_finished":
                    if ev[1] == self.scan_generation: self.scanning = False; self.refresh_button.configure(state="normal", text="↻ Refresh TVs")
                elif kind == "engine_started": self.mirroring = True; self.start_button.configure(state="disabled", text="STREAMING...")
                elif kind == "engine_finished": self.mirroring = False; self.start_button.configure(state="normal", text="▶  START STREAM"); self.set_status("READY", GREEN); self.log("Stream stopped."); self.stop_requested = False
                elif kind == "engine_error": self.mirroring = False; self.start_button.configure(state="normal", text="▶  START STREAM"); self.set_status("ERROR", RED if not self.stop_requested else GREEN); self.stop_requested = False
                elif kind == "pin_request":
                    req = ev[1]; pin = None
                    try:
                        self.root.lift(); self.root.attributes("-topmost", True); self.root.after(500, lambda: self.root.attributes("-topmost", False))
                    except tk.TclError: pass
                    while True:
                        pin = simpledialog.askstring("AirPlay Pairing", "Enter the PIN displayed on your TV:", parent=self.root)
                        if pin is None: break
                        pin = pin.strip()
                        if pin.isdigit() and 4 <= len(pin) <= 8: break
                        messagebox.showwarning("Invalid PIN", "Enter the numeric PIN shown on your TV (4–8 digits).", parent=self.root)
                    req["value"] = pin; req["event"].set()
                elif kind == "virtual_inventory":
                    self.display_virtual_inventory(ev[1])
                elif kind == "virtual_inventory_error":
                    self.virtual_count_label.configure(text="SCAN FAILED")
                    self.virtual_status_label.configure(text="Could not inspect Windows PnP devices: " + ev[1], fg=RED)
                    self.log("Virtual monitor inventory error: " + ev[1])
                elif kind == "virtual_done":
                    self.set_virtual_busy(False)
                    self.virtual_status_label.configure(text=ev[1]); self.log(ev[1])
                    if len(ev) > 2 and ev[2] == "created":
                        if len(ev) > 3 and ev[3]:
                            self.log("Resolution warning: " + ev[3])
                        self.refresh_monitors_after_creation(0)
                    else:
                        self.refresh_monitors()
                    self.refresh_virtual_status()
                elif kind == "resolution_done":
                    self.set_virtual_busy(False); self.virtual_status_label.configure(text=ev[1]); self.log(ev[1]); self.refresh_monitors()
                elif kind == "resolution_error":
                    self.set_virtual_busy(False); self.virtual_status_label.configure(text="Resolution failed — see activity log.", fg=RED); self.log("Resolution error: " + ev[1]); messagebox.showerror("Resolution could not be applied", ev[1], parent=self.root)
                elif kind == "virtual_error":
                    self.set_virtual_busy(False); self.virtual_status_label.configure(text="Operation failed — see activity log."); self.log("Virtual monitor error: " + ev[1]); messagebox.showerror("Virtual monitor error", ev[1], parent=self.root); self.refresh_virtual_status()
        except queue.Empty: pass
        if self.root.winfo_exists(): self.root.after(100, self.process_events)

    # ---------------- AirPlay discovery ----------------
    def refresh_devices(self):
        if self.scanning: return
        self.scan_generation += 1; gen = self.scan_generation; self.scanning = True
        self.refresh_button.configure(state="disabled", text="Searching..."); self.search_label.configure(text="Scanning network...")
        self.set_status("SEARCHING", WHITE); self.log("Searching for AirPlay receivers...")
        threading.Thread(target=self.scan_worker, args=(gen,), daemon=True).start()

    def scan_worker(self, generation):
        try: self.events.put(("devices", generation, asyncio.run(self.discover_devices())))
        except Exception as e: self.events.put(("log", f"Discovery error: {e}"))
        finally: self.events.put(("scan_finished", generation))

    async def discover_devices(self):
        loop = asyncio.get_running_loop(); devices = await pyatv.scan(loop, timeout=SCAN_TIMEOUT)
        return sorted([d for d in devices if any(s.protocol == Protocol.AirPlay for s in d.services)], key=lambda d: d.name.lower())

    def handle_devices(self, generation, devices):
        if generation != self.scan_generation: return
        previous = (self.selected_device.name, str(self.selected_device.address)) if self.selected_device else None
        self.devices = devices; self.device_list.delete(0, "end")
        for d in devices: self.device_list.insert("end", f"{d.name}  •  {d.address}")
        self.device_count_label.configure(text=f"{len(devices)} DEVICE{'S' if len(devices) != 1 else ''}")
        self.selected_device = None; self.selected_var.set("No receiver selected")
        if previous:
            for i, d in enumerate(devices):
                if (d.name, str(d.address)) == previous: self.device_list.selection_set(i); self.on_device_selected(); break
        self.search_label.configure(text="Discovery complete" if devices else "No receivers found")
        self.log(f"Found {len(devices)} receiver(s)." if devices else "No AirPlay receivers found."); self.set_status("READY" if devices else "NO DEVICES", GREEN if devices else RED)

    def on_device_selected(self, _event=None):
        sel = self.device_list.curselection()
        if sel and sel[0] < len(self.devices):
            self.selected_device = self.devices[sel[0]]; d = self.selected_device
            self.selected_var.set(f"{d.name}  •  {d.address}"); self.log(f"Selected receiver: {d.name}")

    # ---------------- Portable engine ----------------
    def portable_environment(self):
        env = os.environ.copy(); env["PATH"] = str(FFMPEG_DIR) + os.pathsep + env.get("PATH", ""); return env

    def check_requirements(self):
        missing = [str(p) for p in (ENGINE_EXE, FFMPEG_EXE, FFPROBE_EXE) if not p.is_file()]
        if missing: raise RuntimeError("Portable files are missing:\n\n" + "\n".join(missing))
        result = subprocess.run([str(FFMPEG_EXE), "-hide_banner", "-filters"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", env=self.portable_environment(),
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode or "ddagrab" not in result.stdout: raise RuntimeError("Bundled FFmpeg is missing ddagrab or failed to start.\n" + result.stderr)
        self.events.put(("log", f"Using engine: {ENGINE_EXE}")); self.events.put(("log", f"Using FFmpeg: {FFMPEG_EXE}"))

    def start_mirroring(self):
        if self.mirroring: return
        if not self.selected_device: messagebox.showwarning("No receiver selected", "Select a TV first.", parent=self.root); return
        if not self.monitors: messagebox.showerror("No displays", "Windows reports no displays.", parent=self.root); return
        receiver = self.selected_device.name; display = self.monitor_index; self.stop_requested = False
        self.start_button.configure(state="disabled", text="STARTING..."); self.set_status("STARTING", WHITE)
        self.log(f"Connecting to {receiver}..."); self.log(f"Streaming display index {display} (Windows display {display + 1}) — video + audio.")
        threading.Thread(target=self.engine_worker, args=(receiver, display), daemon=True).start()

    def read_engine_output(self, process):
        buffer = ""; prompted = False
        while True:
            ch = process.stdout.read(1)
            if ch == "": break
            if ch in "\r\n":
                if buffer.strip(): self.events.put(("log", buffer.strip()))
                buffer = ""; prompted = False; continue
            buffer = (buffer + ch)[-500:]; low = buffer.casefold().strip()
            has_pin = re.search(r"\b(?:pin|passcode|pairing\s+code|pairing\s+pin)\b", low)
            asks = re.search(r"\b(?:enter|type|input|provide|submit)\b", low) or re.search(r"(?:pin|passcode|pairing\s+code|pairing\s+pin)\s*[:>]?$", low)
            if has_pin and asks and not prompted:
                prompted = True; req = {"event": threading.Event(), "value": None}; self.events.put(("pin_request", req))
                if not req["event"].wait(180): raise TimeoutError("Timed out waiting for AirPlay PIN.")
                pin = req["value"]
                if not pin: raise RuntimeError("AirPlay PIN entry cancelled.")
                process.stdin.write(pin + "\n"); process.stdin.flush(); self.events.put(("log", "AirPlay pairing PIN submitted.")); buffer = ""; prompted = False
        if buffer.strip(): self.events.put(("log", buffer.strip()))

    def engine_worker(self, receiver, display):
        proc = None
        try:
            self.check_requirements(); env = self.portable_environment(); env["OPEN_AIRPLAY_PRESERVE_TV_VOLUME"] = "1"
            command = [str(ENGINE_EXE), "-receiver", receiver, "-display", str(display)]
            self.events.put(("log", "Launching AirPlay engine..."))
            proc = subprocess.Popen(command, cwd=APP_DIR, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with self.process_lock: self.engine_process = proc
            self.events.put(("engine_started",)); self.events.put(("status", "STREAMING", GREEN)); self.read_engine_output(proc); code = proc.wait()
            with self.process_lock: self.engine_process = None
            self.events.put(("log", f"Engine exited with code {code}."))
            self.events.put(("engine_finished",) if self.stop_requested or code == 0 else ("engine_error",))
        except Exception as e:
            if proc and proc.poll() is None:
                try: subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                except Exception: pass
            with self.process_lock: self.engine_process = None
            self.events.put(("log", f"ERROR: {e}")); self.events.put(("engine_finished",) if self.stop_requested else ("engine_error",))

    def stop_mirroring(self):
        with self.process_lock: proc = self.engine_process
        if not proc: self.log("No active stream."); self.set_status("READY", GREEN); return
        self.stop_requested = True; self.log("Stopping stream..."); self.set_status("STOPPING", WHITE)
        try:
            if os.name == "nt": subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else: proc.terminate()
        except Exception as e: self.log(f"Stop error: {e}")

    def cleanup_virtual_monitor_on_exit(self):
        """Remove and verify the MttVDD root plus exact display adapter before exit."""
        inventory = self.query_virtual_inventory()
        if not inventory["devices"]:
            self.log("No MttVDD device instances remain. Driver Store packages were left untouched.")
            return
        self.log(f"Closing: removing {len(inventory['devices'])} MttVDD device instance(s)...")
        try:
            self.send_vdd_command("SETDISPLAYCOUNT 0")
        except Exception as exc:
            self.log(f"Display-count reset unavailable; continuing with PnP removal: {exc}")
        self.remove_all_mttvdd_components_elevated()
        time.sleep(2)
        remaining = self.query_virtual_inventory()
        if remaining["devices"]:
            ids = ", ".join(d.get("InstanceId", "unknown") for d in remaining["devices"])
            raise RuntimeError(f"Windows still reports MttVDD device(s): {ids}")
        self.virtual_created_this_session = False
        self.log("Verified: MttVDD device nodes removed. Driver Store packages were retained.")

    def close(self):
        # Do not let the app close halfway through virtual-device creation or
        # removal; otherwise the worker could leave a device behind.
        if self.virtual_busy:
            messagebox.showwarning(
                "Virtual monitor operation in progress",
                "Wait for the virtual monitor operation to finish, then close the app.",
                parent=self.root
            )
            return

        with self.process_lock:
            proc = self.engine_process
        if proc and proc.poll() is None:
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    )
                else:
                    proc.terminate()
            except Exception:
                pass

        try:
            self.cleanup_virtual_monitor_on_exit()
        except Exception as exc:
            self.log(f"ERROR: virtual monitor cleanup failed: {exc}")
            messagebox.showerror(
                "Virtual monitor was not removed",
                "Windows did not confirm removal of the Virtual Display Driver. The application will remain open so you can retry using Remove Virtual Devices.\n\n" + str(exc),
                parent=self.root
            )
            return
        self.root.destroy()


def main():
    if not ensure_admin():
        return
    relaunch_without_console(); root = tk.Tk(); AirPlayApp(root); root.mainloop()


if __name__ == "__main__": main()
