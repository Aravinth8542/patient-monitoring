from datetime import datetime, timedelta, timezone
import pytest
from app.services.episode_detection import DetectedEpisode
from app.services.episode_persistence import is_retrospective

T = datetime(2026, 11, 20, 10, tzinfo=timezone.utc)
M = timedelta(minutes=1)


@pytest.mark.parametrize("at,received,end,window,expected", [
    (10, 10, None, 0, False),
    (0, 15, None, 0, False),
    (0, 16, None, 0, True),
    (5, 370, None, 0, True),
    (11, 370, None, 0, False),
    (-5, 370, None, 0, False),
    (-5, 370, None, 15, True),
    (10, 10, 20, 0, True),
])
def test_retrospective_receipt_policy(at, received, end, window, expected):
    ep = DetectedEpisode('rule', 'high', T, T+10*M,
                         None if end is None else T+end*M, T+10*M)
    assert is_retrospective(ep, [(T+at*M, T+received*M)], baseline_window=window*M) is expected
