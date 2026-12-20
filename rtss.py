"""Backup source for the FPS dial: RivaTuner Statistics Server (RTSS, comes with MSI
Afterburner). HWiNFO's own frame counter (PresentMon) sometimes freezes while its other
sensors keep working, and only restarting HWiNFO helps. RTSS counts each game's frames
separately and shares them in memory, so if it's running, the dials switch to that."""
import ctypes
import json
import os
import re
import struct
import time
from ctypes import wintypes
from pathlib import Path

DIALS_FILE = Path(__file__).resolve().parent / "dials.json"
SWITCH_AFTER = 10  # seconds without any change in HWiNFO's frame readings: use RTSS
HIDE_AFTER = 60    # and with no RTSS reading either: show -- instead of old numbers
FRESH_MS = 2500    # ignore programs that haven't drawn a frame for this long
FRAMES = re.compile(r"Frame ?(rate|time)", re.I)

k32 = ctypes.WinDLL("kernel32")  # own copy, so these settings don't affect other files
k32.OpenFileMappingW.restype = ctypes.c_void_p
k32.MapViewOfFile.restype = ctypes.c_void_p
k32.MapViewOfFile.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                              wintypes.DWORD, ctypes.c_size_t]
k32.UnmapViewOfFile.argtypes = k32.CloseHandle.argtypes = [ctypes.c_void_p]
k32.GetTickCount.restype = wintypes.DWORD
user32 = ctypes.WinDLL("user32")
user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]

last_frames = (None, 0.0)  # HWiNFO's latest frame readings, and when they last changed
ignore_cache = (None, set())


def ignored_apps():
    """The programs the FPS dial ignores (lower case), from dials.json."""
    global ignore_cache
    try:
        stamp = DIALS_FILE.stat().st_mtime
        if stamp != ignore_cache[0]:
            dials = json.loads(DIALS_FILE.read_text(encoding="utf-8"))
            ignore_cache = (stamp, {a.lower() for d in dials for a in d.get("ignoreApps") or []})
    except (OSError, ValueError, AttributeError):
        pass  # keep the last good list
    return ignore_cache[1]


def game_frames():
    """(program, fps, [recent frame times in ms]) of the game RTSS is counting, or None.
    The game in front wins; otherwise the one drawing the most frames."""
    mapping = k32.OpenFileMappingW(4, False, "RTSSSharedMemoryV2")  # 4: read only
    if not mapping:
        return None  # RTSS isn't running
    view = k32.MapViewOfFile(mapping, 4, 0, 0, 0)
    try:
        if not view:
            return None
        sig, version, size, start, count = struct.unpack("<5I", ctypes.string_at(view, 20))
        if sig != 0x52545353 or version < 0x20005 or size < 5028:
            return None  # RTSS is closing, or too old to share frame times
        front = wintypes.DWORD()
        user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(front))
        now, ignore, best = k32.GetTickCount(), ignored_apps(), None
        for at in range(view + start, view + start + size * count, size):
            head = ctypes.string_at(at, 284)
            pid = struct.unpack_from("<I", head)[0]
            t0, t1, frames, _ = struct.unpack_from("<4I", head, 268)
            span = (t1 - t0) & 0xFFFFFFFF
            # (the clock ticks in steps, so t1 can be a moment "ahead" of now)
            age = ((now - t1 + 0x80000000) & 0xFFFFFFFF) - 0x80000000
            if not pid or not frames or not 0 < span < 60000 or abs(age) > FRESH_MS:
                continue
            name = os.path.basename(head[4:264].split(b"\0")[0].decode("mbcs", "replace"))
            if name.lower() in ignore:
                continue
            fps = 1000 * frames / span
            rank = (pid == front.value, fps)
            if best is None or rank > best[0]:
                best = (rank, name, fps, at)
        if best is None:
            return None
        times = struct.unpack("<1024I", ctypes.string_at(best[3] + 924, 4096))
        return best[1], best[2], [t / 1000 for t in times if 0 < t < 5_000_000]
    finally:
        if view:
            k32.UnmapViewOfFile(view)
        k32.CloseHandle(mapping)


def backup_frames(readings):
    """Replace HWiNFO's frame readings with RTSS's when HWiNFO's are frozen. Everything else
    passes through unchanged."""
    global last_frames
    old = [r for r in readings if r["sensor"].startswith("PresentMon") and FRAMES.search(r["label"])]
    if not old:
        return readings
    values = [(r["sensor"], r["value"]) for r in old]
    if values != last_frames[0]:
        last_frames = (values, time.monotonic())
    still = time.monotonic() - last_frames[1]
    if still < SWITCH_AFTER:
        return readings
    game = game_frames()
    if not game:
        return [r for r in readings if r not in old] if still > HIDE_AFTER else readings

    name, fps, times = game
    slow = sorted(times, reverse=True)

    def low(share):  # FPS over the slowest 1% (or 0.1%) of recent frames
        worst = slow[:max(1, round(len(slow) * share))]
        return 1000 * len(worst) / sum(worst) if worst else None

    rates = {"(avg)": fps, "(1% low)": low(0.01), "(0.1% low)": low(0.001)}
    out = []
    for r in readings:
        if r in old:
            kind = re.search(r"\(.+\)", r["label"])
            rate = rates.get(kind[0] if kind else "(avg)")
            if not rate:
                continue  # RTSS has no match for this one
            value, unit = (1000 / rate, "ms") if "time" in r["label"].lower() else (rate, "FPS")
            r = {"sensor": f"RTSS [{name}]", "label": r["label"], "value": round(value, 2),
                 "text": f"{value:.1f} {unit}"}
        out.append(r)
    return out
