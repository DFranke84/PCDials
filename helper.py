"""PCDials: desktop dials fed by HWiNFO.

Reads HWiNFO's Gadget values from the registry, serves them on
http://127.0.0.1:8765 and opens one small see-through window per dial.

  /data        live HWiNFO readings as JSON
  /events      the same, sent every second over one open connection (used by the dials)
  /dials.json  dial settings (edit this to change the dials)
  /dial.html   the dial page (?i=0 for the first dial; add &preview for a dark background)

Run "python helper.py --server" to serve the data only, without opening windows.
"""
import ctypes
import ctypes.wintypes
import json
import os
import subprocess
import sys
import threading
import time
import winreg
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8765
HERE = Path(__file__).parent
DIALS_FILE = HERE / "dials.json"  # this PC's dials (created on first run, not in the repo)
POSITIONS_FILE = HERE / "positions.json"  # written by the app: where each dial sits
HWINFO_KEY = r"Software\HWiNFO64\VSB"
DIALS_APP = None  # the running dial windows (set in run_windows)


# ---------------------------------------------------------------- HWiNFO data

STALE_AFTER = 60  # seconds without a single value changing: HWiNFO is stuck
last_change = (None, 0.0)  # HWiNFO's latest values, and when they last changed


def read_hwinfo():
    """Return HWiNFO readings as a list of {sensor, label, value, text}. Empty when HWiNFO
    has stopped or is stuck: its last values stay in the registry, so without this check
    the dials would keep showing old numbers as if they were live."""
    global last_change
    from tools import hwinfo_running
    if not hwinfo_running():
        return []
    raw = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, HWINFO_KEY) as key:
            i = 0
            while True:
                try:
                    name, data, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                raw[name] = data
                i += 1
    except OSError:
        return []  # Gadget reporting is off
    if raw != last_change[0]:
        last_change = (raw, time.monotonic())
    elif time.monotonic() - last_change[1] > STALE_AFTER:
        return []

    readings = []
    n = 0
    while f"Label{n}" in raw:
        try:
            value = float(raw.get(f"ValueRaw{n}", ""))
        except ValueError:
            value = None
        readings.append({
            "sensor": raw.get(f"Sensor{n}", ""),
            "label": raw[f"Label{n}"],
            "value": value,
            "text": raw.get(f"Value{n}", ""),
        })
        n += 1
    return readings


def dial_readings():
    """What the dials show: HWiNFO's readings, with FPS from RTSS if HWiNFO's has frozen."""
    from rtss import backup_frames
    return backup_frames(read_hwinfo())


