"""2026-12-02 (Rain): the tier-drift memo summed market_value across currencies (¥92M of breakthrough read as
67% of the book). Values are converted to base before the split is computed."""
from types import SimpleNamespace

import src.consigliere.advisor as A


class _Q:
    def __init__(self, rows): self.rows = rows
    def query(self, *a): return self
    def filter(self, *a): return self
    def all(self): return self.rows


class _DB:
    def __init__(self, rows): self.rows = rows
    def __enter__(self): return _Q(self.rows)
    def __exit__(self, *a): return False


def _h(sym, tier, mv, cur):
    return SimpleNamespace(symbol=sym, tier=tier, market_value=mv, total_invested=mv, currency=cur, shares=1, sector="Technology")


def test_tier_split_is_computed_in_base_currency(monkeypatch):
    rows = [_h("4062", "breakthrough", 40_000_000, "JPY"),    # ¥40M ≈ €220k
            _h("MSFT", "growth", 500_000, "USD"),              # ≈ €430k
            _h("ASML", "growth", 200_000, "EUR")]
    monkeypatch.setattr(A, "get_db", lambda: _DB(rows))
    import src.portfolio.fx as fx
    monkeypatch.setattr(fx, "load_fx_rates", lambda: {"JPY": 0.0055, "USD": 0.86, "EUR": 1.0})
    adv = A.Consigliere.__new__(A.Consigliere) if hasattr(A, "Consigliere") else None
    cls = next(c for n, c in vars(A).items() if isinstance(c, type) and hasattr(c, "_review_portfolio_allocation"))
    adv = cls.__new__(cls)
    monkeypatch.setattr(cls, "_live_tier_targets", lambda self: {"growth": 0.65, "breakthrough": 0.30, "dividend": 0.05})
    memos = adv._review_portfolio_allocation()
    # EUR split: breakthrough 220k / (220k + 430k + 200k) = 26%, growth 74% → both within 10 pts → no memo
    assert not [m for m in memos if "Tier allocation drift" in m.title], [m.body for m in memos]
    # raw sum would have said breakthrough 98% — make sure that path is gone
    monkeypatch.setattr(fx, "load_fx_rates", lambda: {"JPY": 1.0, "USD": 1.0, "EUR": 1.0})
    memos = adv._review_portfolio_allocation()
    assert [m for m in memos if "Tier allocation drift" in m.title]
