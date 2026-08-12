#!/usr/bin/env python3
"""gonogo.py — the ONE decisive test: can ath11k CFR tell motion from stillness?

Reuses ../../tools/ath11k_cfr_parse.py to decode labelled CFR captures, rebuilds
the detector metric — the *moving variance* of the per-frame spatial turbulence
over 12 selected subcarriers — and asks the only question that matters:

    can that metric separate "someone moving" from "empty house"?

Verdict is d' (separability) + ROC-AUC on the metric distributions.  Also prints
the noise-floor diagnostics (per-tone frame-to-frame relative std; spatial CV)
that decide whether we are measuring the room or the ~40% per-capture noise.

Usage
-----
  # single file, diagnostics only (no verdict):
  python3 gonogo.py --active data/cfr-active-*.bin

  # the go/no-go (run after you also have an empty-house capture):
  python3 gonogo.py --empty data/cfr-empty-*.bin --active data/cfr-active-*.bin

Notes
  * scale-lock is irrelevant here: d'/AUC are scale-invariant, so a wrong global
    k cannot fake or hide separability.
  * window=100 frames; the winning variant is avg2ch_cv — see ../README.md.
"""
import argparse, glob, importlib.util, os, sys
import numpy as np

# The 0xDEADBEAF parser shipped in this repo (tools/ath11k_cfr_parse.py).
RECON = os.environ.get("RECON", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "ath11k_cfr_parse.py"))
DEFAULT_SUBCARRIERS = [12, 14, 16, 18, 20, 24, 28, 36, 40, 44, 48, 52]  # slots
TONE_SPACING_MHZ = 0.3125
WINDOW = 100


