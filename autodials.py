"""Create a starting set of dials for whatever PC this is, from what HWiNFO shares.

  python autodials.py           print the generated dials (doesn't change anything)

Finds the standard readings by their usual HWiNFO names for Intel/AMD CPUs,
NVIDIA/AMD/Intel GPUs and common motherboard sensor chips. Anything not found is
left out, so every generated value works on this PC.
"""
import json
import re
import shutil
import time

from helper import DIALS_FILE, HERE, read_hwinfo, save_text

# The dials in the repo are an example (one PC's hardware). Each PC keeps its own
# dials.json, which isn't in the repo, so updating PCDials never replaces it.
EXAMPLE_FILE = HERE / "dials.example.json"

GB = 0.0009765625  # MB -> GB
CPU = r"^CPU \["
# Older HWiNFO names graphics cards "GPU [#0]: ...", newer ones "dGPU [#0]: ..." (dedicated)
# and "iGPU [#0]: ..." (built into the CPU).
GPU = r"^[di]?GPU \["

# The readings the dials look for: key -> (dial, what it is, HWiNFO label patterns in
# order of preference, find options). Used to build dials and the "what to tick" checklist.
NAMES = {
    "cpu_load":  ("CPU", "CPU usage (total)", [r"Total CPU Utility", r"Total CPU Usage"], {}),
    "cpu_temp":  ("CPU", "CPU temperature", [r"CPU Package", r"CPU \(Tctl/Tdie\)", r"CPU Die \(average\)",
                                             r"CPU Tctl"], {"sensor": CPU}),
    "cpu_hot":   ("CPU", "Hottest core", [r"Core Max", r"CPU CCD1 \(Tdie\)", r"CPU CCD\d \(Tdie\)"],
                  {"sensor": CPU}),
    "cpu_clock": ("CPU", "CPU clock (average)", [r"Core Effective Clocks", r"Average Effective Clock"],
                  {"sensor": CPU}),
    "cpu_volt":  ("CPU", "CPU voltage", [r"Vcore", r"CPU Core Voltage.*", r"Core VIDs \(avg\)"], {}),
    "cpu_power": ("CPU", "CPU power", [r"CPU Package Power", r"CPU PPT"], {"sensor": CPU}),
    "cpu_cores": ("CPU", "CPU cores power", [r"IA Cores Power", r"CPU Core Power.*", r"Core Powers \(avg\)"],
                  {"sensor": CPU}),
    "gpu_load":  ("GPU", "GPU load", [r"GPU Core Load", r"GPU Utilization", r"GPU D3D Usage", r"GPU Load"],
                  {"sensor": GPU}),
    "gpu_temp":  ("GPU", "GPU temperature", [r"GPU Temperature", r"GPU Edge Temperature"], {"sensor": GPU}),
    "gpu_hot":   ("GPU", "GPU hot spot", [r"GPU Hot Spot Temperature", r"GPU Junction Temperature",
                                          r"GPU Hotspot.*"], {"sensor": GPU}),
    "vram_used": ("GPU", "Video memory used (MB)", [r"GPU Memory Allocated", r"GPU D3D Memory Dedicated",
                  r"GPU Memory Used", r"GPU Memory Usage"], {"sensor": GPU, "unit": "MB"}),
    "vram_free": ("GPU", "Video memory available", [r"GPU Memory Available", r"GPU Memory Free"],
                  {"sensor": GPU}),
    "gpu_mem":   ("GPU", "GPU memory load (%)", [r"GPU Memory Controller Load", r"GPU Memory Usage"],
                  {"sensor": GPU, "unit": "%"}),
    "gpu_power": ("GPU", "GPU power", [r"GPU Power", r"Total Board Power", r"GPU ASIC Power",
                                       r"GPU Package Power"], {"sensor": GPU}),
    "gpu_fan":   ("GPU", "GPU fan (RPM)", [r"GPU Fan1?", r"GPU Fan"], {"sensor": GPU, "unit": "RPM"}),
    "ram_used":  ("Board", "Memory used", [r"Physical Memory Used"], {}),
    "ram_free":  ("Board", "Memory available", [r"Physical Memory Available"], {}),
    "board":     ("Board", "Motherboard temperature", [r"Motherboard", r"System\d?", r"MB Temp.*"],
                  {"unit": "°C"}),
    "vrm":       ("Board", "VRM temperature", [r"VRM.*", r"MOS.*", r"VR MOS"], {"unit": "°C"}),
    "pch":       ("Board", "Chipset (PCH) temperature", [r"PCH Temperature", r"Chipset.*"], {"unit": "°C"}),
    "fans":      ("Board", "CPU fan, pump and case fans (RPM)", [r"CPU( Fan)?", r".*Pump.*", r"AIO.*",
                  r"Chassis.*", r"System Fan.*"], {"unit": "RPM"}),
    "ssd":       ("Board", "Windows drive (C:) temperature", [r"Drive Temperature.*"], {"sensor": r"\[C:\]"}),
    "fps":       ("FPS", "Framerate (avg)", [r"Framerate Presented \(avg\)", r"Framerate \(avg\)", r"Framerate"], {}),
    "frame":     ("FPS", "Frame time (avg)", [r"Frame Time Presented \(avg\)", r"Frame Time \(avg\)",
                                              r"Frame Time"], {}),
    "low1":      ("FPS", "Framerate 1% low", [r"Framerate Presented \(1% low\)", r"Framerate \(1% low\)"], {}),
    "low01":     ("FPS", "Framerate 0.1% low", [r"Framerate Presented \(0\.1% low\)",
                                                r"Framerate \(0\.1% low\)"], {}),
}


