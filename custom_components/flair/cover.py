"""Cover platform for Flair integration."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from flairaio.model import Room, Structure, Vent

from homeassistant.components.cover import (
    ATTR_TILT_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, LOGGER
from .coordinator import FlairDataUpdateCoordinator

# --- Read-after-write staleness guard --------------------------------------
# Flair's cloud API does not guarantee a GET immediately following a
# percent-open POST reflects that write yet (observed lag: seconds up to
# 60+ minutes at the integration's normal poll interval). Because this
# entity issues an immediate coordinator refresh right after every write
# (see async_open_cover_tilt / async_close_cover_tilt /
# async_set_cover_tilt_position below), that refresh — or even the next
# regularly scheduled 15s poll — can race the backend's own write
# propagation and return the OLD pre-write value. Left unguarded, the
# coordinator's data update then overwrites our optimistic local state via
# async_write_ha_state(), so the entity briefly (and with NO service-call
# context in the logbook — it looks like nobody touched it) reports the
# vent snapped back to its previous position seconds after being commanded.
#
# Downstream, an AppDaemon-based vent controller (smart_vent_controller.py)
# listens for exactly these state changes and — because they have no
# associated service call — misidentifies them as the user manually moving
# the vent via the HA UI, then locks that WRONG (stale) position for up to
# an hour via a manual-override hold. That compounded failure is what
# actually starves a room of airflow: a room the controller believes it
# just pinned open at 100% sits closed for up to 60 minutes.
#
# Fix: hold our own locally-commanded target as the source of truth for
# PENDING_HOLD_SECONDS after every write. Any coordinator data that
# diverges from the target during that window is treated as a stale read
# and ignored; the entity keeps reporting the position we actually
# commanded. Once the coordinator's data catches up (matches our target),
# the hold releases immediately and coordinator data becomes authoritative
# again — so genuine external changes (Flair app, another integration,
# eventual backend convergence) are never permanently masked, only
# bridged past the known staleness window.
PENDING_HOLD_SECONDS = 90


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set Up Flair Cover Entities."""

    coordinator: FlairDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    covers = []
    processed_vents = set()

    for structure_id, structure_data in coordinator.data.structures.items():
            # Vents
            if structure_data.vents:
                for vent_id, vent_data in structure_data.vents.items():
                    if vent_id in processed_vents:
                        continue
                    processed_vents.add(vent_id)
                    covers.extend((
                        FlairVent(coordinator, structure_id, vent_id),
                    ))

    async_add_entities(covers)


