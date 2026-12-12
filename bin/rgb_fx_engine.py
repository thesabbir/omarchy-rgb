"""The rgb-fx daemon: renders moods and music onto OpenRGB devices at 30 fps.

Every LED gets a place: X along a shared gradient (strip left to right, fans
one after another, RAM bottom to top) and D, its distance from where effects
start (strip centre outwards, round each fan ring, up each stick). A mood is a
palette plus an idle motion; music modulates it. When music goes quiet the
mood fades back in, dimmed, and returns to music within a beat.
"""
import ctypes
import json
import math
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

import numpy as np
from openrgb import OpenRGBClient
from openrgb.utils import RGBColor

from rgb_fx import (MOODS, RUN_DIR, STATE, STATUS, THEME, btsub_delay_ms, clamp, openrgb_profile,
                    palette_of, read_state, write_json)

FPS = 30
RATE = 48000
HOP = RATE // FPS
NFFT = 2048
SPEC_BANDS = 20
TAP = "omarchy_rgb_fx_tap"  # prefix keeps it out of Omarchy's app list
HISTORY = RATE  # up to 1 s of audio kept, for the sync delay

# Sync. The tap hears audio before it is played: the sound reaches you lag_ms
# later (measured by `rgb-fx sync` with the mic, which itself hears ~MIC_MS
# late). The lights have their own path to the eye: half the FFT window
# (21 ms), the tap's buffering (~8), envelope attack (~12), half a frame
# (17) and the USB/SMBus write (~8). The analysis runs on audio delayed by the
# difference, so a kick lights up as you hear it.
MIC_MS = 10
LIGHT_PATH_MS = 66


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def die_with_parent():
    ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


