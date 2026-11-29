"""More column types (Phase 4c, decision 48): every value round-trips exactly.

Each type is saved as the text PostgreSQL's own output function prints (COPY), so the
test compares that text before and after, with an oracle independent of pgv (full_state).
"""
from __future__ import annotations

import pytest

from pgv.core.restorer import restore
from pgv.core.verify import verify_commit
from pgv.errors import SessionNotPinnedError
from pgv.postgres.connection import connect, ensure_pinned
from pgv.storage.local import LocalObjectStore
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import publish, run, take

TYPES = r"""
CREATE TABLE t (
  id int PRIMARY KEY,
  ip inet, net cidr, mac macaddr, mac8 macaddr8, b bit(5), vb varbit, doc xml, price money,
  r4 int4range, r8 int8range, rn numrange, rd daterange, rts tsrange, rtz tstzrange,
  m4 int4multirange, md datemultirange, mtz tstzmultirange,
  ips inet[], bits varbit[], ranges int4range[], prices money[], docs xml[]);
INSERT INTO t VALUES
 (1, '192.168.1.5', '10.0.0.0/8', '08:00:2b:01:02:03', '08:00:2b:01:02:03:04:05', B'10101', B'', '<a x="1">t &amp; u</a>',
  1234.56, '[1,5)', '(,3]', '[1.50,2.500]', '[2024-01-01,2024-01-01]', '[2024-01-01 10:00,)',
  '[2024-01-01 10:00+05:30,2024-02-01)', '{[1,3),[5,9)}', '{}', '{[2024-01-01 00:00+00,2024-01-02 00:00+00)}',
  '{192.168.1.5,10.0.0.0/8,NULL}', '{1,0101,""}', '{"[1,5)",empty}', '{1.00,-0.01}', '{"<x/>","a\\tb"}'),
 (2, '::1', '2001:db8::/32', 'ff:ff:ff:ff:ff:ff', '00:00:00:00:00:00:00:00', B'00000', B'1010101010101',
  E'<?xml version="1.0"?><r>\n\t<b/></r>', -0.01, 'empty', '[-9223372036854775808,9223372036854775807)',
  '(,)', '(2024-01-01,)', 'empty', 'empty', '{(,1),[5,)}', '{[2024-01-01,2024-01-05),[2024-02-01,2024-02-03)}', '{}',
  '{}', '{}', '{}', '{}', '{}'),
 (3, '192.168.1.5/24', '192.168.1.0/24', '01:02:03:04:05:06', '01:02:03:04:05:06:07:08', B'11111', B'0',
  'plain text, not a document', 92233720368547758.07, '[0,0]', NULL, '[,]', NULL, NULL, NULL, NULL, NULL, NULL,
  NULL, NULL, NULL, NULL, NULL),
 (4, NULL, NULL, NULL, NULL, NULL, NULL, '', '-92233720368547758.08', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
  NULL, NULL, NULL, NULL, NULL, NULL);
"""


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


def test_every_new_type_round_trips_value_for_value(create_database, store):
    src = create_database("pgv_types")
    run(src, TYPES)
    r1 = take(src, store)
    c1 = publish(store, r1)
    target = create_database("pgv_types_t")
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(src)                       # every value, as PostgreSQL prints it
    assert verify_commit(store, c1).ok
    again = take(target, store, parent=r1.manifest)                    # restored data = nothing to commit
    assert again.objects_written == 0 and again.manifest == r1.manifest
    with connect(target) as c:                                         # and they are real values, not text
        assert c.execute("SELECT ip << '192.168.0.0/16', 3 <@ r4, price + price FROM t WHERE id = 1").fetchone() \
            == (True, True, "$2,469.12")


@pytest.mark.parametrize("key, values", [
    ("char(5)", ["'ab'", "'abcde'", "'a b'", "''"]),                   # cast to text would drop the padding
    ("inet", ["'192.168.1.5'", "'192.168.1.5/24'", "'::1'"]),          # cast to text would add /32
    ("bit varying", ["B''", "B'1'", "B'0101'"]),
    ("money", ["1.00", "-1.00", "0"]),
    ("macaddr", ["'08:00:2b:01:02:03'", "'00:00:00:00:00:00'"]),
])
def test_new_types_as_primary_keys(create_database, store, key, values):
    src = create_database("pgv_tkey")
    run(src, f"CREATE TABLE k (id {key} PRIMARY KEY, n int);"
             + "".join(f"INSERT INTO k VALUES ({v}, {i});" for i, v in enumerate(values)))
    r1 = take(src, store)                    # refuses if PostgreSQL and pgv disagreed on any key's bucket
    assert r1.manifest.tables["public.k"].key_kind == "hash" and r1.manifest.tables["public.k"].rows == len(values)
    target = create_database("pgv_tkey_t")
    with connect(target) as c:
        restore(store, publish(store, r1), c)
    assert full_state(target) == full_state(src)
    run(src, "UPDATE k SET n = n + 100")
    r2 = take(src, store, parent=r1.manifest)
    assert r2.tables["public.k"].updated == len(values) and r2.tables["public.k"].inserted == 0


def test_money_is_read_under_a_pinned_currency_locale(create_database):
    # Only the C and en_US locales exist on the test server, so this proves the PIN: whatever
    # the database or role says, pgv's sessions use lc_monetary = C, and drift is detected.
    dsn = create_database("pgv_money")
    run(dsn, "CREATE TABLE m (id int PRIMARY KEY, v money); INSERT INTO m VALUES (1, 1234.56)")
    with connect(dsn) as c:
        name = c.execute("SELECT current_database()").fetchone()[0]
        c.execute(f'ALTER DATABASE "{name}" SET lc_monetary = \'en_US.utf8\'')
        c.commit()
    with connect(dsn) as c:
        assert c.execute("SELECT current_setting('lc_monetary')").fetchone() == ("C",)
        c.execute("SET lc_monetary = 'en_US.utf8'")
        with pytest.raises(SessionNotPinnedError, match="lc_monetary"):
            ensure_pinned(c)
