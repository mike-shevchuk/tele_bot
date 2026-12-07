import pytest
from handlers import voice_stt

MB = 1024 * 1024


def test_default_rate_is_0_2_mb_per_minute():
    assert voice_stt.STT_MB_PER_MIN == 0.2


@pytest.mark.parametrize("seconds, mb", [(60, 0.2), (30, 0.1), (300, 1.0), (0, 0.0)])
def test_cost_is_linear_in_duration(seconds, mb):
    assert voice_stt._stt_cost_bytes(seconds) == pytest.approx(mb * MB)
