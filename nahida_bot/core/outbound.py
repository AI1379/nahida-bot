"""Shared channel delivery acknowledgements and message lifecycle events."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from collections.abc import Iterator
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import structlog

from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.channel_registry import ChannelRegistry
from nahida_bot.core.context import current_session
from nahida_bot.core.events import MessagePayload, MessageSending, MessageSent
from nahida_bot.core.performance.events import timed
from nahida_bot.core.task_runtime.effects import Effect, digest, fresh_operation
from nahida_bot.core.task_runtime.permits import Boundary
from nahida_bot.core.task_runtime.dispatch import dispatch_guarded, Admission
from nahida_bot_sdk.messaging import (
    ChatContext,
    InboundMessage,
    OutboundMessage,
    SenderContext,
)

if TYPE_CHECKING:
    from nahida_bot.core.events import EventBus

logger = structlog.get_logger(__name__)


class DeliveryError(RuntimeError):
    """The channel was unavailable or did not acknowledge delivery."""


class ChannelAccessDenied(DeliveryError):
    """A channel explicitly excludes this chat from service."""

    def __init__(self, address: ChatAddress) -> None:
        self.address = address
        super().__init__(f"Chat {address.chat_key!r} is not allowed by channel policy")


def check_channel_access(registry: Any, address: ChatAddress) -> None:
    """Consult an optional typed-chat policy before background work."""
    service = registry.get(address.channel) if registry is not None else None
    check = getattr(service, "check_chat_access", None)
    if callable(check):
        check(address)


def outbound_payload(
    target: str, channel: str, message: OutboundMessage, *, notification: bool = False
) -> MessagePayload:
    """Correlate tool replies with their real inbound turn; isolate notifications."""
    context = current_session.get()
    raw_address = message.extra.get("chat_address")
    if isinstance(raw_address, str) and raw_address:
        address = ChatAddress.parse(raw_address)
    elif (
        context is not None
        and context.platform == channel
        and context.chat_id == target
    ):
        address = context.chat_address or ChatAddress.from_inbound(channel, target)
    else:
        address = ChatAddress.from_inbound(channel, target)

    same_chat = bool(
        context is not None
        and context.platform == address.channel
        and context.chat_id == address.target_id
        and (context.chat_address is None or context.chat_address == address)
    )
    if (
        same_chat
        and context is not None
        and context.inbound_message is not None
        and not notification
        and context.origin != "cron_trigger"
    ):
        return MessagePayload(
            message=context.inbound_message,
            session_id=context.session_id,
            outbound=message,
            conversation_id=context.effective_conversation_id,
            transport_address=context.transport_address,
            reply_route=context.reply_route,
            credential_id=context.credential_id,
            actor_account_key=context.actor_account_key,
        )

    # No originating user message: this is a notification, not another user's turn.
    return MessagePayload(
        message=InboundMessage(
            message_id="",
            platform=address.channel,
            chat_id=address.target_id,
            user_id="",
            text="",
            raw_event={},
            is_group=address.target_type == "group",
            chat_context=ChatContext(
                platform=address.channel, chat_type=address.target_type
            ),
            sender_context=SenderContext(display_name="bot", is_self=True, is_bot=True),
        ),
        session_id=(
            context.session_id
            if same_chat and context is not None
            else address.chat_key
        ),
        outbound=message,
        delivery_kind="notification",
    )


async def send_channel_message(
    registry: Any,
    channel: str,
    target: str,
    message: OutboundMessage,
    *,
    event_bus: EventBus | None = None,
    payload: MessagePayload | None = None,
    source: str = "channel_delivery",
    cleanup: Callable[[OutboundMessage], Awaitable[None]] | None = None,
    operation: Effect | None = None,
    admission_check: Callable[[], None] | None = None,
) -> str:
    """Send once; only an acknowledged send emits MessageSent or consumes files.

    Missing routes, exceptions and empty acknowledgements never report success.
    Failures in post-send observers/cleanup cannot turn an accepted send into a
    retryable failure and duplicate its external side effect.
    """
    service = registry.get(channel) if registry is not None and channel else None
    if service is None:
        raise DeliveryError(f"Channel {channel!r} is unavailable; message was not sent")
    # Let the channel resolve its own routing hints; lifecycle payloads can
    # describe the originating chat rather than the actual destination.
    check = getattr(service, "check_outbound_access", None)
    if callable(check):
        check(target, message)
    payload = (
        replace(payload, outbound=message)
        if payload is not None
        else outbound_payload(target, channel, message)
    )

    async def dispatch(admit: Admission) -> str:
        with timed("delivery_ms"):
            ack = await dispatch_guarded(service.send_message, admit, target, message)
            if not isinstance(ack, str) or not ack.strip():
                raise DeliveryError(
                    "Channel did not acknowledge delivery; do not blindly retry"
                )
            return ack

    store = (
        registry.coordination_store if isinstance(registry, ChannelRegistry) else None
    )
    if store is None:
        if event_bus is not None:
            await event_bus.publish(MessageSending(payload=payload, source=source))

        @contextmanager
        def untracked() -> Iterator[None]:
            if admission_check is not None:
                admission_check()
            yield

        message_id = await dispatch(untracked)
    else:
        if admission_check:
            admission_check()
        generation = registry.generation(channel)
        bound = digest(channel, target, asdict(message))

        def binding() -> Boundary:
            ctx = current_session.get()
            return Boundary(
                "channel_send",
                ctx.actor_account_key if ctx else "",
                digest(channel, target),
                digest(channel, target, asdict(message)),
                source,
                registry.generation(channel),
            )

        pool = registry.delivery_permits
        approved = binding() if pool else None
        operation = operation or Effect(
            digest("outbound", source), fresh_operation(), bound
        )
        async with operation.issue(store, "channel_send") as attempt:
            if attempt.receipt:
                return attempt.receipt
            if event_bus is not None:
                await event_bus.publish(MessageSending(payload=payload, source=source))

            @contextmanager
            def admit() -> Iterator[None]:
                if (
                    registry.get(channel) is not service
                    or registry.generation(channel) != generation
                ):
                    raise DeliveryError("Channel changed before dispatch")
                if digest(channel, target, asdict(message)) != bound:
                    raise DeliveryError("Message changed before dispatch")
                if admission_check:
                    admission_check()
                if callable(check):
                    check(target, message)
                with (
                    approved.consume(pool, binding())
                    if approved and pool
                    else nullcontext()
                ):
                    attempt.started = True
                    yield

            attempt.receipt = message_id = await dispatch(admit)
    if event_bus is not None:
        try:
            address = _delivered_address(channel, target, message, payload)
            await event_bus.publish(
                MessageSent(
                    payload=replace(
                        payload,
                        delivered_message_id=message_id,
                        delivered_address=address,
                    ),
                    source=source,
                )
            )
        except Exception:
            logger.exception(
                "outbound.sent_observer_failed", channel=channel, message_id=message_id
            )
    if cleanup is not None:
        try:
            await cleanup(message)
        except Exception:
            logger.exception(
                "outbound.cleanup_failed", channel=channel, message_id=message_id
            )
    return message_id


def _delivered_address(
    channel: str, target: str, outbound: OutboundMessage, payload: MessagePayload
) -> ChatAddress | None:
    address_hint = outbound.extra.get("chat_address")
    if isinstance(address_hint, str) and address_hint:
        try:
            address = ChatAddress.parse(address_hint)
        except ValueError:
            return None
    else:
        inbound = payload.message
        if not isinstance(inbound, InboundMessage):
            return None
        address = ChatAddress.from_inbound(
            inbound.platform,
            inbound.chat_id,
            is_group=inbound.is_group,
            chat_type=inbound.chat_context.chat_type if inbound.chat_context else "",
        )
    if address.channel == channel and address.target_id == target:
        return address
    return None
