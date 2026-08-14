# Is ath11k CFR actually usable for WiFi presence sensing?

An honest methodology and results writeup for CFR/CSI capture on Qualcomm IPQ8074 (ath11k, OpenWrt) used as a whole-home presence detector.

**Verdict: yes — but only with two-chain amplitude averaging, and only for whole-session presence.** On a deep-NLOS link (~-83 dBm, spanning two floors) the detector separates "someone is moving in the house" from "empty house" with ROC-AUC 0.986–0.998, ~94% detection at <1% false-positive rate. The single-chain pipeline that the original design assumed would work does **not** work — it is dominated by a measurement noise floor and can even invert.

Everything below is measured on one real link. Absolute values are link-specific; treat them as calibration targets, not constants.

---

## 1. Why this needed a decisive experiment first

The obvious failure mode of any CSI sensing project is to build the whole pipeline, watch a number wiggle, and declare success — when the number is wiggling because of the capture path, not because of the room.

That risk was concrete here. Before any detector code was written, per-tone statistics on a 10-second capture (805 records, i.e. ~80 records/s sustained) showed:

| quantity | measured |
|---|---|
| per-tone frame-to-frame relative std of \|H\| | **0.37–0.46**, and **uncorrelated with that tone's SNR** (a strong tone with \|H\|≈3100 against a noise floor of ~168 should have shown ~5%; it showed 39%) |
| per-tone amplitude lag-1 autocorrelation | **≈ 0** (typically +0.03) |
| correlation \|ρ\| of the whole 52-tone complex vector between frames | 0.60 at lag 1 (12 ms), 0.67 at lag 50 (620 ms) — **it does not decay with lag** |

A random component that does not decay with lag is not channel dynamics. So the go/no-go question was posed explicitly: *does the detector metric track presence, or does it track the capture path?*

## 2. Methodology

**Capture.** CFR sounding armed via debugfs (`enable_cfr` on the pdev, then `stations/<peer-mac>/cfr_capture` with `"1 <bw> <periodicity_ms> <method>"`), method 0 = QoS-NULL solicitation, CSI extracted from the legacy ACK's L-LTF. `periodicity_ms=10`, which yields **~92 Hz median inter-record rate (~80 records/s sustained after dropped frames)** in practice. That is the rate convention used throughout this document: the median instantaneous rate is ~92 Hz, and once dropped frames are accounted for the sustained throughput is ~80 records/s.

The sounding target is a **mains-powered mesh peer** (another AP), not a phone. This matters more than any algorithm choice: a mains-powered peer never enters powersave and always ACKs immediately, so no keep-alive traffic is needed, and both ends of the link are stationary — all variance comes from the environment. The same capture file showed a phone peer at 100 ms periodicity delivering only 2.4 Hz of usable frames, and a phone also walks around and pollutes the measurement.

**Three labelled sessions, 3 minutes each:**

1. `active` — one person moving normally through the ground-floor common areas and up and down the stairs.
2. `empty1` — house quiet late at night, everyone asleep and still.
3. `empty2` — same condition, ~15 minutes later.

Session 3 is the point of the design. Comparing *empty vs empty at a different time* gives the **null floor**: how much separation the metric produces from clock drift, thermal drift, and slow environmental change alone. Without it, an impressive empty-vs-active AUC proves nothing, because any two recordings taken at different times differ somewhat.

**The metric** (identical to the detector that will run in production):

```
per frame:   turbulence = spatial std of |H| over 12 selected subcarrier slots
             (optionally / spatial mean  →  CV normalisation)
per window:  MVS metric = moving variance of turbulence, window = 100 frames
```

**Judgement criteria, fixed before running:**

| ROC-AUC | verdict |
|---|---|
| ≥ 0.80 | GO |
| 0.65–0.80 | marginal — try chain averaging, low-pass, per-M-frame averaging, or a closer peer |
| < 0.65 | NO-GO — metric does not track presence |

d′ ≳ 1 corresponds roughly to AUC ≳ 0.8; the analysis script reports both. Note that **d′ and AUC are scale-invariant**, so the software "scale lock" constant (the divisor that maps 14-bit I/Q into an int8 range) cannot manufacture or hide separation. Practical operating point: threshold fixed at the empty session's p95, then measure the exceedance rate on the held-out empty session (false positives) and on the active session (detections).

