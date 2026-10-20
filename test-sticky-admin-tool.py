"""Tests for sticky-admin-tool.py simulating the Open WebUI tool runtime.

Run: python3 test-sticky-admin-tool.py
"""

import asyncio
import importlib.util
import os
import re
import sys
import types
from types import SimpleNamespace

import fakeredis

_spec = importlib.util.spec_from_file_location(
    "sticky_admin_tool",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "sticky-admin-tool.py"),
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
_mod.Users = None  # deterministic: no user backend unless a section installs one
Tools = _mod.Tools

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS: {name}")
    else:
        FAIL += 1
        print(f"  FAIL: {name} {detail}")


def run(coro):
    return asyncio.run(coro)


def make_tool():
    t = Tools()
    t._redis = fakeredis.FakeStrictRedis(decode_responses=True)
    return t


def admin():
    return {"id": "admin-id", "role": "admin", "email": "a@b.c", "name": "Admin"}


def pleb():
    return {"id": "u1", "role": "user", "email": "x@y.z", "name": "Pleb"}


def seed(t, router, user_id, model, ttl=300):
    """Write a pin in the filter's exact key format."""
    t._get_redis().set(f"oi-model-router:sticky:{router}:{user_id}", model, ex=ttl)


def fake_request(models):
    """Stand-in for __request__ carrying app.state.MODELS (dict or list)."""
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(MODELS=models)))


print("== 1. Permission gating ==")
t = make_tool()
seed(t, "pool-a", "u1", "m1")
out = run(t.query_sticky_routing(user="somebody-else", __user__=pleb()))
check(
    "non-admin querying someone else is refused",
    out.startswith("Error: you can only view your own"),
    out,
)
out = run(t.set_sticky_routing(user="u1", model_id="m2", confirm=True, __user__=pleb()))
check("non-admin blocked from set", out.startswith("Error: this tool is restricted"))
out = run(t.clear_sticky_routing(user="u1", confirm=True, __user__=pleb()))
check("non-admin blocked from clear", out.startswith("Error: this tool is restricted"))
out = run(t.query_sticky_routing(user="u1", __user__=pleb()))
check("non-admin querying own id works", "pinned to: m1" in out, out)
out = run(t.query_sticky_routing(user="", __user__=pleb()))
check("non-admin empty user means self", "Sticky routing for Pleb <x@y.z>" in out, out)
out = run(t.query_sticky_routing(user="x@y.z", __user__=pleb()))
check("non-admin naming own email allowed", "pinned to: m1" in out, out)
out = run(t.query_sticky_routing(user="Pleb", __user__=pleb()))
check("non-admin naming own name allowed", "pinned to: m1" in out, out)
out = run(t.query_sticky_routing(user="u1", __user__=admin()))
check("admin allowed", "pinned to: m1" in out, out)
out = run(t.query_sticky_routing(user="", __user__=admin()))
check("admin empty user means self", "No sticky routing state found for Admin <a@b.c>" in out, out)

print("== 2. Query reporting ==")
t = make_tool()
seed(t, "pool-a", "u1", "m1", ttl=300)
seed(t, "pool-b", "u1", "m2", ttl=45)
seed(t, "llama3:8b", "u1", "m3")  # router ID containing ':'
out = run(t.query_sticky_routing(user="u1", __user__=admin()))
check("query lists all routers sorted", out.index("[pool-a]") < out.index("[pool-b]"), out)
check("models reported per router", "pinned to: m1" in out and "pinned to: m2" in out, out)
check(
    "ttl reported for minutes and seconds",
    re.search(r"m1 \(expires in [45]m \d{2}s\)", out) and "m2 (expires in 45s" in out,
    out,
)
check(
    "router id containing ':' parses as one segment",
    "[llama3:8b]" in out and "pinned to: m3" in out,
    out,
)
check("other users' keys not mixed in", "stranger" not in out, out)

