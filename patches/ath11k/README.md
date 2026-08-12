# ath11k CFR backport patches

Backports of the six mainline Linux commits that added CFR (Channel Frequency
Response) capture to the `ath11k` driver, first merged in **Linux v7.0
(February 2026)**. They are adapted to apply on an **OpenWrt `mac80211`
backports tree (~6.18)**.

> **These are a reference, not a drop-in.** They were shaped for one specific
> tree (an OpenWrt IPQ807x NSS build). Expect to re-port several hunks for a
> different kernel / backports version — see
> [`../../docs/backport-howto.md`](../../docs/backport-howto.md) for the
> adaptation points that tend to drift.

**License:** GPL-2.0-only (derived from the Linux kernel). Original authors
retain copyright; the `From:` and `Signed-off-by:` headers are preserved in
each patch. The backport adaptations are likewise GPL-2.0-only.

| patch | upstream commit | subject |
|-------|-----------------|---------|
| `999-951-...-init.patch`          | `9b2e3b4ebec7` | wifi: ath11k: Add initialization and deinitialization |
| `999-952-...-debugfs.patch`       | `9754d4ba4df7` | wifi: ath11k: Register debugfs for CFR configuration |
| `999-953-...-unassoc.patch`       | `b3d43d890399` | wifi: ath11k: Add support unassociated client CFR |
| `999-954-...-relayfs.patch`       | `c1bf6959dd81` | wifi: ath11k: Register relayfs entries for CFR dump |
| `999-955-...-dbr-event.patch`     | `99cf756831d2` | wifi: ath11k: Register DBR event handler for CFR data |
| `999-956-...-capture-event.patch` | `ca765beda708` | wifi: ath11k: Register handler for CFR capture event |

The `999-` prefix and ordering follow OpenWrt's `package/kernel/mac80211`
patch convention; drop them into `patches/nss/ath11k/` (or your tree's
equivalent) and apply in numeric order.
