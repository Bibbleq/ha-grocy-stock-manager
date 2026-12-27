"""Tests for Grocy-backed, fail-closed voice product resolution."""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from custom_components.grocy_stock_manager.api import (
    GrocyCannotConnectError,
    GrocyInvalidResponseError,
    GrocyMutationOutcomeUnknownError,
)
from custom_components.grocy_stock_manager.models import (
    Location,
    ProductDetails,
    ProductLookupResult,
    QuantityUnit,
    StockLocation,
)
from custom_components.grocy_stock_manager.voice import (
    GrocyVoiceAliases,
    GrocyVoiceManager,
    GrocyVoiceResolver,
    VoiceAliasConflictError,
    VoiceCandidateNotAllowedError,
    normalise_product_phrase,
    sub_products_by_parent,
)


class FakePendingStore:
    """Exercise voice manager token semantics without HA storage fixtures."""

    def __init__(self) -> None:
        self.records = {}

    @staticmethod
    def now_timestamp() -> float:
        return 1_800_000_000.0

    async def async_put(self, token, pending) -> None:
        self.records[token] = pending

    async def async_take(self, token, product_id):
        pending = self.records.get(token)
        if pending is None or product_id not in pending.candidate_ids:
            return pending
        return self.records.pop(token)


def _product(
    product_id: int,
    name: str,
    *,
    aliases: str | None = None,
    parent: int | None = None,
    no_own_stock: bool = False,
    active: bool = True,
) -> dict[str, object]:
    return {
        "id": str(product_id),
        "name": name,
        "active": "1" if active else "0",
        "parent_product_id": str(parent) if parent is not None else None,
        "no_own_stock": "1" if no_own_stock else "0",
        "userfields": {"voice_aliases": aliases},
    }


def _lookup(
    product_id: int,
    name: str,
    *,
    stock: str = "1",
    parent: int | None = None,
    no_own_stock: bool = False,
) -> ProductLookupResult:
    location = Location(12, "Garage L1")
    amount = Decimal(stock)
    return ProductLookupResult(
        lookup_type="product_id",
        lookup_value=product_id,
        product=ProductDetails(
            id=product_id,
            name=name,
            barcodes=(),
            quantity_unit=QuantityUnit(1, "Pack", "Packs"),
            stock_total=amount,
            default_location=location,
            default_consume_location_id=None,
            parent_product_id=parent,
            no_own_stock=no_own_stock,
        ),
        stock_locations=(
            (StockLocation(12, "Garage L1", amount),) if amount > 0 else ()
        ),
    )


def test_normalise_product_phrase_handles_speech_punctuation() -> None:
    """Speech variants have one stable comparison form."""
    assert normalise_product_phrase("  Got2B's—Hair GEL! ") == "got2b s hair gel"


def test_normalise_product_phrase_strips_singular_container_words() -> None:
    """Natural voice phrasing resolves to the canonical product phrase."""
    assert normalise_product_phrase("a bottle of sherry") == "sherry"
    assert normalise_product_phrase("one can of Diet Coke") == "diet coke"
    assert normalise_product_phrase("2 bottles of sherry") == "2 bottles of sherry"


async def test_learn_alias_merges_and_verifies_in_grocy() -> None:
    """Learning preserves existing aliases and writes only the alias userfield."""
    client = AsyncMock()
    client.async_get_products.return_value = [
        _product(7, "got2b glued Styling Gel", aliases='["styling gel"]')
    ]
    client.async_get_product_userfields.side_effect = [
        {"voice_aliases": "styling gel", "owner": "Ben"},
        {"voice_aliases": "hair gel\nstyling gel", "owner": "Ben"},
    ]
    aliases = GrocyVoiceAliases(client)

    assert await aliases.async_learn("Hair gel", 7) is True
    client.async_set_product_userfield.assert_awaited_once_with(
        7,
        "voice_aliases",
        "hair gel\nstyling gel",
    )


