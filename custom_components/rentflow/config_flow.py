"""Config flow and options flow for the RentFlow connector."""

from __future__ import annotations

import logging
import secrets
import uuid
from copy import deepcopy
from functools import partial
from typing import Any, Dict, List, Optional, Tuple

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)

from .client import probe_connection
from .const import (
    CONF_CLIENT_ID,
    CONF_HOST,
    CONF_INCLUDE_TIMESTAMP,
    CONF_INTERVAL,
    CONF_NIGHT_END,
    CONF_NIGHT_START,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_TOPIC_PREFIX,
    CONF_USE_TLS,
    CONF_USERNAME,
    CONF_ZONES,
    DEFAULT_INCLUDE_TIMESTAMP,
    DEFAULT_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_USE_TLS,
    DOMAIN,
    FIELD_BATTERY_STATES,
    FIELD_GENERATOR_STATES,
    FIELD_GRID_STATES,
    FIELD_ZONE,
    MAX_INTERVAL,
    MIN_INTERVAL,
    ZONE_ID,
    ZONE_METER_TYPES,
    ZONE_METERS,
    ZONE_NAME,
    ZONE_SOURCE_ENTITY,
    ZONE_STATES,
)
from .core import (
    DEFAULT_NIGHT_END,
    DEFAULT_NIGHT_START,
    METER_TYPES,
    SOURCE_BATTERY,
    SOURCE_GENERATOR,
    SOURCE_GRID,
    UNMATCHABLE_STATES,
    find_overlaps,
    normalize_state,
    parse_time_of_day,
)

_LOGGER = logging.getLogger(__name__)

_STATE_FIELDS = (
    (FIELD_GRID_STATES, SOURCE_GRID),
    (FIELD_GENERATOR_STATES, SOURCE_GENERATOR),
    (FIELD_BATTERY_STATES, SOURCE_BATTERY),
)
_FORBIDDEN_TOPIC_CHARS = ("+", "#", "\x00")
_NO_VALUE = "—"
FIELD_ALL_METERS = "all_meters"


# ---------------------------------------------------------------------------
# Connection (config entry data)
# ---------------------------------------------------------------------------


