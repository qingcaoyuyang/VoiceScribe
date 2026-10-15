from src.profile import mbti


def _rows(**scores):
    return [{"key": key, "score": value, "confidence": "medium"}
            for key, value in scores.items()]


def test_function_keys_and_type_stacks_cover_the_complete_model():
    assert set(mbti.FUNCTION_KEYS) == {"Se", "Si", "Ne", "Ni", "Te", "Ti", "Fe", "Fi"}
    assert len(mbti.TYPE_STACKS) == 16
    assert all(len(stack) == 4 for stack in mbti.TYPE_STACKS.values())


def test_clean_function_rows_keeps_valid_support_and_counter_evidence():
    warnings = []
    rows = mbti.clean_function_rows(
        {"Te": {"score": 78, "confidence": "medium",
                 "support": [{"text": "先定责任人", "cites": [2, 99]}],
                 "counter": [{"text": "也会照顾团队感受", "cites": [3]}]}},
        {1, 2, 3}, warnings,
    )
    te = next(row for row in rows if row["key"] == "Te")
    assert te["score"] == 78
    assert te["support"][0]["cites"] == [2]
    assert te["counter"][0]["cites"] == [3]
    assert all(row["key"] in mbti.FUNCTION_KEYS for row in rows)


def test_derive_mbti_uses_function_stack_and_returns_four_axis_percentages():
    result = mbti.derive_mbti(_rows(Te=90, Ni=80, Se=60, Fi=45, Ti=20, Ne=20, Fe=15, Si=10))
    assert result["type"] == "ENTJ"
    for axis in ("EI", "SN", "TF", "JP"):
        assert sum(result[axis].values()) == 100
    assert result["derived_from"] == "jung_functions"


def test_derive_mbti_marks_close_axes_as_unstable_without_hiding_type():
    result = mbti.derive_mbti(_rows(Te=51, Ti=49, Fe=50, Fi=50, Se=50, Si=50,
                                    Ne=50, Ni=50))
    assert len(result["type"]) == 4
    assert set(result["unstable_axes"]) >= {"EI", "SN", "TF", "JP"}
    assert result["confidence"] == "low"
