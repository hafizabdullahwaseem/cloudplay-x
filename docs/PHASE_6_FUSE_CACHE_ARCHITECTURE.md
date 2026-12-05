# Phase 6 — FUSE read-through cache: architecture (DESIGN ONLY)

> **Status: not implemented.** Nothing in this repository mounts a FUSE
> filesystem, streams ranges from the cloud, or caches on read.
> The existing `rclone mount` wrapper (`src/core/rclone.py: mount`) is a
> plain mount of the remote: its read caching, if any, is rclone's own VFS
> cache and is **not** integrated with CloudPlay X's database, budget,
> LRU, locks or SHA-256 baselines. This document describes what Phase 6
> would build and how it would be tested. It must not be cited as a feature.

## 1. Goals and non-goals

Goals: open a cloud-backed game or model through a normal path; serve reads
from local blocks when present, fetch missing byte ranges on demand, keep
the cache inside the budget, never corrupt or lose cloud originals.

Non-goals (Phase 6.0): write-back of arbitrary edits to the cloud
(see §9), multi-user sharing, kernel modules, replacing the Phase 5 explicit
pin flow (it stays; FUSE adds on-demand reads beside it).

Hard constraints inherited from Phases 5.1/5.2: never delete cloud
originals; never follow symlinks in destructive cache operations; budget and
free-disk reserve are enforced against **physical** usage; no data outside
the cache directory is ever touched; 2.8 GiB RAM target.

## 2. Components

| Component | Responsibility |
|---|---|
| `cloudplayx-fuse` (Python, `fusepy` or `pyfuse3`; dependency decision needs approval) | VFS operations: `lookup/getattr/readdir/open/read/release`; never blocks on the network inside the FUSE thread pool without a timeout |
| Block store | Fixed-size blocks (default 4 MiB; 1 MiB for small files) as files under `cache/blocks/<asset>/<n>` with a sparse index in SQLite |
| Fetcher | Range reads from the remote (`rclone cat --offset --count`, or `rclone serve` + HTTP range) with a bounded worker pool (default 2 on this hardware) |
| Cache manager | Existing `StorageManager` budget/LRU/locks/physical accounting, extended to block granularity |
| Manifest service | Phase 5.2 manifests describe directory assets; FUSE exposes them as a read-only tree |
| Prefetcher | Sequential read-ahead, low priority, cancellable |

## 3. Data model additions (migration 6, with the Phase 5.2 pre-migration backup)

* `fuse_blocks(asset_type, asset_id, file_path, block_no, length, sha256, state, last_accessed_at, access_count, lru_locked)`
  with `state ∈ {absent, fetching, ready, failed}`.
* A block is registered only after its bytes are on disk and (if a manifest
  hash exists for the *whole* file) the file is later verified end-to-end.
* `last_accessed_at` becomes a true measure of use here (reads are observed),
  replacing the Phase 5.2 "app-recorded, estimated" recency.

## 4. Read path

`open(path)`: resolve through the manifest; refuse paths not in it; return a
handle. No network I/O.

`read(handle, offset, size)`:
1. Map `[offset, offset+size)` to block numbers.
2. For each block: **hit** → `pread` from the block file, bump LRU timestamp
   (batched, flushed every N seconds to keep SQLite writes low);
   **miss** → enqueue a foreground fetch; wait with a timeout (default 30 s).
3. Concurrent readers of the same missing block share one fetch (per-block
   lock / future); no duplicate downloads.
4. Short reads at EOF return the real remaining bytes; reads past EOF return 0.

## 5. Cache miss and partial downloads

* A fetch writes `block.partial`, verifies the length, `fsync`, then
  atomically renames to the final name and only then marks `ready`.
  Partial files are accounted as *temporary*, never as registered bytes.
* On crash, startup scans `*.partial`, deletes those it created, and resets
  `fetching` rows to `absent`.
* A failed fetch is retried with exponential backoff (bounded); after the
  limit the read returns `EIO` — never stale or zero-filled data.

## 6. Eviction, LRU and protection

* Block-level LRU by `last_accessed_at`, ties broken by `(asset_id, block_no)`
  for determinism (same rule as Phase 5.2).
