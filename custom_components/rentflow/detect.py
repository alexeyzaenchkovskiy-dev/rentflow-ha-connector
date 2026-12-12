"""Find inverter status entities that the connector understands."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .core import SOURCE_KIND_DEYECLOUD, SOURCE_KIND_SOLARMAN, parse_energy

_KIND_LABELS = {
    SOURCE_KIND_SOLARMAN: "Solarman",
    SOURCE_KIND_DEYECLOUD: "Deye Cloud",
}


@dataclass
class DetectedInverter:
    """One power-source status entity found in the entity registry."""

    entity_id: str
    kind: str
    label: str
    # True/False when the inverter reports generator energy; None if unknown.
    has_generator: Optional[bool]


def source_kind_of(entry: er.RegistryEntry) -> Optional[str]:
    """Return the source kind of a registry entry, or None if not a status entity."""
    if entry.domain != "sensor":
        return None
    if entry.platform == "solarman" and (
        entry.translation_key == "device_relay"
        or str(entry.unique_id).endswith("_device_relay_sensor")
    ):
        return SOURCE_KIND_SOLARMAN
    if entry.platform == "deyecloud" and str(entry.unique_id).endswith(
        "_STSGridConnectionStatus"
    ):
        return SOURCE_KIND_DEYECLOUD
    return None


def _is_generator_energy(entry: er.RegistryEntry, kind: str) -> bool:
    if kind == SOURCE_KIND_SOLARMAN:
        return entry.translation_key == "generator_energy" or str(
            entry.unique_id
        ).endswith("_generator_energy_sensor")
    return str(entry.unique_id).endswith("_CumulativeProductionGenerator")


def _has_generator(
    hass: HomeAssistant, ent_reg: er.EntityRegistry, device_id: Optional[str], kind: str
) -> Optional[bool]:
    """True when the inverter's total generator energy is above zero."""
    if not device_id:
        return None
    found = False
    for entry in er.async_entries_for_device(ent_reg, device_id):
        if entry.domain != "sensor" or not _is_generator_energy(entry, kind):
            continue
        found = True
        state = hass.states.get(entry.entity_id)
        value = parse_energy(state.state) if state is not None else None
        if value is not None and value > 0:
            return True
    return False if found else None


def async_find_inverters(hass: HomeAssistant) -> List[DetectedInverter]:
    """List Solarman and Deye Cloud status entities, Solarman first."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    found: List[DetectedInverter] = []
    for entry in list(ent_reg.entities.values()):
        if entry.disabled_by is not None:
            continue
        kind = source_kind_of(entry)
        if kind is None:
            continue
        device = dev_reg.async_get(entry.device_id) if entry.device_id else None
        name = (
            (device.name_by_user or device.name) if device is not None else None
        ) or entry.original_name or entry.entity_id
        found.append(
            DetectedInverter(
                entity_id=entry.entity_id,
                kind=kind,
                label=f"{name} · {_KIND_LABELS[kind]} · {entry.entity_id}",
                has_generator=_has_generator(hass, ent_reg, entry.device_id, kind),
            )
        )
    found.sort(key=lambda inv: (inv.kind != SOURCE_KIND_SOLARMAN, inv.label.casefold()))
    return found