async def test_aliases_accept_lines_commas_and_legacy_json() -> None:
    """The Grocy field is convenient to edit while old JSON remains readable."""
    client = AsyncMock()
    aliases = GrocyVoiceAliases(client)

    client.async_get_products.return_value = [
        _product(7, "Styling gel", aliases="hair gel\ngot2b gel, styling gel")
    ]
    readable = await aliases.async_list()
    assert [item["product_phrase"] for item in readable] == [
        "got2b gel",
        "hair gel",
        "styling gel",
    ]

    client.async_get_products.return_value = [
        _product(7, "Styling gel", aliases='["hair gel","styling gel"]')
    ]
    legacy = await aliases.async_list()
    assert [item["product_phrase"] for item in legacy] == [
        "hair gel",
        "styling gel",
    ]


async def test_learn_alias_rejects_reassignment() -> None:
    """The same spoken phrase can never silently point at another product."""
    client = AsyncMock()
    client.async_get_products.return_value = [
        _product(7, "Styling gel", aliases='["hair gel"]'),
        _product(8, "Shower gel"),
    ]
    aliases = GrocyVoiceAliases(client)

    with pytest.raises(VoiceAliasConflictError):
        await aliases.async_learn("Hair gel", 8)
    client.async_set_product_userfield.assert_not_awaited()


async def test_learn_alias_verification_failure_is_outcome_unknown() -> None:
    """A failed read-back never reports an alias write as safely failed."""
    client = AsyncMock()
    client.async_get_products.return_value = [_product(7, "Styling gel")]
    client.async_get_product_userfields.side_effect = [
        {"voice_aliases": None},
        GrocyCannotConnectError(),
    ]
    aliases = GrocyVoiceAliases(client)

    with pytest.raises(GrocyMutationOutcomeUnknownError):
        await aliases.async_learn("Hair gel", 7)


async def test_malformed_alias_data_fails_closed() -> None:
    """Manual corruption in Grocy never becomes a guessed product mapping."""
    client = AsyncMock()
    client.async_get_products.return_value = [
        _product(7, "Styling gel", aliases='["hair gel"')
    ]
    aliases = GrocyVoiceAliases(client)

    with pytest.raises(GrocyInvalidResponseError):
        await aliases.async_list()


async def test_unique_grocy_alias_is_authoritative() -> None:
    """A unique learned alias can resolve without asking again."""
    client = AsyncMock()
    client.async_get_products.return_value = [
        _product(7, "got2b glued Styling Gel", aliases='["hair gel"]')
    ]
    product_resolver = AsyncMock()
    product_resolver.async_lookup_by_product_id.return_value = _lookup(
        7, "got2b glued Styling Gel"
    )
    resolver = GrocyVoiceResolver(
        client,
        product_resolver,
        GrocyVoiceAliases(client),
    )

    result = await resolver.async_resolve("hair gel", operation="consume")

    assert result.status == "resolved"
    assert result.candidates[0].match_type == "learned_alias"
    assert result.candidates[0].lookup.product.id == 7


async def test_duplicate_alias_is_ambiguous_and_never_authoritative() -> None:
    """Conflicting Grocy aliases are exposed for correction, not guessed."""
    client = AsyncMock()
    client.async_get_products.return_value = [
        _product(7, "Styling gel", aliases='["gel"]'),
        _product(8, "Shower gel", aliases='["gel"]'),
    ]
    product_resolver = AsyncMock()
    product_resolver.async_lookup_by_product_id.side_effect = [
        _lookup(7, "Styling gel"),
        _lookup(8, "Shower gel"),
    ]
    resolver = GrocyVoiceResolver(
        client,
        product_resolver,
        GrocyVoiceAliases(client),
    )

    result = await resolver.async_resolve("gel", operation="consume")

    assert result.status == "ambiguous"
    assert len(result.candidates) == 2


