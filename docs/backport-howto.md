# CFR (CSI) capture on ath11k / IPQ8074 under OpenWrt — a practical backport how-to

This document describes how to get **Channel Frequency Response (CFR)** capture — the ath11k name for what most of the CSI literature calls channel state information — working on a Qualcomm IPQ8074 access point running OpenWrt.

It is written from one successful end-to-end bring-up on a Linksys MX4300 (IPQ8074, 3 radios) running a self-built OpenWrt image based on the `qosmio/openwrt-ipq` NSS tree. Everything below was actually executed; where something is an inference rather than an observation, it says so.

**This is a reference, not a maintained port.** The patches referenced here are backports of six mainline commits onto one specific OpenWrt `mac80211` backports tree. They will almost certainly need re-porting to whatever tree you are on. The value here is the map: which commits, which knobs, and which of the failure modes are silent.

---

## 1. Background: why this only became possible recently

CFR support here is backported from mainline ath11k — the six upstream commits listed below (by SHA and subject). Older `mac80211` backports trees, which is what OpenWrt ships, do not carry the CFR implementation at all, no matter how new the backports snapshot is.

What *is* present in older backports trees is scaffolding, which makes it look closer than it is:

- `WMI_TLV_SERVICE_CFR_CAPTURE_SUPPORT = 168`, `..._IND_MSG_TYPE_1 = 169`, `..._IND_EVT_TYPE_1 = 198`, `..._TA_RA_AS_FP_SUPPORT = 255`, `..._CAPTURE_COUNT_SUPPORT = 256`
- `WMI_PEER_CFR_CAPTURE_EVENTID`, `WMI_TAG_PEER_CFR_CAPTURE_CMD`
- `WMI_DIRECT_BUF_CFR = 1` — the direct-buffer-ring module slot for CFR. The `dbring.c` infrastructure is complete; without the CFR commits its only consumer is `spectral.c`.
- `WMI_TX_PARAMS_DWORD1_CFR_CAPTURE BIT(21)`
- The `enable_dbr_debug` debugfs node already knows about the ring (`dbr_id:0-Spectral 1-CFR`)

Missing without the CFR commits: `cfr.c` / `cfr.h` entirely — no code to send `WMI_PEER_CFR_CAPTURE_CMD`, no CFR dbring registration, no capture-event handling, no relayfs export.

### Hardware gate

In mainline, only **three** ath11k chips set `cfr_support = true` in `hw.h`:

| chip | `cfr_support` | `cfr_num_stream_bufs` | `cfr_stream_buf_size` |
|---|---|---|---|
| IPQ8074 hw2.0 | true | 255 | 8200 |
| WCN6855 hw2.1 | true | 255 | 8200 |
| QCA6698AQ hw2.1 | true | 255 | 8200 |
| ipq6018, qcn9074, others | false | 0 | 0 |

IPQ8074 hw2.0 is the only AP-class part on that list. Ring memory works out to 255 × 8200 ≈ 2 MB per pdev, ≈ 6 MB across three radios — a negligible footprint.

### Prior art

There is essentially none. At the time of writing, searching GitHub for `ath11k CSI` / `ipq8074 csi` returns no repositories, the OpenWrt forum has no ath11k CFR/CSI threads, and every published academic CSI toolchain targets other silicon (Intel 5300, ath9k, Broadcom/Nexmon, Intel AX, MediaTek MT7916, ESP32). No one had published a runtime `wmi_ext_service_bitmap` reading for IPQ8074 either — so the answer to "does the firmware actually advertise CFR?" was, until this exercise, genuinely unknown.

### Firmware

The CFR machinery is compiled into the public firmware blobs. `strings` on `/lib/firmware/IPQ8074/q6_fw.b08` shows the full `wlan_cfr.c` mechanism — `WMI_PEER_CFR_CAPTURE_EVENTID evt alloc failed`, `wlan_peer_cfr_capture_cmd_handler: request %d periodicity %d peer MAC …`, `wlan_periodic_cfr_capture_handler`, `wlan_next_cfr_capture_handler`, `Packet framed for TX based CFR capture with preamble : %d, bandwidth : %d`, `No free unassociated CFR pool`, `phyCfrCirCap.c:Enable CFR ini programming phyId=%d`. The same strings are present in every public build checked from 2.5.0.1 through 2.9.0.1 and in the newer `WLAN.HK.2.12-01460` used here.