def unit_of(r):
    u = r["text"].split(" ", 1)[1] if " " in r["text"] else ""
    return u if u.startswith("°") or u == "%" else (" " + u if u else "")


class Finder:
    def __init__(self, readings):
        self.readings = readings

    def find(self, labels, sensor=None, unit=None, pick=None):
        """First reading matching any label regex (in order), optionally only from
        sensors matching `sensor` and with this HWiNFO unit."""
        for pattern in labels:
            hits = [r for r in self.readings
                    if re.fullmatch(pattern, r["label"], re.I)
                    and (not sensor or re.search(sensor, r["sensor"], re.I))
                    and (not unit or r["text"].endswith(" " + unit))
                    and r["value"] is not None]
            if hits:
                return pick(hits) if pick else hits[0]
        return None

    def get(self, key, **options):
        """Find one of the NAMES readings."""
        _, _, labels, opts = NAMES[key]
        return self.find(labels, **{**opts, **options})

    def spec(self, r, **extra):
        """A dials.json value for reading r. Adds "source" only when the label is
        used by more than one sensor."""
        if r is None:
            return None
        s = {"label": r["label"]}
        if len([x for x in self.readings if x["label"] == r["label"]]) > 1:
            s["source"] = r["sensor"]
        s["unit"] = unit_of(r)
        s.update(extra)
        hw = unit_of(r).strip()
        if hw and s["unit"].strip().split(" ")[0] != hw:
            s["hwunit"] = hw  # shown in another unit (e.g. MB as GB): remember HWiNFO's
        return s


def row(*specs):
    specs = [s for s in specs if s]
    return specs or None


def short_name(sensor, strip):
    """'CPU [#0]: Intel Core i9-12900K: DTS' -> 'Core i9-12900K'."""
    name = sensor.split(": ")[1] if ": " in sensor else sensor
    name = re.sub(r"\s*\(.*?\)", "", name)
    for word in strip:
        name = re.sub(rf"^{word}\s+", "", name, flags=re.I)
    return name.strip()


# ---------------------------------------------------------------- dials

def cpu_dial(f):
    load = f.get("cpu_load")
    if not load:
        return None
    amd = "AMD" in load["sensor"]
    warn, danger = (88, 95) if amd else (85, 95)
    temp = f.get("cpu_temp")
    hot = f.get("cpu_hot")
    clock = f.get("cpu_clock")
    volt = f.get("cpu_volt")
    power = f.get("cpu_power")
    cores = f.get("cpu_cores")

    d = {
        "id": "cpu",
        "title": short_name(load["sensor"], ["Intel", "AMD"]),
        "size": 330,
        "left": f.spec(load, min=0, max=100, decimals=1),
        "right": f.spec(temp or hot, min=20, max=100) if (temp or hot) else None,
        "rows": [r for r in [
            row(f.spec(temp, name="Pkg", warn=warn, danger=danger),
                f.spec(hot, name="Max", warn=warn + 3, danger=danger + 3)),
            row(f.spec(clock, name="Clock", unit=" GHz", scale=0.001, decimals=2),
                f.spec(volt, name="Vcore", decimals=3)),
            row(f.spec(power, name="Pkg", decimals=0), f.spec(cores, name="Cores", decimals=0)),
        ] if r],
    }
    return d


