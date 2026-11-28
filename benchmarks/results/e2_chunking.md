# E2 chunking simulation

500,000 rows, 104.1 MB encoded, avg row 208 bytes (built in 1.8s)

Chunk-size spread of the content-defined strategy: avg 1,859,743 B / largest 6,190,522 B; avg 408,414 B / largest 2,162,312 B; avg 102,103 B / largest 595,599 B; avg 25,753 B / largest 201,754 B; avg 6,241 B / largest 58,304 B

Cells show MB stored by one commit and (amplification = stored bytes / bytes of rows that really changed).

### random update, 50 rows (0.01%)

| avg chunk | by permanent ID (uuid) | by key range (fixed) | content-defined, sorted by key |
|---|---|---|---|
| 1,589 KB | 53.71 MB (5,185x) | 48.79 MB (4,711x) | 83.12 MB (8,025x) |
| 397 KB | 17.92 MB (1,730x) | 17.92 MB (1,730x) | 26.80 MB (2,588x) |
| 99 KB | 5.10 MB (492x) | 5.16 MB (498x) | 10.11 MB (976x) |
| 25 KB | 1.59 MB (154x) | 1.56 MB (150x) | 3.03 MB (293x) |
| 6 KB | 1.48 MB (143x) | 1.48 MB (143x) | 1.77 MB (171x) |

### random update, 500 rows (0.1%)

| avg chunk | by permanent ID (uuid) | by key range (fixed) | content-defined, sorted by key |
|---|---|---|---|
| 1,589 KB | 104.15 MB (1,001x) | 104.14 MB (1,001x) | 103.57 MB (995x) |
| 397 KB | 91.51 MB (879x) | 90.74 MB (872x) | 93.60 MB (899x) |
| 99 KB | 40.67 MB (391x) | 41.56 MB (399x) | 58.82 MB (565x) |
| 25 KB | 12.47 MB (120x) | 12.16 MB (117x) | 22.47 MB (216x) |
| 6 KB | 4.33 MB (42x) | 4.27 MB (41x) | 7.05 MB (68x) |

### random update, 5,000 rows (1%)

| avg chunk | by permanent ID (uuid) | by key range (fixed) | content-defined, sorted by key |
|---|---|---|---|
| 1,589 KB | 104.15 MB (100x) | 104.14 MB (100x) | 104.15 MB (100x) |
| 397 KB | 104.16 MB (100x) | 104.16 MB (100x) | 103.92 MB (100x) |
| 99 KB | 103.40 MB (99x) | 103.61 MB (100x) | 101.06 MB (97x) |
| 25 KB | 74.46 MB (72x) | 74.06 MB (71x) | 83.06 MB (80x) |
| 6 KB | 29.60 MB (28x) | 28.25 MB (27x) | 43.16 MB (41x) |

### random update, 50,000 rows (10%)

| avg chunk | by permanent ID (uuid) | by key range (fixed) | content-defined, sorted by key |
|---|---|---|---|
| 1,589 KB | 104.15 MB (10x) | 104.15 MB (10x) | 104.15 MB (10x) |
| 397 KB | 104.16 MB (10x) | 104.16 MB (10x) | 104.16 MB (10x) |
| 99 KB | 104.22 MB (10x) | 104.22 MB (10x) | 104.18 MB (10x) |
| 25 KB | 104.43 MB (10x) | 104.43 MB (10x) | 103.93 MB (10x) |
| 6 KB | 100.54 MB (10x) | 100.78 MB (10x) | 99.29 MB (10x) |

### update the 5,000 newest rows (clustered)

| avg chunk | by permanent ID (uuid) | by key range (fixed) | content-defined, sorted by key |
|---|---|---|---|
| 1,589 KB | 104.15 MB (100x) | 1.64 MB (2x) | 1.35 MB (1x) |
| 397 KB | 104.16 MB (100x) | 1.25 MB (1x) | 1.36 MB (1x) |
| 99 KB | 103.90 MB (100x) | 1.15 MB (1x) | 1.18 MB (1x) |
| 25 KB | 74.69 MB (72x) | 1.34 MB (1x) | 1.33 MB (1x) |
| 6 KB | 29.23 MB (28x) | 2.21 MB (2x) | 2.22 MB (2x) |

### append 5,000 new rows (1%)

| avg chunk | by permanent ID (uuid) | by key range (fixed) | content-defined, sorted by key |
|---|---|---|---|
| 1,589 KB | 104.90 MB (140x) | 0.76 MB (1x) | 2.10 MB (3x) |
| 397 KB | 104.91 MB (140x) | 0.77 MB (1x) | 1.30 MB (2x) |
| 99 KB | 104.37 MB (139x) | 0.88 MB (1x) | 0.83 MB (1x) |
| 25 KB | 74.71 MB (100x) | 1.05 MB (1x) | 1.04 MB (1x) |
| 6 KB | 29.15 MB (39x) | 1.93 MB (3x) | 1.95 MB (3x) |

### delete 500 random rows

| avg chunk | by permanent ID (uuid) | by key range (fixed) | content-defined, sorted by key |
|---|---|---|---|
| 1,589 KB | 104.05 MB (997x) | 104.04 MB (997x) | 102.86 MB (986x) |
| 397 KB | 88.20 MB (845x) | 91.05 MB (873x) | 94.57 MB (906x) |
| 99 KB | 40.43 MB (387x) | 40.74 MB (390x) | 57.07 MB (547x) |
| 25 KB | 12.17 MB (117x) | 12.33 MB (118x) | 22.51 MB (216x) |
| 6 KB | 4.24 MB (41x) | 4.16 MB (40x) | 7.43 MB (71x) |

### Other costs

* SHA-256: 1,857 MB/s on this machine.
* zlib level 1: shrinks chunks 3.7x, compress 179 MB/s, decompress 398 MB/s.
* zlib level 6: shrinks chunks 4.2x, compress 90 MB/s, decompress 462 MB/s.
* Changing the NUMBER of chunks later (uuid or key-range strategy, e.g. 256 -> 512) changes every chunk of that table = one full copy (104 MB here). Content-defined chunking never needs this.
