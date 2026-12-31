"""Tag-aware model routing with priority failover chains and cooldown tracking."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, TypeVar

import structlog

from nahida_bot.agent.providers.errors import (
    ProviderRateLimitError,
    failover_cooldown_seconds,
    is_failover_eligible_error,
    is_provider_wide_error,
)

if TYPE_CHECKING:
    from nahida_bot.agent.providers.manager import ProviderManager, ProviderSlot

logger = structlog.get_logger(__name__)

_T = TypeVar("_T")


@dataclass(slots=True, frozen=True)
class RoutedModel:
    """Result of a model routing resolution."""

    slot: ProviderSlot
    model: str | None
    reason: str

    @property
    def effective_model(self) -> str:
        """Concrete model name served by this route."""
        return self.model or self.slot.default_model


TaskFallback = Literal["session", "default", "disabled", "none"]


class FailoverChatProvider:
    """Lightweight chat proxy executing a failover chain through ``ModelRouter``."""

    def __init__(
        self,
        router: ModelRouter,
        candidates: Sequence[RoutedModel],
        *,
        task: str = "",
    ) -> None:
        self._router = router
        self._candidates = tuple(candidates)
        self._task = task
        self.last_used: RoutedModel | None = (
            self._candidates[0] if self._candidates else None
        )

    @property
    def name(self) -> str:
        active = self.last_used or (self._candidates[0] if self._candidates else None)
        return getattr(active.slot.provider, "name", active.slot.id) if active else ""

    @property
    def model(self) -> str:
        active = self.last_used or (self._candidates[0] if self._candidates else None)
        return active.effective_model if active else ""

    async def chat(
        self,
        *,
        messages: list[Any],
        tools: list[Any] | None = None,
        model: str | None = None,
        **kwargs: Any,
    ) -> Any:
        del model  # Each candidate in the chain owns its concrete model name.

        async def _invoke(candidate: RoutedModel) -> Any:
            call_kwargs: dict[str, Any] = {
                "messages": messages,
                "model": candidate.effective_model,
                **kwargs,
            }
            if tools is not None:
                call_kwargs["tools"] = tools
            return await candidate.slot.provider.chat(**call_kwargs)

        response, used = await self._router.run_with_failover(
            self._candidates,
            _invoke,
            task=self._task,
        )
        self.last_used = used
        return response


class ModelRouter:
    """Resolves model specs to ordered ``(ProviderSlot, model_name)`` candidates.

    A *spec* can be:

    * A concrete ``provider_id/model_name`` or bare model name — resolved
      via :pyclass:`ProviderManager`.
    * A **tag** like ``"embedding"`` or ``"cheap"`` — resolved by scanning
      model tags across all provider slots in declaration order.

    Multiple models carrying the same tag form a priority failover chain.
    Candidates that recently failed with transient/rate-limit/quota/auth/402
    errors are placed on a bounded cooldown and moved behind healthy peers
    until they recover.
    """

    def __init__(
        self,
        provider_manager: ProviderManager,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._pm = provider_manager
        self._clock = clock
        self._cooldowns: dict[tuple[str, str], float] = {}
        # Only transient failures permit an early, single foreground probe.
        self._probes: dict[tuple[str, str], float] = {}

    # ── Cooldown / health state ────────────────────────────

    def cooldown_remaining(self, provider_id: str, model: str | None = None) -> float:
        """Seconds remaining before *(provider_id, model)* leaves cooldown."""
        if not provider_id:
            return 0.0
        now = self._clock()
        provider_until = self._cooldowns.get((provider_id, "*"), 0.0)
        if provider_until <= now and (provider_id, "*") in self._cooldowns:
            self._cooldowns.pop((provider_id, "*"), None)
            provider_until = 0.0

        model_until = 0.0
        model_key = (provider_id, model or "")
        if model:
            model_until = self._cooldowns.get(model_key, 0.0)
            if model_until <= now and model_key in self._cooldowns:
                self._cooldowns.pop(model_key, None)
                self._probes.pop(model_key, None)
                model_until = 0.0

        until = max(provider_until, model_until)
        return max(0.0, until - now)

    def is_cooling_down(self, provider_id: str, model: str | None = None) -> bool:
        """Return True when *(provider_id, model)* is currently cooling down."""
        return self.cooldown_remaining(provider_id, model) > 0.0

    def cooldown_state(
        self, provider_id: str, model: str | None
    ) -> tuple[float, float]:
        """Capture the deadlines that existed when a request was admitted."""
        return (
            self._cooldowns.get((provider_id, "*"), 0.0),
            self._cooldowns.get((provider_id, model or ""), 0.0),
        )

    def record_success(
        self,
        provider_id: str,
        model: str | None = None,
        *,
        admitted: tuple[float, float] | None = None,
    ) -> None:
        """A late success must not erase a newer concurrent rate limit."""
        if not provider_id or (
            admitted is not None and admitted != self.cooldown_state(provider_id, model)
        ):
            return
        self._cooldowns.pop((provider_id, "*"), None)
        if model:
            self._cooldowns.pop((provider_id, model), None)
            self._probes.pop((provider_id, model), None)

    def record_failure(
        self,
        provider_id: str,
        model: str | None,
        exc: BaseException,
    ) -> float:
        """Record a candidate failure and apply cooldown when failover-eligible."""
        if not provider_id:
            return 0.0
        cooldown = failover_cooldown_seconds(exc)
        if cooldown <= 0.0:
            return 0.0
        now = self._clock()
        key = (
            (provider_id, "*")
            if is_provider_wide_error(exc) or not model
            else (provider_id, model)
        )
        until = now + cooldown
        existing = self._cooldowns.get(key, 0.0)
        if until > existing:
            self._cooldowns[key] = until
        if isinstance(exc, ProviderRateLimitError) or is_provider_wide_error(exc):
            # Even a shorter Retry-After must cancel an outstanding early probe.
            self._probes.pop(key, None)
        elif existing <= now and model:
            self._probes[key] = now + 5.0
        logger.debug(
            "model_router.candidate_cooldown",
            provider_id=provider_id,
            model=model or "*",
            provider_wide=key[1] == "*",
            cooldown_seconds=round(cooldown, 1),
            error_code=getattr(exc, "code", type(exc).__name__),
        )
        return cooldown

    def clear_cooldowns(self, provider_id: str = "") -> None:
        """Clear all cooldowns or those belonging to *provider_id*."""
        if not provider_id:
            self._cooldowns.clear()
            self._probes.clear()
            return
        for key in [k for k in self._cooldowns if k[0] == provider_id]:
            self._cooldowns.pop(key, None)
            self._probes.pop(key, None)

    def ready_candidates(
        self, candidates: Sequence[RoutedModel], *, foreground: bool = False
    ) -> list[RoutedModel]:
        """Admit healthy routes only. Reserve at most one early transient probe.

        Resolution can still display cooling models. Admission happens just
        before dispatch, so cached chains also observe other tasks' failures.
        A 429 or account-wide cooldown never admits an early probe.
        """
        ordered = self._order_by_health(list(candidates))
        ready = [
            route
            for route in ordered
            if not self.is_cooling_down(route.slot.id, route.effective_model)
        ]
        if ready or not foreground:
            return ready
        for route in ordered:
            key = (route.slot.id, route.effective_model)
            after = self._probes.get(key)
            if (
                after is not None
                and after <= self._clock()
                and not self.is_cooling_down(route.slot.id)
            ):
                del self._probes[key]
                return [route]
        return []

    def cooldown_error(
        self, candidates: Sequence[RoutedModel]
    ) -> ProviderRateLimitError:
        delay = min(
            (self.cooldown_remaining(c.slot.id, c.effective_model) for c in candidates),
            default=0.0,
        )
        return ProviderRateLimitError(
            "All eligible models are cooling down", retry_after_seconds=delay
        )

    # ── Public resolution API ──────────────────────────────

    def resolve(self, spec: str) -> RoutedModel | None:
        """Resolve *spec* to the best currently available ``(slot, model)`` pair.

        Resolution order: concrete provider/model → bare model name → tag
        (healthy candidates before cooling-down candidates).
        Returns ``None`` when nothing matches.
        """
        candidates = self.resolve_candidates(spec)
        return candidates[0] if candidates else None

    def resolve_candidates(self, spec: str) -> list[RoutedModel]:
        """Resolve *spec* to an ordered failover list of ``RoutedModel`` candidates."""
        spec = spec.strip()
        if not spec:
            return []

        # 1. Try as a concrete provider/model or bare model name
        resolved = self._pm.resolve_model_selection(spec)
        if resolved is not None:
            slot, model = resolved
            return [RoutedModel(slot=slot, model=model, reason="explicit")]

        # 2. Try as a tag across all slots in declaration order
        matches = self._resolve_all_by_tag(spec)
        if matches:
            return self._order_by_health(matches)

        logger.debug(
            "model_router.resolve_missed",
            spec=spec,
        )
        return []

    def resolve_for_task(
        self,
        task: str,
        *,
        explicit: str = "",
        default_spec: str = "",
        fallback: TaskFallback = "disabled",
    ) -> RoutedModel | None:
        """Resolve the highest-priority healthy model for a named task.

        Priority: *explicit* spec → task default spec → fallback policy.

        When *fallback* is ``"session"`` this method returns ``None`` so the
        caller can apply its own session-level resolution.
        """
        candidates = self.resolve_candidates_for_task(
            task,
            explicit=explicit,
            default_spec=default_spec,
            fallback=fallback,
        )
        return candidates[0] if candidates else None

    def resolve_candidates_for_task(
        self,
        task: str,
        *,
        explicit: str = "",
        default_spec: str = "",
        fallback: TaskFallback = "disabled",
    ) -> list[RoutedModel]:
        """Resolve ordered failover candidates for a named task."""
        if explicit:
            results = self.resolve_candidates(explicit)
            if results:
                first = results[0]
                logger.debug(
                    "model_router.task_resolved",
                    task=task,
                    reason="explicit_override",
                    slot=first.slot.id,
                    model=first.model,
                    candidate_count=len(results),
                )
                return results
            logger.warning(
                "model_router.explicit_missed",
                task=task,
                explicit=explicit,
            )

        if default_spec:
            matches = self.resolve_candidates(default_spec)
            if matches:
                first = matches[0]
                logger.debug(
                    "model_router.task_resolved",
                    task=task,
                    reason=f"default:{default_spec}",
                    slot=first.slot.id,
                    model=first.model,
                    candidate_count=len(matches),
                )
                return matches
            logger.warning(
                "model_router.default_spec_missed",
                task=task,
                default_spec=default_spec,
            )

        fallback_route = self._apply_fallback(task, fallback)
        return [fallback_route] if fallback_route is not None else []

    def resolve_failover_chain(
        self,
        slot: ProviderSlot,
        model: str | None = None,
        *,
        tag: str = "primary",
        require_vision: bool = False,
        prefer_healthy_first: bool = False,
    ) -> list[RoutedModel]:
        """Build a failover chain starting from an already-selected chat route.

        Only expands into *tag* peers when the selected model explicitly carries
        *tag*. An untagged default is a standalone route.
        """
        effective = model or slot.default_model
        primary = RoutedModel(slot=slot, model=effective, reason="primary_route")
        if tag not in slot.tags_by_model.get(effective, []):
            return [primary]

        chain: list[RoutedModel] = [primary]
        seen: set[tuple[str, str]] = {(slot.id, effective)}
        for candidate in self._resolve_all_by_tag(tag):
            key = (candidate.slot.id, candidate.effective_model)
            if key in seen:
                continue
            if (
                require_vision
                and not candidate.slot.resolve_capabilities(
                    candidate.effective_model
                ).image_input
            ):
                continue
            seen.add(key)
            chain.append(candidate)

        if prefer_healthy_first:
            return self._order_by_health(chain)
        # Keep the caller's chosen model first, but rank failover backups by health.
        return [chain[0], *self._order_by_health(chain[1:])]

    def failover_provider(
        self,
        candidates: Sequence[RoutedModel],
        *,
        task: str = "",
    ) -> FailoverChatProvider:
        """Wrap *candidates* in a provider-compatible proxy with failover."""
        return FailoverChatProvider(self, candidates, task=task)

    async def run_with_failover(
        self,
        candidates: Sequence[RoutedModel],
        call_fn: Callable[[RoutedModel], Awaitable[_T]],
        *,
        task: str = "",
    ) -> tuple[_T, RoutedModel]:
        """Execute *call_fn* across *candidates* until one succeeds.

        Failover-eligible errors record cooldown on the failed candidate and
        immediately try the next candidate in order. Non-eligible errors
        (e.g. content-policy rejection or HTTP 400) propagate immediately.
        """
        if not candidates:
            raise RuntimeError(
                f"No routed model candidates available for task '{task or 'default'}'"
            )

        ordered = self.ready_candidates(candidates)
        if not ordered:
            raise self.cooldown_error(candidates)
        last_exc: Exception | None = None
        skipped_providers: set[str] = set()
        for idx, candidate in enumerate(ordered):
            effective = candidate.effective_model
            if candidate.slot.id in skipped_providers or (
                idx and self.is_cooling_down(candidate.slot.id, effective)
            ):
                continue
            admitted = self.cooldown_state(candidate.slot.id, effective)
            try:
                result = await call_fn(candidate)
            except Exception as exc:
                if not is_failover_eligible_error(exc):
                    raise
                cooldown = self.record_failure(candidate.slot.id, effective, exc)
                if is_provider_wide_error(exc):
                    skipped_providers.add(candidate.slot.id)
                last_exc = exc
                nxt = next(
                    (
                        item
                        for item in ordered[idx + 1 :]
                        if item.slot.id not in skipped_providers
                    ),
                    None,
                )
                if nxt is not None:
                    logger.warning(
                        "model_router.failover",
                        task=task,
                        from_provider=candidate.slot.id,
                        from_model=effective,
                        to_provider=nxt.slot.id,
                        to_model=nxt.effective_model,
                        error_code=getattr(exc, "code", type(exc).__name__),
                        cooldown_seconds=round(cooldown, 1),
                    )
                    continue
                raise
            else:
                self.record_success(candidate.slot.id, effective, admitted=admitted)
                return result, candidate

        assert last_exc is not None
        raise last_exc

    # ── Internals ──────────────────────────────────────────

    def _resolve_all_by_tag(self, tag: str) -> list[RoutedModel]:
        """Find all models matching *tag* across all provider slots in order.

        In a legacy configuration with no primary tags, keep the manager's
        default usable as a single route. Never enlist unrelated providers.
        """
        matches = [
            RoutedModel(slot=slot, model=name, reason=f"tag:{tag}")
            for slot in self._pm.slots
            for name, tags in slot.tags_by_model.items()
            if tag in tags
        ]
        if matches or tag != "primary":
            return matches
        default = self._pm.default
        if (
            default
            and default.default_model
            and default.default_model not in default.tags_by_model
        ):
            matches.append(RoutedModel(default, default.default_model, "tag:primary"))
        return matches

    def _order_by_health(self, candidates: list[RoutedModel]) -> list[RoutedModel]:
        """Deduplicate and place healthy candidates ahead of cooling ones."""
        unique: list[RoutedModel] = []
        seen: set[tuple[str, str]] = set()
        for candidate in candidates:
            key = (candidate.slot.id, candidate.effective_model)
            if key not in seen:
                seen.add(key)
                unique.append(candidate)

        healthy: list[RoutedModel] = []
        cooling: list[tuple[float, int, RoutedModel]] = []
        for idx, candidate in enumerate(unique):
            rem = self.cooldown_remaining(candidate.slot.id, candidate.effective_model)
            if rem > 0.0:
                cooling.append((rem, idx, candidate))
            else:
                healthy.append(candidate)

        cooling.sort(key=lambda item: (item[0], item[1]))
        return healthy + [item[2] for item in cooling]

    def _apply_fallback(self, task: str, fallback: TaskFallback) -> RoutedModel | None:
        """Apply the fallback policy for a task."""
        if fallback == "default":
            slot = self._pm.default
            if slot is not None:
                logger.debug(
                    "model_router.task_fallback",
                    task=task,
                    fallback="default",
                    slot=slot.id,
                )
                return RoutedModel(slot=slot, model=None, reason="fallback:default")
            return None

        if fallback in ("session", "none", "disabled"):
            logger.debug(
                "model_router.task_fallback",
                task=task,
                fallback=fallback,
            )
            return None
        return None


def resolve_spec_candidates(router: Any, spec: str) -> list[Any]:
    """Resolve *spec* to failover candidates, compatible with minimal test doubles."""
    if router is None:
        return []
    if isinstance(router, ModelRouter):
        return router.resolve_candidates(spec)
    single = router.resolve(spec)
    return [single] if single is not None else []


def resolve_task_candidates(
    router: Any,
    task: str,
    *,
    explicit: str = "",
    default_spec: str = "",
    fallback: TaskFallback = "disabled",
) -> list[Any]:
    """Resolve task failover candidates, compatible with minimal test doubles."""
    if router is None:
        return []
    if isinstance(router, ModelRouter):
        return router.resolve_candidates_for_task(
            task,
            explicit=explicit,
            default_spec=default_spec,
            fallback=fallback,
        )
    single = router.resolve_for_task(
        task,
        explicit=explicit,
        default_spec=default_spec,
        fallback=fallback,
    )
    return [single] if single is not None else []


async def run_routed_chat(
    router: Any,
    candidates: Sequence[Any],
    call_fn: Callable[[Any], Awaitable[_T]],
    *,
    task: str = "",
) -> tuple[_T, Any]:
    """Run *call_fn* with router failover when supported, else call candidate 0."""
    if isinstance(router, ModelRouter):
        return await router.run_with_failover(candidates, call_fn, task=task)
    first = candidates[0]
    return await call_fn(first), first