class Handler(SimpleHTTPRequestHandler):
    FILES = {"/dial.html", "/dials.json"}  # the only files it hands out

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(HERE), **kwargs)

    def parse_request(self):
        """Refuse requests made by other websites open in your browser."""
        if not super().parse_request():
            return False
        if self.trusted():
            return True
        self.send_error(403)
        return False

    def trusted(self):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in hosts:
            return False  # another site's name pointed at this PC
        origin = self.headers.get("Origin")  # browsers send it with every POST
        if origin is not None and origin not in {f"http://{h}" for h in hosts}:
            return False
        # Clicking a link to /data (e.g. in the README) is fine; loading it inside a page isn't.
        return (self.headers.get("Sec-Fetch-Site") != "cross-site"
                or (self.command == "GET" and self.headers.get("Sec-Fetch-Dest") == "document"))

    def send_head(self):
        if self.path.split("?")[0] not in self.FILES:
            self.send_error(404)
            return None
        return super().send_head()

    def do_GET(self):
        if self.path.split("?")[0] == "/data":
            body = json.dumps(dial_readings()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/events":
            self.stream()
        elif self.path.split("?")[0] == "/dials.json" and DIALS_APP:
            # the dials in use: still the last good ones if the file has a mistake in it
            body = json.dumps(DIALS_APP._dials).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            super().do_GET()

    def stream(self):
        """Send the readings every second over one connection that stays open. (A new request
        every second, for weeks, slowly adds up in the browser's memory.)"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            while True:
                self.wfile.write(b"data: " + json.dumps(dial_readings()).encode() + b"\n\n")
                time.sleep(1)
        except OSError:
            pass  # the dial was closed or reloaded

    def do_POST(self):
        # POST /quit closes the dials (used by the setup app's Stop button)
        if self.path == "/quit" and DIALS_APP:
            self.send_response(204)
            self.end_headers()
            DIALS_APP.quit()
        else:
            self.send_error(404)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *args):
        pass  # keep quiet


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # a second copy fails to start instead of sharing the port


# ---------------------------------------------------------------- dial windows

user32 = ctypes.windll.user32
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x80      # no taskbar button, not in Alt+Tab
WS_EX_NOACTIVATE = 0x8000000  # clicking it never steals focus (e.g. from a game)
WS_EX_APPWINDOW = 0x40000     # forces a taskbar button
HWND_BOTTOM = 1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x1, 0x2, 0x10
MONITOR_DEFAULTTONULL = 0
SW_HIDE, SW_SHOWNOACTIVATE = 0, 4
RECT, POINT = ctypes.wintypes.RECT, ctypes.wintypes.POINT


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_text(path, text):
    """Write a file in one step, so nothing ever sees (or is left with) half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(10):
        try:
            return os.replace(tmp, path)
        except PermissionError:  # another program is reading it at this moment
            if attempt == 9:
                raise
            time.sleep(0.1)


class Api:
    """Functions the dial pages can call (right-click menu)."""

    def __init__(self, dials):
        from autodials import positions_by_id
        self._dials = dials
        self._windows = []
        self._hidden = set()  # dial windows hidden because their monitor is off
        self._dragging = set()  # dials being dragged right now
        self._tray = None  # the system tray icon
        saved = load_json(POSITIONS_FILE, {})
        self._positions = positions_by_id(saved, dials)
        self._dirty = self._positions != saved  # save right away if any moved to an ID
        self.restart_requested = False

    def _pos(self, i):
        return self._positions.setdefault(self._dials[i]["id"], {})

    def _save_soon(self):
        self._dirty = True

    def _save(self):
        if self._dirty:
            self._dirty = False
            save_text(POSITIONS_FILE, json.dumps(self._positions, indent=2))

    def _save_loop(self):
        while True:
            time.sleep(1)
            self._save()

    def dragging(self, i, on):
        """Called by the dial page when you start/stop dragging it."""
        if on:
            self._dragging.add(i)
        else:
            self._moved(i, force=True)  # the spot you let go at
            self._dragging.discard(i)

    def _moved(self, i, force=False):
        # Only save moves you make by dragging. Other moves (Windows pushing a dial
        # off a monitor that turned off, or our own repositioning) don't count.
        if i not in self._dragging and not force:
            return
        # Real screen pixels (not DPI-scaled units), so dials on monitors with
        # different scaling come back in exactly the same place.
        r = RECT()
        user32.GetWindowRect(self._windows[i].native.Handle.ToInt64(), ctypes.byref(r))
        self._pos(i).update(x=r.left, y=r.top)
        self._save_soon()

    def is_locked(self, i):
        return self._pos(i).get("locked", False)

    def toggle_lock(self, i):
        self._pos(i)["locked"] = not self.is_locked(i)
        self._save_soon()
        return self._pos(i)["locked"]

    def _size(self, i):
        return self._pos(i).get("size") or self._dials[i].get("size", 330)

    def _url(self, i):
        return f"http://127.0.0.1:{PORT}/dial.html?i={i}&size={self._size(i)}"

    def set_size(self, i, size):
        self._pos(i)["size"] = size
        self._save_soon()
        to_desktop_layer(self._windows[i], size)  # the page then reloads itself at the new size

    def set_all_locked(self, locked):
        for i, w in enumerate(self._windows):
            self._pos(i)["locked"] = locked
            w.evaluate_js(f"setLocked({'true' if locked else 'false'})")
        self._save_soon()

    def reload_all(self):
        for w in self._windows:
            w.evaluate_js("location.reload()")

    def restart(self):
        self.restart_requested = True
        self.quit()

    def quit(self):
        if self._tray:
            self._tray.Visible = False  # otherwise a dead icon lingers in the tray
        for w in list(self._windows):
            w.destroy()


def monitor_connected(pos, size=330):
    """True if any part of the dial at its saved spot (screen pixels) is on a connected
    monitor. Dials with no saved spot yet count as connected."""
    if "x" not in pos:
        return True
    r = RECT(pos["x"], pos["y"], pos["x"] + size, pos["y"] + size)
    return bool(user32.MonitorFromRect(ctypes.byref(r), MONITOR_DEFAULTTONULL))


def no_background(window):
    """Never paint a window background behind the dial. pywebview's see-through
    windows only stay see-through until the window first paints its background
    (a resize, or moving to another monitor, triggers that: you'd get a grey square)."""
    from System import Action, Array, Object
    from System.Reflection import BindingFlags
    from System.Windows.Forms import ControlStyles
    form = window.native
    styles = ControlStyles.Opaque | ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint

    def apply():
        stack = [form]
        while stack:
            c = stack.pop()
            c.GetType().GetMethod("SetStyle", BindingFlags.NonPublic | BindingFlags.Instance) \
                .Invoke(c, Array[Object]([styles, True]))
            stack.extend(list(c.Controls))
    form.Invoke(Action(apply))


def stop_request_tracking():
    """Fix for a memory leak. pywebview listens in on every web request a page makes, and
    while it does, WebView2 keeps a copy of each reply in the page's memory for good. The
    dials fetch new readings every second, so that grew to about 14 GB in two weeks.
    PCDials doesn't use this feature, so switch it off as each page is created."""
    from webview.platforms.edgechromium import CoreWebView2WebResourceContext, EdgeChrome
    original = EdgeChrome.on_webview_ready

    def on_webview_ready(self, sender, args):
        original(self, sender, args)
        if not args.IsSuccess:
            return
        try:
            core = sender.CoreWebView2
            core.WebResourceResponseReceived -= self.on_web_resource_response
            core.WebResourceRequested -= self.on_web_resource_request
            core.RemoveWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All)
        except Exception as e:  # a newer pywebview may work differently
            note("Couldn't switch off request tracking; memory use may grow:", repr(e))

    EdgeChrome.on_webview_ready = on_webview_ready