* `lru_locked` assets (and blocks currently being read or fetched) are never
  evicted. Eviction runs *before* a fetch needs room, never during a read.
* Budget check = `max(registered, physical)` as in 5.2; if nothing can be
  evicted the read fails with `ENOSPC`, it does not exceed the budget.

## 7. Foreground vs background priority

Two queues: foreground (a `read` is waiting) and background (prefetch,
hydration). A single global concurrency limit (default 2 transfers on the
E8400 class). Foreground preempts: background workers check a cancel flag
between chunks. Idle CPU target remains ≈0%: workers sleep on a condition
variable, no polling loops.

## 8. Prefetch

Detect sequential access (≥3 ascending block reads), then read ahead a
bounded window (default 8 blocks, shrinking when free budget is low).
Random access disables prefetch. Prefetch never evicts locked blocks and
stops when the budget headroom falls under a threshold.

## 9. Writes (explicitly deferred)

Games write saves/config. Phase 6.0 mounts game trees **read-only** plus a
local **overlay** directory outside the cache budget (`~/.local/share/cloudplayx/overlay/<game>`)
that receives all writes (copy-up on first write). Nothing is ever uploaded
or deleted on the cloud automatically; syncing an overlay back is a separate,
explicit user action designed in a later phase ("dirty write" handling:
overlay files are tracked as dirty, never evicted, listed in the UI).

## 10. Network recovery

Remote errors are classified: transient (timeout, 5xx, connection reset) →
retry with backoff; permanent (404, auth) → `EIO` and a visible state in
the UI. Already-cached blocks keep serving while offline (“offline-capable
for cached ranges”). Reconnection is detected by the next fetch, not by a
polling thread.

## 11. Model hydration

For GGUF a single large file is memory-mapped by the runtime: sequential
hydration of the whole file in the background is preferable to
page-fault-driven random fetches. Provide `hydrate(asset)` = ordered
background fetch of all blocks, resumable at block granularity, finishing
with a whole-file SHA-256 against the catalogue/manifest (state
`Verified`/`Failed`/`Unavailable` as in 5.2). SafeTensors/ONNX bundles
hydrate per manifest file, required files first (config, tokenizer, then
weights). The model is not “ready” until every required file is hydrated.

## 12. Directory manifests and game compatibility

* The FUSE tree is generated from the manifest; unknown files are invisible.
* Game concerns to test before claiming compatibility: file-locking calls,
  `mmap` of cached files, case-sensitivity (Windows-origin assets under Wine/
  Proton), many small random reads (asset packs), `stat` storms at start-up
  (serve `getattr` from the manifest with no I/O), and long first-run
  latency when blocks are cold. Compatibility is **per game**, established
  by testing, and recorded in the catalogue — not assumed.

## 13. Memory limits

No whole-file buffering. Per-handle read buffer ≤ 1 block; global in-flight
fetch memory ≤ `workers × block size` (≈ 8 MiB default). SHA-256 streams in
1 MiB chunks. SQLite access-time updates are batched. Target resident
memory for the FUSE process: < 60 MiB.

## 14. Security

Mountpoint under the user's data dir; `allow_other` off; paths validated
against the manifest (no traversal); no symlinks exposed; block files 0600
in a 0700 directory; no credentials in logs (same redaction as the API).

## 15. Test plan (what must pass before any “FUSE works” claim)

1. Unit: block mapping, miss coalescing, LRU order, budget/lock rules.
2. Integration against **real rclone with a local backend** (Phase 5.2 test
   harness) and a fault-injecting remote (delay/error/truncate).
3. Real FUSE mount in CI-like environment (`/dev/fuse` required): read
   correctness byte-for-byte vs source, concurrent readers, kill -9 during
   fetch then restart, disk-full, offline reads of cached ranges.
4. Soak on the target hardware class (E8400/2.8 GiB): memory and idle-CPU
   measurements.
5. Real Google Drive run, separately labelled, with a throw-away account.

Until items 1–4 pass on a real mount, documentation, UI and release notes
must keep describing FUSE streaming as **not integrated**.