def _load_parser():
    spec = importlib.util.spec_from_file_location("cfr", RECON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _target_bins(prim20, cf1, grid):
    c0 = int(round((prim20 - cf1) / TONE_SPACING_MHZ)) % grid
    return [(c0 + (s - 32)) % grid for s in DEFAULT_SUBCARRIERS]  # center-aligned


def _rolling_var(x, w):
    """Population (ddof=0) rolling variance; returns len(x)-w+1 samples."""
    if len(x) < w:
        return np.empty(0)
    c1 = np.concatenate([[0.0], np.cumsum(x)])
    c2 = np.concatenate([[0.0], np.cumsum(x * x)])
    s1 = c1[w:] - c1[:-w]
    s2 = c2[w:] - c2[:-w]
    return s2 / w - (s1 / w) ** 2


def _auc(neg, pos):
    """Mann-Whitney AUC = P(metric_active > metric_empty). 0.5 = no separation."""
    n0, n1 = len(neg), len(pos)
    if n0 == 0 or n1 == 0:
        return float("nan")
    allv = np.concatenate([neg, pos])
    order = np.argsort(allv, kind="mergesort")
    sv = allv[order]
    ranks = np.empty(len(allv), float)
    i, N = 0, len(allv)
    while i < N:
        j = i
        while j + 1 < N and sv[j + 1] == sv[i]:
            j += 1
        ranks[order[i:j + 1]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return (ranks[n0:].sum() - n1 * (n1 + 1) / 2.0) / (n0 * n1)


def _dprime(neg, pos):
    vn, vp = np.var(neg), np.var(pos)
    denom = np.sqrt(0.5 * (vn + vp)) or float("nan")
    return (np.mean(pos) - np.mean(neg)) / denom


def load(path, peer=None):
    cfr = _load_parser()
    buf = open(path, "rb").read()
    recs = list(cfr.parse_records(buf))
    if not recs:
        raise SystemExit(f"no records in {path}")
    if peer is None:  # dominant peer
        from collections import Counter
        peer = Counter(r["peer"] for r in recs).most_common(1)[0][0]
    recs = [r for r in recs if r["peer"] == peer]
    recs.sort(key=lambda r: r["timestamp_us"])
    prim20, cf1, grid, nch = (recs[0][k] for k in ("prim20_chan", "center_freq1", "grid", "n_chains"))
    bins = _target_bins(prim20, cf1, grid)

    # per-frame amplitude at the 12 slots, per chain
    A = np.array([np.abs(r["csi"][:, bins]) for r in recs])          # (N, nch, 12)
    ts = np.array([r["timestamp_us"] for r in recs], dtype=np.int64)
    dt = np.diff(ts) % (1 << 32)
    fps = 1e6 / np.median(dt[dt > 0]) if len(dt) else float("nan")

    # turbulence (spatial std over 12 slots), per chain + 2-chain-avg.
    #   raw  = std           (matches ESPectre use_cv_normalization=False)
    #   _cv  = std / mean     (scale-invariant => immune to AGC global step;
    #                          use to tell real motion from an AGC-jump artifact)
    turb = {}
    for ci in range(min(nch, 2)):
        s = A[:, ci, :]
        turb[f"chain{ci}"] = s.std(axis=1)
        turb[f"chain{ci}_cv"] = s.std(axis=1) / (s.mean(axis=1) + 1e-9)
    if nch >= 2:
        m = (A[:, 0, :] + A[:, 1, :]) / 2.0
        turb["avg2ch"] = m.std(axis=1)
        turb["avg2ch_cv"] = m.std(axis=1) / (m.mean(axis=1) + 1e-9)

    # AGC distribution — a mid-capture jump inflates the RAW metric (not the _cv)
    from collections import Counter
    agc_ctr = Counter(tuple(r["agc_gain"][:nch]) for r in recs)
    agc_frac = {k: v / len(recs) for k, v in agc_ctr.most_common()}

    # noise-floor diagnostic: per-tone frame-to-frame relative std (the ~0.40)
    tone_rel = []
    for ci in range(min(nch, 2)):
        s = A[:, ci, :]                                             # (N,12)
        tone_rel.append(np.median(s.std(axis=0) / (s.mean(axis=0) + 1e-9)))
    spatial_cv = float(np.median(A[:, 0, :].std(axis=1) / (A[:, 0, :].mean(axis=1) + 1e-9)))

    return dict(path=path, peer=peer, n=len(recs), fps=fps, grid=grid, nch=nch,
                prim20=prim20, cf1=cf1, bins=bins, turb=turb, agc_frac=agc_frac,
                rssi=np.median([r["chain_rssi"][0] for r in recs]),
                tone_rel=tone_rel, spatial_cv=spatial_cv)


def describe(tag, d):
    print(f"\n[{tag}] {os.path.basename(d['path'])}")
    print(f"  peer={d['peer']}  records={d['n']}  eff_fps={d['fps']:.1f}  "
          f"grid={d['grid']}  chains={d['nch']}  chain0_rssi={d['rssi']:.0f} dBm")
    agc_str = ', '.join(f"{k}:{v*100:.0f}%" for k, v in d['agc_frac'].items())
    print(f"  agc_gain mix: {agc_str}  (>1 value => AGC jumped; RAW metric inflated, trust _cv)")
    print(f"  NOISE FLOOR — per-tone frame-to-frame rel std: "
          f"{', '.join(f'ch{i}={v:.3f}' for i, v in enumerate(d['tone_rel']))}  "
          f"(>~0.3 => measurement-noise dominated)")
    print(f"  spatial CV (chain0): {d['spatial_cv']:.3f}")
    for k, s in d["turb"].items():
        mv = _rolling_var(s, WINDOW)
        print(f"  turb[{k}]  mean={s.mean():.3f}  |  MVS metric (win{WINDOW}) "
              f"median={np.median(mv):.4f}  p95={np.percentile(mv,95):.4f}")


def verdict(empty, active, variants):
    print("\n================  GO / NO-GO  ================")
    print(f"{'variant':11}  {'d-prime':>8}  {'ROC-AUC':>8}  {'empty MVS med':>13}  {'active MVS med':>14}")
    rows, best_cv, best_raw = [], (-1, None), (-1, None)
    for v in variants:
        me, ma = _rolling_var(empty["turb"][v], WINDOW), _rolling_var(active["turb"][v], WINDOW)
        dp, auc = _dprime(me, ma), _auc(me, ma)
        rows.append((v, dp, auc, np.median(me), np.median(ma)))
        tgt = "best_cv" if v.endswith("_cv") else "best_raw"
        if not np.isnan(auc):
            if v.endswith("_cv") and auc > best_cv[0]:
                best_cv = (auc, v)
            elif not v.endswith("_cv") and auc > best_raw[0]:
                best_raw = (auc, v)
        print(f"{v:11}  {dp:8.2f}  {auc:8.3f}  {np.median(me):13.4f}  {np.median(ma):14.4f}")
    print("---------------------------------------------")
    # The CV variant is confound-free (immune to the AGC global step), so the
    # verdict is anchored on it; RAW is shown only for context.
    bauc, bv = best_cv if best_cv[1] else best_raw
    braw, brv = best_raw
    if best_cv[1]:
        print(f"  [anchor] CV variant (AGC-immune): best '{bv}' AUC={bauc:.3f}")
    if brv:
        print(f"  [context] RAW variant: best '{brv}' AUC={braw:.3f}"
              + ("  ⚠️ RAW≫CV => separation is largely an AGC-jump artifact, not motion"
                 if braw - bauc > 0.10 else ""))
    print("- - - - - - - - - - - - - - - - - - - - - - -")
    if bauc >= 0.80:
        print(f"  ✅ GO — AGC-immune AUC={bauc:.3f} (>=0.80). MVS separates motion from empty. "
              f"Proceed; use variant '{bv}'.")
    elif bauc >= 0.65:
        print(f"  ⚠️ MARGINAL — AGC-immune AUC={bauc:.3f}. Weak; try low-pass / per-M-frame "
              f"averaging / a closer-stronger peer before committing.")
    else:
        print(f"  ❌ NO-GO — AGC-immune AUC={bauc:.3f} (<0.65). Metric does not track presence "
              f"on this link; ~40% noise floor dominates. Revisit peer/geometry, or fall back "
              f"to the ESP32 route (feasibility §5.3).")
    print("=============================================")
    return rows


def maybe_plot(empty, active, variants, out):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        print(f"\n(matplotlib unavailable: {e} — skipping plot)")
        return
    v = variants[0]
    fig, ax = plt.subplots(2, 2, figsize=(13, 8))
    for d, c, lab in ((empty, "tab:blue", "empty"), (active, "tab:red", "active")):
        if d is None:
            continue
        s = d["turb"][v]
        ax[0, 0].plot(s[:2000], c, alpha=.7, lw=.6, label=lab)
        mv = _rolling_var(s, WINDOW)
        ax[0, 1].plot(mv[:2000], c, alpha=.7, lw=.6, label=lab)
        ax[1, 0].hist(mv, 80, color=c, alpha=.5, density=True, label=lab)
        xs = np.sort(mv)
        ax[1, 1].plot(xs, np.linspace(0, 1, len(xs)), c, label=lab)
    ax[0, 0].set_title(f"turbulence  [{v}]"); ax[0, 0].legend()
    ax[0, 1].set_title(f"MVS metric = moving var (win {WINDOW})"); ax[0, 1].legend()
    ax[1, 0].set_title("MVS metric distribution"); ax[1, 0].set_xlabel("metric"); ax[1, 0].legend()
    ax[1, 1].set_title("MVS metric CDF (separation = horizontal gap)"); ax[1, 1].legend()
    fig.tight_layout(); fig.savefig(out, dpi=110)
    print(f"\nplot -> {out}")


def _resolve(p):
    if p is None:
        return None
    hits = sorted(glob.glob(p))
    if not hits:
        raise SystemExit(f"no file matches {p}")
    return hits[-1]  # newest if a glob


def main():
    global WINDOW
    ap = argparse.ArgumentParser()
    ap.add_argument("--empty")
    ap.add_argument("--active")
    ap.add_argument("--peer", default=None)
    ap.add_argument("--window", type=int, default=WINDOW)
    a = ap.parse_args()
    WINDOW = a.window
    if not (a.empty or a.active):
        ap.error("give --empty and/or --active")

    empty = load(_resolve(a.empty), a.peer) if a.empty else None
    active = load(_resolve(a.active), a.peer) if a.active else None
    if empty:
        describe("empty", empty)
    if active:
        describe("active", active)

    if empty and active:
        order = ("chain0", "chain1", "avg2ch", "chain0_cv", "chain1_cv", "avg2ch_cv")
        variants = [v for v in order if v in empty["turb"] and v in active["turb"]]
        verdict(empty, active, variants)
        out = os.path.join(os.path.dirname(os.path.abspath(active["path"])), "gonogo.png")
        maybe_plot(empty, active, variants, out)
    else:
        print("\n(only one label loaded — capture the other to get a verdict)")


if __name__ == "__main__":
    main()
