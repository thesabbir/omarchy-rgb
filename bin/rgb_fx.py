"""rgb-fx: moods and music-reactive lighting for the case RGB, through OpenRGB.

Drives the RAM sticks, the NZXT fan rings and the monitor light strip over
OpenRGB's SDK server (127.0.0.1:6742, started with `openrgb --server`). The
lights' own OpenRGB profile comes back whenever rgb-fx lets go of them.

usage:
  rgb-fx json                 state, moods and daemon status for the panel
  rgb-fx on | off | toggle    take over the lights / give them back to OpenRGB
  rgb-fx set KEY=VALUE ...    mood=NAME music=0|1 style=pulse|spectrum|wave
                              brightness=0-100 speed=0-100 sensitivity=0-100
                              ram=0|1 fans=0|1 strip=0|1
                              sleep=0|1 (go dark while the screens are off)
                              color=#RRGGBB (the Solid mood) sync_offset=-150..250 ms
  rgb-fx sync                 measure the audio-to-ear delay with the mic while
                              music plays, so the lights land with the sound
  rgb-fx _run                 the daemon (rgb-fx.service runs it)

State lives in ~/.local/state/rgb-fx/state.json; the daemon picks changes up
within a frame. Status (devices, fps, level) is in $XDG_RUNTIME_DIR/rgb-fx.
"""
import json
import os
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME", os.path.join(HOME, ".local/state")), "rgb-fx")
STATE = os.path.join(STATE_DIR, "state.json")
RUN_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "rgb-fx")
STATUS = os.path.join(RUN_DIR, "status.json")
UNIT = "rgb-fx.service"
OPENRGB_CONF = os.path.join(HOME, ".config/OpenRGB/OpenRGB.json")
THEME = os.path.join(HOME, ".local/state/omarchy/current/theme/colors.toml")

# Mood: palette (cycled through), idle motion, brightness cap.
MOODS = {
    "theme":   {"palette": None, "motion": "drift"},
    "aurora":  {"palette": ["#00ff9c", "#00b3ff", "#8a2bff", "#00ff5a"], "motion": "drift"},
    "sunset":  {"palette": ["#ff2a00", "#ff7a00", "#ff0a6c", "#8f1cff"], "motion": "drift"},
    "ocean":   {"palette": ["#0026ff", "#0096ff", "#00f0d8"], "motion": "wave"},
    "ember":   {"palette": ["#ff1500", "#ff4a00", "#ff8c00"], "motion": "flicker"},
    "neon":    {"palette": ["#ff00c8", "#00e1ff", "#6dff00"], "motion": "drift"},
    "sakura":  {"palette": ["#ff2f8e", "#ff8fc8", "#ff5aa8"], "motion": "breathe"},
    "forest":  {"palette": ["#00ff3c", "#6aff00", "#00b36b"], "motion": "breathe"},
    "calm":    {"palette": ["#2b4dff", "#6a2bff"], "motion": "breathe"},
    "focus":   {"palette": ["#ffb066"], "motion": "still"},
    "night":   {"palette": ["#ff1200"], "motion": "still", "cap": 0.25},
    "rainbow": {"palette": ["#ff0000", "#ffaa00", "#aaff00", "#00ff55", "#00aaff", "#2a00ff", "#ff00aa"], "motion": "drift"},
    "solid":   {"palette": "color", "motion": "still"},  # the colour picked in the panel
}
STYLES = ["pulse", "spectrum", "wave"]
DEFAULTS = {"mood": "aurora", "music": True, "style": "pulse", "brightness": 80, "speed": 50,
            "sensitivity": 60, "ram": True, "fans": True, "strip": True, "sleep": True,
            "color": "#ff6a00", "lag_ms": 80, "sync_offset": 0}
# Numeric settings and their ranges. lag_ms: how long after the monitor tap the
# sound reaches you (measured by `rgb-fx sync`, BT sub excluded); sync_offset:
# a by-ear nudge on top (positive = lights later).
RANGES = {"brightness": (0, 100), "speed": (0, 100), "sensitivity": (0, 100),
          "lag_ms": (0, 600), "sync_offset": (-150, 250)}


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def openrgb_profile():
    try:
        with open(OPENRGB_CONF) as f:
            p = json.load(f)["ProfileManager"]["open_profile"]
        if p.get("enabled") and p.get("name"):
            return str(p["name"])
    except Exception:
        pass
    return "default"