def to_desktop_layer(window, size=None):
    """Hide from taskbar/Alt+Tab, never take focus, and sit behind normal windows.
    With size: also set the exact window size (pywebview shrinks frameless windows)."""
    hwnd = window.native.Handle.ToInt64()
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    # pywebview adds WS_EX_APPWINDOW, which forces a taskbar button; take it off
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                          (style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) & ~WS_EX_APPWINDOW)
    flags = SWP_NOMOVE | SWP_NOACTIVATE
    px = 0
    if size:
        px = round(size * user32.GetDpiForWindow(hwnd) / 96)
    else:
        flags |= SWP_NOSIZE
    user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, px, px, flags)


def place(window, pos, hidden):
    """Show the dial at its saved spot, or hide it while that monitor is off.
    hidden: set of windows we hid. Only those are shown again; pywebview shows the
    others itself (showing them early breaks their see-through background)."""
    hwnd = window.native.Handle.ToInt64()
    r = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    if not monitor_connected(pos, r.right - r.left):
        user32.ShowWindow(hwnd, SW_HIDE)
        hidden.add(hwnd)
        return
    if "x" in pos:
        if (r.left, r.top) != (pos["x"], pos["y"]):
            user32.SetWindowPos(hwnd, HWND_BOTTOM, pos["x"], pos["y"], 0, 0,
                                SWP_NOSIZE | SWP_NOACTIVATE)
    if hwnd in hidden:
        hidden.discard(hwnd)
        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)


def watch_monitors(api):
    """Every 2s: keep dials behind other windows, and hide/show them as monitors
    are turned off and on."""
    while True:
        time.sleep(2)
        for i, w in enumerate(list(api._windows)):
            if i in api._dragging:
                continue  # don't fight a drag in progress
            try:
                to_desktop_layer(w)
                place(w, api._pos(i), api._hidden)
            except Exception:
                pass  # window closing


