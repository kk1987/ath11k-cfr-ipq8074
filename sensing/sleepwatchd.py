#!/usr/bin/env python3
"""sleepwatchd — WiFi presence/activity daemon for ath11k (IPQ8074).

Pure Python stdlib only (runs on OpenWrt python3-light, NO numpy). Periodically
arms ath11k CFR on a chosen peer, drains cfr_capture0 for a short window,
computes an activity metric (avg2ch_cv = moving variance of the 2-chain-averaged
spatial turbulence, CV-normalised), appends one row per cycle to a CSV, and
optionally publishes MQTT state + Home Assistant discovery.

Target a MAINS-POWERED, ALWAYS-ON peer (a mesh node, or a wired-unreachable
always-on IoT device) — a phone in power save will not ACK the sounding frames.

Config: environment variables, or KEY=VALUE lines in /etc/sleepwatch.conf (the
init script sources it; override the path with $SLEEPWATCH_CONF). PEER is
REQUIRED. THR_METRIC and FRAC_GATE are LINK-SPECIFIC — calibrate with the tools
under experiments/ (see ../README.md). The defaults below are only what happened
to work on one test link; they are not universal.

Modes:
  (daemon)            run the periodic loop, log to --csv, publish MQTT if configured
  --replay FILE.bin   decode one capture, print metric stats & exit
"""
import math, os, signal, struct, sys, time   # stdlib only -> runs on python3-light


def _conf(key, default=""):
    """Value from env, else a KEY=VALUE line in $SLEEPWATCH_CONF, else default."""
    if key in os.environ:
        return os.environ[key]
    path = os.environ.get("SLEEPWATCH_CONF", "/etc/sleepwatch.conf")
    try:
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and line.split("=", 1)[0].strip() == key:
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return default


# ---- capture target ----
PHY      = _conf("PHY", "phy0")
NETDEV   = _conf("NETDEV", "phy0-mesh0")       # netdev holding the peer; e.g. phy0-mesh0 / phy0-ap0
PEER     = _conf("PEER", "").lower()           # REQUIRED: MAC of the always-on peer to sound
PERIOD_MS= int(_conf("PERIOD_MS", "10"))       # sounding period (ms, multiple of 10)
PDEV     = "/sys/kernel/debug/ieee80211/%s/ath11k" % PHY
STA      = "/sys/kernel/debug/ieee80211/%s/netdev:%s/stations/%s/cfr_capture" % (PHY, NETDEV, PEER)
RELAY    = "%s/cfr_capture0" % PDEV

# ---- CFR binary layout ----
START_MAGIC, END_MAGIC = 0xDEADBEAF, 0xBEAFDEAD
HDR_LEN, DMA_HDR_LEN = 108, 8
START_LE = struct.pack("<I", START_MAGIC)
TONE_SPACING_MHZ = 0.3125

# ---- detector (matches experiments/gonogo.py avg2ch_cv) ----
SLOTS   = [12, 14, 16, 18, 20, 24, 28, 36, 40, 44, 48, 52]   # 12 subcarriers (ESPectre defaults)
WINDOW  = 100                                                # frames (~1.1 s @ ~92 Hz)
THR_METRIC = float(_conf("THR_METRIC", "0.0024"))   # CALIBRATE: empty-p95 of the metric on YOUR link
FRAC_GATE  = float(_conf("FRAC_GATE", "0.30"))      # active if fraction-of-windows-over-thr > this


