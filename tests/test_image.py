"""Tests for the on-screen code image entity inside Home Assistant."""

from unittest.mock import AsyncMock, patch

from homeassistant.components.image import async_get_image
from homeassistant.const import CONF_API_KEY, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.grocy_stock_manager.api import GrocyApiClient
from custom_components.grocy_stock_manager.codes import render_qr_svg
from custom_components.grocy_stock_manager.const import (
    ATTR_CODE,
    ATTR_LABEL,
    DOMAIN,
    SERVICE_NEW_HOUSE_CODE,
    SERVICE_SHOW_CODE,
)
from custom_components.grocy_stock_manager.inventory import (
    GrocyInventory,
    InventorySnapshot,
)


async def test_code_image_follows_the_show_and_new_code_actions(
    hass: HomeAssistant,
) -> None:
    """The image entity serves whichever code was asked for last."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="http://grocy.local:9192",
        data={
            CONF_URL: "http://grocy.local:9192",
            CONF_API_KEY: "secret",
            CONF_VERIFY_SSL: True,
        },
        unique_id="http://grocy.local:9192",
    )
    entry.add_to_hass(hass)

    with (
        patch.object(
            GrocyApiClient,
            "async_get_system_info",
            AsyncMock(return_value={"grocy_version": {"Version": "4.6.0"}}),
        ),
        patch.object(
            GrocyApiClient,
            "async_get_product_barcodes",
            AsyncMock(return_value=[{"barcode": "HOUSE-11"}]),
        ),
        patch.object(
            GrocyInventory,
            "async_snapshot",
            AsyncMock(return_value=InventorySnapshot(products=(), locations=())),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_id = er.async_get(hass).async_get_entity_id(
            "image", DOMAIN, f"{entry.entry_id}_code"
        )
        assert entity_id is not None
        assert hass.states.get(entity_id).attributes["code"] is None

        # A dashboard button calls the action without asking for a response.
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SHOW_CODE,
            {ATTR_CODE: "HOUSE-07", ATTR_LABEL: "Ziplock bags (large)"},
            blocking=True,
        )
        await hass.async_block_till_done()

        state = hass.states.get(entity_id)
        assert state.attributes["code"] == "HOUSE-07"
        assert state.attributes["label"] == "Ziplock bags (large)"
        first_shown = state.state
        image = await async_get_image(hass, entity_id)
        assert image.content_type == "image/svg+xml"
        assert image.content == render_qr_svg("HOUSE-07")

        response = await hass.services.async_call(
            DOMAIN,
            SERVICE_NEW_HOUSE_CODE,
            {},
            blocking=True,
            return_response=True,
        )
        await hass.async_block_till_done()

        assert response["code"] == "HOUSE-12"
        state = hass.states.get(entity_id)
        assert state.attributes["code"] == "HOUSE-12"
        assert state.state >= first_shown
        image = await async_get_image(hass, entity_id)
        assert image.content == render_qr_svg("HOUSE-12")

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not hass.services.has_service(DOMAIN, SERVICE_SHOW_CODE)
    assert not hass.services.has_service(DOMAIN, SERVICE_NEW_HOUSE_CODE)