## 3. The key finding: a ~40% amplitude random component that is independent of SNR

Each capture carries a per-frame amplitude random component of about **40% relative std, per tone**, and it does not care about link quality:

- ~0.40 at **-83 dBm** (the deep-NLOS mesh link, 10 ms sounding interval)
- ~0.37 at **-79 dBm** on a different peer sampled at **400 ms** intervals, in the same file
- still ~0.40 on a control capture against a **mains-powered device sitting next to the router at ≈-40 dBm**

Independent of SNR, independent of RSSI, independent of sampling interval, and with no lag decay. Whatever its origin — candidates include the single-shot L-LTF estimate on a legacy ACK, per-dump firmware scaling, or the DBR upload path — **it is inherent to this capture path, and moving to a closer or stronger peer does not remove it.** I have not isolated the cause and am not going to guess further.

The consequence is quantitative. Measured spatial CV of a single chain is 0.513 / 0.575 (chain 0 / chain 1). Removing the ~0.40 noise contribution in quadrature leaves `sqrt(0.51² − 0.40²) ≈ 0.32` of real channel shape — i.e. **roughly 60% of single-chain spatial variance is measurement noise, not the environment.** Since the detector metric is the *temporal* variance of that spatial statistic, and this noise is white, it lands directly as a variance floor.

This also explains two things that were previously unexplained: the near-zero lag-1 autocorrelation of the turbulence series, and its strong negative skew — both are signatures of white-noise-dominated data pushed through a `std()`.

Practical corollary: an unlabelled capture whose metric "looks alive" tells you nothing. Baseline moving-variance medians and auto-thresholds computed from an idle house were, before this experiment, mostly measuring the noise floor.

## 4. What makes it work anyway

Two changes, both cheap, both discovered by running all six variants side by side rather than by reasoning:

**(a) Average the two chains' AMPLITUDES.** The IPQ8074 radio here is 2×2. The ~40% component is independent per chain, so averaging the per-slot magnitudes cancels ~√2 of it and lets the correlated motion component surface.

It must be **amplitude averaging, not complex averaging** — the two chains' phases are uncorrelated, so summing complex values partially cancels the signal itself:

```
amp = ( sqrt(re0² + im0²) + sqrt(re1² + im1²) ) / 2
```

This is done in the format adapter (the averaged amplitude is written as `I = amp/k, Q = 0`, since the segmentation stage only ever computes `sqrt(I²+Q²)`), so the detector code stays untouched.

**(b) CV-normalise.** Use `std/mean` of the per-frame amplitudes rather than raw `std`. This removes slow global amplitude drift, which is exactly the confound that a several-minute empty session accumulates, and it is immune to a global AGC step.

The cost is dimensional: the CV metric lives around 1e-3 rather than the 0–10 range the upstream detector's UI assumes, so any threshold slider/entity has to be rescaled (e.g. 0–0.05, step 0.0005). The adaptive threshold (p95 × 1.1) adapts fine and never hits the detector's `[1e-6, 10.0]` clamp.

## 5. Results

Detector metric = moving variance (window 100) of per-frame spatial turbulence over 12 slots.

| variant | empty ↔ active AUC |
|---|---|
| chain 0, CV | **0.037** — inverted (empty scores *higher* than active) |
| chain 1, CV | **0.055** — inverted |
| 2-chain amplitude average, raw std | 0.895 |
| **2-chain amplitude average, CV** | **0.986** (0.986–0.998 across the two empty sessions) |

Null floor and operating point for the winning variant:

| measurement | value |
|---|---|
| empty ↔ empty (two sessions, ~15 minutes apart) | **AUC 0.364** |
| empty ↔ active | **AUC 0.986–0.998** |
| exceedance of the fixed empty-p95 threshold, held-out empty session | **0.7%** (≈ zero false positives) |
| exceedance of the same threshold, active session | **93.9%** |
| motion signal vs. drift floor | ≈ **3.6×** |

