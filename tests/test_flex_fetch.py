"""IBKR Flex fetch resilience (2026-06-29): the deposit sync was dying on IBKR's transient
"Statement could not be generated at this time. Please try again shortly." (and the 'generation
in progress' ErrorCode 1019), which are RETRYABLE — not fatal. `_flex_is_transient` decides
which Flex errors should be retried vs raised, so deposits actually land in the invested ledger.
"""
from src.portfolio.capital_injections import _flex_is_transient


def test_send_request_throttle_message_is_transient():
    assert _flex_is_transient(
        None, "Statement could not be generated at this time. Please try again shortly."
    ) is True


def test_error_code_1019_is_transient():
    assert _flex_is_transient("1019", "Statement generation in progress") is True


def test_generation_in_progress_text_is_transient():
    assert _flex_is_transient(None, "Statement generation in progress.") is True


def test_permanent_error_is_not_transient():
    # A real config/permission error must NOT be retried — it should raise.
    assert _flex_is_transient("1003", "Invalid query.") is False
    assert _flex_is_transient(None, "Token has expired.") is False


def test_empty_is_not_transient():
    assert _flex_is_transient(None, None) is False
    assert _flex_is_transient("", "") is False


class _Resp:
    def __init__(self, text):
        self.text = text
    def raise_for_status(self):
        pass


def test_getstatement_in_progress_envelope_is_not_returned_as_data(monkeypatch):
    """The finished statement is <FlexQueryResponse>. A <FlexStatementResponse> envelope during the
    GetStatement poll (ErrorCode 1019 'generation in progress' — what the slower options query
    returned) must be RETRIED, not returned as the statement (which silently parsed to 0 deposits)."""
    import src.portfolio.capital_injections as ci

    send = '<FlexStatementResponse><Status>Success</Status><ReferenceCode>123</ReferenceCode></FlexStatementResponse>'
    in_progress = ('<FlexStatementResponse><Status>Warn</Status><ErrorCode>1019</ErrorCode>'
                   '<ErrorMessage>Statement generation in progress, please try again shortly.</ErrorMessage></FlexStatementResponse>')
    real = '<FlexQueryResponse queryName="x"><FlexStatements><FlexStatement/></FlexStatements></FlexQueryResponse>'
    seq = [_Resp(send), _Resp(in_progress), _Resp(real)]

    monkeypatch.setattr(ci.time, "sleep", lambda *_: None)
    monkeypatch.setattr(ci.requests, "get", lambda *a, **k: seq.pop(0))

    out = ci.fetch_flex_statement("tok", "qid")
    assert "<FlexQueryResponse" in out          # polled PAST the 1019 envelope to the real statement
    assert "1019" not in out
    assert seq == []                             # consumed send + in-progress + real


# ---- 2026-12-21: one SendRequest per call, no rapid retries, process-wide cool-down -------------
# Second self-inflicted lockout: IBKR grants ~one generation per query per day; the old helper's
# 4× backoff retry on "could not be generated" turned a harmless decline into "Too many failed
# attempts", whose timer resets on every attempt. Now: ONE request, raise, cool down 45 min.

_DECLINE = ('<FlexStatementResponse><Status>Warn</Status><ErrorCode>1001</ErrorCode>'
            '<ErrorMessage>Statement could not be generated at this time. Please try again shortly.'
            '</ErrorMessage></FlexStatementResponse>')
_LOCKOUT = ('<FlexStatementResponse><Status>Warn</Status><ErrorCode>1025</ErrorCode>'
            '<ErrorMessage>Too many failed attempts. Please review your configuration.'
            '</ErrorMessage></FlexStatementResponse>')
_OK = '<FlexStatementResponse><Status>Success</Status><ReferenceCode>777</ReferenceCode></FlexStatementResponse>'


def _wire(monkeypatch, responses):
    import src.portfolio.capital_injections as ci
    calls = []
    def fake_get(*a, **k):
        calls.append(k.get("params"))
        return _Resp(responses.pop(0))
    monkeypatch.setattr(ci.requests, "get", fake_get)
    monkeypatch.setattr(ci.time, "sleep", lambda *_: None)
    monkeypatch.setattr(ci, "_flex_cooldown_until", 0.0)
    return ci, calls


def test_decline_sends_exactly_once_and_arms_cooldown(monkeypatch):
    import pytest
    ci, calls = _wire(monkeypatch, [_DECLINE, _OK, _OK])
    with pytest.raises(RuntimeError, match="declined"):
        ci._flex_send_request("tok", "qid")
    assert len(calls) == 1                              # no backoff retries
    assert ci.flex_cooldown_remaining() > 40 * 60       # ~45 min pause armed


def test_lockout_message_stops_immediately_and_arms_cooldown(monkeypatch):
    import pytest
    ci, calls = _wire(monkeypatch, [_LOCKOUT, _OK])
    with pytest.raises(RuntimeError, match="locked out"):
        ci._flex_send_request("tok", "qid")
    assert len(calls) == 1
    assert ci.flex_cooldown_remaining() > 40 * 60


def test_cooldown_blocks_the_next_caller_without_touching_ibkr(monkeypatch):
    """The accrued-interest refresh runs a minute after the deposit sync at 13:00; during the
    cool-down it must not send anything (each attempt resets IBKR's lockout timer)."""
    import pytest
    ci, calls = _wire(monkeypatch, [_DECLINE, _OK])
    with pytest.raises(RuntimeError):
        ci._flex_send_request("tok", "qid")
    with pytest.raises(RuntimeError, match="cooling down"):
        ci._flex_send_request("tok", "qid")
    assert len(calls) == 1                              # second call never reached requests.get


def test_success_is_unaffected_and_sets_no_cooldown(monkeypatch):
    ci, calls = _wire(monkeypatch, [_OK])
    assert ci._flex_send_request("tok", "qid") == "777"
    assert ci.flex_cooldown_remaining() == 0.0


def test_permanent_error_raises_plainly(monkeypatch):
    import pytest
    expired = ('<FlexStatementResponse><Status>Warn</Status><ErrorCode>1020</ErrorCode>'
               '<ErrorMessage>Token has expired.</ErrorMessage></FlexStatementResponse>')
    ci, calls = _wire(monkeypatch, [expired])
    with pytest.raises(RuntimeError, match="Token has expired"):
        ci._flex_send_request("tok", "qid")
    assert len(calls) == 1
