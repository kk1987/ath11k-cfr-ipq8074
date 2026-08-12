# ath11k CFR record format (`0xDEADBEAF`) — byte-level specification

Complete wire format of the Channel Frequency Response (CFR / CSI) records that the Qualcomm `ath11k` driver emits on IPQ8074 under OpenWrt, plus a working reference parser.

Everything below was derived from two sources and cross-checked against each other:

1. The driver source — the upstream ath11k CFR patch series (`999-951` … `999-956`, files `drivers/net/wireless/ath/ath11k/cfr.c` and `cfr.h`), which is where the struct definitions, magics and bitfield masks come from.
2. A real capture — a 34688-byte dump of the relayfs stream taken on an IPQ8074 AP router (16 records, 80 MHz VHT channel, 2 RX chains), which is where the I/Q packing was bit-verified and the driver's own constant naming was proven misleading.

Where a number is specific to that one test link it is marked as such. Calibrate for yours.

> **Status of existing tooling:** as of writing, no general-purpose CSI parser supports this format. CSIKit, Nexmon CSI tools, Atheros CSI Tool, PicoScenes and the ESP32 CSI parsers all target different vendors, different headers, or different I/Q packings. The 0xDEADBEAF ath11k relayfs stream must be parsed with format-specific code; the reference implementation at the end of this document is self-contained.

---

## 1. Where the data comes from

The driver exposes a relayfs channel:

```
/sys/kernel/debug/ieee80211/phyX/ath11k/cfr_capture
```

opened with `relay_open("cfr_capture", ...)` in `ath11k_cfr_debug_register()`. Each completed capture is written by `ath11k_cfr_rfs_write()` as exactly three `relay_write()` calls followed by a `relay_flush()`:

```c
relay_write(cfr->rfs_cfr_capture, head, head_len);   /* struct ath11k_csi_cfr_header  (16 + 92 B) */
relay_write(cfr->rfs_cfr_capture, data, data_len);   /* lut->data_len bytes of payload            */
relay_write(cfr->rfs_cfr_capture, tail, tail_data);  /* u32 end magic                             */
```

So one record on the wire is:

```
+----------------------------+  0
| ath11k_csi_cfr_header      |     16 B preamble + 92 B cfr_metadata = 108 B
+----------------------------+  108
| ath11k_cfr_dma_hdr         |      8 B  (first bytes of the payload)
| I/Q samples                |      length - 8 bytes
+----------------------------+  108 + length
| end magic 0xBEAFDEAD       |      4 B
+----------------------------+  108 + length + 4
```

All fields are **little-endian**; all structs are `__packed`, so there is no implicit padding anywhere.

Reading the file with `read()` gives a continuous byte stream — the kernel skips relayfs sub-buffer padding on the read path, so consecutive records are back to back with no filler. On the test capture, magic scanning found start magics at 0, 2168, 4336, … 32520 and end magics at 2164, 4332, … 34684: 16 records of exactly 2168 B each, and 16 × 2168 = 34688 = the file size exactly. But a single `read()` can still split *in the middle* of a record, so a streaming reader must buffer the tail (see §8).

---

## 2. `struct ath11k_csi_cfr_header` preamble — 16 B, offsets 0–15

```c
struct ath11k_csi_cfr_header {
	u32 start_magic_num;
	u32 vendorid;
	u8  cfr_metadata_version;
	u8  cfr_data_version;
	u8  chip_type;
	u8  platform_type;
	u32 cfr_metadata_len;          /* was `u32 reserved` before patch 956 */
	struct cfr_metadata meta_data;
} __packed;
```

| off | size | type | field | observed | source of the value |
|---|---|---|---|---|---|
| 0 | 4 | u32 | `start_magic_num` | `0xDEADBEAF` (on disk: `af be ad de`) | `#define ATH11K_CFR_START_MAGIC 0xDEADBEAF` |
| 4 | 4 | u32 | `vendorid` | `0x008CFDF0` | `#define VENDOR_QCA 0x8cfdf0` |
| 8 | 1 | u8 | `cfr_metadata_version` | `4` | `ATH11K_CFR_META_VERSION_4` |
| 9 | 1 | u8 | `cfr_data_version` | `1` | `ATH11K_CFR_DATA_VERSION_1` |
| 10 | 1 | u8 | `chip_type` | `0` | `ar->ab->hw_rev`; 0 = `ATH11K_HW_IPQ8074` |
| 11 | 1 | u8 | `platform_type` | `2` | `#define PLATFORM_TYPE_ARM 2` |
| 12 | 4 | u32 | `cfr_metadata_len` | `92` (`0x5c`) | `sizeof(struct cfr_metadata)` |

