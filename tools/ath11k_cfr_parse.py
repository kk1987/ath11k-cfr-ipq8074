"""Minimal, dependency-light parser for the ath11k (IPQ8074) CFR relayfs stream.

Record layout (all little-endian, structs are __packed):

  off  size  field
  ---- ----  -------------------------------------------------------------
     0    4  start_magic_num      = 0xDEADBEAF
     4    4  vendorid             = 0x008CFDF0 (VENDOR_QCA)
     8    1  cfr_metadata_version = 4  (ATH11K_CFR_META_VERSION_4)
     9    1  cfr_data_version     = 1  (ATH11K_CFR_DATA_VERSION_1)
    10    1  chip_type            = ar->ab->hw_rev (0 = ATH11K_HW_IPQ8074)
    11    1  platform_type        = 2 (PLATFORM_TYPE_ARM)
    12    4  cfr_metadata_len     = 92 (sizeof(struct cfr_metadata))
  --- struct cfr_metadata (92 B) ---------------------------------------
    16    6  peer_addr[6]
    22    1  status
    23    1  capture_bw     (BW of the ACK: 0=20 1=40 2=80 3=160)
    24    1  channel_bw     (BW of the upload grid, from CFIR DMA hdr)
    25    1  phy_mode       (cached wmi_phy_mode from peer assoc)
    26    2  prim20_chan    (MHz)
    28    2  center_freq1   (MHz)
    30    2  center_freq2   (MHz)
    32    1  capture_mode   (0=LEGACY_ACK 1=DUP_LEGACY_ACK 2=HT 3=VHT)
    33    1  capture_type   (= capture_method; 0 = QoS-NULL ACK)
    34    1  sts_count
    35    1  num_rx_chain
    36    4  timestamp      (u32, firmware us)
    40    4  length         (bytes of payload = 8 + TONES_IN_<bw> * n_chains)
    44   32  chain_rssi[8]  (s32 dBm, -128 = unused chain)
    76   16  chain_phase[8] (u16)
    92    4  cfo_measurement   <-- NEVER filled by the driver, always 0
    96    8  agc_gain[8]    (u8)
   104    4  rx_start_ts       <-- NEVER filled by the driver, always 0
  --- struct ath11k_cfr_dma_hdr (8 B), first bytes of the payload -------
   108    2  info0   TAG=[7:0]  LEN=[13:8]
   110    2  info1   UPLOAD_DONE=[0] CAPTURE_TYPE=[3:1] PREAMBLE=[5:4]
                     NSS=[8:6] NUM_CHAINS=[11:9] UPLOAD_PKT_BW=[14:12]
                     SW_PEER_ID_VALID=[15]
   112    2  sw_peer_id
   114    2  phy_ppdu_id
  --- I/Q payload (length-8 bytes) --------------------------------------
   116  ...  256-bit ... 64-bit LE words, 2 tones per word:
              tone(2n)  : Im = bits[13:0],  Re = bits[27:14]  (14-bit signed)
              tone(2n+1): Im = bits[45:32], Re = bits[59:46]
              bits[31:28] / [63:60] are sign replicas of bit27 / bit59.
              Layout is chain-major: chain0 grid, then chain1 grid, ...
  --- tail --------------------------------------------------------------
  108+len 4  end magic = 0xBEAFDEAD
"""
import struct
import numpy as np

START_MAGIC = 0xDEADBEAF
END_MAGIC   = 0xBEAFDEAD
HDR_LEN     = 108            # 16 B csi_cfr_header preamble + 92 B cfr_metadata
DMA_HDR_LEN = 8

_HDR  = struct.Struct('<IIBBBBI')
_META = struct.Struct('<6sBBBBHHHBBBBII8i8HI8BI')
_DMA  = struct.Struct('<HHHH')
assert _HDR.size == 16 and _META.size == 92 and _DMA.size == 8

# driver constants: value == BYTES PER CHAIN, tone grid = value // 4
TONES_IN = {0: 256, 1: 512, 2: 1024, 3: 2048}     # keyed by UPLOAD_PKT_BW


def _bits(v, lo, hi):
    return (v >> lo) & ((1 << (hi - lo + 1)) - 1)


