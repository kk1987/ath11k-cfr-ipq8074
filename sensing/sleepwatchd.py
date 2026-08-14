#!/usr/bin/env python3
"""sleepwatchd — WiFi presence/activity daemon for ath11k (IPQ8074).

Pure Python stdlib only (runs on OpenWrt python3-light, NO numpy). Arms ath11k
CFR on a chosen peer, reads cfr_capture0, computes an activity metric (avg2ch_cv
= moving variance of the 2-chain-averaged spatial turbulence, CV-normalised),
logs one row per cycle to a CSV, and optionally publishes MQTT state + Home
Assistant discovery.

Occupancy is decided by an ADAPTIVE baseline, not a fixed threshold: a fixed
threshold false-positives whenever the ambient floor rises (HVAC/a fan running
lifts the metric all night). See AdaptiveOccupancy below.

Two capture modes:
  * default  — arm, drain a short window, disarm, every --period seconds.
  * RESIDENT=1 — arm ONCE at a low PERIOD_MS and read the stream continuously,
                 reporting every REPORT_S. Fewer arm/disarm transitions and (at
                 a low rate) fewer total soundings — a hedge against the firmware
                 CFR engine wedging after prolonged continuous use.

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
WINDOW  = int(_conf("WINDOW", "100"))                        # moving-var window (frames)
THR_METRIC = float(_conf("THR_METRIC", "0.0024"))   # bootstrap-only floor (empty-p95 on YOUR link)
FRAC_GATE  = float(_conf("FRAC_GATE", "0.30"))      # frac_active gate (raw diagnostic + bootstrap)

# ---- adaptive baseline (occupancy = metric above the RECENT ambient floor) ----
# A fixed threshold false-positives whenever the ambient metric floor rises — e.g.
# HVAC/a fan running: continuous forced-air motion lifts the floor above THR_METRIC
# and the sensor sticks "occupied" all night. Instead, track a slow percentile of
# recent cycles as the baseline B and gate on metric > B*ACT_MULT, so a person's
# motion still stands out above whatever the current ambient is. Trade-off: a
# strong, steady source (HVAC can be stronger than a person on some links) gets
# absorbed into B, so "occupancy" here means "moving above ambient", not "present".
BASELINE_CYCLES = int(_conf("BASELINE_CYCLES", "45"))    # rolling window (cycles)
BASELINE_MIN    = int(_conf("BASELINE_MIN", "8"))        # until this many, bootstrap on THR_METRIC
BASELINE_PCT    = float(_conf("BASELINE_PCT", "30"))     # percentile of recent cycles = the floor
ACT_MULT        = float(_conf("ACT_MULT", "1.6"))        # active if metric_median > B * this
ON_HITS         = int(_conf("ON_HITS", "2"))             # consecutive cycles to switch on
OFF_HITS        = int(_conf("OFF_HITS", "2"))            # consecutive cycles to switch off

# ---- back-off when CFR yields nothing (peer/link down): stop hammering the ----
# firmware (which floods "CFR capture failed" into the kernel log) and probe
# sparsely until records return.
BACKOFF_AFTER = int(_conf("BACKOFF_AFTER", "3"))   # consecutive 0-record cycles first
BACKOFF_EVERY = int(_conf("BACKOFF_EVERY", "5"))   # then arm only every Nth cycle
BACKOFF_DUR   = int(_conf("BACKOFF_DUR", "2"))     # and only a short probe (s)

# ---- resident mode: arm CFR ONCE at a low periodicity and read the stream, ----
# instead of arming/disarming every cycle. Fewer state transitions AND (at a low
# rate) fewer total soundings — a hedge against the firmware CFR engine wedging
# after prolonged continuous arm/disarm churn (observed after ~2 days; recovered
# only by re-initialising the driver, i.e. a reboot). Set RESIDENT=1.
RESIDENT   = _conf("RESIDENT", "0") == "1"
REPORT_S   = int(_conf("REPORT_S", "30"))          # compute + publish every N s
REARM_S    = int(_conf("REARM_S", "25"))           # re-arm if no records for N s


def _pct(xs, p):
    """Linear-interpolated percentile of a list (pure Python; no numpy on-router)."""
    if not xs:
        return None
    s = sorted(xs)
    k = (len(s) - 1) * p / 100.0
    lo = int(k); hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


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
    return out, ts, meta, off          # off = bytes consumed (carry buf[off:] as the tail)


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


def _metric(turb, ts, meta):
    """Turbulence series -> metric dict (moving-variance median/p90/frac + fps)."""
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

def analyse(buf):
    turb, ts, meta, _ = decode_turbulence(buf)
    return _metric(turb, ts, meta)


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

class AdaptiveOccupancy:
    """Occupancy = metric_median above a rolling ambient floor B, then debounced.
    B is a low percentile of recent cycles, so a steady source (HVAC) is absorbed
    into B while a person's motion still clears B*ACT_MULT. Seeded from the CSV so
    a restart doesn't cold-start into false positives."""
    def __init__(self):
        self.hist = []
        self.occ = 0
        self.run = 0

    def seed(self, csv_path):
        try:
            lines = open(csv_path).read().splitlines()[1:]     # skip header
        except OSError:
            return
        for line in lines[-BASELINE_CYCLES * 3:]:              # extra slack for invalid rows
            p = line.split(",")
            if len(p) >= 8 and p[2] != "0":                    # n_records != 0
                try:
                    self.hist.append(float(p[4]))              # metric_median
                except ValueError:
                    pass
        self.hist = self.hist[-BASELINE_CYCLES:]

    def update(self, r):
        """Override r['active'] with the debounced adaptive decision. Invalid
        cycles hold the current state. Returns the baseline B (or None)."""
        if r.get("active", -1) < 0 or r["n"] <= 0:
            return None
        B = _pct(self.hist, BASELINE_PCT)
        if B is None or len(self.hist) < BASELINE_MIN:
            raw = 1 if r["frac"] > FRAC_GATE else 0            # bootstrap: fixed threshold
        else:
            raw = 1 if r["med"] > B * ACT_MULT else 0
        self.hist.append(r["med"])
        if len(self.hist) > BASELINE_CYCLES:
            self.hist.pop(0)
        if raw != self.occ:
            self.run += 1
            if self.run >= (ON_HITS if self.occ == 0 else OFF_HITS):
                self.occ = raw
                self.run = 0
        else:
            self.run = 0
        r["active"] = self.occ
        return B