**Version compatibility note.** In the driver history this last `u32` was a `reserved` field; patch `999-956` renamed it to `cfr_metadata_len` and started filling it with `sizeof(struct cfr_metadata)`. On a build carrying the full series it reads 92 and is a free sanity check: if it is not 92, either you are on an older driver (field is `reserved`, likely 0) or the metadata layout has changed and the offsets below no longer apply. Assert on it.

Likewise assert `cfr_metadata_version == 4` and `cfr_data_version == 1` — the meaning of every field below is tied to those two numbers.

---

## 3. `struct cfr_metadata` — 92 B, offsets 16–107

```c
struct cfr_metadata {
	u8  peer_addr[ETH_ALEN];
	u8  status;
	u8  capture_bw;
	u8  channel_bw;
	u8  phy_mode;
	u16 prim20_chan;
	u16 center_freq1;
	u16 center_freq2;
	u8  capture_mode;
	u8  capture_type;
	u8  sts_count;
	u8  num_rx_chain;
	u32 timestamp;
	u32 length;
	u32 chain_rssi[HOST_MAX_CHAINS];    /* HOST_MAX_CHAINS = 8 */
	u16 chain_phase[HOST_MAX_CHAINS];
	u32 cfo_measurement;
	u8  agc_gain[HOST_MAX_CHAINS];
	u32 rx_start_ts;
} __packed;
```

| off | size | type | field | example (test link) | notes |
|---|---|---|---|---|---|
| 16 | 6 | u8[6] | `peer_addr` | `AA:BB:CC:DD:EE:FF` | `ether_addr_copy()` from `params->peer_mac_addr`. Matches the peer you asked to capture. |
| 22 | 1 | u8 | `status` | `1` | `FIELD_GET(WMI_CFR_PEER_CAPTURE_STATUS, params->status)` |
| 23 | 1 | u8 | `capture_bw` | `0` | **Bandwidth of the ACK frame itself**: 0=20, 1=40, 2=80, 3=160. From `params->bandwidth`. |
| 24 | 1 | u8 | `channel_bw` | `2` | **Bandwidth of the uploaded tone grid**, copied from the DMA header's `UPLOAD_PKT_BW` in `ath11k_cfr_process_data()`. 2 = 80 MHz. |
| 25 | 1 | u8 | `phy_mode` | `18` | `cfr->phymode`, the `wmi_phy_mode` cached at peer assoc by `ath11k_cfr_update_phymode()`. The driver comment explains why: *"FW reports phymode will always be HE mode. Replace it with cached phy mode during peer assoc."* |
| 26 | 2 | u16 | `prim20_chan` | `5220` | Primary 20 MHz centre, MHz. |
| 28 | 2 | u16 | `center_freq1` | `5210` | Segment-1 centre, MHz. This is the **FFT bin-0 frequency** (see §6). |
| 30 | 2 | u16 | `center_freq2` | `0` | Segment-2 centre; 0 for non-80+80. |
| 32 | 1 | u8 | `capture_mode` | `0` | `ATH11K_CFR_CAPTURE_LEGACY_ACK`=0, `..._DUP_LEGACY_ACK`=1, `..._HT_ACK`=2, `..._VHT_ACK`=3. Driver picks it as `params->bandwidth ? DUP_LEGACY_ACK : LEGACY_ACK`. |
| 33 | 1 | u8 | `capture_type` | `0` | `= params->capture_method`. `ATH11K_CFR_CAPTURE_METHOD_NULL_FRAME`=0, `..._NULL_FRAME_WITH_PHASE`=1, `..._PROBE_RESP`=2. 0 means the CFR came from the ACK of a QoS-Null frame. |
| 34 | 1 | u8 | `sts_count` | `1` | `params->spatial_streams` |
| 35 | 1 | u8 | `num_rx_chain` | `2` | `ar->num_rx_chains` — the radio's chain count, **not** necessarily the chain count in this record. Use the DMA header for that (§4). |
| 36 | 4 | u32 | `timestamp` | e.g. `88181600` | `params->timestamp_us` — firmware microsecond clock, **not** host time. Wraps every ~71.6 min. |
| 40 | 4 | u32 | `length` | `2056` | Payload byte count = `sizeof(struct ath11k_cfr_dma_hdr) + tones * (num_chains + 1)`. This is the *only* authoritative payload size. |
| 44 | 32 | u32[8] | `chain_rssi` | `[-79, -76, -128 × 6]` | Declared `u32` in the header but semantically **signed dBm** — decode as `s32`. `-128` marks an unused chain. |
| 76 | 16 | u16[8] | `chain_phase` | `[0xffff × 8]` | Copied from `params->chain_phase`. On the tested firmware this is `0xffff` on every chain of every record, i.e. the phase TLV is not reported. **Treat as unreliable.** |
| 92 | 4 | u32 | `cfo_measurement` | `0` | **Never populated.** See below. |
| 96 | 8 | u8[8] | `agc_gain` | `[62, 62, 0 × 6]` | Per-chain AGC gain. |
| 104 | 4 | u32 | `rx_start_ts` | `0` | **Never populated.** See below. |