class Audio:
    """Passive tap on the default output's monitor, read on a thread, so a
    suspended sink (silence: no data at all) never stalls the frame loop."""

    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()
        self.buf = np.zeros((NFFT + HISTORY, 2), np.float32)
        self.last = 0.0

    def start(self):
        if self.proc:
            return
        self.proc = subprocess.Popen(
            ["pw-record", "--raw", "--rate", str(RATE), "--channels", "2", "--format", "f32",
             "--latency", "10ms", "-P",
             "{ node.name = %s stream.capture.sink = true node.passive = true media.role = DSP }" % TAP, "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, preexec_fn=die_with_parent)
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()

    def _read(self, proc):
        need = HOP // 4 * 8
        while True:
            chunk = proc.stdout.read(need)
            if not chunk or len(chunk) < need:
                break
            x = np.frombuffer(chunk, np.float32).reshape(-1, 2)
            with self.lock:
                self.buf = np.concatenate((self.buf, x))[-(NFFT + HISTORY):]
                self.last = time.monotonic()

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None
        with self.lock:
            self.buf[:] = 0
            self.last = 0.0

    def snapshot(self, delay=0.0):
        """The NFFT samples that were captured `delay` seconds ago."""
        back = int(clamp(delay, 0, 1) * RATE)
        with self.lock:
            end = len(self.buf) - back
            return self.buf[end - NFFT:end].copy(), self.last + delay


class Analysis:
    """Band levels judged against their own recent mean and spread (so
    loudness and the volume knob don't matter), envelopes, a bass-onset beat
    and a flash that decays after each beat."""

    def __init__(self):
        self.freqs = np.fft.rfftfreq(NFFT, 1 / RATE)
        self.win = np.hanning(NFFT).astype(np.float32)
        edges = 40 * (12000 / 40) ** (np.arange(SPEC_BANDS + 1) / SPEC_BANDS)
        self.lo = np.searchsorted(self.freqs, edges[:-1])
        self.hi = np.maximum(np.searchsorted(self.freqs, edges[1:]), self.lo + 1)
        self.groups = [(35, 140), (140, 2000), (2000, 12000)]
        self.glo = [np.searchsorted(self.freqs, a) for a, _ in self.groups]
        self.ghi = [np.searchsorted(self.freqs, b) for _, b in self.groups]
        n = 3 + SPEC_BANDS + 2
        self.mean = np.zeros(n)
        self.var = np.zeros(n)
        self.primed = False
        self.env = np.zeros(n)
        self.bass_avg = 0.0
        self.last_beat = 0.0
        self.presence = 0.0
        self.beat = False
        self.flash = 0.0

    def update(self, buf, fresh, now, dt, sens):
        mono = buf.mean(axis=1)
        rms_db = 10 * math.log10(float(np.mean(mono ** 2)) + 1e-12)
        playing = fresh and rms_db > -62
        tau = 0.25 if playing else 1.2
        self.presence += ((1.0 if playing else 0.0) - self.presence) * (1 - math.exp(-dt / tau))

        p = np.abs(np.fft.rfft(mono * self.win)) ** 2
        groups = [p[a:b].sum() for a, b in zip(self.glo, self.ghi)]
        spec = [p[a:b].sum() for a, b in zip(self.lo, self.hi)]
        lr = [float(np.mean(buf[-HOP:, c] ** 2)) for c in (0, 1)]
        db = 10 * np.log10(np.concatenate((groups, spec, lr)) + 1e-12)

        if playing:
            # Each band is judged against its own recent level: a running mean
            # and spread (1.5 s), so the lights use their whole range at any
            # volume or mix. A spread floor, set by sensitivity, keeps steady
            # material from being stretched into flicker.
            if not self.primed:
                self.mean, self.var, self.primed = db.copy(), np.full_like(db, 25.0), True
            k = 1 - math.exp(-dt / 1.5)
            self.mean += (db - self.mean) * k
            self.var += ((db - self.mean) ** 2 - self.var) * k
            sd = np.maximum(np.sqrt(self.var), 6.0 - 0.045 * sens)
            norm = np.clip(((db - self.mean) / sd + 1.0) / 2.5, 0, 1) ** 1.5
        else:
            self.primed = False
            norm = np.zeros_like(db)
        norm *= self.presence
        # Quick attack (20 ms), gentle release (180 ms): moves with the music
        # without frame-to-frame shimmer.
        a = 1 - math.exp(-dt / 0.02)
        rel = math.exp(-dt / 0.18)
        self.env = np.where(norm > self.env, self.env + (norm - self.env) * a, norm + (self.env - norm) * rel)

        bass = norm[0]
        self.bass_avg += (bass - self.bass_avg) * (1 - math.exp(-dt / 0.45))
        self.beat = bool(bass - self.bass_avg > 0.18 and bass > 0.45 and now - self.last_beat > 0.22)
        if self.beat:
            self.last_beat = now
            self.flash = 1.0
        else:
            self.flash *= math.exp(-dt / 0.22)

    @property
    def bass(self): return self.env[0]

    @property
    def mid(self): return self.env[1]

    @property
    def high(self): return self.env[2]

    @property
    def spec(self): return self.env[3:3 + SPEC_BANDS]

    @property
    def lr(self): return self.env[3 + SPEC_BANDS:]


def hex_rgb(c):
    return [int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)]


class Layout:
    """LED positions for the devices rgb-fx drives."""

    def __init__(self, client, state):
        self.devices = []  # (device, start, count, kind)
        X, D, K, G, I, M = [], [], [], [], [], []
        kinds = {"strip": [], "fans": [], "ram": []}
        for d in client.devices:
            name = d.name.lower()
            if not d.leds:
                continue
            if "nzxt" in name:
                kinds["fans"].append(d)
            elif int(d.type) == 1:  # DRAM
                kinds["ram"].append(d)
            elif "strip" in name or "robobloq" in name or int(d.type) == 4:
                kinds["strip"].append(d)
        self.found = {k: sum(len(d.leds) for d in v) for k, v in kinds.items()}
        pos = 0
        for kind in ("strip", "fans", "ram"):
            if not state[kind]:
                continue
            for di, d in enumerate(kinds[kind]):
                n = len(d.leds)
                self.devices.append((d, pos, n, kind))
                pos += n
                if kind == "strip":
                    x = np.arange(n) / max(1, n - 1)
                    X += list(x); D += list(np.abs(x - 0.5) * 2); K += [0] * n
                    G += [0] * n; I += list(range(n)); M += [n] * n
                elif kind == "fans":
                    zones = [z for z in d.zones if len(z.leds)] or [d]
                    nz = len(zones)
                    for zi, z in enumerate(zones):
                        m = len(z.leds)
                        k = np.arange(m)
                        X += list((zi + k / m) / nz); D += list(k / m); K += [1] * m
                        G += [zi] * m; I += list(k); M += [m] * m
                else:
                    k = np.arange(n)
                    X += list(k / max(1, n - 1)); D += list(k / max(1, n - 1)); K += [2] * n
                    G += [di] * n; I += list(k); M += [n] * n
        self.n = pos
        self.X, self.D = np.array(X, float), np.array(D, float)
        self.K, self.G = np.array(K, int), np.array(G, int)
        self.I, self.M = np.array(I, float), np.array(M, float)
        self.rng = np.random.default_rng()
        self.noise = self.rng.random(self.n)
        self.noise_target = self.rng.random(self.n)


class Screen:
    """Whether any monitor is lit (Hyprland DPMS), polled on a thread."""

    def __init__(self):
        self.on = True
        threading.Thread(target=self._poll, daemon=True).start()

    def _poll(self):
        while True:
            try:
                r = subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True, text=True, timeout=3)
                mons = json.loads(r.stdout) if r.returncode == 0 else None
                if mons:
                    self.on = any(m.get("dpmsStatus", True) for m in mons)
            except Exception:
                self.on = True  # can't tell: never darken by mistake
            time.sleep(2)