# router filter isolates
out = run(t.query_sticky_routing(user="u1", router="pool-b", __user__=admin()))
check("router filter isolates", "[pool-b]" in out and "[pool-a]" not in out, out)
out = run(t.query_sticky_routing(user="u1", router="no-such-router", __user__=admin()))
check(
    "no state under a specific router",
    "No sticky routing state found for u1 under router 'no-such-router'" in out,
    out,
)

# no state at all; user-id suffix must not collide with other users
t = make_tool()
seed(t, "pool-a", "u1", "m1")
out = run(t.query_sticky_routing(user="1", __user__=admin()))
check("user '1' does not see user 'u1' keys", "No sticky routing state found" in out, out)
out = run(t.query_sticky_routing(user="stranger", __user__=admin()))
check("no state message", "No sticky routing state found" in out, out)

# registry annotation via __request__
t = make_tool()
seed(t, "pool-a", "u1", "ghost-model")
out = run(
    t.query_sticky_routing(user="u1", __user__=admin(), __request__=fake_request({"m1": {}, "m2": {}}))
)
check(
    "nonexistent model annotated in query",
    "warning: this model no longer exists" in out,
    out,
)
out = run(t.query_sticky_routing(user="u1", __user__=admin()))
check("no annotation without __request__", "warning" not in out, out)
out = run(
    t.query_sticky_routing(user="u1", __user__=admin(), __request__=fake_request(None))
)
check("no annotation with empty registry", "warning" not in out, out)

print("== 3. Set (admin) ==")
t = make_tool()

# confirm gate and validations
out = run(t.set_sticky_routing(user="u1", model_id="m2", router="pool-a", confirm=False, __user__=admin()))
check("set refused without confirm", "No changes made" in out, out)
check("nothing written without confirm", not t._get_redis().keys("oi-model-router:sticky:*"))
out = run(t.set_sticky_routing(user="u1", model_id="", router="pool-a", confirm=True, __user__=admin()))
check("empty model_id rejected", out.startswith("Error: model_id is required"), out)
out = run(t.set_sticky_routing(user="u1", model_id="   ", confirm=True, __user__=admin()))
check("whitespace model_id rejected", out.startswith("Error: model_id is required"), out)

# create a new pin on an explicit router
out = run(t.set_sticky_routing(user="u1", model_id="m2", router="pool-a", confirm=True, __user__=admin()))
check("set reports creation", "Set sticky routing" in out and "(no previous pin) -> m2" in out, out)
key = "oi-model-router:sticky:pool-a:u1"
r = t._get_redis()
check("pin written in filter key format", r.get(key) == "m2", r.get(key))
check("pin has the valve TTL", 240 <= r.ttl(key) <= 300, r.ttl(key))

# overwrite reports previous value
out = run(t.set_sticky_routing(user="u1", model_id="m1", router="pool-a", confirm=True, __user__=admin()))
check("set reports overwrite", "pool-a: m2 -> m1" in out, out)
check("pin updated", r.get(key) == "m1")

# empty router re-pins every existing identifier
seed(t, "pool-b", "u1", "m2")
out = run(t.set_sticky_routing(user="u1", model_id="m3", confirm=True, __user__=admin()))
check(
    "empty router re-pins all identifiers",
    "pool-a: m1 -> m3" in out and "pool-b: m2 -> m3" in out,
    out,
)
check("both keys updated", r.get(key) == "m3" and r.get("oi-model-router:sticky:pool-b:u1") == "m3")

# empty router with no state -> error asking for the identifier
out = run(t.set_sticky_routing(user="stranger", model_id="m1", confirm=True, __user__=admin()))
check("empty router with no state errors", "nothing to re-pin" in out, out)

# admin empty user means self
out = run(t.set_sticky_routing(user="", model_id="m1", router="pool-a", confirm=True, __user__=admin()))
check("admin self-set allowed", r.get("oi-model-router:sticky:pool-a:admin-id") == "m1", out)