def gpu_dial(f):
    # With two graphics (a card plus graphics built into the CPU), use the dedicated card:
    # "dGPU" first, then plain "GPU", "iGPU" last.
    rank = lambda r: 0 if r["sensor"].startswith("dGPU") else 2 if r["sensor"].startswith("iGPU") else 1
    load = f.get("gpu_load", pick=lambda hits: min(hits, key=rank))
    if not load:
        return None
    vendor_amd = "AMD" in load["sensor"] or "Radeon" in load["sensor"]
    same = "^" + re.escape(load["sensor"]) + "$"  # every other reading from that same card
    temp = f.get("gpu_temp", sensor=same)
    hot = f.get("gpu_hot", sensor=same)
    used = f.get("vram_used", sensor=same)
    free = f.get("vram_free", sensor=same)
    memctl = f.get("gpu_mem", sensor=same)
    power = f.get("gpu_power", sensor=same)
    fan = f.get("gpu_fan", sensor=same)

    big = None
    if used:
        total_gb = round((used["value"] + (free["value"] if free else 0)) * GB, 1) if free else None
        big = f.spec(used, unit=" GB", scale=GB, decimals=1)
        if total_gb:
            big.update(min=0, max=total_gb, showPercent=True,
                       warn=round(total_gb * 0.9, 1), danger=round(total_gb * 0.96, 1))

    tw, td = (80, 90) if vendor_amd else (75, 83)
    return {
        "id": "gpu",
        "title": short_name(load["sensor"], ["NVIDIA GeForce", "NVIDIA", "AMD Radeon", "AMD", "Intel"]),
        "size": 330,
        "big": big,
        "left": f.spec(load, min=0, max=100, decimals=0, invert=True),
        "right": f.spec(temp, min=20, max=90, decimals=0) if temp else None,
        "rows": [r for r in [
            row(f.spec(load, name="Load", decimals=0), f.spec(memctl, name="Mem", decimals=0)),
            row(f.spec(temp, name="GPU", decimals=0, warn=tw, danger=td),
                f.spec(hot, name="Hot", decimals=0, warn=tw + 15, danger=td + 17)),
            row(f.spec(power, name="Power", decimals=0), f.spec(fan, name="Fan")),
        ] if r],
    }


def board_dial(f):
    board = f.get("board")
    used = f.get("ram_used")
    if not board and not used:
        return None
    chip = board["sensor"] if board else ""
    vrm = f.get("vrm")
    pch = f.get("pch")
    free = f.get("ram_free")

    # fans and pumps on the board's sensor chip that are spinning now
    fans = [r for r in f.readings
            if r["sensor"] == chip and r["text"].endswith(" RPM") and (r["value"] or 0) > 0]
    # CPU fan and pump first: they're the ones that matter for cooling
    fans.sort(key=lambda r: 0 if re.fullmatch(r"CPU( Fan)?", r["label"], re.I)
              else 1 if re.search(r"pump|aio", r["label"], re.I) else 2)
    fan_specs = []
    for r in fans[:4]:
        extra = {"name": re.sub(r"(?i)^(chassis|system fan)\s*", "Ch", r["label"])[:6]}
        if re.search(r"pump|aio", r["label"], re.I):
            extra.update(name="Pump", warn=1500, danger=500)
        elif re.fullmatch(r"CPU( Fan)?", r["label"], re.I):
            extra.update(name="CPU", warn=300, danger=100)
        fan_specs.append(f.spec(r, **extra))

    # hottest drive sensor on the Windows (C:) drive
    ssd = f.get("ssd", pick=lambda hs: max(hs, key=lambda r: r["value"]))

    big = None
    if used:
        total = round((used["value"] + (free["value"] if free else 0)) * GB, 1)
        big = f.spec(used, unit=" GB", scale=GB, min=0, max=total, decimals=1, showPercent=True,
                     warn=round(total * 0.85, 1), danger=round(total * 0.95, 1))

    return {
        "id": "board",
        "title": short_name(chip, ["ASUS", "MSI", "Gigabyte", "ASRock"]) or "Motherboard",
        "size": 330,
        "big": big,
        "left": f.spec(board, min=20, max=70) if board else None,
        "right": f.spec(vrm or pch, min=20, max=100) if (vrm or pch) else None,
        "rows": [r for r in [
            row(f.spec(board, name="Board", warn=45, danger=55),
                f.spec(vrm, name="VRM", warn=85, danger=100)),
            row(*fan_specs[:2]),
            row(*fan_specs[2:4]),
            row(f.spec(ssd, name="SSD C:", warn=65, danger=75),
                f.spec(pch, name="PCH", decimals=0, warn=80, danger=90)),
        ] if r],
    }


