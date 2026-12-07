"""Yellow bank (Rain, 2026-12-07): the yellows' quarter of the daily budget is carried across days and
spent on the biggest-gap yellow once it holds a whole brick. Greens never draw on it; a crash neither
accrues nor spends it."""
from src.portfolio import compounder as cmp
from src.portfolio.config import PortfolioConfig

CC = PortfolioConfig().compounder


def test_config_default():
    assert CC.yellow_bank_enabled is True


def test_parse_dump_roundtrip_and_garbage():
    b = cmp.YellowBank(47000.0, 4724.0, 0.0, "2026-12-07")
    assert cmp.yellow_bank_parse(cmp.yellow_bank_dump(b)) == b
    assert cmp.yellow_bank_parse(None) == cmp.YellowBank()
    assert cmp.yellow_bank_parse("not json") == cmp.YellowBank()


def test_roll_carries_unspent_share_once():
    b = cmp.YellowBank(10000.0, 4724.0, 1000.0, "2026-12-07")
    same = cmp.yellow_bank_roll(b, "2026-12-07")
    assert same == b                                   # same day: nothing moves
    nxt = cmp.yellow_bank_roll(b, "2026-12-08")
    assert nxt == cmp.YellowBank(13724.0, 0.0, 0.0, "2026-12-08")
    # a fresh bank with no date carries nothing
    assert cmp.yellow_bank_roll(cmp.YellowBank(), "2026-12-08") == cmp.YellowBank(0.0, 0.0, 0.0, "2026-12-08")


def test_accrue_keeps_the_days_maximum():
    b = cmp.yellow_bank_roll(cmp.YellowBank(), "2026-12-07")
    b = cmp.yellow_bank_accrue(b, 3512.0)
    b = cmp.yellow_bank_accrue(b, 4724.0)
    b = cmp.yellow_bank_accrue(b, 0.0)                 # a late scan with budget 0 does not erase the day
    assert b.today_reserved == 4724.0


def test_available_rules():
    b = cmp.YellowBank(47000.0, 0.0, 0.0, "2026-12-07")
    assert cmp.yellow_bank_available(b, 924_068.0, False) == 47000.0
    assert cmp.yellow_bank_available(b, 20_000.0, False) == 20000.0      # never more than the yellows' gap
    assert cmp.yellow_bank_available(b, 924_068.0, True) == 0.0          # crash: gates lifted, bank idle
    assert cmp.yellow_bank_available(b, 924_068.0, False, enabled=False) == 0.0
    assert cmp.yellow_bank_available(cmp.YellowBank(), 924_068.0, False) == 0.0


def test_charge_share_first_then_bank():
    b = cmp.YellowBank(47000.0, 4724.0, 0.0, "2026-12-07")
    b2, from_bank = cmp.yellow_bank_charge(b, 44000.0)
    assert from_bank == 44000.0 - 4724.0
    assert b2.today_spent == 4724.0 and b2.banked == 47000.0 - from_bank
    # a fill inside today's share touches the bank not at all
    b3, fb = cmp.yellow_bank_charge(cmp.YellowBank(1000.0, 5000.0, 0.0, "d"), 3000.0)
    assert fb == 0.0 and b3.banked == 1000.0 and b3.today_spent == 3000.0
    # the bank never goes negative
    b4, fb4 = cmp.yellow_bank_charge(cmp.YellowBank(100.0, 0.0, 0.0, "d"), 5000.0)
    assert fb4 == 100.0 and b4.banked == 0.0


def test_ten_small_days_reach_one_brick():
    """The 12-07 situation: budget 18,896/day, quarter 4,724, min order 43,803 — under the 11-30 rule the
    yellows could never be bought. With the bank they are bought on the 10th day."""
    budget, share, min_buy, ygap = 18_896.0, CC.yellow_budget_share, 43_803.0, 924_068.0
    b = cmp.YellowBank()
    day_bought = None
    for d in range(1, 30):
        today = f"2026-12-{d:02d}"
        b = cmp.yellow_bank_roll(b, today)
        reserved = cmp.yellow_reserved_budget(budget, share, ygap, False, True, enabled=True, hard_floor=2000.0)
        b = cmp.yellow_bank_accrue(b, reserved)
        room = (reserved - 0.0) + cmp.yellow_bank_available(b, ygap, False)
        if cmp.floor_verdict(min(room, 161_431.0), min_buy, room) == "buy":
            b, _ = cmp.yellow_bank_charge(b, min(room, 161_431.0))
            day_bought = d
            break
    assert day_bought == 10, day_bought
    assert b.banked == 0.0 and b.today_spent == 4724.0
