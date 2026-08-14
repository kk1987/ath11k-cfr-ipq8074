# sensing/ — a working WiFi presence sensor from ath11k CFR

A small, self-contained example that turns the CFR capture from this repo into a
**presence/activity sensor with Home Assistant integration** — no extra hardware,
running on the router itself.

```
CFR sounding (ath11k)  ->  sleepwatchd (router, pure python3)  ->  MQTT  ->  Home Assistant
                            per cycle: arm, capture ~20 s,               binary_sensor.occupancy
                            compute activity metric, publish             sensor.activity (%)
```

It is deliberately simple and honest about its limits: it detects **whole-room
activity** ("is anyone moving") on one link, after per-link calibration. It does
not localise, count people, or resolve sub-second motion. See
[`../docs/findings.md`](../docs/findings.md) for what actually works and why.

The detector is the `avg2ch_cv` metric: the moving variance (100-frame window) of
the per-frame spatial turbulence, computed on the **average of the two RX chains'
amplitudes** and **CV-normalised**. Both of those are load-bearing on a noisy
link — single-chain does not work (findings §3). The whole thing is pure Python
stdlib, so it runs on `python3-light`; only the optional MQTT publisher needs
`paho`.

Occupancy is not a fixed threshold on that metric — it is an **adaptive baseline**:
a cycle counts as occupied when the metric exceeds a multiple of a rolling low
percentile of recent cycles, so a steady source (HVAC, a fan) gets absorbed into
the baseline instead of sticking the sensor "occupied" all night. For a long-lived
sensor prefer **`RESIDENT=1`**, which arms CFR once at a low sounding rate and reads
the stream continuously rather than churning arm/disarm every cycle. Both of these,
and why they matter, are in [findings §9](../docs/findings.md) — including the
important operational catch: the CFR firmware engine can wedge after a couple of
days and only a reboot clears it, so run a watchdog.

## Files

| file | what |
|------|------|
| `sleepwatchd.py` | the daemon: arm CFR, capture, compute metric, CSV + MQTT/HA. `--replay <bin>` decodes a file for testing. |
| `sleepwatch.conf.example` | config template — peer, thresholds, MQTT broker. |
| `files/etc/init.d/sleepwatch` | procd service (respawn, disarm-on-stop). |
| `sleepwake_report.py` | offline: read the CSV, print sleep/wake times, plot the night (needs numpy/matplotlib). |
| `experiments/` | the go/no-go test that calibrates `THR_METRIC` and validates the detector on your link — **run this first.** |

## Install (OpenWrt)

```sh
# 1. Deps. paho needs a FULL python3 — python3-light omits logging/urllib and
#    paho fails to import. Install the full interpreter.
apk add python3 python3-paho-mqtt          # (opkg on older OpenWrt)

# 2. Program + service.
mkdir -p /usr/lib/sleepwatch
cp sleepwatchd.py /usr/lib/sleepwatch/
cp files/etc/init.d/sleepwatch /etc/init.d/sleepwatch
chmod +x /etc/init.d/sleepwatch

# 3. Config. Calibrate THR_METRIC first (see experiments/), then:
cp sleepwatch.conf.example /etc/sleepwatch.conf
chmod 600 /etc/sleepwatch.conf             # it holds the MQTT password
vi /etc/sleepwatch.conf                     # set PEER, THR_METRIC, MQTT_*

# 4. Go.
/etc/init.d/sleepwatch enable
/etc/init.d/sleepwatch start
logread -e sleepwatch                       # startup line + any errors
```

The daemon logs one CSV row per cycle to `/var/log/sleepwatch.csv` regardless of
MQTT, so you can validate it before wiring Home Assistant.

## Home Assistant

Point `MQTT_HOST` at any MQTT broker (e.g. Mosquitto — it runs fine natively on
OpenWrt via `apk add mosquitto-ssl`, or as a container). With the MQTT
integration enabled in Home Assistant, the daemon's retained discovery messages
make a **WiFi Sensing** device appear automatically with four entities:

- `binary_sensor` **Occupancy** — on when active, off when still.
- `sensor` **Activity** — 0–100 % (fraction of the capture window with motion).
- `sensor` **CSI metric** / **CSI fps** — diagnostics.

No YAML needed. From there, HA History/Logbook records the occupancy flips, and
you can build automations (lights on activity, an "everyone asleep" scene from a
long OFF, a morning routine from the first ON, etc.).

> Use the broker's **IP** in `MQTT_HOST`, not an mDNS name. If the daemon runs on
> the same box as the broker but inside a container, use the host's LAN IP, not
> `127.0.0.1`.

## Calibration is not optional

`THR_METRIC` is the empty-baseline p95 of the metric **on your link** and will be
wrong out of the box. Run [`experiments/`](experiments/) to measure it and to
confirm the detector actually separates motion from stillness on your geometry
before you rely on it.

## Credit

The detector design is inspired by [ESPectre](https://github.com/francescopace/espectre)
(GPL-3.0), an ESP32-CSI presence sensor for Home Assistant — a much easier
starting point if you don't need to touch your router. This is GPL-3.0.
