"""Fail-closed natural-language product resolution for Grocy stock."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any, Literal
from uuid import uuid4

from .api import (
    GrocyApiClient,
    GrocyApiError,
    GrocyInvalidResponseError,
    GrocyMutationOutcomeUnknownError,
)
from .const import VOICE_ALIAS_USERFIELD, VOICE_CONFIRMATION_TTL_SECONDS
from .models import ProductLookupResult
from .pending import PendingVoiceTransaction, VoiceConfirmationStore
from .resolver import GrocyProductResolver
from .transactions import GrocyTransactionManager

type VoiceOperation = Literal["add", "consume"]
type ResolutionStatus = Literal[
    "resolved", "needs_confirmation", "ambiguous", "unknown"
]

_NON_WORD = re.compile(r"[^a-z0-9]+")
_PARENTHETICAL = re.compile(r"\([^)]*\)")
_STOP_WORDS = frozenset({"a", "an", "and", "of", "the"})
_SPOKEN_CONTAINER_PREFIX = re.compile(
    r"^(?:(?:a|an|one|1)\s+)?"
    r"(?:bottle|can|tin|jar|tube|tub|roll|box|bag|packet|pack)s?\s+"
    r"(?:of\s+)?"
)
_MINIMUM_CANDIDATE_SCORE = 0.35
_AMBIGUITY_MARGIN = 0.12


class VoiceAliasConflictError(Exception):
    """Raised when a learned phrase belongs to more than one product."""


class VoiceAliasFieldMissingError(Exception):
    """Raised when Grocy has no product voice_aliases userfield."""


class VoiceConfirmationNotFoundError(Exception):
    """Raised when a confirmation token is unknown or expired."""


class VoiceCandidateNotAllowedError(Exception):
    """Raised when confirmation names a product outside the offered candidates."""


def normalise_product_phrase(value: str) -> str:
    """Return a stable comparison form for spoken product text."""
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    ascii_value = "".join(
        character
        for character in decomposed
        if not unicodedata.combining(character)
    )
    normalised = " ".join(_NON_WORD.sub(" ", ascii_value).split())
    return _SPOKEN_CONTAINER_PREFIX.sub("", normalised).strip()


def _tokens(value: str) -> frozenset[str]:
    return frozenset(
        token
        for token in normalise_product_phrase(value).split()
        if token not in _STOP_WORDS
    )


def _base_name(value: str) -> str:
    return normalise_product_phrase(_PARENTHETICAL.sub(" ", value))


def _candidate_score(phrase: str, product_name: str) -> float:
    """Rank a possible product without ever treating the score as authority."""
    normalised_name = normalise_product_phrase(product_name)
    if phrase == normalised_name:
        return 1.0
    if phrase == _base_name(product_name):
        return 0.98

    phrase_tokens = _tokens(phrase)
    name_tokens = _tokens(normalised_name)
    if not phrase_tokens or not name_tokens:
        return 0.0
    common = phrase_tokens & name_tokens
    if not common:
        return SequenceMatcher(None, phrase, normalised_name).ratio() * 0.25
    coverage = len(common) / len(phrase_tokens)
    precision = len(common) / len(name_tokens)
    sequence = SequenceMatcher(None, phrase, normalised_name).ratio()
    return (coverage * 0.55) + (precision * 0.20) + (sequence * 0.25)


def _summary(payload: Mapping[str, Any]) -> tuple[int, str] | None:
    """Return one usable active product summary."""
    try:
        product_id = int(payload.get("id"))
    except (TypeError, ValueError):
        return None
    name = payload.get("name")
    active = payload.get("active", 1)
    try:
        is_active = int(active) != 0
    except (TypeError, ValueError):
        is_active = bool(active)
    if product_id < 1 or not isinstance(name, str) or not name.strip() or not is_active:
        return None
    return product_id, name.strip()


def _parent_id(payload: Mapping[str, Any]) -> int | None:
    """Return the Grocy parent product id, ignoring an unusable link."""
    value = payload.get("parent_product_id")
    if value in (None, ""):
        return None
    try:
        parent_id = int(value)
    except (TypeError, ValueError):
        return None
    return parent_id if parent_id > 0 else None


def _no_own_stock(payload: Mapping[str, Any]) -> bool:
    """Return whether Grocy's "Disable own stock" option is set."""
    try:
        return int(payload.get("no_own_stock") or 0) != 0
    except (TypeError, ValueError):
        return False


