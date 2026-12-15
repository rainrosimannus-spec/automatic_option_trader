"""The brain loop with a fake Anthropic client: tools answered, plan validated, resubmit on a bad plan."""
from types import SimpleNamespace as NS

from src.scottish.brain import Plan, run_brain, TOOLS
from src.scottish.config import ScottishConfig


class FakeClient:
    """Scripted responses: each entry is a list of content blocks."""
    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        blocks = self.turns.pop(0)
        stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
        return NS(content=blocks, stop_reason=stop, model="claude-opus-5-5",
                  usage=NS(input_tokens=100, output_tokens=20, cache_read_input_tokens=0, cache_creation_input_tokens=0))


def tu(name, inp, i="t1"):
    return NS(type="tool_use", name=name, input=inp, id=i)


GOOD = {"thesis": "buy a little SPY", "regime": "calm uptrend",
        "orders": [{"symbol": "spy", "action": "BUY", "quantity": 2, "sec_type": "STK", "right": "", "strike": 0, "expiry": "",
                    "order_type": "LMT", "limit_price": 600.5, "intent": "open", "group": "", "rationale": "trend"}],
        "rules": [{"contract_key": "SPY", "kind": "stop_below", "level": 580, "note": "thesis wrong"}],
        "cancel_rule_ids": [], "next_review": "tomorrow 09:45"}


def test_research_then_plan():
    client = FakeClient([[NS(type="text", text="let me look"), tu("get_quotes", {"symbols": ["SPY"]})],
                         [tu("submit_plan", GOOD, "t2")]])
    seen = {}
    tools = {"get_quotes": lambda symbols: seen.setdefault("q", symbols) and {"SPY": {"bid": 600, "ask": 600.2}}}
    res = run_brain(ScottishConfig(), "briefing", tools, client=client)
    assert res.error == "" and isinstance(res.plan, Plan)
    assert res.plan.orders[0].symbol == "SPY" and res.plan.rules[0].kind == "stop_below"
    assert seen["q"] == ["SPY"] and res.tool_calls == 2 and res.input_tokens == 200
    # the tool result went back as a tool_result block, and the request carried thinking + effort + fallbacks
    second = client.calls[1]
    assert second["messages"][-1]["content"][0]["type"] == "tool_result"
    assert second["thinking"] == {"type": "adaptive"} and second["output_config"] == {"effort": "high"}
    assert second["extra_body"] == {"fallbacks": "default"} and "server-side-fallback" in second["extra_headers"]["anthropic-beta"]
    assert second["tools"] is TOOLS


def test_bad_plan_is_bounced_back_and_resubmitted():
    bad = dict(GOOD, orders=[dict(GOOD["orders"][0], quantity=0)])
    client = FakeClient([[tu("submit_plan", bad)], [tu("submit_plan", GOOD, "t2")]])
    res = run_brain(ScottishConfig(), "b", {}, client=client)
    assert res.plan is not None and res.plan.orders[0].quantity == 2
    bounced = client.calls[1]["messages"][2]["content"][0]   # the shared list grows after the call: index the bounce itself
    assert bounced.get("is_error") is True and "plan rejected" in bounced["content"]


def test_no_action_and_plain_text_end():
    res = run_brain(ScottishConfig(), "b", {}, client=FakeClient([[tu("no_action", {"reason": "no edge"})]]))
    assert res.plan is None and res.no_action_reason == "no edge" and res.error == ""
    res = run_brain(ScottishConfig(), "b", {}, client=FakeClient([[NS(type="text", text="nothing to do")]]))
    assert res.plan is None and "nothing to do" in res.no_action_reason


def test_tool_budget_and_refusal():
    cfg = ScottishConfig(max_tool_calls=1)
    client = FakeClient([[tu("get_quotes", {"symbols": ["A"]})], [tu("get_quotes", {"symbols": ["B"]}, "t2")],
                         [tu("no_action", {"reason": "ok"}, "t3")]])
    res = run_brain(cfg, "b", {"get_quotes": lambda symbols: {"x": 1}}, client=client)
    assert "budget exhausted" in client.calls[2]["messages"][4]["content"][0]["content"]   # shared list: the 2nd tool result
    assert res.no_action_reason == "ok"

    class Refuse(FakeClient):
        def _create(self, **kw):
            return NS(content=[], stop_reason="refusal", model="m", usage=None)
    res = run_brain(ScottishConfig(), "b", {}, client=Refuse([]))
    assert res.plan is None and "declined" in res.error


def test_api_error_is_reported_not_raised():
    class Boom(FakeClient):
        def _create(self, **kw):
            raise RuntimeError("503 overloaded")
    res = run_brain(ScottishConfig(), "b", {}, client=Boom([]))
    assert res.plan is None and "503" in res.error


def test_no_action_records_the_tactics_priced_and_the_prompt_has_no_xsp_anchor():
    res = run_brain(ScottishConfig(), "b", {}, client=FakeClient([[tu("no_action", {"reason": "no edge", "tactics_priced": ["index_premium", "stock", "bogus"]})]]))
    assert res.plan is None and res.tactics_priced == ["index_premium", "stock"]
    from src.scottish.brain import SYSTEM_PROMPT, TOOLS
    assert "cleanest way" not in SYSTEM_PROMPT and "menu_review" in SYSTEM_PROMPT and "one instrument among thousands" in SYSTEM_PROMPT
    na = next(t for t in TOOLS if t["name"] == "no_action")
    assert "tactics_priced" in na["input_schema"]["required"]