async def test_similar_product_requires_confirmation_before_stock_write() -> None:
    """Hair gel is suggested for a branded name but cannot auto-consume."""
    client = AsyncMock()
    client.async_get_products.return_value = [
        _product(7, "got2b glued Styling Gel")
    ]
    product_resolver = AsyncMock()
    product_resolver.async_lookup_by_product_id.return_value = _lookup(
        7, "got2b glued Styling Gel"
    )
    resolver = GrocyVoiceResolver(
        client,
        product_resolver,
        GrocyVoiceAliases(client),
    )
    transactions = AsyncMock()
    manager = GrocyVoiceManager(
        resolver,
        product_resolver,
        transactions,
        GrocyVoiceAliases(client),
        FakePendingStore(),
    )

    response = await manager.async_process(
        operation="consume",
        product_phrase="hair gel",
        amount=Decimal("1"),
        request_id="voice-test-1",
        location_id=None,
        location_name=None,
        source="garage_voice",
        candidate_limit=3,
    )

    assert response["status"] == "needs_confirmation"
    assert response["stock_changed"] is False
    assert response["candidates"][0]["product_id"] == 7
    assert "confirmation_token" in response
    transactions.async_execute.assert_not_awaited()


async def test_confirmation_rejects_unoffered_product_without_using_token() -> None:
    """A bad tablet selection cannot redirect a staged transaction."""
    client = AsyncMock()
    client.async_get_products.return_value = [_product(7, "Styling Gel")]
    product_resolver = AsyncMock()
    product_resolver.async_lookup_by_product_id.return_value = _lookup(
        7, "Styling Gel"
    )
    resolver = GrocyVoiceResolver(
        client,
        product_resolver,
        GrocyVoiceAliases(client),
    )
    transactions = AsyncMock()
    manager = GrocyVoiceManager(
        resolver,
        product_resolver,
        transactions,
        GrocyVoiceAliases(client),
        FakePendingStore(),
    )
    staged = await manager.async_process(
        operation="consume",
        product_phrase="hair gel",
        amount=Decimal("1"),
        request_id="voice-test-2",
        location_id=None,
        location_name=None,
        source="garage_voice",
        candidate_limit=3,
    )

    with pytest.raises(VoiceCandidateNotAllowedError):
        await manager.async_confirm(
            confirmation_token=staged["confirmation_token"],
            product_id=999,
            learn_alias=False,
        )

    transactions.async_execute.return_value = {"outcome": "committed"}
    confirmed = await manager.async_confirm(
        confirmation_token=staged["confirmation_token"],
        product_id=7,
        learn_alias=False,
    )
    assert confirmed["status"] == "committed"
    transactions.async_execute.assert_awaited_once()


PARENT = 20
PACK_OF_TWO = 21
SINGLE = 22


def _family_resolver(
    *,
    pack_stock: str,
    single_stock: str,
    no_own_stock: bool = True,
    parent_stock: str = "0",
    parent_aliases: str | None = None,
    extra_products: tuple[dict[str, object], ...] = (),
    extra_lookups: tuple[ProductLookupResult, ...] = (),
    with_single: bool = True,
) -> tuple[GrocyVoiceResolver, AsyncMock, AsyncMock]:
    """Build a resolver over one freezer-style product family."""
    client = AsyncMock()
    products = [
        _product(
            PARENT,
            "Chicken breasts",
            aliases=parent_aliases,
            no_own_stock=no_own_stock,
        ),
        _product(PACK_OF_TWO, "Chicken breasts (pack of 2)", parent=PARENT),
    ]
    lookups = {
        PARENT: _lookup(
            PARENT,
            "Chicken breasts",
            stock=parent_stock,
            no_own_stock=no_own_stock,
        ),
        PACK_OF_TWO: _lookup(
            PACK_OF_TWO,
            "Chicken breasts (pack of 2)",
            stock=pack_stock,
            parent=PARENT,
        ),
    }
    if with_single:
        products.append(_product(SINGLE, "Chicken breasts (single)", parent=PARENT))
        lookups[SINGLE] = _lookup(
            SINGLE, "Chicken breasts (single)", stock=single_stock, parent=PARENT
        )
    products.extend(extra_products)
    lookups.update({item.product.id: item for item in extra_lookups})
    client.async_get_products.return_value = products

    product_resolver = AsyncMock()
    product_resolver.async_lookup_by_product_id.side_effect = lookups.__getitem__
    resolver = GrocyVoiceResolver(
        client,
        product_resolver,
        GrocyVoiceAliases(client),
    )
    return resolver, client, product_resolver