def _tone(payload, c, b, grid):
    """14-bit signed (Re,Im) of chain c, bin b. Chain-major, 2 tones / 64-bit word."""
    t = c * grid + b
    off = (t // 2) * 8
    w = struct.unpack_from("<Q", payload, off)[0]
    sh = 0 if (t & 1) == 0 else 32
    im = (w >> sh) & 0x3FFF
    re = (w >> (sh + 14)) & 0x3FFF
    if im >= 8192: im -= 16384
    if re >= 8192: re -= 16384
    return re, im


def _turb_avg2ch_cv(payload, c0, grid, n_chains):
    """One frame -> CV of the 2-chain-averaged amplitude over the 12 slots."""
    amps = []
    for s in SLOTS:
        b = (c0 + (s - 32)) % grid
        re0, im0 = _tone(payload, 0, b, grid)
        if n_chains >= 2:
            re1, im1 = _tone(payload, 1, b, grid)
            a = (math.hypot(re0, im0) + math.hypot(re1, im1)) / 2.0   # amplitude avg
        else:
            a = math.hypot(re0, im0)
        amps.append(a)
    m = sum(amps) / len(amps)
    if m <= 1e-9:
        return 0.0
    var = sum((x - m) ** 2 for x in amps) / len(amps)
    return math.sqrt(var) / m                                          # CV


def decode_turbulence(buf, want_peer=PEER):
    """Byte stream -> list of per-frame turbulence (avg2ch_cv), peer-filtered."""
    out, ts, off, n = [], [], 0, len(buf)
    meta = dict(grid=0, n_chains=0, prim20=0, cf1=0)
    while off + HDR_LEN + 4 <= n:
        if struct.unpack_from("<I", buf, off)[0] != START_MAGIC:
            nx = buf.find(START_LE, off + 1)
            if nx < 0:
                break
            off = nx
            continue
        length = struct.unpack_from("<I", buf, off + 40)[0]
        if not (8 <= length <= 8192) or off + HDR_LEN + length + 4 > n:
            if off + HDR_LEN + length + 4 > n:
                break                                                  # truncated tail
            nx = buf.find(START_LE, off + 4)
            if nx < 0: break
            off = nx; continue
        if struct.unpack_from("<I", buf, off + HDR_LEN + length)[0] != END_MAGIC:
            nx = buf.find(START_LE, off + 4)
            if nx < 0: break
            off = nx; continue
        peer = ":".join("%02x" % x for x in buf[off + 16:off + 22])
        prim20 = struct.unpack_from("<H", buf, off + 26)[0]
        cf1 = struct.unpack_from("<H", buf, off + 28)[0]
        tstamp = struct.unpack_from("<I", buf, off + 36)[0]
        i1 = struct.unpack_from("<H", buf, off + HDR_LEN + 2)[0]
        n_chains = ((i1 >> 9) & 0x7) + 1
        grid = (length - DMA_HDR_LEN) // (4 * n_chains)
        if peer == want_peer and grid > 0:
            c0 = int(round((prim20 - cf1) / TONE_SPACING_MHZ)) % grid
            payload = buf[off + HDR_LEN + DMA_HDR_LEN: off + HDR_LEN + length]
            out.append(_turb_avg2ch_cv(payload, c0, grid, n_chains))
            ts.append(tstamp)
            meta.update(grid=grid, n_chains=n_chains, prim20=prim20, cf1=cf1)
        off += HDR_LEN + length + 4
    return out, ts, meta


def rolling_var(x, w=WINDOW):
    """Population rolling variance, pure Python."""
    n = len(x)
    if n < w:
        return []
    s1 = sum(x[:w]); s2 = sum(v * v for v in x[:w])
    out = [s2 / w - (s1 / w) ** 2]
    for i in range(w, n):
        s1 += x[i] - x[i - w]
        s2 += x[i] * x[i] - x[i - w] * x[i - w]
        out.append(s2 / w - (s1 / w) ** 2)
    return out


def analyse(buf):
    turb, ts, meta = decode_turbulence(buf)
    nrec = len(turb)
    if nrec < WINDOW + 5:
        return dict(n=nrec, fps=0.0, ok=False, med=0.0, p90=0.0, frac=0.0, active=0, **meta)
    mv = rolling_var(turb)
    mv_sorted = sorted(mv)
    med = mv_sorted[len(mv_sorted) // 2]
    p90 = mv_sorted[int(len(mv_sorted) * 0.90)]
    frac = sum(1 for v in mv if v > THR_METRIC) / len(mv)
    dts = [ (ts[i] - ts[i-1]) & 0xFFFFFFFF for i in range(1, len(ts)) ]
    dts = [d for d in dts if 0 < d < 10_000_000]
    fps = (1e6 / (sorted(dts)[len(dts)//2])) if dts else 0.0
    return dict(n=nrec, fps=fps, ok=True, med=med, p90=p90, frac=frac,
                active=int(frac > FRAC_GATE), **meta)


# ---------------- MQTT publish (optional; needs full python3 + paho) ----------------
DEV_ID = _conf("NODE", "sleepwatch")    # HA device / MQTT node id; set NODE per instance
BASE   = "home/%s" % DEV_ID
AVAIL  = BASE + "/availability"
STATE  = BASE + "/state"

class Mqtt:
    """paho wrapper: LWT availability + HA discovery + per-cycle state."""
    def __init__(self, host, port, user, pw):
        import json, paho.mqtt.client as mqtt
        self._json = json
        self.c = mqtt.Client(client_id=DEV_ID)
        if user:
            self.c.username_pw_set(user, pw)
        self.c.will_set(AVAIL, "offline", qos=1, retain=True)
        self.c.on_connect = self._on_connect
        self.c.connect(host, int(port), 30)
        self.c.loop_start()

    def _on_connect(self, c, u, flags, rc):
        c.publish(AVAIL, "online", qos=1, retain=True)
        self._discovery()

    def _discovery(self):
        dev = {"identifiers": [DEV_ID], "name": "WiFi Sensing (ath11k CFR)",
               "manufacturer": "OpenWrt / ath11k CFR", "model": "MX4300 IPQ8074"}
        av = [{"topic": AVAIL}]
        def cfg(comp, obj, p):
            p.update({"device": dev, "availability": av, "state_topic": STATE})
            self.c.publish("homeassistant/%s/%s/%s/config" % (comp, DEV_ID, obj),
                           self._json.dumps(p), qos=1, retain=True)
        cfg("binary_sensor", "occupancy", {
            "name": "Occupancy", "unique_id": DEV_ID + "_occ", "device_class": "occupancy",
            "value_template": "{{ value_json.occupancy }}", "payload_on": "ON", "payload_off": "OFF"})
        cfg("sensor", "activity", {
            "name": "Activity", "unique_id": DEV_ID + "_act", "unit_of_measurement": "%",
            "value_template": "{{ value_json.activity }}", "state_class": "measurement",
            "icon": "mdi:motion-sensor"})
        cfg("sensor", "metric", {
            "name": "CSI metric", "unique_id": DEV_ID + "_metric",
            "value_template": "{{ value_json.metric }}", "state_class": "measurement",
            "entity_category": "diagnostic", "suggested_display_precision": 5})
        cfg("sensor", "fps", {
            "name": "CSI fps", "unique_id": DEV_ID + "_fps", "unit_of_measurement": "Hz",
            "value_template": "{{ value_json.fps }}", "entity_category": "diagnostic"})

    def publish_state(self, r):
        if r.get("active", -1) < 0:          # gap/error -> keep last state, don't flap
            return
        payload = {"occupancy": "ON" if r["active"] == 1 else "OFF",
                   "activity": round(r["frac"] * 100, 1),
                   "metric": round(r["med"], 6), "fps": round(r["fps"], 1),
                   "records": r["n"]}
        self.c.publish(STATE, self._json.dumps(payload), qos=0, retain=True)

    def close(self):
        try:
            self.c.publish(AVAIL, "offline", qos=1, retain=True)
            self.c.loop_stop(); self.c.disconnect()
        except Exception:
            pass


# ---------------- capture (drain loop, proven to stream) ----------------
def _w(path, val):
    with open(path, "w") as f:
        f.write(val)

def disarm():
    try: _w(STA, "0 0 0 0")
    except OSError: pass
    try: _w("%s/enable_cfr" % PDEV, "0")
    except OSError: pass

def arm():
    disarm()                                   # force 0 first (re-arm no-op guard)
    _w("%s/enable_cfr" % PDEV, "1")
    _w(STA, "1 0 %d 0" % PERIOD_MS)            # <enable> <bw> <periodicity> <method>

def capture(dur_s):
    """Drain cfr_capture0 for dur_s seconds; return raw bytes."""
    if not os.path.exists(STA):
        return None                            # peer offline
    arm()
    end = time.time() + dur_s
    chunks = []
    try:
        while time.time() < end and _run:      # _run flips on SIGTERM -> abort promptly
            fd = os.open(RELAY, os.O_RDONLY | os.O_NONBLOCK)
            try:
                while True:
                    b = os.read(fd, 1 << 17)
                    if not b:
                        break
                    chunks.append(b)
            finally:
                os.close(fd)
            time.sleep(0.4)                     # 0.4 s << 3.2 s ring headroom
    finally:
        disarm()
    return b"".join(chunks)


# ---------------- daemon loop ----------------
_run = True
def _stop(*_):
    global _run; _run = False

def daemon(csv_path, period_s, dur_s):
    if not PEER:
        sys.stderr.write("sleepwatchd: PEER is required (set it in the environment or "
                         "/etc/sleepwatch.conf). Aborting.\n")
        sys.exit(2)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    new = not os.path.exists(csv_path)
    f = open(csv_path, "a", buffering=1)
    if new:
        f.write("iso_utc,epoch,n_records,fps,metric_median,metric_p90,frac_active,active\n")
    sys.stderr.write("sleepwatchd: peer=%s period=%ds window=%ds thr=%.4g gate=%.2f -> %s\n"
                     % (PEER, period_s, dur_s, THR_METRIC, FRAC_GATE, csv_path))
    mqtt_host = _conf("MQTT_HOST")
    mq = None
    if mqtt_host:
        try:
            mqtt_port = _conf("MQTT_PORT", "1883")
            mq = Mqtt(mqtt_host, mqtt_port, _conf("MQTT_USER"), _conf("MQTT_PASS"))
            sys.stderr.write("sleepwatchd: MQTT -> %s:%s\n" % (mqtt_host, mqtt_port))
        except Exception as e:
            sys.stderr.write("sleepwatchd: MQTT init failed (%r) — CSV only\n" % e)
    while _run:
        t0 = time.time()
        try:
            buf = capture(dur_s)
            if buf is None:
                r = dict(n=0, fps=0.0, ok=False, med=0.0, p90=0.0, frac=0.0, active=-1)
            else:
                r = analyse(buf)
        except Exception as e:
            sys.stderr.write("cycle error: %r\n" % e)
            r = dict(n=0, fps=0.0, med=0.0, p90=0.0, frac=0.0, active=-2)
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0))
        f.write("%s,%.0f,%d,%.1f,%.6g,%.6g,%.4f,%d\n"
                % (iso, t0, r["n"], r["fps"], r["med"], r["p90"], r["frac"], r["active"]))
        if mq is not None:
            try: mq.publish_state(r)
            except Exception as e: sys.stderr.write("mqtt publish failed: %r\n" % e)
        dt = time.time() - t0
        slept = 0.0
        while _run and slept < period_s - dt:
            time.sleep(min(1.0, period_s - dt - slept))
            slept += 1.0
    if mq is not None:
        mq.close()
    disarm()
    f.close()
    sys.stderr.write("sleepwatchd: stopped, disarmed.\n")


def _argval(name, default=None):
    if name in sys.argv:
        return sys.argv[sys.argv.index(name) + 1]
    return default

def main():
    replay = _argval("--replay")
    if replay:
        buf = open(replay, "rb").read()
        r = analyse(buf)
        print("replay %s" % replay)
        print("  records=%d fps=%.1f grid=%s n_chains=%s prim20=%s cf1=%s"
              % (r["n"], r["fps"], r.get("grid"), r.get("n_chains"), r.get("prim20"), r.get("cf1")))
        print("  metric median=%.6g p90=%.6g  frac>thr(%.4g)=%.4f  active=%d"
              % (r["med"], r["p90"], THR_METRIC, r["frac"], r["active"]))
        return
    csv_path = _argval("--csv", "/root/sleepwatch.csv")
    period_s = int(_argval("--period", "120"))
    dur_s = int(_argval("--dur", "20"))
    daemon(csv_path, period_s, dur_s)


if __name__ == "__main__":
    main()