### 3.1 Which metadata fields are actually filled

`ath11k_cfr_fill_hdr_info()` populates the metadata, and it copies exactly three arrays:

```c
ether_addr_copy(header->meta_data.peer_addr, params->peer_mac_addr);
memcpy(header->meta_data.chain_rssi,  params->chain_rssi,  sizeof(params->chain_rssi));
memcpy(header->meta_data.chain_phase, params->chain_phase, sizeof(params->chain_phase));
memcpy(header->meta_data.agc_gain,    params->agc_gain,    sizeof(params->agc_gain));
```

`struct ath11k_cfr_peer_tx_param` *does* carry `u32 cfo_measurement` and `u32 rx_start_ts` — the WMI event parser extracts them — but neither is ever written into `meta_data`. So:

- **`cfo_measurement` is always 0.** This is a driver omission, not a firmware limitation. If you need carrier frequency offset compensation you must estimate it yourself from the CSI phase slope across subcarriers.
- **`rx_start_ts` is always 0.** Same cause. Use `timestamp` for timing.
- **`chain_phase` was `0xffff` on every sample here.** Unlike the two above this *is* copied from the WMI params, so it may be populated on other firmware builds — but do not build on it without verifying on your own hardware first.

`channel_bw` and `length` are filled in a different place from the rest: `ath11k_cfr_process_data()` sets them from the DMA header when the DBR (DMA buffer release) event arrives, while everything else is set from the WMI TX-completion event. The record is only released to relayfs once both events have been correlated by PPDU ID.

---

## 4. `struct ath11k_cfr_dma_hdr` — 8 B, offsets 108–115

The first 8 bytes of the payload are the hardware's own CFIR DMA header:

```c
struct ath11k_cfr_dma_hdr {
	u16 info0;
	u16 info1;
	u16 sw_peer_id;
	u16 phy_ppdu_id;
};
```

| off | size | type | field | example | contents |
|---|---|---|---|---|---|
| 108 | 2 | u16 | `info0` | `0x02BA` | `TAG` = 186, `LEN` = 2 |
| 110 | 2 | u16 | `info1` | `0x2203` | bitfields below |
| 112 | 2 | u16 | `sw_peer_id` | `0` | valid only when `SW_PEER_ID_VALID` is set |
| 114 | 2 | u16 | `phy_ppdu_id` | e.g. `7058` | correlation key against the WMI TX event's `tx_ppdu_id` |

### 4.1 `info0` bitfields

```c
#define CFIR_DMA_HDR_INFO0_TAG GENMASK(7, 0)
#define CFIR_DMA_HDR_INFO0_LEN GENMASK(13, 8)
```

### 4.2 `info1` bitfields — the important ones