**Strings present ≠ service bit set.** QCA6698AQ only got CSI/CFR enabled via a *new firmware blob* in linux-firmware, which shows the capability is gated per firmware build. Also, `phyCfrCirCap.c:Enable CFR ini programming phyId=%d` hints that board data / INI may gate it further. So confirm at runtime, first, before writing any code.

---

## 2. Step 0 — confirm your firmware advertises WMI service bit 168

This is the decisive gate. Mainline enables CFR only when **both** `ab->hw_params.cfr_support` is true **and** the firmware advertises `WMI_TLV_SERVICE_CFR_CAPTURE_SUPPORT` (bit 168). The hardware side you can read off `hw.h`; the firmware side you must measure.

### The measurement

Set the ath11k module parameter `debug_mask=0x2` (the WMI debug class), reboot, and read the boot log:

```sh
# add "debug_mask=0x2" to the ath11k line in /etc/modules.d/ath11k, then reboot
dmesg | grep wmi_ext_service_bitmap
```

On the test AP this produced:

```
ath11k c000000.wifi: wmi wmi_ext_service_bitmap 0:0x5e45be01, 1:0x2d94d02, 2:0x1ff030c6, 3:0x6c795c10
ath11k c000000.wifi: wmi wmi_ext2_service__bitmap  0:0x30b784, 1:0xa0809228, 2:0x18a4f17, 3:0x40400462
```

### Decoding

Ext bitmap word *i* covers 32 services starting at `128 + 32*i`; the bit within the word is `service % 32`. So **service 168 = word 1, bit 8 = mask `0x00000100`**.

| service | location | on the tested firmware |
|---|---|---|
| **168 `CFR_CAPTURE_SUPPORT`** | word 1 bit 8 (`0x02D94D02 & 0x100`) | **set** — this is the only gate mainline checks |
| 198 `CFR_CAPTURE_IND_EVT_TYPE_1` | word 2 bit 6 (`0x1FF030C6 & 0x40`) | set (newer capture-event format) |
| 169 `IND_MSG_TYPE_1` | word 1 bit 9 | not set — does not affect the mainline enable path |
| 255 `TA_RA_AS_FP` / 256 `CAPTURE_COUNT` | word 3 bit 31 / ext2 word 0 bit 0 | not set — filtering/counting extras, not required |

Firmware under test: `WLAN.HK.2.12-01460-QCAHKSWPL_SILICONZ-1` (build 2024-10-04). If your bit 168 is clear, stop — try a different firmware build before writing any driver code.

Remove `debug_mask` afterwards; `0x2` floods the log with WMI traffic. CFR itself does not need it.

### The caveat that costs you a reboot

**`debug_mask` is a dead knob unless `CONFIG_ATH11K_DEBUG` is compiled in.** On a stock-ish OpenWrt build, `/sys/module/ath11k/parameters/debug_mask` exists and accepts writes, but `ath11k_dbg()` has been compiled out entirely, so nothing is ever printed. You will reboot, grep, find nothing, and conclude the firmware doesn't advertise CFR — wrongly.

The OpenWrt symbol is **`CONFIG_PACKAGE_ATH_DEBUG=y`**. Verify before trusting a negative result:

```sh
strings /lib/modules/*/ath11k.ko | grep wmi_ext_service_bitmap   # empty => debug compiled out
```

So the actual order of operations is: rebuild with `CONFIG_PACKAGE_ATH_DEBUG=y` **first**, flash, *then* do the bit-168 test.

