"""声纹辩位辅助器：将 7.1 声道的实时响度显示为中心方向弧。"""

from __future__ import annotations

import json
import math
import os
import threading
import ctypes
from ctypes import wintypes as wt
import re
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import colorchooser, messagebox, ttk

import numpy as np

try:
    import sounddevice as sd
except Exception:
    sd = None

try:
    import soundcard as sc
except Exception:
    sc = None


APP_NAME = "声纹辩位辅助器"
CONFIG_FILE = Path(os.environ.get("APPDATA", Path.home())) / "SoundDirectionAssist" / "settings.json"
TRANSPARENT = "#ff00ff"
CHANNELS = [
    # Windows 7.1：FL、FR、FC、LFE、BL、BR、SL、SR
    ("前左", 0.0, 0.0), ("前右", 1.0, 0.0), ("前中", 0.5, 0.0),
    ("低频", 0.5, 1.0), ("后左", 0.0, 1.0), ("后右", 1.0, 1.0),
    ("左侧", 0.0, 0.5), ("右侧", 1.0, 0.5),
]

# Tk 的 -topmost 对大多数窗口有效；此处再以 Win32 API 持续重申置顶层级。
GWL_EXSTYLE = -20
GWLP_WNDPROC = -4
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = ctypes.c_void_p(-1).value
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATEANDEAT = 4
WM_HOTKEY = 0x0312
HOTKEY_ID = 0x5344
VK_F8 = 0x77

if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _get_window_long = _user32.GetWindowLongPtrW
    _get_window_long.argtypes = (ctypes.c_void_p, ctypes.c_int)
    _get_window_long.restype = ctypes.c_ssize_t
    _set_window_long = _user32.SetWindowLongPtrW
    _set_window_long.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t)
    _set_window_long.restype = ctypes.c_ssize_t
    _user32.SetWindowPos.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_uint)
    _user32.SetWindowPos.restype = ctypes.c_int
    _user32.SetWindowRgn.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)
    _user32.SetWindowRgn.restype = ctypes.c_int
    _user32.CallWindowProcW.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
                                        ctypes.c_size_t, ctypes.c_ssize_t)
    _user32.CallWindowProcW.restype = ctypes.c_ssize_t
    _user32.RegisterHotKey.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint)
    _user32.RegisterHotKey.restype = ctypes.c_int
    _user32.UnregisterHotKey.argtypes = (ctypes.c_void_p, ctypes.c_int)
    _user32.UnregisterHotKey.restype = ctypes.c_int
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _gdi32.CreateEllipticRgn.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int)
    _gdi32.CreateEllipticRgn.restype = ctypes.c_void_p
    _window_proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint,
                                            ctypes.c_size_t, ctypes.c_ssize_t)
else:
    _user32 = None
    _gdi32 = None
    _window_proc_type = None


@dataclass
class Settings:
    threshold: float = 0.035
    sensitivity: float = 1.5
    low_color: str = "#35c986"
    high_color: str = "#ef4444"
    device: str = ""
    show_lfe: bool = False
    show_meters: bool = True
    refresh_rate: float = 6.0
    guard_mouse: bool = True
    minimize: bool = True


@dataclass
class AudioSource:
    """loopback 是扬声器回环；input 是传统录音设备。"""

    kind: str
    endpoint: object
    name: str
    channels: int
    samplerate: int

    @property
    def label(self) -> str:
        prefix = "扬声器回环" if self.kind == "loopback" else "录音输入"
        return f"{prefix} ｜ {self.name}  ({self.channels} 声道)"


def mix_color(low: str, high: str, ratio: float) -> str:
    ratio = max(0.0, min(1.0, ratio))
    a = tuple(int(low[i:i + 2], 16) for i in (1, 3, 5))
    b = tuple(int(high[i:i + 2], 16) for i in (1, 3, 5))
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * ratio) for x, y in zip(a, b))


