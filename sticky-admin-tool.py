"""
title: Sticky Routing Admin Tool
author: Vinci Chow
author_url: https://github.com/ticoneva
version: 0.1.0
license: MIT

Companion to the Model Router filter's sticky routing. Reads and writes the
same Redis keys the filter does (oi-model-router:sticky:{router}:{user_id},
value = the load-balancer member model the user is pinned to, TTL = the
sticky window), so this tool must point at the same redis_url as the filter.

Permissions: admins may query, re-pin, and clear anyone's sticky routing;
everyone else may query only their own (an empty user parameter means "me")
and can never modify — not even their own pin.

The "router" identifier is the filter's sticky namespace: the sticky_router_id
valve when set, otherwise the ID of the load-balancer base model calling the
filter (each model family running its own load-balancer copy keeps an
independent affinity). Leave router empty to report or re-pin every
identifier the user currently has state under.

A pin only takes effect while the pinned model is part of that router's
load_balancer_models pool at request time. This tool cannot see the filter's
valves, so it cannot verify pool membership — but it does verify the model ID
exists on this Open WebUI instance when __request__ is available, since the
filter hard-excludes unknown IDs and such a pin would never apply.

User resolution calls Open WebUI's user repository and handles both the
pre-0.9 sync API and the 0.9+ async API; lookup failures are reported as
error strings rather than silently falling back to a raw-ID Redis query.
"""

import inspect
import re
from typing import Any, Optional, Tuple
from pydantic import BaseModel, Field

# Must match the key prefix hardcoded in model-router.py's _sticky_key.
_STICKY_PREFIX = "oi-model-router:sticky:"

# Resolve a user by email/name in addition to raw ID, when Open WebUI's
# user model is importable (i.e. when running inside Open WebUI).
try:
    from open_webui.models.users import Users
except ImportError:
    Users = None


class UserLookupError(ValueError):
    """A user query matched several users, or the Open WebUI user backend
    raised while resolving — both are surfaced to the caller instead of
    silently falling back to treating the query as a raw user ID."""


def _display(resolved: dict) -> str:
    """'Name <email>' when both are known, else whichever we have."""
    name, email = resolved.get("name", ""), resolved.get("email", "")
    if name and email and name != email:
        return f"{name} <{email}>"
    return name or email or resolved.get("id", "?")