While you are rebuilding, also turn on `CONFIG_PACKAGE_ATH_SPECTRAL=y`. It `select`s `KERNEL_RELAY` (CFR's relayfs export needs `CONFIG_RELAY`, which is off by default) and it gives you spectral scan, which exercises **exactly the same plumbing as CFR** — dbring DMA + WMI DMA-buf-release event + relayfs. A working spectral capture is a cheap, independent proof that the ring and relay path work on your box before you have written a line of CFR code.

---

## 3. The six upstream commits

These are the mainline commits to backport, in order. All are `wifi: ath11k:` prefixed.

| # | commit | subject |
|---|---|---|
| 1 | `9b2e3b4ebec7f23a552de4ee6f2e5da8028a2920` | Add initialization and deinitialization sequence for CFR module |
| 2 | `9754d4ba4df7e63ab271abb8190008c3a4dfcd26` | Register debugfs for CFR configuration |
| 3 | `b3d43d890399e4f49f31d90083bfe9b349cce6dc` | Add support unassociated client CFR |
| 4 | `c1bf6959dd81949ebcdeef53fbc9bfff91ec241a` | Register relayfs entries for CFR dump |
| 5 | `99cf756831d203fcdd3f9a8833355fb86611a1f2` | Register DBR event handler for CFR data |
| 6 | `ca765beda7084ebad7630bc403bc0b2598d34e98` | Register handler for CFR capture event |

Shape of the change: new `cfr.c` / `cfr.h`, plus glue in `core.c` (init/deinit), `wmi.c` / `wmi.h` (event dispatch, dbring config, `ath11k_wmi_peer_set_cfr_capture_conf()`), `debugfs.c` / `debugfs_sta.c` (config entry points), `dbring.c` / `dbring.h`, `hal.c`, `hw.h`, `mac.c`, `Kconfig`, `Makefile`. **Pure in-driver change — zero cfg80211/nl80211 dependency.** The Kconfig symbol is `ATH11K_CFR`, `depends on ATH11K_DEBUGFS` and `depends on RELAY`, structurally identical to `ATH11K_SPECTRAL`.

Commit 5 also adds two debug masks worth knowing about: `ATH11K_DBG_CFR` and `ATH11K_DBG_CFR_DUMP`.

### Why the UAPI is what it is

An earlier version of this work exposed CFR configuration through an nl80211 vendor command; that approach was not accepted upstream, and the accepted series exposes everything through debugfs + relayfs instead, following the spectral-scan precedent.

The consequence you inherit: **there is no standardized UAPI.** Userspace has to hardcode ath11k debugfs paths and a binary format. There is also no generic kernel API for 802.11bf / WLAN sensing to fall back on.

### The patches in this repo are a *reference*, not a drop-in

The six patch files here (`999-951-…` through `999-956-…`) are those commits rebased onto an OpenWrt `mac80211` **backports ~6.18** tree that additionally carries ~70 downstream NSS patches. They are useful to read — they show you where every conflict lands and how it was resolved — but they will not apply cleanly to a different tree. Treat them as a worked example.

---

## 4. Adaptation points when porting to another tree

These are the seven classes of conflict actually hit. The first two are the ones that waste a day if you don't know about them.

### 4.1 `CONFIG_` → `CPTCFG_`

Backports renames driver Kconfig symbols with a `CPTCFG_` prefix. Every reference to `CONFIG_ATH11K_CFR` in C sources and in the Makefile becomes `CPTCFG_ATH11K_CFR`:

```make
ath11k-$(CPTCFG_ATH11K_CFR) += cfr.o
```

```c
#ifdef CPTCFG_ATH11K_CFR
```

The symbol name *inside* `Kconfig` stays unprefixed (`config ATH11K_CFR`).

### 4.2 The `local-symbols` file — the silent one

Backports keeps a `local-symbols` file listing the symbols it owns. **You must add an `ATH11K_CFR=` line**, next to `ATH11K_SPECTRAL=`:

```
 ATH11K_SPECTRAL=
+ATH11K_CFR=
 ATH11K_THERMAL=
```

If you skip it, `kconf` does not treat it as a backports symbol: the symbol appears in `.config`, but `autoconf.h` never emits the `#define`. The symptom is deeply misleading — `cfr.o` *does* get compiled (the Makefile line uses the `.config` value), but every `#ifdef CPTCFG_ATH11K_CFR` in `cfr.h` takes its **stub branch**, so you get redefinition errors and "struct has no member" errors from a feature you can plainly see enabled in your config.

Verification after building:

```sh
grep CPTCFG_ATH11K_CFR build_dir/.../backports-*/include/generated/autoconf.h
# expect: #define CPTCFG_ATH11K_CFR 1
```

### 4.3 Kconfig / Makefile anchor drift

Backports' `Kconfig` layout differs from mainline's and `ATH11K_SPECTRAL` is not at end-of-file, so the upstream hunk context does not match. Rewrite the anchors by hand rather than fighting fuzz.

### 4.4 Downstream tree divergence (NSS, in this case)

Three concrete instances on the NSS tree:

- **A lock moved from `ab` to `ar`.** In `mac.c` `ath11k_mac_op_sta_state()`, the upstream hunk's context has `mutex_unlock(&ar->ab->tbl_mtx_lock)`; the NSS tree has `mutex_unlock(&ar->tbl_mtx_lock)`. Re-anchor, don't force.
- `wmi.h` enums have extra downstream entries (e.g. a `MUEDCA` item), shifting context.
- `struct ath11k` has extra trailing members downstream (e.g. `rx_buf_id`), shifting the tail-of-struct hunks in `core.h`.

### 4.5 A struct rename between the source and target tree

Commit 3 changes `ath11k_wmi_mgmt_send()` to take a `bool tx_params_valid` and append a TX-params TLV. The struct it appends is called `struct wmi_mgmt_send_params` in the upstream tree and **`struct wmi_tx_send_params`** in the 6.18 backports tree. Rename in the hunk:

```c
struct wmi_tx_send_params *params;
...
params->tlv_header = FIELD_PREP(WMI_TLV_TAG, WMI_TAG_TX_SEND_PARAMS) | ...
params->tx_params_dword1 |= WMI_TX_PARAMS_DWORD1_CFR_CAPTURE;
```

Also in commit 2: the `WMI_TX_PARAMS_DWORD1_CFR_CAPTURE` definition already exists in the older tree, so that hunk must be deleted wholesale.

### 4.6 Event-case fuzz — the trap that compiles into nonsense

Commit 6 adds a `case WMI_PEER_CFR_CAPTURE_EVENTID:` to the WMI event dispatch switch. With loose context this hunk can fuzz into the **wrong switch statement** — here it landed inside `ath11k_wmi_dbglog_cfg`, producing a compile error of the form `case value ... not in enumerated type`. Re-anchor on a unique neighbouring case; `WMI_QOS_NULL_FRAME_TX_COMPLETION_EVENTID` works well because it is adjacent and unique.

If your patch tool reports fuzz on any hunk in these six patches, go look at where it landed. The compiler will not always catch it.

### 4.7 `ATH11K_DEBUGFS_STA=y` is required

The per-station node `stations/<mac>/cfr_capture` is registered in `debugfs_sta.c`, and that file is only compiled when `CONFIG_ATH11K_DEBUGFS_STA=y`. Builds that set it to `=n` to shrink the module will come up with `enable_cfr` and `cfr_unassoc` present, `cfr_capture0` present, CFR init succeeding — and **no way to arm a capture against an associated station**, which is the only reliable path. This was found only after flashing.

The unassociated path (`cfr_unassoc`) exists in that configuration but only fires when the AP sends a management frame (probe response) to an *unassociated* target, which is a poor first test.

---

## 5. Build integration (OpenWrt)

### Required config symbols

```
CONFIG_PACKAGE_ATH_DEBUG=y      # ATH11K_DEBUG -> debug_mask actually works
CONFIG_PACKAGE_ATH_SPECTRAL=y   # selects KERNEL_RELAY; also gives spectral as a same-path smoke test
CONFIG_ATH11K_DEBUGFS_STA=y     # per-station stations/<mac>/cfr_capture node
```

It is worth adding these to a build-script sanity check so a stale seed config cannot silently drop them:

```sh
REQUIRED="
...
CONFIG_PACKAGE_ATH_DEBUG=y
CONFIG_PACKAGE_ATH_SPECTRAL=y
"
for sym in $REQUIRED; do
  grep -qx "$sym" .config || fail "config-missing $sym"
done
```

### Wiring `ATH11K_CFR` through `ath.mk`

OpenWrt's `package/kernel/mac80211/ath.mk` maps package-level symbols to backports config symbols. CFR has the same dependencies as spectral (debugfs + relay), so the simplest mapping is to hang it off the same switch:

```make
config-$(CONFIG_PACKAGE_ATH_SPECTRAL) += ATH11K_CFR
```

If you want CFR independently selectable, add a proper `PACKAGE_ATH_CFR` symbol instead — but then you must also arrange for `KERNEL_RELAY` to be selected.

### Patch placement

On a tree that carries downstream patches, **put the CFR patches where the downstream patches live, not in the generic directory**. On the NSS tree that means `package/kernel/mac80211/patches/nss/ath11k/` rather than `patches/ath11k/`: the mac80211 Makefile applies the `nss/` directory last, so the CFR patches rebase *on top of* the NSS changes and all conflicts converge into the CFR patches themselves instead of breaking the downstream stack.

Numbering them `999-95X-*` keeps them last within that directory.

### Incremental builds

New patches are not picked up by an incremental build unless the package is re-prepared:

```sh
make package/kernel/mac80211/clean
make package/kernel/mac80211/compile
```

### Post-build verification

```sh
grep CPTCFG_ATH11K_CFR .../autoconf.h            # expect the #define
strings ath11k.ko | grep -c cfr_capture          # nonzero (dozens)
strings ath11k.ko | grep -c debugfs_sta          # DEBUGFS_STA actually compiled in
```

### A note on downstream QoS-NULL patches

If your tree is the NSS one, note it already carries `214-ath11k-qos-null-frame-tx-over-wmi.patch` and `458-wifi-ath11k-Add-support-to-send-the-QoS-Null-Data-fr.patch`. CFR capture method 0 works by sending QoS-NULL frames to the peer and sampling the ACK (`WMI_TX_PARAMS_DWORD1_CFR_CAPTURE`), so this downstream plumbing is adjacent to what CFR needs. In practice it neither helped nor collided, but it is the first place to look if method 0 misbehaves on your tree.

---

## 6. Runtime usage

All interfaces are debugfs + relayfs. Nodes appear per radio under `/sys/kernel/debug/ieee80211/phyX/ath11k/`.

```sh
# 0. Nodes should exist: enable_cfr, cfr_unassoc, cfr_capture0 (plus spectral_* if enabled)
ls /sys/kernel/debug/ieee80211/phy0/ath11k/ | grep -E "cfr|spectral"

# 1. Enable CFR on the radio (issues WMI_PDEV_PARAM_PER_PEER_CFR_ENABLE)
echo 1 > /sys/kernel/debug/ieee80211/phy0/ath11k/enable_cfr

# 2. Arm periodic capture against one associated peer
#    format: "<val> <bw> <periodicity> <method>"
#      val         1 = start, 0 = stop
#      bw          0 = 20 MHz, 1 = 40, 2 = 80
#      periodicity milliseconds, MUST be a multiple of 10; 0 = single shot
#      method      0 = QoS-NULL ACK sampling (the only method usable today)
iw dev phy0-ap0 station dump | grep Station
echo "1 0 10 0" > /sys/kernel/debug/ieee80211/phy0/netdev:phy0-ap0/stations/<peer-mac>/cfr_capture

# 3. Read the stream from relayfs
#    (see the pitfall below — do NOT use cat for anything but a one-shot peek)
cat /sys/kernel/debug/ieee80211/phy0/ath11k/cfr_capture0 > /tmp/cfr.bin &
sleep 5; kill %1; hexdump -C /tmp/cfr.bin | head -5

# 4. Tear down
echo "0 0 0 0" > /sys/kernel/debug/ieee80211/phy0/netdev:phy0-ap0/stations/<peer-mac>/cfr_capture
echo 0 > /sys/kernel/debug/ieee80211/phy0/ath11k/enable_cfr
```

Unassociated-client capture uses a different node and argument order:

```sh
echo "<peer-mac> <val> <periodicity>" > /sys/kernel/debug/ieee80211/phy0/ath11k/cfr_unassoc
```

### Record format

```
 ___________________________________________
| CFR header | CFR payload | CFR tail data |
|____________|_____________|_______________|
```

- Start magic `0xDEADBEAF` (4 B, little-endian on the wire: `af be ad de`), then vendor id (4 B), metadata version (1 B), …
- ~92 B of metadata: peer MAC, `chain_rssi[]`, `chain_phase[]`, `agc_gain[]`, CFO, timestamps, primary-20 channel, center frequency, length
- Payload: per tone, 14-bit I and Q, sign-extended; **two tones packed into one 64-bit little-endian word**
- Tail magic `0xBEAFDEAD`

Confirming `0xDEADBEAF … 0xBEAFDEAD` framing on a hexdump is the acceptance test for the whole chain.

On the tested link (IPQ8074, 80 MHz channel, 2×2 radio), a record is 2168 bytes with `n_chains = 2`. Do not hardcode this — derive it:

```
n_chains = ((info1 >> 9) & 0x7) + 1
grid     = (length - 8) // (4 * n_chains)
```

Beware the driver's `TONES_IN_*` constants: despite the name, their values are bytes per chain, not tone counts.

### Choosing a capture target

Method 0 samples the ACK of a QoS-NULL frame the AP sends to the peer. That means **the peer has to ACK promptly**. Phones and laptops enter powersave and don't, and you get zero bytes with no error anywhere.

Two ways out:

- Keep the client awake for the duration (a continuous ping works), or
- Target a mains-powered, always-on peer. A mesh peer AP is ideal — it never sleeps and both link endpoints are stationary.

The difference is large. On the test setup, in a single capture file: a phone client at `periodicity=100` yielded only **~2-3 Hz** effective rate (median inter-record gap ~409 ms, i.e. roughly 4× the requested period, because of missed ACKs), while a mesh peer at `periodicity=10` yielded **~92 Hz median inter-record rate (~80 records/s sustained)** — median gap 10.88 ms, p10 9.88 / p90 12.50 / max 64.06 ms — with no keep-alive at all. Calibrate for your own link, but expect roughly this shape.

The driver supports arming several peers at once. If you do that, filter records by peer MAC on the read side and route each peer into its own processing state — never interleave two peers into one time series.

---

## 7. Pitfalls

Ranked roughly by how much time each one costs before you notice.

**`debug_mask` is a dead knob without `ATH_DEBUG`.** Covered in §2. `/sys/module/ath11k/parameters/debug_mask` exists and writes succeed regardless; `ath11k_dbg()` is compiled out, so you get silence and misread it as a firmware answer. Check `strings ath11k.ko | grep wmi_ext_service_bitmap` before believing a negative.

**The backports `local-symbols` entry.** Covered in §4.2. Missing it produces a build that looks configured correctly and compiles the wrong half of every `#ifdef`.

**`ATH11K_DEBUGFS_STA=n` removes the only good capture entry point.** Covered in §4.7. Everything else comes up looking healthy.

**relayfs `read()` returns 0 when empty — it does not block.** `relay_file_read()` returns 0 on an empty buffer, which naive readers interpret as EOF. The `cat cfr_capture0 &` recipe above works exactly once: it drains whatever records were already sitting in the ring and then exits at "EOF". It is a peek, not a stream. For continuous capture use `poll()` (`relay_file_operations.poll = relay_file_poll`; POLLIN is set when data is available), open with `O_NONBLOCK`, and treat a zero-length read as "nothing right now".

**Records straddle read boundaries.** Record length (2168 B on the test link) does not divide the 8200 B sub-buffer, and the driver assembles each record with three `relay_write()` calls. The relay read path skips sub-buffer padding, so the byte stream is contiguous (verified: 16 × 2168 = 34688 and 833 × 2168 = 1805944 matched capture file sizes exactly), but a single `read()` can still split a record. Carry a partial-record tail across reads.

**The ring is small and drops are invisible.** `relay_open("cfr_capture", …, buf_size = 8200, n_bufs = 255)` — sub-buffers are switched per record, so the ring holds about **255 records**, i.e. roughly **3.2 s at ~80 records/s**. relay is not in overwrite mode: when it fills, writes are dropped. **There is no debugfs counter for this** — no drop count is exposed anywhere, so a reader that falls behind loses data completely silently. Drain continuously; if you need to detect loss, derive it from firmware timestamp gaps in the metadata yourself.

**`/etc/modules.d/*` is reset by sysupgrade.** Any `debug_mask=` you added for the bit-168 test is gone after the next flash. Not a problem for CFR itself (it doesn't need `debug_mask`), but it will silently un-do your diagnostics setup.

**Fields the driver never fills.** On the tested build, `chain_phase[]` reads `0xffff`, and `cfo_measurement` and `rx_start_ts` are always 0. `ath11k_cfr_fill_hdr_info()` parses the CFO/timestamp values out of the firmware event but does not write them into the exported metadata — this is a driver gap, not a firmware one. If you need phase or CFO, budget for driver work. `agc_gain` *is* populated and was constant (62) across every record examined, i.e. the hardware is effectively gain-locked in this mode — convenient, but re-check it on your own hardware rather than assuming.

**Bad tones in the payload.** The sub-band centers (bins 32/96/160/224 on a 256-bin grid) and roughly +27..+37 past each sub-band center carry garbage — values near 14-bit full scale (7000–8200) were observed. With method 0 / 20 MHz only the primary sub-band's ±26 tones carry real signal anyway; assert `abs(tone) <= 26` and ignore the rest.

**Node lifetime.** When a peer disconnects, its whole `stations/<mac>/` directory disappears; when it reconnects the node is recreated but the capture is *not* re-armed. Any long-running collector needs a watchdog that re-writes `cfr_capture` when data stops flowing and the node exists again, plus a `SIGTERM`/`atexit` disarm — otherwise you leave a periodic sounding running forever.

**Interaction with NSS offload.** CFR rides the WMI control path plus the direct-buffer ring; it does not touch the NSS-managed datapath, so the two are orthogonal in principle. In practice the combination worked, but this is a single data point on a single build.

---

## 8. Status and honesty

What was verified on real hardware:

- Firmware `WLAN.HK.2.12-01460` advertises service bit 168 and event bit 198 on IPQ8074 hw2.0.
- The six mainline commits backport onto an OpenWrt backports ~6.18 tree carrying ~70 NSS patches, with the seven classes of adaptation described in §4.
- `enable_cfr` appears on all three radios, meaning `cfr->enabled = true`, meaning the firmware advertised the CFR dbring capability.
- Spectral scan (same dbring + relayfs path) captured data end to end — useful as an independent check.
- CFR capture produced real data with correct `0xDEADBEAF` / `0xBEAFDEAD` framing: a first 34688-byte capture, and later an 833-record / ~10 s capture at ~80 records/s against a mesh peer.

What is not established:

- Whether other public firmware builds (2.9.x and older) set bit 168. Nobody has published a reading; only the 2.12 build above was tested here.
- Whether board data / INI can gate CFR independently of the service bit. The firmware string `phyCfrCirCap.c:Enable CFR ini programming phyId=%d` suggests it might; it did not bite on this hardware.
- Whether `cfo_measurement` / `rx_start_ts` / `chain_phase` would be usable if the driver filled them in.
- Long-term stability. This has been running for days, not months.

Maintenance outlook: a backport like this is one more layer off mainline. If your OpenWrt tree eventually moves to a backports snapshot that already carries the CFR commits, these patches should be retired in favour of the in-tree implementation rather than carried forward.