def parse_records(buf, off=0):
    """Yield dicts, one per CFR record. `buf` is the raw relayfs byte stream."""
    n = len(buf)
    while off + HDR_LEN + 4 <= n:
        magic, vendor, mver, dver, chip, plat, mlen = _HDR.unpack_from(buf, off)
        if magic != START_MAGIC:
            raise ValueError('bad start magic 0x%08x at %d' % (magic, off))
        (peer, status, cap_bw, ch_bw, phym, prim20, cf1, cf2, cap_mode,
         cap_type, sts, nrx, ts, length) = _META.unpack_from(buf, off + 16)[:14]
        m = _META.unpack_from(buf, off + 16)
        rssi, phase, cfo, agc, rxts = list(m[14:22]), list(m[22:30]), m[30], list(m[31:39]), m[39]
        if off + HDR_LEN + length + 4 > n:
            break                                     # truncated tail record
        i0, i1, swpid, ppdu = _DMA.unpack_from(buf, off + HDR_LEN)
        n_chains = _bits(i1, 9, 11) + 1
        bw       = _bits(i1, 12, 14)
        grid     = (length - DMA_HDR_LEN) // (4 * n_chains)
        iq       = buf[off + HDR_LEN + DMA_HDR_LEN: off + HDR_LEN + length]
        tail,    = struct.unpack_from('<I', buf, off + HDR_LEN + length)
        if tail != END_MAGIC:
            raise ValueError('bad end magic 0x%08x at %d' % (tail, off))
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
            n_chains=n_chains, upload_bw=bw,
            sw_peer_id_valid=_bits(i1, 15, 15), sw_peer_id=swpid, ppdu_id=ppdu,
            csi=decode_iq(iq, n_chains, grid), grid=grid)
        off += HDR_LEN + length + 4


def decode_iq(iq, n_chains, grid):
    """-> complex128 array, shape (n_chains, grid)."""
    w = np.frombuffer(iq, dtype='<u8')

    def f(lo):
        v = ((w >> np.uint64(lo)) & np.uint64(0x3FFF)).astype(np.int64)
        return np.where(v >= 8192, v - 16384, v)          # 14-bit sign extend

    c = np.empty(2 * w.size, dtype=np.complex128)
    c[0::2] = f(14) + 1j * f(0)                            # Re=[27:14] Im=[13:0]
    c[1::2] = f(46) + 1j * f(32)                           # Re=[59:46] Im=[45:32]
    return c.reshape(n_chains, grid)


def subband_centers(grid):
    """FFT-bin index of each 20 MHz subband centre in the natural-order grid."""
    n20 = grid // 64
    # bins are natural FFT order: 0 = center_freq1, +k up, 256-k down
    return [((k * 64 + 32) % grid) for k in range(n20 // 2)] + \
           [((-(k * 64 + 32)) % grid) for k in range(n20 // 2)]


def usable_bins(grid, center):
    """53 legacy-occupied bins (centre +/-26) around one 20 MHz subband."""
    return [(center + d) % grid for d in range(-26, 27)]


if __name__ == '__main__':
    import sys
    raw = open(sys.argv[1], 'rb').read()
    recs = list(parse_records(raw))
    print('file %d B -> %d records of %d B' % (len(raw), len(recs), recs[0]['record_len']))
    r = recs[0]
    for k in ('peer', 'status', 'capture_bw', 'channel_bw', 'phy_mode', 'prim20_chan',
              'center_freq1', 'capture_mode', 'capture_type', 'sts_count', 'num_rx_chain',
              'timestamp_us', 'length', 'chain_rssi', 'agc_gain', 'cfo', 'rx_start_ts',
              'preamble', 'nss', 'n_chains', 'upload_bw', 'grid', 'ppdu_id'):
        print('  %-14s %s' % (k, r[k]))
    csi = r['csi']
    print('  csi.shape       ', csi.shape)
    c0 = subband_centers(r['grid'])[0]
    bins = usable_bins(r['grid'], c0)
    print('  primary subband centre bin', c0, '-> occupied bins', bins[0], '..', bins[-1])
    print('  first 8 complex values (chain0, bins %d..%d):' % (bins[0], bins[7]))
    for b in bins[:8]:
        z = csi[0, b]
        print('     bin %3d  %+8.1f %+8.1fj' % (b, z.real, z.imag))
    print('  amplitudes chain0 bins %d..%d: %s' % (bins[20], bins[27],
          np.round(np.abs(csi[0, bins[20:28]]), 1)))
    print('  amplitudes chain1 bins %d..%d: %s' % (bins[20], bins[27],
          np.round(np.abs(csi[1, bins[20:28]]), 1)))
    ts = np.array([x['timestamp_us'] for x in recs])
    print('  timestamp deltas (us):', np.diff(ts))
