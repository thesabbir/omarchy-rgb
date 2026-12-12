"""Measure how far the sound you hear trails the audio rgb-fx listens to.

No test signal: while music plays, one 4-channel capture stream records the
default output's monitor (what rgb-fx analyses) and the microphone together,
sample-aligned in the same PipeWire graph. GCC-PHAT between the two gives the
acoustic lag: EQ, USB buffers, the speaker's own DSP, the BT sub delay, air.

usage: rgb_fx_sync.py SINK_NODE MIC_NODE [SECONDS]
prints: LAG_MS CONFIDENCE   (confidence: peak over the correlation's noise)
"""
import subprocess
import sys
import time

import numpy as np

sink, mic = sys.argv[1], sys.argv[2]
secs = float(sys.argv[3]) if len(sys.argv) > 3 else 8.0
RATE = 48000
TAP = "omarchy_rgb_fx_sync"
MAX_LAG = 0.6

rec = subprocess.Popen(
    ["pw-record", "--raw", "--rate", str(RATE), "--channels", "4", "--channel-map", "FL,FR,RL,RR",
     "--format", "f32", "--latency", "20ms",
     "-P", "{ node.name = %s node.autoconnect = false node.passive = true media.role = DSP }" % TAP, "-"],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

links = [(f"{sink}:monitor_FL", f"{TAP}:input_FL"), (f"{sink}:monitor_FR", f"{TAP}:input_FR")]
mic_ports = [l.split(":", 1)[1] for l in subprocess.run(["pw-link", "-o"], capture_output=True, text=True).stdout.split()
             if l.startswith(mic + ":capture_")]
if not mic_ports:
    sys.exit(f"no capture ports on {mic}")
links += [(f"{mic}:{mic_ports[0]}", f"{TAP}:input_RL"), (f"{mic}:{mic_ports[-1]}", f"{TAP}:input_RR")]
def linked():
    out = subprocess.run(["pw-link", "-l"], capture_output=True, text=True).stdout
    return all(f"{b}\n  |<- {a}" in out for a, b in links)


for _ in range(50):
    for a, b in links:
        subprocess.run(["pw-link", a, b], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if linked():
        break
    time.sleep(0.1)
else:
    rec.terminate()
    sys.exit("could not link the monitor and the mic")

time.sleep(0.4)  # let links settle; drop what came before
need = int(RATE * (secs + 0.5)) * 16
data = b""
while len(data) < need:
    chunk = rec.stdout.read(need - len(data))
    if not chunk:
        break
    data += chunk
rec.terminate()
x = np.frombuffer(data[: len(data) // 16 * 16], np.float32).reshape(-1, 4)[RATE // 2:]
if len(x) < RATE * 3:
    sys.exit("capture too short")
ref = x[:, 0] + x[:, 1]
mic_sig = x[:, 2] + x[:, 3]
if np.sqrt(np.mean(ref ** 2)) < 1e-4:
    sys.exit("nothing playing")
if np.sqrt(np.mean(mic_sig ** 2)) < 1e-5:
    sys.exit("mic is silent")


def band(sig, lo=300, hi=6000):
    """Band-limit to where both the speaker and a webcam mic are trustworthy."""
    n = len(sig)
    f = np.fft.rfftfreq(2 * n, 1 / RATE)
    S = np.fft.rfft(sig, 2 * n)
    S[(f < lo) | (f > hi)] = 0
    return S


A, B = band(ref), band(mic_sig)
R = B * np.conj(A)
R /= np.abs(R) + 1e-12  # PHAT weighting: sharp peak, robust to the room
cc = np.fft.irfft(R)
lags = np.arange(0, int(MAX_LAG * RATE))
seg = np.abs(cc[lags])
i = int(np.argmax(seg))
noise = np.median(seg) + 1e-12
print(f"{lags[i] / RATE * 1000:.1f} {seg[i] / noise:.1f}")
