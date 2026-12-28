"""Tests for on-screen codes and house-code numbering."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree

import pytest
import segno
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError

from custom_components.grocy_stock_manager.api import GrocyCannotConnectError
from custom_components.grocy_stock_manager.codes import (
    CodeDisplay,
    ShownCode,
    next_house_code,
    render_qr_svg,
)
from custom_components.grocy_stock_manager.const import (
    ATTR_CODE,
    ATTR_LABEL,
    ATTR_PREFIX,
    ATTR_SHOW,
)
from custom_components.grocy_stock_manager.services import (
    NEW_HOUSE_CODE_SCHEMA,
    SHOW_CODE_SCHEMA,
    _async_new_house_code,
    _async_show_code,
)

SVG_NAMESPACE = "{http://www.w3.org/2000/svg}"


def test_first_house_code_is_number_one() -> None:
    allocated = next_house_code(["5000112572933", "04260066669009"])

    assert allocated.code == "HOUSE-01"
    assert allocated.number == 1
    assert allocated.prefix == "HOUSE-"


def test_next_house_code_follows_the_highest_number_in_use() -> None:
    """Gaps are never refilled, so an old printed label cannot change meaning."""
    used = ["HOUSE-01", "HOUSE-02", "HOUSE-11", "HOUSE-04"]

    assert next_house_code(used).code == "HOUSE-12"


def test_house_code_numbering_ignores_named_and_oversized_codes() -> None:
    used = [
        "HOUSE-07",
        "HOUSE-BEANS",
        "HOUSE-QR-NM3OEW097RNR",
        "HOUSE-FRZ-CHICKEN-BREASTS-2",
        "HOUSE-5000112572933",
        "HOUSE-07-B",
        "XHOUSE-99",
    ]

    assert next_house_code(used).code == "HOUSE-08"


def test_house_code_numbering_is_case_and_padding_tolerant() -> None:
    used = [" house-009 ", "HOUSE-3"]

    assert next_house_code(used).code == "HOUSE-10"


def test_house_codes_grow_past_two_digits() -> None:
    assert next_house_code(["HOUSE-99"]).code == "HOUSE-100"


def test_house_code_prefix_is_independent_and_literal() -> None:
    """Another prefix has its own sequence and is never read as a pattern."""
    used = ["HOUSE-11", "FRZ.03", "FRZX04"]

    allocated = next_house_code(used, "FRZ.")

    assert allocated.code == "FRZ.04"
    assert allocated.prefix == "FRZ."


def test_qr_image_is_a_white_backed_svg_with_a_quiet_zone() -> None:
    svg = render_qr_svg("HOUSE-12")

    root = ElementTree.fromstring(svg)
    assert root.tag == f"{SVG_NAMESPACE}svg"
    modules = segno.make("HOUSE-12", error="m", micro=False).symbol_size(border=0)[0]
    assert root.attrib["width"] == str((modules + 8) * 10)
    assert root.attrib["width"] == root.attrib["height"]
    fills = [item.attrib.get("fill") for item in root.iter(f"{SVG_NAMESPACE}path")]
    assert "#fff" in fills


def test_qr_image_is_stable_and_differs_by_code() -> None:
    assert render_qr_svg("HOUSE-12") == render_qr_svg("HOUSE-12")
    assert render_qr_svg("HOUSE-12") != render_qr_svg("HOUSE-13")


def test_qr_image_accepts_the_longest_allowed_code() -> None:
    svg = render_qr_svg("H" * 128)

    assert ElementTree.fromstring(svg).tag == f"{SVG_NAMESPACE}svg"


def test_code_display_notifies_until_the_listener_is_removed() -> None:
    display = CodeDisplay()
    listener = Mock()
    remove = display.add_listener(listener)
    shown = ShownCode(
        code="HOUSE-12",
        label=None,
        shown_at=datetime(2026, 12, 28, tzinfo=UTC),
        svg=b"<svg/>",
    )

    display.show(shown)
    remove()
    display.show(shown)

    assert display.current is shown
    listener.assert_called_once_with()


def test_show_code_schema_requires_real_text() -> None:
    assert SHOW_CODE_SCHEMA({ATTR_CODE: " HOUSE-07 "}) == {ATTR_CODE: "HOUSE-07"}
    with pytest.raises(vol.Invalid):
        SHOW_CODE_SCHEMA({ATTR_CODE: "   "})
    with pytest.raises(vol.Invalid):
        SHOW_CODE_SCHEMA({ATTR_CODE: "H" * 129})


def test_new_house_code_schema_defaults_to_showing_a_house_code() -> None:
    assert NEW_HOUSE_CODE_SCHEMA({}) == {ATTR_PREFIX: "HOUSE-", ATTR_SHOW: True}


async def _run_in_executor(function, *args):
    return function(*args)


def _entry(
    barcodes: list[dict],
    queued_barcodes: tuple[str, ...] = (),
) -> SimpleNamespace:
    client = AsyncMock()
    client.async_get_product_barcodes.return_value = barcodes
    return SimpleNamespace(
        runtime_data=SimpleNamespace(
            client=client,
            code_display=CodeDisplay(),
            pending_identifications=SimpleNamespace(
                unresolved_jobs=Mock(
                    return_value=tuple(
                        SimpleNamespace(barcode=item) for item in queued_barcodes
                    )
                )
            ),
        )
    )


def _call(**data) -> SimpleNamespace:
    return SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=_run_in_executor),
        data=data,
    )


async def test_show_code_puts_the_exact_text_on_the_display() -> None:
    entry = _entry([])

    response = await _async_show_code(
        entry, _call(**{ATTR_CODE: "HOUSE-07", ATTR_LABEL: " Ziplock bags (large) "})
    )

    assert response == {
        "response_version": 1,
        "success": True,
        "code": "HOUSE-07",
        "label": "Ziplock bags (large)",
        "shown": True,
    }
    current = entry.runtime_data.code_display.current
    assert current.code == "HOUSE-07"
    assert current.label == "Ziplock bags (large)"
    assert current.svg == render_qr_svg("HOUSE-07")
    entry.runtime_data.client.async_get_product_barcodes.assert_not_awaited()


async def test_new_house_code_counts_grocy_and_the_review_queue() -> None:
    """A code scanned but not yet confirmed must not be handed out again."""
    entry = _entry(
        [{"barcode": "HOUSE-10"}, {"barcode": "HOUSE-11"}, {"barcode": None}],
        queued_barcodes=("HOUSE-12", "4043790"),
    )

    response = await _async_new_house_code(
        entry, _call(**{ATTR_PREFIX: "HOUSE-", ATTR_SHOW: True})
    )

    assert response["success"] is True
    assert response["code"] == "HOUSE-13"
    assert response["number"] == 13
    assert response["shown"] is True
    assert entry.runtime_data.code_display.current.code == "HOUSE-13"


async def test_new_house_code_can_allocate_without_showing() -> None:
    entry = _entry([{"barcode": "HOUSE-01"}])

    response = await _async_new_house_code(
        entry, _call(**{ATTR_PREFIX: "HOUSE-", ATTR_SHOW: False})
    )

    assert response["code"] == "HOUSE-02"
    assert response["shown"] is False
    assert entry.runtime_data.code_display.current is None


async def test_new_house_code_does_not_guess_when_grocy_is_unreachable() -> None:
    """Without the real barcode list a number could collide, so nothing is shown."""
    entry = _entry([])
    entry.runtime_data.client.async_get_product_barcodes.side_effect = (
        GrocyCannotConnectError
    )

    with pytest.raises(HomeAssistantError):
        await _async_new_house_code(
            entry, _call(**{ATTR_PREFIX: "HOUSE-", ATTR_SHOW: True})
        )

    assert entry.runtime_data.code_display.current is None