def sub_products_by_parent(
    products: Sequence[Mapping[str, Any]],
) -> dict[int, tuple[int, ...]]:
    """Map each active parent product to its active sub-products."""
    active_ids = {
        parsed[0] for item in products if (parsed := _summary(item)) is not None
    }
    children: defaultdict[int, list[int]] = defaultdict(list)
    for item in products:
        parsed = _summary(item)
        parent_id = _parent_id(item)
        if (
            parsed is None
            or parent_id is None
            or parent_id == parsed[0]
            or parent_id not in active_ids
        ):
            continue
        children[parent_id].append(parsed[0])
    return {
        parent_id: tuple(sorted(product_ids))
        for parent_id, product_ids in sorted(children.items())
    }


def _family_parent(
    matched_ids: Collection[int],
    sub_products: Mapping[int, tuple[int, ...]],
) -> int | None:
    """Return the parent when a match names one product family and nothing else."""
    for parent_id in sorted(matched_ids):
        members = sub_products.get(parent_id)
        if members and all(
            product_id == parent_id or product_id in members
            for product_id in matched_ids
        ):
            return parent_id
    return None


def _own_stock(lookup: ProductLookupResult) -> Decimal:
    """Return the stock held by the product itself, never by its sub-products."""
    return sum((item.amount for item in lookup.stock_locations), Decimal(0))


def parse_alias_value(value: object) -> tuple[str, ...]:
    """Decode aliases from human-readable text or the legacy JSON format."""
    if value in (None, ""):
        return ()
    if not isinstance(value, str):
        raise GrocyInvalidResponseError
    stripped = value.strip()
    if not stripped:
        return ()
    if stripped.startswith("["):
        try:
            decoded = json.loads(stripped)
        except (TypeError, ValueError) as err:
            raise GrocyInvalidResponseError from err
        if not isinstance(decoded, list) or not all(
            isinstance(item, str) for item in decoded
        ):
            raise GrocyInvalidResponseError
        raw_aliases = decoded
    else:
        raw_aliases = re.split(r"[\r\n,]+", stripped)
    aliases = {
        normalised
        for item in raw_aliases
        if (normalised := normalise_product_phrase(item))
    }
    return tuple(sorted(aliases))


def _serialise_aliases(aliases: set[str]) -> str:
    """Store one normalised alias per line for easy Grocy UI editing."""
    return "\n".join(sorted(aliases))


def _product_aliases(product: Mapping[str, Any]) -> tuple[str, ...]:
    fields = product.get("userfields")
    if fields is None:
        return ()
    if not isinstance(fields, Mapping):
        raise GrocyInvalidResponseError
    return parse_alias_value(fields.get(VOICE_ALIAS_USERFIELD))