def _connection_schema(password_required: bool) -> vol.Schema:
    password_key = vol.Required if password_required else vol.Optional
    return vol.Schema(
        {
            vol.Required(CONF_HOST): TextSelector(),
            vol.Required(CONF_PORT, default=DEFAULT_PORT): NumberSelector(
                NumberSelectorConfig(
                    min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Required(CONF_USE_TLS, default=DEFAULT_USE_TLS): BooleanSelector(),
            vol.Required(CONF_USERNAME): TextSelector(),
            password_key(CONF_PASSWORD): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            vol.Optional(CONF_CLIENT_ID): TextSelector(),
            vol.Optional(CONF_TOPIC_PREFIX): TextSelector(),
        }
    )


def _clean_connection(
    user_input: Dict[str, Any], previous: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Normalise the connection form; fill in derived defaults."""
    username = str(user_input.get(CONF_USERNAME, "")).strip()
    password = user_input.get(CONF_PASSWORD) or (previous or {}).get(CONF_PASSWORD, "")
    client_id = str(user_input.get(CONF_CLIENT_ID) or "").strip()
    if not client_id:
        client_id = f"{username}-ha-{secrets.token_hex(3)}"
    topic_prefix = str(user_input.get(CONF_TOPIC_PREFIX) or "").strip().strip("/")
    if not topic_prefix:
        topic_prefix = f"{username}/rentflow"
    return {
        CONF_HOST: str(user_input.get(CONF_HOST, "")).strip(),
        CONF_PORT: int(user_input.get(CONF_PORT, DEFAULT_PORT)),
        CONF_USE_TLS: bool(user_input.get(CONF_USE_TLS, DEFAULT_USE_TLS)),
        CONF_USERNAME: username,
        CONF_PASSWORD: password,
        CONF_CLIENT_ID: client_id,
        CONF_TOPIC_PREFIX: topic_prefix,
    }


def _unique_id(data: Dict[str, Any]) -> str:
    return f"{data[CONF_HOST]}:{data[CONF_PORT]}:{data[CONF_USERNAME]}"


def _title(data: Dict[str, Any]) -> str:
    return f"RentFlow {data[CONF_USERNAME]}@{data[CONF_HOST]}"


class RentFlowConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the connection to the RentFlow MQTT broker."""

    VERSION = 1
    MINOR_VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return RentFlowOptionsFlow()

    async def _async_validate(self, data: Dict[str, Any]) -> Dict[str, str]:
        """Check the form and try a real connection (in the executor)."""
        if not data[CONF_HOST]:
            return {CONF_HOST: "cannot_connect"}
        if any(char in data[CONF_TOPIC_PREFIX] for char in _FORBIDDEN_TOPIC_CHARS):
            return {CONF_TOPIC_PREFIX: "invalid_topic_prefix"}
        try:
            error = await self.hass.async_add_executor_job(
                partial(
                    probe_connection,
                    host=data[CONF_HOST],
                    port=data[CONF_PORT],
                    use_tls=data[CONF_USE_TLS],
                    username=data[CONF_USERNAME],
                    password=data[CONF_PASSWORD],
                    client_id=f"{data[CONF_CLIENT_ID]}-probe",
                )
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Unexpected error while connecting to %s:%s",
                data[CONF_HOST],
                data[CONF_PORT],
            )
            return {"base": "unknown"}
        return {"base": error} if error else {}

    async def async_step_user(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        errors: Dict[str, str] = {}
        if user_input is not None:
            data = _clean_connection(user_input)
            await self.async_set_unique_id(_unique_id(data))
            self._abort_if_unique_id_configured()
            errors = await self._async_validate(data)
            if not errors:
                return self.async_create_entry(
                    title=_title(data),
                    data=data,
                    options={
                        CONF_INTERVAL: DEFAULT_INTERVAL,
                        CONF_INCLUDE_TIMESTAMP: DEFAULT_INCLUDE_TIMESTAMP,
                        CONF_ZONES: [],
                    },
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                _connection_schema(password_required=True), user_input or {}
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: Dict[str, str] = {}
        if user_input is not None:
            data = _clean_connection(user_input, previous=dict(entry.data))
            unique_id = _unique_id(data)
            for other in self._async_current_entries(include_ignore=False):
                if other.entry_id != entry.entry_id and other.unique_id == unique_id:
                    return self.async_abort(reason="already_configured")
            errors = await self._async_validate(data)
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, unique_id=unique_id, title=_title(data), data=data
                )
        # Never send the stored password back to the browser.
        suggested = {
            key: value
            for key, value in (user_input or dict(entry.data)).items()
            if key != CONF_PASSWORD
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _connection_schema(password_required=False), suggested
            ),
            errors=errors,
            description_placeholders={"host": entry.data.get(CONF_HOST, "")},
        )


# ---------------------------------------------------------------------------
# Options: settings and zones
# ---------------------------------------------------------------------------


def _clean_states(values: Any) -> List[str]:
    """Strip, drop empty and case-insensitive duplicates (keep first spelling)."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    cleaned: List[str] = []
    seen = set()
    for value in values:
        text = str(value).strip()
        key = normalize_state(text)
        if not text or key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
    return cleaned


def _zone_schema() -> vol.Schema:
    states_selector = TextSelector(TextSelectorConfig(multiple=True))
    return vol.Schema(
        {
            vol.Required(ZONE_NAME): TextSelector(),
            vol.Required(ZONE_SOURCE_ENTITY): EntitySelector(EntitySelectorConfig()),
            vol.Optional(FIELD_GRID_STATES): states_selector,
            vol.Optional(FIELD_GENERATOR_STATES): states_selector,
            vol.Optional(FIELD_BATTERY_STATES): states_selector,
            vol.Required(ZONE_METERS): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="energy", multiple=True)
            ),
        }
    )


def _zone_form_values(zone: Dict[str, Any]) -> Dict[str, Any]:
    states = zone.get(ZONE_STATES, {})
    values: Dict[str, Any] = {
        ZONE_NAME: zone.get(ZONE_NAME, ""),
        ZONE_SOURCE_ENTITY: zone.get(ZONE_SOURCE_ENTITY, ""),
        ZONE_METERS: list(zone.get(ZONE_METERS, [])),
    }
    for field, source in _STATE_FIELDS:
        values[field] = list(states.get(source, []))
    return values


def _meter_type_selector() -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=list(METER_TYPES),
            translation_key="meter_type",
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


class RentFlowOptionsFlow(OptionsFlow):
    """Edit interval/timestamp settings and the zones."""

    def __init__(self) -> None:
        self._zones: Optional[List[Dict[str, Any]]] = None
        self._edit_zone_id: Optional[str] = None
        # Zone validated in the zone form, waiting for the meter types step.
        self._pending_zone: Optional[Dict[str, Any]] = None
        # Field label in the meter types form -> meter entity_id.
        self._meter_fields: Dict[str, str] = {}

    @property
    def _zone_list(self) -> List[Dict[str, Any]]:
        if self._zones is None:
            self._zones = deepcopy(list(self.config_entry.options.get(CONF_ZONES, [])))
        return self._zones

    def _find_zone(self, zone_id: Optional[str]) -> Optional[Dict[str, Any]]:
        for zone in self._zone_list:
            if zone[ZONE_ID] == zone_id:
                return zone
        return None

    def _save(self, changes: Optional[Dict[str, Any]] = None) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        options.setdefault(CONF_INTERVAL, DEFAULT_INTERVAL)
        options.setdefault(CONF_INCLUDE_TIMESTAMP, DEFAULT_INCLUDE_TIMESTAMP)
        options[CONF_ZONES] = self._zone_list
        if changes:
            options.update(changes)
        return self.async_create_entry(data=options)

    def _current_state_text(self, entity_id: Optional[str]) -> str:
        if not entity_id:
            return _NO_VALUE
        state = self.hass.states.get(entity_id)
        return state.state if state is not None else _NO_VALUE

    def _zone_options(self) -> List[SelectOptionDict]:
        return [
            SelectOptionDict(value=zone[ZONE_ID], label=zone[ZONE_NAME])
            for zone in self._zone_list
        ]

    def _validate_zone(
        self, user_input: Dict[str, Any], zone_id: Optional[str]
    ) -> Tuple[Dict[str, Any], Dict[str, str]]:
        errors: Dict[str, str] = {}

        name = str(user_input.get(ZONE_NAME, "")).strip()
        if not name:
            errors[ZONE_NAME] = "name_required"
        elif any(
            zone[ZONE_ID] != zone_id
            and normalize_state(zone[ZONE_NAME]) == normalize_state(name)
            for zone in self._zone_list
        ):
            errors[ZONE_NAME] = "name_exists"

        states = {source: _clean_states(user_input.get(field)) for field, source in _STATE_FIELDS}
        all_states = [state for values in states.values() for state in values]
        if not all_states:
            errors["base"] = "no_states"
        elif any(normalize_state(state) in UNMATCHABLE_STATES for state in all_states):
            errors["base"] = "reserved_state"
        elif find_overlaps(states):
            errors["base"] = "state_overlap"

        meters = list(dict.fromkeys(user_input.get(ZONE_METERS) or []))
        if not meters:
            errors[ZONE_METERS] = "no_meters"

        previous = self._find_zone(zone_id) if zone_id else None
        old_types = (previous or {}).get(ZONE_METER_TYPES) or {}
        zone = {
            ZONE_ID: zone_id or uuid.uuid4().hex,
            ZONE_NAME: name,
            ZONE_SOURCE_ENTITY: str(user_input.get(ZONE_SOURCE_ENTITY, "")),
            ZONE_STATES: states,
            ZONE_METERS: meters,
            ZONE_METER_TYPES: {
                meter: old_types[meter] for meter in meters if meter in old_types
            },
        }
        return zone, errors

    def _meter_label(self, entity_id: str) -> str:
        """Field label for one meter: its friendly name and entity id."""
        state = self.hass.states.get(entity_id)
        name = state.attributes.get("friendly_name") if state is not None else None
        if not name or name == entity_id:
            return entity_id
        return f"{name} · {entity_id}"

    async def async_step_init(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        menu = ["settings", "add_zone"]
        if self._zone_list:
            menu += ["edit_zone", "remove_zone"]
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_settings(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        errors: Dict[str, str] = {}
        if user_input is not None:
            night_start = user_input.get(CONF_NIGHT_START) or DEFAULT_NIGHT_START
            night_end = user_input.get(CONF_NIGHT_END) or DEFAULT_NIGHT_END
            if parse_time_of_day(night_start) is None:
                errors[CONF_NIGHT_START] = "invalid_time"
            elif parse_time_of_day(night_end) is None:
                errors[CONF_NIGHT_END] = "invalid_time"
            elif parse_time_of_day(night_start) == parse_time_of_day(night_end):
                errors["base"] = "night_empty"
            else:
                return self._save(
                    {
                        CONF_INTERVAL: int(user_input[CONF_INTERVAL]),
                        CONF_INCLUDE_TIMESTAMP: bool(
                            user_input.get(CONF_INCLUDE_TIMESTAMP, False)
                        ),
                        CONF_NIGHT_START: night_start,
                        CONF_NIGHT_END: night_end,
                    }
                )
        options = {**self.config_entry.options, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_INTERVAL,
                    default=int(options.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_INTERVAL,
                        max=MAX_INTERVAL,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                vol.Required(
                    CONF_INCLUDE_TIMESTAMP,
                    default=bool(
                        options.get(CONF_INCLUDE_TIMESTAMP, DEFAULT_INCLUDE_TIMESTAMP)
                    ),
                ): BooleanSelector(),
                vol.Required(
                    CONF_NIGHT_START,
                    default=options.get(CONF_NIGHT_START) or DEFAULT_NIGHT_START,
                ): TimeSelector(),
                vol.Required(
                    CONF_NIGHT_END,
                    default=options.get(CONF_NIGHT_END) or DEFAULT_NIGHT_END,
                ): TimeSelector(),
            }
        )
        return self.async_show_form(step_id="settings", data_schema=schema, errors=errors)

    async def async_step_add_zone(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        errors: Dict[str, str] = {}
        if user_input is not None:
            zone, errors = self._validate_zone(user_input, None)
            if not errors:
                self._pending_zone = zone
                return await self.async_step_meter_types()
        values = user_input or {}
        return self.async_show_form(
            step_id="add_zone",
            data_schema=self.add_suggested_values_to_schema(_zone_schema(), values),
            errors=errors,
            description_placeholders={
                "source_entity": values.get(ZONE_SOURCE_ENTITY) or _NO_VALUE,
                "current_state": self._current_state_text(values.get(ZONE_SOURCE_ENTITY)),
            },
        )

    async def async_step_edit_zone(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._edit_zone_id = user_input[FIELD_ZONE]
            return await self.async_step_edit_zone_form()
        return self.async_show_form(
            step_id="edit_zone",
            data_schema=vol.Schema(
                {
                    vol.Required(FIELD_ZONE): SelectSelector(
                        SelectSelectorConfig(
                            options=self._zone_options(), mode=SelectSelectorMode.DROPDOWN
                        )
                    )
                }
            ),
        )

    async def async_step_edit_zone_form(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        zone = self._find_zone(self._edit_zone_id)
        if zone is None:
            return self.async_abort(reason="zone_not_found")
        errors: Dict[str, str] = {}
        if user_input is not None:
            updated, errors = self._validate_zone(user_input, zone[ZONE_ID])
            if not errors:
                self._pending_zone = updated
                return await self.async_step_meter_types()
            values = user_input
        else:
            values = _zone_form_values(zone)
        return self.async_show_form(
            step_id="edit_zone_form",
            data_schema=self.add_suggested_values_to_schema(_zone_schema(), values),
            errors=errors,
            description_placeholders={
                "zone_name": zone[ZONE_NAME],
                "source_entity": values.get(ZONE_SOURCE_ENTITY) or _NO_VALUE,
                "current_state": self._current_state_text(values.get(ZONE_SOURCE_ENTITY)),
            },
        )

    async def async_step_meter_types(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        """Choose the metering type of every meter of the zone being saved."""
        zone = self._pending_zone
        if zone is None:
            return self.async_abort(reason="zone_not_found")
        meters: List[str] = zone[ZONE_METERS]
        if user_input is None:
            self._meter_fields = {self._meter_label(meter): meter for meter in meters}
        errors: Dict[str, str] = {}
        if user_input is not None:
            for_all = user_input.get(FIELD_ALL_METERS)
            chosen: Dict[str, str] = {}
            for label, meter in self._meter_fields.items():
                value = user_input.get(label) or for_all
                if value in METER_TYPES:
                    chosen[meter] = value
            if len(chosen) < len(meters):
                errors["base"] = "meter_type_required"
            else:
                zone[ZONE_METER_TYPES] = chosen
                existing = self._find_zone(zone[ZONE_ID])
                if existing is None:
                    self._zone_list.append(zone)
                else:
                    existing.clear()
                    existing.update(zone)
                self._pending_zone = None
                return self._save()

        fields: Dict[Any, Any] = {vol.Optional(FIELD_ALL_METERS): _meter_type_selector()}
        for label in self._meter_fields:
            fields[vol.Optional(label)] = _meter_type_selector()
        if user_input is not None:
            suggested = {key: value for key, value in user_input.items() if value}
        else:
            types = zone.get(ZONE_METER_TYPES) or {}
            suggested = {
                label: types[meter]
                for label, meter in self._meter_fields.items()
                if meter in types
            }
        return self.async_show_form(
            step_id="meter_types",
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), suggested),
            errors=errors,
            description_placeholders={"zone_name": zone[ZONE_NAME]},
        )

    async def async_step_remove_zone(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            zone_id = user_input[FIELD_ZONE]
            self._zones = [zone for zone in self._zone_list if zone[ZONE_ID] != zone_id]
            return self._save()
        return self.async_show_form(
            step_id="remove_zone",
            data_schema=vol.Schema(
                {
                    vol.Required(FIELD_ZONE): SelectSelector(
                        SelectSelectorConfig(
                            options=self._zone_options(), mode=SelectSelectorMode.DROPDOWN
                        )
                    )
                }
            ),
        )
