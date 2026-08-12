# ath11k-cfr-ipq8074

**Channel Frequency Response (CFR / CSI) capture on Qualcomm `ath11k` IPQ8074 under OpenWrt** — backport patches, a byte-level format parser, and honest WiFi-sensing findings.

> ⚠️ **Unmaintained reference.** This worked for me on one router and one OpenWrt tree. I'm not maintaining it, watching issues, or promising it applies to your hardware. It's here because when I did this, none of it was documented anywhere public — so if you're staring at the same problem and searched well enough to land here, maybe it saves you a week. PRs are welcome but may go unread.

## Why this exists

CFR (Channel Frequency Response — the per-subcarrier complex channel estimate, i.e. CSI) capture was backported into the mainline Linux `ath11k` driver as a series of six commits (included here under [`patches/`](patches/ath11k/)). IPQ8074 is one of the few ath11k chips whose firmware advertises CFR support. But turning that into an actual capture on a retail OpenWrt router meant answering three things that had no public answer:

1. **Does the shipping firmware actually support it?** (How to check the WMI service bitmap at runtime.)
2. **How do you get the driver code into an OpenWrt build?** (The backport, and every hunk that drifts.)
3. **What do the bytes coming out of `cfr_capture` mean?** (No existing CSI parser — CSIKit, Nexmon, Atheros CSI Tool, PicoScenes, the ESP32 tools — understands this `0xDEADBEAF` format.)

And then the question everyone actually cares about: **is the signal good enough to detect a person moving?** (Short answer: yes, but only after averaging two RX chains and normalising — see [findings](docs/findings.md).)

Hardware this was done on: a **Linksys MX4300** (IPQ8074, tri-radio) running OpenWrt.

## What's inside

| path | what |
|------|------|
| [`docs/cfr-format.md`](docs/cfr-format.md) | Complete byte-level spec of the `0xDEADBEAF` CFR relayfs record — every field, the I/Q packing, the gotchas — cross-checked against a real capture. **The reference you came for.** |
| [`docs/backport-howto.md`](docs/backport-howto.md) | Practical how-to: confirm the firmware gate, get the six commits building under OpenWrt `mac80211`, the adaptation points that break, and the runtime pitfalls. |
| [`docs/findings.md`](docs/findings.md) | Is ath11k CFR usable for presence sensing? An honest methodology + result: the measurement-noise floor, why single-chain fails, and what actually works. |
| [`tools/ath11k_cfr_parse.py`](tools/ath11k_cfr_parse.py) | Self-contained parser (numpy only). `python3 tools/ath11k_cfr_parse.py <dump.bin>` decodes records into complex CSI arrays. |
| [`patches/ath11k/`](patches/ath11k/) | The six backport patches + upstream commit attribution. |
| [`sensing/`](sensing/) | A working example: CFR → presence sensor → Home Assistant, running on the router (pure `python3`, no numpy). Includes the go/no-go calibration tools. |

## Quickstart

```sh
# 1. Confirm your firmware advertises CFR (WMI service bit 168) at runtime.
#    Needs a driver built with CONFIG_ATH11K_DEBUG or the knob is dead — see the how-to.
echo 0x2 > /sys/module/ath11k/parameters/debug_mask
#    ...reboot/reprobe, then look for the wmi_ext_service_bitmap line in dmesg.

# 2. Build OpenWrt with the patches in patches/ath11k/ applied to package/kernel/mac80211
#    (+ ATH_DEBUG, ATH_SPECTRAL, ATH11K_DEBUGFS_STA=y). See docs/backport-howto.md.

# 3. Capture, targeting a mains-powered always-on peer (not a phone — power save
#    stops it ACKing the sounding frames):
PDEV=/sys/kernel/debug/ieee80211/phy0/ath11k
echo 1 > $PDEV/enable_cfr
echo "1 0 10 0" > $PDEV/../netdev:phy0-mesh0/stations/<peer-mac>/cfr_capture   # 10 ms period, method 0
#    Stream it with poll(), NOT cat (the relay returns 0 when momentarily empty):
cat $PDEV/cfr_capture0 > dump.bin    # OK only for a quick grab of what's buffered

# 4. Parse:
python3 tools/ath11k_cfr_parse.py dump.bin
```

## Status & scope

- **Presence/motion sensing works** on a deep-NLOS link, but only whole-session ("is anyone active") — proven with a labelled A/B plus an empty-vs-empty control. Fine-grained within-session timing and multi-person counting were not tested. Every threshold is link-specific; calibrate on-site. See [findings](docs/findings.md).
- The patches are **shaped for one specific OpenWrt `mac80211` backports tree**. Treat them as a reference, not a drop-in — expect to re-port hunks.
- The `cfo_measurement`, `rx_start_ts` and `chain_phase` metadata fields are **not populated** by this driver build; the amplitude-only sensing pipeline doesn't need them.

## Keywords

ath11k CFR, ath11k CSI, channel frequency response, channel state information, IPQ8074 CSI, Linksys MX4300, OpenWrt WiFi sensing, WiFi motion detection, WiFi presence detection, 802.11 CSI capture, `cfr_capture` relayfs, `0xDEADBEAF` format.

## Credits & license

- The six CFR patches are backports of mainline Linux `ath11k` commits; original authors retain copyright (`Signed-off-by`/`From:` preserved). See [`patches/ath11k/README.md`](patches/ath11k/README.md). **GPL-2.0-only.**
- The sensing approach is inspired by **[ESPectre](https://github.com/francescopace/espectre)** (GPL-3.0, ESP32 CSI → Home Assistant) — a much easier on-ramp if you don't need to touch your router.
- `docs/` and `tools/` are **MIT**; `sensing/` is **GPL-3.0** (ESPectre-inspired); `patches/` are **GPL-2.0**. See [`LICENSE`](LICENSE).
