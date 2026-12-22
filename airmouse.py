#!/usr/bin/env python3
"""
AirMouse: use your phone as a smooth wireless touchpad and keyboard for your Mac.

Run on the Mac:   python3 airmouse.py
A QR code opens on screen. Scan it with your phone (same Wi-Fi) and you're in.
No app on the phone, no packages to install: just Python 3 and macOS CoreGraphics via ctypes.

The app that runs this script (e.g. Terminal) needs Accessibility permission:
System Settings > Privacy & Security > Accessibility. AirMouse asks for it on first start.

Settings: AIRMOUSE_PORT (default 8080) and AIRMOUSE_WII_PORT (default 8443).
https://github.com/martinvarleite-cloud/airmouse  (MIT licence)
"""
import ctypes
import json
import os
import secrets
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("AIRMOUSE_PORT", "8080"))          # touchpad (plain http)
WII_PORT = int(os.environ.get("AIRMOUSE_WII_PORT", "8443"))  # Wii mode (https, for motion sensors)
APP_VERSION = "1.0.0"  # bump this to publish a new release on GitHub
REPO = "martinvarleite-cloud/airmouse"

if sys.platform != "darwin":
    sys.exit("AirMouse controls the macOS cursor, so it has to run on a Mac.")

FROZEN = getattr(sys, "frozen", False)           # running as the built AirMouse.app
APP_MODE = FROZEN or "--menubar" in sys.argv     # menu bar icon instead of a Terminal window
HERE = os.path.dirname(os.path.abspath(__file__))
# The app keeps its files in Application Support; the script keeps them next to itself.
DATA = os.path.expanduser("~/Library/Application Support/AirMouse") if FROZEN else HERE
os.makedirs(DATA, exist_ok=True)
CERT = os.path.join(DATA, "airmouse-cert.pem")
KEY = os.path.join(DATA, "airmouse-key.pem")
TOKEN_FILE = os.path.join(DATA, "airmouse-token.txt")
PID_FILE = os.path.join(DATA, "airmouse.pid")
QR_FILE = os.path.join(DATA, "airmouse-qr.html")

# ---------------------------------------------------------------- CoreGraphics
cg = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class CGRect(ctypes.Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]


cg.CGEventCreate.restype = ctypes.c_void_p
cg.CGEventCreate.argtypes = [ctypes.c_void_p]
cg.CGEventGetLocation.restype = CGPoint
cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint, ctypes.c_uint32]
cg.CGEventCreateScrollWheelEvent2.restype = ctypes.c_void_p
cg.CGEventCreateScrollWheelEvent2.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                              ctypes.c_int32, ctypes.c_int32, ctypes.c_int32]
cg.CGEventSetIntegerValueField.restype = None
cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
cg.CGEventPost.restype = None
cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
cg.CGEventKeyboardSetUnicodeString.restype = None
cg.CGEventKeyboardSetUnicodeString.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_uint16)]
cg.CGEventSetFlags.restype = None
cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
cg.CGGetActiveDisplayList.restype = ctypes.c_int32
cg.CGGetActiveDisplayList.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                      ctypes.POINTER(ctypes.c_uint32)]
cg.CGDisplayBounds.restype = CGRect
cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
cg.AXIsProcessTrusted.restype = ctypes.c_bool
cf.CFRelease.restype = None
cf.CFRelease.argtypes = [ctypes.c_void_p]

HID_TAP = 0
LEFT_DOWN, LEFT_UP, RIGHT_DOWN, RIGHT_UP = 1, 2, 3, 4
MOVED, LEFT_DRAGGED, RIGHT_DRAGGED = 5, 6, 7
CLICK_STATE_FIELD = 1


def _post(ev):
    if ev:
        cg.CGEventPost(HID_TAP, ev)
        cf.CFRelease(ev)


def _cursor():
    ev = cg.CGEventCreate(None)
    p = cg.CGEventGetLocation(ev)
    cf.CFRelease(ev)
    return p.x, p.y


class Mouse:
    def __init__(self):
        self.lock = threading.Lock()
        self.x, self.y = _cursor()
        self.left = False
        self.right = False
        self.last_down = {"L": (0.0, 0.0, 0.0, 0), "R": (0.0, 0.0, 0.0, 0)}  # t, x, y, count
        self._bounds = None
        self._bounds_t = 0.0

    def bounds(self):
        now = time.monotonic()
        if self._bounds is None or now - self._bounds_t > 2:
            ids = (ctypes.c_uint32 * 16)()
            n = ctypes.c_uint32(0)
            cg.CGGetActiveDisplayList(16, ids, ctypes.byref(n))
            xs0, ys0, xs1, ys1 = [], [], [], []
            for i in range(n.value):
                r = cg.CGDisplayBounds(ids[i])
                xs0.append(r.origin.x)
                ys0.append(r.origin.y)
                xs1.append(r.origin.x + r.size.width)
                ys1.append(r.origin.y + r.size.height)
            self._bounds = (min(xs0), min(ys0), max(xs1) - 1, max(ys1) - 1) if xs0 else (0, 0, 1439, 899)
            self._bounds_t = now
        return self._bounds

    def move(self, dx, dy):
        with self.lock:
            cx, cy = _cursor()
            # If the trackpad moved the cursor, pick up from where it is now.
            if abs(cx - self.x) > 2 or abs(cy - self.y) > 2:
                self.x, self.y = cx, cy
            x0, y0, x1, y1 = self.bounds()
            self.x = min(max(self.x + dx, x0), x1)
            self.y = min(max(self.y + dy, y0), y1)
            if self.left:
                kind, btn = LEFT_DRAGGED, 0
            elif self.right:
                kind, btn = RIGHT_DRAGGED, 1
            else:
                kind, btn = MOVED, 0
            _post(cg.CGEventCreateMouseEvent(None, kind, CGPoint(self.x, self.y), btn))

    def button(self, which, down):
        with self.lock:
            cx, cy = _cursor()
            self.x, self.y = cx, cy
            if which == "L":
                kind, btn = (LEFT_DOWN if down else LEFT_UP), 0
            else:
                kind, btn = (RIGHT_DOWN if down else RIGHT_UP), 1
            t, px, py, count = self.last_down[which]
            if down:
                now = time.monotonic()
                close = abs(cx - px) < 8 and abs(cy - py) < 8
                count = count + 1 if (now - t < 0.45 and close) else 1
                self.last_down[which] = (now, cx, cy, count)
            ev = cg.CGEventCreateMouseEvent(None, kind, CGPoint(cx, cy), btn)
            cg.CGEventSetIntegerValueField(ev, CLICK_STATE_FIELD, max(count, 1))
            _post(ev)
            if which == "L":
                self.left = down
            else:
                self.right = down

    def scroll(self, dy, dx=0):
        with self.lock:
            _post(cg.CGEventCreateScrollWheelEvent2(None, 0, 2, int(dy), int(dx), 0))


MOUSE = Mouse()

KEYCODES = {"enter": 36, "backspace": 51, "tab": 48, "esc": 53, "space": 49,
            "left": 123, "right": 124, "down": 125, "up": 126}


def type_text(text):
    """Type any text (accents and emoji too) into the focused app."""
    units = text.encode("utf-16-le")
    codes = [int.from_bytes(units[i:i + 2], "little") for i in range(0, len(units), 2)]
    for i in range(0, len(codes), 20):  # macOS takes up to 20 characters per event
        chunk = (ctypes.c_uint16 * len(codes[i:i + 20]))(*codes[i:i + 20])
        for down in (True, False):
            ev = cg.CGEventCreateKeyboardEvent(None, 0, down)
            cg.CGEventKeyboardSetUnicodeString(ev, len(chunk), chunk)
            _post(ev)


FLAG_CTRL, FLAG_FN, FLAG_NUMPAD = 0x40000, 0x800000, 0x200000
CTRL_KEY = 59


