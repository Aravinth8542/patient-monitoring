"""Evaluate the three supported alert rule types using tenant configuration."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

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
            Decimal(str(rule['value']))
            if int(rule['min_duration_minutes']) <= 0 or int(rule['min_readings']) < 2 or int(rule.get('max_gap_minutes',rule['min_duration_minutes'])) <= 0:
                raise ValueError('invalid sustained duration')
        elif kind == 'rate_of_change':
            if rule.get('metric') not in ('spo2', 'heart_rate', 'body_temp', 'symptom_score') or rule.get('op') not in ('>=', '<='):
                raise ValueError('invalid rate rule')
            if Decimal(str(rule['delta'])) < 0 or int(rule['window_minutes']) <= 0:
                raise ValueError('invalid rate window')
        elif kind == 'missing_data':
            if int(rule['window_hours']) <= 0:
                raise ValueError('invalid silence window')
        else:
            raise ValueError('unsupported alert rule type')
    return rules


def _compare(value, op, threshold):
    return {'<': lambda: value < threshold, '<=': lambda: value <= threshold,
            '>': lambda: value > threshold, '>=': lambda: value >= threshold}[op]()