def watch_hwinfo():
    """Start HWiNFO again if it crashes (a graphics driver reset can take it down), or if it
    isn't running when the dials start. Left alone if you exit it yourself: Windows keeps a
    program's exit code, which is 0 for a normal exit and an error number for a crash."""
    import tools
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    pid = handle = None
    down_since, wait = time.monotonic(), 60  # at login HWiNFO needs a moment to start by itself
    start = True  # start it once "wait" seconds have passed?
    starts = []
    while True:
        time.sleep(3)
        now, running = time.monotonic(), tools.hwinfo_pid()
        if running:
            if running != pid:
                if handle:
                    k32.CloseHandle(ctypes.c_void_p(handle))
                pid, handle = running, k32.OpenProcess(0x1000, False, running)  # query exit code only
            down_since = None
            continue
        if down_since is None:  # it just stopped
            code = ctypes.wintypes.DWORD(1)
            if handle:
                k32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
            down_since, wait, start = now, 30, code.value != 0  # 30s: lets the driver recover first
            note(f"HWiNFO stopped unexpectedly (code 0x{code.value:08X})." if start
                 else "HWiNFO was closed normally; not starting it again.")
        if not start or now - down_since < wait or tools.PENDING.exists():
            continue
        starts = [t for t in starts if now - t < 3600]
        if len(starts) >= 3:
            note("HWiNFO keeps stopping: started it 3 times within an hour, so leaving it off.")
            start = False
        elif tools.start_hwinfo_task():
            note("Started HWiNFO.")
            starts.append(now)
            down_since, wait = now, 60  # try again if it doesn't come up
        else:
            note("Can't start HWiNFO by itself: turn on Auto Start in HWiNFO's settings.")
            start = False


def tray_icon(api, window):
    """The dials' icon in the system tray (they have no taskbar button), with a menu.
    Created on the window's UI thread, which runs the tray icon's messages."""
    import System.Drawing.Drawing2D as Drawing2D
    from System import Action, EventHandler
    from System.Drawing import Bitmap, Color, Graphics, Icon, Pen, SolidBrush
    from System.Windows.Forms import ContextMenuStrip, NotifyIcon, ToolStripSeparator

    def draw_icon():
        # a small gauge: dark disc, grey track, green arc
        bmp = Bitmap(32, 32)
        g = Graphics.FromImage(bmp)
        g.SmoothingMode = Drawing2D.SmoothingMode.AntiAlias
        g.FillEllipse(SolidBrush(Color.FromArgb(40, 40, 40)), 3, 3, 26, 26)
        g.DrawArc(Pen(Color.FromArgb(90, 90, 90), 4), 4, 4, 24, 24, 135, 270)
        g.DrawArc(Pen(Color.FromArgb(70, 210, 60), 4), 4, 4, 24, 24, 135, 170)
        g.Dispose()
        return Icon.FromHandle(bmp.GetHicon())

    def later(fn):  # run menu actions off the UI thread so they can't block it
        return EventHandler(lambda s, e: threading.Thread(target=fn, daemon=True).start())

    def open_setup():
        subprocess.Popen([sys.executable, str(HERE / "setup.py")], cwd=HERE)

    def create():
        menu = ContextMenuStrip()
        for text, fn in [("Open PCDials Setup", open_setup),
                         ("Lock all dials", lambda: api.set_all_locked(True)),
                         ("Unlock all dials", lambda: api.set_all_locked(False)),
                         ("Reload all dials", api.reload_all),
                         ("Restart", api.restart),
                         (None, None),
                         ("Close dials", api.quit)]:
            if text is None:
                menu.Items.Add(ToolStripSeparator())
            else:
                menu.Items.Add(text).Click += later(fn)
        tray = NotifyIcon()
        tray.Icon = draw_icon()
        tray.Text = "PCDials"
        tray.ContextMenuStrip = menu
        tray.DoubleClick += later(open_setup)
        tray.Visible = True
        api._tray = tray

    window.native.Invoke(Action(create))


def load_dials():
    """The dials in dials.json, or None (and a note in the log) if there's a mistake in it."""
    from autodials import format_dials, read_dials
    dials, problem = read_dials()
    if problem:
        note("dials.json can't be used:", problem)
        return None
    if dials != load_json(DIALS_FILE, None):  # new dials got their ID: keep it in the file
        save_text(DIALS_FILE, format_dials(dials))
    return dials