def swipe(direction):
    """Three-finger swipe: Control + arrow, the same shortcuts the trackpad gestures use.
    left/right switch desktops, up = Mission Control, down = App Expose."""
    arrow = {"left": KEYCODES["right"], "right": KEYCODES["left"],  # fingers left = go to the desktop on the right
             "up": KEYCODES["up"], "down": KEYCODES["down"]}.get(direction)
    if arrow is None:
        return
    flags = FLAG_CTRL | FLAG_FN | FLAG_NUMPAD
    for code, down, fl in ((CTRL_KEY, True, FLAG_CTRL), (arrow, True, flags),
                           (arrow, False, flags), (CTRL_KEY, False, 0)):
        ev = cg.CGEventCreateKeyboardEvent(None, code, down)
        cg.CGEventSetFlags(ev, fl)
        _post(ev)
        time.sleep(0.01)


FLAG_CMD = 0x100000
SHORTCUTS = {  # name: (keycode, flags)
    "zoomin": (24, FLAG_CMD),    # Cmd + =
    "zoomout": (27, FLAG_CMD),   # Cmd + -
    "back": (33, FLAG_CMD),      # Cmd + [
    "forward": (30, FLAG_CMD),   # Cmd + ]
}


def shortcut(name):
    if name not in SHORTCUTS:
        return
    code, flags = SHORTCUTS[name]
    for down in (True, False):
        ev = cg.CGEventCreateKeyboardEvent(None, code, down)
        cg.CGEventSetFlags(ev, flags)
        _post(ev)


# Media keys (volume, play/pause, brightness) are "system defined" events that only
# AppKit's NSEvent can create, so call it through the Objective-C runtime.
MEDIA_KEYS = {"volup": 0, "voldown": 1, "brightup": 2, "brightdown": 3,
              "mute": 7, "play": 16, "next": 17, "prev": 18}
_objc = None


def _objc_setup():
    global _objc
    if _objc is None:
        lib = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        lib.objc_getClass.restype = ctypes.c_void_p
        lib.objc_getClass.argtypes = [ctypes.c_char_p]
        lib.sel_registerName.restype = ctypes.c_void_p
        lib.sel_registerName.argtypes = [ctypes.c_char_p]
        lib.objc_autoreleasePoolPush.restype = ctypes.c_void_p
        lib.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
        addr = ctypes.cast(lib.objc_msgSend, ctypes.c_void_p).value
        make_event = ctypes.CFUNCTYPE(
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, CGPoint, ctypes.c_ulong,
            ctypes.c_double, ctypes.c_long, ctypes.c_void_p, ctypes.c_short, ctypes.c_long, ctypes.c_long)(addr)
        get_cg = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(addr)
        _objc = (lib, lib.objc_getClass(b"NSEvent"),
                 lib.sel_registerName(b"otherEventWithType:location:modifierFlags:timestamp:"
                                      b"windowNumber:context:subtype:data1:data2:"),
                 lib.sel_registerName(b"CGEvent"), make_event, get_cg)
    return _objc


def media_key(name):
    key = MEDIA_KEYS.get(name)
    if key is None:
        return
    try:
        lib, nsevent, sel_make, sel_cg, make_event, get_cg = _objc_setup()
    except Exception:  # media keys are a bonus; never break the touchpad over them
        return
    pool = lib.objc_autoreleasePoolPush()
    try:
        for state in (0xA, 0xB):  # key down, key up
            ev = make_event(nsevent, sel_make, 14, CGPoint(0, 0), state << 8, 0.0, 0, None, 8,
                            (key << 16) | (state << 8), -1)
            if ev:
                cg.CGEventPost(HID_TAP, get_cg(ev, sel_cg))
    finally:
        lib.objc_autoreleasePoolPop(pool)


# ---- is the Mac's cursor in a text field? (so the phone can bring up its keyboard)
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}
_ax = None
_focus_cache = [0.0, False]


def _ax_setup():
    global _ax
    if _ax is None:
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFStringGetTypeID.restype = ctypes.c_ulong
        cg.AXUIElementCreateSystemWide.restype = ctypes.c_void_p
        cg.AXUIElementCopyAttributeValue.restype = ctypes.c_int32
        cg.AXUIElementCopyAttributeValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        cfstr = lambda t: cf.CFStringCreateWithCString(None, t, 0x08000100)  # UTF-8
        _ax = (cg.AXUIElementCreateSystemWide(), cfstr(b"AXFocusedUIElement"), cfstr(b"AXRole"), cfstr(b"AXSubrole"))
    return _ax


def _ax_string(elem, attr):
    out = ctypes.c_void_p()
    if cg.AXUIElementCopyAttributeValue(elem, attr, ctypes.byref(out)) or not out.value:
        return ""
    try:
        if cf.CFGetTypeID(out.value) != cf.CFStringGetTypeID():
            return ""
        buf = ctypes.create_string_buffer(256)
        return buf.value.decode() if cf.CFStringGetCString(out.value, buf, 256, 0x08000100) else ""
    finally:
        cf.CFRelease(out.value)


def typing_focus():
    """True when the focused thing on the Mac is a text field. Cached briefly; phones poll it."""
    now = time.monotonic()
    if now - _focus_cache[0] < 0.25:
        return _focus_cache[1]
    result = False
    try:
        system, focused_attr, role_attr, subrole_attr = _ax_setup()
        focused = ctypes.c_void_p()
        if not cg.AXUIElementCopyAttributeValue(system, focused_attr, ctypes.byref(focused)) and focused.value:
            try:
                result = (_ax_string(focused.value, role_attr) in TEXT_ROLES
                          or _ax_string(focused.value, subrole_attr) == "AXSearchField")
            finally:
                cf.CFRelease(focused.value)
    except Exception:
        result = False
    _focus_cache[:] = [now, result]
    return result


def press_key(name):
    code = KEYCODES.get(name)
    if code is None:
        return
    for down in (True, False):
        _post(cg.CGEventCreateKeyboardEvent(None, code, down))

# ---------------------------------------------------------------- setup helpers


def load_token():
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE) as f:
            tok = f.read().strip()
            if tok:
                return tok
    tok = secrets.token_urlsafe(9)
    with open(TOKEN_FILE, "w") as f:
        f.write(tok)
    os.chmod(TOKEN_FILE, 0o600)
    return tok


def ensure_cert():
    if os.path.exists(CERT) and os.path.exists(KEY):
        return
    print("Creating a self-signed certificate (phones only allow motion sensors over https)...")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", KEY, "-out", CERT, "-days", "825", "-subj", "/CN=AirMouse"],
        check=True, capture_output=True,
    )
    os.chmod(KEY, 0o600)


def wifi_ip():
    """IP of the Wi-Fi adapter specifically, so a VPN address is never picked."""
    try:
        ports = subprocess.run(["networksetup", "-listallhardwareports"],
                               capture_output=True, text=True).stdout.splitlines()
        for i, line in enumerate(ports):
            if line.strip() in ("Hardware Port: Wi-Fi", "Hardware Port: AirPort") and i + 1 < len(ports):
                dev = ports[i + 1].split(":", 1)[1].strip()
                ip = subprocess.run(["ipconfig", "getifaddr", dev],
                                    capture_output=True, text=True).stdout.strip()
                if ip:
                    return ip
    except OSError:
        pass
    return None


def lan_ip():
    ip = wifi_ip()
    if ip:
        return ip
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith("127."):
            return ip
    except OSError:
        pass
    for iface in ("en0", "en1"):
        try:
            out = subprocess.run(["ipconfig", "getifaddr", iface], capture_output=True, text=True).stdout.strip()
            if out:
                return out
        except OSError:
            pass
    return "127.0.0.1"


