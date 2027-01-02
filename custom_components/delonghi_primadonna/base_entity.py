from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN
from .device import DelongiPrimadonna


class DelonghiDeviceEntity:
    """Entity class for the Delonghi devices"""

    _attr_has_entity_name = True

    def __init__(self, delongh_device, hass: HomeAssistant):
        """Init entity with the device"""
        self._attr_unique_id = (
            f'{delongh_device.mac}_'
            f'{self.__class__.__name__}'
        )
        self.device: DelongiPrimadonna = delongh_device
        self.hass = hass

    async def async_added_to_hass(self) -> None:
        """Write the state as soon as the machine sends new data.

        The entities are still polled, since the polls are what ask the
        machine for its status, but the reply no longer waits for the
        entity's next poll to show up.
        """
        await super().async_added_to_hass()
        self.async_on_remove(
            self.device.add_listener(self._handle_device_update)
        )

    @callback
    def _handle_device_update(self) -> None:
        """Write the current state after the device got new data."""
        self.async_write_ha_state()

    @property
    def device_info(self):
        """Shared device info information"""
        return {
            'identifiers': {(DOMAIN, self.device.mac)},
            'connections': {(dr.CONNECTION_NETWORK_MAC, self.device.mac)},
            'name': self.device.name,
            'manufacturer': 'Delonghi',
            'model': self.device.model,
        }