IGNORE_APPS = ["dwm.exe", "explorer.exe", "chrome.exe", "msedge.exe", "msedgewebview2.exe",
               "firefox.exe", "Claude.exe", "Code.exe", "HWiNFO64.exe", "Taskmgr.exe", "steam.exe",
               "steamwebhelper.exe", "Discord.exe", "Spotify.exe", "ApplicationFrameHost.exe",
               "SearchHost.exe", "StartMenuExperienceHost.exe", "ShellExperienceHost.exe",
               "TextInputHost.exe", "WindowsTerminal.exe", "Comfy Desktop.exe"]


def fps_dial(f):
    fps = f.get("fps")
    if not fps:
        return None
    frame = f.get("frame")
    low1 = f.get("low1")
    low01 = f.get("low01")
    return {
        "id": "fps",
        "title": "FPS",
        "size": 300,
        "showApp": True,
        "ignoreApps": IGNORE_APPS,
        "left": f.spec(fps, unit=" FPS", min=0, max=144, decimals=0, invert=True),
        "right": f.spec(frame, min=0, max=50) if frame else None,
        "rows": [r for r in [
            row(f.spec(frame, name="Frame", decimals=1)),
            row(f.spec(low1, name="1% low", unit=" FPS", decimals=0)),
            row(f.spec(low01, name="0.1% low", unit=" FPS", decimals=0)),
        ] if r],
    }


def checklist(readings):
    """For each reading the dials look for: is HWiNFO sharing it? If not, which names
    to look for in HWiNFO's Gadget tab."""
    f = Finder(readings)
    plain = lambda p: re.sub(r"\\(.)", r"\1", p).replace(".*", "…").replace(r"\d", "#").replace("?", "")
    items = []
    for key, (dial, what, labels, _) in NAMES.items():
        r = f.get(key)
        items.append({"dial": dial, "what": what, "found": r is not None,
                      "now": f'{r["label"]} = {r["text"]}' if r else "",
                      "lookFor": [plain(p) for p in labels[:3]]})
    return items


def generate(readings):
    f = Finder(readings)
    dials = [d for d in (fps_dial(f), board_dial(f), cpu_dial(f), gpu_dial(f)) if d]
    for d in dials:  # drop parts that weren't found
        for k in [k for k, v in d.items() if v is None]:
            del d[k]
        d.setdefault("left", {"label": "", "min": 0, "max": 100})
        d.setdefault("right", {"label": "", "min": 0, "max": 100})
    return dials


def format_dials(dials):
    """dials.json layout: one line per value, so it stays easy to read and edit by hand."""
    one = lambda v: json.dumps(v, ensure_ascii=False)
    out = []
    for dial in dials:
        lines = []
        for k, v in dial.items():
            if k == "rows":
                rows = ["      [ " + ",\n        ".join(one(s) for s in row) + " ]" for row in v]
                lines.append('    "rows": [\n' + ",\n".join(rows) + "\n    ]")
            else:
                lines.append(f"    {one(k)}: {one(v)}")
        out.append("  {\n" + ",\n".join(lines) + "\n  }")
    return "[\n" + ",\n".join(out) + "\n]\n"