```c
#define CFIR_DMA_HDR_INFO1_UPLOAD_DONE      GENMASK(0, 0)
#define CFIR_DMA_HDR_INFO1_CAPTURE_TYPE     GENMASK(3, 1)
#define CFIR_DMA_HDR_INFO1_PREAMBLE_TYPE    GENMASK(5, 4)
#define CFIR_DMA_HDR_INFO1_NSS              GENMASK(8, 6)
#define CFIR_DMA_HDR_INFO1_NUM_CHAINS       GENMASK(11, 9)
#define CFIR_DMA_HDR_INFO1_UPLOAD_PKT_BW    GENMASK(14, 12)
#define CFIR_DMA_HDR_INFO1_SW_PEER_ID_VALID GENMASK(15, 15)
```

Decoding the example `info1 = 0x2203`:

| field | bits | raw | meaning |
|---|---|---|---|
| `UPLOAD_DONE` | [0] | 1 | upload complete |
| `CAPTURE_TYPE` | [3:1] | 1 | |
| `PREAMBLE_TYPE` | [5:4] | 0 | `ATH11K_CFR_PREAMBLE_TYPE_LEGACY` (1 = HT, 2 = VHT) |
| `NSS` | [8:6] | 0 | |
| **`NUM_CHAINS`** | [11:9] | 1 | **0-based → actual chain count = value + 1 = 2** |
| **`UPLOAD_PKT_BW`** | [14:12] | 2 | 0=20, 1=40, 2=80, 3=160 MHz → 80 MHz |
| `SW_PEER_ID_VALID` | [15] | 0 | `sw_peer_id` is meaningless |

**`NUM_CHAINS` is 0-based.** This is not cosmetic: the driver's own length formula is `length += tones * (num_chains + 1)` with the raw field value, i.e. the `+1` is applied at the call site. A parser that forgets the `+1` gets the chain count wrong *and* the tone grid wrong, and the resulting I/Q looks like noise.

`PREAMBLE_TYPE` and `UPLOAD_PKT_BW` together drive `ath11k_cfr_calculate_tones_from_dma_hdr()`, which returns `TONES_IN_20MHZ` / `_40MHZ` / `_80MHZ` / `_160MHZ` for LEGACY and VHT preambles (HT tops out at 40 MHz; anything else returns `TONES_INVALID` and the record is dropped). The 160 MHz constant carries the comment `/* 160 MHz isn't supported yet */`.

---

## 5. I/Q payload packing — bit-verified

The payload after the 8-byte DMA header is `length - 8` bytes. In the test capture that is 2048 B = 256 little-endian 64-bit words.

**Each 64-bit LE word holds two tones:**

```
bit  63:60   59:46   45:32   31:28   27:14   13:0
     sgnext   Re1     Im1    sgnext   Re0     Im0
```

- tone `2n`   : `Im = bits[13:0]`, `Re = bits[27:14]`
- tone `2n+1` : `Im = bits[45:32]`, `Re = bits[59:46]`
- every component is **14-bit two's complement** → sign-extend from bit 13 of the extracted field (`v -= 16384 if v >= 8192`)
- `bits[31:28]` and `bits[63:60]` are **not** reserved — they are sign replicas of bit 27 and bit 59 respectively

### 5.1 Evidence for the 14-bit interpretation

Checked exhaustively over all 256 words of a record: `bits[31:28] == 0xF` **if and only if** `bit27 == 1`, and `bits[63:60] == 0xF` **if and only if** `bit59 == 1`. Both hold 100% of the time. That is exactly the signature of a 14-bit signed value sign-extended into a 16-bit lane by hardware. Decoded as 14-bit signed, every component lands inside `[-8192, +8191]` — the full representable range of a 14-bit two's-complement number (`+8192` is *not* representable). Measured min/max on that record ≈ `-3125 / +4364` across the occupied tones; the guard region gets much closer to full scale.

**Counter-evidence for the naive reading:** interpreting the payload as interleaved `int16` pairs yields `min = -32768, max = 28672` — out of range for a 14-bit ADC output, because `bits[15:0]` mixes the low 2 bits of `Re0` into `Im0`. The "two int16s per 32-bit word" assumption is simply wrong for this format. You must do the bit extraction.

### 5.2 Chain ordering is chain-major

The full tone grid of chain 0 comes first, then the full grid of chain 1, and so on:

```
[ chain0: tone 0 .. tone grid-1 ][ chain1: tone 0 .. tone grid-1 ] ...
```