def read_state():
    s = dict(DEFAULTS)
    try:
        with open(STATE) as f:
            s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except Exception:
        pass
    if s["mood"] not in MOODS:
        s["mood"] = DEFAULTS["mood"]
    if s["style"] not in STYLES:
        s["style"] = DEFAULTS["style"]
    if not (isinstance(s["color"], str) and len(s["color"]) == 7 and s["color"][0] == "#"
            and all(c in "0123456789abcdefABCDEF" for c in s["color"][1:])):
        s["color"] = DEFAULTS["color"]
    s["color"] = s["color"].lower()
    for k, (lo, hi) in RANGES.items():
        try:
            s[k] = int(clamp(round(float(s[k])), lo, hi))
        except (TypeError, ValueError):
            s[k] = DEFAULTS[k]
    for k in ("music", "ram", "fans", "strip", "sleep"):
        s[k] = bool(s[k])
    return s


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def theme_palette():
    """The theme's most colorful entries, saturated up so LEDs show them as color."""
    import colorsys
    cols = []
    try:
        with open(THEME) as f:
            for line in f:
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"')
                if len(v) == 7 and v.startswith("#") and ("background" not in k and "foreground" not in k):
                    cols.append(v)
    except Exception:
        pass
    scored = []
    for c in dict.fromkeys(cols):
        r, g, b = (int(c[i:i + 2], 16) / 255 for i in (1, 3, 5))
        h, l, s = colorsys.rgb_to_hls(r, g, b)
        if l > 0.08:
            scored.append((s * min(1, l * 2), h, s))
    scored.sort(reverse=True)
    out = []
    for score, h, s in scored[:4]:
        if score < 0.08 and out:
            break
        r, g, b = colorsys.hsv_to_rgb(h, min(1.0, 0.35 + s), 1.0)
        out.append("#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255)))
    return out or ["#798186"]


def palette_of(mood, state=None):
    p = MOODS[mood]["palette"]
    if p == "color":
        return [(state or read_state())["color"]]
    return theme_palette() if p is None else p


def service_active():
    return subprocess.run(["systemctl", "--user", "is-active", "--quiet", UNIT]).returncode == 0


def cmd_json():
    s = read_state()
    try:
        with open(STATUS) as f:
            st = json.load(f)
        if time.time() - float(st.get("time", 0)) > 5:
            st = None
    except Exception:
        st = None
    on = service_active()
    print(json.dumps({
        "on": on,
        "state": s,
        "moods": [{"name": m, "palette": palette_of(m, s), "motion": MOODS[m]["motion"]} for m in MOODS],
        "styles": STYLES,
        "profile": openrgb_profile(),
        "status": st if on else None,
    }))


def cmd_set(args):
    s = read_state()
    for a in args:
        k, _, v = a.partition("=")
        if k not in DEFAULTS:
            sys.exit(f"rgb-fx: unknown setting {k}")
        if isinstance(DEFAULTS[k], bool):
            s[k] = v.lower() in ("1", "on", "true", "yes") if v.lower() != "toggle" else not s[k]
        elif k in RANGES:
            s[k] = int(clamp(round(float(v)), *RANGES[k]))
        else:
            s[k] = v
    write_json(STATE, s)
    s = read_state()  # validated
    write_json(STATE, s)


def systemctl(*a):
    subprocess.run(["systemctl", "--user", *a], check=False)


def ensure_unit():
    """Install a copy of the unit (a symlinked unit is deleted by `disable`)."""
    import shutil
    src = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "systemd", UNIT)
    dst = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.join(HOME, ".config")), "systemd/user", UNIT)
    try:
        with open(src) as a, open(dst) as b:
            if a.read() == b.read():
                return
    except OSError:
        pass
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.islink(dst):
        os.remove(dst)
    shutil.copyfile(src, dst)
    systemctl("daemon-reload")


def default_sink():
    return subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True).stdout.strip()


def btsub_delay_ms():
    """bt-sub delays the main speakers inside its own sink, after the monitor
    rgb-fx taps; while it's the default output, the lights wait as well."""
    if default_sink() != "bt_sub":
        return 0
    try:
        with open(os.path.join(HOME, ".local/state/bt-sub/delay")) as f:
            return int(round(float(f.read().strip()) * 1000))
    except (OSError, ValueError):
        return 120


def notify(msg):
    subprocess.run(["notify-send", "-a", "Lights", "-i", "preferences-color", "Lights", msg],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def cmd_sync():
    here = os.path.dirname(os.path.realpath(__file__))
    py = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.join(HOME, ".local/share")), "rgb-fx/venv/bin/python")
    sink = default_sink()
    mic = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True).stdout.strip()
    # The webcam mic only delivers audio while the camera streams.
    hook = None
    if shutil_which("webcam-mic"):
        hook = subprocess.Popen(["webcam-mic", "40"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
    results, err = [], ""
    try:
        for _ in range(3):
            r = subprocess.run([py, "-I", os.path.join(here, "rgb_fx_sync.py"), sink, mic, "8"],
                               capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                err = (r.stderr.strip().splitlines() or ["failed"])[-1]
                if "nothing playing" in err:
                    break
                continue
            lag, conf = map(float, r.stdout.split())
            if conf >= 8:
                results.append(lag)
    finally:
        if hook:
            hook.terminate()
    if len(results) < 2 or max(results) - min(results) > 15:
        msg = "Play some music first, then sync again" if "nothing playing" in err else \
            "Couldn't get a steady reading" + (f" ({err})" if err else "") + "; try again with music a bit louder"
        notify(msg)
        sys.exit(f"rgb-fx: sync failed: {msg}")
    lag = sorted(results)[len(results) // 2] - btsub_delay_ms()
    cmd_set([f"lag_ms={lag}"])
    notify(f"Synced: sound reaches you {lag:.0f} ms after the lights hear it")
    print(f"{lag:.0f}")


def shutil_which(name):
    import shutil
    return shutil.which(name)


def main():
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
    elif a[0] == "json":
        cmd_json()
    elif a[0] == "set":
        cmd_set(a[1:])
    elif a[0] == "sync":
        cmd_sync()
    elif a[0] == "on":
        ensure_unit()
        systemctl("enable", "--now", UNIT)
    elif a[0] == "off":
        systemctl("disable", "--now", UNIT)
    elif a[0] == "toggle":
        ensure_unit()
        systemctl("disable" if service_active() else "enable", "--now", UNIT)
    elif a[0] == "_run":
        from rgb_fx_engine import run
        run()
    else:
        sys.exit(f"rgb-fx: unknown command {a[0]}")


if __name__ == "__main__":
    main()