class GrocyVoiceAliases:
    """Read, merge, write, and verify product aliases stored in Grocy."""

    def __init__(self, client: GrocyApiClient) -> None:
        self._client = client
        self._lock = asyncio.Lock()

    @staticmethod
    def _field_is_configured(products: Sequence[Mapping[str, Any]]) -> bool:
        return any(
            isinstance(product.get("userfields"), Mapping)
            and VOICE_ALIAS_USERFIELD in product["userfields"]
            for product in products
        )

    @staticmethod
    def _index(
        products: Sequence[Mapping[str, Any]],
    ) -> dict[str, frozenset[int]]:
        index: defaultdict[str, set[int]] = defaultdict(set)
        for product in products:
            parsed = _summary(product)
            if parsed is None:
                continue
            product_id, _name = parsed
            for alias in _product_aliases(product):
                index[alias].add(product_id)
        return {
            phrase: frozenset(product_ids)
            for phrase, product_ids in sorted(index.items())
        }

    async def async_index(
        self,
        products: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, frozenset[int]]:
        """Return every normalised alias and all products claiming it."""
        if products is None:
            products = await self._client.async_get_products()
        return self._index(products)

    async def async_learn(self, phrase: str, product_id: int) -> bool:
        """Add an alias to one product, rejecting reassignment and verifying it."""
        normalised = normalise_product_phrase(phrase)
        if not normalised:
            raise GrocyInvalidResponseError
        async with self._lock:
            products = await self._client.async_get_products()
            if not self._field_is_configured(products):
                raise VoiceAliasFieldMissingError
            product_ids = {
                parsed[0]
                for product in products
                if (parsed := _summary(product)) is not None
            }
            if product_id not in product_ids:
                raise GrocyInvalidResponseError
            existing_ids = self._index(products).get(normalised, frozenset())
            if existing_ids - {product_id}:
                raise VoiceAliasConflictError(normalised)
            if existing_ids == {product_id}:
                return False

            fields = await self._client.async_get_product_userfields(product_id)
            aliases = set(parse_alias_value(fields.get(VOICE_ALIAS_USERFIELD)))
            aliases.add(normalised)
            value = _serialise_aliases(aliases)
            write_error: GrocyMutationOutcomeUnknownError | None = None
            try:
                await self._client.async_set_product_userfield(
                    product_id,
                    VOICE_ALIAS_USERFIELD,
                    value,
                )
            except GrocyMutationOutcomeUnknownError as err:
                write_error = err

            try:
                verified = await self._client.async_get_product_userfields(
                    product_id
                )
            except GrocyApiError as err:
                if write_error is not None:
                    raise write_error from err
                raise GrocyMutationOutcomeUnknownError from err
            if normalised not in parse_alias_value(
                verified.get(VOICE_ALIAS_USERFIELD)
            ):
                if write_error is not None:
                    raise write_error
                raise GrocyMutationOutcomeUnknownError
            return True

    async def async_remove(self, phrase: str) -> bool:
        """Remove an alias from its unique product and verify the change."""
        normalised = normalise_product_phrase(phrase)
        async with self._lock:
            products = await self._client.async_get_products()
            if not self._field_is_configured(products):
                raise VoiceAliasFieldMissingError
            product_ids = self._index(products).get(normalised, frozenset())
            if not product_ids:
                return False
            if len(product_ids) != 1:
                raise VoiceAliasConflictError(normalised)
            product_id = next(iter(product_ids))
            fields = await self._client.async_get_product_userfields(product_id)
            aliases = set(parse_alias_value(fields.get(VOICE_ALIAS_USERFIELD)))
            aliases.discard(normalised)
            value = _serialise_aliases(aliases)
            write_error: GrocyMutationOutcomeUnknownError | None = None
            try:
                await self._client.async_set_product_userfield(
                    product_id,
                    VOICE_ALIAS_USERFIELD,
                    value,
                )
            except GrocyMutationOutcomeUnknownError as err:
                write_error = err

            try:
                verified = await self._client.async_get_product_userfields(
                    product_id
                )
            except GrocyApiError as err:
                if write_error is not None:
                    raise write_error from err
                raise GrocyMutationOutcomeUnknownError from err
            if normalised in parse_alias_value(verified.get(VOICE_ALIAS_USERFIELD)):
                if write_error is not None:
                    raise write_error
                raise GrocyMutationOutcomeUnknownError
            return True

    async def async_list(self) -> list[dict[str, Any]]:
        """Return aliases with conflict information and canonical product names."""
        products = await self._client.async_get_products()
        names = {
            parsed[0]: parsed[1]
            for product in products
            if (parsed := _summary(product)) is not None
        }
        return [
            {
                "product_phrase": phrase,
                "products": [
                    {"product_id": product_id, "product_name": names[product_id]}
                    for product_id in sorted(product_ids)
                    if product_id in names
                ],
                "conflict": len(product_ids) != 1,
            }
            for phrase, product_ids in self._index(products).items()
        ]