def _resident_loop(f, occ, mq):
    """Arm CFR once at PERIOD_MS, read the relay stream, report every REPORT_S."""
    def _arm():
        disarm()
        try:
            _w("%s/enable_cfr" % PDEV, "1")
            _w(STA, "1 0 %d 0" % PERIOD_MS)
        except OSError as e:
            sys.stderr.write("sleepwatchd: arm failed (%r)\n" % e)
    _arm()
    sys.stderr.write("sleepwatchd: RESIDENT arm period=%dms report=%ds window=%d rearm=%ds\n"
                     % (PERIOD_MS, REPORT_S, WINDOW, REARM_S))
    keep = WINDOW + max(300, int(REPORT_S * (1000.0 / max(PERIOD_MS, 1)) * 2))
    fd = None; tail = b""; turb = []; ts = []; last_rec = time.time()
    while _run:
        t0 = time.time(); rep_end = t0 + REPORT_S; new_count = 0
        while _run and time.time() < rep_end:
            if fd is None:
                try:
                    fd = os.open(RELAY, os.O_RDONLY | os.O_NONBLOCK)
                except OSError:
                    time.sleep(0.5); continue
            try:
                chunk = os.read(fd, 1 << 17)
            except OSError:
                chunk = b""
            if chunk:
                b = tail + chunk
                nt, nts, _meta, off = decode_turbulence(b)
                tail = b[off:]
                if len(tail) > 3 * 2168:
                    tail = tail[-4:]                              # runaway guard
                if nt:
                    turb.extend(nt); ts.extend(nts)
                    new_count += len(nt); last_rec = time.time()
            else:
                time.sleep(0.05)
        if len(turb) > keep:
            turb = turb[-keep:]; ts = ts[-keep:]
        if new_count == 0:
            r = dict(n=0, fps=0.0, med=0.0, p90=0.0, frac=0.0, active=-1)
        else:
            r = _metric(turb, ts, dict(grid=0, n_chains=0, prim20=0, cf1=0))
            r["n"] = new_count                                   # records THIS report, not buffer
        occ.update(r)
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0))
        f.write("%s,%.0f,%d,%.1f,%.6g,%.6g,%.4f,%d\n"
                % (iso, t0, r["n"], r["fps"], r["med"], r["p90"], r["frac"], r["active"]))
        if mq is not None:
            try: mq.publish_state(r)
            except Exception as e: sys.stderr.write("mqtt publish failed: %r\n" % e)
        if time.time() - last_rec > REARM_S:
            sys.stderr.write("sleepwatchd: no records for %ds — re-arming\n" % REARM_S)
            if fd is not None:
                try: os.close(fd)
                except OSError: pass
                fd = None
            _arm(); tail = b""; last_rec = time.time()
    if fd is not None:
        try: os.close(fd)
        except OSError: pass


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
    sys.stderr.write("sleepwatchd: peer=%s period=%ds window=%ds -> %s\n"
                     % (PEER, period_s, dur_s, csv_path))
    occ = AdaptiveOccupancy()
    occ.seed(csv_path)
    sys.stderr.write("sleepwatchd: adaptive baseline cycles=%d pct=%g mult=%g (seeded %d), debounce %d/%d\n"
                     % (BASELINE_CYCLES, BASELINE_PCT, ACT_MULT, len(occ.hist), ON_HITS, OFF_HITS))
    mqtt_host = _conf("MQTT_HOST")
    mq = None
    if mqtt_host:
        try:
            mqtt_port = _conf("MQTT_PORT", "1883")
            mq = Mqtt(mqtt_host, mqtt_port, _conf("MQTT_USER"), _conf("MQTT_PASS"))
            sys.stderr.write("sleepwatchd: MQTT -> %s:%s\n" % (mqtt_host, mqtt_port))
        except Exception as e:
            sys.stderr.write("sleepwatchd: MQTT init failed (%r) — CSV only\n" % e)
    if RESIDENT:
        _resident_loop(f, occ, mq)
    zero_streak = 0
    cyc = 0
    while _run and not RESIDENT:
        t0 = time.time()
        cyc += 1
        backed_off = zero_streak >= BACKOFF_AFTER
        if backed_off and (cyc % BACKOFF_EVERY) != 0:
            r = dict(n=0, fps=0.0, med=0.0, p90=0.0, frac=0.0, active=-1)   # skip: no arm, no spam
        else:
            try:
                buf = capture(BACKOFF_DUR if backed_off else dur_s)
                if buf is None:
                    r = dict(n=0, fps=0.0, ok=False, med=0.0, p90=0.0, frac=0.0, active=-1)
                else:
                    r = analyse(buf)
            except Exception as e:
                sys.stderr.write("cycle error: %r\n" % e)
                r = dict(n=0, fps=0.0, med=0.0, p90=0.0, frac=0.0, active=-2)
            if r["n"] == 0:
                zero_streak += 1
                if zero_streak == BACKOFF_AFTER:
                    sys.stderr.write("sleepwatchd: no CFR records — backing off "
                                     "(%ds probe every %d cycles) until the link recovers\n"
                                     % (BACKOFF_DUR, BACKOFF_EVERY))
            else:
                if zero_streak >= BACKOFF_AFTER:
                    sys.stderr.write("sleepwatchd: CFR records back after %d empty cycles\n" % zero_streak)
                zero_streak = 0
        occ.update(r)                              # override r['active'] with adaptive decision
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
