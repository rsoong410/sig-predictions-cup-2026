"""Portfolio-level budget: resting quotes cannot starve takes; pairs shrink as whole sets."""

from sigcup.db import Store
from sigcup.engine import Engine
from sigcup.executor import PaperExecutor
from sigcup.strategies.base import PRIORITY_PAIR, PRIORITY_QUOTE, PRIORITY_TAKE, Intent

from conftest import make_fv, make_order, make_state

BANK = 100_000.0


def engine(cfg, tmp_path):
    store = Store.open(tmp_path / "a.db")
    return Engine(cfg, store, None, PaperExecutor(cfg, store))


def intent(kind, mid, side, price, qty, fv, prio, gid=None):
    return Intent(strategy=kind, market_id=mid, exchange_id="e" + mid, kind=kind, side=side, price=price, qty=qty,
                  fv=fv, priority=prio, group_id=gid)


def test_takes_funded_even_when_quotes_fill_maker_budget(cfg, tmp_path):
    eng = engine(cfg, tmp_path)
    # resting quotes already use the whole maker budget (50% of bankroll)
    rest = make_state(make_fv(0.5), orders=[make_order("o1", "bid", 0.50, 100_000)], mid="1", ex="e1")
    s2 = make_state(make_fv(0.9), mid="2", ex="e2")
    s3 = make_state(make_fv(0.5), mid="3", ex="e3")
    out = eng.allocate([
        intent("quote", "3", "bid", 0.45, 1000, 0.5, PRIORITY_QUOTE),
        intent("take", "2", "bid", 0.50, 20_000, 0.9, PRIORITY_TAKE),
    ], {"1": rest, "2": s2, "3": s3}, BANK)
    kinds = {i.kind: i for i in out}
    assert kinds["take"].qty == 20_000  # 10k of the remaining 50k total budget
    assert "quote" not in kinds  # maker budget exhausted


def test_quotes_shrink_to_budget_and_tiny_ones_drop(cfg, tmp_path):
    eng = engine(cfg, tmp_path)
    states = {str(i): make_state(make_fv(0.5), mid=str(i), ex=f"e{i}") for i in range(4)}
    ints = [intent("quote", str(i), "bid", 0.40, 50_000, 0.5, PRIORITY_QUOTE) for i in range(4)]
    out = eng.allocate(ints, states, BANK)
    total = sum(i.qty * 0.40 for i in out if i.kind == "quote")
    assert total <= 0.5 * BANK + 1e-6
    assert all(i.qty * 0.40 >= cfg.maker.min_quote_notional for i in out)


def test_pairs_shrink_as_sets(cfg, tmp_path):
    cfg.risk.max_total_exposure_pct = 10  # 10k budget
    eng = engine(cfg, tmp_path)
    states = {"1": make_state(make_fv(0.4), mid="1", ex="e1"), "2": make_state(make_fv(0.6), mid="2", ex="e2")}
    legs = [intent("pair", "1", "bid", 0.40, 50_000, 0.4, PRIORITY_PAIR, "g"),
            intent("pair", "2", "bid", 0.55, 50_000, 0.6, PRIORITY_PAIR, "g")]
    out = eng.allocate(legs, states, BANK)
    assert len(out) == 2 and out[0].qty == out[1].qty == int(10_000 / 0.95)


def test_reducing_orders_cost_nothing(cfg, tmp_path):
    cfg.risk.max_total_exposure_pct = 1
    eng = engine(cfg, tmp_path)
    s = make_state(make_fv(0.3), position=5000, avg_cost=0.5, mid="1", ex="e1")
    out = eng.allocate([intent("take", "1", "ask", 0.60, 5000, 0.3, PRIORITY_TAKE)], {"1": s}, BANK)
    assert out and out[0].qty == 5000


def test_unfunded_replacement_cancels_old_quote(cfg, tmp_path):
    cfg.maker.max_total_pct = 0.0
    eng = engine(cfg, tmp_path)
    s = make_state(make_fv(0.5), orders=[make_order("old", "bid", 0.45, 100)], mid="1", ex="e1")
    q = intent("quote", "1", "bid", 0.46, 1000, 0.5, PRIORITY_QUOTE)
    q.cancel_order_ids = ["old"]
    out = eng.allocate([q], {"1": s}, BANK)
    assert len(out) == 1 and out[0].kind == "cancel" and out[0].cancel_order_ids == ["old"]
