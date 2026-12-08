import gc
import array
import ctypes
from ctypes import POINTER, c_void_p, c_int, c_wchar_p, cast, wintypes
import io
import json
import math
import os
import struct
import sys
import tempfile
import threading
import time
import wave
import winreg
import winsound

# Авто-GC вызывал Release() COM-указателей в чужих потоках -> access violation.
gc.disable()

import comtypes
from comtypes import GUID, COMMETHOD, HRESULT, IUnknown, CoCreateInstance, CLSCTX_ALL
from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
from pycaw.api.endpointvolume import IAudioEndpointVolume
from pycaw.constants import CLSID_MMDeviceEnumerator
from pycaw.utils import AudioUtilities

from PySide6.QtCore import (Qt, QTimer, QObject, Signal, QRectF, QPointF, QSize, QByteArray, QEvent,
                            QFileInfo, QPoint, QPropertyAnimation, QEasingCurve, Property, QVariantAnimation)
from PySide6.QtGui import (QPainter, QColor, QPen, QBrush, QFont, QFontMetrics, QPixmap, QIcon,
                           QPainterPath, QPolygonF, QCursor, QGuiApplication, QImage, QEnterEvent)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
                               QSystemTrayIcon, QFileIconProvider, QFrame)


class IAudioMeterInformation(IUnknown):
    _iid_ = GUID("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")
    _methods_ = (
        COMMETHOD([], HRESULT, "GetPeakValue", (["out"], POINTER(ctypes.c_float), "pfPeak")),
        COMMETHOD([], HRESULT, "GetMeteringChannelCount", (["out"], POINTER(ctypes.c_uint32), "n")),
        COMMETHOD([], HRESULT, "GetChannelsPeakValues", (["in"], ctypes.c_uint32, "n"), (["in"], c_void_p, "p")),
        COMMETHOD([], HRESULT, "QueryHardwareSupport", (["out"], POINTER(ctypes.c_uint32), "m")),
    )


class IAudioClient(IUnknown):
    """Нужен, чтобы «разбудить» движок захвата: без открытого потока пик микрофона всегда 0."""
    _iid_ = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
    _methods_ = (
        COMMETHOD([], HRESULT, "Initialize", (["in"], c_int, "ShareMode"), (["in"], wintypes.DWORD, "Flags"),
                  (["in"], ctypes.c_longlong, "BufDur"), (["in"], ctypes.c_longlong, "Period"),
                  (["in"], c_void_p, "pFormat"), (["in"], c_void_p, "SessionGuid")),
        COMMETHOD([], HRESULT, "GetBufferSize", (["out"], POINTER(ctypes.c_uint32), "n")),
        COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], POINTER(ctypes.c_longlong), "l")),
        COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], POINTER(ctypes.c_uint32), "p")),
        COMMETHOD([], HRESULT, "IsFormatSupported", (["in"], c_int, "m"), (["in"], c_void_p, "f"), (["in"], c_void_p, "c")),
        COMMETHOD([], HRESULT, "GetMixFormat", (["out"], POINTER(c_void_p), "ppFormat")),
        COMMETHOD([], HRESULT, "GetDevicePeriod", (["in"], c_void_p, "a"), (["in"], c_void_p, "b")),
        COMMETHOD([], HRESULT, "Start"),
        COMMETHOD([], HRESULT, "Stop"),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "SetEventHandle", (["in"], c_void_p, "h")),
        COMMETHOD([], HRESULT, "GetService", (["in"], c_void_p, "riid"), (["in"], c_void_p, "ppv")),
    )


class IPolicyConfig(IUnknown):
    _iid_ = GUID("{F8679F50-850A-41CF-9C72-430F290290C8}")
    _methods_ = tuple(
        COMMETHOD([], HRESULT, name, *[([], c_void_p, f"p{i}") for i in range(n)])
        for name, n in [
            ("GetMixFormat", 2), ("GetDeviceFormat", 3), ("ResetDeviceFormat", 1),
            ("SetDeviceFormat", 3), ("GetProcessingPeriod", 4), ("SetProcessingPeriod", 2),
            ("GetShareMode", 2), ("SetShareMode", 2), ("GetPropertyValue", 3),
            ("SetPropertyValue", 3),
        ]
    ) + (
        COMMETHOD([], HRESULT, "SetDefaultEndpoint", ([], c_wchar_p, "id"), ([], c_int, "role")),
        COMMETHOD([], HRESULT, "SetEndpointVisibility", ([], c_wchar_p, "id"), ([], c_int, "vis")),
    )


CLSID_PolicyConfig = GUID("{870AF99C-171D-4F9E-AF0D-E63DF40C2BC9}")

UI_ZOOM = 1.15            # общее увеличение элементов и шрифтов


def px(n):
    """Логические пиксели Qt (DPI-масштаб делает сам Qt 6) * общий зум."""
    return int(round(n * UI_ZOOM))


RENDER, CAPTURE = 0, 1
ACTIVE = 1

APP_PATH = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
BASE_DIR = os.path.dirname(APP_PATH)
RES_DIR = getattr(sys, "_MEIPASS", BASE_DIR)


def _appdata_dir():
    # Portable-first: рядом с .exe/.py, если там можно писать
    if getattr(sys, "frozen", False):
        app_dir = os.path.dirname(os.path.abspath(sys.executable))
    else:
        app_dir = os.path.dirname(os.path.abspath(__file__))
    try:
        if os.access(app_dir, os.W_OK):
            probe = os.path.join(app_dir, ".write_test_%d.tmp" % os.getpid())
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            return app_dir
    except Exception:
        pass
    # Резерв: %APPDATA%\AudioPulse
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "AudioPulse")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = app_dir
    return d


DATA_DIR = _appdata_dir()
CONFIG_PATH = os.path.join(DATA_DIR, "hotkeys.json")
LEGACY_CONFIG_PATH = os.path.join(BASE_DIR, "hotkeys.json")
LOG_PATH = os.path.join(DATA_DIR, "crash.log")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "AudioPulse"
OLD_APP_NAMES = ("AudioSwitcher", "AudioSwitcherCustom")


def _dbg(*parts):
    text = " ".join(str(p) for p in parts)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + text + "\n")
    except Exception:
        pass
    try:
        print(text)
    except Exception:
        pass


def _log_exc(exc_type, exc, tb):
    import traceback
    _dbg("UNHANDLED EXCEPTION:\n" + "".join(traceback.format_exception(exc_type, exc, tb)))


sys.excepthook = _log_exc
threading.excepthook = lambda a: _log_exc(a.exc_type, a.exc_value, a.exc_traceback)
try:
    import faulthandler
    _FAULT_FILE = open(LOG_PATH, "a", encoding="utf-8")
    faulthandler.enable(_FAULT_FILE, all_threads=True)
except Exception:
    pass


STRINGS = {
    "ru": {
        "st_sound_on": "Звук включён", "st_sound_off": "Звук выключен",
        "st_mic_on": "Микрофон включён", "st_mic_off": "Микрофон выключен",
        "mute_mic": "Выключить микрофон", "unmute_mic": "Включить микрофон",
        "cycle_audio": "Переключить звук", "playback_hdr": "Устройство вывода",
        "deafen_row": "Отключить весь звук", "undeafen_row": "Включить весь звук",
        "mixer_title": "Микшер громкости", "vol_params": "Параметры громкости",
        "mixer_empty": "Нет активных приложений", "sys_sounds": "Системные звуки",
        "win_sound": "Звуки Windows", "press_short": "Нажмите", "mics_hdr": "Микрофон",
        "autostart": "Автозапуск с Windows", "settings": "Настройки", "exit": "Выход",
        "exit_app": "Выйти из приложения", "settings_title": "Настройки",
        "hk_mic": "Микрофон", "hk_audio": "Смена устройства", "hk_deafen": "Весь звук",
        "mic_sound": "Звуковые сигналы", "sound_vol": "Громкость сигнала",
        "on": "Включён", "off": "Выключен", "theme_lbl": "Тема оформления",
        "light": "Светлая", "dark": "Тёмная", "lang_lbl": "Язык интерфейса",
        "accent_lbl": "Акцентный цвет", "record": "Задать", "press_key": "Нажмите клавишу...",
        "not_set": "Не назначена", "none": "—", "save": "Сохранить", "cancel": "Отмена",
    },
    "en": {
        "st_sound_on": "Sound on", "st_sound_off": "Sound muted",
        "st_mic_on": "Mic on", "st_mic_off": "Mic muted",
        "mute_mic": "Mute microphone", "unmute_mic": "Unmute microphone",
        "cycle_audio": "Cycle playback device", "playback_hdr": "Output device",
        "deafen_row": "Mute all sound", "undeafen_row": "Unmute all sound",
        "mixer_title": "Volume Mixer", "vol_params": "Volume settings",
        "mixer_empty": "No active applications", "sys_sounds": "System sounds",
        "win_sound": "Windows Sound", "press_short": "Press", "mics_hdr": "Microphone",
        "autostart": "Start with Windows", "settings": "Settings", "exit": "Exit",
        "exit_app": "Exit application", "settings_title": "Settings",
        "hk_mic": "Microphone", "hk_audio": "Switch device", "hk_deafen": "Mute all",
        "mic_sound": "Sound signals", "sound_vol": "Alert volume",
        "on": "Enabled", "off": "Disabled", "theme_lbl": "Appearance theme",
        "light": "Light", "dark": "Dark", "lang_lbl": "Interface language",
        "accent_lbl": "Accent color", "record": "Set", "press_key": "Press a key...",
        "not_set": "Not set", "none": "—", "save": "Save", "cancel": "Cancel",
    }
}

THEMES = {
    "dark": {
        "bg": "#242424", "card": "#2D2D2D", "hover": "#353535",
        "sep": "#303030", "btn": "#404040", "badge": "#1f1f1f",
        "text": "#ffffff", "sub": "#cfcfcf", "hdr": "#ffffff",
        "mic_on": "#30d158", "mic_off": "#ff453a", "dark_titlebar": 1
    },
    "light": {
        "bg": "#f3f3f3", "card": "#ffffff", "hover": "#e6e6e6",
        "sep": "#d4d4d4", "btn": "#d8d8d8", "badge": "#dedede",
        "text": "#1a1a1a", "sub": "#4a4a4a", "hdr": "#1a1a1a",
        "mic_on": "#16a34a", "mic_off": "#ff453a", "dark_titlebar": 0
    }
}

DEFAULT_CONFIG = {
    "mute": "", "cycle_audio": "", "deafen": "",
    "theme": "dark", "lang": "ru", "mic_sound": True, "sound_volume": 60
}

RED_HEX = "#ff453a"

# ---------------------------------------------------------------------------
# Глобальные горячие клавиши через штатный WinAPI RegisterHotKey
# ---------------------------------------------------------------------------
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x4000
WM_HOTKEY, WM_APP = 0x0312, 0x8000

NAMED_VKS = {
    "space": 0x20, "enter": 0x0D, "tab": 0x09, "backspace": 0x08,
    "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23,
    "page up": 0x21, "page down": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "pause": 0x13, "print screen": 0x2C, "scroll lock": 0x91,
    ";": 0xBA, "=": 0xBB, ",": 0xBC, "-": 0xBD, ".": 0xBE,
    "/": 0xBF, "`": 0xC0, "[": 0xDB, "\\": 0xDC, "]": 0xDD, "'": 0xDE,
    "num *": 0x6A, "num +": 0x6B, "num -": 0x6D, "num .": 0x6E, "num /": 0x6F,
}
for _i in range(10):
    NAMED_VKS[f"num {_i}"] = 0x60 + _i
VK_NAMES = {v: k for k, v in NAMED_VKS.items()}
MODIFIER_VKS = {0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C, 0x14, 0x90}


def name_to_vk(name):
    name = name.strip().lower()
    if len(name) == 1 and (name.isdigit() or ("a" <= name <= "z")):
        return ord(name.upper())
    if name.startswith("f") and name[1:].isdigit() and 1 <= int(name[1:]) <= 24:
        return 0x70 + int(name[1:]) - 1
    return NAMED_VKS.get(name)


def vk_to_name(vk):
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk).lower()
    if 0x70 <= vk <= 0x87:
        return f"f{vk - 0x70 + 1}"
    return VK_NAMES.get(vk)


def parse_hotkey(text):
    if not text:
        return None
    mods, vk = 0, None
    for part in text.lower().replace(" + ", "+").split("+"):
        part = part.strip()
        if part in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif part == "alt":
            mods |= MOD_ALT
        elif part == "shift":
            mods |= MOD_SHIFT
        elif part:
            vk = name_to_vk(part)
            if vk is None:
                return None
    if vk is None:
        return None
    return mods, vk


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                ("time", wintypes.DWORD), ("pt", wintypes.POINT)]


class HotkeyManager:
    def __init__(self, on_trigger):
        self.on_trigger = on_trigger
        self._pending = {}
        self._lock = threading.Lock()
        self._tid = None
        self._ready = threading.Event()
        self._user32 = ctypes.windll.user32
        self._user32.RegisterHotKey.argtypes = [wintypes.HWND, c_int, wintypes.UINT, wintypes.UINT]
        self._user32.UnregisterHotKey.argtypes = [wintypes.HWND, c_int]
        self._user32.GetMessageW.argtypes = [POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        self._user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self._user32.PeekMessageW.argtypes = [POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        threading.Thread(target=self._loop, daemon=True).start()
        self._ready.wait(2)

    def _loop(self):
        msg = MSG()
        self._user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._tid = ctypes.windll.kernel32.GetCurrentThreadId()
        self._ready.set()
        registered = []
        while self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                try:
                    self.on_trigger(int(msg.wParam))
                except Exception:
                    pass
            elif msg.message == WM_APP:
                for hid in registered:
                    self._user32.UnregisterHotKey(None, hid)
                registered = []
                with self._lock:
                    items = dict(self._pending)
                for hid, text in items.items():
                    parsed = parse_hotkey(text)
                    if not parsed:
                        continue
                    mods, vk = parsed
                    if self._user32.RegisterHotKey(None, hid, mods | MOD_NOREPEAT, vk):
                        registered.append(hid)
        for hid in registered:
            self._user32.UnregisterHotKey(None, hid)

    def update(self, mapping):
        with self._lock:
            self._pending = dict(mapping)
        if self._tid:
            self._user32.PostThreadMessageW(self._tid, WM_APP, 0, 0)

    def stop(self):
        if self._tid:
            self._user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)


def load_config():
    path = CONFIG_PATH if os.path.exists(CONFIG_PATH) else (
        LEGACY_CONFIG_PATH if os.path.exists(LEGACY_CONFIG_PATH) else None)
    if path:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            data.pop("accent_color", None)
            return {**DEFAULT_CONFIG, **data}
        except Exception:
            pass
    return DEFAULT_CONFIG.copy()


def save_config(cfg):
    try:
        cfg = {k: v for k, v in cfg.items() if k != "accent_color"}
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


config = load_config()


def tr(key, lang_code=None):
    lng = lang_code or config.get("lang", "ru")
    return STRINGS.get(lng, STRINGS["ru"]).get(key, key)


def system_is_light():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return bool(winreg.QueryValueEx(k, "AppsUseLightTheme")[0])
    except Exception:
        return False


def system_accent():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Accent") as k:
            pal = bytes(winreg.QueryValueEx(k, "AccentPalette")[0])
        if len(pal) >= 32:
            i = (4 if system_is_light() else 1) * 4
            return "#%02x%02x%02x" % (pal[i], pal[i + 1], pal[i + 2])
    except Exception:
        pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\DWM") as k:
            v = int(winreg.QueryValueEx(k, "AccentColor")[0]) & 0xFFFFFFFF
        return "#%02x%02x%02x" % (v & 255, (v >> 8) & 255, (v >> 16) & 255)
    except Exception:
        return "#005fb8" if system_is_light() else "#4cc2ff"


def read_system_theme():
    return system_is_light(), system_accent()


def _lum(h):
    r, g, b = (int(h[i:i + 2], 16) for i in (1, 3, 5))
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0


def get_theme_colors(theme_name=None, accent_hex=None):
    light = system_is_light()
    t = THEMES["light" if light else "dark"].copy()
    acc = system_accent()
    t["accent"] = acc
    t["accent_fg"] = "#ffffff" if _lum(acc) < 0.55 else "#111111"
    return t


def _taskbar_is_light():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "SystemUsesLightTheme")[0] == 1
    except Exception:
        return False


def mix(c1, c2, t):
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


# ---------------------------------------------------------------------------
# Звуки
# ---------------------------------------------------------------------------
def _build_fallback_wav(notes):
    rate = 44100
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = bytearray()
        for freq, dur in notes:
            n = int(rate * dur)
            for i in range(n):
                t = i / rate
                env = min(1.0, (i / n) * 18.0) * math.exp(-(i / n) * 5.5)
                val = math.sin(2 * math.pi * freq * t)
                sample = int(max(-32767, min(32767, val * env * 18000)))
                frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


TMP_DIR = tempfile.gettempdir()
GEN_UNMUTE = os.path.join(TMP_DIR, "as_unmute_fb.wav")
GEN_MUTE = os.path.join(TMP_DIR, "as_mute_fb.wav")
try:
    with open(GEN_UNMUTE, "wb") as _f:
        _f.write(_build_fallback_wav([(587.33, 0.075), (880.00, 0.115)]))
    with open(GEN_MUTE, "wb") as _f:
        _f.write(_build_fallback_wav([(783.99, 0.075), (523.25, 0.115)]))
except Exception:
    pass


def get_resource_path(filename):
    """1) рядом с .exe / скриптом (sys.executable); 2) временная папка PyInstaller (sys._MEIPASS)."""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    p = os.path.join(base, filename)
    if os.path.isfile(p):
        return p
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p2 = os.path.join(meipass, filename)
        if os.path.isfile(p2):
            return p2
    return p


def _resolve_sound(filename, fallback):
    p = get_resource_path(filename)
    try:
        if os.path.isfile(p) and os.path.getsize(p) > 100:
            return p
    except Exception:
        pass
    return fallback


def _get_scaled_wav(src_path, vol_percent):
    gain = max(0.0, min(1.0, vol_percent / 100.0))
    if gain >= 0.99:
        return src_path
    out_path = os.path.join(TMP_DIR, f"as_scaled_{os.path.basename(src_path)}")
    try:
        with wave.open(src_path, "rb") as rf:
            params = rf.getparams()
            raw = rf.readframes(rf.getnframes())
        if params.sampwidth == 2:
            samples = array.array("h")
            samples.frombytes(raw)
            for i in range(len(samples)):
                samples[i] = int(samples[i] * gain)
            scaled_raw = samples.tobytes()
        else:
            scaled_raw = raw
        with wave.open(out_path, "wb") as wf:
            wf.setparams(params)
            wf.writeframes(scaled_raw)
        return out_path
    except Exception:
        return src_path


def play_mic_tone(muted, custom_vol=None):
    if custom_vol is None and not config.get("mic_sound", True):
        return
    vol = custom_vol if custom_vol is not None else config.get("sound_volume", 60)
    if vol <= 0:
        return
    src = _resolve_sound("mute.wav" if muted else "unmute.wav", GEN_MUTE if muted else GEN_UNMUTE)
    play_path = _get_scaled_wav(src, vol)
    try:
        winsound.PlaySound(play_path, winsound.SND_FILENAME | winsound.SND_ASYNC)
    except Exception:
        pass


def _wav_ms(path):
    try:
        with wave.open(path, "rb") as wf:
            return int(wf.getnframes() * 1000 / wf.getframerate())
    except Exception:
        pass
    try:
        with open(path, "rb") as f:
            head = f.read(44)
        byte_rate = struct.unpack("<I", head[28:32])[0]
        return int((os.path.getsize(path) - 44) * 1000 / max(1, byte_rate))
    except Exception:
        return 600


