"""Evaluate the three supported alert rule types using tenant configuration."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from datetime import timedelta

DEFAULT_RULES = [
    {"id": "low_spo2", "type": "sustained_threshold", "metric": "spo2", "op": "<", "value": 92, "min_duration_minutes": 10, "min_readings": 3, "max_gap_minutes": 10, "severity": "high"},
    {"id": "hr_rise", "type": "rate_of_change", "metric": "heart_rate", "op": ">=", "delta": 30, "window_minutes": 15, "severity": "medium"},
    {"id": "no_data", "type": "missing_data", "window_hours": 24, "severity": "low"},
]

@dataclass(frozen=True)
class Reading:
    at: datetime
    kind: str
    value: Decimal

def _number(rule, key):
    value = rule.get(key)
    if type(value) not in (int, float):
        raise ValueError(f'invalid numeric rule field: {key}')
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f'invalid numeric rule field: {key}') from exc
    if not result.is_finite():
        raise ValueError(f'invalid numeric rule field: {key}')
    return result


def _integer(rule, key, minimum=1, default=None, unit=None):
    value = rule.get(key, default)
    if type(value) is not int or value < minimum:
        raise ValueError(f'invalid integer rule field: {key}')
    if unit:
        try:
            timedelta(**{unit: value})
        except OverflowError as exc:
            raise ValueError(f'invalid duration: {key}') from exc
    return value


def rules_for(config):
    """None uses defaults; an explicit [] disables rules for that tenant."""
    rules = DEFAULT_RULES if config is None else config
    if not isinstance(rules, list):
        raise ValueError('alert_rules must be a list')
    ids = set()
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get('id'), str) or not 0 < len(rule['id']) <= 40 or rule['id'] in ids:
            raise ValueError('invalid or repeated alert rule id')
        ids.add(rule['id'])
        if rule.get('severity') not in ('low', 'medium', 'high'):
            raise ValueError('invalid alert severity')
        kind = rule.get('type')
        if kind == 'sustained_threshold':
            if rule.get('metric') not in ('spo2', 'heart_rate', 'body_temp', 'symptom_score') or rule.get('op') not in ('<', '<=', '>', '>='):
                raise ValueError('invalid sustained rule')
            _number(rule, 'value')
            duration = _integer(rule, 'min_duration_minutes', unit='minutes')
            _integer(rule, 'min_readings', minimum=2)
            _integer(rule, 'max_gap_minutes', default=duration, unit='minutes')
        elif kind == 'rate_of_change':
            if rule.get('metric') not in ('spo2', 'heart_rate', 'body_temp', 'symptom_score') or rule.get('op') not in ('>=', '<='):
                raise ValueError('invalid rate rule')
            if _number(rule, 'delta') < 0:
                raise ValueError('invalid rate delta')
            _integer(rule, 'window_minutes', unit='minutes')
        elif kind == 'missing_data':
            _integer(rule, 'window_hours', unit='hours')
        else:
            raise ValueError('unsupported alert rule type')
    return rules


def _compare(value, op, threshold):
    return {'<': lambda: value < threshold, '<=': lambda: value <= threshold,
            '>': lambda: value > threshold, '>=': lambda: value >= threshold}[op]()