class FlairVent(CoordinatorEntity, CoverEntity):
    """Representation of Vent device."""

    def __init__(self, coordinator, structure_id, vent_id):
        super().__init__(coordinator)
        self.vent_id = vent_id
        self.structure_id = structure_id
        # See PENDING_HOLD_SECONDS docstring above.
        self._pending_target: int | None = None
        self._pending_until = None

    @property
    def vent_data(self) -> Vent:
        """Handle coordinator vent data."""

        return self.coordinator.data.structures[self.structure_id].vents[self.vent_id]

    @property
    def structure_data(self) -> Structure:
        """Handle coordinator structure data."""

        return self.coordinator.data.structures[self.structure_id]

    @property
    def room_data(self) -> Room:
        """Handle coordinator room data."""

        room_id = self.vent_data.relationships['room']['data']['id']
        return self.coordinator.data.structures[self.structure_id].rooms[room_id]

    @property
    def manual_struct_room(self) -> bool:
        """Return true if structure or room is in manual mode."""

        if (self.structure_data.attributes['mode'] == 'manual') or \
           (self.room_data.attributes['current-temperature-c'] is None):
            return True
        else:
            return False

    @property
    def device_info(self) -> dict[str, Any]:
        """Return device registry information for this entity."""

        return {
            "identifiers": {(DOMAIN, self.vent_data.id)},
            "name": self.vent_data.attributes['name'],
            "manufacturer": "Flair",
            "model": "Vent",
            "configuration_url": "https://my.flair.co/",
        }

    @property
    def unique_id(self) -> str:
        """Sets unique ID for this entity."""

        return str(self.vent_data.id) + '_vent_' + self.coordinator.config_entry.entry_id

    @property
    def name(self) -> str:
        """Return name of the entity."""

        return "Vent"

    @property
    def has_entity_name(self) -> bool:
        """Indicate that entity has name defined."""

        return True

    @property
    def device_class(self) -> CoverDeviceClass:
        """Return entity device class."""

        return CoverDeviceClass.DAMPER

    @property
    def icon(self) -> str:
        """Set vent icon."""

        return 'mdi:air-filter'

    def _effective_percent_open(self) -> int:
        """Return percent-open, preferring an unexpired locally-commanded
        target over a coordinator read that diverges from it (see
        PENDING_HOLD_SECONDS docstring at module scope for why).
        """

        actual = self.vent_data.attributes['percent-open']

        if self._pending_target is None:
            return actual

        if dt_util.utcnow() >= self._pending_until:
            # Hold expired — trust the coordinator again even if it never
            # converged, so a genuine external change isn't masked forever.
            self._pending_target = None
            self._pending_until = None
            return actual

        if actual == self._pending_target:
            # Cloud has converged on our write — release the hold early.
            self._pending_target = None
            self._pending_until = None
            return actual

        # Still diverged and hold hasn't expired: this is almost certainly
        # a stale read racing our own recent write. Keep reporting what we
        # actually commanded.
        return self._pending_target

    def _arm_pending(self, target: int) -> None:
        """Start (or restart) the staleness-guard hold for a just-issued write."""

        self._pending_target = target
        self._pending_until = dt_util.utcnow() + timedelta(
            seconds=PENDING_HOLD_SECONDS
        )

    @property
    def is_closed(self) -> bool:
        """Return true if vent percent open is zero."""

        return self._effective_percent_open() == 0

    @property
    def current_cover_tilt_position(self) -> int:
        """Return the current percent open."""

        return self._effective_percent_open()

    @property
    def supported_features(self) -> int:
        """Vent supported features."""

        return CoverEntityFeature.OPEN_TILT | CoverEntityFeature.CLOSE_TILT | CoverEntityFeature.SET_TILT_POSITION

    @property
    def available(self) -> bool:
        """Return true if device is available."""

        if not self.vent_data.attributes['inactive']:
            return True
        else:
            return False

    async def async_open_cover_tilt(self, **kwargs) -> None:
        """Open the vent."""

        attributes = self.set_attributes(100)
        await self.coordinator.client.update('vents', self.vent_data.id, attributes=attributes, relationships={})
        self.vent_data.attributes['percent-open'] = 100
        self._arm_pending(100)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

        if not self.manual_struct_room:
            LOGGER.warning(f'''Flair structure or room not in manual mode.
                            Position changes to your Flair vent {self.vent_data.attributes["name"]}
                            will eventually be reversed by Flair.
                            '''
                          )

    async def async_close_cover_tilt(self, **kwargs) -> None:
        """Close the vent."""

        attributes = self.set_attributes(0)
        await self.coordinator.client.update('vents', self.vent_data.id, attributes=attributes, relationships={})
        self.vent_data.attributes['percent-open'] = 0
        self._arm_pending(0)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

        if not self.manual_struct_room:
            LOGGER.warning(f'''Flair structure or room not in manual mode.
                            Position changes to your Flair vent {self.vent_data.attributes["name"]}
                            will eventually be reversed by Flair.
                            '''
                          )

    async def async_set_cover_tilt_position(self, **kwargs) -> None:
        """Set vent percentage open."""

        tilt_position = kwargs.get(ATTR_TILT_POSITION)
        if tilt_position == 0:
            await self.async_close_cover_tilt()
        elif tilt_position == 100:
            await self.async_open_cover_tilt()
        else:
            attributes = self.set_attributes(50)
            await self.coordinator.client.update('vents', self.vent_data.id, attributes=attributes, relationships={})
            self.vent_data.attributes['percent-open'] = 50
            self._arm_pending(50)
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()

            if not self.manual_struct_room:
                LOGGER.warning(f'''Flair structure or room not in manual mode.
                                Position changes to your Flair vent {self.vent_data.attributes["name"]}
                                will eventually be reversed by Flair.
                                '''
                              )

    @staticmethod
    def set_attributes(percent: int) -> dict[str, Any]:
        """Creates attributes dict that is needed
        by the flairaio update method.
        """

        attributes = {
            "percent-open": percent,
        }
        return attributes