@dataclass(frozen=True, slots=True)
class VoiceProductCandidate:
    """One ranked product, enriched with authoritative current stock."""

    lookup: ProductLookupResult
    score: float
    match_type: str

    def as_dict(self) -> dict[str, Any]:
        product = self.lookup.product
        return {
            "product_id": product.id,
            "product_name": product.name,
            "score": round(self.score, 3),
            "match_type": self.match_type,
            "parent_product_id": product.parent_product_id,
            "quantity_unit": product.quantity_unit.as_dict(),
            "stock_total": float(product.stock_total),
            "stock_locations": [
                location.as_dict() for location in self.lookup.stock_locations
            ],
            "default_location": (
                product.default_location.as_dict()
                if product.default_location is not None
                else None
            ),
        }


@dataclass(frozen=True, slots=True)
class VoiceProductFamily:
    """A Grocy parent product and its sub-products with their own stock."""

    parent: ProductLookupResult
    members: tuple[ProductLookupResult, ...]

    def as_dict(self) -> dict[str, Any]:
        parent_stock = _own_stock(self.parent)
        return {
            "parent_product_id": self.parent.product.id,
            "parent_product_name": self.parent.product.name,
            "parent_stock_total": float(parent_stock),
            "stock_total": float(
                sum((_own_stock(member) for member in self.members), parent_stock)
            ),
            "members": [
                {
                    "product_id": member.product.id,
                    "product_name": member.product.name,
                    "quantity_unit": member.product.quantity_unit.as_dict(),
                    "stock_total": float(_own_stock(member)),
                    "stock_locations": [
                        location.as_dict() for location in member.stock_locations
                    ],
                }
                for member in self.members
            ],
        }


@dataclass(frozen=True, slots=True)
class VoiceResolution:
    """A fail-closed product phrase resolution result."""

    status: ResolutionStatus
    phrase: str
    normalised_phrase: str
    operation: VoiceOperation
    candidates: tuple[VoiceProductCandidate, ...]
    family: VoiceProductFamily | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "response_version": 1,
            "success": self.status == "resolved",
            "status": self.status,
            "product_phrase": self.phrase,
            "normalised_phrase": self.normalised_phrase,
            "operation": self.operation,
            "candidates": [candidate.as_dict() for candidate in self.candidates],
            "family": self.family.as_dict() if self.family is not None else None,
        }