def _candidate_ids(result) -> list[int]:
    return [candidate.lookup.product.id for candidate in result.candidates]


def test_sub_products_by_parent_ignores_unusable_links() -> None:
    """Only links between two active, distinct products form a family."""
    products = [
        _product(1, "Chicken breasts"),
        _product(2, "Chicken breasts (pack of 2)", parent=1),
        _product(3, "Chicken breasts (single)", parent=1),
        _product(4, "Retired pack", parent=1, active=False),
        _product(5, "Self parent", parent=5),
        _product(6, "Orphan", parent=99),
        _product(7, "Retired heading", active=False),
        _product(8, "Child of retired heading", parent=7),
        {**_product(9, "Bad link"), "parent_product_id": "not-an-id"},
    ]

    assert sub_products_by_parent(products) == {1: (2, 3)}


async def test_consume_parent_resolves_to_only_stocked_sub_product() -> None:
    """Saying the family name consumes the one pack size that is in stock."""
    resolver, _client, _lookups = _family_resolver(pack_stock="3", single_stock="0")

    result = await resolver.async_resolve("chicken breasts", operation="consume")

    assert result.status == "resolved"
    assert _candidate_ids(result) == [PACK_OF_TWO]
    assert result.candidates[0].match_type == "sub_product"
    response = result.as_dict()
    assert response["candidates"][0]["parent_product_id"] == PARENT
    assert response["family"] == {
        "parent_product_id": PARENT,
        "parent_product_name": "Chicken breasts",
        "parent_stock_total": 0.0,
        "stock_total": 3.0,
        "members": [
            {
                "product_id": PACK_OF_TWO,
                "product_name": "Chicken breasts (pack of 2)",
                "quantity_unit": {"id": 1, "name": "Pack", "name_plural": "Packs"},
                "stock_total": 3.0,
                "stock_locations": [
                    {"location_id": 12, "location_name": "Garage L1", "amount": 3.0}
                ],
            },
            {
                "product_id": SINGLE,
                "product_name": "Chicken breasts (single)",
                "quantity_unit": {"id": 1, "name": "Pack", "name_plural": "Packs"},
                "stock_total": 0.0,
                "stock_locations": [],
            },
        ],
    }


async def test_consume_parent_with_two_stocked_sizes_asks_which() -> None:
    """Two stocked pack sizes are offered; the heading itself never is."""
    resolver, client, product_resolver = _family_resolver(
        pack_stock="3", single_stock="1"
    )
    transactions = AsyncMock()
    transactions.async_execute.return_value = {"outcome": "committed"}
    manager = GrocyVoiceManager(
        resolver,
        product_resolver,
        transactions,
        GrocyVoiceAliases(client),
        FakePendingStore(),
    )

    staged = await manager.async_process(
        operation="consume",
        product_phrase="chicken breasts",
        amount=Decimal("1"),
        request_id="voice-family-1",
        location_id=None,
        location_name=None,
        source="voice",
        candidate_limit=3,
    )

    assert staged["status"] == "ambiguous"
    assert staged["stock_changed"] is False
    assert [item["product_id"] for item in staged["candidates"]] == [
        PACK_OF_TWO,
        SINGLE,
    ]
    assert staged["family"]["stock_total"] == 4.0
    transactions.async_execute.assert_not_awaited()

    with pytest.raises(VoiceCandidateNotAllowedError):
        await manager.async_confirm(
            confirmation_token=staged["confirmation_token"],
            product_id=PARENT,
            learn_alias=False,
        )

    confirmed = await manager.async_confirm(
        confirmation_token=staged["confirmation_token"],
        product_id=SINGLE,
        learn_alias=False,
    )
    assert confirmed["product_id"] == SINGLE
    assert transactions.async_execute.await_args.args[1].product.id == SINGLE