Two independent confirmations on the sample: (a) the zero/structure pattern repeats with strict period `grid` between indices 0–255 and 256–511; (b) the mean magnitude ratio between the two halves is 1261/931 = 1.354 → 2.6 dB, matching the 3 dB gap in `chain_rssi` (−79 vs −76 dBm on that link).

So the natural decoded shape is `(n_chains, grid)` complex.

---

## 6. The tone grid — and the `TONES_IN_*` trap

### 6.1 The constants are bytes, not tones

`cfr.h` declares:

```c
#define TONES_IN_20MHZ  256
#define TONES_IN_40MHZ  512
#define TONES_IN_80MHZ  1024
#define TONES_IN_160MHZ 2048 /* 160 MHz isn't supported yet */
#define TONES_INVALID   0
```

and `ath11k_cfr_process_data()` computes:

```c
length  = sizeof(*dma_hdr);
length += tones * (num_chains + 1);
```

**Despite the name, these values are bytes per chain, not tones per chain.** Working backwards from the sample: `grid = (2056 - 8) / (4 * 2) = 256`, which is `TONES_IN_80MHZ / 4`. Each tone occupies 4 bytes (two 14-bit components padded into 32 bits), so:

```
real tone grid = TONES_IN_<bw> / 4
   20 MHz →  64 tones      40 MHz → 128 tones
   80 MHz → 256 tones     160 MHz → 512 tones
```

**Do not trust `TONES_IN_*`. Always derive the grid from the record itself:**

```python
grid = (length - 8) // (4 * n_chains)      # n_chains = NUM_CHAINS field + 1
```

This is robust across bandwidths, chain counts, and any future change to the constant naming.

### 6.2 Bin → frequency mapping

Subcarrier spacing is a constant **312.5 kHz** (80 MHz / 256 tones). Bins are in **natural FFT order**: bin 0 sits at `center_freq1`, bins 1..grid/2−1 are the positive frequencies, bins grid/2..grid−1 are the negative frequencies.

The centre bin of the primary 20 MHz subband is therefore:

```
c0 = round((prim20_chan - center_freq1) / 0.3125) mod grid
```

Verified on the sample: `(5220 − 5210) / 0.3125 = 32`, and bin 32 is indeed the primary subband's DC — it is forced to zero by hardware in every record on every chain, exactly as a subband DC null should be. This mapping was checked against real values, not assumed.

For an 80 MHz grid the four 20 MHz subband centres land on bins 32, 96, 160 and 224 — on the sample channel that is 5220, 5240, 5180 and 5200 MHz respectively, matching the four subband centres of the 80 MHz channel one for one.

### 6.3 Usable bins, DC nulls and guard garbage

Each 20 MHz subband spans 64 bins, of which:

- **53 bins carry CFR**: subband centre ±26 (the legacy 802.11a −26..+26 occupied set)
- the centre bin itself (DC) is forced to 0 by hardware → **52 genuinely usable bins per subband per chain**
- **11 guard bins** at subband centre +27 .. +37 (mod 64): the +27 bin is always 0, but **+28..+37 contain uninitialised garbage**. On the sample these reached **amplitudes `|I + jQ|` of ~7000–8200** in one record and only ~100 in another. Note that these figures are *amplitudes*, not single I or Q components: each component is bounded by the 14-bit signed range `[-8192, +8191]`, but the magnitude of the complex pair can legitimately go as high as ≈11585 (= 8192·√2), so an amplitude near or above 8191 is perfectly representable and does not contradict the component limit. They are not signal, not noise, and not stable. **They must be explicitly masked or they will poison any statistic you compute** — variance, mean magnitude, PCA, anything.

Bins found identically zero across all 16 records and both chains: `{32, 59, 96, 123, 160, 187, 224, 251}` — that is the four subband DC nulls plus each subband's centre+27 guard bin.

### 6.4 How many tones actually carry signal

With `capture_type = 0` (QoS-Null method) and `capture_bw = 0`, the triggering frame is a **non-duplicated legacy ACK**, which only occupies the primary 20 MHz — regardless of how wide the upload grid is. Measured mean magnitudes on the sample:

```
primary subband (centre bin 32)   mean |H| = 1930.5
subband centre bin  96            mean |H| =   69.7   <- noise floor
subband centre bin 224            mean |H| =   90.3   <- noise floor
subband centre bin 160            mean |H| =   55.6   <- noise floor
```

