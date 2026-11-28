# Phase 4b scale benchmark: 1,000,000 rows

Database: 158 MB (customer 100,000, product 10,000, orders the rest). Machine: os Windows-11-10.0.26300-SP0, cpus 8, python 3.12.10, ram GB 15.8, docker cpus 8, docker ram GB 7.7, postgres 16.14 (Debian 16.14-1.pgdg13+1).

Each step ran in its own process; peak MB is that process's peak working set (includes ~40 MB of Python itself).

| Step | Seconds | Peak MB | Store MB | Details |
|---|---:|---:|---:|---|
| init | 0.25 | 39 | 0.0 |  |
| commit first | 16.13 | 61 | 48.7 | chunks written 4936, objects 4939, MB written 48.7 |
| commit unchanged | 40.47 | 44 | 48.7 | result nothing to commit (no objects written) |
| commit 0.1% local | 33.62 | 44 | 49.0 | chunks written 6, objects 8, MB written 0.3 |
| commit 0.1% scattered | 14.26 | 44 | 58.2 | chunks written 890, objects 892, MB written 9.2 |
| commit 1% append | 13.13 | 44 | 58.6 | chunks written 51, objects 53, MB written 0.4 |
| status | 6.3 | 43 | 58.6 | tables changed 1 |
| diff working | 6.58 | 45 | 58.6 | rows changed 1001 |
| commit after status | 6.78 | 45 | 58.8 | chunks written 6, objects 8, MB written 0.3 |
| diff commits | 1.63 | 47 | 58.8 | rows changed 11889, chunks read 1838, chunks skipped 3579 |
| restore latest | 6.54 | 42 | 58.8 | rows 1010000 |
| restore oldest | 6.41 | 42 | 58.8 | rows 1000000 |
| checkout new branch | 6.74 | 42 | 58.8 |  |
| prepare merge: commit both branches | 14.02 | 44 | 60.9 |  |
| merge | 29.6 | 110 | 61.2 | kind merge, renumbered 1000, rows changed 2400 |
| fast-forward feature (in-place reset) | 13.0 | 45 | 61.2 | kind fast-forward |
| gc report | 0.55 | 45 | 61.2 | reachable objects 6140, unreachable 0, deleted 0 |
| gc apply | 0.54 | 45 | 61.2 | reachable objects 6140, unreachable 0, deleted 0 |
| doctor (verify all) | 27.16 | 44 | 61.2 | findings 0 |