def mac_host():
    """The Mac's Bonjour name (e.g. Martins-MacBook-Pro.local). It stays the same when the IP changes."""
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True).stdout.strip()
        return f"{name}.local".lower() if name else ""  # browsers show host names in lowercase
    except OSError:
        return ""


MAC_HOST = mac_host()
TOKEN = load_token()
SELF = os.path.abspath(__file__)
VERSION = str(int(os.path.getmtime(sys.executable if FROZEN else SELF)))  # the phone page reloads when this changes


def watch_for_updates(servers):
    """When airmouse.py is replaced with a working new version, restart into it."""
    seen = os.path.getmtime(SELF)
    while True:
        time.sleep(1)
        try:
            m = os.path.getmtime(SELF)
            if m == seen:
                continue
            seen = m
            time.sleep(0.5)  # let the write finish
            with open(SELF) as f:
                compile(f.read(), SELF, "exec")  # don't restart into a broken file
        except (OSError, SyntaxError) as e:
            print("Update not loaded:", e)
            continue
        print("New version found, restarting...")
        for s in servers:
            s.server_close()
        os.environ["AIRMOUSE_RELOADED"] = "1"
        os.execv(sys.executable, [sys.executable, SELF])

# ---------------------------------------------------------------- HTTP server


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authed(self):
        q = parse_qs(urlparse(self.path).query)
        return secrets.compare_digest(q.get("k", [""])[0], TOKEN)

    def do_GET(self):
        path = urlparse(self.path).path
        secure = isinstance(self.connection, ssl.SSLSocket)
        if not self._authed():
            self._send(403, b"AirMouse: scan the QR code shown on the Mac.")
        elif path == "/":
            page = TOUCH_PAGE.replace("__VER__", VERSION).replace("__HOST__", MAC_HOST).replace("__PORT__", str(PORT))
            self._send(200, page.encode(), "text/html; charset=utf-8")
        elif path == "/v":
            self._send(200, VERSION.encode())
        elif path == "/f":  # 1 when the Mac's cursor is in a text field
            self._send(200, b"1" if typing_focus() else b"0")
        elif path == "/hello":  # lets the phone check it can reach the Mac by name
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
        elif path == "/wii" and secure:
            self._send(200, PAGE.replace("__PORT__", str(PORT)).encode(), "text/html; charset=utf-8")
        elif path == "/wii":
            # motion sensors only work over https, so hop to the https server
            host = (self.headers.get("Host") or "").split(":")[0]
            self.send_response(302)
            self.send_header("Location", f"https://{host}:{WII_PORT}/wii?k={TOKEN}")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(403, b"AirMouse: open the full link printed in the Mac's Terminal.")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if urlparse(self.path).path != "/e" or not self._authed():
            self._send(403)
            return
        try:
            msg = json.loads(raw or b"{}")
            m = msg.get("m")
            if m and (m[0] or m[1]):
                MOUSE.move(float(m[0]), float(m[1]))
            for ev in msg.get("ev", []):
                kind = ev[0]
                if kind in ("L", "R"):
                    MOUSE.button(kind, bool(ev[1]))
                elif kind == "S":
                    MOUSE.scroll(ev[1], ev[2] if len(ev) > 2 else 0)
                elif kind == "T":
                    type_text(str(ev[1]))
                elif kind == "Z":  # sleep the Mac, or just turn its screen off
                    what = "displaysleepnow" if len(ev) > 1 and ev[1] == "screen" else "sleepnow"
                    threading.Timer(0.5, lambda: subprocess.run(["pmset", what])).start()
                elif kind == "G":
                    swipe(str(ev[1]))
                elif kind == "C":
                    shortcut(str(ev[1]))
                elif kind == "M":
                    media_key(str(ev[1]))
                elif kind == "K":
                    for _ in range(min(int(ev[2]) if len(ev) > 2 else 1, 50)):
                        press_key(str(ev[1]))
        except Exception as e:  # keep the server alive on bad input
            print("bad message:", e)
        self._send(204)


