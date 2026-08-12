# go/no-go: can CFR separate motion from an empty room on *your* link?

Before trusting the presence daemon, run this. It answers the only question that
matters — **does the activity metric actually track a person moving, or is it
just measuring the measurement noise?** — and it hands you the `THR_METRIC`
value to put in your config. The reasoning behind it is in
[`../../docs/findings.md`](../../docs/findings.md).

Why bother: CFR on this hardware carries a large per-capture amplitude noise
floor that is **independent of SNR** (see findings). So "there is signal" is not
enough; you have to measure whether the *motion* signal clears that floor **on
your specific link**. The answer is link-specific — a strong short line-of-sight
peer behaves very differently from a weak through-wall one.

## Prerequisites

- The router runs a CFR-capable build (see [`../../docs/backport-howto.md`](../../docs/backport-howto.md)).
- On your workstation: `python3` with `numpy` and (optionally) `matplotlib`.
- Pick a **mains-powered, always-on peer** to sound (a mesh node, or a
  wired-unreachable always-on device). A phone in power save will not ACK the
  sounding frames and you will get almost no records.

Set the target once:

```sh
export ROUTER=root@<router-ip>
export PEER=<peer-mac>            # the always-on station above
# export NETDEV=phy0-mesh0        # netdev holding the peer; phy0-ap0 for an AP client
```

`capture_cfr.sh` needs no python on the router — it drives it over ssh and
drains `cfr_capture0` with a BusyBox loop, always disarming on exit.

## Protocol

Capture two labelled 3-minute windows, plus a control:

```sh
# 1. ACTIVE: someone moving normally through the space for the whole capture.
bash capture_cfr.sh active 180

# 2. EMPTY: nobody moving in the sensing volume (e.g. everyone asleep and still).
bash capture_cfr.sh empty 180

# 3. CONTROL: a second EMPTY window, ~15+ min after the first, still nobody moving.
bash capture_cfr.sh empty2 180
```

The control matters. The channel drifts slowly on its own; empty-vs-empty tells
you the **drift floor**, so you can tell a real motion signal from two recordings
that merely differ because time passed.

## Verdict

```sh
python3 gonogo.py --empty data/cfr-empty-*.bin --active data/cfr-active-*.bin
# and check the control gives NO separation:
python3 gonogo.py --empty data/cfr-empty-*.bin --active data/cfr-empty2-*.bin
```

For each variant (chain0, chain1, and the **2-chain amplitude average**, both
raw and CV-normalised) it prints **d′ + ROC-AUC** plus noise-floor diagnostics,
and writes a plot. The verdict is anchored on the CV variant (immune to the AGC
global step).

| ROC-AUC (active vs empty) | verdict | action |
|---|---|---|
| **≥ 0.80** | ✅ GO | motion is separable — use the winning variant; put its `THR_METRIC` (empty p95) in the config |
| 0.65–0.80 | ⚠️ marginal | weak — try the 2-chain average, a low-pass, per-M-frame averaging, or a closer/stronger peer |
| < 0.65 | ❌ no-go | the noise floor dominates on this link — change peer/geometry, or use an ESP32-CSI approach instead |

Sanity check: the **empty-vs-empty2** AUC should be near 0.5 (well below the
active-vs-empty number). If empty-vs-empty is also high, you are measuring drift,
not motion — collect more/steadier baselines.

Scale does not matter here: d′/AUC are scale-invariant, so a wrong global
amplitude scale can neither fake nor hide separability.

## Finding the noise source (optional)

If the result is marginal, check whether the noise floor is intrinsic to the
capture path. Sound a device **right next to the router** (RSSI ≈ −40 dBm) and
look at the per-tone frame-to-frame relative std the tool prints:

```sh
PEER=<close-device-mac> NETDEV=phy0-ap0 bash capture_cfr.sh nearprobe 60
python3 gonogo.py --active data/cfr-nearprobe-*.bin      # read the NOISE FLOOR line
```

- Still ~0.40 → the noise is intrinsic to the capture path, not the link; a
  closer peer won't help, and motion only surfaces after temporal smoothing.
- Drops to ~0.05 → the noise came from a weak link; a stronger/closer peer helps
  a lot, at the cost of a smaller coverage area.

## Files

- `capture_cfr.sh` — drives the router over ssh: arm → drain → disarm → pull.
  Args `<label> [seconds]`; env `ROUTER PEER PHY NETDEV PERIOD`.
- `gonogo.py` — reuses `../../tools/ath11k_cfr_parse.py`; d′ + ROC-AUC + noise
  diagnostics + plot.
- `data/` — captures and plots land here (git-ignored).