That is roughly 25–30 dB SNR on the occupied subband, and nothing but noise on the other three.

| upload grid | `grid` | subbands | tones with signal (legacy ACK) | tones with signal if DUP ACK (`capture_bw > 0`) |
|---|---|---|---|---|
| 20 MHz | 64 | 1 | 52 (+1 DC null) | 52 |
| 40 MHz | 128 | 2 | 52 (primary only) | 104 |
| **80 MHz** | **256** | **4** | **52 (bins c0−26..c0+26 minus c0)** | **208** |
| 160 MHz | 512 | 8 | 52 | 416 (driver notes 160 MHz unsupported) |

**Practical consequence:** with capture method 0, your usable feature dimension is `n_chains × 52`, not `n_chains × grid`. On a 2-chain 80 MHz AP that is 104 complex values per record, even though the record contains 512. Sizing a downstream pipeline for 256 or 1024 subcarriers per chain is a design error. Getting the full 208 tones requires the firmware to answer with a DUP80 ACK (`capture_bw != 0`), which did not occur in this capture.

---

## 7. Worked decode of one record

Record 0 of the sample, sanitised:

```
offset          0
start_magic     0xDEADBEAF
vendorid        0x008CFDF0
meta_version    4          data_version 1     chip_type 0 (IPQ8074)   platform 2 (ARM)
cfr_metadata_len 92

peer            AA:BB:CC:DD:EE:FF
status          1
capture_bw      0     (ACK was 20 MHz -> legacy, not DUP)
channel_bw      2     (upload grid 80 MHz)
phy_mode        18
prim20_chan     5220
center_freq1    5210
capture_mode    0     (ATH11K_CFR_CAPTURE_LEGACY_ACK)
capture_type    0     (QoS-Null method)
sts_count       1
num_rx_chain    2
timestamp       88181600 us  (firmware clock)
length          2056
chain_rssi      [-79, -76, -128, -128, -128, -128, -128, -128]
chain_phase     [0xffff x 8]        <- unusable
cfo_measurement 0                   <- never filled
agc_gain        [62, 62, 0 x 6]
rx_start_ts     0                   <- never filled

info0 0x02BA -> TAG 186, LEN 2
info1 0x2203 -> UPLOAD_DONE 1, CAPTURE_TYPE 1, PREAMBLE 0 (LEGACY),
                NSS 0, NUM_CHAINS 1 (-> 2 chains), UPLOAD_PKT_BW 2 (80 MHz),
                SW_PEER_ID_VALID 0
sw_peer_id  0
phy_ppdu_id 7058

grid   = (2056 - 8) // (4 * 2) = 256
csi.shape = (2, 256) complex
record_len = 108 + 2056 + 4 = 2168 B
tail at 2164 = 0xBEAFDEAD  OK
```

Primary subband centre bin = `round((5220 − 5210)/0.3125) = 32`, occupied set = bins 6..58.

First 8 occupied tones on chain 0:

```
bin   6   -832.0  +208.0j    |H| =  857.6   angle +166.0 deg
bin   7  -1080.0  +156.0j    |H| = 1091.2   angle +171.8 deg
bin   8  -1288.0   +76.0j    |H| = 1290.2   angle +176.6 deg
bin   9  -1380.0   +43.0j    |H| = 1380.7   angle +178.2 deg
bin  10  -1220.0   +28.0j    |H| = 1220.3   angle +178.7 deg
bin  11  -1004.0   +25.0j    |H| = 1004.3   angle +178.6 deg
bin  12  -1264.0   +64.0j    |H| = 1265.6   angle +177.1 deg
bin  13  -1448.0   +99.0j    |H| = 1451.4   angle +176.1 deg
```

Smooth magnitude across frequency and monotonically advancing phase (the classic multipath-plus-timing-offset linear phase ramp) are themselves strong evidence that the unpacking is right: a wrong bit alignment produces values indistinguishable from white noise.

Magnitudes around the DC null (bins 26–33):

```
chain0: [1553.6, 2229.3, 2854.9, 3106.7, 3160.7, 2608.9,    0.0,  839.9]
chain1: [ 667.7, 1427.1, 1809.1, 2465.5, 3081.1, 3161.8,    0.0, 2659.8]
                                                     ^ bin 32 = subband DC, forced to 0
```

### 7.1 Record cadence

