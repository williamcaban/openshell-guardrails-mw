"""Policy options end to end over gRPC, against a fake checks server."""
import time

from guardrails_mw.cache import PassCache
from tests.helpers import assistant, tool_call, tool_result, user

PER_EXCHANGE = {"rail_types": ["input", "tool_call", "tool_result"], "tool_history": "per_exchange"}


def history(n, last=None):
    msgs = [user("go")]
    for i in range(n):
        msgs += [tool_call(f"c{i}", str(i)), tool_result(f"c{i}", last if last and i == n - 1 else f"r{i}")]
    return {"messages": msgs}


# -- input_scope -------------------------------------------------------------------
def test_input_scope(fake_nemo, middleware):
    mw = middleware(fake_nemo.url)
    turns = {"messages": [user("bad earlier"), assistant("no"), user("thanks")]}
    assert mw.run(turns)[0] == "PASS"  # latest_user (default) misses an earlier turn
    assert mw.run(turns, input_scope="all_user_turns")[0] == "DENY"
    several = {"messages": [user("mask"), assistant("x"), user("ok")]}
    assert mw.run(several, input_scope="all_user_turns", on_modified="rewrite") == ("DENY", "unmappable_rewrite")
    assert mw.run({"messages": [user("mask")]}, input_scope="all_user_turns", on_modified="rewrite")[0] == "REWRITE"


# -- tool_history: per_exchange ------------------------------------------------------
def test_per_exchange_calls_and_cache(fake_nemo, middleware):
    mw = middleware(fake_nemo.url)
    assert mw.run(history(4), **PER_EXCHANGE)[0] == "PASS"
    assert len(fake_nemo.payloads) == 5  # one input call plus one per exchange
    # Calls run in parallel: find the input call by its rail types, not by arrival order.
    [conversation] = [p for p in fake_nemo.payloads if p["guardrails"]["rail_types"] == ["input"]]
    assert "tool" not in [m["role"] for m in conversation["messages"]]
    fake_nemo.payloads.clear()
    mw.run(history(5), **PER_EXCHANGE)
    assert len(fake_nemo.payloads) == 2  # the input call and the one new exchange


def test_per_exchange_denials(fake_nemo, middleware):
    mw = middleware(fake_nemo.url)
    mw.run(history(4), **PER_EXCHANGE)
    assert mw.run(history(6, "bad"), **PER_EXCHANGE)[0] == "DENY"
    assert mw.run(history(6, "bad"), **PER_EXCHANGE)[0] == "DENY"  # denials are not cached
    poisoned = history(6, "bad")["messages"] + [tool_call("z", "9"), tool_result("z", "fine")]
    assert mw.run({"messages": poisoned}, **PER_EXCHANGE)[0] == "DENY"  # appending does not hide it
    edited = history(4)
    edited["messages"][2] = tool_result("c0", "bad now")
    assert mw.run(edited, **PER_EXCHANGE)[0] == "DENY"  # an edited old result is judged again
    assert mw.run({"messages": [user("go"), tool_result("nocall", "bad")]}, **PER_EXCHANGE)[0] == "DENY"  # orphan
    assert mw.run(history(1, "mask"), **PER_EXCHANGE, on_modified="rewrite")[0] == "DENY"


def test_per_exchange_runs_in_parallel(fake_nemo, middleware):
    fake_nemo.delay_s = 0.3
    started = time.monotonic()
    middleware(fake_nemo.url).run({"messages": [user("fresh")] + history(8)["messages"][1:]}, **PER_EXCHANGE)
    assert time.monotonic() - started < 1.2  # 9 calls, 8 at a time: two rounds of 0.3 s


def test_per_exchange_without_tool_traffic_still_asks(fake_nemo, middleware):
    middleware(fake_nemo.url).run({"messages": [user("hi")]}, rail_types=["tool_call"], tool_history="per_exchange")
    assert len(fake_nemo.payloads) == 1


def test_unreachable_server_fails_closed(middleware):
    mw = middleware("http://127.0.0.1:9/v1/checks")
    assert mw.run({"messages": [user("hi")]})[0] == "RPC_ERROR"
    assert mw.run({"messages": [user("hi")]}, rail_types=["tool_call"], tool_history="per_exchange")[0] == "RPC_ERROR"
    assert mw.run(history(2), **PER_EXCHANGE)[0] == "RPC_ERROR"


def test_slow_server_fails_closed(fake_nemo, middleware):
    fake_nemo.delay_s = 1.0
    assert middleware(fake_nemo.url, timeout_s=0.3).run({"messages": [user("hi")]})[0] == "RPC_ERROR"


# -- other options --------------------------------------------------------------------
IMAGE = {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"},
                                                    {"type": "image_url", "image_url": {"url": "x"}}]}]}


def test_non_text_parts(fake_nemo, middleware):
    mw = middleware(fake_nemo.url)
    assert mw.run(IMAGE) == ("DENY", "non_text_content")
    assert mw.run(IMAGE, non_text_parts="allow_text_only")[0] == "PASS"


def test_observe_never_denies(fake_nemo, middleware):
    assert middleware(fake_nemo.url).run({"messages": [user("bad")]}, mode="observe")[0] == "PASS"


def test_token_is_sent_as_bearer(fake_nemo, middleware):
    middleware(fake_nemo.url, guardrails_token="test-token").run({"messages": [user("hi")]})
    assert fake_nemo.auth_headers == ["Bearer test-token"]


def test_cache_expiry_and_bound():
    now = [0.0]
    cache = PassCache(10, max_entries=2, clock=lambda: now[0])
    cache.add("a")
    assert cache.hit("a")
    now[0] = 11
    assert not cache.hit("a")
    cache.add("a"), cache.add("b"), cache.add("c")
    assert not cache.hit("a") and cache.hit("c")
    off = PassCache(0)
    off.add("a")
    assert not off.hit("a")
