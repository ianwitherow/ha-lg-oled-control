"""Select entities for LG OLED Control integration."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import LGTVCoordinator
from .entity import LGTVEntity

# Option (translation key) -> TV value of soundOutputDigital
DIGITAL_SOUND_OUTPUTS = {
    "auto": "auto",
    "pcm": "pcm",
    "pass_through": "passThrough",
}
_TV_TO_OPTION = {tv: option for option, tv in DIGITAL_SOUND_OUTPUTS.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up select entities from a config entry."""
    coordinator: LGTVCoordinator = hass.data[DOMAIN][entry.entry_id]

    async_add_entities([LGTVDigitalSoundOutputSelect(coordinator, entry)])


class LGTVDigitalSoundOutputSelect(LGTVEntity, SelectEntity):
    """Sound > Advanced > Digital Sound Output (Auto / PCM / Pass Through)."""

    _attr_translation_key = "digital_sound_output"
    _attr_icon = "mdi:surround-sound"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(DIGITAL_SOUND_OUTPUTS)

    def __init__(
        self,
        coordinator: LGTVCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator, entry, "digital_sound_output")

    @property
    def current_option(self) -> str | None:
        """Return the current option, or None if the TV hasn't reported one."""
        data = self.coordinator.data or {}
        return _TV_TO_OPTION.get(data.get("digital_sound_output"))

    async def async_select_option(self, option: str) -> None:
        """Set Digital Sound Output on the TV."""
        await self.coordinator.async_set_digital_sound_output(
            DIGITAL_SOUND_OUTPUTS[option]
        )