class Engine:
    def __init__(self):
        self.audio = Audio()
        self.an = Analysis()
        self.screen = Screen()
        self.client = None
        self.layout = None
        self.signature = None
        self.state = read_state()
        self.state_mtime = 0.0
        self.theme_mtime = 0.0
        self.profile = openrgb_profile()
        self.palette = None
        self.hue = 0.0
        self.hue_target = 0.0
        self.ripples = []
        self.sent = {}
        self.err = ""
        self.fps = 0.0
        self.stop = False
        self.rgb = None          # last frame, 0..1 floats, for crossfades
        self.glide_until = 0.0   # crossfade window after a change
        self.fade = 0.0          # master fade: in at start, out at stop / screen off
        self.level = None        # brightness, glided
        self.btsub_ms = 0
        self.delay = 0.0
        self.last_rescan = 0.0

    # ---------- OpenRGB ----------
    def connect(self):
        self.client = OpenRGBClient("127.0.0.1", 6742, "rgb-fx")
        # OpenRGB serves the SDK before it has finished detecting devices
        # (USB and SMBus take ~10 s after it starts): wait for a stable list.
        deadline, last = time.monotonic() + 25, None
        while time.monotonic() < deadline and not self.stop:
            sig = self.device_signature()
            if sig and sig == last:
                break
            last = sig
            time.sleep(2)
            self.client.update()
        self.take_over()

    def device_signature(self):
        return tuple((d.name, len(d.leds)) for d in self.client.devices if d is not None)

    def take_over(self):
        self.layout = Layout(self.client, self.state)
        self.signature = self.device_signature()
        self.sent = {}
        self.rgb = np.zeros((self.layout.n, 3))
        self.glide_until = time.monotonic() + 1.0
        for d, *_ in self.layout.devices:
            self.direct(d)
        log("driving:", {k: v for k, v in self.layout.found.items() if self.state[k]})

    def direct(self, d):
        names = [m.name.lower() for m in d.modes]
        if "direct" in names and d.active_mode != names.index("direct"):
            d.set_mode(names.index("direct"))
            self.sent.pop(id(d), None)
            return True
        return False

    def check_devices(self):
        """Re-read OpenRGB: pick up devices it found late or lost, and take
        back any device a profile load switched out of Direct mode."""
        self.client.update()
        if self.needs_rescan():
            return
        if self.device_signature() != self.signature:
            log("device list changed")
            self.take_over()
            return
        for d, *_ in self.layout.devices:
            if self.direct(d):
                log("re-took", d.name)

    def needs_rescan(self):
        """OpenRGB 1.1 never notices hotplug. The strip hangs off the monitor's
        USB hub, so it vanishes whenever the monitor powers off and comes back
        as a new hidraw node, while OpenRGB keeps writing to the dead one. Ask
        it to rescan when it holds a deleted HID handle, or when a strip is
        plugged in that it doesn't list."""
        now = time.monotonic()
        if now - self.last_rescan < 20:
            return False
        why = None
        try:
            pid = subprocess.run(["pgrep", "-xo", "openrgb"], capture_output=True, text=True).stdout.split()
            fd_dir = f"/proc/{pid[0]}/fd" if pid else None
            for fd in os.listdir(fd_dir) if fd_dir else ():
                try:
                    target = os.readlink(f"{fd_dir}/{fd}")
                except OSError:
                    continue
                if target.startswith("/dev/hidraw") and target.endswith("(deleted)"):
                    why = "OpenRGB holds an unplugged device"
                    break
            if not why and self.layout and not self.layout.found["strip"]:
                for h in os.listdir("/sys/class/hidraw"):
                    with open(f"/sys/class/hidraw/{h}/device/uevent") as f:
                        if "ROBOBLOQ" in f.read():
                            why = "strip plugged in but not detected"
                            break
        except OSError:
            return False
        if not why:
            return False
        self.last_rescan = now
        log(f"{why}: asking OpenRGB to rescan")
        with socket.create_connection(("127.0.0.1", 6742), timeout=2) as sk:
            sk.sendall(b"ORGB" + struct.pack("<III", 0, 140, 0))  # REQUEST_RESCAN_DEVICES
        return True

    def release(self):
        if self.client:
            try:
                self.client.load_profile(self.profile)
            except Exception:
                pass

    # ---------- palette ----------
    def sample(self, t):
        P = self.palette
        k = len(P)
        t = np.mod(t, 1.0) * k
        i0 = np.floor(t).astype(int) % k
        f = (t - np.floor(t))[:, None]
        return P[i0] * (1 - f) + P[(i0 + 1) % k] * f

    def load_palette(self):
        self.palette = np.array([hex_rgb(c) for c in palette_of(self.state["mood"], self.state)], float)

    # ---------- idle motions ----------
    def idle(self, t, motion):
        L = self.layout
        X = L.X
        if motion == "still":
            return self.sample(X * 0.5), np.ones(L.n)
        if motion == "breathe":
            b = 0.3 + 0.7 * (0.5 - 0.5 * math.cos(2 * math.pi * t / 7.0))
            return self.sample(X * 0.25 + t / 40), np.full(L.n, b)
        if motion == "wave":
            b = 0.3 + 0.7 * (0.5 + 0.5 * np.sin(2 * math.pi * (X * 1.5 - t / 5)))
            return self.sample(X * 0.5 + t / 30), b
        if motion == "flicker":
            L.noise_target = np.where(L.rng.random(L.n) < 0.12, L.rng.random(L.n), L.noise_target)
            L.noise += (L.noise_target - L.noise) * 0.22
            return self.sample(L.noise * 0.66), 0.45 + 0.55 * L.noise
        return self.sample(X + t / 12), np.ones(L.n)  # drift

    # ---------- music ----------
    def music(self, t, now, style):
        L, A = self.layout, self.an
        K, X, D = L.K, L.X, L.D
        if style == "spectrum":
            nb = SPEC_BANDS - 1
            b = np.zeros(L.n)
            s = A.spec
            strip = K == 0
            pos = D[strip] * nb
            i0 = np.floor(pos).astype(int)
            f = pos - i0
            b[strip] = s[np.minimum(i0, nb)] * (1 - f) + s[np.minimum(i0 + 1, nb)] * f
            col = self.sample(D * 0.7 + t / 40)
            fans = K == 1
            if fans.any():
                v = np.array([A.bass, A.mid, A.high])[L.G[fans] % 3] ** 0.7
                rot = (L.I[fans] + t * 2.0) % L.M[fans]
                b[fans] = np.clip(v * L.M[fans] - rot, 0, 1) * 0.92 + 0.08
                col[fans] = self.sample(L.G[fans] / 3 + L.I[fans] / L.M[fans] * 0.3 + t / 40)
            ram = K == 2
            if ram.any():
                v = A.lr[np.minimum(L.G[ram], 1)] ** 0.7
                b[ram] = np.clip(v * L.M[ram] - L.I[ram], 0, 1) * 0.94 + 0.06
                col[ram] = self.sample(L.I[ram] / L.M[ram] * 0.8 + t / 60)
            return col, b
        if style == "wave":
            if A.beat:
                self.ripples.append((now, len(self.ripples) * 0.37 + t / 20))
            self.ripples = [r for r in self.ripples[-8:] if now - r[0] < 2.0]
            glow = 0.08 + 0.3 * A.mid
            col = self.sample(X * 0.3 + t / 40) * glow
            for t0, c in self.ripples:
                age = now - t0
                amp = np.exp(-((D - age * 1.3) ** 2) / 0.012) * math.exp(-age * 1.6)
                col = col + self.sample(np.full(L.n, c) + X * 0.15) * amp[:, None]
            return np.clip(col, 0, 1), np.ones(L.n)
        # pulse: level follows the bass, each beat adds a flash and steps the colour
        if A.beat:
            self.hue_target += 1 / max(2, len(self.palette))
        self.hue += (self.hue_target - self.hue) * 0.15
        col = self.sample(X * 0.35 + self.hue + t / 60)
        b = np.where(K == 0,
                     0.12 + 0.55 * np.maximum(A.bass, 0.8 * A.mid) + 0.33 * A.flash,
                     0.06 + 0.6 * A.bass + 0.34 * A.flash)
        return col, np.clip(b, 0, 1)

    # ---------- frame ----------
    def frame(self, now, dt):
        s = self.state
        mood = MOODS[s["mood"]]
        sf = 2 ** ((s["speed"] - 50) / 25)
        t = now * sf
        col, b = self.idle(t, mood["motion"])
        rgb = col * b[:, None] ** 2
        if s["music"]:
            buf, last = self.audio.snapshot(self.delay)
            self.an.update(buf, now - last < 0.3, now, dt, s["sensitivity"])
            p = self.an.presence
            if p > 0.001:
                mc, mb = self.music(t, now, s["style"])
                rgb = rgb * (1 - p) * 0.45 + mc * mb[:, None] ** 2 * p
            else:
                rgb = rgb * 0.45
        # Changes (mood, style, devices, start) crossfade instead of jumping.
        if now < self.glide_until:
            rgb = self.rgb + (rgb - self.rgb) * (1 - math.exp(-dt / 0.2))
        self.rgb = rgb
        # Brightness glides; the master fade handles start, stop and screen-off.
        target = (s["brightness"] / 100) ** 2 * mood.get("cap", 1.0)
        self.level = target if self.level is None else self.level + (target - self.level) * (1 - math.exp(-dt / 0.15))
        want = 0.0 if self.stop or (s["sleep"] and not self.screen.on) else 1.0
        self.fade += (want - self.fade) * (1 - math.exp(-dt / (0.15 if want < self.fade else 0.4)))
        if abs(self.fade - want) < 0.002:
            self.fade = want
        out = np.clip(np.rint(rgb * self.level * self.fade * 255), 0, 255).astype(np.uint8)
        self.send(out)

    def send(self, out):
        for d, start, n, _ in self.layout.devices:
            seg = out[start:start + n]
            key = id(d)
            if key in self.sent and np.array_equal(self.sent[key], seg):
                continue
            d.set_colors([RGBColor(int(r), int(g), int(bb)) for r, g, bb in seg], fast=True)
            self.sent[key] = seg

    def reload_state(self, now):
        try:
            m = os.stat(STATE).st_mtime
        except OSError:
            m = 0.0
        if m == self.state_mtime and self.palette is not None:
            return
        self.state_mtime = m
        old = self.state
        self.state = read_state()
        self.load_palette()
        self.update_delay()
        if any(old[k] != self.state[k] for k in ("mood", "style", "music", "color")):
            self.glide_until = now + 1.0
        if self.client and any(old[k] != self.state[k] for k in ("ram", "fans", "strip")):
            # Hand dropped devices back to their profile, keep the rest.
            self.release()
            self.take_over()
        if self.state["music"]:
            self.audio.start()
        else:
            self.audio.stop()

    def update_delay(self):
        s = self.state
        ear = s["lag_ms"] - MIC_MS + self.btsub_ms + s["sync_offset"]
        self.delay = clamp(ear - LIGHT_PATH_MS, 0, 900) / 1000

    def housekeeping(self, now):
        """Every couple of seconds: survive what happens around us."""
        # BT sub on or off changes when the mains play.
        try:
            self.btsub_ms = btsub_delay_ms()
        except Exception:
            self.btsub_ms = 0
        self.update_delay()
        # The audio tap dies if PipeWire restarts: start a new one.
        if self.state["music"] and self.audio.proc and self.audio.proc.poll() is not None:
            log("audio tap exited; restarting it")
            self.audio.proc = None
            self.audio.start()
        # The theme changed under the Theme mood.
        try:
            tm = os.stat(THEME).st_mtime
        except OSError:
            tm = 0.0
        if tm != self.theme_mtime:
            self.theme_mtime = tm
            if self.state["mood"] == "theme":
                self.load_palette()
                self.glide_until = now + 1.0
        # Resend everything now and then: a profile load, a device reset after
        # resume, or the OpenRGB GUI can overwrite colours we think are shown.
        self.sent = {}

    def write_status(self):
        L = self.layout
        write_json(STATUS, {
            "time": time.time(),
            "connected": self.client is not None and L is not None,
            "error": self.err,
            "found": L.found if L else {},
            "fps": round(self.fps, 1),
            "listening": self.audio.proc is not None,
            "presence": round(self.an.presence, 2),
            "screen": self.screen.on,
            "delay_ms": round(self.delay * 1000),
            "btsub_ms": self.btsub_ms,
        })

    def run(self):
        os.makedirs(RUN_DIR, exist_ok=True)
        last_status = last_house = 0.0
        last_devices = time.monotonic()
        stopping_at = None
        while True:
            if self.stop and self.client is None:
                break
            if self.client is None:
                try:
                    self.connect()
                    self.err = ""
                except Exception as e:
                    self.client = self.layout = None
                    self.err = "OpenRGB server not reachable"
                    log("connect failed:", e)
                    self.write_status()
                    for _ in range(30):
                        if self.stop:
                            break
                        time.sleep(0.1)
                    continue
            prev = time.monotonic()
            frames, fps_t = 0, prev
            try:
                while True:
                    now = time.monotonic()
                    dt = max(1e-3, now - prev)
                    prev = now
                    if self.stop:
                        stopping_at = stopping_at or now
                        if self.fade == 0.0 or now - stopping_at > 0.8:
                            break
                    self.reload_state(now)
                    self.frame(now, dt)
                    frames += 1
                    if now - fps_t >= 1.0:
                        self.fps = frames / (now - fps_t)
                        frames, fps_t = 0, now
                    if now - last_status >= 1.0:
                        self.write_status()
                        last_status = now
                    if now - last_house >= 2.0:
                        self.housekeeping(now)
                        last_house = now
                    if now - last_devices >= 5.0:
                        self.check_devices()
                        last_devices = now
                    dark = self.fade == 0.0
                    still = MOODS[self.state["mood"]]["motion"] == "still" and not self.state["music"] \
                        and now >= self.glide_until
                    period = 0.25 if dark or still else 1 / FPS
                    time.sleep(max(0.0, period - (time.monotonic() - now)))
                break  # stopping
            except Exception as e:
                if self.stop:
                    break
                log("lost OpenRGB:", repr(e))
                self.err = "lost OpenRGB connection"
                try:
                    self.client.disconnect()
                except Exception:
                    pass
                self.client = self.layout = None
                time.sleep(2)
        self.audio.stop()
        self.release()
        try:
            os.remove(STATUS)
        except OSError:
            pass


def run():
    eng = Engine()

    def stop(*_):
        eng.stop = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    eng.run()
