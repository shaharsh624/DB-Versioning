"""Row encoding must never let two different rows produce the same bytes."""
from pgv.postgres.serialization import encode_row, table_digest


def test_cell_boundaries_are_unambiguous():
    assert encode_row(("ab", "c")) != encode_row(("a", "bc"))


def test_null_empty_and_text_are_distinct():
    assert len({encode_row((None,)), encode_row(("",)), encode_row(("\\N",))}) == 3


def test_column_count_matters():
    assert encode_row(("a",)) != encode_row(("a", None))


def test_digest_ignores_row_order_but_not_content():
    a, b = ("1", "x"), ("2", "y")
    assert table_digest([a, b]) == table_digest([b, a])
    assert table_digest([a, b]) != table_digest([a])
    assert table_digest([a, b]) != table_digest([a, ("2", "z")])


def test_empty_table_has_a_stable_digest():
    assert table_digest([]) == table_digest(iter(()))