TOUCH_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>AirMouse</title>
<style>
  * { box-sizing:border-box; -webkit-user-select:none; user-select:none; -webkit-touch-callout:none; -webkit-tap-highlight-color:transparent; }
  html,body { margin:0; height:100%; background:#101114; color:#f2f2f2; font:15px -apple-system,system-ui,sans-serif;
              touch-action:none; overflow:hidden; overscroll-behavior:none; }
  #pad { flex:1; min-height:0; }
  #app { height:100%; display:flex; flex-direction:column; gap:10px;
         padding:max(12px,env(safe-area-inset-top)) 12px max(12px,env(safe-area-inset-bottom)); }
  header { display:flex; justify-content:space-between; align-items:center; }
  #status { font-size:13px; color:#8b8f98; display:flex; align-items:center; gap:6px; }
  #dot { width:9px; height:9px; border-radius:50%; background:#666; }
  #dot.ok { background:#3ccf6e; } #dot.bad { background:#ff4d4d; }
  #gear { background:none; border:none; color:#8b8f98; font-size:24px; padding:4px 8px; }
  #pad { border-radius:24px; background:#1b1d22; border:1px solid #2a2c33; display:flex; align-items:center;
         justify-content:center; text-align:center; color:#5d616b; font-size:14px; line-height:1.8; padding:20px; }
  #btns { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  #btns button { height:76px; border-radius:20px; border:none; background:#2a2d35; color:#ddd; font-size:16px; font-weight:600; }
  #btns button.down { background:#3a7bff; color:#fff; }
  .hbtn { background:none; border:none; color:#8b8f98; font-size:24px; padding:4px 8px; }
  .hbtn.on { color:#3a7bff; }
  #kb { display:none; flex-direction:column; gap:8px; }
  #kb.open { display:flex; }
  #kbin.ask { border-color:#3a7bff; box-shadow:0 0 0 3px rgba(58,123,255,.35); }
  #kbin { width:100%; height:48px; border-radius:14px; border:1px solid #33363e; background:#1b1d22; color:#fff;
          font-size:17px; padding:0 14px; -webkit-user-select:text; user-select:text; touch-action:manipulation; }
  #keys { display:grid; grid-template-columns:repeat(8,1fr); gap:6px; }
  #keys button { height:40px; border-radius:10px; border:none; background:#2a2d35; color:#ddd; font-size:15px; padding:0; }
  #keys button:active { background:#3a7bff; }
  #media { display:none; grid-template-columns:repeat(4,1fr); gap:6px; }
  #media.open { display:grid; }
  #media button { height:44px; border-radius:12px; border:none; background:#2a2d35; color:#ddd; font-size:15px; padding:0; }
  #media button:active { background:#3a7bff; }
  #settings { position:fixed; inset:auto 12px 12px 12px; background:#1f2228; border:1px solid #33363e; border-radius:20px;
              padding:18px; display:none; gap:14px; flex-direction:column; z-index:5; }
  #settings.open { display:flex; }
  .row { display:flex; align-items:center; gap:10px; }
  input[type=range] { flex:1; }
  .link { display:block; text-align:center; padding:12px; border-radius:14px; background:#2a2d35; color:#ddd; text-decoration:none; }
  small { color:#8b8f98; }
</style></head>
<body>
<div id="app">
  <header>
    <div id="status"><span id="dot"></span><span id="stxt">ready</span></div>
    <div><button id="mediabtn" class="hbtn" aria-label="Media keys">&#9835;&#xFE0E;</button><button id="kbbtn" class="hbtn" aria-label="Keyboard">&#9000;</button><button id="gear" class="hbtn" aria-label="Settings">&#9881;</button></div>
  </header>
  <div id="kb">
    <input id="kbin" placeholder="Type here, it goes straight to the Mac" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" enterkeyhint="send">
    <div id="keys">
      <button data-k="esc">esc</button><button data-k="tab">tab</button><button data-k="left">&larr;</button><button data-k="up">&uarr;</button>
      <button data-k="down">&darr;</button><button data-k="right">&rarr;</button><button data-k="backspace">&#9003;</button><button data-k="enter">&#9166;</button>
    </div>
  </div>
  <div id="media">
    <button data-m="prev" aria-label="Previous">&#9198;&#xFE0E;</button><button data-m="play" aria-label="Play or pause">&#9199;&#xFE0E;</button><button data-m="next" aria-label="Next">&#9197;&#xFE0E;</button><button data-m="mute" aria-label="Mute">Mute</button>
    <button data-m="voldown" aria-label="Volume down">Vol &minus;</button><button data-m="volup" aria-label="Volume up">Vol +</button><button data-m="brightdown" aria-label="Brightness down">Bri &minus;</button><button data-m="brightup" aria-label="Brightness up">Bri +</button>
  </div>
  <div id="pad">Slide to move<br>Tap to click<br>Two-finger tap for right-click<br>Two-finger slide to scroll<br>Pinch to zoom<br>Quick two-finger swipe sideways for back/forward<br>Three-finger swipe: left/right switches desktops, up for Mission Control</div>
  <div id="btns"><button id="L">Left</button><button id="R">Right</button></div>
</div>
<div id="settings">
  <div class="row">Speed <input id="speed" type="range" min="0.6" max="4" step="0.1"><span id="speedv"></span></div>
  <div class="row">Scroll <input id="scroll" type="range" min="0.1" max="2" step="0.05"><span id="scrollv"></span></div>
  <label class="row"><input type="checkbox" id="autokb"> Show keyboard when a text field is selected on the Mac</label>
  <small>Hold Left and slide on the pad to drag.</small>
  <button class="link" id="screenoff" style="border:none;font:inherit">Turn off Mac screen</button>
  <button class="link" id="sleep" style="border:none;font:inherit;background:#5a2a2a">Put Mac to sleep</button>
  <a class="link" id="wii">Wii pointer mode (experimental)</a>
  <button class="link" id="close" style="border:none;font:inherit">Done</button>
</div>
<script>
const K = new URLSearchParams(location.search).get("k") || "";
const $ = id => document.getElementById(id);
const store = { get(k, d){ try { const v = localStorage.getItem("am_"+k); return v === null ? d : JSON.parse(v); } catch(e){ return d; } },
                set(k, v){ try { localStorage.setItem("am_"+k, JSON.stringify(v)); } catch(e){} } };

let speed = store.get("speed", 1.6);
$("speed").value = speed; $("speedv").textContent = speed.toFixed(1);
$("speed").oninput = e => { speed = +e.target.value; $("speedv").textContent = speed.toFixed(1); store.set("speed", speed); };
let scroll = store.get("scroll2", 0.45);
$("scroll").value = scroll; $("scrollv").textContent = scroll.toFixed(2);
$("scroll").oninput = e => { scroll = +e.target.value; $("scrollv").textContent = scroll.toFixed(2); store.set("scroll2", scroll); };
$("gear").onclick = () => $("settings").classList.add("open");
$("close").onclick = () => $("settings").classList.remove("open");
$("wii").href = "/wii?k=" + encodeURIComponent(K);
$("screenoff").onclick = () => { events.push(["Z", "screen"]); $("settings").classList.remove("open"); };
$("sleep").onclick = () => {
  if (!confirm("Put the Mac to sleep? You'll need to wake it from the Mac itself.")) return;
  events.push(["Z", "sleep"]); $("settings").classList.remove("open");
};

let ax = 0, ay = 0, events = [];
const click = b => { events.push([b, 1], [b, 0]); if (navigator.vibrate) navigator.vibrate(8); };

// ---- touchpad gestures
const pad = $("pad");
let active = false, startT = 0, moved = 0, maxN = 0, prev = null, prevN = 0, sx = 0, sy = 0;
let gx = 0, gy = 0, swiped = false;  // three-finger swipe
let pinchBase = 0, pinching = false, tx = 0, ty = 0;  // two-finger pinch and swipe
const spread = ts => ts.length >= 2 ? Math.hypot(ts[0].clientX - ts[1].clientX, ts[0].clientY - ts[1].clientY) : 0;
const avg = ts => { let x = 0, y = 0; for (const t of ts) { x += t.clientX; y += t.clientY; } return { x: x/ts.length, y: y/ts.length }; };

pad.addEventListener("touchstart", e => {
  e.preventDefault();
  const ts = e.targetTouches;
  if (!active) { active = true; startT = performance.now(); moved = 0; maxN = 0; gx = 0; gy = 0; swiped = false;
                 pinching = false; tx = 0; ty = 0; pad.textContent = ""; }
  maxN = Math.max(maxN, ts.length);
  if (ts.length === 2) pinchBase = spread(ts);
  prev = avg(ts); prevN = ts.length;
}, { passive: false });

pad.addEventListener("touchmove", e => {
  e.preventDefault();
  const ts = e.targetTouches, a = avg(ts);
  if (ts.length !== prevN) { prev = a; prevN = ts.length; return; }
  const dx = a.x - prev.x, dy = a.y - prev.y;
  prev = a; moved += Math.hypot(dx, dy);
  if (maxN >= 3) {
    // three fingers: one swipe per gesture, like the Mac trackpad
    gx += dx; gy += dy;
    if (!swiped && Math.hypot(gx, gy) > 50) {
      swiped = true;
      const dir = Math.abs(gx) > Math.abs(gy) ? (gx < 0 ? "left" : "right") : (gy < 0 ? "up" : "down");
      events.push(["G", dir]);
      if (navigator.vibrate) navigator.vibrate(12);
    }
  } else if (maxN === 1) {
    const f = speed * (1 + Math.min(Math.hypot(dx, dy) / 10, 2.5));  // faster swipes go further
    ax += dx * f; ay += dy * f;
  } else if (ts.length === 2) {
    tx += dx; ty += dy;
    // pinch: fingers moving apart or together zooms (Cmd + / Cmd -) instead of scrolling
    const d = spread(ts);
    if (!pinching && pinchBase && Math.abs(d - pinchBase) > 40 && Math.abs(d - pinchBase) > Math.hypot(tx, ty)) {
      pinching = true; pinchBase = d;
    }
    if (pinching) {
      if (d > pinchBase * 1.3) { events.push(["C", "zoomin"]); pinchBase = d; }
      else if (d < pinchBase / 1.3) { events.push(["C", "zoomout"]); pinchBase = d; }
      return;
    }
    sx += dx * scroll; sy += dy * scroll;
    const ix = Math.trunc(sx), iy = Math.trunc(sy);
    if (ix || iy) { events.push(["S", iy, ix]); sx -= ix; sy -= iy; }
  }
}, { passive: false });

function endTouch(e, cancelled) {
  e.preventDefault();
  const ts = e.targetTouches;
  if (ts.length) { prev = avg(ts); prevN = ts.length; return; }
  active = false; sx = 0; sy = 0;
  // quick sideways two-finger flick = back / forward, like the Mac trackpad
  if (!cancelled && maxN === 2 && !pinching && performance.now() - startT < 350 &&
      Math.abs(tx) > 90 && Math.abs(tx) > 2.5 * Math.abs(ty)) {
    events.push(["C", tx > 0 ? "back" : "forward"]);
    if (navigator.vibrate) navigator.vibrate(10);
  }
  if (!cancelled && performance.now() - startT < 250 && moved < 12 && maxN <= 2) click(maxN === 2 ? "R" : "L");
}
pad.addEventListener("touchend", e => endTouch(e, false), { passive: false });
pad.addEventListener("touchcancel", e => endTouch(e, true), { passive: false });

// ---- hold-able buttons
for (const id of ["L", "R"]) {
  const el = $(id); let held = false;
  el.addEventListener("pointerdown", e => { e.preventDefault(); el.setPointerCapture(e.pointerId);
    if (held) return; held = true; el.classList.add("down"); events.push([id, 1]); if (navigator.vibrate) navigator.vibrate(8); });
  const up = e => { if (!held) return; held = false; el.classList.remove("down"); events.push([id, 0]); };
  el.addEventListener("pointerup", up); el.addEventListener("pointercancel", up);
  el.addEventListener("contextmenu", e => e.preventDefault());
}

// ---- media keys
$("mediabtn").onclick = () => { const open = $("media").classList.toggle("open"); $("mediabtn").classList.toggle("on", open); };
for (const b of document.querySelectorAll("#media button")) {
  b.addEventListener("pointerdown", e => { e.preventDefault(); events.push(["M", b.dataset.m]); if (navigator.vibrate) navigator.vibrate(6); });
}

// ---- follow the Mac by name: if the phone can reach it as name.local, switch to that address,
// so bookmarks and Home Screen icons keep working when the Mac's IP changes.
const MAC_HOST = "__HOST__";
// Only tried once per visit, and host names are compared without case, so it can never loop.
if (MAC_HOST && location.hostname.toLowerCase() !== MAC_HOST.toLowerCase() && !sessionStorage.getItem("am_named")) {
  sessionStorage.setItem("am_named", "1");
  const named = "http://" + MAC_HOST + ":__PORT__";
  fetch(named + "/hello?k=" + encodeURIComponent(K), { cache: "no-store" }).then(r => r.ok ? r.text() : "").then(t => {
    if (t === "ok") location.replace(named + "/?k=" + encodeURIComponent(K));
  }).catch(() => {});
}

// ---- keyboard: every keystroke is sent right away
const kb = $("kb"), kbin = $("kbin");
const BASE = "\u200B\u200B\u200B\u200B";  // invisible filler so backspace always has something to delete
const resetInput = () => { kbin.value = BASE; try { kbin.setSelectionRange(BASE.length, BASE.length); } catch (e) {} };
resetInput();
$("kbbtn").onclick = () => {
  const open = kb.classList.toggle("open");
  $("kbbtn").classList.toggle("on", open);
  if (open) { resetInput(); kbin.focus(); } else kbin.blur();
};
// ---- bring up the keyboard when a text field is selected on the Mac
let autoKb = store.get("autokb", true), autoOpened = false, lastFocus = "0";
$("autokb").checked = autoKb;
$("autokb").onchange = e => { autoKb = e.target.checked; store.set("autokb", autoKb); };
const PROMPT = "Type here, it goes straight to the Mac";
setInterval(async () => {
  if (!autoKb || document.visibilityState !== "visible") return;
  try {
    const r = await fetch("/f?k=" + encodeURIComponent(K), { cache: "no-store" });
    const f = r.ok ? await r.text() : "0";
    if (f === lastFocus) return;
    lastFocus = f;
    if (f === "1" && !kb.classList.contains("open")) {
      kb.classList.add("open"); $("kbbtn").classList.add("on"); autoOpened = true;
      resetInput(); kbin.focus();  // phones only show their keyboard after a tap, so invite one
      kbin.placeholder = "Tap here to type on the Mac"; kbin.classList.add("ask");
      if (navigator.vibrate) navigator.vibrate(10);
    } else if (f === "0" && autoOpened) {
      kb.classList.remove("open"); $("kbbtn").classList.remove("on"); kbin.blur(); autoOpened = false;
    }
  } catch (e) {}
}, 400);
const unask = () => { kbin.classList.remove("ask"); kbin.placeholder = PROMPT; };
kbin.addEventListener("pointerdown", unask); kbin.addEventListener("input", unask);
$("kbbtn").addEventListener("click", () => { autoOpened = false; });

kbin.addEventListener("input", () => {
  const v = kbin.value;
  if (v.startsWith(BASE)) { const added = v.slice(BASE.length); if (added) events.push(["T", added]); }
  else {
    const kept = v.replace(/[^\u200B]/g, "").length;      // fillers left after deleting
    const extra = v.replace(/\u200B/g, "");
    const gone = BASE.length - kept;
    if (gone > 0) events.push(["K", "backspace", gone]);
    if (extra) events.push(["T", extra]);
  }
  resetInput();
});
kbin.addEventListener("keydown", e => {
  const map = { Enter: "enter", Tab: "tab", Escape: "esc", ArrowLeft: "left", ArrowRight: "right", ArrowUp: "up", ArrowDown: "down" };
  if (map[e.key]) { e.preventDefault(); events.push(["K", map[e.key]]); }
});
kbin.addEventListener("touchstart", e => e.stopPropagation(), { passive: true });
for (const b of document.querySelectorAll("#keys button")) {
  b.addEventListener("pointerdown", e => { e.preventDefault(); events.push(["K", b.dataset.k]); if (navigator.vibrate) navigator.vibrate(6); });
}

// ---- reload this page by itself when the Mac gets a new version
const VER = "__VER__";
setInterval(async () => {
  try { const r = await fetch("/v?k=" + encodeURIComponent(K)); if (r.ok && (await r.text()) !== VER) location.reload(); } catch (e) {}
}, 2000);

// ---- send to the Mac, one request at a time
let ok = null;
function setStatus(good, txt) { if (ok === good) return; ok = good; $("dot").className = good ? "ok" : "bad"; $("stxt").textContent = txt; }
(async function pump() {
  for (;;) {
    if (Math.abs(ax) >= 0.5 || Math.abs(ay) >= 0.5 || events.length) {
      const body = JSON.stringify({ m: [ax, ay], ev: events });
      ax = 0; ay = 0; events = [];
      try {
        const r = await fetch("/e?k=" + encodeURIComponent(K), { method: "POST", body, headers: { "Content-Type": "application/json" } });
        setStatus(r.ok, r.ok ? "connected" : "rejected (scan the QR again)");
      } catch (e) { setStatus(false, "can't reach the Mac"); await new Promise(r => setTimeout(r, 500)); }
    } else await new Promise(r => setTimeout(r, 8));
  }
})();
let wake = null;
const keepAwake = async () => { try { if (navigator.wakeLock) wake = await navigator.wakeLock.request("screen"); } catch (e) {} };
keepAwake(); document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") keepAwake(); });
</script>
</body></html>
"""


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>AirMouse</title>
<style>
  :root { --bg:#101114; --fg:#f2f2f2; --mut:#8b8f98; --a:#e8e8ea; --b:#3a7bff; --line:#2a2c33; }
  * { box-sizing:border-box; -webkit-user-select:none; user-select:none; -webkit-touch-callout:none; -webkit-tap-highlight-color:transparent; }
  html,body { margin:0; height:100%; background:var(--bg); color:var(--fg); font:15px -apple-system,system-ui,sans-serif; touch-action:none; overflow:hidden; }
  #app { height:100%; display:grid; grid-template-rows:auto 1fr auto; gap:12px; padding:max(14px,env(safe-area-inset-top)) 14px max(14px,env(safe-area-inset-bottom)); }
  header { display:flex; align-items:center; justify-content:space-between; gap:8px; }
  #status { font-size:13px; color:var(--mut); display:flex; align-items:center; gap:6px; }
  #dot { width:9px; height:9px; border-radius:50%; background:#666; }
  #dot.ok { background:#3ccf6e; } #dot.bad { background:#ff4d4d; }
  .pill { border:1px solid var(--line); background:#1a1c21; color:var(--fg); border-radius:999px; padding:8px 14px; font-size:14px; }
  .pill.on { background:#ffb020; color:#111; border-color:#ffb020; }
  main { display:grid; grid-template-columns:1fr 64px; gap:12px; min-height:0; }
  #pad { display:grid; grid-template-rows:1fr auto; gap:12px; min-height:0; }
  #A { border-radius:28px; background:var(--a); color:#111; font-size:64px; font-weight:700; display:flex; align-items:center; justify-content:center; border:none; }
  #B { height:96px; border-radius:22px; background:var(--b); color:#fff; font-size:34px; font-weight:700; border:none; }
  .down { filter:brightness(.75); transform:scale(.985); }
  #scroll { border-radius:20px; background:repeating-linear-gradient(180deg,#1a1c21 0 18px,#22252c 18px 20px); border:1px solid var(--line); display:flex; align-items:center; justify-content:center; color:var(--mut); writing-mode:vertical-rl; font-size:13px; letter-spacing:2px; }
  footer { display:grid; gap:8px; font-size:13px; color:var(--mut); }
  .row { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
  input[type=range] { flex:1; }
  label { display:flex; align-items:center; gap:5px; }
  #start { position:fixed; inset:0; background:var(--bg); display:flex; flex-direction:column; align-items:center; justify-content:center; gap:18px; padding:28px; text-align:center; z-index:9; }
  #start button { font-size:20px; padding:16px 34px; border-radius:16px; border:none; background:var(--b); color:#fff; font-weight:600; }
  #start p { color:var(--mut); max-width:320px; line-height:1.45; margin:0; }
</style></head>
<body>
<div id="start">
  <h1 style="margin:0">AirMouse</h1>
  <p>Hold the phone like a Wii remote, screen up, top pointing at your Mac. Turn your wrist to move the cursor.</p>
  <button id="go">Start</button>
  <p id="err" style="color:#ff6b6b"></p>
</div>
<div id="app">
  <header>
    <div id="status"><span id="dot"></span><span id="stxt">connecting</span></div>
    <div><a id="tp" class="pill" style="text-decoration:none">Touchpad</a> <button id="pause" class="pill">Pause pointer</button></div>
  </header>
  <main>
    <div id="pad">
      <button id="A">A</button>
      <button id="B">B</button>
    </div>
    <div id="scroll">SCROLL</div>
  </main>
  <footer>
    <div class="row">Speed <input id="sens" type="range" min="6" max="70" step="1"><span id="sensv"></span></div>
    <div class="row">
      <label><input type="checkbox" id="invx"> Invert X</label>
      <label><input type="checkbox" id="invy"> Invert Y</label>
      <button id="recal" class="pill">Recalibrate</button>
    </div>
    <div>A = click (hold to drag, tap twice to double-click) &middot; B = right-click</div>
  </footer>
</div>
<script>
const K = new URLSearchParams(location.search).get("k") || "";
const $ = id => document.getElementById(id);
const store = { get(k, d){ try { const v = localStorage.getItem("am_"+k); return v === null ? d : JSON.parse(v); } catch(e){ return d; } },
                set(k, v){ try { localStorage.setItem("am_"+k, JSON.stringify(v)); } catch(e){} } };

let sens = store.get("sens", 24), invx = store.get("invx", false), invy = store.get("invy", false);
$("sens").value = sens; $("sensv").textContent = sens; $("invx").checked = invx; $("invy").checked = invy;
$("sens").oninput = e => { sens = +e.target.value; $("sensv").textContent = sens; store.set("sens", sens); };
$("invx").onchange = e => { invx = e.target.checked; store.set("invx", invx); };
$("invy").onchange = e => { invy = e.target.checked; store.set("invy", invy); };

$("tp").href = "http://" + location.hostname + ":__PORT__/?k=" + encodeURIComponent(K);
let paused = false;
$("pause").onclick = () => { paused = !paused; $("pause").classList.toggle("on", paused); $("pause").textContent = paused ? "Pointer paused" : "Pause pointer"; };

// ---- motion: yaw is rotation around the real-world vertical, so it works flat or tilted
let ax = 0, ay = 0;            // accumulated pixels to send
let g = [0, 0, 1];             // low-passed gravity in device frame
let gSign = 1;                 // fixes platform differences in gravity sign
let calibrating = 0;
let lastT = 0, quietUntil = 0;
const DEAD = 1.2;              // deg/s ignored (hand tremor / drift)

function onMotion(e) {
  const a = e.accelerationIncludingGravity, r = e.rotationRate;
  if (!r) return;
  if (a && a.x !== null) {
    g[0] = g[0]*0.9 + a.x*0.1; g[1] = g[1]*0.9 + a.y*0.1; g[2] = g[2]*0.9 + a.z*0.1;
    if (calibrating > 0) { calibrating--; if (calibrating === 0) gSign = (g[1] + g[2]) >= 0 ? 1 : -1; }
  }
  const now = performance.now();
  const dt = lastT ? Math.min((now - lastT) / 1000, 0.05) : 0;
  lastT = now;
  if (!dt || paused || now < quietUntil) return;
  const n = Math.hypot(g[0], g[1], g[2]) || 1;
  const up = [gSign*g[0]/n, gSign*g[1]/n, gSign*g[2]/n];
  // rotationRate: beta = x axis, gamma = y axis, alpha = z axis (deg/s)
  let yaw = (r.beta||0)*up[0] + (r.gamma||0)*up[1] + (r.alpha||0)*up[2];
  let pitch = r.beta || 0;
  if (Math.abs(yaw) < DEAD) yaw = 0; else yaw -= Math.sign(yaw)*DEAD;
  if (Math.abs(pitch) < DEAD) pitch = 0; else pitch -= Math.sign(pitch)*DEAD;
  // gentle acceleration: slow moves are precise, fast flicks go far
  const boost = v => v * (1 + Math.min(Math.abs(v) / 180, 1.2));
  ax += -boost(yaw) * dt * sens * (invx ? -1 : 1);
  ay += -boost(pitch) * dt * sens * (invy ? -1 : 1);
}

// ---- network: one request in flight at a time, movement accumulates meanwhile
let events = [];
let ok = null;
function setStatus(good, txt) {
  if (ok === good) return; ok = good;
  $("dot").className = good ? "ok" : "bad"; $("stxt").textContent = txt;
}
async function pump() {
  for (;;) {
    if (Math.abs(ax) >= 0.5 || Math.abs(ay) >= 0.5 || events.length) {
      const body = JSON.stringify({ m: [ax, ay], ev: events });
      ax = 0; ay = 0; events = [];
      try {
        const res = await fetch("/e?k=" + encodeURIComponent(K), { method: "POST", body, headers: { "Content-Type": "application/json" } });
        setStatus(res.ok, res.ok ? "connected" : "rejected (old link?)");
      } catch (e) { setStatus(false, "disconnected"); await new Promise(r => setTimeout(r, 500)); }
    } else {
      await new Promise(r => setTimeout(r, 8));
    }
  }
}

// ---- buttons
function bindButton(el, code) {
  let held = false;
  const down = e => { e.preventDefault(); if (held) return; held = true; el.classList.add("down");
    quietUntil = performance.now() + 90; ax = 0; ay = 0;   // ignore the jolt of pressing
    events.push([code, 1]); if (navigator.vibrate) navigator.vibrate(8); };
  const up = e => { e.preventDefault(); if (!held) return; held = false; el.classList.remove("down");
    quietUntil = performance.now() + 60; events.push([code, 0]); };
  el.addEventListener("pointerdown", down);
  el.addEventListener("pointerup", up);
  el.addEventListener("pointercancel", up);
  el.addEventListener("pointerleave", up);
  el.addEventListener("contextmenu", e => e.preventDefault());
}
bindButton($("A"), "L");
bindButton($("B"), "R");

// ---- scroll strip
let sy = null;
const sc = $("scroll");
sc.addEventListener("pointerdown", e => { e.preventDefault(); sy = e.clientY; sc.setPointerCapture(e.pointerId); });
sc.addEventListener("pointermove", e => { if (sy === null) return; const d = e.clientY - sy; sy = e.clientY; if (d) events.push(["S", Math.round(d * 2.2), 0]); });
sc.addEventListener("pointerup", () => sy = null);
sc.addEventListener("pointercancel", () => sy = null);

$("recal").onclick = () => { calibrating = 25; };

// ---- start (iOS needs a tap before it shares motion data)
let wake = null;
async function keepAwake() { try { if (navigator.wakeLock) wake = await navigator.wakeLock.request("screen"); } catch (e) {} }
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") keepAwake(); });

$("go").onclick = async () => {
  try {
    if (!window.isSecureContext) throw new Error("Page must be opened over https.");
    if (typeof DeviceMotionEvent !== "undefined" && typeof DeviceMotionEvent.requestPermission === "function") {
      const p = await DeviceMotionEvent.requestPermission();
      if (p !== "granted") throw new Error("Motion access was denied. In Safari, reload the page and allow Motion & Orientation.");
    }
    window.addEventListener("devicemotion", onMotion);
    calibrating = 25;
    keepAwake();
    $("start").style.display = "none";
    pump();
  } catch (e) { $("err").textContent = e.message || String(e); }
};
</script>
</body></html>
"""


QR_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>AirMouse</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
<style>body{margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;
background:#101114;color:#eee;font:17px -apple-system,sans-serif;text-align:center;gap:18px}
#q{background:#fff;padding:18px;border-radius:16px}small{color:#999;max-width:420px;line-height:1.5}</style></head>
<body><h2 style="margin:0">Scan with your phone camera</h2><div id="q"></div>
<small>Your phone and this Mac need to be on the <b>same Wi-Fi</b>, with any VPN turned off.<br>
Page keeps loading? Public, school or hotel Wi-Fi often blocks this. Turn on your phone's Personal Hotspot,
connect the Mac to it, and scan the new code.</small><code>__URL__</code>
<script>new QRCode(document.getElementById("q"),{text:"__URL__",width:280,height:280});</script></body></html>"""


AX_SETTINGS = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"


def fail(msg):
    """Show an error and quit. The app has no Terminal window, so it uses a dialog."""
    if APP_MODE:
        subprocess.run(["osascript", "-e", f"display alert \"AirMouse\" message {json.dumps(msg)}"])
    sys.exit(msg)


BUNDLE_ID = "io.github.martinvarleite-cloud.airmouse"


def ask_for_accessibility():
    """Add AirMouse to the Accessibility list and show macOS's own permission prompt."""
    if FROZEN and not cg.AXIsProcessTrusted():
        # An entry left over from an older build looks switched on but no longer counts.
        # Clear it, so turning AirMouse on once is all it takes (no removing and re-adding).
        subprocess.run(["tccutil", "reset", "Accessibility", BUNDLE_ID], capture_output=True)
    try:
        cg.AXIsProcessTrustedWithOptions.restype = ctypes.c_bool
        cg.AXIsProcessTrustedWithOptions.argtypes = [ctypes.c_void_p]
        cf.CFDictionaryCreate.restype = ctypes.c_void_p
        cf.CFDictionaryCreate.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.c_long,
                                          ctypes.c_void_p, ctypes.c_void_p]
        key = ctypes.c_void_p.in_dll(cg, "kAXTrustedCheckOptionPrompt").value
        yes = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue").value
        opts = cf.CFDictionaryCreate(None, (ctypes.c_void_p * 1)(key), (ctypes.c_void_p * 1)(yes), 1,
                                     ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")),
                                     ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryValueCallBacks")))
        cg.AXIsProcessTrustedWithOptions(opts)
        cf.CFRelease(opts)
    except (AttributeError, ValueError, OSError):
        pass
    subprocess.run(["open", AX_SETTINGS])


def dialog(text, buttons=("OK",), default=None):
    """Native macOS dialog. Returns the button clicked, or None if it was closed or timed out."""
    btns = "{" + ", ".join(json.dumps(b) for b in buttons) + "}"
    script = (f"display dialog {json.dumps(text, ensure_ascii=False)} with title \"AirMouse\" buttons {btns} "
              f"default button {json.dumps(default or buttons[-1])} with icon note giving up after 900")
    out = subprocess.run(["osascript", "-e", script], capture_output=True, text=True).stdout
    for b in buttons:
        if f"button returned:{b}," in out + ",":
            return b
    return None


WELCOME = """Welcome to AirMouse!

To move your cursor from your phone, macOS needs your OK first.

1. Click Open Settings.
2. Turn on AirMouse in the Accessibility list.
3. Scan the QR code that appears with your phone camera.

Your phone and this Mac need to be on the same Wi-Fi."""


def first_launch():
    """App build: walk people through the permission, then show the QR code."""
    if not cg.AXIsProcessTrusted():
        if dialog(WELCOME, ("Later", "Open Settings")) == "Open Settings":
            ask_for_accessibility()
            for _ in range(600):  # wait up to 10 minutes for the switch
                if cg.AXIsProcessTrusted():
                    dialog("All set! AirMouse can now move your cursor.\n\n"
                           "Scan the QR code with your phone camera. AirMouse stays in the menu bar.",
                           ("Show QR code",))
                    break
                time.sleep(1)
    show_qr()
    time.sleep(5)
    check_for_updates()


def wait_for_accessibility():
    if cg.AXIsProcessTrusted() or APP_MODE:  # the app guides people with dialogs instead
        return
    print("\nStep 1: allow mouse control.")
    print("System Settings is opening. Turn on Terminal in the list (add it with + if it's missing).")
    subprocess.run(["open", AX_SETTINGS])
    print("Waiting", end="", flush=True)
    for _ in range(180):
        time.sleep(1)
        if cg.AXIsProcessTrusted():
            print(" allowed.\n")
            return
        print(".", end="", flush=True)
    print("\nStill not allowed. If Terminal is already on, turn it off and on again, then restart AirMouse.")
    sys.exit(1)


def stop_old_copy():
    """Close an AirMouse that's still running from an earlier start."""
    pids = set()
    try:
        with open(PID_FILE) as f:
            pids.add(int(f.read().strip()))
    except (OSError, ValueError):
        pass
    try:  # also catch copies started before the pid file existed
        out = subprocess.run(["lsof", "-ti", f"tcp:{PORT}", "-ti", f"tcp:{WII_PORT}", "-sTCP:LISTEN"],
                             capture_output=True, text=True).stdout
        for p in out.split():
            cmd = subprocess.run(["ps", "-o", "command=", "-p", p], capture_output=True, text=True).stdout
            if "airmouse" in cmd.lower():
                pids.add(int(p))
    except OSError:
        pass
    pids.discard(os.getpid())
    for pid in pids:
        try:
            os.kill(pid, 15)
            print("Closed an older AirMouse that was still running.")
        except OSError:
            pass
    if pids:
        time.sleep(1)
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))


def write_qr():
    """Write the QR page for the Mac's current address (it changes when the Wi-Fi does)."""
    url = f"http://{lan_ip()}:{PORT}/?k={TOKEN}"
    with open(QR_FILE, "w") as f:
        f.write(QR_PAGE.replace("__URL__", url))
    return url


def show_qr():
    write_qr()
    subprocess.run(["open", QR_FILE])


# ---------------------------------------------------------------- updates
UPDATE_LOCK = threading.Lock()


def _version(tag):
    try:
        return tuple(int(x) for x in tag.lstrip("vV").split("."))
    except ValueError:
        return (0,)


def _curl(*args):
    # curl uses the Mac's own certificates, which a bundled Python may not have
    return subprocess.run(["curl", "-fsSL", "--max-time", "120", *args], capture_output=True)


def latest_release():
    """(version, zip download URL, release page) of the newest release, or None."""
    out = _curl("-H", "Accept: application/vnd.github+json",
                f"https://api.github.com/repos/{REPO}/releases/latest")
    if out.returncode:
        return None
    rel = json.loads(out.stdout)
    zips = [a["browser_download_url"] for a in rel.get("assets", []) if a["name"].endswith(".zip")]
    return rel.get("tag_name", ""), (zips[0] if zips else None), rel.get("html_url")


def app_path():
    """Path of the running AirMouse.app (sys.executable is .../AirMouse.app/Contents/MacOS/AirMouse)."""
    return os.path.abspath(os.path.join(os.path.dirname(sys.executable), "..", ".."))


def install_target():
    """Where the updated app goes: in place of this one when possible. An app opened straight
    from Downloads runs from a hidden read-only copy (App Translocation), so it goes to
    Applications instead."""
    here = app_path()
    if "/AppTranslocation/" not in here and os.access(os.path.dirname(here), os.W_OK):
        return here
    if os.access("/Applications", os.W_OK):
        return "/Applications/AirMouse.app"
    os.makedirs(os.path.expanduser("~/Applications"), exist_ok=True)
    return os.path.expanduser("~/Applications/AirMouse.app")


def install_app_update(zip_url):
    """Download the new app, put it in place of this one, and reopen it."""
    import tempfile
    tmp = tempfile.mkdtemp(prefix="airmouse-update-")
    zip_path = os.path.join(tmp, "AirMouse.zip")
    if _curl("-o", zip_path, zip_url).returncode:
        return "The download failed. Check your internet connection and try again."
    if subprocess.run(["ditto", "-x", "-k", zip_path, tmp]).returncode:
        return "The download was damaged. Try again later."
    new_app = os.path.join(tmp, "AirMouse.app")
    if not os.path.isdir(new_app):
        return "The download didn't contain AirMouse.app."
    target = install_target()
    # Wait for this copy to quit, swap in the new one, then start it.
    q = shlex.quote
    script = f"""
while kill -0 {os.getpid()} 2>/dev/null; do sleep 0.3; done
rm -rf {q(target)} && mv {q(new_app)} {q(target)}
xattr -dr com.apple.quarantine {q(target)} 2>/dev/null
open {q(target)}
rm -rf {q(tmp)}
"""
    subprocess.Popen(["/bin/sh", "-c", script], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os._exit(0)


def install_script_update(tag):
    """Script version: replace airmouse.py with the new one. The live-update watcher then restarts it."""
    out = _curl(f"https://raw.githubusercontent.com/{REPO}/{tag}/airmouse.py")
    if out.returncode:
        return "The download failed. Check your internet connection and try again."
    try:
        compile(out.stdout, SELF, "exec")
    except SyntaxError:
        return "The download was damaged. Try again later."
    with open(SELF, "wb") as f:
        f.write(out.stdout)
    return None


def check_for_updates(manual=False):
    """Look for a newer release. On its own (manual=False) it stays quiet unless there is one."""
    if not UPDATE_LOCK.acquire(blocking=False):
        return
    try:
        info = latest_release()
        if not info:
            if manual:
                dialog("Couldn't check for updates. Check your internet connection and try again.\n\n"
                       f"(Updates come from github.com/{REPO}, which needs to be public.)")
            return
        tag, zip_url, _page = info
        if _version(tag) <= _version(APP_VERSION):
            if manual:
                dialog(f"You're up to date.\n\nAirMouse {APP_VERSION} is the newest version.")
            return
        new = tag.lstrip("vV")
        if dialog(f"AirMouse {new} is available (you have {APP_VERSION}).\n\n"
                  "Install it now? AirMouse updates itself and reopens.",
                  ("Later", "Install Update")) != "Install Update":
            return
        if FROZEN and zip_url:
            err = install_app_update(zip_url)  # only returns if something went wrong
        elif FROZEN:
            err = "This release has no app download yet. Try again in a few minutes."
        else:
            err = install_script_update(tag)
            if not err:
                print(f"Updated to AirMouse {new}.")
                return
        dialog(err)
    finally:
        UPDATE_LOCK.release()


LOGIN_ITEM = os.path.expanduser("~/Library/LaunchAgents/io.github.martinvarleite-cloud.airmouse.plist")


def open_at_login(enable=None):
    """Read, or turn on/off, starting AirMouse when you log in (a small LaunchAgent file)."""
    if enable is None:
        return os.path.exists(LOGIN_ITEM)
    if enable:
        import plistlib
        os.makedirs(os.path.dirname(LOGIN_ITEM), exist_ok=True)
        with open(LOGIN_ITEM, "wb") as f:
            plistlib.dump({"Label": "io.github.martinvarleite-cloud.airmouse",
                           "ProgramArguments": ["/usr/bin/open", app_path()],
                           "RunAtLoad": True}, f)
    elif os.path.exists(LOGIN_ITEM):
        os.remove(LOGIN_ITEM)
    return enable


def run_menu_bar():
    """Menu bar icon for the app build: no Terminal window needed."""
    import rumps

    def copy_link(_):
        subprocess.run(["pbcopy"], input=write_qr().encode())

    def open_ax(_):
        ask_for_accessibility()

    app = rumps.App("AirMouse", title="\U0001F5B1", quit_button="Quit AirMouse")
    ax_item = rumps.MenuItem("", callback=open_ax)
    def check(_):
        threading.Thread(target=check_for_updates, args=(True,), daemon=True).start()

    def toggle_login(item):
        item.state = int(open_at_login(not item.state))

    login_item = rumps.MenuItem("Open at Login", callback=toggle_login)
    login_item.state = int(open_at_login())
    if login_item.state:
        open_at_login(True)  # the app may have moved (for example after an update)

    app.menu = [rumps.MenuItem("Show QR code", callback=lambda _: show_qr()),
                rumps.MenuItem("Copy phone link", callback=copy_link),
                None, ax_item, login_item,
                None, rumps.MenuItem("Check for Updates\u2026", callback=check),
                rumps.MenuItem(f"AirMouse {APP_VERSION}")]

    def refresh(_):
        if cg.AXIsProcessTrusted():
            ax_item.title = "Mouse control allowed"
            ax_item.set_callback(None)
        else:
            ax_item.title = "\u26A0 Allow mouse control in Settings\u2026"
            ax_item.set_callback(open_ax)

    refresh(None)
    rumps.Timer(refresh, 2).start()
    app.run()


def main():
    stop_old_copy()
    try:
        ensure_cert()
    except (OSError, subprocess.CalledProcessError):
        pass  # only Wii mode needs it
    wait_for_accessibility()

    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError:
        fail(f"Port {PORT} is busy with another app. Close it, or run: AIRMOUSE_PORT=8081 python3 airmouse.py")
    server.daemon_threads = True

    # Optional Wii mode server (https). If it can't start, the touchpad still works.
    wii = None
    try:
        wii = ThreadingHTTPServer(("0.0.0.0", WII_PORT), Handler)
        wii.daemon_threads = True
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(CERT, KEY)
        wii.socket = ctx.wrap_socket(wii.socket, server_side=True)
        threading.Thread(target=wii.serve_forever, daemon=True).start()
    except (OSError, ssl.SSLError) as e:
        print("(Wii mode unavailable:", e, ")")

    servers = [server] + ([wii] if wii else [])
    if not FROZEN:  # live updates only make sense when running the script itself
        threading.Thread(target=watch_for_updates, args=(servers,), daemon=True).start()

    url = write_qr()

    if APP_MODE:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        threading.Thread(target=first_launch, daemon=True).start()
        run_menu_bar()
        return

    threading.Thread(target=check_for_updates, daemon=True).start()
    if os.environ.get("AIRMOUSE_RELOADED"):
        print("Updated to the new version. Your phone page reloads by itself.")
    else:
        subprocess.run(["open", QR_FILE])
        subprocess.run(["pbcopy"], input=url.encode())
        print("AirMouse is running. Scan the QR code on screen with your phone.")
        print("Link (also copied to the clipboard): " + url)
        print("\nPhone can't open it? Turn off your VPN, or make sure phone and Mac are on the same Wi-Fi.")
        print("Close this window to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