print("== 3b. Model existence check via __request__ ==")
t = make_tool()
req = fake_request({"m1": {}, "m2": {}})
out = run(t.set_sticky_routing(user="u1", model_id="ghost", router="pool-a", confirm=True, __user__=admin(), __request__=req))
check(
    "set on nonexistent model refused",
    out.startswith("Error: model 'ghost' does not exist") and "never take effect" in out,
    out,
)
check("nothing written on refusal", not t._get_redis().keys("oi-model-router:sticky:*"))
out = run(t.set_sticky_routing(user="u1", model_id="m2", router="pool-a", confirm=True, __user__=admin(), __request__=req))
check("set on existing model allowed", t._get_redis().get("oi-model-router:sticky:pool-a:u1") == "m2", out)

# list-style registry also works
t = make_tool()
req = fake_request([{"id": "m1"}, {"id": "m2"}])
out = run(t.set_sticky_routing(user="u1", model_id="ghost", router="pool-a", confirm=True, __user__=admin(), __request__=req))
check("list registry also refuses ghosts", out.startswith("Error: model 'ghost'"), out)

# fail-open paths: no __request__, empty registry
t = make_tool()
out = run(t.set_sticky_routing(user="u1", model_id="m2", router="pool-a", confirm=True, __user__=admin()))
check("no __request__ fails open", "Set sticky routing" in out, out)
t = make_tool()
out = run(t.set_sticky_routing(user="u1", model_id="m2", router="pool-a", confirm=True, __user__=admin(), __request__=fake_request({})))
check("empty registry fails open", "Set sticky routing" in out, out)

print("== 4. TTL valve ==")
t = make_tool()
t.valves.sticky_ttl_minutes = 60
run(t.set_sticky_routing(user="u1", model_id="m1", router="pool-a", confirm=True, __user__=admin()))
ttl = t._get_redis().ttl("oi-model-router:sticky:pool-a:u1")
check("custom sticky_ttl_minutes respected", 3500 <= ttl <= 3600, ttl)

print("== 5. Clear (admin) ==")
t = make_tool()
seed(t, "pool-a", "u1", "m1")
seed(t, "pool-b", "u1", "m2")
out = run(t.clear_sticky_routing(user="u1", confirm=False, __user__=admin()))
check("clear refused without confirm", "No changes made" in out, out)
check("state untouched without confirm", t._get_redis().exists("oi-model-router:sticky:pool-a:u1"))
out = run(t.clear_sticky_routing(user="u1", router="pool-a", confirm=True, __user__=admin()))
check("scoped clear reports", "Cleared sticky routing" in out and "pool-a" in out, out)
check("scoped clear removed only pool-a", not t._get_redis().exists("oi-model-router:sticky:pool-a:u1"))
check("pool-b survives", t._get_redis().exists("oi-model-router:sticky:pool-b:u1"))
out = run(t.clear_sticky_routing(user="u1", confirm=True, __user__=admin()))
check("clear all removes the rest", "Cleared sticky routing" in out and not t._get_redis().keys("oi-model-router:sticky:*"), out)
out = run(t.clear_sticky_routing(user="u1", router="pool-a", confirm=True, __user__=admin()))
check("clear on missing state", "No sticky routing state found" in out, out)

print("== 6. Redis errors surface as strings ==")
t = make_tool()


class BrokenRedis:
    def __getattr__(self, name):
        raise ConnectionError("redis down")


t._redis = BrokenRedis()
out = run(t.query_sticky_routing(user="u1", __user__=admin()))
check("query error returned as message", isinstance(out, str) and out.startswith("Error querying"), out)
out = run(t.set_sticky_routing(user="u1", model_id="m1", router="pool-a", confirm=True, __user__=admin()))
check("set error returned as message", isinstance(out, str) and out.startswith("Error setting"), out)
out = run(t.clear_sticky_routing(user="u1", confirm=True, __user__=admin()))
check("clear error returned as message", isinstance(out, str) and out.startswith("Error clearing"), out)