class GrocyVoiceResolver:
    """Resolve spoken text against live Grocy products and Grocy aliases."""

    def __init__(
        self,
        client: GrocyApiClient,
        resolver: GrocyProductResolver,
        aliases: GrocyVoiceAliases,
    ) -> None:
        self._client = client
        self._resolver = resolver
        self._aliases = aliases

    async def _async_candidate(
        self,
        product_id: int,
        score: float,
        match_type: str,
    ) -> VoiceProductCandidate:
        lookup = await self._resolver.async_lookup_by_product_id(product_id)
        return VoiceProductCandidate(lookup, score, match_type)

    async def _async_candidates(
        self,
        candidates: Sequence[tuple[int, float, str]],
    ) -> tuple[VoiceProductCandidate, ...]:
        return tuple(
            await asyncio.gather(
                *(
                    self._async_candidate(product_id, score, match_type)
                    for product_id, score, match_type in candidates
                )
            )
        )

    async def _async_resolve_family(
        self,
        parent_id: int,
        sub_product_ids: Sequence[int],
        *,
        phrase: str,
        normalised: str,
        operation: VoiceOperation,
        candidate_limit: int,
        match_type: str,
    ) -> VoiceResolution:
        """Resolve a phrase that names a parent product to one concrete product.

        Stock is only ever changed on the product that physically holds it, so a
        family resolves authoritatively only when exactly one member can take
        the transaction. Otherwise every eligible member is offered.
        """
        parent, *members = await asyncio.gather(
            self._resolver.async_lookup_by_product_id(parent_id),
            *(
                self._resolver.async_lookup_by_product_id(product_id)
                for product_id in sub_product_ids
            ),
        )
        members.sort(key=lambda item: (item.product.name.casefold(), item.product.id))
        family = VoiceProductFamily(parent, tuple(members))

        eligible = list(members)
        if not parent.product.no_own_stock:
            eligible.append(parent)
        if operation == "consume":
            stocked = [item for item in (*members, parent) if _own_stock(item) > 0]
            if stocked:
                eligible = stocked

        status: ResolutionStatus = "resolved" if len(eligible) == 1 else "ambiguous"
        candidates = tuple(
            VoiceProductCandidate(
                item,
                1.0,
                match_type if item.product.id == parent_id else "sub_product",
            )
            for item in eligible[:candidate_limit]
        )
        return VoiceResolution(
            status, phrase, normalised, operation, candidates, family
        )

    async def async_resolve(
        self,
        phrase: str,
        *,
        operation: VoiceOperation,
        candidate_limit: int = 3,
    ) -> VoiceResolution:
        """Resolve a phrase; only exact canonical or unique aliases are authority."""
        phrase = phrase.strip()
        normalised = normalise_product_phrase(phrase)
        products_payload = await self._client.async_get_products()
        products = [
            parsed
            for item in products_payload
            if (parsed := _summary(item)) is not None
        ]
        if not products:
            return VoiceResolution("unknown", phrase, normalised, operation, ())
        sub_products = sub_products_by_parent(products_payload)

        alias_ids = (await self._aliases.async_index(products_payload)).get(
            normalised, frozenset()
        )
        if alias_ids:
            parent_id = _family_parent(alias_ids, sub_products)
            if parent_id is not None:
                return await self._async_resolve_family(
                    parent_id,
                    sub_products[parent_id],
                    phrase=phrase,
                    normalised=normalised,
                    operation=operation,
                    candidate_limit=candidate_limit,
                    match_type="learned_alias",
                )
            candidates = await self._async_candidates(
                [
                    (product_id, 1.0, "learned_alias")
                    for product_id in sorted(alias_ids)[:candidate_limit]
                ]
            )
            status: ResolutionStatus = (
                "resolved" if len(alias_ids) == 1 else "ambiguous"
            )
            return VoiceResolution(status, phrase, normalised, operation, candidates)

        exact = [
            item
            for item in products
            if normalised
            in {normalise_product_phrase(item[1]), _base_name(item[1])}
        ]
        if exact:
            parent_id = _family_parent(
                [product_id for product_id, _name in exact], sub_products
            )
            if parent_id is not None:
                return await self._async_resolve_family(
                    parent_id,
                    sub_products[parent_id],
                    phrase=phrase,
                    normalised=normalised,
                    operation=operation,
                    candidate_limit=candidate_limit,
                    match_type="canonical_exact",
                )
            candidates = await self._async_candidates(
                [
                    (
                        product_id,
                        _candidate_score(normalised, name),
                        "canonical_exact",
                    )
                    for product_id, name in exact[:candidate_limit]
                ]
            )
            status = "resolved" if len(exact) == 1 else "ambiguous"
            return VoiceResolution(status, phrase, normalised, operation, candidates)

        # A parent with "Disable own stock" set is a heading, not a stock holder,
        # so a similar name must never offer it as a transaction target.
        headings = {
            parsed[0]
            for item in products_payload
            if (parsed := _summary(item)) is not None
            and parsed[0] in sub_products
            and _no_own_stock(item)
        }
        ranked = sorted(
            (
                (_candidate_score(normalised, name), product_id, name)
                for product_id, name in products
                if product_id not in headings
            ),
            key=lambda item: (-item[0], item[2].casefold(), item[1]),
        )
        shortlisted = [
            item
            for item in ranked[: max(candidate_limit * 2, candidate_limit)]
            if item[0] >= _MINIMUM_CANDIDATE_SCORE
        ]
        if not shortlisted:
            return VoiceResolution("unknown", phrase, normalised, operation, ())

        enriched = list(
            await self._async_candidates(
                [
                    (product_id, score, "name_similarity")
                    for score, product_id, _name in shortlisted
                ]
            )
        )
        if operation == "consume":
            stocked = [
                candidate
                for candidate in enriched
                if candidate.lookup.product.stock_total > 0
            ]
            if stocked:
                enriched = stocked
        enriched.sort(
            key=lambda item: (
                -item.score,
                item.lookup.product.name.casefold(),
                item.lookup.product.id,
            )
        )
        candidates = tuple(enriched[:candidate_limit])
        if not candidates:
            return VoiceResolution("unknown", phrase, normalised, operation, ())
        if len(candidates) == 1:
            status = "needs_confirmation"
        else:
            margin = candidates[0].score - candidates[1].score
            status = (
                "needs_confirmation" if margin >= _AMBIGUITY_MARGIN else "ambiguous"
            )
        return VoiceResolution(status, phrase, normalised, operation, candidates)