On the sample, consecutive `timestamp` deltas were, in microseconds:

```
408062 411235 411814 405938 409073 103420 306258 410322
194944 523183 409205 415401 403776 409696 409646
```

Most of them are close to an integer multiple of ~102 ms; a few are not (the list contains ratios of roughly 1.9× and 5.1×). The capture periodicity configured through debugfs was 100 ms, but only ~16 of ~56 triggers produced a record — the rest were dropped upstream (peer in powersave, WMI TX status not OK, or PPDU-ID correlation failure), all of which the driver counts in `tx_peer_status_cfr_fail`, `tx_evt_status_cfr_fail` and `tx_dbr_lookup_fail`. Net yield on that run: 16 records over 5.63 s ≈ **~2-3 Hz effective** for this associated phone peer, roughly 29% of triggers. Your rate will differ with peer, traffic and channel conditions — measure it rather than assuming the configured periodicity, especially if you are porting an algorithm whose window lengths were tuned at tens of Hz.

---

## 8. Reference parser

Self-contained; NumPy is the only dependency.

```python
import struct
import numpy as np

START_MAGIC = 0xDEADBEAF
END_MAGIC   = 0xBEAFDEAD
HDR_LEN     = 108            # 16 B csi_cfr_header preamble + 92 B cfr_metadata
DMA_HDR_LEN = 8

_HDR  = struct.Struct('<IIBBBBI')                    # 16 B
_META = struct.Struct('<6sBBBBHHHBBBBII8i8HI8BI')    # 92 B
_DMA  = struct.Struct('<HHHH')                       # 8 B
assert _HDR.size == 16 and _META.size == 92 and _DMA.size == 8


def _bits(v, lo, hi):
    return (v >> lo) & ((1 << (hi - lo + 1)) - 1)


def decode_iq(iq, n_chains, grid):
    """64-bit LE word = 2 tones. Re=[27:14]/[59:46], Im=[13:0]/[45:32], 14-bit signed.
    Returns complex128 of shape (n_chains, grid); layout is chain-major."""
    w = np.frombuffer(iq, dtype='<u8')

    def f(lo):
        v = ((w >> np.uint64(lo)) & np.uint64(0x3FFF)).astype(np.int64)
        return np.where(v >= 8192, v - 16384, v)      # 14-bit sign extend

    c = np.empty(2 * w.size, dtype=np.complex128)
    c[0::2] = f(14) + 1j * f(0)
    c[1::2] = f(46) + 1j * f(32)
    return c.reshape(n_chains, grid)


def parse_records(buf, off=0):
    """Yield one dict per CFR record. `buf` is the raw relayfs byte stream."""
    n = len(buf)
    while off + HDR_LEN + 4 <= n:
        magic, vendor, mver, dver, chip, plat, mlen = _HDR.unpack_from(buf, off)
        if magic != START_MAGIC:
            raise ValueError('bad start magic 0x%08x at %d' % (magic, off))
        m = _META.unpack_from(buf, off + 16)
        (peer, status, cap_bw, ch_bw, phym, prim20, cf1, cf2,
         cap_mode, cap_type, sts, nrx, ts, length) = m[:14]
        rssi, phase, cfo, agc, rxts = (list(m[14:22]), list(m[22:30]),
                                       m[30], list(m[31:39]), m[39])
        if off + HDR_LEN + length + 4 > n:
            break                       # truncated tail: keep bytes, resume next read()
        i0, i1, swpid, ppdu = _DMA.unpack_from(buf, off + HDR_LEN)
        n_chains = _bits(i1, 9, 11) + 1                       # field is 0-based
        grid = (length - DMA_HDR_LEN) // (4 * n_chains)       # never trust TONES_IN_*
        tail, = struct.unpack_from('<I', buf, off + HDR_LEN + length)
        if tail != END_MAGIC:
            raise ValueError('bad end magic 0x%08x at %d' % (tail, off))
        iq = buf[off + HDR_LEN + DMA_HDR_LEN: off + HDR_LEN + length]
        yield dict(
            offset=off, record_len=HDR_LEN + length + 4,
            vendorid=vendor, meta_version=mver, data_version=dver,
            chip_type=chip, platform_type=plat, meta_len=mlen,
            peer=':'.join('%02x' % b for b in peer), status=status,
            capture_bw=cap_bw, channel_bw=ch_bw, phy_mode=phym,
            prim20_chan=prim20, center_freq1=cf1, center_freq2=cf2,
            capture_mode=cap_mode, capture_type=cap_type, sts_count=sts,
            num_rx_chain=nrx, timestamp_us=ts, length=length,
            chain_rssi=rssi, chain_phase=phase, cfo=cfo, agc_gain=agc,
            rx_start_ts=rxts,
            dma_tag=_bits(i0, 0, 7), dma_hdr_len=_bits(i0, 8, 13),
            upload_done=_bits(i1, 0, 0), dma_capture_type=_bits(i1, 1, 3),
            preamble=_bits(i1, 4, 5), nss=_bits(i1, 6, 8),
            n_chains=n_chains, upload_bw=_bits(i1, 12, 14),
            sw_peer_id_valid=_bits(i1, 15, 15), sw_peer_id=swpid, ppdu_id=ppdu,
            grid=grid, csi=decode_iq(iq, n_chains, grid))
        off += HDR_LEN + length + 4


def usable_bins(grid, cf1_mhz, prim20_mhz):
    """The 52 usable bins of the primary 20 MHz, natural FFT order, DC null removed."""
    c = int(round((prim20_mhz - cf1_mhz) / 0.3125)) % grid
    return [(c + d) % grid for d in range(-26, 27) if d != 0]


def subband_centers(grid):
    """FFT-bin index of every 20 MHz subband centre in the natural-order grid."""
    n20 = grid // 64
    return ([((k * 64 + 32) % grid) for k in range(n20 // 2)] +
            [((-(k * 64 + 32)) % grid) for k in range(n20 // 2)])
```

