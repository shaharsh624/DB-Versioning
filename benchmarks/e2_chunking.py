"""E2: how big should chunks be, and how should rows be assigned to them?

Pure simulation on real encoded rows (no database needed).  Three ways of
assigning rows to chunks are replayed against typical edits, counting the
bytes a new commit must store: the changed chunks plus a fresh manifest
(~70 bytes per chunk).  Amplification = bytes stored / bytes of rows that
really changed.

  uuid : bucket = first bits of the record UUID           (approved earlier)
  pk   : bucket = fixed number of consecutive primary keys (integer keys only)
  cdc  : rows sorted by key; a row ENDS a chunk when a hash of its key says so
         (content-defined boundaries, works for any key type, no fixed count)
"""
from __future__ import annotations

import hashlib, random, sys, time, zlib
sys.path.insert(0, ".")
from pgv.postgres.serialization import encode_row

N = int(sys.argv[1]) if len(sys.argv) > 1 else 500_000
BUCKETS = [64, 256, 1024, 4096, 16384]
MANIFEST_LINE = 70
rng = random.Random(42)

t0 = time.time()
entries, uuids = [], []
for pk in range(1, N + 1):
    row = (str(pk), f"name-{rng.getrandbits(40):x}-{pk % 977}", f"user{pk}@example.com",
           f"{rng.random() * 1000:.2f}", f"2024-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d} 10:11:12+00",
           "note " + "x" * rng.randint(20, 60), "active" if pk % 7 else "closed")
    u = rng.getrandbits(128)
    uuids.append(u)
    entries.append(u.to_bytes(16, "big") + encode_row(row))
sizes = [len(e) for e in entries]
total = sum(sizes)
print(f"# E2 chunking simulation\n\n{N:,} rows, {total/1e6:.1f} MB encoded, avg row {total/N:.0f} bytes "
      f"(built in {time.time()-t0:.1f}s)\n")

TARGET_ROWS = {b: max(1, N // b) for b in BUCKETS}     # same AVERAGE chunk size for all three strategies


def bucket_of(strategy, B):
    if strategy == "uuid":
        k = B.bit_length() - 1
        return lambda i: uuids[i] >> (128 - k)
    R = max(1, N // B)               # fixed rows per bucket, decided once
    return lambda i: i // R         # appended rows land in NEW buckets


def baseline(strategy, B):
    f, size = bucket_of(strategy, B), {}
    for i in range(N):
        b = f(i)
        size[b] = size.get(b, 0) + sizes[i]
    return size


def is_boundary(pk, T):
    return zlib.crc32(pk.to_bytes(8, "big")) % T == 0


def cdc_layout(T):
    chunk_of, csize, cur, acc = [0] * N, [], 0, 0
    for i in range(N):
        chunk_of[i] = cur
        acc += sizes[i]
        if is_boundary(i + 1, T):
            csize.append(acc); cur += 1; acc = 0
    csize.append(acc)
    return chunk_of, csize


base = {(s, B): baseline(s, B) for s in ("uuid", "pk") for B in BUCKETS}
cdc = {B: cdc_layout(TARGET_ROWS[B]) for B in BUCKETS}

all_idx = list(range(N))
scenarios = {
    "random update, 50 rows (0.01%)": ("update", rng.sample(all_idx, 50)),
    "random update, 500 rows (0.1%)": ("update", rng.sample(all_idx, 500)),
    "random update, 5,000 rows (1%)": ("update", rng.sample(all_idx, 5000)),
    "random update, 50,000 rows (10%)": ("update", rng.sample(all_idx, 50000)),
    "update the 5,000 newest rows (clustered)": ("update", list(range(N - 5000, N))),
    "append 5,000 new rows (1%)": ("append", 5000),
    "delete 500 random rows": ("delete", rng.sample(all_idx, 500)),
}

print("Chunk-size spread of the content-defined strategy: "
      + "; ".join(f"avg {sum(c[1])//len(c[1]):,} B / largest {max(c[1]):,} B" for c in cdc.values()) + "\n")
print("Cells show MB stored by one commit and (amplification = stored bytes / bytes of rows that really changed).")
for name, (kind, arg) in scenarios.items():
    print(f"\n### {name}\n")
    print("| avg chunk | by permanent ID (uuid) | by key range (fixed) | content-defined, sorted by key |")
    print("|---|---|---|---|")
    for B in BUCKETS:
        cells = [f"{total / B / 1024:,.0f} KB"]
        for strat in ("uuid", "pk", "cdc"):
            if strat == "cdc":
                chunk_of, csize = cdc[B]
                T = TARGET_ROWS[B]
                if kind == "update":
                    touched, logical = {chunk_of[i] for i in arg}, sum(sizes[i] for i in arg)
                    written, extra = sum(csize[c] for c in touched), 0
                elif kind == "delete":
                    touched, logical = set(), sum(sizes[i] for i in arg)
                    for i in arg:                        # a deleted boundary row also merges with the next chunk
                        touched.add(chunk_of[i])
                        if is_boundary(i + 1, T) and chunk_of[i] + 1 < len(csize):
                            touched.add(chunk_of[i] + 1)
                    written, extra = sum(csize[c] for c in touched), 0
                else:                                    # append: only the open last chunk + brand-new chunks
                    logical = arg * 150
                    extra = sum(1 for j in range(arg) if is_boundary(N + j + 1, T))
                    written = csize[-1] + logical
                stored = written + (len(csize) + extra) * MANIFEST_LINE
            else:
                f, sz, delta = bucket_of(strat, B), dict(base[(strat, B)]), {}
                if kind in ("update", "delete"):
                    touched, logical = {f(i) for i in arg}, sum(sizes[i] for i in arg)
                    if kind == "delete":
                        for i in arg:
                            delta[f(i)] = delta.get(f(i), 0) - sizes[i]
                else:
                    touched, logical = set(), 0
                    for j in range(arg):
                        i, u = N + j, rng.getrandbits(128)
                        b = (u >> (128 - (B.bit_length() - 1))) if strat == "uuid" else i // max(1, N // B)
                        touched.add(b); delta[b] = delta.get(b, 0) + 150; logical += 150
                written = sum(sz.get(b, 0) + delta.get(b, 0) for b in touched)
                stored = written + (len(sz) + (0 if strat == "uuid" else len(touched - set(sz)))) * MANIFEST_LINE
            cells.append(f"{stored/1e6:,.2f} MB ({stored/logical:,.0f}x)")
        print("| " + " | ".join(cells) + " |")

sample = b"".join(entries[:3000])
t = time.time(); h = hashlib.sha256()
for _ in range(200):
    h.update(sample)
sha_mbs = len(sample) * 200 / 1e6 / (time.time() - t)
print(f"\n### Other costs\n\n* SHA-256: {sha_mbs:,.0f} MB/s on this machine.")
for lvl in (1, 6):
    t = time.time(); c = zlib.compress(sample, lvl); ct = time.time() - t
    t = time.time(); zlib.decompress(c); dt = time.time() - t
    print(f"* zlib level {lvl}: shrinks chunks {len(sample)/len(c):.1f}x, compress {len(sample)/1e6/ct:,.0f} MB/s, "
          f"decompress {len(sample)/1e6/dt:,.0f} MB/s.")
print(f"* Changing the NUMBER of chunks later (uuid or key-range strategy, e.g. 256 -> 512) changes every chunk "
      f"of that table = one full copy ({total/1e6:.0f} MB here). Content-defined chunking never needs this.")
