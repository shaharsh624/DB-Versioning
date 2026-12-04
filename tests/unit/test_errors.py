"""Grouped refusals (Phase 6a, Pagila trial T8): one line per reason, every problem still listed in .problems."""
from pgv.errors import UnsupportedSchemaError, group_problems


def test_problems_with_the_same_reason_fold_into_one_line_with_a_count():
    problems = [f"column t.c{i}: column options are not supported" for i in range(5)] + [
        "table p: partitioned tables are not supported",
        "column u.x: column options are not supported",
        "a problem without a subject"]
    assert group_problems(problems) == [
        "6 x column options are not supported: column t.c0, column t.c1, column t.c2 ... (3 more)",
        "table p: partitioned tables are not supported",
        "a problem without a subject"]


def test_a_small_group_lists_every_subject_and_a_single_problem_keeps_its_exact_text():
    assert group_problems(["a: r", "b: r", "c: r", "d: x: y"]) == ["3 x r: a, b, c", "d: x: y"]
    assert group_problems([]) == []


def test_the_error_keeps_every_problem_and_says_how_many_distinct_lines():
    problems = [f"column t.c{i}: bad" for i in range(40)]
    exc = UnsupportedSchemaError("public", problems)
    assert exc.problems == problems
    text = str(exc)
    assert "(40 problem(s), 1 distinct)" in text and text.count("\n") == 1 and "(37 more)" in text
    assert "distinct" not in str(UnsupportedSchemaError("public", ["a: x", "b: y"]))
