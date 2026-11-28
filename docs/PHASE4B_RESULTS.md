# Phase 4b results: how pgv performs at 1M and 10M rows

Raw numbers: benchmarks/results/phase4_scale_1000000.md and phase4_scale_10000000.md (machine
details are in each file: Windows 11, 8 CPUs, 15.8 GB RAM; PostgreSQL 16.14 in Docker Desktop with
8 CPUs / 7.7 GB). Script: benchmarks/phase4_scale.py. Every step ran in its own process, so the
memory figures are per step.

## 1. The short version

| | 1M rows (158 MB database) | 10M rows | Verdict |
|---|---:|---:|---|
| first commit | 16 s | see file | about 4x slower than the Phase 0 sandbox; see 3.2 |
| commit with nothing / almost nothing changed | **33-40 s** | see file | **anomaly, explained in 3.1** |
| commit after a scattered 0.1% change / a 1% append | 13-14 s | see file | |
| status, diff of a working database | 6-7 s | see file | |
| diff of two commits | 1.6 s | see file | reads only differing chunks, as designed |
| restore, checkout of a new branch | 6.5 s | see file | about 4x the sandbox (Docker networking) |
| merge (small changes on both sides) | 30 s | see file | load + capture + in-place update, as predicted |
| in-place update (fast-forward) | 13 s | see file | 2x a restore: indexes stay in place while loading |
| gc | 0.5 s | see file | cheap |
| doctor (verify every reachable commit) | 27 s | see file | repeats work, see 4 |
| **peak memory, any step** | **40-61 MB, merge 110 MB** | see file | **flat: the streaming design holds** |

## 2. What is good

* **Memory does not grow with the table.** Every step stays within ~20 MB of Python's own ~40 MB,
  merge within ~70 MB. That was the point of decision 16 (stream, one chunk at a time).
* **Deduplication works:** an unchanged commit writes nothing; a local 0.1% change writes 6 chunks
  (0.3 MB of a 49 MB store); a 1% append touches 51 chunks at the end only.
* **Diff of two commits skipped 3,579 identical chunks without reading them** and read 1,838.

## 3. What is slow, and why

### 3.1 The anomaly: Windows Defender scans every new object file on first read

An unchanged commit (40 s) was SLOWER than the first commit (16 s), although it writes nothing, and
`status` (the same capture, 6 s) was much faster. A direct experiment on this machine:

| 3,000 freshly written object files | time |
|---|---:|
| first read after writing | 19.3 s (6 ms per file) |
| second read | 0.47 s |
| touching all files (the GC "used recently" mark) | 0.20 s |
| read after touching | 0.47 s |

Windows Defender real-time protection is on, and it scans a newly written file the first time it is
opened. So the cost is not in pgv's logic, and not in the 4a "touch". But pgv's design makes it hurt:
**every commit opens every chunk of its parent** (to carry identities over and to see whether a key
range is unchanged), so the first commit after many new chunks pays ~6 ms for each of them.

### 3.2 One file and one fsync per chunk

The first commit writes 4,939 files; measured alone, 5,000 durable writes (fsync each) take 8.9 s here,
about half of the first commit. Thousands of small files are also what the antivirus scans.

### 3.3 The in-place update loads into indexed tables

`update`/fast-forward keeps the indexes while reloading (13 s vs 6.5 s for a restore into bare tables),
the 2-4x that E6 measured for "constraints first".

## 4. Proposed optimisations (each needs your yes; ordered by value for effort)

| # | Change | Expected effect | Effort / risk |
|---|---|---|---|
| A | **Do not open unchanged parent chunks.** Store a small fingerprint of each chunk's rows in the manifest; when a key range's rows have the same fingerprint as the parent's, reuse the chunk without reading it. | commit and status of a mostly unchanged database: reads only changed ranges; removes the antivirus first-read cost; less decompress + SHA-256 everywhere | medium: manifest format v2 (old manifests still readable, they just take the slow path once) |
| B | `doctor` verifies each object once, not once per commit that uses it | 27 s -> about the cost of one full verify | small |
| C | In-place reload drops and re-creates indexes and keys around the load, like restore | update/fast-forward/merge's last step ~2x faster | small (same DDL code as restore) |
| D | Pack files: many chunks per file (like git's packs) | far fewer fsyncs and files to scan | large: new storage format, GC must repack; only if A-C are not enough |
| E | Merge without the full scratch reload | merge ~30 s -> a few seconds for small changes | large: validation must then be done differently; wait for 10M numbers |
| - | Excluding the object-store folder from Defender real-time scanning | removes 3.1 on this machine | **your decision, not code**: it is a security trade-off on your computer, so pgv will not do it; documented as an option |

Not proposed: parallel capture (decision 42's candidate). The capture is not the bottleneck in these
numbers; file handling is.
