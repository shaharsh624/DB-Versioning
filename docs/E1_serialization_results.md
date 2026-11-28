# Experiment E1 — exact save and restore of values

**Status:** passed (11 integration tests + 5 unit tests, real PostgreSQL 16).

## Question
Can every value we intend to support be saved and restored with no change?

## Approach (decision)
* Read each value as the text PostgreSQL prints (COPY text format).
* Fix the session's output settings first ("pinning"): DateStyle ISO/YMD,
  IntervalStyle iso_8601, extra_float_digits 1, bytea hex, TimeZone UTC, UTF8.
  Capture refuses to run on an unpinned connection (`SessionNotPinnedError`).
* A cell is NULL or a string. A row is length-prefixed so different rows can
  never produce identical bytes.
* Order rows by their encoded bytes, not PostgreSQL ORDER BY (collation-dependent).
* Fingerprint = SHA-256 over the sorted encoded rows.

## Verified
numeric scale (1.0 vs 1.00 stay different), NaN/Infinity, negative zero,
BC dates, infinite dates, 24:00:00, padded char(n), JSON text preserved
exactly, jsonb, bytea, uuid, enums, arrays (NULL elements, nested, custom
lower bounds), NULL vs empty string vs literal `\N`, newlines/tabs/backslashes,
emoji and non-Latin text. Restored data matches by our fingerprint AND by
PostgreSQL's own equality (EXCEPT).

## Supported types (initial)
int2 int4 int8 numeric float4 float8 bool text varchar bpchar uuid bytea
json jsonb date time timetz timestamp timestamptz interval, enums, and
arrays of these.

## Rejected with a clear error (UnsupportedTypeError)
money, ranges, domains, composite types, generated columns. These are
future work, not silently skipped.

## Things to know
* timestamptz keeps the moment, not the offset (PostgreSQL itself never
  stores the offset), so `+09` input is saved as the equivalent UTC time.
* Unpinned sessions really do print different text (test proves it), so
  pinning is required, not optional.
* Not yet tested: very large values/tables, performance (see E7).
