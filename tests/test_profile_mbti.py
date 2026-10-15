from src.profile import mbti, prompts, runner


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


def test_validate_keeps_jung_functions_and_communication_with_citations():
    data = {
        "jung_functions": {
            "Te": {"score": 78, "confidence": "high",
                    "support": [{"text": "先定责任人", "cites": [1]}]},
            "Fi": {"score": 34, "confidence": "low"},
        },
        "communication": {
            "summary": "先讲结论，再确认执行边界",
            "effective": [{"text": "先给结论和截止时间", "why": "降低沟通成本",
                           "functions": ["Te"], "cites": [1]}],
            "avoid": [{"text": "不要只说方向不说下一步", "cites": [99]}],
            "meeting_template": "结论—负责人—时间点",
        },
    }
    content, warnings = prompts.validate(data, [{"gid": 1, "text": "先定责任人和截止时间"}])
    assert any("沟通建议" in warning for warning in warnings)
    assert {row["key"] for row in content["jung"]["functions"]} == set(mbti.FUNCTION_KEYS)
    assert content["jung"]["functions"][4]["support"][0]["cites"] == [1]
    assert content["communication"]["effective"][0]["cites"] == [1]
    assert content["communication"]["effective"][0]["functions"] == ["Te"]
    assert content["communication"]["avoid"] == []


def test_history_and_markdown_expose_derived_mbti_functions_and_communication():
    content = {
        "jung": {"functions": [{"key": "Te", "score": 80}]},
        "mbti": {"type": "ENTJ", "confidence": "medium", "EI": {"E": 70, "I": 30},
                 "SN": {"S": 35, "N": 65}, "TF": {"T": 76, "F": 24},
                 "JP": {"J": 68, "P": 32}},
        "communication": {"summary": "先结论后细节", "effective": [
            {"text": "明确目标和负责人", "cites": [1], "functions": ["Te"]}],
            "avoid": [], "meeting_template": "结论—负责人—时间点"},
        "axes": {"items": []},
    }
    history = runner._history_entry(3, content,
                                    {"utterances": 12, "seconds": 180, "projects": 2},
                                    ["call-3"])
    assert history["mbti"]["type"] == "ENTJ"
    assert history["jung"]["Te"] == 80
    markdown = prompts.to_markdown(content, "甲")
    assert "## 荣格八功能" in markdown
    assert "## MBTI 与四轴百分比" in markdown
    assert "## 沟通方式" in markdown
