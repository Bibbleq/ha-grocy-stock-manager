"""Structural tests for the published Home Assistant blueprints."""

from pathlib import Path
from typing import Any

import jinja2
import pytest
import yaml

REPOSITORY_ROOT = Path(__file__).parents[1]


class _BlueprintLoader(yaml.SafeLoader):
    """Load Home Assistant's !input tag without resolving an instance."""


def _input(loader: _BlueprintLoader, node: yaml.Node) -> dict[str, str]:
    return {"__input__": loader.construct_scalar(node)}


_BlueprintLoader.add_constructor("!input", _input)


def _load(path: str) -> dict:
    with (REPOSITORY_ROOT / path).open(encoding="utf-8") as file:
        return yaml.load(file, Loader=_BlueprintLoader)


def test_scanner_automation_blueprint_has_portable_event_contract() -> None:
    blueprint = _load(
        "blueprints/automation/grocy_stock_manager/barcode_scanner_event.yaml"
    )

    assert blueprint["blueprint"]["domain"] == "automation"
    assert blueprint["blueprint"]["source_url"].startswith(
        "https://github.com/Bibbleq/ha-grocy-stock-manager/"
    )
    scanner_inputs = blueprint["blueprint"]["input"]["scanner"]["input"]
    assert scanner_inputs["processor_script"]["selector"]["entity"]
    assert blueprint["mode"] == "queued"

    raw = (
        REPOSITORY_ROOT
        / "blueprints/automation/grocy_stock_manager/barcode_scanner_event.yaml"
    ).read_text(encoding="utf-8")
    assert "scanned_code | string | length" in raw


def test_processing_blueprint_delegates_household_ui_to_callback() -> None:
    blueprint = _load(
        "blueprints/script/grocy_stock_manager/process_barcode.yaml"
    )

    assert blueprint["blueprint"]["domain"] == "script"
    callback = blueprint["blueprint"]["input"]["callbacks"]["input"][
        "on_update"
    ]
    assert callback["selector"] == {"action": None}
    assert blueprint["mode"] == "queued"

    raw = (
        REPOSITORY_ROOT
        / "blueprints/script/grocy_stock_manager/process_barcode.yaml"
    ).read_text(encoding="utf-8")
    assert "input_text.garage_" not in raw
    assert "script.garage_" not in raw
    assert "notify." not in raw


def test_processing_blueprint_orders_catalogue_before_ai_job() -> None:
    raw = (
        REPOSITORY_ROOT
        / "blueprints/script/grocy_stock_manager/process_barcode.yaml"
    ).read_text(encoding="utf-8")

    catalogue = raw.index("action: !input deterministic_lookup_script")
    candidate_job = raw.index("Queue trusted deterministic candidate without AI")
    ai_job = raw.index("agent_id: !input identification_agent")
    assert catalogue < candidate_job < ai_job


def test_processing_blueprint_stringifies_native_numeric_eans() -> None:
    raw = (
        REPOSITORY_ROOT
        / "blueprints/script/grocy_stock_manager/process_barcode.yaml"
    ).read_text(encoding="utf-8")

    assert "(scanned_code | string).startswith" in raw
    assert "scanned_code.startswith" not in raw


def _find_variables(node: Any, key: str) -> dict[str, str] | None:
    """Return the first variables block that defines the given variable."""
    if isinstance(node, dict):
        variables = node.get("variables")
        if isinstance(variables, dict) and key in variables:
            return variables
        children = list(node.values())
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_variables(child, key)
        if found is not None:
            return found
    return None


def _candidate_found(scanned_code: str, **context: Any) -> bool:
    """Render the blueprint's own templates the way the script would."""
    blueprint = _load("blueprints/script/grocy_stock_manager/process_barcode.yaml")
    variables = _find_variables(blueprint["sequence"], "candidate_found")
    assert variables is not None
    environment = jinja2.Environment(autoescape=False)
    values: dict[str, Any] = {"scanned_code": scanned_code, **context}
    for name in ("candidate_raw_name", "candidate_found"):
        values[name] = environment.from_string(variables[name]).render(values).strip()
    assert values["candidate_found"] in {"True", "False"}
    return values["candidate_found"] == "True"


@pytest.mark.parametrize(
    ("external", "expected"),
    [
        ({"found": True, "name": "Baked beans", "brand": "Acme"}, True),
        ({"found": True, "name": "Pack of 35704867 beans"}, False),
        ({"found": True, "name": "Unknown item (35704867)"}, False),
        ({"found": True, "name": "Unknown"}, False),
        ({"found": True, "name": "unknown product"}, False),
        ({"found": True, "name": ""}, False),
        ({"found": True, "name": None}, False),
        ({"found": True, "name": "", "brand": "Acme"}, False),
        ({"found": True}, False),
        ({"found": False, "name": "Baked beans"}, False),
        ("lookup failed", False),
    ],
)
def test_processing_blueprint_requires_a_real_name_for_a_catalogue_match(
    external: Any, expected: bool
) -> None:
    """A catalogue record with no usable name must fall through to the AI lookup."""
    assert _candidate_found("35704867", external=external) is expected


def test_processing_blueprint_treats_a_missing_lookup_response_as_a_miss() -> None:
    assert _candidate_found("35704867") is False


def test_processing_blueprint_keeps_short_codes_out_of_the_name_check() -> None:
    """A short code that happens to appear in a real name is not a placeholder."""
    assert (
        _candidate_found("12", external={"found": True, "name": "Pack of 12 screws"})
        is True
    )