class MouseGuard:
    """只在瓦罗兰特前台限制鼠标，避免把普通桌面窗口锁住。"""
    def __init__(self):
        self.owned = None
        _user32.GetForegroundWindow.restype = wt.HWND
        _user32.GetWindowTextW.argtypes = (wt.HWND, wt.LPWSTR, ctypes.c_int)
        _user32.GetClientRect.argtypes = (wt.HWND, ctypes.POINTER(wt.RECT))
        _user32.ClientToScreen.argtypes = (wt.HWND, ctypes.POINTER(wt.POINT))

    def release(self):
        # 如果游戏自己接管了鼠标范围，就保留游戏的设置。
        if self.owned is not None:
            current = wt.RECT()
            if _user32.GetClipCursor(ctypes.byref(current)) and bytes(current) == self.owned:
                _user32.ClipCursor(None)
            self.owned = None

    def update(self):
        hwnd = _user32.GetForegroundWindow()
        title = ctypes.create_unicode_buffer(256)
        _user32.GetWindowTextW(hwnd, title, 256)
        rect, origin = wt.RECT(), wt.POINT()
        if (title.value.strip().casefold() not in ("valorant", "无畏契约", "特戰英豪")
                or not _user32.GetClientRect(hwnd, ctypes.byref(rect))
                or not _user32.ClientToScreen(hwnd, ctypes.byref(origin))
                or rect.right < 640 or rect.bottom < 360):
            self.release()
            return
        # 只保留游戏画面内部，边缘留出 8 像素。游戏已有更小限制时不要放宽它。
        x, y = origin.x, origin.y
        area = wt.RECT(x+8, y+8, x+rect.right-8, y+rect.bottom-8)
        current = wt.RECT()
        if not _user32.GetClipCursor(ctypes.byref(current)):
            return
        if bytes(current) == self.owned:
            if bytes(area) == self.owned:
                return
            self.release()
        elif (current.left > area.left or current.top > area.top or
              current.right < area.right or current.bottom < area.bottom):
            self.owned = None
            return
        if _user32.GetForegroundWindow() == hwnd and _user32.ClipCursor(ctypes.byref(area)):
            self.owned = bytes(area)


