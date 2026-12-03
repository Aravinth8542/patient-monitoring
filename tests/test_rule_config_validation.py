import pytest
from app.services.alert_rules import DEFAULT_RULES, rules_for


@pytest.mark.parametrize("index,field,value", [
    (0, "value", float("nan")),
    (0, "value", float("inf")),
    (0, "value", True),
    (0, "value", "92"),
    (0, "min_duration_minutes", 1.5),
    (0, "min_readings", True),
    (0, "min_readings", 1),
    (0, "max_gap_minutes", 0),
    (1, "delta", -1),
    (1, "delta", float("-inf")),
    (1, "window_minutes", "15"),
    (2, "window_hours", 0),
    (2, "window_hours", 10**30),
])
def test_invalid_rule_field(index, field, value):
    with pytest.raises(ValueError):
        rules_for([dict(DEFAULT_RULES[index], **{field: value})])


def test_missing_required_rule_field():
    rule = dict(DEFAULT_RULES[0])
    del rule["value"]
    with pytest.raises(ValueError):
        rules_for([rule])


def test_valid_rule_configuration():
    assert rules_for(None) == DEFAULT_RULES
    assert rules_for([]) == []
    rule = dict(DEFAULT_RULES[0], value=92.5)
    del rule["max_gap_minutes"]
    assert rules_for([rule]) == [rule]