class GrocyVoiceManager:
    """Orchestrate resolution, guarded writes, and explicit confirmations."""

    def __init__(
        self,
        resolver: GrocyVoiceResolver,
        product_resolver: GrocyProductResolver,
        transactions: GrocyTransactionManager,
        aliases: GrocyVoiceAliases,
        pending: VoiceConfirmationStore,
    ) -> None:
        self._resolver = resolver
        self._product_resolver = product_resolver
        self._transactions = transactions
        self._aliases = aliases
        self._pending = pending

    async def async_process(
        self,
        *,
        operation: VoiceOperation,
        product_phrase: str,
        amount: Decimal,
        request_id: str,
        location_id: int | None,
        location_name: str | None,
        source: str,
        candidate_limit: int,
    ) -> dict[str, Any]:
        """Commit only authoritative matches; stage every uncertain match."""
        resolution = await self._resolver.async_resolve(
            product_phrase,
            operation=operation,
            candidate_limit=candidate_limit,
        )
        if resolution.status == "resolved":
            transaction = await self._transactions.async_execute(
                operation,
                resolution.candidates[0].lookup,
                amount=amount,
                request_id=request_id,
                location_id=location_id,
                location_name=location_name,
                source=source,
            )
            return {
                **resolution.as_dict(),
                "success": True,
                "status": "committed",
                "stock_changed": transaction.get("outcome") == "committed",
                "transaction": transaction,
            }

        response = resolution.as_dict()
        response["stock_changed"] = False
        if resolution.candidates:
            token = uuid4().hex
            pending = PendingVoiceTransaction(
                created_at=self._pending.now_timestamp(),
                operation=operation,
                product_phrase=product_phrase.strip(),
                amount=amount,
                request_id=request_id,
                location_id=location_id,
                location_name=location_name,
                source=source,
                candidate_ids=frozenset(
                    candidate.lookup.product.id for candidate in resolution.candidates
                ),
            )
            await self._pending.async_put(token, pending)
            response["confirmation_token"] = token
            response["confirmation_expires_in"] = VOICE_CONFIRMATION_TTL_SECONDS
        return response

    async def async_confirm(
        self,
        *,
        confirmation_token: str,
        product_id: int,
        learn_alias: bool,
    ) -> dict[str, Any]:
        """Confirm one offered product, optionally learn it, then transact."""
        pending = await self._pending.async_take(confirmation_token, product_id)
        if pending is None:
            raise VoiceConfirmationNotFoundError
        if product_id not in pending.candidate_ids:
            raise VoiceCandidateNotAllowedError

        lookup = await self._product_resolver.async_lookup_by_product_id(product_id)
        alias_learned = False
        if learn_alias:
            alias_learned = await self._aliases.async_learn(
                pending.product_phrase,
                product_id,
            )
        transaction = await self._transactions.async_execute(
            pending.operation,
            lookup,
            amount=pending.amount,
            request_id=pending.request_id,
            location_id=pending.location_id,
            location_name=pending.location_name,
            source=pending.source,
        )
        return {
            "response_version": 1,
            "success": True,
            "status": "committed",
            "stock_changed": transaction.get("outcome") == "committed",
            "product_phrase": pending.product_phrase,
            "product_id": lookup.product.id,
            "product_name": lookup.product.name,
            "alias_learned": alias_learned,
            "transaction": transaction,
        }