def _find_sound(kind):
    _p = get_resource_path(kind + ".wav")
    try:
        if os.path.isfile(_p) and os.path.getsize(_p) > 100:
            return _p
    except Exception:
        pass
    folders = []
    for f in (BASE_DIR, RES_DIR, os.path.dirname(os.path.abspath(__file__)), os.getcwd()):
        if f and f not in folders and os.path.isdir(f):
            folders.append(f)
    cands = []
    for folder in folders:
        try:
            names = os.listdir(folder)
        except Exception:
            continue
        for fn in names:
            if fn.lower().endswith(".wav"):
                cands.append((os.path.join(folder, fn), "".join(ch for ch in fn[:-4].lower() if ch.isalpha())))
    for path, norm in cands:
        if norm == kind and os.path.getsize(path) > 100:
            return path
    for path, norm in cands:
        if os.path.getsize(path) <= 100 or norm in ("mute", "unmute"):
            continue
        if kind == "undeafen" and ("undeaf" in norm or "undef" in norm):
            return path
        if kind == "deafen" and "deaf" in norm and "undeaf" not in norm:
            return path
    _dbg(f"[sound] {kind}.wav НЕ НАЙДЕН. Искал в: {folders}. WAV-файлы там: {[p for p, _ in cands]}")
    return None


def play_deafen_tone(deafened):
    if not config.get("mic_sound", True):
        return 0
    vol = config.get("sound_volume", 60)
    if vol <= 0:
        return 0
    src = _find_sound("deafen" if deafened else "undeafen")
    if not src:
        return 0
    play_path = _get_scaled_wav(src, vol)
    try:
        winsound.PlaySound(play_path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except Exception as e:
        _dbg(f"[sound] не удалось проиграть {play_path}: {e}")
        return 0
    return _wav_ms(play_path)


# ---------------------------------------------------------------------------
# Автозапуск
# ---------------------------------------------------------------------------
def is_autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_NAME)
            return APP_PATH.lower() in val.lower()
    except Exception:
        return False


def remove_legacy_autostart():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            for old in OLD_APP_NAMES:
                try:
                    winreg.DeleteValue(key, old)
                except Exception:
                    pass
    except Exception:
        pass


def toggle_autostart():
    remove_legacy_autostart()
    enable = not is_autostart_enabled()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enable:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, f'"{APP_PATH}"')
            else:
                winreg.DeleteValue(key, APP_NAME)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Аудио (pycaw / comtypes)
# ---------------------------------------------------------------------------
_AUDIO_LOCK = threading.RLock()
MENU_BAR_H = px(34)


_ENUM_TLS = threading.local()
_DEV_CACHE = {}
_DEV_TTL = 3.0


def enumerator():
    # COM-объекты привязаны к apartment потока -> один перечислитель на поток
    en = getattr(_ENUM_TLS, "en", None)
    if en is not None:
        return en
    try:
        comtypes.CoInitialize()
    except Exception:
        pass
    en = CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, CLSCTX_ALL)
    _ENUM_TLS.en = en
    return en


def invalidate_device_cache():
    _DEV_CACHE.clear()


def _all_names():
    try:
        return {d.id: d.FriendlyName for d in AudioUtilities.GetAllDevices()}
    except Exception:
        return {}


def _valid_name(n):
    return isinstance(n, str) and len(n.strip()) >= 2


def _friendly_name(dev, dev_id, names):
    n = names.get(dev_id)
    if _valid_name(n):
        return n
    for fn in (lambda: AudioUtilities.CreateDevice(dev).FriendlyName,
               lambda: AudioUtilities.CreateDevice(dev_id).FriendlyName):
        try:
            n = fn()
            if _valid_name(n):
                return n
        except Exception:
            pass
    return dev_id


def list_devices(flow):
    with _AUDIO_LOCK:
        hit = _DEV_CACHE.get(flow)
        if hit and time.monotonic() - hit[0] < _DEV_TTL:
            return list(hit[1])
        res = _list_devices(flow)
        if res:
            _DEV_CACHE[flow] = (time.monotonic(), res)
        return list(res)


def _list_devices(flow):
    try:
        en = enumerator()
        col = en.EnumAudioEndpoints(flow, ACTIVE)
        names = _all_names()
        result = []
        for i in range(col.GetCount()):
            dev = col.Item(i)
            dev_id = dev.GetId()
            result.append((dev_id, _friendly_name(dev, dev_id, names)))
            del dev
        del col
        return result
    except Exception:
        return []


def default_id(flow):
    with _AUDIO_LOCK:
        try:
            return enumerator().GetDefaultAudioEndpoint(flow, 1).GetId()
        except Exception:
            return None


def set_default_bg(dev_id, callback=None):
    def worker():
        try:
            comtypes.CoInitialize()
            policy = CoCreateInstance(CLSID_PolicyConfig, IPolicyConfig, CLSCTX_ALL)
            for role in (0, 1, 2):
                policy.SetDefaultEndpoint(dev_id, role)
            del policy
        except Exception:
            pass
        invalidate_device_cache()
        if callback:
            callback()
    threading.Thread(target=worker, daemon=True).start()


def cycle_render_bg(callback=None):
    def worker():
        devices = list_devices(RENDER)
        if len(devices) >= 2:
            cur = default_id(RENDER)
            ids = [dev_id for dev_id, _name in devices]
            next_idx = (ids.index(cur) + 1) % len(ids) if cur in ids else 0
            try:
                comtypes.CoInitialize()
                policy = CoCreateInstance(CLSID_PolicyConfig, IPolicyConfig, CLSCTX_ALL)
                for role in (0, 1, 2):
                    policy.SetDefaultEndpoint(ids[next_idx], role)
            except Exception:
                pass
        if callback:
            callback()
    threading.Thread(target=worker, daemon=True).start()


def mic_volume():
    dev = enumerator().GetDefaultAudioEndpoint(CAPTURE, 1)
    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(iface, POINTER(IAudioEndpointVolume))


def is_muted():
    try:
        with _AUDIO_LOCK:
            return bool(mic_volume().GetMute())
    except Exception:
        return False


def render_volume():
    dev = enumerator().GetDefaultAudioEndpoint(RENDER, 1)
    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(iface, POINTER(IAudioEndpointVolume))


def endpoint_audio(flow, keep=False):
    dev = enumerator().GetDefaultAudioEndpoint(flow, 1)
    vol = cast(dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None), POINTER(IAudioEndpointVolume))
    meter = None
    try:
        meter = cast(dev.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None), POINTER(IAudioMeterInformation))
    except Exception:
        meter = None
    client = None
    if keep and flow == CAPTURE:
        try:
            client = cast(dev.Activate(IAudioClient._iid_, CLSCTX_ALL, None), POINTER(IAudioClient))
            fmt = client.GetMixFormat()
            client.Initialize(0, 0, 10000000, 0, fmt, None)
            client.Start()
        except Exception:
            client = None
    return vol, meter, client


_PHONES_CACHE = {}
_PENDING_OUT = [None]
_APP_INSTANCE = [None]


def _out_is_phones():
    try:
        cur = default_id(RENDER)
        if cur not in _PHONES_CACHE:
            nm = dict(list_devices(RENDER)).get(cur, "") or ""
            n = nm.lower()
            _PHONES_CACHE[cur] = any(k in n for k in ("науш", "head", "гарнит"))
        return _PHONES_CACHE[cur]
    except Exception:
        return False


def session_info(s):
    p = None
    try:
        p = s.Process
    except Exception:
        pass
    if p is None:
        pid = 0
        try:
            pid = int(s.ProcessId)
        except Exception:
            pass
        if pid == 0:
            return tr("sys_sounds"), None
        try:
            dn = s.DisplayName
        except Exception:
            dn = ""
        return (dn or f"PID {pid}"), None
    try:
        name = p.name()
    except Exception:
        name = ""
    try:
        path = p.exe()
    except Exception:
        path = None
    if not name:
        try:
            dn = s.DisplayName
        except Exception:
            dn = ""
        if not dn and path:
            dn = os.path.basename(path)
        if not dn:
            dn = f"PID {getattr(p, 'pid', '')}"
        try:
            ip = s._ctl.GetIconPath()
            if ip and not path:
                ip = ip.split(",")[0].strip('"')
                path = ip if os.path.exists(ip) else None
        except Exception:
            pass
        name = dn
    if name.lower().endswith(".exe"):
        name = name[:-4]
    alias = {"steamwebhelper": "steam", "steamservice": "steam", "steamclient": "steam"}
    if name.lower() in alias:
        name = "Steam"
        try:
            par = p
            for _ in range(6):
                par = par.parent()
                if par is None:
                    break
                if par.name().lower() == "steam.exe":
                    path = par.exe()
                    break
        except Exception:
            pass
        if not path:
            for pf in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
                if pf and os.path.exists(os.path.join(pf, "Steam", "steam.exe")):
                    path = os.path.join(pf, "Steam", "steam.exe")
                    break
    return name[:1].upper() + name[1:], path


class SessionGroup:
    """Все аудиосессии одного приложения как один «эндпоинт» для слайдера."""
    def __init__(self, sessions):
        self.vols, self.meters = [], []
        for s in sessions:
            try:
                self.vols.append(s.SimpleAudioVolume)
            except Exception:
                continue
            try:
                self.meters.append(s._ctl.QueryInterface(IAudioMeterInformation))
            except Exception:
                pass

    def GetMasterVolumeLevelScalar(self):
        return float(self.vols[0].GetMasterVolume())

    def SetMasterVolumeLevelScalar(self, v, _ctx=None):
        for x in self.vols:
            x.SetMasterVolume(v, None)

    def GetMute(self):
        return bool(self.vols[0].GetMute())

    def SetMute(self, m, _ctx=None):
        with _AUDIO_LOCK:
            for x in self.vols:
                x.SetMute(1 if m else 0, None)

    def GetPeakValue(self):
        peak = 0.0
        for m in self.meters:
            try:
                peak = max(peak, float(m.GetPeakValue()))
            except Exception:
                pass
        return peak


# ---------------------------------------------------------------------------
# Векторная графика: SVG-глифы -> QPixmap (devicePixelRatio) и QPainter-иконки
# ---------------------------------------------------------------------------
def _glyph_body(kind, col, sw):
    s = (f'fill="none" stroke="{col}" stroke-width="{sw}" stroke-linecap="round" '
         f'stroke-linejoin="round"')
    if kind == "mic":
        return (f'<g {s}><rect x="10" y="4" width="6" height="10" rx="3"/>'
                f'<path d="M19 12.5 A6 5.5 0 0 1 7 12.5"/>'
                f'<path d="M13 18 V21"/><path d="M9.5 21 H16.5"/></g>')
    if kind == "phones":
        return (f'<g {s}><path d="M5 12 A8 8 0 0 1 21 12"/>'
                f'<rect x="4.5" y="12" width="4" height="8.5" rx="1.8"/>'
                f'<rect x="17.5" y="12" width="4" height="8.5" rx="1.8"/></g>')
    if kind == "box":
        s2 = s
        return (f'<g {s2}><rect x="6" y="3" width="14" height="20" rx="2.6"/>'
                f'<circle cx="13" cy="15" r="3.8"/></g>'
                f'<circle cx="13" cy="7.6" r="1.2" fill="{col}"/>')
    nw = {"speaker0": 0, "speaker1": 1}.get(kind, 2)
    d1, d2 = 5 * math.cos(math.radians(45)), 9 * math.cos(math.radians(45))
    w1 = f'<path d="M{13 + d1:.4f} {13 - d1:.4f} A5 5 0 0 1 {13 + d1:.4f} {13 + d1:.4f}"/>'
    w2 = f'<path d="M{13 + d2:.4f} {13 - d2:.4f} A9 9 0 0 1 {13 + d2:.4f} {13 + d2:.4f}"/>'
    return (f'<g {s}><path d="M4 9.5 L8 9.5 L13 5.5 L13 20.5 L8 16.5 L4 16.5 Z"/>'
            + (w1 if nw >= 1 else "") + (w2 if nw >= 2 else "") + '</g>')


def glyph_svg(kind, col, sw=1.3, vb=(0, 0, 26)):
    vx, vy, vs = vb
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vx} {vy} {vs} {vs}">'
            f'{_glyph_body(kind, col, sw)}</svg>')


_GLYPH_CACHE = {}
_FONT_GLYPHS = {"mic": "\uE720", "speaker": "\uE767", "speaker0": "\uE993", "speaker1": "\uE994",
                "speaker2": "\uE995", "speaker_mute": "\uE992", "box": "\uE7F5", "phones": "\uE7F6"}


def speaker_glyph_kind(level, mute=False):
    """Единая шкала глифов динамика по громкости активного устройства вывода:
    0% -> \uE992 (без волн), 1-33% -> \uE993 (1 волна), 34-66% -> \uE994 (2 волны),
    67-100% -> \uE995 (3 волны). Флаг mute глиф не меняет: в состоянии Mute рисуется тот же
    глиф с его текущим числом волн, а выключенность передаётся цветом и перечёркиванием."""
    try:
        pv = int(round(float(level) * 100.0))
    except Exception:
        pv = 0
    if pv <= 0:
        return "speaker_mute"
    return "speaker0" if pv <= 33 else ("speaker1" if pv <= 66 else "speaker2")


def effective_mute(level, muted=False):
    """Единое правило Mute для всех трёх индикаторов: звук выключен, если включён Mute
    ИЛИ громкость ползунка уведена в 0%."""
    if muted:
        return True
    try:
        return int(round(float(level) * 100.0)) <= 0
    except Exception:
        return False


def _icon_font(size):
    f = QFont("Segoe Fluent Icons")
    f.setFamilies(["Segoe Fluent Icons", "Segoe MDL2 Assets"])
    f.setPixelSize(max(1, int(round(size * 0.82))))
    f.setStyleStrategy(QFont.PreferAntialias)
    return f


def draw_glyph(p, kind, rect, color, mute=False):
    """Прямой текстовый рендер глифа Segoe Fluent Icons на виджете (без QPixmap/QIcon)."""
    p.save()
    p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
    p.setFont(_icon_font(rect.width()))
    p.setPen(QColor(color))
    p.drawText(rect, int(Qt.AlignCenter), _FONT_GLYPHS[kind])
    if mute:
        sc = rect.width() / 26.0
        a = QPointF(rect.left() + 4.5 * sc, rect.top() + 4 * sc)
        b = QPointF(rect.left() + 21.5 * sc, rect.top() + 22 * sc)
        p.setPen(QPen(QColor(color), max(1.0, 1.3 * sc), Qt.SolidLine, Qt.RoundCap))
        p.drawLine(a, b)
    p.restore()


_VEC_CACHE = {}


def _glyph_vec_paths(kind, size, mute, cutout):
    """Векторные контуры глифа (центр в 0,0) и линии mute; кэшируются."""
    key = (kind, int(round(size * 100)), bool(mute), bool(cutout))
    if key in _VEC_CACHE:
        return _VEC_CACHE[key]
    from PySide6.QtGui import QFontMetricsF, QPainterPathStroker
    f = _icon_font(size)
    fm = QFontMetricsF(f)
    ch = _FONT_GLYPHS[kind]
    gp = QPainterPath()
    gp.addText(-fm.horizontalAdvance(ch) / 2.0, -fm.height() / 2.0 + fm.ascent(), f, ch)
    line = None
    if mute:
        sc = size / 26.0
        if cutout:
            a, b = QPointF((4 - 13) * sc, (3.5 - 13) * sc), QPointF((22 - 13) * sc, (22.5 - 13) * sc)
            lw = 1.3 * sc
        else:
            a, b = QPointF((4.5 - 13) * sc, (4 - 13) * sc), QPointF((21.5 - 13) * sc, (22 - 13) * sc)
            lw = max(1.0, 1.3 * sc)
        lp = QPainterPath(a)
        lp.lineTo(b)
        st = QPainterPathStroker()
        st.setCapStyle(Qt.RoundCap)
        if cutout:
            st.setWidth(1.3 * 2.6 * sc)
            gp = gp.subtracted(st.createStroke(lp))
        st.setWidth(lw)
        line = st.createStroke(lp)
    _VEC_CACHE[key] = (gp, line)
    return gp, line


def draw_glyph_vector(p, kind, rect, color, mute=False, scale=1.0, cutout=False):
    """Глиф шрифта как векторный QPainterPath, масштаб вокруг центра rect (без растра)."""
    gp, line = _glyph_vec_paths(kind, rect.width(), mute, cutout)
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    p.translate(rect.center())
    p.scale(scale, scale)
    p.setPen(Qt.NoPen)
    p.fillPath(gp, QColor(color))
    if line is not None:
        p.fillPath(line, QColor(color))
    p.restore()