class Tools:
    class Valves(BaseModel):
        redis_url: str = Field(
            default="redis://redis-valkey:6379/0",
            description="Redis URL — must match the model router filter's redis_url.",
        )
        sticky_ttl_minutes: int = Field(
            default=5,
            description=(
                "Sticky window, in minutes, written when setting a pin. Must match the "
                "filter's sticky_ttl_minutes valve for consistent behaviour; the filter "
                "refreshes the window on every request the user makes."
            ),
        )

    def __init__(self):
        self.valves = self.Valves()
        # Lazy-initialised Redis client, like the filter's (None = not yet).
        self._redis: Optional[Any] = None

    def _get_redis(self):
        if self._redis is None:
            import redis as _redis

            self._redis = _redis.from_url(self.valves.redis_url, decode_responses=True)
        return self._redis

    async def _resolve_user(self, query: str) -> Optional[dict]:
        """Accept a raw user ID, email, or name; return the Open WebUI user
        dict when resolvable, else None. Raises UserLookupError on
        ambiguous name matches or backend errors, so the caller can report
        them instead of silently querying Redis with a bad user ID."""
        if Users is None:
            return None

        async def run(fn, *args, **kwargs):
            """Call a Users method, handling Open WebUI's async transition:
            v0.9.0+ made the user repository async, while v0.8.x is sync.
            A sync call against an async method returns a bare coroutine
            (then fails on attribute access), so detect and await it."""
            result = fn(*args, **kwargs)
            if inspect.iscoroutine(result):
                result = await result
            return result

        # 1. Exact ID
        try:
            user = await run(Users.get_user_by_id, query)
            if user:
                return {"id": user.id, "name": user.name, "email": user.email}
        except UserLookupError:
            raise
        except Exception as e:
            raise UserLookupError(
                f"looking up user ID '{query}' in Open WebUI failed: {e!r}"
            )
        # 2. Exact email
        try:
            user = await run(Users.get_user_by_email, query)
            if user:
                return {"id": user.id, "name": user.name, "email": user.email}
        except UserLookupError:
            raise
        except Exception as e:
            raise UserLookupError(
                f"looking up email '{query}' in Open WebUI failed: {e!r}"
            )
        # 3. Name/email search via get_users (ilike substring over name
        # and email, case-insensitive). An exact name match wins over
        # substring hits so "llm" resolves even if "llm-bot" also exists;
        # otherwise multiple matches are an error listing the candidates.
        try:
            result = await run(Users.get_users, filter={"query": query})
            users = result.get("users", []) if isinstance(result, dict) else []
            matches = [u for u in users if u.name.lower() == query.lower()] or users
            if len(matches) == 1:
                u = matches[0]
                return {"id": u.id, "name": u.name, "email": u.email}
            if len(matches) > 1:
                names = ", ".join(f"{u.name} <{u.email}>" for u in matches[:10])
                raise UserLookupError(
                    f"'{query}' matches {len(matches)} users: {names}. "
                    "Use the exact email or user ID."
                )
        except UserLookupError:
            raise
        except Exception as e:
            raise UserLookupError(
                f"searching users for '{query}' in Open WebUI failed: {e!r}"
            )
        return None

    @staticmethod
    def _require_admin(__user__: Optional[dict]) -> Optional[str]:
        """Return an error string if the caller is not an admin."""
        if not __user__ or __user__.get("role") != "admin":
            return "Error: this tool is restricted to administrators."
        return None

    @staticmethod
    def _caller_is_admin(__user__: Optional[dict]) -> bool:
        """Open WebUI passes __user__ as a flat model_dump() dict with
        id/name/email/role at the top level (verified v0.8.10 and v0.11.0)."""
        if not __user__:
            return False
        return __user__.get("role") == "admin"

    async def _target_user(
        self, user: str, __user__: Optional[dict]
    ) -> Tuple[Optional[dict], Optional[str]]:
        """Resolve which account an operation targets and how to display it.

        Returns (resolved, error). Admins may target anyone (empty `user`
        means themselves); non-admins are pinned to their own account — the
        `user` parameter is ignored entirely (except when naming their own
        ID/email/name), so a non-admin cannot read another account by naming
        it. Non-admins also never see candidate names/emails from ambiguity
        errors."""
        if self._caller_is_admin(__user__):
            if not user:
                caller = __user__ or {}
                resolved = {
                    "id": caller.get("id", ""),
                    "name": caller.get("name", ""),
                    "email": caller.get("email", ""),
                }
                if not resolved["id"]:
                    return None, "Error: could not determine your account."
                return resolved, None
            try:
                resolved = await self._resolve_user(user)
            except UserLookupError as e:
                return None, f"Error: {e}"
            if resolved is not None:
                return resolved, None
            if Users is not None:
                # The user backend is importable but found no match — a
                # typo'd name would otherwise silently query the wrong
                # (nonexistent) Redis key.
                return None, (
                    f"Error: no Open WebUI user found for '{user}'. "
                    "Use an exact ID, email, or unique name."
                )
            # open_webui not importable (module renamed? running outside
            # Open WebUI?) — best effort: treat the query as a raw user ID.
            return {"id": user, "name": user, "email": ""}, None
        # Non-admin: always self
        caller = __user__ or {}
        if not caller.get("id"):
            return None, "Error: could not determine your account."
        named = (user or "").strip()
        if named and named not in (
            caller.get("id", ""),
            caller.get("email", ""),
            caller.get("name", ""),
        ):
            # Don't confirm whether the named user exists, or reveal their
            # name/email — just refuse.
            return None, (
                "Error: you can only view your own sticky routing. "
                "Leave the user parameter empty to see your own."
            )
        resolved = {
            "id": caller.get("id", ""),
            "name": caller.get("name", ""),
            "email": caller.get("email", ""),
        }
        return resolved, None

    @staticmethod
    def _sticky_key(router: str, user_id: str) -> str:
        """Identical to the filter's _sticky_key, so tool-written pins are
        exactly what the filter reads (and vice versa)."""
        return f"{_STICKY_PREFIX}{router}:{user_id}"

    @staticmethod
    def _glob_escape(s: str) -> str:
        """Escape glob metacharacters for SCAN MATCH — Open WebUI user IDs
        are plain UUIDs, but stay correct for any ID."""
        return re.sub(r"([*?\[\]\\])", r"\\\1", s)

    def _routers_for_user(self, r, user_id: str):
        """All sticky-routing identifiers a user currently has state under,
        as [(router, key)]. The router segment may itself contain ':' (model
        IDs like ollama's 'llama3:8b' do), so the user ID is always taken as
        the last ':'-separated segment."""
        pattern = f"{_STICKY_PREFIX}*:{self._glob_escape(user_id)}"
        found = []
        for key in r.scan_iter(match=pattern):
            body = key[len(_STICKY_PREFIX):]
            router, _, uid = body.rpartition(":")
            if uid == user_id and router:
                found.append((router, key))
        return found

    @staticmethod
    def _fmt_ttl(secs: int) -> str:
        """Human-readable remaining TTL from redis TTL()."""
        if secs < 0:
            return "no expiry"
        if secs < 60:
            return f"{secs}s"
        m, s = divmod(secs, 60)
        return f"{m}m {s:02d}s"

    @staticmethod
    def _known_model_ids(__request__: Optional[Any]) -> Optional[set]:
        """Model IDs registered on this Open WebUI instance, or None when
        the registry is unavailable (no __request__, or an empty registry,
        e.g. at startup) — callers fail open in that case, exactly like the
        filter's existence check."""
        if __request__ is None:
            return None
        try:
            state_models = getattr(__request__.app.state, "MODELS", None)
            if isinstance(state_models, dict) and state_models:
                return set(state_models)
            if isinstance(state_models, list) and state_models:
                return {m.get("id") for m in state_models if isinstance(m, dict)}
        except Exception:
            pass
        return None

    async def query_sticky_routing(
        self,
        user: str = "",
        router: str = "",
        __user__: Optional[dict] = None,
        __request__: Optional[Any] = None,
    ) -> str:
        """
        Query which load-balancer server a user is sticky-routed to.
        Admins may query anyone; everyone else sees only their own —
        leave user empty to mean yourself. Reports the pinned model and
        remaining sticky window per router identifier.

        :param user: Open WebUI user ID, email, or name (admin-only; must match uniquely). Non-admins: leave empty to see your own.
        :param router: Sticky-routing identifier — the filter's sticky_router_id valve, or the load-balancer base model's ID when that valve is empty. Leave empty to report every identifier the user has state under.
        :return: Formatted sticky-routing status per router identifier.
        """
        resolved, err = await self._target_user(user, __user__)
        if err:
            return err

        try:
            return self._query_impl(resolved, (router or "").strip(), __request__)
        except Exception as e:
            return f"Error querying sticky routing: {e}"

    def _query_impl(
        self, resolved: dict, router: str, __request__: Optional[Any]
    ) -> str:
        r = self._get_redis()
        user_id = resolved["id"]
        display = _display(resolved)
        known_ids = self._known_model_ids(__request__)

        entries = self._routers_for_user(r, user_id)
        if router:
            entries = [(rt, k) for rt, k in entries if rt == router]
        if not entries:
            scope = f" under router '{router}'" if router else ""
            return (
                f"No sticky routing state found for {display}{scope}. "
                "The next request through a load balancer will be selected "
                "freshly (and recorded then)."
            )
        entries.sort(key=lambda x: x[0])

        lines = [f"Sticky routing for {display}:"]
        for rt, key in entries:
            model = r.get(key)
            if model is None:
                continue
            ttl = r.ttl(key)
            note = ""
            if known_ids is not None and model not in known_ids:
                note = (
                    " [warning: this model no longer exists on this instance — "
                    "the router will ignore the pin]"
                )
            lines.append(f"[{rt}]")
            lines.append(
                f"  pinned to: {model} (expires in {self._fmt_ttl(ttl)}){note}"
            )
        if len(lines) == 1:
            return f"No sticky routing state found for {display}."
        return "\n".join(lines)

    async def set_sticky_routing(
        self,
        user: str,
        model_id: str,
        router: str = "",
        confirm: bool = False,
        __user__: Optional[dict] = None,
        __request__: Optional[Any] = None,
    ) -> str:
        """
        Change the load-balancer server a user is sticky-routed to, by
        writing the pin the model router filter reads. Takes effect on the
        user's next request; the filter keeps refreshing the window while
        they keep using it. Admin-only.

        :param user: Open WebUI user ID, email, or name (must match uniquely). Leave empty to pin yourself.
        :param model_id: The load-balancer member model to pin the user to (a backend model configured in that router's load_balancer_models).
        :param router: Sticky-routing identifier — the filter's sticky_router_id valve, or the load-balancer base model's ID when that valve is empty. Leave empty to re-pin every identifier the user currently has state under.
        :param confirm: Must be True for the change to happen; protects against accidental model-triggered calls.
        :return: Summary of the re-pinned routers.
        """
        denied = self._require_admin(__user__)
        if denied:
            return denied
        model_id = (model_id or "").strip()
        if not model_id:
            return (
                "Error: model_id is required — the load-balancer member "
                "model to pin the user to."
            )
        if not confirm:
            return (
                "No changes made — call again with confirm=true to pin "
                f"{model_id} for this user. The change is live immediately."
            )

        resolved, err = await self._target_user(user, __user__)
        if err:
            return err

        try:
            return self._set_impl(
                resolved, model_id, (router or "").strip(), __request__
            )
        except Exception as e:
            return f"Error setting sticky routing: {e}"

    def _set_impl(
        self, resolved: dict, model_id: str, router: str, __request__: Optional[Any]
    ) -> str:
        r = self._get_redis()
        user_id = resolved["id"]
        display = _display(resolved)

        # The filter hard-excludes model IDs missing from the instance's
        # registry, so a pin on one would never take effect — refuse early
        # rather than write a dead pin. Fails open when the registry is
        # unavailable (no __request__, or empty registry).
        known_ids = self._known_model_ids(__request__)
        if known_ids is not None and model_id not in known_ids:
            return (
                f"Error: model '{model_id}' does not exist on this Open WebUI "
                "instance. The router filter excludes unknown model IDs, so "
                "this pin would never take effect. Use a model ID that "
                "exists on this instance."
            )

        if router:
            targets = [(router, self._sticky_key(router, user_id))]
        else:
            targets = self._routers_for_user(r, user_id)
            if not targets:
                return (
                    f"No sticky routing state found for {display} — nothing to "
                    "re-pin. Specify the router identifier to pin them anyway "
                    "(this creates state)."
                )

        ttl = max(1, int(self.valves.sticky_ttl_minutes) * 60)
        previous = {rt: r.get(key) for rt, key in targets}
        with r.pipeline() as pipe:
            for _, key in targets:
                pipe.set(key, model_id, ex=ttl)
            pipe.execute()

        summary = "; ".join(
            f"{rt}: {old or '(no previous pin)'} -> {model_id}"
            for rt, old in sorted(previous.items())
        )
        return (
            f"Set sticky routing for {display} — {summary}. "
            f"Window: {self.valves.sticky_ttl_minutes} min, refreshed by the "
            "router on each request. The pin only takes effect while the "
            "model is part of that router's load_balancer_models pool."
        )

    async def clear_sticky_routing(
        self,
        user: str,
        router: str = "",
        confirm: bool = False,
        __user__: Optional[dict] = None,
    ) -> str:
        """
        Remove a user's sticky-routing pins so their next request is
        load-balanced freshly instead of staying on the pinned server.
        Admin-only.

        :param user: Open WebUI user ID, email, or name (must match uniquely).
        :param router: Sticky-routing identifier — the filter's sticky_router_id valve, or the load-balancer base model's ID when that valve is empty. Leave empty to clear ALL identifiers for the user.
        :param confirm: Must be True for the deletion to happen; protects against accidental model-triggered calls.
        :return: Summary of what was cleared.
        """
        denied = self._require_admin(__user__)
        if denied:
            return denied
        if not confirm:
            return (
                "No changes made — call again with confirm=true to delete "
                "sticky state. The user's next request will be load-balanced "
                "freshly."
            )

        resolved, err = await self._target_user(user, __user__)
        if err:
            return err

        try:
            return self._clear_impl(resolved, (router or "").strip())
        except Exception as e:
            return f"Error clearing sticky routing: {e}"

    def _clear_impl(self, resolved: dict, router: str) -> str:
        r = self._get_redis()
        user_id = resolved["id"]
        display = _display(resolved)

        entries = self._routers_for_user(r, user_id)
        if router:
            entries = [(rt, k) for rt, k in entries if rt == router]
        if not entries:
            scope = f" under router '{router}'" if router else ""
            return f"No sticky routing state found for {display}{scope}."

        deleted = sum(r.delete(k) for _, k in entries)
        routers = ", ".join(rt for rt, _ in sorted(entries))
        return (
            f"Cleared sticky routing for {display} on routers: {routers} "
            f"({deleted} key(s) deleted). Their next request will be "
            "load-balanced normally."
        )