def file_time():
    try:
        return DIALS_FILE.stat().st_mtime
    except OSError:
        return None


def watch_dials_file(api, last):
    """Pick up changes to dials.json (from the setup app or by hand) automatically. If it has
    a mistake in it, the dials stay as they are until it's fixed."""
    while True:
        time.sleep(2)
        now = file_time()
        if now is None or now == last:
            continue
        last = now
        try:
            dials = load_dials()
        except OSError as e:
            note("Couldn't update dials.json:", repr(e))
            continue
        if dials is None:
            note("The dials keep their last good settings until it's fixed.")
            continue
        last = file_time()  # it may just have been saved again, with new IDs
        if [d["id"] for d in dials] != [d["id"] for d in api._dials]:
            api.restart()  # dials added, removed or reordered: reopen the windows
            return
        api._dials = dials
        api.reload_all()


def run_windows():
    import webview
    from autodials import EXAMPLE_FILE, add_ids, ensure_dials, generate

    made = ensure_dials()  # first run on this PC: create dials.json
    if made:
        note("Created dials.json:", "for this PC's hardware" if made == "created" else "from the example")
    file_seen = file_time()
    dials = load_dials()
    if dials is None:
        note("Showing standard dials until it's fixed; your file isn't changed.")
        dials = generate(read_hwinfo()) or add_ids(load_json(EXAMPLE_FILE, []))
    else:
        file_seen = file_time()  # it may just have been saved again, with new IDs
    global DIALS_APP
    api = DIALS_APP = Api(dials)
    for i, dial in enumerate(dials):
        size = api._size(i)
        pos = api._pos(i)
        # Open in a default spot on the main monitor, then move to the saved
        # screen position once shown (or hide it if that monitor is off).
        w = webview.create_window(
            f"PCDials - {dial['title']}",
            api._url(i),
            js_api=api, width=size, height=size, x=40 + i * 340, y=40,
            frameless=True, easy_drag=False, transparent=True, shadow=False,
            resizable=False, focus=False,
        )
        def on_shown(w=w, i=i, size=size):
            no_background(w)  # first, before anything can repaint it
            to_desktop_layer(w, size)
            place(w, api._pos(i), api._hidden)
            if i == 0:
                tray_icon(api, w)
            w.events.moved += lambda x, y: api._moved(i)  # only track moves after placing

        w.events.shown += on_shown
        api._windows.append(w)

    try:
        stop_request_tracking()
    except (ImportError, AttributeError) as e:
        note("Couldn't switch off request tracking; memory use may grow:", repr(e))
    threading.Thread(target=api._save_loop, daemon=True).start()
    threading.Thread(target=watch_dials_file, args=(api, file_seen), daemon=True).start()
    threading.Thread(target=watch_monitors, args=(api,), daemon=True).start()
    threading.Thread(target=watch_hwinfo, daemon=True).start()
    webview.start()
    api._save()
    return api.restart_requested


def log_to_file():
    """With no console (pythonw), write messages and errors to pcdials.log so a dial
    that stops or misbehaves leaves a reason behind. Kept under ~1 MB."""
    log = HERE / "pcdials.log"
    if log.exists() and log.stat().st_size > 1_000_000:
        log.replace(HERE / "pcdials.old.log")
    sys.stdout = sys.stderr = open(log, "a", encoding="utf-8", buffering=1)
    threading.excepthook = lambda a: print(time.strftime("%Y-%m-%d %H:%M:%S"), "error in",
                                           a.thread.name, "".join(
                                               __import__("traceback").format_exception(a.exc_value)))


def note(*msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *msg)


if __name__ == "__main__":
    if sys.stdout is None:
        log_to_file()
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        note("Not started: PCDials is already running.")
        sys.exit(0)

    if "--server" in sys.argv:
        server.serve_forever()
    else:
        note("Dials started.")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            restart = run_windows()
        except Exception:
            import traceback
            note("Dials stopped by an error:\n" + traceback.format_exc())
            raise
        note("Dials restarting." if restart else "Dials closed.")
        server.shutdown()
        server.server_close()
        if restart:
            subprocess.Popen([sys.executable, __file__])