def problem_with(dials):
    """What stops these dials from being shown, in plain words, or None if they're fine."""
    if not isinstance(dials, list) or not dials:
        return "there are no dials in it"
    for n, d in enumerate(dials, 1):
        if not isinstance(d, dict):
            return f"dial {n} isn't written as {{ ... }}"
        name = f'dial {n} ("{d.get("title", "")}")'
        if not isinstance(d.get("title"), str):
            return f"dial {n} has no title"
        for key in ("left", "right"):
            if not isinstance(d.get(key), dict):
                return f'{name} has no "{key}" arc'
        rows = d.get("rows", [])
        if not isinstance(rows, list) or not all(isinstance(r, list) for r in rows):
            return f'"rows" in {name} is not a list of rows'
        for _, spec in [(k, d[k]) for k in ("big", "bigExtra", "left", "right") if k in d] + \
                       [("rows", s) for r in rows for s in r]:
            if not isinstance(spec, dict) or not isinstance(spec.get("label"), str):
                return f'a value in {name} has no "label"'
    return None


def read_dials():
    """(dials, None) from dials.json, or (None, what's wrong with it). Dials without an ID
    get one."""
    try:
        dials = json.loads(DIALS_FILE.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        return None, f"mistake at or just before line {e.lineno}: {e.msg}"
    except (OSError, ValueError) as e:
        return None, str(e)
    problem = problem_with(dials)
    return (None, problem) if problem else (add_ids(dials), None)


def add_ids(dials):
    """Give every dial a fixed "id". Its position and size are saved under that, so they
    survive a new title. The usual four are always fps, board, cpu and gpu, so they also
    survive "Create dials for this PC"."""
    out, used = [], {d["id"] for d in dials if isinstance(d.get("id"), str) and d["id"]}
    seen = set()
    for d in dials:
        key = d.get("id")
        if not isinstance(key, str) or not key or key in seen:  # none yet, or a copied dial
            kind = next((dial.lower() for dial, _, labels, _ in NAMES.values()
                         if any(re.fullmatch(p, d["left"]["label"], re.I) for p in labels)), None)
            base = kind or re.sub(r"[^a-z0-9]+", "-", d["title"].lower()).strip("-") or "dial"
            key, n = base, 2
            while key in used:
                key, n = f"{base}-{n}", n + 1
        used.add(key)
        seen.add(key)
        out.append({"id": key, **{k: v for k, v in d.items() if k != "id"}})
    return out


def positions_by_id(positions, dials):
    """Older versions saved positions under each dial's title: move those to its ID."""
    new = dict(positions)
    for d in dials:
        if d["id"] not in new and d["title"] in new:
            new[d["id"]] = new.pop(d["title"])
    return new


def ensure_dials():
    """First run on this PC: create dials.json. Built for this PC's hardware when HWiNFO
    is already sharing enough; otherwise a copy of the example (Setup then shows a banner
    offering "Create dials for this PC"). Returns "created", "example" or None."""
    if DIALS_FILE.exists():
        return None
    dials = generate(read_hwinfo())
    if len(dials) >= 2:
        save_text(DIALS_FILE, format_dials(dials))
        return "created"
    shutil.copyfile(EXAMPLE_FILE, DIALS_FILE)
    return "example"


def sensor_report(readings, missing):
    """Everything HWiNFO shares, as plain text to paste into a message when asking for help."""
    lines = [f"PCDials sensor list, {time.strftime('%Y-%m-%d %H:%M')}",
             f"{len(readings)} readings shared by HWiNFO", ""]
    if missing:
        lines.append("Dial values not found:")
        lines += [f'  {m["dial"]} / {m["where"]}: "{m["label"]}"' + (f' ({m["source"]})' if m["source"] else "")
                  for m in missing]
        lines.append("")
    gaps = [it for it in checklist(readings) if not it["found"]]
    if gaps:
        lines.append("Checklist items not found:")
        lines += [f'  {it["dial"]}: {it["what"]}' for it in gaps]
        lines.append("")
    sensor = None
    for r in readings:
        if r["sensor"] != sensor:
            sensor = r["sensor"]
            lines.append(f"[{sensor}]")
        lines.append(f'  {r["label"]} = {r["text"]}')
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(json.dumps(generate(read_hwinfo()), indent=2, ensure_ascii=False))