class CentralArcOverlay:
    """一个位于屏幕中心的 8 方位方向环，避免多窗口覆盖层的合成开销。"""
    SIZE = 620
    RADIUS = 250
    ARC_ANGLES = (135, 45, 90, 270, 225, 315, 180, 0)

    def __init__(self, parent: tk.Tk):
        # 大屏使用 330 像素半径，小屏自动缩放，给上下边缘留白。
        self.RADIUS = min(330, int(min(parent.winfo_screenwidth(), parent.winfo_screenheight()) * .41))
        self.SIZE = 2 * self.RADIUS + 24
        self.window = tk.Toplevel(parent)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.attributes("-transparentcolor", TRANSPARENT)
        self.window.attributes("-alpha", 1.0)
        self.window.configure(bg=TRANSPARENT)
        self.canvas = tk.Canvas(self.window, width=self.SIZE, height=self.SIZE, bg=TRANSPARENT,
                                highlightthickness=0, bd=0)
        self.canvas.pack()
        self.items = []
        self.last = [None] * 8
        center = self.SIZE // 2
        box = (center - self.RADIUS, center - self.RADIUS, center + self.RADIUS, center + self.RADIUS)
        for name, angle in zip((item[0] for item in CHANNELS), self.ARC_ANGLES):
            arc = self.canvas.create_arc(*box, start=angle - 6, extent=12, style="arc",
                                         outline="#35c986", width=2, state="hidden")
            self.items.append(arc)
        self.reposition()

    def reposition(self) -> None:
        sw, sh = self.window.winfo_screenwidth(), self.window.winfo_screenheight()
        self.window.geometry(f"{self.SIZE}x{self.SIZE}+{(sw - self.SIZE) // 2}+{(sh - self.SIZE) // 2}")
        self.window.update_idletasks()
        self.enforce_topmost()

    def enforce_topmost(self) -> None:
        if _user32 is None:
            return
        try:
            # Tk 画布位于外层窗口内。让整个外层窗口都不接收鼠标。
            root_handle = _user32.GetAncestor
            root_handle.argtypes = (ctypes.c_void_p, ctypes.c_uint)
            root_handle.restype = ctypes.c_void_p
            hwnd = root_handle(self.window.winfo_id(), 2)
            if not hwnd:
                return
            style = _get_window_long(hwnd, GWL_EXSTYLE)
            _set_window_long(hwnd, GWL_EXSTYLE,
                             style | 0x80000 | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
            _user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                 SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
        except tk.TclError:
            pass

    def draw(self, levels: list[float], colors: list[str], running: bool, show_lfe: bool) -> None:
        for index, level in enumerate(levels):
            shown = running and level > .001 and (index != 3 or show_lfe)
            bucket = round(max(0.0, min(1.0, level)) * 10) / 10
            state = (bucket, colors[index]) if shown else None
            if state == self.last[index]:
                continue
            arc = self.items[index]
            if not shown:
                self.canvas.itemconfigure(arc, state="hidden")
            else:
                # 保持细线，响度仅决定圆弧长度与亮度，不改变线宽。
                dim_color = mix_color("#27384d", colors[index], .25 + .75 * bucket)
                extent = 10 + round(bucket * 31)
                self.canvas.itemconfigure(arc, state="normal", outline=dim_color, width=2,
                                          start=self.ARC_ANGLES[index] - extent / 2, extent=extent)
            self.last[index] = state

    def destroy(self) -> None:
        self.window.destroy()


class AudioCapture:
    def __init__(self, on_levels):
        self.on_levels = on_levels
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.stream = None

    def start(self, source: AudioSource | None, demo: bool) -> None:
        self.stop()
        self.stop_event.clear()
        target = self._demo_loop if demo else self._audio_loop
        args = () if demo else (source,)
        self.thread = threading.Thread(target=target, args=args, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.stream:
            try:
                self.stream.close()
            except Exception:
                pass
        self.stream = None
        if self.thread and self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(timeout=.6)
        self.thread = None

    def _publish(self, samples: np.ndarray) -> None:
        channels = min(samples.shape[1], 8)
        values = np.sqrt(np.mean(np.square(samples[:, :channels]), axis=0))
        self.on_levels(values if channels == 8 else np.pad(values, (0, 8 - channels)))

    def _demo_loop(self) -> None:
        phase = 0.0
        while not self.stop_event.wait(.045):
            phase += .12
            levels = np.full(8, .006)
            primary = int((math.sin(phase * .65) + 1) * 3.5)
            levels[primary] = .04 + .36 * (math.sin(phase) + 1) / 2
            levels[(primary + 1) % 8] = .025
            self.on_levels(levels)

    def _audio_loop(self, source: AudioSource | None) -> None:
        if source is None:
            self.on_levels(np.zeros(8), "未选择音频来源")
            return
        try:
            if source.kind == "loopback":
                # soundcard 的设备枚举发生在 Tk 主线程；但 recorder 在后台线程
                # 创建。WASAPI 是 COM API，因此此线程必须自行初始化 COM，否则会
                # 报 CO_E_NOTINITIALIZED (0x800401F0)。同时按 endpoint id 重新取得
                # 对象，避免将主线程创建的 COM 对象跨线程直接使用。
                ole32 = ctypes.OleDLL("ole32")
                ole32.CoInitializeEx.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
                ole32.CoInitializeEx.restype = ctypes.c_long
                ole32.CoUninitialize.argtypes = ()
                ole32.CoUninitialize.restype = None
                result = ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
                result_code = result & 0xFFFFFFFF
                if result_code not in (0x00000000, 0x00000001, 0x80010106):
                    raise OSError(f"COM 初始化失败：0x{result_code:08X}")
                must_uninitialize = result_code in (0x00000000, 0x00000001)
                try:
                    endpoint_id = source.endpoint
                    microphone = sc.get_microphone(endpoint_id, include_loopback=True)
                    with microphone.recorder(samplerate=source.samplerate,
                                             channels=min(8, source.channels), blocksize=2048) as recorder:
                        while not self.stop_event.is_set():
                            self._publish(recorder.record(numframes=2048))
                finally:
                    if must_uninitialize:
                        ole32.CoUninitialize()
            else:
                if sd is None:
                    raise RuntimeError("未安装 sounddevice，无法读取录音设备")

                def callback(indata, _frames, _time_info, _status):
                    self._publish(indata)

                self.stream = sd.InputStream(device=source.endpoint, channels=min(8, source.channels),
                                             samplerate=source.samplerate, blocksize=2048,
                                             dtype="float32", callback=callback)
                with self.stream:
                    while not self.stop_event.wait(.2):
                        pass
        except Exception as exc:
            self.on_levels(np.zeros(8), f"采集失败：{exc}")


class ChannelTester:
    def __init__(self, on_status):
        self.on_status = on_status
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self, device) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, args=(device,), daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def _run(self, device) -> None:
        if sd is None:
            self.on_status("测试失败：未安装 sounddevice")
            return
        try:
            rate, duration = 48000, .48
            t = np.arange(int(rate * duration), dtype=np.float32) / rate
            envelope = np.minimum(1, np.minimum(t / .025, (duration - t) / .035))
            tone = .12 * np.sin(2 * np.pi * 660 * t) * envelope
            gap = np.zeros((int(rate * .14), 8), dtype=np.float32)
            with sd.OutputStream(device=device, samplerate=rate, channels=8, dtype="float32") as stream:
                for channel, (name, _, _) in enumerate(CHANNELS):
                    if self.stop_event.is_set():
                        self.on_status("声道测试已停止")
                        return
                    self.on_status(f"正在测试：{channel + 1}/8 {name}")
                    samples = np.zeros((len(tone), 8), dtype=np.float32)
                    # 低音通道使用 80 Hz，避免高频测试音被低通滤波器滤掉。
                    samples[:, channel] = tone if channel != 3 else .12 * np.sin(2*np.pi*80*t) * envelope
                    stream.write(samples)
                    stream.write(gap)
            self.on_status("8 声道测试完成")
        except Exception as exc:
            self.on_status(f"测试失败：{exc}")


class ChannelMeter:
    def __init__(self, parent, name: str):
        self.frame = ttk.Frame(parent)
        ttk.Label(self.frame, text=name, width=5).pack(side="left")
        self.canvas = tk.Canvas(self.frame, height=22, bg="#0c1422", highlightthickness=0, bd=0)
        self.canvas.pack(side="left", fill="x", expand=True, padx=(6, 10))
        self.value = ttk.Label(self.frame, width=7, anchor="e", style="Sub.TLabel")
        self.value.pack(side="right")
        self.background = self.canvas.create_rectangle(0, 0, 1, 1, fill="#0c1422", outline="")
        self.bar = self.canvas.create_rectangle(0, 0, 0, 1, fill="#35c986", outline="")
        self.threshold_line = self.canvas.create_line(0, 0, 0, 1, fill="#fbbf24", width=2)
        self.canvas.bind("<Configure>", lambda e: setattr(self, "_key", None))

    def pack(self, **kwargs) -> None:
        self.frame.pack(**kwargs)

    def draw(self, level: float, threshold: float, color: str) -> None:
        width, height = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        fill = max(0, min(width, round(width * level / .45)))
        threshold_x = max(0, min(width - 1, round(width * threshold / .45)))
        # 电平和尺寸都不变时，跳过重复绘制。
        key = (width, height, fill, threshold_x, color, round(level, 3))
        if getattr(self, "_key", None) == key:
            return
        self._key = key
        self.canvas.coords(self.background, 0, 0, width, height)
        self.canvas.coords(self.bar, 0, 0, fill, height)
        self.canvas.itemconfigure(self.bar, fill=color)
        self.canvas.coords(self.threshold_line, threshold_x, 0, threshold_x, height)
        self.value.configure(text=f"{level:.3f}")


class App:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title(APP_NAME + " · 方向环 2.1")
        self.guard = MouseGuard()
        self.root.geometry("1180x740")
        self.root.minsize(980, 650)
        self.root.configure(bg="#101827")
        self.settings = self.load_settings()
        self.levels = np.zeros(8)
        self.level_lock = threading.Lock()
        self.last_frame = None
        self.pending_error = ""
        self.pending_status = ""
        self.topmost_tick = 0
        self._root_old_wndproc = None
        self._root_wndproc = None
        self._hotkey_registered = False
        self.running = False
        self.capture = AudioCapture(self.receive_levels)
        self.tester = ChannelTester(self.receive_status)
        self.overlay = CentralArcOverlay(self.root)
        self.build_ui()
        self.refresh_devices()
        self.register_hotkey()
        self.watch_game()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Map>", lambda e: self.overlay.reposition() if e.widget is self.root else None)
        self.tick()

    def load_settings(self) -> Settings:
        try:
            return Settings(**json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            return Settings()

    def save_settings(self) -> None:
        self.sync_settings()
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(self.settings.__dict__, ensure_ascii=False, indent=2), encoding="utf-8")

    def build_ui(self) -> None:
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background="#101827")
        style.configure("TLabel", background="#101827", foreground="#e5edf8", font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 22, "bold"), foreground="#f7fbff")
        style.configure("Sub.TLabel", foreground="#93a4bd")
        style.configure("TLabelframe", background="#172235", foreground="#cbd9ed")
        style.configure("TLabelframe.Label", background="#172235", foreground="#cbd9ed", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TButton", font=("Microsoft YaHei UI", 10, "bold"), padding=(10, 7))
        style.configure("Accent.TButton", background="#ef4444", foreground="white")
        style.map("Accent.TButton", background=[("active", "#dc2626")])

        main = ttk.Frame(self.root, padding=(24, 20))
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=3, minsize=600)
        main.columnconfigure(1, weight=2, minsize=330)
        main.rowconfigure(0, weight=1)
        left = ttk.Frame(main)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 18))
        right = ttk.Frame(main)
        right.grid(row=0, column=1, sticky="nsew")

        ttk.Label(left, text=APP_NAME, style="Title.TLabel").pack(anchor="w")
        ttk.Label(left, text="监听扬声器输出的 WASAPI 回环，将 8 声道响度转化为中心方向弧", style="Sub.TLabel").pack(anchor="w", pady=(2, 14))

        source = ttk.LabelFrame(left, text="音频来源（默认：VoiceMeeter Input 扬声器回环）", padding=12)
        source.pack(fill="x")
        self.device_var = tk.StringVar()
        self.devices: list[AudioSource] = []
        self.device_box = ttk.Combobox(source, textvariable=self.device_var, state="readonly")
        self.device_box.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.device_box.bind("<<ComboboxSelected>>", lambda _event: self.select_paired_output())
        ttk.Button(source, text="刷新设备", command=self.refresh_devices).grid(row=0, column=1)
        self.demo_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(source, text="演示模式（不读取实际声音）", variable=self.demo_var).grid(row=1, column=0, columnspan=2, sticky="w", pady=(9, 0))
        ttk.Label(source, text="“扬声器回环”读取播放设备本身，不是麦克风。录音输入仅用于兼容旧的虚拟声卡路由。", style="Sub.TLabel", wraplength=620).grid(row=2, column=0, columnspan=2, sticky="w", pady=(5, 0))
        source.columnconfigure(0, weight=1)

        output = ttk.LabelFrame(left, text="声道测试输出", padding=12)
        output.pack(fill="x", pady=(11, 0))
        self.output_var = tk.StringVar()
        self.output_devices = []
        self.output_box = ttk.Combobox(output, textvariable=self.output_var, state="readonly")
        self.output_box.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(output, text="依次测试 8 声道", command=self.test_channels).grid(row=0, column=1)
        ttk.Label(output, text="测试音依次输出：前左、前右、前中、低频、后左、后右、左侧、右侧。", style="Sub.TLabel").grid(row=1, column=0, columnspan=2, sticky="w", pady=(5, 0))
        output.columnconfigure(0, weight=1)

        controls = ttk.LabelFrame(left, text="提示规则", padding=12)
        controls.pack(fill="x", pady=(11, 0))
        self.threshold_var = tk.DoubleVar(value=self.settings.threshold)
        self.sensitivity_var = tk.DoubleVar(value=self.settings.sensitivity)
        self.slider_row(controls, 0, "声音阈值", self.threshold_var, .005, .25, lambda v: f"{float(v):.3f}")
        self.slider_row(controls, 1, "响度灵敏度", self.sensitivity_var, .4, 12.0, lambda v: f"{float(v):.1f}×")
        self.show_lfe_var = tk.BooleanVar(value=self.settings.show_lfe)
        ttk.Checkbutton(controls, text="显示低频声道（LFE）提示", variable=self.show_lfe_var).grid(row=2, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.refresh_rate_var = tk.DoubleVar(value=self.settings.refresh_rate)
        self.slider_row(controls, 3, "提示刷新频率", self.refresh_rate_var, 3.0, 15.0, lambda v: f"{round(float(v))} Hz")
        self.show_meters_var = tk.BooleanVar(value=self.settings.show_meters)
        ttk.Checkbutton(controls, text="显示实时响度（关闭可降低性能消耗）", variable=self.show_meters_var,
                        command=self.toggle_meters).grid(row=4, column=0, columnspan=3, sticky="w", pady=(5, 0))

        self.guard_var = tk.BooleanVar(value=self.settings.guard_mouse)
        self.minimize_var = tk.BooleanVar(value=self.settings.minimize)
        options = ttk.Frame(controls)
        options.grid(row=5, column=0, columnspan=3, sticky="w", pady=3)
        ttk.Checkbutton(options, text="瓦罗兰特前台锁鼠标", variable=self.guard_var).pack(side="left")
        ttk.Checkbutton(options, text="启动辅助时最小化", variable=self.minimize_var).pack(side="left", padx=10)
        colors = ttk.LabelFrame(left, text="颜色映射", padding=6)
        colors.pack(fill="x", pady=(11, 0))
        self.low_color_var = tk.StringVar(value=self.settings.low_color)
        self.high_color_var = tk.StringVar(value=self.settings.high_color)
        self.color_row(colors, 0, "较小声音", self.low_color_var)
        self.color_row(colors, 1, "较大声音", self.high_color_var)

        footer = ttk.Frame(left)
        footer.pack(fill="x", pady=(8, 0), before=colors)
        self.start_button = ttk.Button(footer, text="开始辅助", style="Accent.TButton", command=self.toggle)
        self.start_button.pack(side="left")
        ttk.Button(footer, text="保存设置", command=self.save_settings).pack(side="left", padx=9)
        self.status = ttk.Label(footer, text="准备就绪", style="Sub.TLabel")
        self.status.pack(side="right")
        ttk.Label(left, text="全局快捷键：F8 开始／停止辅助。提示只在超过阈值的方向显示。", style="Sub.TLabel").pack(anchor="w", pady=(10, 0))

        meters = ttk.LabelFrame(right, text="8 声道实时响度", padding=12)
        meters.pack(fill="both", expand=True)
        ttk.Label(meters, text="黄色竖线为阈值；播放设备的实时回环电平显示在此。", style="Sub.TLabel", wraplength=330).pack(anchor="w", pady=(0, 10))
        self.meters = []
        for name, _, _ in CHANNELS:
            meter = ChannelMeter(meters, name)
            meter.pack(fill="x", pady=4)
            self.meters.append(meter)
        self.meters_panel = meters
        self.toggle_meters()

    def slider_row(self, parent, row, text_label, variable, lo, hi, formatter):
        ttk.Label(parent, text=text_label).grid(row=row, column=0, sticky="w", pady=6)
        scale = ttk.Scale(parent, variable=variable, from_=lo, to=hi)
        scale.grid(row=row, column=1, sticky="ew", padx=14)
        value = ttk.Label(parent, width=7, anchor="e")
        value.grid(row=row, column=2, sticky="e")
        variable.trace_add("write", lambda *_: value.configure(text=formatter(variable.get())))
        value.configure(text=formatter(variable.get()))
        parent.columnconfigure(1, weight=1)

    def color_row(self, parent, row, label, variable):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=5)
        swatch = tk.Label(parent, width=4, bg=variable.get(), relief="flat")
        swatch.grid(row=row, column=1, padx=12)

        def choose():
            color = colorchooser.askcolor(variable.get(), title=f"选择{label}颜色")[1]
            if color:
                variable.set(color)
                swatch.configure(bg=color)

        ttk.Button(parent, text="选择颜色", command=choose).grid(row=row, column=2, sticky="e")
        parent.columnconfigure(2, weight=1)

    @staticmethod
    def _prefer_voicemeeter_input(name: str) -> tuple[int, str]:
        return (0 if "voicemeeter input" in name.casefold() else 1, name.casefold())

    def refresh_devices(self) -> None:
        self.devices = []
        # 先列出扬声器回环。它们来自 soundcard 的 WASAPI loopback，而不是 Windows 录音列表。
        if sc is not None:
            try:
                loopbacks = [mic for mic in sc.all_microphones(include_loopback=True)
                             if getattr(mic, "isloopback", False)]
                for mic in sorted(loopbacks, key=lambda item: self._prefer_voicemeeter_input(item.name)):
                    self.devices.append(AudioSource("loopback", mic.id, mic.name, mic.channels, 48000))
            except Exception as exc:
                self.pending_status = f"扬声器回环列表读取失败：{exc}"

        # 录音设备留作兼容项；刻意排在扬声器回环之后。
        if sd is not None:
            try:
                raw = sd.query_devices()
                for i, device in enumerate(raw):
                    if device["max_input_channels"] > 0:
                        name = device["name"]
                        self.devices.append(AudioSource("input", i, name, int(device["max_input_channels"]),
                                                        int(device["default_samplerate"])))
                self.output_devices = [(i, device) for i, device in enumerate(raw) if device["max_output_channels"] >= 8]
                # 同名设备优先使用 WASAPI，减少误选旧接口的机会。
                hosts = sd.query_hostapis()
                self.output_devices.sort(key=lambda item: (
                    "WASAPI" not in hosts[item[1]["hostapi"]]["name"],
                    self._prefer_voicemeeter_input(item[1]["name"])))
                output_labels = [f"{hosts[d['hostapi']]['name']} | {d['name']}  ({d['max_output_channels']} 声道输出)" for i, d in self.output_devices]
                self.output_box["values"] = output_labels or ["没有可用的 8 声道输出设备"]
                if output_labels:
                    self.output_box.current(0)
            except Exception as exc:
                self.pending_status = f"设备读取失败：{exc}"
        else:
            self.output_devices = []
            self.output_box["values"] = ["未检测到 sounddevice 组件"]
            self.output_box.current(0)

        labels = [source.label for source in self.devices]
        self.device_box["values"] = labels or ["未检测到扬声器回环或录音设备"]
        if labels:
            saved = next((i for i, label in enumerate(labels) if label == self.settings.device), None)
            preferred = next((i for i, source in enumerate(self.devices)
                              if source.kind == "loopback" and "voicemeeter input" in source.name.casefold()), 0)
            self.device_box.current(preferred if saved is None else saved)
            self.select_paired_output()
        else:
            self.device_box.current(0)

    def selected_device(self) -> AudioSource | None:
        index = self.device_box.current()
        return self.devices[index] if 0 <= index < len(self.devices) else None

    def selected_output_device(self):
        index = self.output_box.current()
        return self.output_devices[index][0] if 0 <= index < len(self.output_devices) else None

    @staticmethod
    def _routing_key(name: str) -> str:
        """将 virtual cable 的播放/录音成对名称转换为相同的比较键。"""
        base = name.casefold().split("(", 1)[0]
        base = re.sub(r"\b(input|output|out|speakers)\b", "", base)
        return re.sub(r"[^a-z0-9]+", "", base)

    def select_paired_output(self) -> None:
        source = self.selected_device()
        if source is None or not self.output_devices:
            return
        source_key = self._routing_key(source.name)
        match = next((index for index, (_, device) in enumerate(self.output_devices)
                      if self._routing_key(device["name"]) == source_key), None)
        if match is not None:
            self.output_box.current(match)

    def register_hotkey(self) -> None:
        """注册 F8 全局热键；通过系统消息，不使用键盘 Hook。"""
        if _user32 is None:
            self.pending_status = "全局快捷键仅支持 Windows"
            return
        hwnd = self.root.winfo_id()
        try:
            self._root_old_wndproc = _get_window_long(hwnd, GWLP_WNDPROC)

            @_window_proc_type
            def root_proc(window_handle, message, w_param, l_param):
                if message == WM_HOTKEY and w_param == HOTKEY_ID:
                    # 延后到 Tk 事件循环执行，避免在原生窗口回调中直接改 UI。
                    self.root.after_idle(self.toggle)
                    return 0
                return _user32.CallWindowProcW(self._root_old_wndproc, window_handle, message, w_param, l_param)

            self._root_wndproc = root_proc
            _set_window_long(hwnd, GWLP_WNDPROC, ctypes.cast(self._root_wndproc, ctypes.c_void_p).value)
            self._hotkey_registered = bool(_user32.RegisterHotKey(hwnd, HOTKEY_ID, 0x4000, VK_F8))
            if not self._hotkey_registered:
                self.pending_status = "F8 已被其他程序占用，快捷键未注册"
        except Exception as exc:
            self.pending_status = f"F8 快捷键注册失败：{exc}"

    def unregister_hotkey(self) -> None:
        if _user32 is None:
            return
        try:
            hwnd = self.root.winfo_id()
            if self._hotkey_registered:
                _user32.UnregisterHotKey(hwnd, HOTKEY_ID)
            if self._root_old_wndproc is not None:
                _set_window_long(hwnd, GWLP_WNDPROC, self._root_old_wndproc)
        except tk.TclError:
            pass
        self._hotkey_registered = False

    def sync_settings(self) -> None:
        self.settings.threshold = self.threshold_var.get()
        self.settings.sensitivity = self.sensitivity_var.get()
        self.settings.low_color = self.low_color_var.get()
        self.settings.high_color = self.high_color_var.get()
        self.settings.show_lfe = self.show_lfe_var.get()
        self.settings.show_meters = self.show_meters_var.get()
        self.settings.refresh_rate = self.refresh_rate_var.get()
        self.settings.guard_mouse = self.guard_var.get()
        self.settings.minimize = self.minimize_var.get()
        self.settings.device = self.device_var.get()

    def toggle_meters(self) -> None:
        if self.show_meters_var.get():
            self.meters_panel.pack(fill="both", expand=True)
        else:
            self.meters_panel.pack_forget()

    def watch_game(self):
        # 独立于圆弧刷新频率，切出游戏时及时释放鼠标。
        if self.running and self.guard_var.get() and self._hotkey_registered:
            self.guard.update()
        else:
            self.guard.release()
        self.root.after(50 if self.running else 200, self.watch_game)

    def toggle(self) -> None:
        if self.running:
            self.guard.release()
            self.overlay.draw([0]*8, [""]*8, False, False)
            self.capture.stop()
            self.running = False
            self.start_button.configure(text="开始辅助")
            self.status.configure(text="已停止")
            return
        source = self.selected_device()
        if not self.demo_var.get() and source is None:
            messagebox.showwarning(APP_NAME, "请选择一个扬声器回环或录音输入设备，或启用演示模式。")
            return
        self.sync_settings()
        self.levels.fill(0)
        self.overlay.reposition()
        self.capture.start(source, self.demo_var.get())
        self.running = True
        self.start_button.configure(text="停止辅助")
        mode = "演示模式" if self.demo_var.get() else ("扬声器回环" if source and source.kind == "loopback" else "录音输入")
        self.status.configure(text=f"正在监听：{mode}")
        if self.minimize_var.get() and self._hotkey_registered and not self.demo_var.get():
            self.root.iconify()

    def receive_levels(self, levels, error="") -> None:
        # 两次画面刷新之间可能有多个音频块，保留每个方向最响的那一块。
        with self.level_lock:
            np.maximum(self.levels, levels, out=self.levels)
        if error:
            self.pending_error = error

    def receive_status(self, text: str) -> None:
        self.pending_status = text

    def test_channels(self) -> None:
        output = self.selected_output_device()
        if output is None:
            messagebox.showwarning(APP_NAME, "请选择一个 8 声道输出设备。")
            return
        self.tester.start(output)

    def tick(self) -> None:
        if self.pending_error:
            self.guard.release()
            self.root.deiconify()
            self.status.configure(text=self.pending_error)
            self.pending_error = ""
            self.running = False
            self.start_button.configure(text="开始辅助")
        if self.pending_status:
            self.status.configure(text=self.pending_status)
            self.pending_status = ""
        threshold, sensitivity = self.threshold_var.get(), self.sensitivity_var.get()
        # 只在交换数据时加锁，绘图期间采集线程仍能工作。
        with self.level_lock:
            levels, self.levels = self.levels, np.zeros(8)
        if not self.running:
            levels.fill(0)
        meters = self.show_meters_var.get() and self.root.state() == "normal"
        low, high = self.low_color_var.get(), self.high_color_var.get()
        lfe = self.show_lfe_var.get()
        frame = (tuple(levels), threshold, sensitivity, low, high, lfe, meters, self.running,
                 self.meters[0].canvas.winfo_width() if meters else 0)
        delay = round(1000 / max(3, round(self.refresh_rate_var.get()))) if self.running else 200
        self.root.after(delay, self.tick)
        if frame == self.last_frame:
            return
        self.last_frame = frame
        arc_levels, arc_colors = [], []
        for index in range(8):
            raw = float(levels[index]) * sensitivity
            normalized = max(0.0, min(1.0, (raw - threshold) / max(.04, .22 - threshold)))
            # 量化显示颜色可避免每帧重绘覆盖窗口，视觉上仍保留清晰的响度梯度。
            color = mix_color(low, high, round(normalized * 12) / 12)
            arc_levels.append(normalized)
            arc_colors.append(color)
            if meters:
                self.meters[index].draw(raw, threshold, color)
        self.overlay.draw(arc_levels, arc_colors, self.running, lfe)

    def close(self) -> None:
        self.guard.release()
        self.capture.stop()
        self.tester.stop()
        self.save_settings()
        self.unregister_hotkey()
        self.overlay.destroy()
        self.root.destroy()

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            self.guard.release()


if __name__ == "__main__":
    App().run()
