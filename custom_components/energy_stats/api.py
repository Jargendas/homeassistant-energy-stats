"""API implementation of Energy Stats integration."""

import logging
from http import HTTPStatus

from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import HomeAssistantView

from .const import DOMAIN
from .coordinator import EnergyStatsCoordinator

_LOGGER = logging.getLogger(__name__)
_API_VIEW_KEY = f"{DOMAIN}_api_view"


class EnergyStatsAPI(HomeAssistantView):
    """API handling class for Energy Stats integration."""

    url = "/api/energy_stats"
    name = "api:energy_stats"
    requires_auth = True

    def __init__(self, coordinator: EnergyStatsCoordinator) -> None:
        """Initialize API functionality with provided coordinator."""
        self.coordinator = coordinator

    async def get(self, _request) -> web.Response:  # noqa: ANN001
        """Handle the API get requests."""
        coordinator = self.coordinator.hass.data.get(DOMAIN, {}).get(
            self.coordinator.entry_id
        )
        if coordinator is None or coordinator.data is None:
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        data = dict(coordinator.data)
        data.pop("calculated_keys", None)
        data["_energy_stats_snapshot"] = True
        _LOGGER.debug("Returning data: %s", str(data))
        return web.json_response(data)


def async_setup_api(hass: HomeAssistant, coordinator: EnergyStatsCoordinator) -> None:
    """Set up the API."""
    _LOGGER.debug("Executing async_setup_api...")
    if view := hass.data.get(_API_VIEW_KEY):
        view.coordinator = coordinator
    else:
        view = EnergyStatsAPI(coordinator)
        hass.http.register_view(view)
        hass.data[_API_VIEW_KEY] = view