Read the single-chain rows carefully: **the single-chain detector does not merely underperform, it points the wrong way.** An implementation that picked one chain — as the original design did, choosing the chain with the larger median \|H\| — would have shipped a detector that reports motion when the house is empty. "Larger amplitude" is not "better SNR"; the useful selection criterion is the *lower baseline moving variance*, and the better answer is to not select at all and average both.

An AUC of 0.364 on the null pair is below chance (0.5), meaning the slow drift between two empty sessions pushes the metric in the *opposite* direction from motion. Its distance from chance (0.136) is small next to the 0.486+ of the real comparison, which is what "the floor is low enough" means here.

## 6. Notes from the same experiments

**AGC can step during motion — drop those frames, don't reset.** In a 10-second static capture `agc_gain` was constant (62 on both active chains), which had been read as "the hardware is effectively gain-locked". That is not safe: a person crossing the first Fresnel zone of a -83 dBm link routinely causes 5–10 dB fades, and AGC can step *precisely at the moment you are trying to detect*. In the labelled captures, AGC steps affected **<0.5% of frames**.

The original design's response — `detector.reset()` on an AGC change — is the wrong action: it clears the 100-frame window and blinds the detector for over a second, exactly when motion is happening. The correct action, until the physical dB-per-LSB of `agc_gain` is measured, is to **mark the affected frames untrusted and drop them**. Once the scale factor is known, compensate with `amp × 10^((g_ref − g)·s/20)` instead. The CV variant is largely immune to a global step anyway.

**Phase is unavailable on this driver, and the pipeline does not need it.** In every record examined, `chain_phase[]` is `0xffff` (the phase TLV is not reported for the default capture method), and `cfo_measurement` and `rx_start_ts` are always 0 — the driver parses CFO but never writes it into the metadata. This closes off phase-based methods on this driver as-is. It costs the amplitude-only pipeline nothing: no unwrapping, no CFO/STO correction, no cross-antenna phase alignment. (A capture method exists that returns a phase TLV; it was not used or evaluated.)

**A neural detector trained on ESP32 CSI does not transfer.** Running the upstream ML detector's real weights and feature extractor over ath11k data (705 feature vectors, 9 features): a linear rescaling of the amplitude constant pulls 7 of the 9 features back to their training means (|z| ≤ 0.54). Two do not move, because they are **zero-order homogeneous** — invariant to any amplitude scaling:

- `turb_skewness`: measured **-1.11** vs. training **+0.433** (z = -1.61). ESP32 turbulence is right-skewed; ath11k turbulence is strongly left-skewed.
- `turb_autocorr` (lag 1): measured **0.039** vs. training **0.394** (z = -1.14).

The clean, damning evidence is not the z-scores (training-set label mix vs. an unlabelled capture is not a fair comparison) but this: over the *same data*, changing only the arbitrary scale constant `k` between 64 / 109 / 198 swung the model's median output **8.06 → 0.86 → 1.97** and its motion-call rate **68% → 0% → 8%**. The output is governed by a constant we picked, not by the scene. The model's selling point — "no calibration needed" — is exactly what fails here. Retraining on ath11k data is the path forward; rescaling the feature scaler is not.

## 7. Honest boundaries

- **What is proven:** whole-session presence — *was anyone active during these 3 minutes, or was the house empty*. That is the use case this was built for, and it is the only claim the experiment supports.
- **Not tested:** within-session temporal resolution. The experiment compares whole sessions; it does not establish how quickly the detector reacts to someone stopping or starting, nor how it behaves during long still periods inside an occupied session.
- **Not tested:** multi-person counting, localisation, activity classification, sleep/wake staging.
- **Coverage is geometry, not a setting.** The sensing region is the link's first Fresnel zone. This link is deep NLOS across two floors, so sensitivity is diffuse and uneven, and "walk the straight line between the nodes" is not meaningful. On my test link, moving through the ground-floor common areas and the stairwell is what registers; where *your* coverage actually is has to be measured by a room-by-room sweep, not assumed.
- **Every number here is link-specific.** AUC, false-positive rate, and thresholds all depend on the link, the geometry, and the building. On my test link the winning threshold was the empty-session p95 — calibrate yours on site, with the house empty, and re-calibrate when anything about the link changes.
- **Calibration requires an empty (or fully still) house.** This is inherited from the underlying detector design, not introduced here.
- One link, one home, three sessions, one person. No cross-home or cross-hardware validation.

