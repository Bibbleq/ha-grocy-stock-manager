"""Tests for Home Assistant action registration and responses."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import voluptuous as vol
from homeassistant.const import CONF_API_KEY, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.grocy_stock_manager.catalogue import (
    CatalogueBarcodeConflictError,
    CatalogueLocationNotFoundError,
    CatalogueProductNotFoundError,
)
from custom_components.grocy_stock_manager.const import (
    ATTR_AGENT_ID,
    ATTR_AI_TASK_ENTITY_ID,
    ATTR_AMOUNT,
    ATTR_BARCODE,
    ATTR_BARCODE_AMOUNT,
    ATTR_LOCATION_ID,
    ATTR_OPERATION,
    ATTR_ORIGINAL_REQUEST_ID,
    ATTR_PRODUCT_ALIASES,
    ATTR_PRODUCT_ID,
    ATTR_PRODUCT_NAME,
    ATTR_REQUEST_ID,
    ATTR_SOURCE,
    DOMAIN,
    SERVICE_ACKNOWLEDGE_RECONCILIATION,
    SERVICE_COMPLETE_PRODUCT_IDENTIFICATION,
    SERVICE_CONFIRM_PRODUCT,
    SERVICE_CONFIRM_PRODUCT_IDENTIFICATION,
    SERVICE_CONFIRM_PRODUCT_TRANSACTION,
    SERVICE_CONFIRM_VOICE_TRANSACTION,
    SERVICE_LEARN_PRODUCT_ALIAS,
    SERVICE_LIST_PRODUCT_ALIASES,
    SERVICE_LOOKUP,
    SERVICE_MERGE_PRODUCTS,
    SERVICE_OVERRIDE_PRODUCT_IDENTIFICATION,
    SERVICE_REJECT_PRODUCT_IDENTIFICATION,
    SERVICE_REMOVE_PRODUCT_ALIAS,
    SERVICE_RESEARCH_BARCODE,
    SERVICE_RESOLVE_PRODUCT_PHRASE,
    SERVICE_START_PRODUCT_IDENTIFICATION,
    SERVICE_UNDO_TRANSACTION,
    SERVICE_VOICE_TRANSACTION,
)
from custom_components.grocy_stock_manager.inventory import (
    GrocyInventory,
    InventorySnapshot,
)
from custom_components.grocy_stock_manager.models import (
    ProductDetails,
    ProductLookupResult,
    parse_stock_locations,
)
from custom_components.grocy_stock_manager.resolver import GrocyProductResolver
from custom_components.grocy_stock_manager.services import (
    CONFIRM_PRODUCT_IDENTIFICATION_SCHEMA,
    RESEARCH_BARCODE_SCHEMA,
    START_PRODUCT_IDENTIFICATION_SCHEMA,
    _async_confirm_product_identification,
    _async_confirm_product_transaction,
    _async_mutate,
    _async_override_product_identification,
    _async_undo_transaction,
)
from custom_components.grocy_stock_manager.transactions import (
    TransactionLocationAmbiguousError,
)

from .test_models import PRODUCT_DETAILS, STOCK_LOCATIONS


def test_confirm_identification_schema_accepts_barcode_amount() -> None:
    validated = CONFIRM_PRODUCT_IDENTIFICATION_SCHEMA(
        {
            "job_id": "job-1",
            ATTR_PRODUCT_NAME: "Multipack test item",
            ATTR_BARCODE_AMOUNT: "4",
        }
    )

    assert validated[ATTR_BARCODE_AMOUNT] == Decimal("4")


def test_research_schema_is_independent_of_catalogue_orchestration() -> None:
    validated = RESEARCH_BARCODE_SCHEMA(
        {
            ATTR_BARCODE: "8720181948930",
            ATTR_AI_TASK_ENTITY_ID: "ai_task.web_search_agent",
        }
    )

    assert set(validated) == {ATTR_BARCODE, ATTR_AI_TASK_ENTITY_ID}
    with pytest.raises(vol.MultipleInvalid):
        RESEARCH_BARCODE_SCHEMA(
            {
                ATTR_BARCODE: "8720181948930",
                ATTR_AI_TASK_ENTITY_ID: "ai_task.web_search_agent",
                "catalogue_hint": "An orchestration concern",
            }
        )


def test_identification_schema_uses_generic_source_and_requires_a_source() -> None:
    payload = {
        ATTR_BARCODE: "8720181948930",
        ATTR_OPERATION: "add",
        ATTR_REQUEST_ID: "scanner:device:1",
        ATTR_AGENT_ID: "ai_task.web_search_agent",
    }

    validated = START_PRODUCT_IDENTIFICATION_SCHEMA(payload)

    assert validated[ATTR_SOURCE] == "scanner"
    with pytest.raises(vol.MultipleInvalid):
        START_PRODUCT_IDENTIFICATION_SCHEMA(
            {key: value for key, value in payload.items() if key != ATTR_AGENT_ID}
        )

    catalogue = START_PRODUCT_IDENTIFICATION_SCHEMA(
        {
            ATTR_BARCODE: "8720181948930",
            ATTR_OPERATION: "add",
            ATTR_REQUEST_ID: "scanner:device:2",
            ATTR_PRODUCT_NAME: "Domestos Bleach Foam Pine Boost 450ml",
            ATTR_PRODUCT_ALIASES: "bleach foam, pine bleach",
        }
    )
    assert ATTR_AGENT_ID not in catalogue
    assert catalogue[ATTR_PRODUCT_ALIASES] == ("bleach foam", "pine bleach")

    with pytest.raises(vol.MultipleInvalid):
        START_PRODUCT_IDENTIFICATION_SCHEMA(
            {
                ATTR_BARCODE: "8720181948930",
                ATTR_OPERATION: "add",
                ATTR_REQUEST_ID: "scanner:device:3",
                ATTR_AGENT_ID: "ai_task.web_search_agent",
                ATTR_PRODUCT_ALIASES: "orphan alias",
            }
        )


async def test_override_product_identification_forwards_catalogue_candidate() -> None:
    job = SimpleNamespace(status="ready", as_public_dict=lambda: {"job_id": "job-1"})
    manager = SimpleNamespace(async_override=AsyncMock(return_value=job))
    entry = SimpleNamespace(runtime_data=SimpleNamespace(identification=manager))
    call = SimpleNamespace(
        data={
            "job_id": "job-1",
            ATTR_PRODUCT_NAME: "Crunchy peanut butter",
            ATTR_PRODUCT_ALIASES: ("peanut butter",),
        }
    )

    response = await _async_override_product_identification(entry, call)

    manager.async_override.assert_awaited_once_with(
        "job-1",
        product_name="Crunchy peanut butter",
        product_aliases=("peanut butter",),
    )
    assert response["status"] == "ready"


async def test_expected_mutation_rejection_returns_structured_response(
    hass: HomeAssistant,
) -> None:
    """An ambiguous shelf is API-safe, explicit, and never reported as success."""
    lookup_result = ProductLookupResult(
        lookup_type="product_id",
        lookup_value=1,
        product=ProductDetails.from_payload(PRODUCT_DETAILS),
        stock_locations=parse_stock_locations(STOCK_LOCATIONS),
    )
    resolver = SimpleNamespace(
        async_lookup_by_product_id=AsyncMock(return_value=lookup_result)
    )
    transactions = SimpleNamespace(
        async_execute=AsyncMock(side_effect=TransactionLocationAmbiguousError)
    )
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            resolver=resolver,
            transactions=transactions,
        )
    )
    call = SimpleNamespace(
        hass=hass,
        data={
            ATTR_PRODUCT_ID: 1,
            ATTR_AMOUNT: Decimal("1"),
            ATTR_REQUEST_ID: "voice-ambiguous-1",
            ATTR_SOURCE: "voice",
        },
    )

    response = await _async_mutate(entry, call, "consume")

    assert response["success"] is False
    assert response["outcome"] == "rejected"
    assert response["stock_changed"] is False
    assert response["error_code"] == "location_ambiguous"
    assert response["requires_reconciliation"] is False
    assert response["product_id"] == 1
    assert response["stock_total"] == 3.0
    assert response["stock_locations"] == [
        {
            "location_id": 12,
            "location_name": "Garage A",
            "amount": 2.0,
        },
        {
            "location_id": 13,
            "location_name": "Garage Z",
            "amount": 1.0,
        },
    ]


async def test_lookup_action_returns_data_and_unloads(hass: HomeAssistant) -> None:
    """The response-only action follows the config-entry lifecycle."""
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

    lookup_result = ProductLookupResult(
        lookup_type="barcode",
        lookup_value="04260066669009",
        product=ProductDetails.from_payload(PRODUCT_DETAILS),
        stock_locations=parse_stock_locations(STOCK_LOCATIONS),
    )

    with (
        patch(
            "custom_components.grocy_stock_manager.api.GrocyApiClient."
            "async_get_system_info",
            AsyncMock(return_value={"grocy_version": {"Version": "4.6.0"}}),
        ),
        patch.object(
            GrocyProductResolver,
            "async_lookup_by_barcode",
            AsyncMock(return_value=lookup_result),
        ),
        patch.object(
            GrocyInventory,
            "async_snapshot",
            AsyncMock(return_value=InventorySnapshot(products=(), locations=())),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert hass.services.has_service(DOMAIN, SERVICE_LOOKUP)
        assert hass.services.has_service(DOMAIN, SERVICE_RESEARCH_BARCODE)
        assert hass.services.has_service(DOMAIN, SERVICE_CONFIRM_PRODUCT)
        assert hass.services.has_service(DOMAIN, SERVICE_CONFIRM_PRODUCT_TRANSACTION)
        assert hass.services.has_service(DOMAIN, SERVICE_RESOLVE_PRODUCT_PHRASE)
        assert hass.services.has_service(DOMAIN, SERVICE_VOICE_TRANSACTION)
        assert hass.services.has_service(DOMAIN, SERVICE_CONFIRM_VOICE_TRANSACTION)
        assert hass.services.has_service(DOMAIN, SERVICE_LEARN_PRODUCT_ALIAS)
        assert hass.services.has_service(DOMAIN, SERVICE_REMOVE_PRODUCT_ALIAS)
        assert hass.services.has_service(DOMAIN, SERVICE_LIST_PRODUCT_ALIASES)
        assert hass.services.has_service(DOMAIN, SERVICE_MERGE_PRODUCTS)
        assert hass.services.has_service(DOMAIN, SERVICE_UNDO_TRANSACTION)
        assert hass.services.has_service(DOMAIN, SERVICE_ACKNOWLEDGE_RECONCILIATION)
        assert hass.services.has_service(DOMAIN, SERVICE_START_PRODUCT_IDENTIFICATION)
        assert hass.services.has_service(
            DOMAIN, SERVICE_CONFIRM_PRODUCT_IDENTIFICATION
        )
        assert hass.services.has_service(
            DOMAIN, SERVICE_OVERRIDE_PRODUCT_IDENTIFICATION
        )
        assert hass.services.has_service(
            DOMAIN, SERVICE_COMPLETE_PRODUCT_IDENTIFICATION
        )
        assert hass.services.has_service(
            DOMAIN, SERVICE_REJECT_PRODUCT_IDENTIFICATION
        )
        response = await hass.services.async_call(
            DOMAIN,
            SERVICE_LOOKUP,
            {ATTR_BARCODE: "04260066669009"},
            blocking=True,
            return_response=True,
        )

    assert response is not None
    assert response["response_version"] == 1
    assert response["product_id"] == 1
    assert response["product_name"] == "Cat litter (Synthetic Grey)"
    assert response["stock_total"] == 3.0

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not hass.services.has_service(DOMAIN, SERVICE_LOOKUP)
    assert not hass.services.has_service(DOMAIN, SERVICE_RESEARCH_BARCODE)
    assert not hass.services.has_service(DOMAIN, SERVICE_CONFIRM_PRODUCT)
    assert not hass.services.has_service(DOMAIN, SERVICE_CONFIRM_PRODUCT_TRANSACTION)
    assert not hass.services.has_service(DOMAIN, SERVICE_RESOLVE_PRODUCT_PHRASE)
    assert not hass.services.has_service(DOMAIN, SERVICE_VOICE_TRANSACTION)
    assert not hass.services.has_service(DOMAIN, SERVICE_CONFIRM_VOICE_TRANSACTION)
    assert not hass.services.has_service(DOMAIN, SERVICE_LEARN_PRODUCT_ALIAS)
    assert not hass.services.has_service(DOMAIN, SERVICE_REMOVE_PRODUCT_ALIAS)
    assert not hass.services.has_service(DOMAIN, SERVICE_LIST_PRODUCT_ALIASES)
    assert not hass.services.has_service(DOMAIN, SERVICE_MERGE_PRODUCTS)
    assert not hass.services.has_service(DOMAIN, SERVICE_UNDO_TRANSACTION)
    assert not hass.services.has_service(DOMAIN, SERVICE_ACKNOWLEDGE_RECONCILIATION)
    assert not hass.services.has_service(DOMAIN, SERVICE_START_PRODUCT_IDENTIFICATION)
    assert not hass.services.has_service(
        DOMAIN, SERVICE_CONFIRM_PRODUCT_IDENTIFICATION
    )
    assert not hass.services.has_service(
        DOMAIN, SERVICE_OVERRIDE_PRODUCT_IDENTIFICATION
    )
    assert not hass.services.has_service(
        DOMAIN, SERVICE_COMPLETE_PRODUCT_IDENTIFICATION
    )
    assert not hass.services.has_service(DOMAIN, SERVICE_REJECT_PRODUCT_IDENTIFICATION)


async def test_confirm_product_transaction_preserves_original_consume_intent() -> None:
    """Identifying an unknown barcode cannot silently turn consume into add."""
    lookup_result = ProductLookupResult(
        lookup_type="barcode",
        lookup_value="12345670",
        product=ProductDetails.from_payload(PRODUCT_DETAILS),
        stock_locations=parse_stock_locations(STOCK_LOCATIONS),
    )
    catalogue = AsyncMock()
    catalogue.async_confirm_product.return_value = {"status": "created"}
    resolver = SimpleNamespace(
        async_lookup_by_barcode=AsyncMock(return_value=lookup_result)
    )
    transactions = AsyncMock()
    transactions.async_execute.return_value = {
        "outcome": "committed",
        "operation": "consume",
    }
    coordinator = AsyncMock()
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            catalogue=catalogue,
            resolver=resolver,
            transactions=transactions,
            coordinator=coordinator,
        )
    )
    hass = SimpleNamespace(async_create_task=lambda coroutine: coroutine.close())
    call = SimpleNamespace(
        hass=hass,
        data={
            ATTR_BARCODE: "12345670",
            ATTR_PRODUCT_NAME: "Desk test item",
            ATTR_OPERATION: "consume",
            ATTR_AMOUNT: Decimal("1"),
            ATTR_BARCODE_AMOUNT: Decimal("4"),
            ATTR_LOCATION_ID: 12,
            ATTR_REQUEST_ID: "scan-unknown-consume-1",
            ATTR_SOURCE: "garage_scanner",
        },
    )

    response = await _async_confirm_product_transaction(entry, call)

    assert response["success"] is True
    transactions.async_execute.assert_awaited_once_with(
        "consume",
        lookup_result,
        amount=Decimal("4"),
        request_id="scan-unknown-consume-1",
        location_id=12,
        location_name=None,
        source="garage_scanner",
    )


async def test_queued_confirmation_uses_only_the_jobs_immutable_intent() -> None:
    """The new action cannot replace the operation, amount, shelf, or request ID."""
    job = SimpleNamespace(
        job_id="job-1",
        status="ready",
        barcode="12345670",
        operation="consume",
        amount=Decimal("2"),
        request_id="garage:scanner:42:identify",
        confirmation_request_id="garage:scanner:42:confirm",
        source="garage_scanner",
        location_id=12,
        location_name=None,
        quantity_unit_id=None,
        quantity_unit_name="Pack",
        confirmed_product_name="Desk test item",
        confirmed_barcode_amount=Decimal("4"),
        as_public_dict=lambda: {"job_id": "job-1", "status": "ready"},
    )
    manager = SimpleNamespace(
        get=Mock(return_value=job),
        async_recover_job=AsyncMock(return_value=None),
        async_begin_confirmation=AsyncMock(return_value=job),
        async_mark_committed=AsyncMock(
            return_value={"success": True, "status": "committed"}
        ),
        queue_summary=Mock(return_value={"pending_count": 1}),
    )
    entry = SimpleNamespace(runtime_data=SimpleNamespace(identification=manager))
    call = SimpleNamespace(
        hass=SimpleNamespace(),
        data={
            "job_id": "job-1",
            ATTR_PRODUCT_NAME: "Desk test item",
            ATTR_PRODUCT_ALIASES: ("desk item",),
            ATTR_BARCODE_AMOUNT: Decimal("4"),
        },
    )
    transaction = {
        "outcome": "committed",
        "product_id": 1,
        "product_name": "Desk test item",
        "replayed": False,
    }

    with patch(
        "custom_components.grocy_stock_manager.services."
        "_async_confirm_product_transaction",
        AsyncMock(
            return_value={
                "status": "committed",
                "stock_changed": True,
                "catalogue": {"product_id": 1},
                "transaction": transaction,
            }
        ),
    ) as confirm:
        response = await _async_confirm_product_identification(entry, call)

    assert response["success"] is True
    immutable = confirm.await_args.args[1].data
    assert immutable[ATTR_OPERATION] == "consume"
    assert immutable[ATTR_AMOUNT] == Decimal("2")
    assert immutable[ATTR_BARCODE_AMOUNT] == Decimal("4")
    assert immutable[ATTR_LOCATION_ID] == 12
    assert immutable[ATTR_REQUEST_ID] == "garage:scanner:42:confirm"


async def test_undo_transaction_applies_exact_opposite_once() -> None:
    """Undo uses the same product, amount and shelf with the opposite operation."""
    lookup_result = ProductLookupResult(
        lookup_type="product_id",
        lookup_value=1,
        product=ProductDetails.from_payload(PRODUCT_DETAILS),
        stock_locations=parse_stock_locations(STOCK_LOCATIONS),
    )
    journal = AsyncMock()
    journal.async_get.return_value = {
        "result": {
            "outcome": "committed",
            "operation": "consume",
            "product_id": 1,
            "location_id": 12,
            "amount": 2,
            "source": "pantry_voice",
            "requires_reconciliation": False,
        }
    }
    resolver = SimpleNamespace(
        async_lookup_by_product_id=AsyncMock(return_value=lookup_result)
    )
    transactions = AsyncMock()
    transactions.async_execute.return_value = {
        "outcome": "committed",
        "operation": "add",
    }
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            journal=journal,
            resolver=resolver,
            transactions=transactions,
            coordinator=AsyncMock(),
        )
    )
    call = SimpleNamespace(
        hass=SimpleNamespace(async_create_task=lambda coroutine: coroutine.close()),
        data={ATTR_ORIGINAL_REQUEST_ID: "voice-consume-1"},
    )

    response = await _async_undo_transaction(entry, call)

    assert response["success"] is True
    assert response["transaction"]["undo_of"] == "voice-consume-1"
    transaction_call = transactions.async_execute.await_args
    assert transaction_call.args[:2] == ("add", lookup_result)
    assert transaction_call.kwargs["amount"] == Decimal("2")
    assert transaction_call.kwargs["location_id"] == 12
    assert journal.async_update_result.await_count == 2


async def test_undo_rejects_non_stock_transactions() -> None:
    """The undo path cannot compensate anything except add or consume."""
    journal = AsyncMock()
    journal.async_get.return_value = {
        "result": {
            "outcome": "committed",
            "operation": "merge_products",
            "product_id": 1,
            "location_id": 12,
            "amount": 1,
            "source": "migration_tool",
            "requires_reconciliation": False,
        }
    }
    transactions = AsyncMock()
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            journal=journal,
            transactions=transactions,
        )
    )
    call = SimpleNamespace(
        data={ATTR_ORIGINAL_REQUEST_ID: "migration-1"},
    )

    response = await _async_undo_transaction(entry, call)

    assert response["success"] is False
    assert response["error_code"] == "transaction_not_undoable"
    transactions.async_execute.assert_not_awaited()


def _confirmation_entry(catalogue_error: Exception) -> tuple[SimpleNamespace, Mock]:
    """Build an entry whose catalogue refuses, plus its transaction manager."""
    catalogue = AsyncMock()
    catalogue.async_confirm_product.side_effect = catalogue_error
    transactions = AsyncMock()
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            catalogue=catalogue,
            resolver=AsyncMock(),
            transactions=transactions,
            coordinator=AsyncMock(),
        )
    )
    return entry, transactions


def _confirmation_call(operation: str) -> SimpleNamespace:
    return SimpleNamespace(
        hass=SimpleNamespace(async_create_task=lambda coroutine: coroutine.close()),
        data={
            ATTR_BARCODE: "4043790",
            ATTR_PRODUCT_NAME: "Mystery item",
            ATTR_OPERATION: operation,
            ATTR_AMOUNT: Decimal("1"),
            ATTR_LOCATION_ID: 12,
            ATTR_REQUEST_ID: "scan-unknown-1",
            ATTR_SOURCE: "garage_scanner",
        },
    )


async def test_take_out_of_an_unknown_product_is_refused_before_any_write() -> None:
    """Consuming something Grocy does not know must not create an empty product."""
    entry, transactions = _confirmation_entry(
        CatalogueProductNotFoundError("Mystery item")
    )

    response = await _async_confirm_product_transaction(
        entry, _confirmation_call("consume")
    )

    assert response["success"] is False
    assert response["status"] == "rejected"
    assert response["error_code"] == "product_not_in_grocy"
    assert response["stock_changed"] is False
    assert response["requires_reconciliation"] is False
    assert response["catalogue"] is None
    assert "Mystery item" in response["message"]
    confirm = entry.runtime_data.catalogue.async_confirm_product
    assert confirm.await_args.kwargs["allow_create"] is False
    transactions.async_execute.assert_not_awaited()


async def test_put_away_of_an_unknown_product_may_still_create_it() -> None:
    """Only take-outs are barred from creating a product."""
    entry, _transactions = _confirmation_entry(
        CatalogueLocationNotFoundError("R4", ("Garage Left 1",))
    )

    with pytest.raises(ServiceValidationError):
        await _async_confirm_product_transaction(entry, _confirmation_call("add"))

    confirm = entry.runtime_data.catalogue.async_confirm_product
    assert confirm.await_args.kwargs["allow_create"] is True


async def test_direct_confirmation_still_raises_a_barcode_conflict() -> None:
    """The older single action keeps its documented validation error."""
    entry, transactions = _confirmation_entry(
        CatalogueBarcodeConflictError("Baked beans")
    )

    with pytest.raises(ServiceValidationError) as raised:
        await _async_confirm_product_transaction(entry, _confirmation_call("add"))

    assert raised.value.translation_key == "barcode_conflict"
    transactions.async_execute.assert_not_awaited()


def _queued_job() -> SimpleNamespace:
    return SimpleNamespace(
        job_id="job-1",
        status="ready",
        barcode="4043790",
        operation="add",
        amount=Decimal("1"),
        request_id="garage:scanner:7:identify",
        confirmation_request_id="garage:scanner:7:confirm",
        source="garage_scanner",
        location_id=None,
        location_name="Garage Left 3",
        quantity_unit_id=None,
        quantity_unit_name="Pack",
        confirmed_product_name="Mystery item",
        confirmed_barcode_amount=Decimal("1"),
        as_public_dict=lambda: {"job_id": "job-1", "status": "ready"},
    )


def _queued_entry(
    catalogue_error: Exception,
) -> tuple[SimpleNamespace, SimpleNamespace]:
    entry, _transactions = _confirmation_entry(catalogue_error)
    job = _queued_job()
    manager = SimpleNamespace(
        get=Mock(return_value=job),
        async_recover_job=AsyncMock(return_value=None),
        async_begin_confirmation=AsyncMock(return_value=job),
        async_return_for_review=AsyncMock(return_value=job),
        async_mark_failed=AsyncMock(return_value=job),
        queue_summary=Mock(return_value={"pending_count": 1}),
    )
    entry.runtime_data.identification = manager
    return entry, manager


def _queued_call() -> SimpleNamespace:
    return SimpleNamespace(
        hass=SimpleNamespace(async_create_task=lambda coroutine: coroutine.close()),
        data={
            "job_id": "job-1",
            ATTR_PRODUCT_NAME: "Mystery item",
            ATTR_PRODUCT_ALIASES: (),
        },
    )


async def test_queued_confirmation_returns_a_refusal_with_its_reason() -> None:
    """A clean catalogue refusal is an answer, not an unverified outcome."""
    entry, manager = _queued_entry(CatalogueBarcodeConflictError("Baked beans"))

    response = await _async_confirm_product_identification(entry, _queued_call())

    assert response["success"] is False
    assert response["status"] == "rejected"
    assert response["error_code"] == "barcode_conflict"
    assert response["stock_changed"] is False
    assert response["requires_reconciliation"] is False
    assert "Baked beans" in response["message"]
    assert response["job"] == {"job_id": "job-1", "status": "ready"}
    manager.async_return_for_review.assert_awaited_once()
    returned = manager.async_return_for_review.await_args.kwargs
    assert returned["error_code"] == "barcode_conflict"
    assert "Baked beans" in returned["message"]
    manager.async_mark_failed.assert_not_awaited()


async def test_queued_confirmation_reports_a_missing_shelf_by_name() -> None:
    """The refusal names the shelf that was asked for and the ones that exist."""
    entry, manager = _queued_entry(
        CatalogueLocationNotFoundError("Garage Left 3", ("Garage Left 1",))
    )

    response = await _async_confirm_product_identification(entry, _queued_call())

    assert response["status"] == "rejected"
    assert response["error_code"] == "catalogue_location_not_found"
    assert "Garage Left 3" in response["message"]
    assert "Garage Left 1" in response["message"]
    manager.async_return_for_review.assert_awaited_once()


async def test_queued_confirmation_still_raises_a_conflict_found_after_a_write() -> (
    None
):
    """A conflict seen while verifying a write is never reported as harmless."""
    error = CatalogueBarcodeConflictError("Baked beans")
    error.after_write = True
    entry, manager = _queued_entry(error)

    with pytest.raises(ServiceValidationError):
        await _async_confirm_product_identification(entry, _queued_call())

    returned = manager.async_return_for_review.await_args.kwargs
    assert returned["error_code"] == "confirmation_error_before_verified_commit"
