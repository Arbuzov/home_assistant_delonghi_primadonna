"""Config flow for the Delonghi Primadonna integration."""

from __future__ import annotations

import logging
from binascii import hexlify
from collections import Counter
from typing import Any

import voluptuous
from homeassistant import config_entries
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.const import CONF_MAC, CONF_MODEL, CONF_NAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.selector import (NumberSelector,
                                            NumberSelectorConfig,
                                            NumberSelectorMode,
                                            SelectOptionDict, SelectSelector,
                                            SelectSelectorConfig,
                                            SelectSelectorMode)

from .const import CONF_STATISTICS_INTERVAL, DOMAIN
from .device import (DEFAULT_STATISTICS_INTERVAL, MAX_STATISTICS_INTERVAL,
                     MIN_STATISTICS_INTERVAL)
from .model import get_machine_models_by_connection, guess_machine_model

_LOGGER = logging.getLogger(__name__)


_SELECTABLE_MODELS = [
    model
    for model in get_machine_models_by_connection()
    if model.product_code and model.name
]

# The 87 Bluetooth models share only 46 distinct names, so 16 names are
# ambiguous and 57 entries sit behind a shared label - the exact label
# "Maestosa" is offered seven times, leaving the user picking blind
# between identical entries (#223). ("MAESTOSA CN" is a separate label
# and not part of that ambiguity, which is why eight entries carry a
# Maestosa-ish name but only seven collide.) Qualify only the ambiguous
# names; unique names stay clean. The product code alone does not tell
# the user which entry is theirs, so the catalog `type` - the reference
# printed on the machine, e.g. ECAM516.45.MB - comes first.
_NAME_COUNTS = Counter(model.name for model in _SELECTABLE_MODELS)


def _model_label(model) -> str:
    """Return the dropdown label for a model."""
    if _NAME_COUNTS[model.name] == 1:
        return model.name
    if model.type:
        return f'{model.name} - {model.type} ({model.product_code})'
    return f'{model.name} ({model.product_code})'


MODEL_OPTIONS = [
    SelectOptionDict(value=model.product_code, label=_model_label(model))
    for model in _SELECTABLE_MODELS
]

STEP_USER_DATA_SCHEMA = voluptuous.Schema(
    {
        voluptuous.Required(
            CONF_NAME, description={"suggested_value": "My Precious"}
        ): str,
        voluptuous.Required(CONF_MAC): str,
        voluptuous.Required(CONF_MODEL): SelectSelector(
            SelectSelectorConfig(
                options=MODEL_OPTIONS,
                mode=SelectSelectorMode.DROPDOWN,
                sort=True,
            )
        ),
    }
)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for delonghi."""

    VERSION = 1

    def __init__(self):
        self._schema = STEP_USER_DATA_SCHEMA

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> OptionsFlowHandler:
        """Return the options flow handler."""
        return OptionsFlowHandler()

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Handle the bluetooth discovery step."""
        raw_data = discovery_info.raw
        if raw_data is None:
            try:
                from bluetooth_data_tools.utils import newest_manufacturer_data

                raw_data = newest_manufacturer_data(
                    discovery_info.manufacturer_data or {}
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Failed to get raw manufacturer data: %s", err)

        raw_hex = hexlify(bytearray(raw_data), " ") if raw_data else "none"

        _LOGGER.info(
            "Discovered Delonghi device: %s %s %s",
            discovery_info.address,
            discovery_info.name,
            raw_hex,
        )
        _LOGGER.debug("Dump all discovery info: %s", discovery_info)

        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        default_machine = guess_machine_model(discovery_info.name)
        model_schema = voluptuous.Required(CONF_MODEL)
        suggested_name = discovery_info.name
        if default_machine:
            model_schema = voluptuous.Required(
                CONF_MODEL, default=default_machine.product_code
            )
            suggested_name = default_machine.name or suggested_name

        self._schema = voluptuous.Schema(
            {
                voluptuous.Required(
                    CONF_NAME,
                    description={"suggested_value": suggested_name},
                ): str,
                voluptuous.Required(
                    CONF_MAC,
                    description={"suggested_value": discovery_info.address},
                ): str,
                model_schema: SelectSelector(
                    SelectSelectorConfig(
                        options=MODEL_OPTIONS,
                        mode=SelectSelectorMode.DROPDOWN,
                        sort=True,
                    )
                ),
            }
        )

        return await self.async_step_user()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""

        if user_input is None:
            return self.async_show_form(
                step_id="user",
                data_schema=self._schema,
            )
        else:
            await self.async_set_unique_id(user_input[CONF_MAC])
            self._abort_if_unique_id_configured()

            return self.async_create_entry(
                title=user_input[CONF_NAME],
                data=user_input,
            )


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options for an existing entry.

    The upstream version never reached Home Assistant: it was a module
    function instead of ``ConfigFlow.async_get_options_flow``, assigned
    ``self.config_entry`` (a read-only property in current Home Assistant)
    and awaited ``async_update_entry``, which is not a coroutine. It now
    offers the statistics interval only; name, MAC and model stay as set
    up, as changing them needs the entry to be added again anyway.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the Delonghi options."""

        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = self.config_entry.options.get(
            CONF_STATISTICS_INTERVAL, DEFAULT_STATISTICS_INTERVAL
        )
        return self.async_show_form(
            step_id="init",
            data_schema=voluptuous.Schema(
                {
                    voluptuous.Required(
                        CONF_STATISTICS_INTERVAL, default=current
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_STATISTICS_INTERVAL,
                            max=MAX_STATISTICS_INTERVAL,
                            step=60,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
        )
