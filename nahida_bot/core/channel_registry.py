"""Channel registry — maps platform names to active channel services."""

from __future__ import annotations

from typing import TYPE_CHECKING
from collections.abc import MutableMapping
import structlog

if TYPE_CHECKING:
    from nahida_bot.plugins.catalog import NativeCatalog
    from nahida_bot.core.task_runtime.permits import PermitPool
    from nahida_bot.db.repositories.coordination import CoordinationStore
    from nahida_bot.plugins.base import ChannelService

logger = structlog.get_logger(__name__)


class ChannelRegistry:
    """Maps platform names (e.g. ``"telegram"``) to active channel services.

    The MessageRouter uses this to route outbound responses back to the
    originating channel. Services are registered explicitly by plugins through
    ``BotAPI.register_channel()``.
    """

    def __init__(self) -> None:
        self._channels: MutableMapping[str, ChannelService] = {}
        self.coordination_store: CoordinationStore | None = None
        self.delivery_permits: PermitPool | None = None
        self._generations: dict[str, int] = {}
        self._catalog: NativeCatalog | None = None

    def bind_catalog(self, catalog: NativeCatalog) -> None:
        if self._channels or self._catalog is not None:
            raise RuntimeError("Channel directory already in use")
        self._catalog = catalog
        self._channels = catalog.view("channel")

    def generation(self, platform: str) -> int:
        if self._catalog is not None:
            return self._catalog.reference("channel", platform)
        return self._generations.get(platform, 0)

    def register(self, channel: ChannelService) -> None:
        """Register an active channel service."""
        platform = channel.channel_id
        self._generations[platform] = self.generation(platform) + 1
        self._channels[platform] = channel
        logger.debug("channel_registry.registered", platform=platform)

    def unregister(self, platform: str) -> None:
        """Remove a channel by platform name."""
        popped = self._channels.pop(platform, None)
        if popped is not None:
            logger.debug("channel_registry.unregistered", platform=platform)

    def get(self, platform: str) -> ChannelService | None:
        """Look up a channel by platform name."""
        return self._channels.get(platform)