async def test_consume_parent_with_nothing_stocked_offers_sub_products() -> None:
    """An empty family still names its members rather than guessing one."""
    resolver, _client, _lookups = _family_resolver(pack_stock="0", single_stock="0")

    result = await resolver.async_resolve("chicken breasts", operation="consume")

    assert result.status == "ambiguous"
    assert _candidate_ids(result) == [PACK_OF_TWO, SINGLE]
    assert result.as_dict()["family"]["stock_total"] == 0.0


async def test_add_to_parent_offers_sub_products_not_the_heading() -> None:
    """Stock is never added to a parent that has own stock disabled."""
    resolver, _client, _lookups = _family_resolver(pack_stock="3", single_stock="0")

    result = await resolver.async_resolve("chicken breasts", operation="add")

    assert result.status == "ambiguous"
    assert _candidate_ids(result) == [PACK_OF_TWO, SINGLE]


async def test_add_to_parent_with_one_sub_product_is_authoritative() -> None:
    """A heading with a single sub-product has only one place for stock."""
    resolver, _client, _lookups = _family_resolver(
        pack_stock="0", single_stock="0", with_single=False
    )

    result = await resolver.async_resolve("chicken breasts", operation="add")

    assert result.status == "resolved"
    assert _candidate_ids(result) == [PACK_OF_TWO]


async def test_parent_that_holds_own_stock_stays_a_candidate() -> None:
    """Without "Disable own stock" the parent is a real stock holder."""
    resolver, _client, _lookups = _family_resolver(
        pack_stock="0",
        single_stock="0",
        no_own_stock=False,
        parent_stock="2",
        with_single=False,
    )

    consume = await resolver.async_resolve("chicken breasts", operation="consume")
    assert consume.status == "resolved"
    assert _candidate_ids(consume) == [PARENT]
    assert consume.candidates[0].match_type == "canonical_exact"
    assert consume.as_dict()["family"]["parent_stock_total"] == 2.0

    add = await resolver.async_resolve("chicken breasts", operation="add")
    assert add.status == "ambiguous"
    assert _candidate_ids(add) == [PACK_OF_TWO, PARENT]


async def test_alias_on_parent_resolves_through_the_family() -> None:
    """A learned alias on the heading reaches the stocked sub-product."""
    resolver, _client, _lookups = _family_resolver(
        pack_stock="0", single_stock="2", parent_aliases="chicken"
    )

    result = await resolver.async_resolve("chicken", operation="consume")

    assert result.status == "resolved"
    assert _candidate_ids(result) == [SINGLE]
    assert result.family is not None


async def test_unrelated_exact_match_is_not_folded_into_a_family() -> None:
    """A same-named product outside the family keeps the match ambiguous."""
    resolver, _client, _lookups = _family_resolver(
        pack_stock="3",
        single_stock="0",
        extra_products=(_product(30, "Chicken breasts (cooked)"),),
        extra_lookups=(_lookup(30, "Chicken breasts (cooked)"),),
    )

    result = await resolver.async_resolve(
        "chicken breasts", operation="consume", candidate_limit=5
    )

    assert result.status == "ambiguous"
    assert result.family is None
    assert sorted(_candidate_ids(result)) == [PARENT, PACK_OF_TWO, SINGLE, 30]


async def test_similar_name_never_offers_a_heading_product() -> None:
    """A fuzzy match skips a parent that cannot hold stock."""
    resolver, _client, _lookups = _family_resolver(pack_stock="0", single_stock="0")

    result = await resolver.async_resolve(
        "frozen chicken breasts", operation="add", candidate_limit=5
    )

    assert result.status in {"needs_confirmation", "ambiguous"}
    assert PARENT not in _candidate_ids(result)
    assert set(_candidate_ids(result)) == {PACK_OF_TWO, SINGLE}
    assert result.family is None
