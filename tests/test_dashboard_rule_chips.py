"""The operator-facing rule list must carry the 2026-11-04 rules (live↔MarsWalk↔dashboard parity)."""
from pathlib import Path

HTML = Path(__file__).resolve().parents[1] / "src" / "web" / "templates" / "dashboard.html"


def test_chips_present():
    t = HTML.read_text()
    for needle in ("Assigned-lot stop", "Package unwind", "breach gate", "Put strike floor",
                   "≤ 10% of NLV"):
        assert needle in t, needle


def test_bear_stop_is_on_the_chip():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "src/web/templates/dashboard.html").read_text()
    assert "≥10% while the S&P 500's last completed close is below its 200-day average" in html
    assert "prior close, not the live bar" in html


def test_lockup_card_present_in_template():
    """2026-12-05 capital lock-up metric: assigned stock at cost ÷ NLV + capital-weighted days held."""
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "src/web/templates/dashboard.html").read_text()
    assert "lockup.pct_nlv" in html and "lockup.cw_days" in html and "Capital lock-up" in html


def test_hold_clock_chip_present():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "src/web/templates/dashboard.html").read_text()
    assert "Hold clock (ON, 2026-12-05)" in html and "wheel_max_hold_days" in html