print("== 7. Interop with the model-router filter ==")

# Stub open_webui so model-router.py imports outside Open WebUI (same trick
# as verify_routing.py). The tool module already imported cleanly above with
# Users=None, so the stub does not affect it.
if "open_webui" not in sys.modules:
    owui = types.ModuleType("open_webui")
    owui_utils = types.ModuleType("open_webui.utils")
    owui_misc = types.ModuleType("open_webui.utils.misc")
    owui_misc.get_last_user_message_item = lambda *a, **k: None
    owui_utils.misc = owui_misc
    owui.utils = owui_utils
    sys.modules["open_webui"] = owui
    sys.modules["open_webui.utils"] = owui_utils
    sys.modules["open_webui.utils.misc"] = owui_misc

_mr_spec = importlib.util.spec_from_file_location(
    "model_router",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "model-router.py"),
)
_mr = importlib.util.module_from_spec(_mr_spec)
_mr_spec.loader.exec_module(_mr)

t = make_tool()
f = _mr.Filter()
f._redis = t._redis  # share the same store, as in production

check(
    "key format matches the filter exactly",
    _mr.Filter._sticky_key("pool-a", "u1") == _mod.Tools._sticky_key("pool-a", "u1")
    == "oi-model-router:sticky:pool-a:u1",
)

# filter write -> tool reads
f._set_sticky_model("pool-a", "u1", "m1")
out = run(t.query_sticky_routing(user="u1", __user__=admin()))
check("tool sees a pin written by the filter", "pinned to: m1" in out, out)

# tool write -> filter reads
run(t.set_sticky_routing(user="u1", model_id="m2", router="pool-a", confirm=True, __user__=admin()))
check(
    "filter sees a pin written by the tool",
    f._get_sticky_model("pool-a", "u1") == "m2",
    f._get_sticky_model("pool-a", "u1"),
)

# tool clear -> filter falls back to fresh selection (no sticky target)
run(t.clear_sticky_routing(user="u1", confirm=True, __user__=admin()))
check("filter sees no sticky target after clear", f._get_sticky_model("pool-a", "u1") is None)

print("== 8. User resolution via Open WebUI (mocked Users) ==")


class FakeUser:
    def __init__(self, id, name, email):
        self.id, self.name, self.email = id, name, email


class _FakeUsersBase:
    """Shared exact ID/email lookups and ilike get_users search, mimicking
    open_webui.models.users.Users; subclasses choose sync or async style
    (Open WebUI made the repository async in v0.9.0)."""

    def __init__(self, users):
        self._users = users

    def _by_id(self, q):
        return next((u for u in self._users if u.id == q), None)

    def _by_email(self, q):
        return next((u for u in self._users if u.email.lower() == q.lower()), None)

    def _search(self, query):
        q = (query or "").lower()
        hits = [u for u in self._users if q in u.name.lower() or q in u.email.lower()]
        return {"users": hits, "total": len(hits)}


class FakeUsersSync(_FakeUsersBase):
    """Pre-0.9 style: plain sync methods (v0.8.10)."""

    def get_user_by_id(self, q):
        return self._by_id(q)

    def get_user_by_email(self, q):
        return self._by_email(q)

    def get_users(self, filter=None):
        return self._search((filter or {}).get("query"))


class FakeUsersAsync(_FakeUsersBase):
    """0.9+ style: async methods returning coroutines."""

    async def get_user_by_id(self, q):
        return self._by_id(q)

    async def get_user_by_email(self, q):
        return self._by_email(q)

    async def get_users(self, filter=None):
        return self._search((filter or {}).get("query"))


