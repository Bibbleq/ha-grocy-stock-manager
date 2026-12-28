"""Image platform for Grocy Stock Manager."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.image import ImageEntity
from homeassistant.core import callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .sensor import _device_info

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import GrocyStockManagerConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GrocyStockManagerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the on-screen code image."""
    async_add_entities([GrocyCodeImage(hass, entry)])


class GrocyCodeImage(ImageEntity):
    """Show one scannable code chosen by the show_code or new_house_code action."""

    _attr_has_entity_name = True
    _attr_translation_key = "code"
    _attr_content_type = "image/svg+xml"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: GrocyStockManagerConfigEntry,
    ) -> None:
        """Initialise the code image."""
        super().__init__(hass)
        self._display = entry.runtime_data.code_display
        self._attr_unique_id = f"{entry.entry_id}_code"
        self._attr_device_info = _device_info(entry)
        self._sync()

    def _sync(self) -> None:
        current = self._display.current
        self._attr_image_last_updated = (
            current.shown_at if current is not None else None
        )

    async def async_added_to_hass(self) -> None:
        """Follow the shown code for as long as the entity exists."""
        await super().async_added_to_hass()
        self.async_on_remove(self._display.add_listener(self._handle_change))

    @callback
    def _handle_change(self) -> None:
        self._sync()
        self.async_write_ha_state()

    async def async_image(self) -> bytes | None:
        """Return the current code as an SVG image."""
        current = self._display.current
        return current.svg if current is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the text behind the image so a dashboard can caption it."""
        current = self._display.current
        return {
            "code": current.code if current is not None else None,
            "label": current.label if current is not None else None,
        }
