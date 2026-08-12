#!/usr/bin/env python3
"""sleepwake_report.py — read sleepwatchd's CSV and call the sleep/wake times.

The overnight sleep block = the longest run of "inactive" cycles. Its start is
"went to sleep", its end (first active cycle after) is "first person up".

Usage:
  # pull the log off the router and analyse:
  ssh root@<router-ip> 'cat /var/log/sleepwatch.csv' > sleepwatch.csv
  python3 sleepwake_report.py sleepwatch.csv

Times are printed in your local timezone (the CSV stores a UTC epoch).
"""
import csv, sys, time, os
import numpy as np

GATE = 0.30            # active if frac_active > GATE (matches sleepwatchd)
SMOOTH = 3             # median-smooth the active flag (kills single-cycle blips)
MIN_SLEEP_MIN = 30     # a qualifying sleep block must be >= this many minutes


def load(path):
    ep, frac, act = [], [], []
    with open(path) as f:
        for row in csv.DictReader(f):
            ep.append(float(row["epoch"])); frac.append(float(row["frac_active"]))
            act.append(int(row["active"]))
    return np.array(ep), np.array(frac), np.array(act)


def med_smooth(x, w):
    if len(x) < w:
        return x.copy()
    out = x.copy().astype(float)
    h = w // 2
    for i in range(h, len(x) - h):
        out[i] = np.median(x[i - h:i + h + 1])
    return out


def lt(epoch):
    return time.strftime("%a %H:%M", time.localtime(epoch))


def longest_quiet(ep, active_sm):
    """Return (start_idx, end_idx) of the longest contiguous inactive run."""
    best = (0, -1, -1.0)     # len_sec, s, e
    i, n = 0, len(active_sm)
    while i < n:
        if active_sm[i] <= 0:                 # inactive (0) or gap(-1/-2 treated quiet)
            j = i
            while j + 1 < n and active_sm[j + 1] <= 0:
                j += 1
            dur = ep[j] - ep[i]
            if dur > best[0]:
                best = (dur, i, j)
            i = j + 1
        else:
            i += 1
    return best[1], best[2], best[0]


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: sleepwake_report.py <sleepwatch.csv>")
    ep, frac, act = load(sys.argv[1])
    if len(ep) < 3:
        sys.exit("not enough rows yet")
    # active from frac with the gate; -1/-2 (gap/error) kept as their own marker
    active = np.where(act < 0, act, (frac > GATE).astype(int))
    active_sm = med_smooth(np.where(active < 0, 0, active), SMOOTH)

    span_h = (ep[-1] - ep[0]) / 3600.0
    n_active = int((active == 1).sum()); n_gap = int((act < 0).sum())
    print(f"rows={len(ep)}  span={span_h:.1f} h  [{lt(ep[0])} -> {lt(ep[-1])}]  "
          f"active_cycles={n_active}  gaps={n_gap}")

    s, e, dur = longest_quiet(ep, active_sm)
    if dur < MIN_SLEEP_MIN * 60:
        print(f"no quiet block >= {MIN_SLEEP_MIN} min yet "
              f"(longest so far {dur/60:.0f} min) — likely still awake / too little data.")
    else:
        sleep_t = ep[s]
        wake_i = e + 1
        print("\n================  SLEEP / WAKE  ================")
        print(f"  went to sleep  ~ {lt(sleep_t)}   (last activity before the quiet block)")
        if wake_i < len(ep):
            print(f"  first up       ~ {lt(ep[wake_i])}   (first activity after the quiet block)")
            print(f"  slept          ~ {(ep[wake_i]-sleep_t)/3600.0:.1f} h")
        else:
            print("  first up       — not yet (still quiet at end of log)")
        print("================================================")

    # optional plot
    try:
        import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
        hrs = (ep - ep[0]) / 3600.0
        fig, ax = plt.subplots(figsize=(13, 4))
        ax.plot(hrs, frac, "tab:purple", lw=.8, label="frac_active")
        ax.axhline(GATE, color="gray", ls="--", lw=.8, label=f"gate {GATE}")
        if dur >= MIN_SLEEP_MIN * 60:
            ax.axvspan((ep[s]-ep[0])/3600, (ep[e]-ep[0])/3600, color="tab:blue", alpha=.15, label="sleep block")
        # relabel x ticks as local clock time
        xt = np.linspace(0, hrs[-1], min(12, len(hrs)))
        ax.set_xticks(xt); ax.set_xticklabels([lt(ep[0] + t*3600) for t in xt], rotation=45, ha="right")
        ax.set_ylabel("fraction of window with motion"); ax.set_title("sleepwatch — overnight activity")
        ax.legend(loc="upper right")
        out = os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), "sleepwake.png")
        fig.tight_layout(); fig.savefig(out, dpi=110)
        print(f"\nplot -> {out}")
    except Exception as e:
        print(f"(plot skipped: {e})")


if __name__ == "__main__":
    main()
