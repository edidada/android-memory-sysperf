import pytest

from sysperf.psi import parse_psi

SAMPLE = """some avg10=1.23 avg60=0.45 avg300=0.10 total=12345678
full avg10=0.00 avg60=0.01 avg300=0.00 total=54321
"""


def test_parse_psi_both_lines():
    psi = parse_psi(SAMPLE)
    assert set(psi) == {"some", "full"}
    assert psi["some"]["avg10"] == pytest.approx(1.23)
    assert psi["some"]["avg60"] == pytest.approx(0.45)
    assert psi["some"]["avg300"] == pytest.approx(0.10)
    assert psi["some"]["total"] == 12345678
    assert psi["full"]["total"] == 54321


def test_parse_psi_only_some():
    psi = parse_psi("some avg10=5.0 avg60=4.0 avg300=3.0 total=100\n")
    assert set(psi) == {"some"}
    assert psi["some"]["avg10"] == pytest.approx(5.0)


def test_parse_psi_ignores_garbage():
    psi = parse_psi("garbage line\n\nsome avg10=1.0 avg60=1.0 avg300=1.0 total=1\n")
    assert set(psi) == {"some"}