## 8. Reproducing this

The whole go/no-go costs about ten minutes of scripting plus two nights of waiting for a quiet house:

1. Capture `active` (someone moving normally), 3 minutes.
2. Capture `empty1` and `empty2` at different times, 3 minutes each.
3. Compute the metric for all six variants (chain 0 / chain 1 / 2-chain average × raw / CV) and print d′ + ROC-AUC for empty↔active *and* for empty↔empty.
4. Judge against thresholds you wrote down before you looked.
5. Optional control: capture 60 s against a mains-powered device sitting next to the router (≈-40 dBm) and check whether the per-tone relative std is still ~0.40. If it is, the noise is inherent to the capture path and a closer peer will not save you.

If you take one thing from this document: **run step 3 with the empty↔empty pair included.** Without it, the noise floor described in §3 will happily produce a plausible-looking detector that measures nothing.

## 9. Operational findings from running it continuously

The go/no-go answers "can this work". Running the daemon (`../sensing/`) as a live sensor for days surfaced three more things that matter more than the AUC:

- **The CFR firmware engine can wedge after prolonged use — and only a reboot clears it.** After ~2 days of the daemon arming/disarming CFR every cycle, capture started failing for *every* peer: `ath11k: CFR capture failed for the peer` flooding the kernel log, zero records, on a fresh −53 dBm peer with `tx failed`≈0. It was **not** the link (a pristine peer failed too), **not** the DBR ring (a spectral scan on the same ring produced data fine), and **`wifi reload` did not fix it** (that reconfigures the interface but does not re-download firmware). A full driver re-init — a reboot, or an `ath11k_ahb` unbind/rebind — was required. If you run this long-term, expect to need periodic resets, and build in a watchdog. Two hedges are in the daemon: it backs off (stops hammering the firmware) when records stop, and `RESIDENT=1` arms once at a low rate instead of churning arm/disarm every cycle — fewer state transitions *and* fewer total soundings, on the theory that one of those triggered the wedge. Whether that actually prevents it is unproven; the watchdog is the real safety net.

- **A continuous mechanical source (HVAC, a fan) reads as "occupied" all night, and on some links it is a *stronger* signal than a person.** A fixed threshold calibrated on a quiet night sticks "detected" for 10+ hours the moment the AC comes on. Worse, on the test link the forced-air metric (median ~0.0038) sat *above* typical daytime human activity (~0.0022–0.0040) — so amplitude alone cannot separate person from HVAC; the HVAC is louder. The daemon's fix is an **adaptive baseline**: occupancy fires when the metric exceeds a multiple of a rolling low percentile of recent cycles, so a steady source is absorbed into the baseline and only motion *above the current ambient* registers. This cut the all-night false-positive from 100% of cycles to ~7% in replay, at the cost of daytime sensitivity (a person who is merely present, not moving more than the ambient, may read clear). Truly separating person from HVAC needs temporal/spectral features (HVAC is periodic and stationary; people are not) — not attempted here.

- **A mesh backhaul link can degrade in the transmit direction only, invisibly.** The sounding peer stayed associated and reachable (its data rides the wired backhaul), RSSI looked fine, yet `tx failed` to that peer ran into the tens of thousands while `tx packets` stayed near zero — frames out to it were not being ACKed, so the CFR ACK-capture failed. Nothing else on the network noticed. When capture mysteriously stops, check the peer's `tx failed` counter, not just its RSSI; and prefer a peer with a strong, symmetric link (a closer mesh node at −53 dBm behaved far better than a −76 dBm one).

---

## Credit

The sensing approach — spatial turbulence over selected subcarriers, moving-variance segmentation, hysteresis state machine, adaptive p95-based thresholding, NBVI subcarrier selection — comes from **[ESPectre](https://github.com/francescopace/espectre)** (GPL-3.0), which implements it on ESP32 CSI. This work ports that detector's front end to ath11k CFR; the detection algorithm itself is unchanged. The findings above are about what changes when you swap the radio: a different noise structure, a mandatory two-chain averaging step, a different normalisation default, and a machine-learning model that no longer transfers.