Usage against a dumped stream:

```python
raw  = open('cfr_capture.bin', 'rb').read()
recs = list(parse_records(raw))
r    = recs[0]
bins = usable_bins(r['grid'], r['center_freq1'], r['prim20_chan'])
H    = r['csi'][:, bins]            # shape (n_chains, 52), garbage-free
```

---

## 9. Implementation checklist

1. **Read as a stream.** `cfr_capture` is a relayfs channel; a `read()` may split mid-record. Break out when `off + HDR_LEN + length + 4 > len(buf)`, carry the remainder forward, and concatenate with the next read.
2. **Validate both magics on every record.** Start `0xDEADBEAF` at offset 0, end `0xBEAFDEAD` at `108 + length`. A mismatch means you have lost framing; do not try to resync by guessing — rescan for the start magic.
3. **Also check `cfr_metadata_len == 92`, `cfr_metadata_version == 4`, `cfr_data_version == 1`** before trusting any metadata offset.
4. **`n_chains = NUM_CHAINS field + 1`.** The bitfield is 0-based.
5. **Compute `grid = (length - 8) // (4 * n_chains)`.** Never use `TONES_IN_*` as a tone count — those constants are bytes per chain.
6. **Unpack I/Q with 14-bit extraction**, not interleaved `int16`. Sign-extend from bit 13; every component then lies in `[-8192, +8191]`.
7. **Treat the payload as chain-major**: chain 0's whole grid, then chain 1's.
8. **Mask the guard region.** Keep only subband centre ±26, drop the centre (DC null), and never touch centre+27..+37 — those bins contain uninitialised garbage, reaching amplitudes `|I + jQ|` of ~7000–8200 on the sample, that varies record to record.
9. **`cfo_measurement` and `rx_start_ts` are always 0; `chain_phase` was `0xffff` throughout.** Do not build CFO or phase correction on them. Derive CFO from the CSI phase slope instead.
10. **Use metadata `timestamp` for timing** — u32 microseconds on the firmware clock, wrapping about every 71.6 minutes. It is not host time and cannot be compared to `CLOCK_REALTIME` without an offset estimate.
11. **Normalise amplitude with `agc_gain` and `chain_rssi`.** A single AGC step rescales the entire CSI vector; on the sample `agc_gain` was pinned at 62 so the observed frame-to-frame amplitude swings were genuine channel variation, but that will not hold in general. Compensate before feeding anything variance-based.
12. **Measure your real record rate** rather than trusting the configured periodicity. On the test link (an associated phone peer), 100 ms periodicity yielded ~2-3 Hz.