def glyph_pixmap(kind, color, mute, size, dpr=1.0, vb=(0, 0, 26), sw=1.3):
    """SVG -> QSvgRenderer -> QPixmap с учётом devicePixelRatio; перечёркивание с прозрачным зазором."""
    key = (kind, color, bool(mute), size, round(dpr * 100), vb, sw)
    if key in _GLYPH_CACHE:
        return _GLYPH_CACHE[key]
    n = max(1, int(round(size * dpr)))
    pm = QPixmap(n, n)
    pm.fill(Qt.transparent)
    pm.setDevicePixelRatio(dpr)
    p = QPainter(pm)
    p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
    _ch = _FONT_GLYPHS.get(kind)
    if _ch:
        # системный иконочный шрифт Windows вместо ручных примитивов
        vb, sw = (0, 0, 26), 1.3
        p.setPen(QColor(color))
        p.setFont(_icon_font(size))
        p.drawText(QRectF(0, 0, size, size), int(Qt.AlignCenter), _ch)
    else:
        rend = QSvgRenderer(QByteArray(glyph_svg(kind, color, sw, vb).encode("utf-8")))
        rend.render(p, QRectF(0, 0, size, size))
    if mute:
        vx, vy, vs = vb
        sc = size / float(vs)
        (ax, ay), (bx, by) = ((5, 5), (21, 22)) if kind == "mic" else ((4, 3.5), (22, 22.5))
        a = QPointF((ax - vx) * sc, (ay - vy) * sc)
        b = QPointF((bx - vx) * sc, (by - vy) * sc)
        p.setCompositionMode(QPainter.CompositionMode_DestinationOut)
        p.setPen(QPen(QColor(0, 0, 0, 255), sw * 2.6 * sc, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(a, b)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.setPen(QPen(QColor(color), sw * sc, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(a, b)
    p.end()
    _GLYPH_CACHE[key] = pm
    return pm


_TRAY_CACHE = {}


def _tray_glyph_pixmap(kind, color, mute, size):
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QImage
    from PySide6.QtGui import QPainterPath
    base_size = size
    S = base_size
    scale_factor = max(2.0, QApplication.primaryScreen().devicePixelRatio())
    pm = QPixmap(int(base_size * scale_factor), int(base_size * scale_factor))
    pm.setDevicePixelRatio(scale_factor)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
    f = QFont("Segoe Fluent Icons")
    f.setFamilies(["Segoe Fluent Icons", "Segoe MDL2 Assets"])
    f.setPixelSize(int(base_size * 0.96))
    f.setWeight(QFont.Medium)
    f.setStyleStrategy(QFont.PreferAntialias)
    path = QPainterPath()
    path.addText(0, 0, f, _FONT_GLYPHS[kind])
    br = path.boundingRect()
    path.translate(S / 2.0 - br.center().x(), S / 2.0 - br.center().y())
    p.setPen(Qt.NoPen)
    p.setBrush(Qt.NoBrush)
    p.fillPath(path, QColor(color))
    p.fillPath(path, QColor(color))
    if mute:
        sc = S / 26.0
        a, b = QPointF(4.5 * sc, 4 * sc), QPointF(21.5 * sc, 22 * sc)
        p.setCompositionMode(QPainter.CompositionMode_DestinationOut)
        p.setPen(QPen(QColor(0, 0, 0, 255), S * 0.16, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(a, b)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.setPen(QPen(QColor(color), S * 0.065, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(a, b)
    p.end()
    return pm


def make_settings_window_icon(color="#FFFFFF"):
    from PySide6.QtCore import QRect
    icon = QIcon()
    for s in (16, 24, 32, 48, 64):
        pm = QPixmap(s, s)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        f = QFont("Segoe Fluent Icons")
        f.setFamilies(["Segoe Fluent Icons", "Segoe MDL2 Assets"])
        f.setPixelSize(int(s * 0.80))
        f.setStyleStrategy(QFont.PreferAntialias)
        p.setFont(f)
        p.setPen(QColor(color))
        p.drawText(QRect(0, 0, s, s), Qt.AlignCenter, "\uE720")
        p.end()
        icon.addPixmap(pm)
    return icon


def make_tray_icon(muted, out_muted):
    """Приоритет 1: mic mute -> красный перечёркнутый микрофон; 2: out mute -> красный перечёркнутый
    динамик; норма -> белый (#1A1A1A на светлой панели) контурный микрофон."""
    light = _taskbar_is_light()
    key = (bool(muted), bool(out_muted), light)
    if key in _TRAY_CACHE:
        return _TRAY_CACHE[key]
    mic = bool(muted) or not out_muted
    red = bool(muted) or bool(out_muted)
    col = "#FF4D4F" if red else ("#1A1A1A" if light else "#FFFFFF")  # чисто белый на тёмной панели
    if mic:
        x0, y0, x1, y1 = (5, 5, 21, 22) if muted else (7, 4, 19, 21)
    else:
        x0, y0, x1, y1 = 4, 3.5, 22, 22.5
    pad = 1.2
    side = max(x1 - x0, y1 - y0) + 2 * pad
    vb = ((x0 + x1) / 2.0 - side / 2.0, (y0 + y1) / 2.0 - side / 2.0, side)
    icon = QIcon()
    # толщина 1.85 px для базовой сетки 24x24, пересчитанная в единицы viewBox
    sw = 1.85 * side / 24.0
    for s in (16, 20, 24, 32, 40, 48):
        icon.addPixmap(_tray_glyph_pixmap("mic" if mic else "speaker", col, red, s))
    _TRAY_CACHE[key] = icon
    return icon


def make_tray_device_icon(phones, level=1.0, mute=False):
    """Иконка активного устройства вывода (наушники/динамики) тем же генератором, с учётом темы."""
    em = effective_mute(level, mute)
    light = _taskbar_is_light()
    kind = "phones" if phones else speaker_glyph_kind(level)
    key = ("dev", kind, light, em)
    if key in _TRAY_CACHE:
        return _TRAY_CACHE[key]
    col = "#FF4D4F" if em else ("#1A1A1A" if light else "#FFFFFF")
    icon = QIcon()
    for s in (16, 20, 24, 32, 40, 48):
        icon.addPixmap(_tray_glyph_pixmap(kind, col, em, s))
    _TRAY_CACHE[key] = icon
    return icon


def make_app_icon():
    p = get_resource_path("icon.ico")
    if os.path.isfile(p):
        ic = QIcon(p)
        if not ic.isNull():
            return ic
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
           '<rect x="0" y="0" width="64" height="64" rx="14" fill="#242424"/>'
           '<rect x="24" y="11" width="16" height="24" rx="8" fill="#FFFFFF"/>'
           '<g fill="none" stroke="#FFFFFF" stroke-width="3.4" stroke-linecap="round">'
           '<path d="M46 33 A14 13 0 0 1 18 33"/><path d="M32 46 V53"/><path d="M25 53 H39"/></g></svg>')
    ic = QIcon()
    rend = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    for s in (16, 32, 48, 64, 128):
        pm = QPixmap(s, s)
        pm.fill(Qt.transparent)
        pp = QPainter(pm)
        pp.setRenderHint(QPainter.Antialiasing)
        rend.render(pp, QRectF(0, 0, s, s))
        pp.end()
        ic.addPixmap(pm)
    return ic


def draw_action_icon(p, kind, rect, color, lwscale=1.0):
    """Тонкие контурные иконки 16x16 (линия ~1.3 px) чистым векторным QPainter."""
    k = rect.width() / 16.0
    ox, oy = rect.left(), rect.top()

    def P(x, y):
        return QPointF(ox + x * k, oy + y * k)
    p.save()
    p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
    pen = QPen(QColor(color), 1.3 * k * lwscale, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    if kind in ("close", "reset"):
        p.drawLine(P(4, 4), P(12, 12))
        p.drawLine(P(12, 4), P(4, 12))
    elif kind == "edit":
        p.drawPolyline(QPolygonF([P(3, 13), P(3.8, 9.8), P(10.6, 3), P(13, 5.4), P(6.2, 12.2), P(3, 13)]))
        p.drawLine(P(9.2, 4.4), P(11.6, 6.8))
    elif kind == "sound":
        p.setPen(QPen(QColor(color), 1.25 * k * lwscale, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawRoundedRect(QRectF(P(3.6, 1.6), P(12.4, 14.4)), 1.6 * k, 1.6 * k)
        p.setBrush(QColor(color))
        p.setPen(Qt.NoPen)
        p.drawEllipse(P(8, 4.6), 0.75 * k, 0.75 * k)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(color), 1.25 * k * lwscale, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawEllipse(P(8, 9.6), 2.5 * k, 2.5 * k)
    elif kind == "phones":
        p.drawArc(QRectF(P(2.6, 2.2), P(13.4, 13.4)), 0, 180 * 16)
        for x0_ in (2.2, 10.4):
            p.drawRoundedRect(QRectF(P(x0_, 8.2), P(x0_ + 3.4, 13.8)), 1.2 * k, 1.2 * k)
    elif kind == "mic":
        p.drawRoundedRect(QRectF(P(5.8, 1.6), P(10.2, 9.4)), 2.2 * k, 2.2 * k)
        p.drawArc(QRectF(P(3.6, 4.2), P(12.4, 12.4)), 180 * 16, 180 * 16)
        p.drawLine(P(8, 12.2), P(8, 14.6))
        p.drawLine(P(5.6, 14.6), P(10.4, 14.6))
    elif kind == "gear":
        pts = []
        for i in range(8):
            b = i * 45.0
            for da, r in ((-15, 5.2), (-10, 7.0), (10, 7.0), (15, 5.2)):
                a = math.radians(b + da)
                pts.append(P(8 + r * math.cos(a), 8 + r * math.sin(a)))
        p.drawPolygon(QPolygonF(pts))
        p.drawEllipse(P(8, 8), 2.2 * k, 2.2 * k)
    p.restore()


def paint_thumb(p, kx, cy, U, bg, acc, k, Rd=10):
    """Двухслойный бегунок WinUI 3: графитовое/белое кольцо + акцентный кружок радиуса k*R."""
    dark = bg < "#80"
    ring, edge = ("#383838", "#4D4D4D") if dark else ("#FFFFFF", "#CCCCCC")
    R = Rd * U
    shadow = mix(bg, "#000000", 0.45 if dark else 0.22)
    p.setPen(Qt.NoPen)
    for col, r, dy in ((shadow, R, 1.2 * U), (edge, R, 0), (ring, R - 0.8 * U, 0), (acc, R * k, 0)):
        p.setBrush(QColor(col))
        p.drawEllipse(QPointF(kx, cy + dy), r, r)


def round_corners(widget):
    try:
        hwnd = int(widget.winId())
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
    except Exception:
        pass


def mklabel(text="", fg="#ffffff", size=10, bold=False, parent=None):
    l = QLabel(text, parent)
    l._fg, l._sz, l._bold = fg, size, bold
    restyle(l)
    return l


def restyle(l, fg=None, bold=None, size=None):
    if fg is not None:
        l._fg = fg
    if bold is not None:
        l._bold = bold
    if size is not None:
        l._sz = size
    wt = "600" if l._bold == "semi" else ('bold' if l._bold else 'normal')
    l.setStyleSheet(f"color:{l._fg};background:transparent;font-family:'Segoe UI Variable Text','Segoe UI';"
                    f"font-size:{l._sz}pt;font-weight:{wt};")


def seg_font(size=10, bold=False):
    f = QFont("Segoe UI Variable Text")
    f.setFamilies(["Segoe UI Variable Text", "Segoe UI"])
    f.setPointSizeF(size)
    f.setWeight(QFont.Weight.DemiBold if bold == "semi" else (QFont.Weight.Bold if bold else QFont.Weight.Normal))
    f.setStyleStrategy(QFont.StyleStrategy(QFont.PreferAntialias | QFont.PreferQuality))
    f.setHintingPreference(QFont.PreferFullHinting)
    return f


class BgWidget(QWidget):
    def __init__(self, color, parent=None):
        super().__init__(parent)
        self.color = color

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(self.color))


def hline(color, left, right, h=1):
    w = QWidget()
    w.setFixedHeight(h)
    lay = QHBoxLayout(w)
    lay.setContentsMargins(left, 0, right, 0)
    f = QFrame()
    f.setFixedHeight(h)
    f.setStyleSheet(f"background:{color};border:none;")
    lay.addWidget(f)
    w._line = f
    return w


class ClickLabel(QLabel):
    """Надпись-кнопка с hover-цветом."""
    def __init__(self, text, fg, hover_fg, cmd=None, size=10, bold=False, parent=None):
        super().__init__(text, parent)
        self._fg, self._sz, self._bold = fg, size, bold
        self.rest, self.hov, self.cmd = fg, hover_fg, cmd
        self.setCursor(Qt.ArrowCursor)
        self.active = False
        restyle(self)

    def set_colors(self, rest, hov):
        self.rest, self.hov = rest, hov
        restyle(self, fg=rest)

    def enterEvent(self, _e):
        restyle(self, fg=self.hov)

    def leaveEvent(self, _e):
        restyle(self, fg=self.rest)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.cmd:
            self.cmd()


class IconBtn(QWidget):
    """Прозрачная кнопка с векторной иконкой: hover/press меняют цвет."""
    def __init__(self, kind, bw, bh, isz, rest, hov, cmd, parent=None, anim=False):
        super().__init__(parent)
        self.kind, self.isz, self.rest, self.hov, self.cmd = kind, isz, rest, hov, cmd
        self.over = self.down = False
        anim = anim or kind == "gear"
        self._anim_on = anim
        self._sc = 1.0
        self._sa = None
        if anim:
            self._sa = QVariantAnimation(self)
            self._sa.setDuration(120)
            self._sa.setEasingCurve(QEasingCurve.OutCubic)
            self._sa.valueChanged.connect(self._on_sc)
        self.setFixedSize(bw, bh)
        self.setCursor(Qt.ArrowCursor)

    def _on_sc(self, v):
        self._sc = float(v)
        self.update()

    def _sc_target(self):
        return 0.92 if self.down else (1.12 if self.over else 1.0)

    def _sc_go(self):
        if not self._sa:
            return
        self._sa.stop()
        self._sa.setStartValue(self._sc)
        self._sa.setEndValue(self._sc_target())
        self._sa.start()

    def set_colors(self, rest, hov):
        self.rest, self.hov = rest, hov
        self.update()

    def enterEvent(self, _e):
        self.over = True
        self._sc_go()
        self.update()

    def leaveEvent(self, _e):
        self.over = False
        self.down = False
        self._sc_go()
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.down = True
            self._sc_go()
            self.update()
            if self.cmd:
                self.cmd()
            e.accept()

    def mouseReleaseEvent(self, _e):
        self.down = False
        self._sc_go()
        self.update()

    def _glyph_path(self, r):
        k = r.width() / 16.0

        def P(x, y):
            return QPointF(r.left() + x * k, r.top() + y * k)
        path = QPainterPath()
        if self.kind in ("close", "reset"):
            path.moveTo(P(4, 4))
            path.lineTo(P(12, 12))
            path.moveTo(P(12, 4))
            path.lineTo(P(4, 12))
        else:
            pts = [P(3, 13), P(3.8, 9.8), P(10.6, 3), P(13, 5.4), P(6.2, 12.2), P(3, 13)]
            path.moveTo(pts[0])
            for q in pts[1:]:
                path.lineTo(q)
            path.moveTo(P(9.2, 4.4))
            path.lineTo(P(11.6, 6.8))
        return path

    def paintEvent(self, _e):
        p = QPainter(self)
        r = QRectF((self.width() - self.isz) / 2.0, (self.height() - self.isz) / 2.0, self.isz, self.isz)
        if getattr(self, "ralign", False):
            # правый видимый край глифа (4/16 от края иконки) ложится на правый край кнопки
            r.moveLeft(self.width() - getattr(self, "rpad", 0) - self.isz * 0.75)
        col = self.hov if (self.over or self.down) else self.rest
        if self.kind == "gear":
            from PySide6.QtGui import QFontMetricsF
            p.setRenderHint(QPainter.Antialiasing, True)
            f = _icon_font(r.width())
            fm = QFontMetricsF(f)
            ch = "\uE713"
            gp = QPainterPath()
            gp.addText(-fm.horizontalAdvance(ch) / 2.0, -fm.height() / 2.0 + fm.ascent(), f, ch)
            p.translate(r.center())
            p.scale(self._sc, self._sc)
            p.fillPath(gp, QColor(col))
            return
        if self._anim_on and self.kind in ("close", "reset", "edit"):
            p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
            c = r.center()
            p.translate(c)
            p.scale(self._sc, self._sc)
            p.translate(-c)
            pen = QPen(QColor(col), 1.3 * r.width() / 16.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            p.strokePath(self._glyph_path(r), pen)
            return
        draw_action_icon(p, self.kind, r, col)


class VolBadge(QLabel):
    """Всплывающий бейдж с процентом громкости над бегунком."""
    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(Qt.ToolTip | Qt.FramelessWindowHint | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAlignment(Qt.AlignCenter)
        self._colors = ("#2C2C2C", "#3D3D3D", "#FFFFFF")
        self.setFixedSize(36, 34)

    def set_theme(self, bg):
        dark = bg < "#80"
        self._colors = ("#2C2C2C", "#3D3D3D", "#FFFFFF") if dark else ("#F9F9F9", "#D6D6D6", "#1A1A1A")
        self.update()

    def setText(self, t):
        super().setText(t)
        self.setFixedSize(38 if t == "100" else 36, 34)

    def paintEvent(self, _e):
        back, edge, fg = self._colors
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        p.setPen(QPen(QColor(edge), 1))
        p.setBrush(QColor(back))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 6, 6)
        f = QFont("Segoe UI")
        f.setPixelSize(14)
        f.setWeight(QFont.Weight.Medium)
        p.setFont(f)
        p.setPen(QColor(fg))
        p.drawText(QRectF(0, 0, self.width(), self.height()), Qt.AlignCenter, self.text())


class SliderTrack(QWidget):
    """Трек слайдера: заливка уровня, VU-полоска, анимированный бегунок WinUI 3."""
    pressedAt = Signal(float)
    movedTo = Signal(float)
    released = Signal()
    REST, HOVER, PRESS = 5 / 9.0, 6.5 / 9.0, 4 / 9.0
    MUTE_GRAY = "#8e8e93"

    def __init__(self, c, H, parent=None):
        super().__init__(parent)
        self.c, self.U = c, UI_ZOOM
        self.setFixedHeight(H)
        self.setMinimumWidth(px(40))
        self.setCursor(Qt.ArrowCursor)
        self.setMouseTracking(True)
        self.level = self.vu = 0.0
        self.mute = self.dim = self.plain = False
        self.k = self.target = self.REST
        self.hover = self.press = False
        self.tip_fn = lambda r: int(round(r * 100))
        self.R = 9
        self.badge_on = False
        self._badge = None
        self._timer = QTimer(self)
        self._timer.setInterval(15)
        self._timer.timeout.connect(self._step)

    def _geom(self):
        pad = 10 * self.U
        w = max(60, self.width())
        return pad + max(0.0, min(1.0, self.level)) * (w - 2 * pad), self.height() / 2.0, 8 * self.U

    def _over(self, pos):
        cx, cy, r = self._geom()
        return math.hypot(pos.x() - cx, pos.y() - cy) <= r + 3

    def _go(self):
        self.target = self.PRESS if self.press else (self.HOVER if self.hover else self.REST)
        if not self._timer.isActive():
            self._timer.start()

    def _step(self):
        d = self.target - self.k
        if abs(d) < 0.008:
            self.k = self.target
            self._timer.stop()
        else:
            self.k += d * 0.3
        self.update()

    def _ratio(self, x):
        pad = 10 * self.U
        return max(0.0, min(1.0, (x - pad) / max(10, self.width() - 2 * pad)))

    def _tip(self, ratio):
        if not self.badge_on:
            return
        if self._badge is None:
            self._badge = VolBadge()
        b = self._badge
        b.set_theme(self.c["bg"])
        b.setText(str(self.tip_fn(max(0.0, min(1.0, ratio)))))
        b.adjustSize()
        pad = 10 * self.U
        kx = pad + max(0.0, min(1.0, ratio)) * (max(60, self.width()) - 2 * pad)
        g = self.mapToGlobal(QPointF(kx, self.height() / 2.0 - self.R * self.U)).toPoint()
        b.move(g.x() - b.width() // 2, g.y() - 3 - b.height())
        if not b.isVisible():
            b.show()
        b.raise_()

    def _badge_hide(self):
        if self._badge is not None:
            self._badge.hide()

    def hideEvent(self, e):
        self._badge_hide()
        super().hideEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.press = True
            self._go()
            r = self._ratio(e.position().x())
            self.pressedAt.emit(r)
            self._tip(r)

    def mouseMoveEvent(self, e):
        if e.buttons() & Qt.LeftButton:
            r = self._ratio(e.position().x())
            self.movedTo.emit(r)
            self._tip(r)
        else:
            h = self._over(e.position())
            if h != self.hover:
                self.hover = h
                self._go()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.press = False
            self.hover = self._over(e.position())
            self._go()
            self.releaseMouse()
            try:
                from PySide6.QtWidgets import QToolTip
                QToolTip.hideText()
            except Exception:
                pass
            self._badge_hide()
            self.released.emit()

    def leaveEvent(self, _e):
        self.hover = False
        self._go()

    def paintEvent(self, _e):
        c, U = self.c, self.U
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        w, h = self.width(), self.height()
        pad = 10 * U
        x0, x1, cy, th = pad, w - pad, h / 2.0, 2 * U
        track = c["btn"]
        acc = self.MUTE_GRAY if (self.mute or self.dim) else c["accent"]
        if self.plain:
            fill = acc
        else:
            fill = mix(track, acc, 0.55) if self.mute else mix("#000000", acc, 0.45)
        kx = x0 + max(0.0, min(1.0, self.level)) * (x1 - x0)
        p.setPen(Qt.NoPen)
        if c.get("dark_titlebar"):
            track = "#8A8A8A" if self.hover else "#7A7A7A"
        p.setBrush(QColor(track))
        p.drawRoundedRect(QRectF(x0, cy - th, x1 - x0, 2 * th), th, th)
        if kx > x0:
            # однородная непрерывная заливка одним акцентным цветом от левого края до центра бегунка
            p.save()
            p.setClipRect(QRectF(x0, cy - th, kx - x0, 2 * th))
            p.setBrush(QColor(acc))
            p.drawRoundedRect(QRectF(x0, cy - th, kx - x0 + 2 * th, 2 * th), th, th)
            p.restore()
        paint_thumb(p, kx, cy, U, c["bg"], acc, self.k, self.R)


class RowIcon(QWidget):
    def __init__(self, owner):
        super().__init__(owner)
        self.o = owner
        self._scale = 0.92
        self.hov = False
        self._pressed = False
        self._anim = QPropertyAnimation(self, b"iconScale", self)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self.setCursor(Qt.ArrowCursor)
        self.setFixedSize(int(round(26 * UI_ZOOM)), owner.H)

    def _get_scale(self):
        return self._scale

    def _set_scale(self, v):
        self._scale = float(v)
        self.update()

    scale = Property(float, _get_scale, _set_scale)
    iconScale = Property(float, _get_scale, _set_scale)

    def _animate_to(self, target, ms):
        self._anim.stop()
        self._anim.setDuration(ms)
        self._anim.setStartValue(self._scale)
        self._anim.setEndValue(target)
        self._anim.start()

    def enterEvent(self, _e):
        self.hov = True
        if not self._pressed:
            self._animate_to(1.00, 130)
        self.update()

    def leaveEvent(self, _e):
        self.hov = False
        if not self._pressed:
            self._animate_to(0.92, 130)
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._pressed = True
            self._animate_to(0.85, 80)
            self.o._icon_click()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self._pressed:
            self._pressed = False
            inside = self.rect().contains(e.position().toPoint())
            self.hov = inside
            self._animate_to(1.00 if inside else 0.92, 130)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        Z = int(round(24 * UI_ZOOM))
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        dpr = self.devicePixelRatioF()
        _app = getattr(self.o, "app", None)
        if _app:
            _is_glyph = (not _app[0]) and _app[1] == tr("sys_sounds")
        else:
            _is_glyph = getattr(self.o, "kind", None) == RENDER
        sc = self.scale
        if _is_glyph:
            # векторный контур глифа, масштабируется вокруг центра на текущий scale
            _k, _col, _mu = self.o._glyph_spec(self.hov)
            draw_glyph_vector(p, _k, QRectF(self.width() / 2.0 - Z / 2.0, self.height() / 2.0 - Z / 2.0, Z, Z),
                              _col, _mu, sc, True)
            return
        if (not _app) and getattr(self.o, "kind", None) == CAPTURE:
            # микрофон: чистый вектор (QPainterPath), масштаб вокруг центра на каждом кадре
            from PySide6.QtGui import QPainterPathStroker
            _mute = bool(self.o.mute)
            _col = QColor("#FF4D4F" if _mute else (self.o.c["accent"] if self.hov else self.o.c["text"]))
            gp = _glyph_vec_paths("mic", Z, False, False)[0]
            line = None
            if _mute:
                u = Z / 26.0
                lp = QPainterPath(QPointF((5 - 13) * u, (5 - 13) * u))
                lp.lineTo(QPointF((21 - 13) * u, (22 - 13) * u))
                st = QPainterPathStroker()
                st.setCapStyle(Qt.RoundCap)
                st.setWidth(1.3 * 2.6 * u)
                gp = gp.subtracted(st.createStroke(lp))
                st.setWidth(1.3 * u)
                line = st.createStroke(lp)
            p.translate(self.width() / 2.0, self.height() / 2.0)
            p.scale(sc, sc)
            p.setPen(Qt.NoPen)
            p.fillPath(gp, _col)
            if line is not None:
                p.fillPath(line, _col)
            return
        pm = self.o._icon_pixmap(Z, dpr, self.hov)
        p.translate(self.width() / 2.0, self.height() / 2.0)
        p.scale(sc, sc)
        p.drawPixmap(QRectF(-Z / 2.0, -Z / 2.0, Z, Z), pm, QRectF(pm.rect()))


_EXE_CACHE = {}


def _exe_pixmap(path, Z, dpr):
    key = (path, Z, round(dpr * 100))
    if key in _EXE_CACHE:
        return _EXE_CACHE[key]
    pm = None
    try:
        ic = QFileIconProvider().icon(QFileInfo(path))
        if not ic.isNull():
            # крупный системный значок (SHIL_LARGE 32 / 48 px с учётом dpr), а не 16x16
            n = 48 if Z * dpr > 32 else 32
            pm = ic.pixmap(QSize(n, n))
            if pm.isNull():
                pm = None
            else:
                pm.setDevicePixelRatio(pm.width() / float(Z))
    except Exception:
        pm = None
    _EXE_CACHE[key] = pm
    return pm


def _gray(pm):
    img = pm.toImage().convertToFormat(QImage.Format_ARGB32)
    for y in range(img.height()):
        for x in range(img.width()):
            v = img.pixelColor(x, y)
            g = int(((v.red() * 299 + v.green() * 587 + v.blue() * 114) // 1000) * 0.65)
            img.setPixelColor(x, y, QColor(g, g, g, int(v.alpha() * 0.8)))
    out = QPixmap.fromImage(img)
    out.setDevicePixelRatio(pm.devicePixelRatio())
    return out


_APP_PM_CACHE = {}


def app_pixmap(path, name, c, Z, dpr, gray=False):
    key = (path, name, c["bg"], Z, round(dpr * 100), gray)
    if key in _APP_PM_CACHE:
        return _APP_PM_CACHE[key]
    pm = _exe_pixmap(path, Z, dpr) if path else None
    if pm is None:
        n = int(round(Z * dpr))
        pm = QPixmap(n, n)
        pm.fill(Qt.transparent)
        pm.setDevicePixelRatio(dpr)
        p = QPainter(pm)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(c["btn"]))
        p.drawRoundedRect(QRectF(0, 0, Z, Z), 6, 6)
        f = seg_font(1, True)
        f.setPixelSize(max(8, int(Z * 0.5)))
        p.setFont(f)
        p.setPen(QColor(c["text"]))
        p.drawText(QRectF(0, 0, Z, Z), Qt.AlignCenter, name[:1].upper())
        p.end()
    if gray:
        pm = _gray(pm)
    _APP_PM_CACHE[key] = pm
    return pm


class HybridRow(QWidget):
    """Громкость + живой VU-метр в одной полоске."""
    H = int(round(26 * UI_ZOOM))

    def __init__(self, c, kind, on_icon_click, on_unmute=None, provider=None, app=None):
        super().__init__()
        self.app = app
        self.c, self.kind = c, kind
        self.on_icon_click, self.on_unmute, self.provider = on_icon_click, on_unmute, provider
        self.client = None
        self.vol = self.meter = None
        self.level, self.vu, self.mute = 0.0, 0.0, False
        self.dragging = False
        self.hold_until = self.last_poll = 0.0
        self.last_t = time.perf_counter()
        self._sig = None
        self._last_click = 0
        lay = QHBoxLayout(self)
        _sp = px(4) + (px(7) if app else 0)
        _sh = max(0, int(round((_sp + 10 * UI_ZOOM - px(6)) / 2.0)))  # иконка по центру между краем и ползунком
        if app:
            _ex = max(0, px(44) - self.H)
            lay.setContentsMargins(px(6) + _sh, _ex // 2, px(12), _ex - _ex // 2)
            self.setFixedHeight(px(44))
        else:
            lay.setContentsMargins(px(6) + _sh, px(3), px(12), px(2))
        lay.setSpacing(0)
        self.ico = RowIcon(self)
        if app:
            self.ico.setToolTip(app[1])
        lay.addWidget(self.ico)
        lay.addSpacing(max(0, _sp - _sh))
        self.track = SliderTrack(c, self.H)
        self.track.badge_on = True
        if app:
            self.track.R = 9
            self.track.REST, self.track.HOVER, self.track.PRESS = 5 / 9.0, 6.5 / 9.0, 4 / 9.0
            self.track.k = self.track.target = self.track.REST
        lay.addWidget(self.track, 1)
        self.pct = mklabel("0%", c["text"], 10)  # не отображается (только внутреннее значение)
        self.track.pressedAt.connect(self._press)
        self.track.movedTo.connect(self._set_ratio)
        self.track.released.connect(self._release)
        self.reload()

    def mousePressEvent(self, e):
        # расширенный хитбокс слайдера: от верхней до нижней границы строки (кроме 2 px у краёв)
        if e.button() == Qt.LeftButton:
            p, t = e.position(), self.track
            track_center_y = t.y() + t.height() / 2.0
            if t.x() <= p.x() <= t.x() + t.width() and abs(e.pos().y() - track_center_y) <= 14:
                t.press = True
                t._go()
                r = t._ratio(p.x() - t.x())
                t.pressedAt.emit(r)
                t.grabMouse()
                return
        super().mousePressEvent(e)

    def _glyph_spec(self, hover=False):
        c = self.c
        zero = effective_mute(self.level, self.mute)
        col = c.get("mic_off", RED_HEX) if zero else c["text"]
        sk = speaker_glyph_kind(self.level)
        if self.app:
            return ("phones" if _out_is_phones() else sk), col, zero
        return sk, (c["accent"] if hover else col), zero

    def _icon_pixmap(self, Z, dpr, hover=False):
        c = self.c
        zero = effective_mute(self.level, self.mute)
        col = c.get("mic_off", RED_HEX) if zero else c["text"]
        sk = speaker_glyph_kind(self.level)
        if self.app:
            path, name = self.app
            if not path and name == tr("sys_sounds"):
                return glyph_pixmap("phones" if _out_is_phones() else sk, col, zero, Z, dpr)
            return app_pixmap(path, name, c, Z, dpr, gray=self.mute)
        if self.kind == RENDER:
            return glyph_pixmap(sk, c["accent"] if hover else col, zero, Z, dpr)
        return glyph_pixmap("mic", c["accent"] if hover else ("#FF4D4F" if self.mute else c["text"]), self.mute, Z, dpr)

    def reload(self):
        try:
            with _AUDIO_LOCK:
                self.close_stream()
                if self.provider:
                    self.vol, self.meter = self.provider()
                else:
                    self.vol, self.meter, self.client = endpoint_audio(self.kind, keep=True)
                self.level = float(self.vol.GetMasterVolumeLevelScalar())
                self.mute = bool(self.vol.GetMute())
        except Exception:
            self.vol = self.meter = None
        self.vu = 0.0
        self.draw_icon()
        self.draw(force=True)

    refresh = reload

    def close_stream(self):
        cl, self.client = self.client, None
        if cl is not None:
            try:
                cl.Stop()
            except Exception:
                pass

    def sync_mute(self, m):
        self.mute = bool(m)
        self.hold_until = time.perf_counter() + 0.7
        self.draw_icon()
        self.draw(force=True)

    def tick(self, now):
        if self.vol is None:
            return
        if (not self.dragging and now > self.hold_until and now - self.last_poll > 0.4
                and not (self.kind == RENDER and _PENDING_OUT[0] is not None)):
            self.last_poll = now
            try:
                with _AUDIO_LOCK:
                    lv = float(self.vol.GetMasterVolumeLevelScalar())
                    mt = bool(self.vol.GetMute())
                if mt != self.mute:
                    self.mute = mt
                    self.draw_icon()
                self.level = lv
            except Exception:
                pass
        peak = 0.0
        if self.meter is not None and not self.mute:
            try:
                with _AUDIO_LOCK:
                    peak = float(self.meter.GetPeakValue())
            except Exception:
                peak = 0.0
        target = max(0.0, min(1.0, peak)) ** 0.6
        dt = max(0.001, min(0.1, now - self.last_t))
        self.last_t = now
        tau = 0.04 if target > self.vu else 0.20
        self.vu += (target - self.vu) * (1.0 - math.exp(-dt / tau))
        if self.vu < 0.004:
            self.vu = 0.0
        self.draw()

    def _press(self, ratio):
        self.dragging = True
        self._set_ratio(ratio)

    def _release(self):
        self.dragging = False
        self.hold_until = time.perf_counter() + 0.5

    def _set_ratio(self, ratio):
        if self.vol is None:
            self.reload()
            if self.vol is None:
                return
        self.level = round(ratio * 100) / 100.0
        self.hold_until = time.perf_counter() + 0.5
        try:
            with _AUDIO_LOCK:
                self.vol.SetMasterVolumeLevelScalar(self.level, None)
                if self.mute and self.level > 0:
                    self.vol.SetMute(0, None)
            if self.mute and self.level > 0:
                self.mute = False
                self.draw_icon()
                if self.on_unmute:
                    self.on_unmute()
        except Exception:
            pass
        self.draw()
        if self.kind == RENDER and not self.app and _APP_INSTANCE[0] is not None:
            try:
                _APP_INSTANCE[0].sync_out_icons_now()
            except Exception:
                pass

    def _icon_click(self):
        now = time.perf_counter()
        if now - self._last_click < 0.2:
            return
        self._last_click = now
        if self.vol is None:
            self.reload()
        self.mute = not self.mute
        self.hold_until = time.perf_counter() + 0.7
        self.draw_icon()
        self._pop()
        self.draw(force=True)
        try:
            self.on_icon_click(self.mute)
        except Exception:
            pass

    def _pop(self):
        """Тактильный отклик: иконка сжимается до ~88% и пружинит обратно (~100 мс)."""
        return  # отклик нажатия теперь обеспечивает анимация RowIcon (scale 0.85)
        n, i = 8, [0]
        t = QTimer(self)
        t.setInterval(13)

        def step():
            i[0] += 1
            if i[0] >= n:
                t.stop()
                self.ico.scale = 1.0
            else:
                self.ico.scale = 1 - 0.12 * math.sin(math.pi * i[0] / n)
            self.ico.update()
        t.timeout.connect(step)
        t.start()
        self._pop_timer = t

    def draw_icon(self):
        self.ico.update()

    def draw(self, force=False):
        sig = (round(self.level * 1000), round(self.vu * 250), self.mute, round(self.track.k * 200))
        if sig == self._sig and not force:
            return
        self._sig = sig
        ib = (effective_mute(self.level, self.mute), self.level > 0.33, self.level > 0.66)
        if ib != getattr(self, "_ib", None):
            self._ib = ib
            self.ico.update()
        tr_ = self.track
        tr_.level, tr_.vu, tr_.mute = self.level, self.vu, self.mute
        tr_.update()
        self.pct.setText(f"{int(round(self.level * 100))}%")


class DeviceCard(QWidget):
    """Плашка устройства: вертикальный акцентный индикатор, карандаш/крестик, переименование."""
    def __init__(self, app, win, c, dev_id, orig, active, cmd, flow, name_px):
        super().__init__()
        self.app, self.win, self.c = app, win, c
        self.dev_id, self.orig, self.cmd, self.flow, self.name_px = dev_id, orig, cmd, flow, name_px
        self.active, self.hover, self.edit_mode = active, False, False
        self.tools, self.entry = [], None
        self._tools_visible = False
        self.setCursor(Qt.ArrowCursor)
        self.setMouseTracking(True)
        _hf = QFont("Segoe UI")
        _hf.setPointSizeF(10)
        _hf.setBold(True)
        fm = QFontMetrics(_hf)
        self.setFixedHeight(px(42))
        n = orig.lower()
        self.kind = "mic" if flow == CAPTURE else (
            "phones" if any(k in n for k in ("науш", "head", "гарнит")) else "sound")
        self.card_act = "#EAEAEA" if system_is_light() else "#2E2E2E"

    def shown(self):
        return config.get("aliases", {}).get(self.dev_id) or self.orig

    def set_active(self, a):
        self.active = a
        self.update()

    def _rect(self):
        return QRectF(self.rect()).adjusted(px(4), 0, -px(4), -px(4))

    def _text_x(self):
        return self._rect().left() + px(14) + px(16) + px(10)

    def paintEvent(self, _e):
        c = self.c
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
        r = self._rect()
        col = self.card_act if self.active else (c["hover"] if self.hover else None)
        p.setPen(Qt.NoPen)
        if col:
            p.setBrush(QColor(col))
            p.drawRoundedRect(r, px(4), px(4))
        if self.active:
            bw, bh = px(3), float(px(16))
            p.setBrush(QColor(c["accent"]))
            p.drawRoundedRect(QRectF(self.rect().left() + 4, r.center().y() - bh / 2.0, bw, bh), bw / 2.0, bw / 2.0)
        isz = px(16)
        if self.kind in ("sound", "phones"):
            gs = px(20)
            _gc = c["text"] if system_is_light() else "#FFFFFF"
            draw_glyph(p, "box" if self.kind == "sound" else "phones",
                       QRectF(r.left() + px(14) + (isz - gs) / 2.0, r.center().y() - gs / 2.0, gs, gs), _gc)
        else:
            gs = px(20)
            _gc = c["text"] if system_is_light() else "#FFFFFF"
            mp = QPainterPath()
            mp.addText(0, 0, _icon_font(gs), _FONT_GLYPHS["mic"])
            bb = mp.boundingRect()
            dpr = self.devicePixelRatioF()
            cx = r.left() + px(14) + isz / 2.0
            cy = r.center().y()
            tx = round((cx - bb.center().x()) * dpr) / dpr
            ty = round((cy - bb.center().y()) * dpr) / dpr
            p.save()
            p.setRenderHint(QPainter.Antialiasing, True)
            p.translate(tx, ty)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(_gc))
            p.drawPath(mp)
            p.restore()
        if not self.edit_mode:
            f = seg_font(10.25, False)
            f.setHintingPreference(QFont.PreferFullHinting)
            p.setRenderHint(QPainter.TextAntialiasing, True)
            p.setFont(f)
            p.setPen(QColor("#F3F3F3" if not system_is_light() else c["text"]))
            full = self.shown()
            fm = QFontMetrics(f)
            avail = self.name_px
            if self.tools:
                left = min(t.x() for t in self.tools)
                avail = max(px(20), min(avail, int(left - px(4) - self._text_x())))
            shown = fm.elidedText(full, Qt.ElideRight, avail)
            x = self._text_x()
            p.drawText(QRectF(x, r.top(), r.right() - x, r.height()), Qt.AlignVCenter | Qt.AlignLeft, shown)

    def _inside(self):
        return self._in_plate(self.mapFromGlobal(QCursor.pos()))

    def _in_plate(self, pt):
        r = self._rect()
        return r.left() <= pt.x() < r.right() and r.top() <= pt.y() < r.bottom()

    def enterEvent(self, _e):
        if self._tools_visible:
            return
        if self.edit_mode:
            return
        if not self._inside():
            return
        self.hover = True
        self.update()
        self.show_tools()

    def mouseMoveEvent(self, e):
        if self.edit_mode:
            return
        inside = self._in_plate(e.position())
        if inside and not self._tools_visible:
            self.hover = True
            self.update()
            self.show_tools()
        elif not inside and (self._tools_visible or self.hover):
            self.hover = False
            self.hide_tools()
            self.update()

    def leaveEvent(self, _e):
        if not self._tools_visible:
            return
        QTimer.singleShot(60, self._check)

    def _check(self):
        try:
            if self.edit_mode or self._inside():
                return
        except RuntimeError:
            return
        self.hover = False
        self.hide_tools()
        self.update()
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and not self.edit_mode and self._in_plate(e.position()):
            self.cmd()

    def hide_tools(self):
        if not self._tools_visible:
            return
        self._tools_visible = False
        for t in self.tools:
            t.hide()
            t.deleteLater()
        self.tools = []

    def show_tools(self):
        if self._tools_visible:
            return
        if self.tools or self.edit_mode:
            return
        self._tools_visible = True
        c, r = self.c, self._rect()
        tsz = px(24)
        x = int(r.right() - px(6) - tsz)
        y = int(r.center().y() - tsz / 2.0)
        specs = []
        if self.dev_id in config.get("aliases", {}):
            specs.append(("reset", self.reset, RED_HEX))
        specs.append(("edit", self.edit, c["accent"]))
        for kind, fn, hv in specs:
            b = IconBtn(kind, tsz, tsz, px(16), c["text"], hv, fn, self, anim=True)
            b.move(x, y)
            b.show()
            self.tools.append(b)
            x -= tsz + px(4)
        self.update()

    def reset(self):
        config.setdefault("aliases", {}).pop(self.dev_id, None)
        save_config(config)
        self.hide_tools()
        self.update()
        if self._inside():
            self.show_tools()

    def edit(self):
        prev = getattr(self.app, "_edit_finish", None)
        if prev:
            prev(True)
        self.hide_tools()
        self.edit_mode = True
        self.app._editing = True
        c, r = self.c, self._rect()
        ent = QLineEdit(self.shown(), self)
        ent.setFont(seg_font(10.5))
        ent.setStyleSheet(f"QLineEdit{{background:{c['badge']};color:{c['text']};border:1px solid {c['accent']};"
                          f"padding:0 4px;selection-background-color:rgba(96,205,255,90);"
                          f"selection-color:{c['text']};}}")
        x = int(self._text_x() - px(4))
        ent.setGeometry(x, int(r.top() + px(5)), int(r.right() - x - px(10)), int(r.height() - px(10)))
        ent.show()
        ent.setFocus()
        ent.selectAll()
        self.entry = ent
        fin = {"done": False}

        def done(save):
            if fin["done"]:
                return
            fin["done"] = True
            val = ent.text().strip()
            if save:
                a = config.setdefault("aliases", {})
                if val and val != self.orig:
                    a[self.dev_id] = val
                else:
                    a.pop(self.dev_id, None)
                save_config(config)
            self.edit_mode = False
            self.app._editing = False
            self.app._edit_finish = None
            self.entry = None
            ent.hide()
            ent.deleteLater()
            self.hover = self._inside()
            if self._inside():
                self.hover = True
                self.show_tools()
            self.update()
            try:
                self.win.activateWindow()
            except Exception:
                pass
        self.app._edit_finish = done
        orig_focus_out = ent.focusOutEvent

        class _ClickFilter(QObject):
            def eventFilter(_s, obj, ev):
                if ev.type() == QEvent.MouseButtonPress and not fin["done"]:
                    try:
                        gp = ev.globalPosition().toPoint()
                        tl = ent.mapToGlobal(QPoint(0, 0))
                        if not QRectF(tl.x(), tl.y(), ent.width(), ent.height()).contains(QPointF(gp)):
                            done(True)
                    except RuntimeError:
                        pass
                return False
        cf = _ClickFilter(ent)
        QApplication.instance().installEventFilter(cf)
        _done_inner = done

        def done(save, _d=_done_inner):
            _d(save)
            try:
                QApplication.instance().removeEventFilter(cf)
            except Exception:
                pass
        self.app._edit_finish = done

        def focus_out(ev):
            if not self.win.isActiveWindow():
                done(False)
            orig_focus_out(ev)
            done(True)
        ent.focusOutEvent = focus_out
        ent.returnPressed.connect(lambda: done(True))
        ent.editingFinished.connect(lambda: done(True))
        orig_key = ent.keyPressEvent

        def key(ev):
            if ev.key() == Qt.Key_Escape:
                done(False)
                ev.accept()
                return
            orig_key(ev)
        ent.keyPressEvent = key
        self.update()


class Toggle(QWidget):
    """Тумблер с анимацией положения и наведения."""
    def __init__(self, on_click, parent=None):
        super().__init__(parent)
        self.TW, self.TH = px(40), px(20)
        self.setFixedSize(self.TW, self.TH)
        self.setCursor(Qt.ArrowCursor)
        self.on_click = on_click
        self.c = None
        self.p = None
        self.h = self.tp = self.th = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(15)
        self._timer.timeout.connect(self._tick)

    def set_state(self, on, c):
        self.c = c
        self.tp = 1.0 if on else 0.0
        if self.p is None:
            self.p = self.tp
        self._kick()
        self.update()

    def _kick(self):
        if not self._timer.isActive():
            self._timer.start()

    def _tick(self):
        step = 15.0 / 120.0
        self.p += max(-step, min(step, self.tp - self.p))
        self.h += max(-step, min(step, self.th - self.h))
        self.update()
        if self.p == self.tp and self.h == self.th:
            self._timer.stop()

    def enterEvent(self, _e):
        self.th = 1.0
        self._kick()

    def leaveEvent(self, _e):
        self.th = 0.0
        self._kick()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.on_click()

    def paintEvent(self, _e):
        if self.c is None or self.p is None:
            return
        c = self.c
        ease = lambda t: t * t * (3 - 2 * t)
        p_, h_ = ease(self.p), ease(self.h)
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing)
        acc, sub = c["accent"], c["sub"]
        lw = 1.2
        r = self.TH / 2.0
        p.setPen(QPen(QColor(mix(sub, acc, p_)), lw))
        p.setBrush(QColor(mix(c["bg"], acc, p_)))
        p.drawRoundedRect(QRectF(lw / 2, lw / 2, self.TW - lw, self.TH - lw), r - lw / 2, r - lw / 2)
        kr = r * (0.42 + 0.10 * p_) * (1 + 0.20 * h_)
        kx = r + p_ * (self.TW - 2 * r)
        p.setPen(Qt.NoPen)
        knob_on = "#000000" if c["bg"] < "#80" else "#FFFFFF"
        p.setBrush(QColor(mix(sub, knob_on, p_)))
        p.drawEllipse(QPointF(kx, self.TH / 2.0), kr, kr)


class Chevron(QWidget):
    """Стрелочка микшера: вращается вокруг неподвижного центра."""
    def __init__(self, c, cmd, parent=None):
        super().__init__(parent)
        self.c, self.cmd = c, cmd
        self.hover = False
        self.pp = 0.0
        self.tgt = 0.0
        self.setFixedSize(px(48), MENU_BAR_H)
        self.setCursor(Qt.ArrowCursor)
        self._timer = QTimer(self)
        self._timer.setInterval(14)
        self._timer.timeout.connect(self._fr)

    def go(self, opened):
        self.tgt = 1.0 if opened else 0.0
        self._timer.start()

    def _fr(self):
        self.pp += max(-0.125, min(0.125, self.tgt - self.pp))
        self.update()
        if self.pp == self.tgt:
            self._timer.stop()

    def enterEvent(self, _e):
        self.hover = True
        self.update()

    def leaveEvent(self, _e):
        self.hover = False
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.cmd()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        col = self.c["accent"] if self.hover else self.c["text"]
        cx, cy = round(self.width() / 2.0), round(self.height() / 2.0 + 2.5)
        hw, hh = 7.0, 3.5
        q = self.pp * self.pp * (3 - 2 * self.pp)
        f = (1 - 2 * q) * hh
        p.setPen(QPen(QColor(col), 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolyline(QPolygonF([QPointF(cx - hw, cy + f), QPointF(cx, cy - f), QPointF(cx + hw, cy + f)]))


from PySide6.QtCore import QEasingCurve, QVariantAnimation, QPropertyAnimation
from PySide6.QtWidgets import QScrollArea


class FluentScrollBar(QWidget):
    """Оверлейный скроллбар Windows 11: в покое нитка 2 px, при наведении/прокрутке плавно 8 px + стрелки."""
    ZONE = 14

    def __init__(self, area, c):
        super().__init__(area)
        self.area, self.sb, self.c = area, area.verticalScrollBar(), c
        self.k = 0.0
        self.hover = self.drag = False
        self._off = 0.0
        self.setMouseTracking(True)
        self.anim = QVariantAnimation(self)
        self.anim.setDuration(180)
        self.anim.setEasingCurve(QEasingCurve.OutCubic)
        self.anim.valueChanged.connect(self._set_k)
        self.idle = QTimer(self)
        self.idle.setSingleShot(True)
        self.idle.setInterval(1000)
        self.idle.timeout.connect(self._idle)
        self._wanim = QPropertyAnimation(self.sb, b"value", self)
        self._wanim.setDuration(300)
        self._wanim.setEasingCurve(QEasingCurve.OutQuart)
        self.sb.rangeChanged.connect(lambda *_: self._place())
        self.sb.valueChanged.connect(lambda *_: self.update())
        area.installEventFilter(self)
        area.viewport().installEventFilter(self)
        self._place()

    def eventFilter(self, obj, ev):
        if obj is self.area and ev.type() == QEvent.Resize:
            self._place()
        if ev.type() == QEvent.Wheel and obj in (self.area, self.area.viewport()):
            self.wheelEvent(ev)
            return True
        return False

    def _place(self):
        a = self.area
        self.setGeometry(a.width() - self.ZONE, 0, self.ZONE, a.height())
        self.setVisible(self.sb.maximum() > 0)
        self.raise_()
        self.update()

    def _set_k(self, v):
        self.k = float(v)
        self.update()

    def _to(self, t):
        self.anim.stop()
        self.anim.setStartValue(float(self.k))
        self.anim.setEndValue(float(t))
        self.anim.start()

    def _wake(self):
        if self.sb.maximum() <= 0:
            return
        self._to(1.0)
        if not (self.hover or self.drag):
            self.idle.start()

    def _idle(self):
        if not (self.hover or self.drag):
            self._to(0.0)

    def _m(self):
        M = px(12)
        top, bot = M, self.height() - M
        tl = max(1, bot - top)
        rng, page = self.sb.maximum(), self.sb.pageStep()
        hl = min(tl, max(px(24), int(tl * page / max(1, rng + page) * 0.82)))
        y = top + (tl - hl) * self.sb.value() / rng if rng else top
        return top, bot, tl, hl, y, rng

    def paintEvent(self, _e):
        top, bot, tl, hl, y, rng = self._m()
        k, c = self.k, self.c
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        tt = px(2) + (px(4) - px(2)) * k
        cx = self.width() - px(4)
        p.setPen(Qt.NoPen)
        c0, c1 = QColor("#8A8A8A"), QColor("#9E9E9E")
        col = QColor(int(c0.red() + (c1.red() - c0.red()) * k),
                     int(c0.green() + (c1.green() - c0.green()) * k),
                     int(c0.blue() + (c1.blue() - c0.blue()) * k))
        p.setBrush(col)
        p.drawRoundedRect(QRectF(cx - tt / 2, y, tt, hl), tt / 2, tt / 2)
        if False:
            ac = QColor("#9E9E9E")
            ac.setAlpha(int(255 * k))
            p.setPen(Qt.NoPen)
            p.setBrush(ac)
            a = px(3.0)
            h = px(4.5)
            ty, by = top / 2.0, bot + top / 2.0
            p.drawPolygon(QPolygonF([QPointF(cx - a, ty + h / 2), QPointF(cx, ty - h / 2), QPointF(cx + a, ty + h / 2)]))
            p.drawPolygon(QPolygonF([QPointF(cx - a, by - h / 2), QPointF(cx, by + h / 2), QPointF(cx + a, by - h / 2)]))

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        self._wanim.stop()
        top, bot, tl, hl, ty, rng = self._m()
        y, sb = e.position().y(), self.sb
        if y < top:
            sb.setValue(sb.value() - sb.singleStep() * 2)
        elif y > bot:
            sb.setValue(sb.value() + sb.singleStep() * 2)
        elif ty <= y <= ty + hl:
            self.drag, self._off = True, y - ty
        else:
            sb.setValue(sb.value() + (sb.pageStep() if y > ty else -sb.pageStep()))
        self._wake()

    def mouseMoveEvent(self, e):
        if self.drag:
            top, bot, tl, hl, ty, rng = self._m()
            if tl > hl:
                self.sb.setValue(int(round((e.position().y() - self._off - top) / (tl - hl) * rng)))

    def mouseReleaseEvent(self, e):
        self.drag = False
        if not self.rect().contains(e.position().toPoint()):
            self.hover = False
            self.idle.start()

    def enterEvent(self, _e):
        self.hover = True
        self.idle.stop()
        self._to(1.0)

    def leaveEvent(self, _e):
        self.hover = False
        if not self.drag:
            self.idle.start()

    def wheelEvent(self, e):
        dy = e.angleDelta().y()
        if not dy or self.sb.maximum() <= 0:
            return
        base = self._wanim.endValue() if self._wanim.state() == QPropertyAnimation.Running else self.sb.value()
        step = px(34)
        try:
            cw = self.area.widget()
            rows = [r for r in cw.findChildren(HybridRow) if r.app and r.isVisible() and r.height() > 0]
            if rows:
                lay = rows[0].parentWidget().layout()
                step = max(1, rows[0].height() + (lay.spacing() if lay and lay.spacing() > 0 else 0))
        except Exception:
            pass
        mx, mn = self.sb.maximum(), self.sb.minimum()
        clicks = max(1, int(round(abs(dy) / 120.0)))
        idx = int(round(float(base) / step)) - (clicks if dy > 0 else -clicks)
        tgt = idx * step
        if mx - tgt < step / 2.0:
            tgt = mx
        elif tgt > mn:
            tgt += 4
        tgt = max(mn, min(mx, tgt))
        self._wanim.stop()
        self._wanim.setStartValue(self.sb.value())
        self._wanim.setEndValue(tgt)
        self._wanim.start()


class HdrIcon(QWidget):
    def __init__(self, c, Z):
        super().__init__()
        self.c, self.kind, self.mute = c, "speaker", False
        self.setFixedSize(Z, Z)

    def set(self, kind, mute):
        if (kind, mute) != (self.kind, self.mute):
            self.kind, self.mute = kind, mute
            self.update()

    def paintEvent(self, _e):
        col = "#FF4D4F" if self.mute else ("#1A1A1A" if system_is_light() else "#FFFFFF")
        p = QPainter(self)
        draw_glyph_vector(p, self.kind, QRectF(0, 0, self.width(), self.height()), col, self.mute)


class KeyCaps(QWidget):
    """Раздельные кейкапы горячей клавиши в стиле Windows 11."""
    ABBR = {"CTRL": "Ctrl", "CONTROL": "Ctrl", "SHIFT": "Shift", "ALT": "Alt", "PAGEDOWN": "PgDn",
            "PAGEUP": "PgUp", "WIN": "Win", "WINDOWS": "Win", "LWIN": "Win", "RWIN": "Win"}

    def __init__(self, c):
        super().__init__()
        self.c, self.text = c, ""
        self.font_ = seg_font(8)
        self.font_.setWeight(QFont.Medium)
        self.font_.setCapitalization(QFont.MixedCase)
        self.H = px(18)
        self.setFixedHeight(self.H)
        self.set_keys("")

    def set_keys(self, s):
        parts = [k for k in str(s or "").replace(" ", "").split("+") if k]
        text = "+".join(self.ABBR.get(k.upper(), k.upper()) for k in parts).upper() if parts else "—"
        if text != self.text or self.width() < 2 * px(6):
            self.text = text
            w = QFontMetrics(self.font_).horizontalAdvance(text) + 2 * px(6) + 2
            self.setFixedWidth(max(px(18), w))
            self.update()
        self.setVisible(True)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        r = QRectF(0.5, 0.5, self.width() - 1, self.H - 1)
        _light = system_is_light()
        p.setPen(QPen(QColor("#CCCCCC" if _light else "#4A4A4A"), 1))
        p.setBrush(QColor("#E5E5E5") if _light else Qt.NoBrush)
        p.drawRoundedRect(r, px(3), px(3))
        p.setPen(QColor("#1A1A1A" if _light else "#F3F3F3"))
        p.setFont(self.font_)
        p.drawText(r, Qt.AlignHCenter | Qt.AlignVCenter, self.text)


class HeaderBar(QWidget):
    """Шапка: микрофон (слева), устройство вывода (строго по центру), весь звук (справа)."""
    PAD = 9  # 1px рамка окна + 9 = 10 px от края окна

    def __init__(self, app, c):
        super().__init__()
        self.app, self.c, self._kind = app, c, "box"
        self.setFixedHeight(px(34))
        Z = px(20)

        def mk(kind):
            w = QWidget(self)
            l = QHBoxLayout(w)
            l.setContentsMargins(0, 0, 0, 0)
            l.setSpacing(px(6))
            ic, cp = HdrIcon(c, Z), KeyCaps(c)
            ic.kind = kind
            l.addWidget(ic, 0, Qt.AlignVCenter)
            l.addWidget(cp, 0, Qt.AlignVCenter)
            return w, ic, cp
        self.mw, self.mi, self.mc = mk("mic")      # микрофон: слева
        self.aw, self.ai, self.ac = mk("speaker")  # весь звук: по центру
        self.ow, self.oi, self.oc = mk("box")      # устройство вывода: справа
        row = QHBoxLayout(self)
        row.setContentsMargins(px(self.PAD), 0, px(self.PAD), 0)
        row.setSpacing(0)
        row.addWidget(self.mw, 0, Qt.AlignVCenter)
        row.addStretch(1)
        row.addWidget(self.aw, 0, Qt.AlignVCenter)
        row.addStretch(1)
        row.addWidget(self.ow, 0, Qt.AlignVCenter)

    def _place(self):
        # строгое центрирование среднего блока: выравниваем боковые блоки по ширине
        # 1-й блок — у левого края, 3-й — у правого, 2-й — по центру между ними (равные растяжки)
        return

    def sync(self):
        sl = self.app.menu_state.get("sliders") or []
        self.oi.set(self._kind, False)
        _o = next((x for x in sl if getattr(x, "kind", None) == RENDER), (sl[0] if sl else None))
        _ol = float(getattr(_o, "level", 0.0)) if _o is not None else 0.0
        _om = effective_mute(_ol, bool(getattr(_o, "mute", False))) if _o is not None else False
        self.ai.set(speaker_glyph_kind(_ol), _om)
        self.mi.set("mic", bool(sl[1].mute) if len(sl) > 1 else False)

    def refresh(self):
        try:
            self._kind = "phones" if _out_is_phones() else "box"
        except Exception:
            pass
        self.oc.set_keys(config.get("cycle_audio") or "")
        self.mc.set_keys(config.get("mute") or "")
        self.ac.set_keys(config.get("deafen") or "")
        self.sync()
        self._place()


class Bridge(QObject):
    cmd = Signal(str)


class MenuWindow(QWidget):
    def __init__(self, app):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.app = app
        lay = QVBoxLayout(self)
        lay.setContentsMargins(1, 1, 1, 1)
        lay.setSpacing(0)
        self.box = None

    def paintEvent(self, _e):
        c = self.app.colors
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(c["sep"]))
        p.fillRect(self.rect().adjusted(1, 1, -1, -1), QColor(c["bg"]))

    def changeEvent(self, e):
        if e.type() == QEvent.ActivationChange and not self.isActiveWindow():
            QTimer.singleShot(120, self._chk)
        super().changeEvent(e)

    def _chk(self):
        try:
            if self.app.menu_win is not self or self.isActiveWindow():
                return
            if QApplication.activeWindow() is self:
                return
        except RuntimeError:
            return
        self.app.close_menu()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape and not getattr(self.app, "_editing", False):
            self.app.close_menu()
            return
        super().keyPressEvent(e)

    def showEvent(self, e):
        super().showEvent(e)
        self.setMouseTracking(True)
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def wheelEvent(self, e):
        self.app._mixer_wheel(e.angleDelta().y())


class KeyVal(QWidget):
    """Значение горячей клавиши в окне настроек: бейдж-капсула (назначена) или обычный текст (статус)."""
    FS = 10.5  # = 14 px

    def __init__(self, min_w=0):
        super().__init__()
        self.text, self.mode, self.fg, self.min_w = "", "plain", "#fff", min_w
        self.setFixedHeight(QFontMetrics(seg_font(self.FS)).height() + px(8))
        self.setMinimumWidth(min_w)

    def _font(self):
        return seg_font(self.FS, False)

    def set_state(self, text, mode, fg):
        self.text, self.mode, self.fg = text, mode, fg
        pad = (2 * px(9) + 2) if mode == "badge" else px(2)
        self.setFixedWidth(max(self.min_w, QFontMetrics(self._font()).horizontalAdvance(text) + pad))
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        p.setFont(self._font())
        if self.mode == "badge":
            light = system_is_light()
            r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
            p.setPen(QPen(QColor("#CCCCCC" if light else "#4A4A4A"), 1))
            p.setBrush(QColor("#E5E5E5") if light else Qt.NoBrush)
            p.drawRoundedRect(r, px(6), px(6))
            p.setPen(QColor("#1A1A1A" if light else "#F3F3F3"))
            p.drawText(r, Qt.AlignCenter, self.text)
        else:
            p.setPen(QColor(self.fg))
            p.drawText(QRectF(self.rect()), Qt.AlignRight | Qt.AlignVCenter, self.text)


class LangBtn(ClickLabel):
    """Кнопка языка: плавное увеличение на 8% при наведении (текст рисуется вручную)."""
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._hs = 1.0
        self._hanim = QPropertyAnimation(self, b"hoverScale", self)
        self._hanim.setEasingCurve(QEasingCurve.OutCubic)

    def _get_hs(self):
        return self._hs

    def _set_hs(self, v):
        self._hs = float(v)
        self.update()

    hoverScale = Property(float, _get_hs, _set_hs)

    def _to(self, target):
        self._hanim.stop()
        self._hanim.setDuration(120)
        self._hanim.setStartValue(self._hs)
        self._hanim.setEndValue(target)
        self._hanim.start()

    def enterEvent(self, e):
        ClickLabel.enterEvent(self, e)
        self._to(1.08)

    def leaveEvent(self, e):
        ClickLabel.leaveEvent(self, e)
        self._to(1.0)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        from PySide6.QtGui import QFontMetricsF
        f = seg_font(10, True)
        fm = QFontMetricsF(f)
        txt = self.text()
        path = QPainterPath()
        path.addText((self.width() - fm.horizontalAdvance(txt)) / 2.0,
                     (self.height() - fm.height()) / 2.0 + fm.ascent(), f, txt)
        p.translate(self.width() / 2.0, self.height() / 2.0)
        p.scale(self._hs, self._hs)
        p.translate(-self.width() / 2.0, -self.height() / 2.0)
        p.fillPath(path, QColor(self._fg))


class ExitLabel(ClickLabel):
    """Кнопка «Выход»: текст рисуется вектором, плавный масштаб при hover/press."""
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._sc = 1.0
        self._over = self._down = False
        self.setContentsMargins(px(4), 0, px(4), 0)  # запас под масштаб; центр не смещается
        self._sa = QVariantAnimation(self)
        self._sa.setDuration(120)
        self._sa.setEasingCurve(QEasingCurve.OutCubic)
        self._sa.valueChanged.connect(self._on_sc)

    def _on_sc(self, v):
        self._sc = float(v)
        self.update()

    def _go(self):
        self._sa.stop()
        self._sa.setStartValue(self._sc)
        self._sa.setEndValue(0.96 if self._down else (1.06 if self._over else 1.0))
        self._sa.start()

    def hover_to(self, on):
        self._over = on
        if not on:
            self._down = False
        self._go()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._down = True
            self._go()
        ClickLabel.mousePressEvent(self, e)

    def mouseReleaseEvent(self, _e):
        self._down = False
        self._go()

    def paintEvent(self, _e):
        from PySide6.QtGui import QFontMetricsF
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing | QPainter.SmoothPixmapTransform)
        f = seg_font(self._sz, self._bold)
        fm = QFontMetricsF(f)
        txt = self.text()
        path = QPainterPath()
        path.addText((self.width() - fm.horizontalAdvance(txt)) / 2.0,
                     (self.height() - fm.height()) / 2.0 + fm.ascent(), f, txt)
        p.translate(self.width() / 2.0, self.height() / 2.0)
        p.scale(self._sc, self._sc)
        p.translate(-self.width() / 2.0, -self.height() / 2.0)
        p.fillPath(path, QColor(self._fg))


class SettingsWindow(QWidget):
    def __init__(self, app):
        super().__init__(None, Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.app = app
        self.temp_cfg = config.copy()
        self.rec = None
        self.ready = False
        self.auto_on = is_autostart_enabled()
        self._drag = None
        self.c = get_theme_colors()
        self.setWindowTitle(tr("settings_title"))
        self._refresh_window_icon()
        self.setFocusPolicy(Qt.StrongFocus)
        PADX, ROW_PY = px(22), px(6)
        RM = PADX  # правый внутренний отступ правой колонки (= левому)
        M = px(26) - 1  # 26 px от края окна (рамка 1 px)
        LM = px(3)  # запас под увеличение кнопок языка
        _spad = int(round(10 * UI_ZOOM))  # внутренний отступ трека слайдера
        root = QVBoxLayout(self)
        root.setContentsMargins(1, 1, 1, 1)
        root.setSpacing(0)
        self.sub_lbls, self.txt_lbls, self.seps = [], [], []
        self.hk_val, self.hk_btn, self.clr_btn, self.hk_seps = {}, {}, {}, []

        # --- заголовок ---
        self.top = QWidget()
        tl = QHBoxLayout(self.top)
        tl.setContentsMargins(M, px(10), M - (px(30) - px(16)) // 2 - px(16) // 4, px(6))
        self.title = mklabel("", "#fff", 11, True)
        tl.addWidget(self.title)
        tl.addStretch(1)
        self.close_btn = IconBtn("close", px(30), px(30), px(16), "#fff", "#ff4d4f", self.save_and_close, anim=True)
        tl.addWidget(self.close_btn)
        root.addWidget(self.top)

        lh = QFontMetrics(seg_font(10)).lineSpacing()

        def mk_sep():
            s = hline("#000", px(10), px(10))
            root.addSpacing(px(4) - ROW_PY if False else 0)
            root.addWidget(s)
            self.seps.append(s)

        def row():
            w = QWidget()
            l = QHBoxLayout(w)
            l.setContentsMargins(M, ROW_PY, M, ROW_PY)
            l.setSpacing(0)
            root.addWidget(w)
            return w, l

        # --- 3 строки горячих клавиш: подпись | значение | Задать | × ---
        _fm = QFontMetrics(seg_font(10.5))
        _fmb = QFontMetrics(seg_font(10, True))
        _fk = QFontMetrics(seg_font(KeyVal.FS))
        Vw = max(_fk.horizontalAdvance(tr(kk, lg)) for kk in ("not_set", "press_short") for lg in ("ru", "en")) + px(6)
        # единая ширина правого столбца (✕ / ENG) и левой колонки подписей
        E = max(px(24), _fmb.horizontalAdvance("ENG") + px(6))
        Lw = max(_fm.horizontalAdvance(tr(kk, lg)) for kk in ("hk_mic", "hk_audio", "hk_deafen") for lg in ("ru", "en")) + px(4)
        Ew = _fmb.horizontalAdvance("ENG")  # точная ширина «ENG»: буква G на правой направляющей
        Ec = 2 * Ew - px(13)  # ширина кнопки ✕: правый край иконки на правой направляющей
        _right = px(64) + px(4) + 1 + px(7) + Ec
        _gap = px(8)
        _cw_full = _fmb.horizontalAdvance("0") * 13
        _cw_min = _fmb.horizontalAdvance("0") * 10
        PW = px(14)  # карандаш = размер ✕
        _sep_gap = max(px(8), px(7) + (Ec - px(13)) // 2 + px(1))  # одинаковый просвет карандаш|черта и черта|✕
        _pre_pen = px(10)
        _right2 = Vw + _pre_pen + PW + _sep_gap + 1 + px(7) + Ec
        _W = max(px(384) - px(62), 2 + 2 * PADX + Lw + _right2 + 2 * _gap) + px(18)
        self.setFixedWidth(_W)
        # ширина трека: от левого края колонки статусов до правой направляющей
        _slider_w = Vw + _pre_pen + PW + _sep_gap + 1 + px(7) + Ec - (Ec - px(13)) // 2
        cw = max(_cw_min, min(_cw_full, _W - 2 - 2 * PADX - Lw - _right - 2 * _gap))
        # зазоры карандаш|черта и черта|✕ по ~10 px между видимыми краями глифов; суммарная ширина прежняя
        _g1 = max(0, px(10) - int(round(3 * PW / 16.0)))
        _g2 = max(0, px(10) - PW // 2)
        _pre_pen2 = _pre_pen + 2 * px(10) + Ew - _g1 - _g2 - PW
        BS, BG = px(28), px(16)  # виджет кнопки 28x28 с запасом под увеличение; глиф как у ✕ закрытия окна
        _d = (BS - PW) // 2
        _rp = max(0, BS - (_g2 + PW))  # свободное место справа от ✕ внутри виджета
        for k, key in (("mute", "hk_mic"), ("cycle_audio", "hk_audio"), ("deafen", "hk_deafen")):
            w, l = row()
            w.layout().setContentsMargins(M, ROW_PY, M - _rp, ROW_PY)
            sub = mklabel("", "#fff", 10.5)
            sub.setFixedWidth(Lw)
            l.addWidget(sub)
            self.sub_lbls.append((sub, key))
            l.addStretch(1)
            val = KeyVal(0)
            l.addWidget(val, 0, Qt.AlignVCenter)
            l.addSpacing(_pre_pen2 - _d)
            btn = IconBtn("edit", BS, px(34), BG, "#8e8e93", "#fff", lambda kk=k: self.record_key(kk), anim=True)
            l.addWidget(btn, 0, Qt.AlignCenter)
            l.addSpacing(max(0, _g1 - _d))
            hs = QFrame()
            hs.setFixedSize(1, lh)
            l.addWidget(hs)
            self.hk_seps.append(hs)
            l.addSpacing(max(0, _g2 + PW - (BS - _rp)))
            clr = IconBtn("close", BS, px(34), BG, "#8e8e93", RED_HEX, lambda kk=k: self.clear_key(kk), anim=True)
            clr.ralign = True
            clr.rpad = _rp
            l.addWidget(clr)
            self.hk_val[k], self.hk_btn[k], self.clr_btn[k] = val, btn, clr
        mk_sep()

        # --- звуковые сигналы ---
        w, l = row()
        w.layout().setContentsMargins(M, ROW_PY + px(6), M, 0)
        lbl = mklabel("", "#fff", 10.5)
        l.addWidget(lbl)
        self.txt_lbls.append((lbl, "mic_sound"))
        l.addStretch(1)
        self.snd_toggle = Toggle(lambda: (self.temp_cfg.update({"mic_sound": not self.temp_cfg.get("mic_sound", True)}),
                                          self.update_ui()))
        l.addWidget(self.snd_toggle)
        snd_lay = l
        w, l = row()
        w.layout().setContentsMargins(M, px(6), M - _spad, ROW_PY)
        vs = mklabel("", "#fff", 10.5)
        l.addWidget(vs)
        self.sub_lbls.append((vs, "sound_vol"))
        l.setAlignment(vs, Qt.AlignVCenter)
        l.addSpacing(px(18) - _spad)  # трек начинается ровно через 18 px после надписи
        self.slider = SliderTrack(self.c, int(round(28 * UI_ZOOM)))
        self.slider.plain = True
        self.slider.badge_on = True
        self.slider.tip_fn = lambda r: int(round(5 + r * 95))
        l.addWidget(self.slider, 1, Qt.AlignVCenter)
        self.vol_val = mklabel("", "#fff", 10)  # не отображается
        self.slider.pressedAt.connect(self._vol_x)
        self.slider.movedTo.connect(self._vol_x)
        self.slider.released.connect(self._vol_release)
        mk_sep()

        # --- язык: РУС | ENG ---
        w, l = row()
        w.layout().setContentsMargins(M, ROW_PY, M - LM, ROW_PY)
        ll = mklabel("", "#fff", 10.5)
        l.addWidget(ll)
        self.txt_lbls.append((ll, "lang_lbl"))
        l.addStretch(1)
        self.lng_btns = {}
        order = [("ru", "РУС"), ("en", "ENG")]
        for i, (lc, text) in enumerate(order):
            b = LangBtn(text, "#fff", "#fff", lambda v=lc: (self.temp_cfg.update({"lang": v}), self.update_ui()), 10, True)
            b.setFixedWidth((Ew if i == 1 else _fmb.horizontalAdvance(text)) + 2 * LM)
            l.addWidget(b)
            self.lng_btns[lc] = b
            if i == 0:
                l.addSpacing(px(10) - LM)
                self.lng_sep = QFrame()
                self.lng_sep.setFixedSize(1, lh)
                l.addWidget(self.lng_sep)
                l.addSpacing(px(10) - LM)
        mk_sep()

        # --- автозапуск ---
        w, l = row()
        w.layout().setContentsMargins(M, ROW_PY + px(4), M, ROW_PY + px(4))
        al = mklabel("", "#fff", 10.5)
        l.addWidget(al)
        self.txt_lbls.append((al, "autostart"))
        l.addStretch(1)
        self.auto_toggle = Toggle(lambda: (setattr(self, "auto_on", not self.auto_on), self.update_ui()))
        l.addWidget(self.auto_toggle)
        # оси тумблеров совпадают с осью разделителя «|» между РУС и ENG
        l.setContentsMargins(M, ROW_PY + px(4), M, ROW_PY + px(4))
        snd_lay.setContentsMargins(M, ROW_PY + px(6), M, 0)
        # --- Выход (без разделителя; нижняя панель залита тёмным, как «Звуки Windows») ---
        ew = BgWidget("#000000")
        self.exit_panel = ew
        el = QHBoxLayout(ew)
        el.setContentsMargins(0, px(6) + 1, 0, px(10))
        el.addStretch(1)
        self.exit_lbl = ExitLabel("", "#fff", "#ff4d4f", self.app.quit_app, 10.5)
        el.addWidget(self.exit_lbl)
        el.addStretch(1)
        root.addWidget(ew)
        self.ex = {"t": 0.0, "goal": 0.0, "cols": []}
        self._ex_timer = QTimer(self)
        self._ex_timer.setInterval(25)
        self._ex_timer.timeout.connect(self._ex_step)
        self.exit_lbl.enterEvent = lambda e: (self._ex_go(1.0), self.exit_lbl.hover_to(True))
        self.exit_lbl.leaveEvent = lambda e: (self._ex_go(0.0), self.exit_lbl.hover_to(False))

        self._render_ui()
        self.ready = True
        self.adjustSize()
        scr = QGuiApplication.primaryScreen().availableGeometry()
        self.move(scr.center().x() - self.width() // 2, scr.center().y() - self.height() // 2)
        round_corners(self)

    # ----- Выход: плавная красная подсветка -----
    def _ex_apply(self):
        if self.ex["cols"]:
            restyle(self.exit_lbl, fg=self.ex["cols"][int(round(self.ex["t"] * 5))])

    def _ex_go(self, goal):
        self.ex["goal"] = goal
        if not self._ex_timer.isActive():
            self._ex_timer.start()

    def _ex_step(self):
        d = self.ex["goal"] - self.ex["t"]
        if abs(d) < 0.01:
            self.ex["t"] = self.ex["goal"]
            self._ex_apply()
            self._ex_timer.stop()
            return
        self.ex["t"] = min(1.0, max(0.0, round(self.ex["t"] + (0.2 if d > 0 else -0.2), 2)))
        self._ex_apply()

    # ----- громкость сигнала -----
    def _vol_x(self, ratio):
        if not self.temp_cfg.get("mic_sound", True):
            return
        v = int(round(5 + ratio * 95))
        self.temp_cfg["sound_volume"] = v
        config["sound_volume"] = v
        self.vol_val.setText(f"{v}%")
        self.slider.level = (v - 5) / 95.0
        self.slider.update()

    def _vol_release(self):
        self.commit()
        if self.temp_cfg.get("mic_sound", True):
            play_mic_tone(False, custom_vol=self.temp_cfg.get("sound_volume", 60))

    # ----- запись горячих клавиш -----
    def record_key(self, k):
        self.app.hotkeys.update({})
        self._stop_rec_filter()
        self._render_ui()
        lng = self.temp_cfg.get("lang", "ru")
        c = self.c
        self.rec = k
        b = self.hk_btn[k]
        b.set_colors(c["accent"], c["accent"])
        self.hk_val[k].set_state(tr("press_short", lng), "plain", c["accent"])
        QApplication.instance().installEventFilter(self)
        self.activateWindow()
        self.setFocus()

    def _stop_rec_filter(self):
        try:
            QApplication.instance().removeEventFilter(self)
        except Exception:
            pass

    def _cancel_rec(self):
        self._stop_rec_filter()
        self.app.register_hotkeys()
        self._render_ui()

    def eventFilter(self, obj, ev):
        if self.rec is not None and ev.type() == QEvent.MouseButtonPress:
            if obj not in list(self.hk_btn.values()):
                QTimer.singleShot(0, self._cancel_rec)
        return False

    def event(self, e):
        if self.rec is not None and e.type() == QEvent.ShortcutOverride:
            e.accept()
            return True
        return super().event(e)

    def keyPressEvent(self, e):
        if self.rec is None:
            if e.key() == Qt.Key_Escape:
                self.save_and_close()
                return
            super().keyPressEvent(e)
            return
        vk = int(e.nativeVirtualKey())
        if vk in MODIFIER_VKS:
            return
        if vk == 0x1B:
            self._cancel_rec()
            return
        name = vk_to_name(vk)
        if not name:
            return
        parts = []
        m = e.modifiers()
        nmod = sum(1 for f in (Qt.ControlModifier, Qt.AltModifier, Qt.ShiftModifier, Qt.MetaModifier) if m & f)
        if nmod > 1:
            return  # максимум 2 клавиши: 1 модификатор + 1 клавиша
        if m & Qt.ControlModifier:
            parts.append("ctrl")
        if m & Qt.AltModifier:
            parts.append("alt")
        if m & Qt.ShiftModifier:
            parts.append("shift")
        parts.append(name)
        self.temp_cfg[self.rec] = "+".join(parts)
        self._stop_rec_filter()
        self.app.register_hotkeys()
        self.update_ui()

    def clear_key(self, k):
        self.temp_cfg[k] = ""
        self.update_ui()

    # ----- сохранение -----
    def commit(self):
        try:
            if self.auto_on != is_autostart_enabled():
                toggle_autostart()
        except Exception:
            pass
        config.update(self.temp_cfg)
        save_config(config)
        self.app.register_hotkeys()
        self.app.update_icon()
        self.app.refresh_menu()

    def save_and_close(self):
        self.commit()
        self.close()

    def closeEvent(self, e):
        self._stop_rec_filter()
        self.app.register_hotkeys()
        if self.app.settings_win is self:
            self.app.settings_win = None
        super().closeEvent(e)
        self._restore_main_focus()

    def hideEvent(self, e):
        super().hideEvent(e)
        self._restore_main_focus()

    def _restore_main_focus(self):
        mw = getattr(self.app, "menu_win", None)
        if mw is None:
            return
        try:
            if mw.isVisible():
                mw.hide()
        except RuntimeError:
            pass
        return

        def _go(w=mw):
            try:
                if w.isVisible():
                    self.app._enable_hover(w)
                    w.raise_()
                    w.activateWindow()
                    w.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
                    self.app._force_focus(w)
            except RuntimeError:
                pass
        try:
            _go()
            QTimer.singleShot(10, _go)
            QTimer.singleShot(20, _go)
            QTimer.singleShot(80, _go)
        except RuntimeError:
            pass

    def update_ui(self):
        self._render_ui()
        if self.ready:
            self.commit()

    # ----- перетаскивание за заголовок -----
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and e.position().y() < self.top.height() + 2:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag is not None and (e.buttons() & Qt.LeftButton):
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, _e):
        self._drag = None

    def paintEvent(self, _e):
        c = self.c
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(c["sep"]))
        p.fillRect(self.rect().adjusted(1, 1, -1, -1), QColor(c["bg"]))

    # ----- перекраска -----
    def _render_ui(self):
        self.rec = None
        lng = self.temp_cfg.get("lang", "ru")
        c = get_theme_colors()
        self.c = c
        BG, TEXT, SUB, ACCENT = c["bg"], c["text"], c["sub"], c["accent"]
        self.setWindowTitle(tr("settings_title", lng))
        restyle(self.title, fg=TEXT)
        self.title.setText(tr("settings_title", lng))
        self.close_btn.set_colors(TEXT, "#ff4d4f")
        for lbl, key in self.sub_lbls + self.txt_lbls:
            lbl.setText(tr(key, lng))
            restyle(lbl, fg=TEXT)
        for k in ("mute", "cycle_audio", "deafen"):
            v = self.temp_cfg.get(k, "")
            if v:
                self.hk_val[k].set_state(v.upper(), "badge", TEXT)
            else:
                self.hk_val[k].set_state(tr("none", lng), "badge", TEXT)
            self.hk_btn[k].set_colors(SUB, ACCENT)
            self.clr_btn[k].set_colors(SUB, RED_HEX)
        snd_on = self.temp_cfg.get("mic_sound", True)
        self.snd_toggle.set_state(snd_on, c)
        self.auto_toggle.set_state(self.auto_on, c)
        v = int(self.temp_cfg.get("sound_volume", 60))
        self.vol_val.setText(f"{v}%")
        restyle(self.vol_val, fg=TEXT)
        self.slider.c = c
        self.slider.level = (v - 5) / 95.0
        self.slider.dim = not snd_on
        self.slider.update()
        for lc, b in self.lng_btns.items():
            sel = lng == lc
            b.set_colors(ACCENT if sel else TEXT, ACCENT if sel else TEXT)
        div = "#707070" if not system_is_light() else "#b0b0b0"
        self.lng_sep.setStyleSheet(f"background:{div};")
        for hs in self.hk_seps:
            hs.setStyleSheet(f"background:{div};")
        for s in self.seps:
            s._line.setStyleSheet(f"background:{c['sep']};border:none;")
        base = mix(TEXT, BG, 0.1)
        self.ex["cols"] = [mix(base, "#ff4d4f", i / 5) for i in range(6)]
        self.exit_lbl.setText("Выход" if lng == "ru" else "Exit")
        self.exit_lbl.rest = self.ex["cols"][0]
        self._ex_apply()
        self.exit_panel.color = mix(BG, "#000000", 0.2 if BG < "#80" else 0.04)
        self.exit_panel.update()
        self.update()

    def _refresh_window_icon(self):
        col = "#1A1A1A" if _taskbar_is_light() else "#FFFFFF"
        self.setWindowIcon(make_settings_window_icon(col))

    def showEvent(self, e):
        self._refresh_window_icon()
        super().showEvent(e)

    def _theme_refresh(self):
        if self.rec is not None:
            return False
        self._refresh_window_icon()
        self._render_ui()
        return True


class AudioApp(QObject):
    def __init__(self, qapp):
        super().__init__()
        self.qapp = qapp
        self._deb = {}
        self._rv = None
        self._pending_mute = None
        self.mixer_open = False
        self.menu_win = None
        self.menu_state = {}
        self.settings_win = None
        self._editing = False
        self._op_id = 0
        self._out_timer = None
        self._mixer_vis = 0
        self._mixer_scroll = 0
        self._mixer_job = None
        self._theme_sig = None
        self.colors = get_theme_colors()
        self.bridge = Bridge()
        self.bridge.cmd.connect(self._run_cmd)
        try:
            remove_legacy_autostart()
        except Exception:
            pass
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AudioPulse.App.1.0")
        except Exception:
            pass
        self.app_icon = make_app_icon()
        qapp.setWindowIcon(self.app_icon)
        self._apply_tooltip_style()

        self.tray = QSystemTrayIcon(make_tray_icon(is_muted(), self._out_muted()))
        self.tray.setToolTip(self.tooltip_text())
        self.tray.activated.connect(self._on_tray)
        self.tray.show()
        _APP_INSTANCE[0] = self
        self._dev_icon_timer = QTimer(self)
        self._dev_icon_timer.setSingleShot(True)
        self._dev_icon_timer.setInterval(1800)
        self._dev_icon_timer.timeout.connect(self._restore_tray_icon)
        QTimer.singleShot(300, self._warm_up)

        self.hotkeys = HotkeyManager(self._on_hotkey)
        self.register_hotkeys()

        self._last_taskbar_light = _taskbar_is_light()
        self._last_out_muted = None
        self._last_out_level = None
        self._tick_n = 0
        self._t_tick = QTimer(self)
        self._t_tick.timeout.connect(self._theme_tick)
        self._t_tick.start(300)
        self._t_poll = QTimer(self)
        self._t_poll.timeout.connect(self._theme_poll)
        self._t_poll.start(1200)
        self._vu_timer = QTimer(self)
        self._vu_timer.setInterval(16)
        self._hover_chain = []
        self._hover_timer = QTimer(self)
        self._hover_timer.setInterval(50)
        self._hover_timer.timeout.connect(self._hover_tick)
        self._vu_timer.timeout.connect(self._vu_tick)

    # ----- трей -----
    def _on_tray(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.toggle_dark_menu()
        elif reason == QSystemTrayIcon.Context:
            self.toggle_mute()
        elif reason == QSystemTrayIcon.MiddleClick:
            self.toggle_deafen()

    def _apply_tooltip_style(self):
        c = self.colors
        self.qapp.setStyleSheet(
            f"QToolTip{{background:{c['badge']};color:{c['text']};border:1px solid {c['sep']};"
            f"padding:3px 8px;font-family:'Segoe UI';font-size:9pt;}}")

    def tooltip_text(self, muted=None):
        if config.get("lang", "ru") == "en":
            hint = "LMB: Menu | RMB: Mic | MMB: Mute all sound"
        else:
            hint = "ЛКМ: Меню | ПКМ: Микрофон | СКМ: Весь звук"
        return f"Audio Pulse\n{hint}"[:127]

    def _theme_tick(self):
        try:
            changed = False
            self._tick_n += 1
            if self._tick_n % 7 == 0:
                cur = _taskbar_is_light()
                if cur != self._last_taskbar_light:
                    self._last_taskbar_light = cur
                    changed = True
            om = bool(self._out_silent())
            if self._last_out_muted is not None and om != self._last_out_muted:
                changed = True
            if self._last_out_muted is None:
                self._last_out_muted = om
            try:
                _lv = float(self._render_iface().GetMasterVolumeLevelScalar())
            except Exception:
                _lv = None
            if _lv is not None and self._last_out_level is not None and abs(_lv - self._last_out_level) > 0.004:
                changed = True
            if _lv is not None:
                self._last_out_level = _lv
            if changed:
                self.sync_out_icons_now()
        except Exception:
            pass

    def _debounce(self, key, ms=200):
        now = time.perf_counter()
        if now - self._deb.get(key, 0) < ms / 1000.0:
            return False
        self._deb[key] = now
        return True

    def _render_iface(self):
        with _AUDIO_LOCK:
            if self._rv is None:
                self._rv = render_volume()
            return self._rv

    def _out_muted(self):
        if self._pending_mute is not None:
            return self._pending_mute
        try:
            with _AUDIO_LOCK:
                return bool(self._render_iface().GetMute())
        except Exception:
            self._rv = None
            return False

    def _out_silent(self):
        """Единое правило Mute для устройства вывода: флаг Mute ИЛИ громкость 0%."""
        if self._pending_mute is not None:
            return bool(self._pending_mute)
        try:
            with _AUDIO_LOCK:
                _if = self._render_iface()
                return effective_mute(float(_if.GetMasterVolumeLevelScalar()), bool(_if.GetMute()))
        except Exception:
            self._rv = None
            return False

    def sync_out_icons_now(self):
        """Мгновенно перерисовывает динамик у ползунка вывода, в шапке и в трее под текущую громкость."""
        try:
            _h = self.menu_state.get("hdr")
            if _h is not None:
                _h.sync()
            for sl in self.menu_state.get("sliders", []):
                if getattr(sl, "kind", None) == RENDER:
                    sl.draw_icon()
        except Exception:
            pass
        try:
            self._show_device_icon()
            self.update_icon()
        except Exception:
            pass

    def _cycle(self):
        if self._debounce("cycle"):
            cycle_render_bg(lambda: self.bridge.cmd.emit("out_switched"))

    def _on_hotkey(self, hotkey_id):
        name = {1: "mute", 2: "cycle", 3: "deafen"}.get(hotkey_id)
        if name:
            self.bridge.cmd.emit(name)

    def open_sound_settings(self):
        try:
            os.startfile("mmsys.cpl")
        except Exception:
            try:
                ctypes.windll.shell32.ShellExecuteW(None, "open", "mmsys.cpl", None, None, 1)
            except Exception:
                pass

    def _run_cmd(self, cmd):
        try:
            if cmd == "toggle_menu":
                self.toggle_dark_menu()
            elif cmd == "mute":
                self.toggle_mute()
            elif cmd == "deafen":
                self.toggle_deafen()
            elif cmd == "sound_settings":
                self.open_sound_settings()
            elif cmd == "cycle":
                self._cycle()
            elif cmd == "update_icon":
                self.update_icon()
                self.refresh_menu()
            elif cmd == "refresh_menu":
                self.refresh_menu()
            elif cmd == "out_switched":
                self._show_device_icon()
                self.refresh_menu()
        except Exception:
            import traceback
            _dbg(f"cmd {cmd} error:\n" + traceback.format_exc())

    def _show_device_icon(self):
        self._rv = None  # устройство вывода могло смениться — читаем его заново, а не из кэша
        try:
            _if = self._render_iface()
            _lvl = float(_if.GetMasterVolumeLevelScalar())
            _mut = effective_mute(_lvl, bool(_if.GetMute()))
            self._last_out_level = _lvl
        except Exception:
            _lvl, _mut = 1.0, False
        try:
            self.tray.setIcon(make_tray_device_icon(_out_is_phones(), _lvl, _mut))
        except Exception:
            return
        self._dev_icon_timer.start()

    def _restore_tray_icon(self):
        self.update_icon()

    def update_icon(self):
        muted = is_muted()
        try:
            om = bool(self._out_silent())
        except Exception:
            om = False
        self._last_out_muted = om
        if not self._dev_icon_timer.isActive():
            self.tray.setIcon(make_tray_icon(muted, om))
        try:
            self.tray.setToolTip(self.tooltip_text(muted))
        except Exception:
            pass

    def toggle_mute(self):
        if not self._debounce("mic"):
            return
        try:
            with _AUDIO_LOCK:
                vol = mic_volume()
                new_state = 0 if vol.GetMute() else 1
                vol.SetMute(new_state, None)
            play_mic_tone(bool(new_state))
        except Exception:
            pass
        self.update_icon()
        self.refresh_menu(full=False)

    def set_output_mute(self, mute, done=None):
        if not self._debounce("out"):
            return
        mute = bool(mute)
        self._op_id += 1
        op = self._op_id
        if self._out_timer is not None:
            self._out_timer.stop()
            self._out_timer = None

        def apply():
            self._out_timer = None
            if op != self._op_id:
                return
            for _ in range(2):
                try:
                    with _AUDIO_LOCK:
                        self._render_iface().SetMute(1 if mute else 0, None)
                    break
                except Exception:
                    self._rv = None
            self._pending_mute = None
            _PENDING_OUT[0] = None
            self._show_output_mute(mute)
            self.update_icon()
            if done:
                done()

        self._pending_mute = mute
        _PENDING_OUT[0] = mute
        if mute:
            self._show_output_mute(mute)
            self.update_icon()
            dur = play_deafen_tone(True) or 0
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(apply)
            t.start(max(180, min(int(dur), 3000) + 80))
            self._out_timer = t
        else:
            apply()
            self._show_output_mute(False)
            play_deafen_tone(False)

    def _show_output_mute(self, mute):
        try:
            for sl in self.menu_state.get("sliders", []):
                if sl.kind == RENDER:
                    sl.sync_mute(mute)
            _h = self.menu_state.get("hdr")
            if _h is not None:
                _h.sync()
            dl = self.menu_state.get("rows", {}).get("deafen")
            if dl:
                t, col = self._deafen_look(get_theme_colors(), mute)
                dl.setText(t)
                restyle(dl, fg=col)
        except Exception:
            pass

    def toggle_deafen(self):
        self.set_output_mute(not self._out_muted())

    def register_hotkeys(self):
        self.hotkeys.update({1: config.get("mute", ""), 2: config.get("cycle_audio", ""),
                             3: config.get("deafen", "")})

    # ----- VU-цикл -----
    def _vu_tick(self):
        try:
            if self.menu_win is None:
                self._vu_timer.stop()
                return
            now = time.perf_counter()
            _h = self.menu_state.get("hdr")
            if _h is not None:
                _h.sync()
            for sl in self.menu_state.get("sliders", []):
                try:
                    sl.tick(now)
                except Exception:
                    pass
            if self.mixer_open:
                mix_ = self.menu_state.get("mix_sliders", [])
                for sl in mix_:
                    try:
                        sl.tick(now)
                    except Exception:
                        pass
                if now - getattr(self, "_mixer_chk", 0) > 1.5:
                    self._mixer_chk = now
                    if not any(sl.dragging for sl in mix_):
                        sig = tuple((g[0], len(g[2])) for g in self._mixer_groups())
                        if sig != getattr(self, "_mixer_sig", None):
                            self._mixer_fill()
        except Exception:
            import traceback
            _dbg("vu_tick error:\n" + traceback.format_exc())

    def _warm_up(self):
        # фоновый прогрев кэша устройств (без показа окон)
        def work():
            try:
                comtypes.CoInitialize()
                list_devices(RENDER)
                list_devices(CAPTURE)
                default_id(RENDER)
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def close_menu(self):
        fin = getattr(self, "_edit_finish", None)
        if fin:
            try:
                fin(False)
            except Exception:
                pass
        self._vu_timer.stop()
        self.mixer_open = False
        if self._mixer_job is not None:
            self._mixer_job.stop()
            self._mixer_job = None
        for sl in self.menu_state.get("sliders", []) + self.menu_state.get("mix_sliders", []):
            try:
                sl.close_stream()
            except Exception:
                pass
        win, self.menu_win = self.menu_win, None
        self.menu_state = {}
        self._editing = False
        if win is not None:
            win.hide()
            win.deleteLater()

    def _deafen_look(self, c, om=None):
        if om is None:
            om = self._out_muted()
        return (f"●  {tr('st_sound_off') if om else tr('st_sound_on')}",
                c.get("mic_off", RED_HEX) if om else c.get("mic_on", "#30d158"))

    def refresh_menu(self, full=True):
        with _AUDIO_LOCK:
            self._refresh_menu_impl(full)

    def _refresh_menu_impl(self, full):
        if not (self.menu_win and self.menu_state):
            return
        if full:
            self._rv = None
        c = get_theme_colors()
        dl = self.menu_state.get("rows", {}).get("deafen")
        if dl:
            t, col = self._deafen_look(c)
            dl.setText(t)
            restyle(dl, fg=col)
        muted = is_muted()
        _h = self.menu_state.get("hdr")
        if _h is not None:
            _h.refresh()
        for k, row_lbl in self.menu_state.get("rows", {}).items():
            v = config.get(k)
            hk = getattr(row_lbl, "_hk", None)
            if hk is not None:
                hk.setText(v.upper() if v else tr("none"))
        mic_lbl = self.menu_state.get("mic_lbl")
        if mic_lbl:
            mic_lbl.setText(f"●  {tr('st_mic_off') if muted else tr('st_mic_on')}")
            restyle(mic_lbl, fg=c.get("mic_off", RED_HEX) if muted else c.get("mic_on", "#30d158"))
        cur_r = default_id(RENDER)
        for dev_id, card in self.menu_state.get("renders", {}).items():
            card.set_active(dev_id == cur_r)
        om = self._out_muted()
        for sl in self.menu_state.get("sliders", []):
            if full:
                sl.refresh()
            else:
                sl.sync_mute(om if sl.kind == RENDER else muted)
        cur_c = default_id(CAPTURE)
        for dev_id, card in self.menu_state.get("mics", {}).items():
            card.set_active(dev_id == cur_c)
        for sl in self.menu_state.get("mix_sliders", []):
            try:
                if sl.app and not sl.app[0] and sl.app[1] == tr("sys_sounds"):
                    sl.draw_icon()
            except Exception:
                pass

    # ----- построение главного меню -----
    def _build_menu_legacy(self, win):
        c = get_theme_colors()
        self.colors = c
        BG, HOVER, SEP, BADGE = c["bg"], c["hover"], c["sep"], c["badge"]
        TEXT, ACCENT, RED = c["text"], c["accent"], c["mic_off"]
        old = win.box
        if old is not None:
            old.hide()
            old.setParent(None)
            old.deleteLater()
        clip = self.menu_state.get("clip")
        if clip is not None:
            clip.hide()
            clip.setParent(None)
            clip.deleteLater()
        self.menu_state = {"renders": {}, "mics": {}, "sliders": []}
        self.mixer_open = False
        self._editing = False
        MENU_W = 348
        NAME_PX = MENU_W - px(130)
        box = QWidget()
        win.box = box
        win.layout().addWidget(box)
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, px(4), 0, 0)
        bl.setSpacing(0)

        def hk_text(key):
            v = config.get(key)
            return v.upper() if v else tr("none")

        def badge(text):
            b = mklabel(text, TEXT, 9, True)
            b.setStyleSheet(f"color:{TEXT};background:{BADGE};font-family:'Segoe UI';font-size:9pt;"
                            f"font-weight:bold;padding:{px(2)}px {px(8)}px;")
            return b

        def sep():
            bl.addSpacing(px(3))
            bl.addWidget(hline(SEP, px(10), px(10)))
            bl.addSpacing(px(3))

        def header(text, key=None, cmd=None):
            w = QWidget()
            l = QHBoxLayout(w)
            l.setContentsMargins(px(14), px(4), px(14), px(2))
            lbl = mklabel(text, TEXT, 10.5, "semi")
            l.addWidget(lbl)
            l.addStretch(1)
            lbl._hk = None
            if key:
                hk = badge(hk_text(key))
                l.addWidget(hk)
                lbl._hk = hk
                if cmd:
                    hk.setCursor(Qt.ArrowCursor)
                    hk.mousePressEvent = lambda _e: cmd()
            bl.addWidget(w)
            return lbl

        def status_row(text, fg, key):
            w = QWidget()
            l = QHBoxLayout(w)
            l.setContentsMargins(px(6), 1, px(6), 1)
            lbl = mklabel(text, fg, 10, True)
            lbl.setContentsMargins(px(10), px(3), 0, px(3))
            l.addWidget(lbl, 1)
            hk = badge(hk_text(key))
            l.addSpacing(px(8))
            l.addWidget(hk)
            l.addSpacing(px(2))
            lbl._hk = hk
            bl.addWidget(w)
            return lbl

        def card(dev_id, name, active, cmd, flow):
            cd = DeviceCard(self, win, c, dev_id, name, active, cmd, flow, NAME_PX)
            bl.addWidget(cd)
            return cd

        # ---- Устройство вывода ----
        cyc_lbl = header(tr("playback_hdr"), "cycle_audio", self._cycle)
        cur_r = default_id(RENDER)
        for dev_id, name in list_devices(RENDER):
            self.menu_state["renders"][dev_id] = card(
                dev_id, name, dev_id == cur_r,
                lambda d=dev_id: set_default_bg(d, lambda: self.bridge.cmd.emit("out_switched")), RENDER)
        sl = HybridRow(c, RENDER, lambda m: self.set_output_mute(m))
        bl.addWidget(sl)
        self.menu_state["sliders"].append(sl)
        d_text, d_col = self._deafen_look(c)
        dfn_lbl = status_row(d_text, d_col, "deafen")
        sep()

        # ---- Микрофон ----
        header(tr("mics_hdr"))
        cur_c = default_id(CAPTURE)
        for dev_id, name in list_devices(CAPTURE):
            self.menu_state["mics"][dev_id] = card(
                dev_id, name, dev_id == cur_c,
                lambda d=dev_id: set_default_bg(d, lambda: self.bridge.cmd.emit("update_icon")), CAPTURE)
        ms = HybridRow(c, CAPTURE, lambda m: self.toggle_mute(),
                       on_unmute=lambda: (self.update_icon(), self.refresh_menu(full=False)))
        bl.addWidget(ms)
        self.menu_state["sliders"].append(ms)
        muted = is_muted()
        mic_lbl = status_row(f"●  {tr('st_mic_off') if muted else tr('st_mic_on')}",
                             RED if muted else c["mic_on"], "mute")
        self.menu_state["mic_lbl"] = mic_lbl
        self.menu_state["rows"] = {"mute": mic_lbl, "cycle_audio": cyc_lbl, "deafen": dfn_lbl}
        sep()

        # ---- нижняя панель: Настройки — стрелка — Звуки Windows ----
        bl.addSpacing(px(5))
        bar = QWidget()
        bar.setFixedHeight(MENU_BAR_H)
        bl.addWidget(bar)
        bl.addSpacing(px(7))
        EDGE = px(14)
        bh = QHBoxLayout(bar)
        bh.setContentsMargins(0, 0, 0, 0)
        bh.setSpacing(0)
        sett = ClickLabel(tr("settings"), TEXT, ACCENT,
                          lambda: (self.close_menu(), self.open_settings()), 10)
        sett.setContentsMargins(EDGE, px(5), px(18), 0)
        big = ClickLabel(tr("win_sound"), "#F3F3F3", ACCENT,
                         lambda: (self.close_menu(), self.open_sound_settings()), 10)
        big.setContentsMargins(px(18), px(5), EDGE, 0)
        bh.addWidget(sett)
        bh.addStretch(1)
        bh.addWidget(big)
        strip = Chevron(c, self.toggle_mixer, bar)
        strip.move((win.width() - 2 - strip.width()) // 2 if win.width() > 10 else 0, 0)
        self.menu_state.update(strip=strip, sett=sett, big=big, bar=bar)
        self.menu_state["strip_draw"] = lambda: (
            strip.go(self.mixer_open),
            sett.setVisible(not self.mixer_open),
            big.setVisible(not self.mixer_open))

    def _build_menu(self, win):
        c = get_theme_colors()
        self.colors = c
        BG, SEP, SUB = c["bg"], c["sep"], c["sub"]
        TEXT, ACCENT = c["text"], c["accent"]
        old = win.box
        if old is not None:
            old.hide()
            old.setParent(None)
            old.deleteLater()
        self.menu_state = {"renders": {}, "mics": {}, "sliders": [], "mix_sliders": [], "rows": {}}
        self.mixer_open = True
        self._editing = False
        NAME_PX = 348 - 2 - 2 * px(4) - px(14) - px(16) - px(10) - px(1)
        box = QWidget()
        win.box = box
        win.layout().addWidget(box)
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(0)
        hdr = HeaderBar(self, c)
        bl.addWidget(hdr)

        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.setStyleSheet("QScrollArea{background:transparent;border:none;}")
        area.viewport().setAutoFillBackground(False)
        area.verticalScrollBar().setSingleStep(px(36))
        content = BgWidget(BG)
        cl = QVBoxLayout(content)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        area.setWidget(content)
        fsb = FluentScrollBar(area, c)
        bl.addWidget(area, 1)

        def sep():
            # верхний отступ 6 px перенесён в нижнее поле строки слайдера (общая высота та же)
            cl.addWidget(hline(SEP, px(6), px(6)))
            cl.addSpacing(px(6))

        def grow(row):
            m = row.layout().contentsMargins()
            row.layout().setContentsMargins(m.left(), m.top(), m.right(), m.bottom() + px(6))

        def header(text, gear=False):
            w = QWidget()
            l = QHBoxLayout(w)
            l.setContentsMargins(px(18), 0 if gear else px(4), px(6) + (px(7) if gear else 0), 0 if gear else px(8))
            l.setSpacing(0)
            l.addWidget(mklabel(text, TEXT, 10.5, "semi"), 0, Qt.AlignVCenter)
            l.addStretch(1)
            if gear:
                g = IconBtn("gear", px(24), px(24), px(16), TEXT, ACCENT,
                            lambda: (self.close_menu(), self.open_settings()))
                gw = QWidget()
                gl = QVBoxLayout(gw)
                gl.setContentsMargins(0, 0, 0, 0)
                gl.setSpacing(0)
                gl.addWidget(g)
                l.addWidget(gw, 0, Qt.AlignVCenter)
                l.setAlignment(gw, Qt.AlignVCenter)
            cl.addWidget(w)
            return w

        def card(dev_id, name, active, cmd, flow):
            cd = DeviceCard(self, win, c, dev_id, name, active, cmd, flow, NAME_PX)
            cl.addWidget(cd)
            return cd

        header(tr("playback_hdr"))
        cur_r = default_id(RENDER)
        for dev_id, name in list_devices(RENDER):
            self.menu_state["renders"][dev_id] = card(
                dev_id, name, dev_id == cur_r,
                lambda d=dev_id: set_default_bg(d, lambda: self.bridge.cmd.emit("out_switched")), RENDER)
        sl = HybridRow(c, RENDER, lambda m: self.set_output_mute(m))
        grow(sl)
        cl.addWidget(sl)
        self.menu_state["sliders"].append(sl)
        sep()

        header(tr("mics_hdr"))
        cur_c = default_id(CAPTURE)
        for dev_id, name in list_devices(CAPTURE):
            self.menu_state["mics"][dev_id] = card(
                dev_id, name, dev_id == cur_c,
                lambda d=dev_id: set_default_bg(d, lambda: self.bridge.cmd.emit("update_icon")), CAPTURE)
        ms = HybridRow(c, CAPTURE, lambda m: self.toggle_mute(),
                       on_unmute=lambda: (self.update_icon(), self.refresh_menu(full=False)))
        grow(ms)
        cl.addWidget(ms)
        self.menu_state["sliders"].append(ms)
        sep()

        cl.takeAt(cl.count() - 1)  # убрать нижний отступ разделителя: коридор считается от самой линии
        mixhdr = header(tr("mixer_title"), gear=True)
        self.menu_state["mixhdr"] = (mixhdr, cl, cl.count() - 1)
        mixbox = QWidget()
        ml = QVBoxLayout(mixbox)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(0)
        cl.addWidget(mixbox)

        dark = BG < "#80"
        bar = BgWidget(mix(BG, "#000000", 0.2 if dark else 0.04))
        bar.setFixedHeight(px(44))
        bh = QHBoxLayout(bar)
        bh.setContentsMargins(px(18), 0, px(8), 0)
        big = ClickLabel(tr("win_sound"), SUB, ACCENT,
                         lambda: (self.close_menu(), self.open_sound_settings()), 10)
        big.setContentsMargins(0, 0, 0, 4)
        bh.addWidget(big)
        bh.addStretch(1)
        bl.addWidget(bar)
        self.menu_state.update(hdr=hdr, scroll=area, fsb=fsb, panel=mixbox, big=big, bar=bar)
        hdr.refresh()
        self._mixer_fill()

    def _align_mixer(self, win):
        """Строка «Микшер громкости» точно у нижней границы области прокрутки при scroll=0."""
        try:
            mh, cl, idx = self.menu_state["mixhdr"]
            hdr = self.menu_state["hdr"]
            vp = win.height() - 2 - hdr.height() - 1 - px(44)
            top = 0
            for i in range(idx):
                it = cl.itemAt(i)
                top += it.sizeHint().height()
            lay = mh.layout()
            lay.activate()
            m = lay.contentsMargins()
            nh = mh.sizeHint().height() - 0
            # заголовок сразу под слайдером микрофона (без пустого зазора)
            H = px(44)
            mh.setFixedHeight(H)
            # шестерёнка строго по центру между разделителем (над отступом px(6)) и границей тёмного фона
            lay.setContentsMargins(m.left(), 0, m.right(), 0)
            lbl = lay.itemAt(0).widget()
            if lbl is not None:
                lbl.setContentsMargins(0, 0, 0, 0)  # по центру коридора
            lay.activate()
        except Exception:
            pass

    # ---------------- Микшер громкости (всегда открыт) ----------------
    def _mixer_groups(self):
        with _AUDIO_LOCK:
            return self._mixer_groups_impl()

    def _collect_sessions(self):
        from pycaw.api.audiopolicy import IAudioSessionManager2, IAudioSessionControl2
        from pycaw.utils import AudioSession
        enum = enumerator()
        devs = []
        for role in (0, 2):
            try:
                devs.append(enum.GetDefaultAudioEndpoint(0, role))
            except Exception:
                pass
        try:
            coll = enum.EnumAudioEndpoints(0, 1)
            for i in range(coll.GetCount()):
                devs.append(coll.Item(i))
        except Exception:
            pass
        out, seen_dev, seen = [], set(), set()
        for dev in devs:
            try:
                did = dev.GetId()
            except Exception:
                did = id(dev)
            if did in seen_dev:
                continue
            seen_dev.add(did)
            try:
                mgr = cast(dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None),
                           POINTER(IAudioSessionManager2))
                se = mgr.GetSessionEnumerator()
                cnt = se.GetCount()
            except Exception:
                continue
            for i in range(cnt):
                try:
                    s = AudioSession(se.GetSession(i).QueryInterface(IAudioSessionControl2))
                except Exception:
                    continue
                try:
                    pid = int(s.ProcessId)
                except Exception:
                    pid = 0
                try:
                    iid = s._ctl.GetSessionInstanceIdentifier()
                except Exception:
                    iid = None
                key = (did, iid) if iid else (did, pid, i)
                if key in seen:
                    continue
                seen.add(key)
                out.append(s)
        return out

    def _mixer_groups_impl(self):
        try:
            sessions = self._collect_sessions()
        except Exception:
            sessions = []
        if not sessions:
            try:
                sessions = AudioUtilities.GetAllSessions()
            except Exception:
                return []
        groups, order = {}, []
        for s in sessions:
            try:
                if s.State not in (0, 1):
                    continue
            except Exception:
                pass
            try:
                if int(s.ProcessId) != 0 and s.Process is None and not (s.DisplayName or ""):
                    continue
            except Exception:
                pass
            try:
                if int(s.ProcessId) == os.getpid():
                    continue
                if s.Process is not None and s.Process.name().lower() in ("audiopulse.exe", "audio pulse.exe",
                                                                           "audioswitcher.exe"):
                    continue
            except Exception:
                pass
            name, path = session_info(s)
            key = name.lower()
            if key not in groups:
                groups[key] = [name, path, []]
                order.append(key)
            groups[key][2].append(s)
        return [groups[k] for k in order]

    def _build_mixer(self, win, w, h):
        c = get_theme_colors()
        st = self.menu_state
        st.update({"w": w, "h": h, "avail": h - 2 - MENU_BAR_H - px(3), "mix_sliders": []})
        clip = BgWidget(c["bg"], win)
        panel = BgWidget(c["bg"], clip)
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(0)
        clip.hide()
        st["clip"], st["panel"] = clip, panel
        self._mixer_vis = 0

    def _mixer_fill(self):
        st = self.menu_state
        panel = st.get("panel")
        if not panel:
            return
        c = get_theme_colors()
        SEP, TEXT, SUB = c["sep"], c["text"], c["sub"]
        for sl in st.get("mix_sliders", []):
            try:
                sl.close_stream()
            except Exception:
                pass
        st["mix_sliders"] = []
        lay = panel.layout()
        while lay.count():
            it = lay.takeAt(0)
            wd = it.widget()
            if wd is not None:
                wd.hide()
                wd.setParent(None)
                wd.deleteLater()
        groups = self._mixer_groups()
        self._mixer_sig = tuple((g[0], len(g[2])) for g in groups)
        if not groups:
            e = mklabel(tr("mixer_empty"), SUB, 10.5)
            e.setContentsMargins(px(16), px(8), 0, px(8))
            lay.addWidget(e)
        for name, path, sess in groups:
            grp = SessionGroup(sess)
            if not grp.vols:
                continue
            sl = HybridRow(c, RENDER, lambda m, g=grp: g.SetMute(m),
                           provider=lambda g=grp: (g, g), app=(path, name))
            lay.addWidget(sl)
            st["mix_sliders"].append(sl)

    def _mixer_layout(self):
        st = self.menu_state
        panel, clip = st.get("panel"), st.get("clip")
        if not panel or not clip:
            return
        av, pw = st["avail"], st["w"] - 2
        panel.layout().activate()
        ch = max(av, panel.layout().sizeHint().height())
        st["content_h"] = ch
        self._mixer_scroll = max(0, min(self._mixer_scroll, ch - av))
        panel.setGeometry(0, -self._mixer_scroll, pw, ch)
        th = st.get("thumb")
        if th is None:
            th = QFrame(clip)
            th.setStyleSheet(f"background:{get_theme_colors().get('sub', '#a1a1a6')};border:none;")
            st["thumb"] = th
        if ch <= av:
            th.hide()
            return
        hgt = max(24, int(av * av / ch))
        y = int((av - hgt) * self._mixer_scroll / (ch - av))
        th.setGeometry(pw - 5, y, 3, hgt)
        th.show()
        th.raise_()

    def _mixer_wheel(self, delta):
        return
        st = self.menu_state
        if not self.mixer_open or st.get("content_h", 0) <= st.get("avail", 0):
            return
        self._mixer_scroll += -int(delta / 120) * 44
        self._mixer_layout()

    def toggle_mixer(self):
        if not (self.menu_win and self.menu_state.get("panel")):
            return
        self.mixer_open = not self.mixer_open
        if self.mixer_open:
            self._mixer_scroll = 0
            self._mixer_fill()
            self._mixer_chk = time.perf_counter()
        self._slide_mixer(self.mixer_open)
        try:
            self.menu_state["strip_draw"]()
        except Exception:
            pass

    def _slide_mixer(self, opening):
        st = self.menu_state
        clip = st.get("clip")
        pw, av = st["w"] - 2, st["avail"]
        if self._mixer_job is not None:
            self._mixer_job.stop()
        v0 = self._mixer_vis
        v1 = av if opening else 0
        t0 = time.perf_counter()
        dur = 0.17
        self._mixer_layout()
        timer = QTimer(self)
        timer.setInterval(10)

        def step():
            if self.menu_state is not st:
                timer.stop()
                return
            p = min(1.0, (time.perf_counter() - t0) / dur)
            e = 1 - (1 - p) ** 3
            vis = int(round(v0 + (v1 - v0) * e))
            self._mixer_vis = vis
            if vis > 0:
                clip.setGeometry(1, 1 + av - vis, pw, vis)
                clip.show()
                clip.raise_()
                st["strip"].raise_() if False else None
            else:
                clip.hide()
            if p >= 1:
                timer.stop()
                self._mixer_job = None
        timer.timeout.connect(step)
        timer.start()
        self._mixer_job = timer
        step()

    # ---------- авто-обновление системной темы / акцента ----------
    def _theme_check(self):
        sig = read_system_theme()
        if sig == self._theme_sig:
            return False
        first = self._theme_sig is None
        if not first and not self._theme_apply_open():
            return False
        self._theme_sig = sig
        self.colors = get_theme_colors()
        self._apply_tooltip_style()
        config["theme"] = "light" if sig[0] else "dark"
        return not first

    def _theme_apply_open(self):
        ok = True
        try:
            if self.menu_win and self.menu_state:
                ok = self._rebuild_menu_theme() and ok
        except Exception:
            import traceback
            _dbg("theme menu error:\n" + traceback.format_exc())
        try:
            sw = self.settings_win
            if sw is not None and sw.isVisible():
                ok = sw._theme_refresh() and ok
        except Exception:
            import traceback
            _dbg("theme settings error:\n" + traceback.format_exc())
        return ok

    def _rebuild_menu_theme(self):
        win, st = self.menu_win, self.menu_state
        sls = st.get("sliders", []) + st.get("mix_sliders", [])
        if any(getattr(sl, "dragging", False) for sl in sls) or self._editing:
            return False
        was_open = True
        try:
            scroll = st["scroll"].verticalScrollBar().value()
        except Exception:
            scroll = 0
        if self._mixer_job is not None:
            self._mixer_job.stop()
            self._mixer_job = None
        self._vu_timer.stop()
        for sl in sls:
            try:
                sl.close_stream()
            except Exception:
                pass
        self._build_menu(win)
        self._align_mixer(win)
        self._enable_hover(win)
        self._mixer_chk = time.perf_counter()
        _sa = self.menu_state.get("scroll")
        QTimer.singleShot(0, lambda: _sa.verticalScrollBar().setValue(scroll))
        win.update()
        self._enable_hover(win)
        self._hover_chain = []
        self._vu_timer.start()
        return True

    def _place_strip(self, win):
        st = self.menu_state
        strip, bar = st.get("strip"), st.get("bar")
        if strip is not None and bar is not None:
            strip.move((bar.width() - strip.width()) // 2, 0)

    def _theme_windows_visible(self):
        for w in (self.menu_win, self.settings_win):
            try:
                if w is not None and w.isVisible():
                    return True
            except Exception:
                pass
        return False

    def _theme_poll(self):
        if not self._theme_windows_visible():
            return
        try:
            self._theme_check()
        except Exception:
            pass

    def toggle_dark_menu(self):
        if self.menu_win is not None:
            self.close_menu()
            return
        self._theme_check()
        win = MenuWindow(self)
        self.menu_win = win
        self.colors = get_theme_colors()
        win.setFixedWidth(348)
        self._build_menu(win)
        win.layout().activate()
        w = 348
        h = px(371) - px(4) + (px(44) - (px(31) - px(4)))
        win.setFixedSize(w, h)
        self._align_mixer(win)
        round_corners(win)
        scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        ag = scr.availableGeometry()
        gap = 12
        x = max(ag.left(), ag.right() + 1 - w - gap)  # 12 px от правого края; y — 12 px над панелью задач
        y = max(ag.top(), ag.bottom() + 1 - h - gap)
        win.move(x, y)
        self.mixer_open = True
        self._enable_hover(win)
        win.setMouseTracking(True)
        win.show()
        win.activateWindow()
        win.raise_()
        win.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        self._force_focus(win)
        QTimer.singleShot(0, lambda: self._force_focus(win))
        self._hover_start()
        QTimer.singleShot(60, lambda: self._force_focus(win))
        self._place_strip(win)
        QTimer.singleShot(0, lambda: self._place_strip(win))
        self._vu_timer.start()

    def open_settings(self):
        if self.settings_win is not None:
            self.settings_win.raise_()
            self.settings_win.activateWindow()
            return
        self._theme_check()
        win = SettingsWindow(self)
        self.settings_win = win
        win.show()
        win.activateWindow()
        win.raise_()

    def _enable_hover(self, win):
        # hover работает даже у неактивного окна
        try:
            for w in [win] + win.findChildren(QWidget):
                w.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
                w.setMouseTracking(True)
        except RuntimeError:
            pass

    def _force_focus(self, win):
        try:
            win.raise_()
            win.activateWindow()
            win.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        except RuntimeError:
            pass

    def _hover_start(self):
        self._hover_chain = []
        if not self._hover_timer.isActive():
            self._hover_timer.start()

    def _hover_tick(self):
        # hover по глобальной позиции курсора, даже если окно не активно
        win = self.menu_win
        try:
            if win is None or not win.isVisible():
                self._hover_timer.stop()
                self._hover_chain = []
                return
            gp = QCursor.pos()
            chain = []
            lp = win.mapFromGlobal(gp)
            if win.rect().contains(lp):
                w = win.childAt(lp) or win
                while w is not None:
                    chain.append(w)
                    if w is win:
                        break
                    w = w.parentWidget()
            old = getattr(self, "_hover_chain", [])
            for w in old:
                if w not in chain:
                    try:
                        QApplication.sendEvent(w, QEvent(QEvent.Type.Leave))
                    except RuntimeError:
                        pass
            for w in reversed(chain):
                if w not in old:
                    try:
                        p = QPointF(w.mapFromGlobal(gp))
                        QApplication.sendEvent(w, QEnterEvent(p, p, QPointF(gp)))
                    except RuntimeError:
                        pass
            self._hover_chain = chain
            for sl in win.findChildren(SliderTrack):
                try:
                    if sl.press:
                        continue
                    h = False
                    if sl.isVisible():
                        sp = QPointF(sl.mapFromGlobal(gp))
                        h = sl.rect().contains(sp.toPoint()) and sl._over(sp)
                    if h != sl.hover:
                        sl.hover = h
                        sl._go()
                except RuntimeError:
                    pass
        except RuntimeError:
            self._hover_timer.stop()
            self._hover_chain = []

    def quit_app(self):
        try:
            self.hotkeys.stop()
        except Exception:
            pass
        try:
            self.tray.hide()
        except Exception:
            pass
        QApplication.quit()


def main():
    try:
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except Exception:
        pass
    qapp = QApplication(sys.argv)
    qapp.setQuitOnLastWindowClosed(False)
    qapp.setApplicationName("Audio Pulse")
    qapp.setFont(seg_font(10))
    ap = AudioApp(qapp)
    qapp._ap = ap
    code = qapp.exec()
    sys.exit(code)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        _dbg("FATAL:\n" + traceback.format_exc())
        raise
