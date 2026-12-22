"""Portable contract addresses in an admitted Application requirement."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, Literal, TypedDict, get_args


CBSContractKind = Literal["capability_contract", "state_contract", "binding_definition"]
CBS_CONTRACT_KINDS = get_args(CBSContractKind)
_SELECTED_KINDS: dict[str, CBSContractKind] = {
    "capability": "capability_contract",
    "state": "state_contract",
}


class CBSContractAddress(TypedDict):
    kind: CBSContractKind
    ref: str
    version: str | None
    digest: str


def resolution_contract_addresses(resolution: Mapping[str, Any]) -> Iterator[CBSContractAddress]:
    """Translate the verified native resolution's contract references."""
    for selected in resolution["selected_contracts"]:
        kind = _SELECTED_KINDS.get(selected["kind"])
        if kind is None:
            raise ValueError("CBS resolution selected an unsupported contract kind")
        yield CBSContractAddress(
            kind=kind, ref=selected["ref"], version=selected["version"], digest=selected["digest"],
        )
    definition = resolution["binding_definition"]
    yield CBSContractAddress(kind="binding_definition", ref=definition["ref"], version=None, digest=definition["digest"])