for style, FakeUsers in (("sync (v0.8)", FakeUsersSync), ("async (v0.9+)", FakeUsersAsync)):
    print(f"-- resolver against {style} Users API --")

    LLM = FakeUser("uuid-llm", "llm", "llm@cuhk.edu.hk")
    BOT = FakeUser("uuid-bot", "llm-bot", "bot@cuhk.edu.hk")
    _mod.Users = FakeUsers(
        [LLM, BOT, FakeUser("uuid-x", "Someone Else", "x@cuhk.edu.hk")]
    )

    t = make_tool()
    seed(t, "pool-a", "uuid-llm", "m1")
    out = run(t.query_sticky_routing(user="llm", __user__=admin()))
    check("name query finds pin under UUID", "pinned to: m1" in out, out)
    check("resolved display shows name and email", "Sticky routing for llm <llm@cuhk.edu.hk>" in out, out)

    out = run(t.query_sticky_routing(user="uuid-llm", __user__=admin()))
    check("id query resolves", "llm <llm@cuhk.edu.hk>" in out, out)

    out = run(t.query_sticky_routing(user="bot@cuhk.edu.hk", __user__=admin()))
    check(
        "email query resolves (no state for this one)",
        "No sticky routing state found for llm-bot <bot@cuhk.edu.hk>" in out,
        out,
    )

    # set resolves the name to the UUID before writing the key
    out = run(t.set_sticky_routing(user="llm", model_id="m2", router="pool-a", confirm=True, __user__=admin()))
    check(
        "set by name writes under the resolved UUID",
        t._get_redis().get("oi-model-router:sticky:pool-a:uuid-llm") == "m2",
        out,
    )

    # exact name match must win over substring siblings ("llm" vs "llm-bot")
    _mod.Users = FakeUsers([LLM, BOT])
    t = make_tool()
    seed(t, "pool-a", "uuid-llm", "m1")
    seed(t, "pool-a", "uuid-bot", "m9")
    out = run(t.query_sticky_routing(user="LLM", router="pool-a", __user__=admin()))
    check(
        "exact name match is case-insensitive and beats substring sibling",
        "pinned to: m1" in out and "m9" not in out,
        out,
    )

    # ambiguous name: two substring matches, no exact match -> error, no guess
    _mod.Users = FakeUsers([BOT, FakeUser("uuid-llm2", "llm-2", "l2@cuhk.edu.hk")])
    t = make_tool()
    seed(t, "pool-a", "uuid-bot", "m1")
    out = run(t.query_sticky_routing(user="llm", __user__=admin()))
    check(
        "ambiguous name returns error listing candidates",
        out.startswith("Error:") and "llm-bot" in out and "llm-2" in out,
        out,
    )
    out = run(t.set_sticky_routing(user="llm", model_id="m2", router="pool-a", confirm=True, __user__=admin()))
    check("ambiguous name blocks set", out.startswith("Error:"), out)
    check(
        "state untouched on ambiguity",
        t._get_redis().get("oi-model-router:sticky:pool-a:uuid-bot") == "m1",
    )

    # unresolvable query is an error, not a silent raw-ID fallback
    _mod.Users = FakeUsers([LLM])
    t = make_tool()
    out = run(t.query_sticky_routing(user="no-such-user", __user__=admin()))
    check(
        "unknown user returns error, no raw-ID fallback",
        out.startswith("Error: no Open WebUI user found") and "no-such-user" in out,
        out,
    )

    # backend raising must surface as an error string, not silent fallback
    class ExplodingUsers(_FakeUsersBase):
        def get_user_by_id(self, q):
            raise RuntimeError("db down")

        def get_user_by_email(self, q):
            raise RuntimeError("db down")

        def get_users(self, filter=None):
            raise RuntimeError("db down")

    if style.startswith("sync"):
        _mod.Users = ExplodingUsers([])
        t = make_tool()
        out = run(t.query_sticky_routing(user="llm", __user__=admin()))
        check(
            "backend error surfaces as Error string (no silent raw-ID fallback)",
            out.startswith("Error:") and "db down" in out,
            out,
        )

_mod.Users = None  # restore

print()
print(f"RESULTS: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
