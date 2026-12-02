"""2026-12-02: /marswalk returned 500 — the ai_crash run lost 107%, and (1 + r) ** (365/days) on a negative
base is a complex number in Python. The page clamps a wiped account at −100 %/yr."""
import re
from pathlib import Path


def _annualize(final_return_pct, days):
    base = 1 + final_return_pct / 100.0
    return -100.0 if base <= 0 else (base ** (365.0 / days) - 1) * 100.0


def test_wiped_account_annualizes_to_minus_100_not_complex():
    assert _annualize(-107.39, 950) == -100.0
    assert _annualize(-100.0, 365) == -100.0
    assert abs(_annualize(100.0, 730) - 41.42) < 0.01
    assert isinstance(_annualize(-50.0, 300), float)


def test_route_carries_the_guard():
    src = Path("src/web/routes/marswalk.py").read_text()
    assert "-100.0 if base <= 0 else (base ** (365.0 / days) - 1) * 100.0" in src
