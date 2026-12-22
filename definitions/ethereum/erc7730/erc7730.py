"""ERC-7730 descriptor parser.

Reads calldata descriptors from the clear-signing registry and produces the
`erc20_display_formats` records of `definitions-latest.json`, which later
serialize into the firmware's `EthereumDisplayFormatInfo` protobuf.

Pipeline, one registry JSON file at a time::

    load_display_formats(path)
      load_descriptor()             resolve `includes` into one plain dict
      build_display_formats()       for each function signature in the file:
        _build_one_format()
          parse_signature()           (erc7730 library)
          build_abi_value()           Solidity type -> ABI type tree  [section 1]
          _build_path_field() /       one proto field per displayed
          _build_non_path_field()     descriptor field                [section 4]
            path_to_dict()            ERC-7730 path -> proto path     [section 2]
      then one output record per (signature x deployment)             [section 5]

A descriptor field the firmware cannot faithfully render has one of two
outcomes, and the distinction runs through the whole module:

  * DROP -- `UnsupportedFeature(feature, detail)` is raised and the whole
    display format (that one signature) is dropped: we never emit a format
    with a field silently missing. Other signatures in the same file still go
    through. Drops are collected into the caller's `unsupported` list, keyed
    by a stable feature tag for the log.

  * ADJUST -- the field is kept, but deliberately bent into something the
    firmware can render: a formatter override, an ABI leaf retype, a constant
    materialized as a literal string. Every bend is collected into the
    caller's `adjustments` list so it is visible in `definitions-latest.log`;
    nothing is changed silently.

Everything here is dict-level walking. The registry still uses an older /
looser v2 schema that the `erc7730` library's strict Pydantic model rejects
(`legalName` missing, `visible` extra, `abi` missing, ...), so we only borrow
the library's signature/path parsing, not its descriptor model.
"""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from typing import Any

from erc7730.common.abi import compute_signature, parse_signature, signature_to_selector
from erc7730.common.json import read_json_with_includes
from erc7730.model.abi import Component, Function
from erc7730.model.paths import (
    Array,
    ArrayElement,
    ArraySlice,
    DataPath,
    DescriptorPath,
)
from erc7730.model.paths import Field as PathField
from erc7730.model.paths.path_parser import to_path

from ..types import (
    ABITuple,
    ABIValue,
    ERC20DisplayFormat,
    ERC7730Field,
    ERC7730Path,
    PathStep,
)

LOG = logging.getLogger(__name__)

ERC20_APPROVE_SELECTOR = "0x095ea7b3"


class UnsupportedFeature(Exception):
    """A *displayed* field uses a feature we can't faithfully represent.

    Raising this drops the display format being built (the DROP outcome in the
    module docstring). `feature` is a stable tag the log aggregates on;
    `detail` is the human-readable specifics.
    """

    def __init__(self, feature: str, detail: str):
        self.feature = feature
        self.detail = detail
        super().__init__(f"{feature}: {detail}")


# =====================================================================
# 1. Solidity types -> ABI type trees
#
# A function signature's parameter types become a list of ABIValue dicts
# (`parameter_definitions`), the exact mirror of the firmware's
# EthereumABIValueInfo proto: {"atomic": <enum>}, {"dynamic": <enum>},
# {"tuple": {...}} or {"array": <ABIValue>} nested per array dimension.
# The firmware walks this tree to decode raw calldata.
#
# The tree may be arbitrarily nested; the firmware's decoder recurses over
# whatever shape it is handed and bounds it with two counters rather than with
# shape rules, so this section mirrors those two counters and nothing else.
# =====================================================================


# Mirror core/src/apps/ethereum/clear_signing.py.
_MAX_ABI_NESTING = 8  # total tree depth, the root parameter sitting at 0
_MAX_NESTED_ARRAYS = 2  # array levels on any one root-to-leaf path


_ABI_TYPE_MAP: dict[str, tuple[bool, str]] = {
    # Solidity base type -> (is dynamically sized, EthereumABIType member)
    # Mirrors exactly what the firmware's `_get_parser` accepts; a type
    # missing here (e.g. other intN widths) is a firmware gap, not ours.
    "address": (False, "ABI_ADDRESS"),
    "bool": (False, "ABI_BOOL"),
    "bytes": (True, "ABI_BYTES"),
    "bytes4": (False, "ABI_BYTES4"),
    "bytes8": (False, "ABI_BYTES8"),
    "bytes16": (False, "ABI_BYTES16"),
    "bytes20": (False, "ABI_BYTES20"),
    "bytes32": (False, "ABI_BYTES32"),
    "int24": (False, "ABI_INT24"),
    "int32": (False, "ABI_INT32"),
    "int64": (False, "ABI_INT64"),
    "int128": (False, "ABI_INT128"),
    "int160": (False, "ABI_INT160"),
    "int256": (False, "ABI_INT256"),
    "string": (True, "ABI_STRING"),
    "uint8": (False, "ABI_UINT8"),
    "uint16": (False, "ABI_UINT16"),
    "uint24": (False, "ABI_UINT24"),
    "uint32": (False, "ABI_UINT32"),
    "uint40": (False, "ABI_UINT40"),
    "uint48": (False, "ABI_UINT48"),
    "uint64": (False, "ABI_UINT64"),
    "uint72": (False, "ABI_UINT72"),
    "uint96": (False, "ABI_UINT96"),
    "uint112": (False, "ABI_UINT112"),
    "uint120": (False, "ABI_UINT120"),
    "uint128": (False, "ABI_UINT128"),
    "uint160": (False, "ABI_UINT160"),
    "uint216": (False, "ABI_UINT216"),
    "uint248": (False, "ABI_UINT248"),
    "uint256": (False, "ABI_UINT256"),
}


def _split_array_suffix(type_str: str) -> tuple[str, int]:
    """Strip trailing `[]` pairs from a Solidity type. Returns (base, depth).

    Fixed-size arrays (`[N]`) cannot be represented in our ABI value model
    (the proto carries no element count), so any fixed dimension raises.
    """
    original = type_str
    depth = 0
    while type_str.endswith("[]"):
        type_str = type_str[:-2]
        depth += 1
    # Any remaining `[` is a fixed-size dimension, e.g. `uint256[2]`,
    # `uint256[2][]`, or `uint256[][2]`.
    if "[" in type_str:
        raise UnsupportedFeature(
            "fixed-size-array",
            f"{original} (fixed-size arrays are not supported)",
        )
    return type_str, depth


def _abi_value_is_dynamic(v: ABIValue) -> bool:
    if "array" in v or "dynamic" in v:
        return True
    if "tuple" in v:
        return any(_abi_value_is_dynamic(f) for f in v["tuple"]["fields"])
    return False


def build_abi_value(c: Component, depth: int = 0, arrays: int = 0) -> ABIValue:
    """Turn one signature parameter into its ABIValue tree.


    One `Component` can be several proto nodes: `uint256[][]` is
    array -> array -> atomic. So the base node sits `array_depth` levels below
    this component and carries that many more array levels. Both counters only
    ever grow along that chain and an `Array` always recurses into its element,
    so checking the base node alone covers every node the component adds.
    """
    base_type, array_depth = _split_array_suffix(c.type)

    # Ahead of the caps, so that a type the firmware's `_get_parser` grew and
    # `_ABI_TYPE_MAP` did not still surfaces as `unrepresentable-params` — the
    # signal that the two have drifted — rather than being masked by a cap.
    if base_type != "tuple" and base_type not in _ABI_TYPE_MAP:
        raise ValueError(f"unknown ABI type: {c.type}")

    inner_depth = depth + array_depth
    inner_arrays = arrays + array_depth
    if inner_arrays > _MAX_NESTED_ARRAYS:
        raise UnsupportedFeature(
            "array-nesting-too-deep",
            f"{c.type} (at most {_MAX_NESTED_ARRAYS} array levels on one path)",
        )
    if inner_depth > _MAX_ABI_NESTING:
        raise UnsupportedFeature(
            "abi-nesting-too-deep",
            f"{c.type} (ABI tree deeper than {_MAX_ABI_NESTING})",
        )

    base: ABIValue
    if base_type == "tuple":
        sub_components = c.components or []
        if not sub_components:
            # The firmware rejects a zero-field tuple, and for a reason worth
            # keeping: a static tuple whose head_size is 0 sitting inside an
            # array defeats the `array_length * head_size` bounds pre-check,
            # letting an attacker-controlled length word drive the parse loop.
            raise UnsupportedFeature("empty-tuple", f"{c.type} (tuple with no fields)")
        fields = [
            build_abi_value(sub, inner_depth + 1, inner_arrays)
            for sub in sub_components
        ]
        tup: ABITuple = {
            "fields": fields,
            "is_dynamic": any(_abi_value_is_dynamic(f) for f in fields),
        }
        base = {"tuple": tup}
    else:
        is_dynamic, enum_name = _ABI_TYPE_MAP[base_type]
        base = {"dynamic": enum_name} if is_dynamic else {"atomic": enum_name}

    wrapped: ABIValue = base
    for _ in range(array_depth):
        wrapped = {"array": wrapped}
    return wrapped


# =====================================================================
# 2. ERC-7730 paths -> proto paths
#
# A descriptor field points at the value it displays with a path string:
#   "params.amountIn"  into calldata (relative to the signature's inputs),
#   "@.value"          a transaction-container field,
#   "$.metadata.…"     a descriptor-internal reference (handled in section 3).
# We turn a calldata path into a list of steps (proto EthereumERC7730PathStep)
# into the ABI type tree of section 1: `field` (a parameter or tuple member),
# `index` (an array element), `each` (`.[]`, at most one per path) or a byte
# slice. The firmware walks the decoded values with the same steps; after an
# `each` it walks the rest of the path on every element. Alongside the proto
# path we return the *kind* of leaf the path lands on, so section 4 can check
# it against the field's formatter.
#
# A path may end in a byte slice (`token.[-20:]`, `goodUntil.[-4:]`): the
# firmware views the sliced word as 32 big-endian bytes and takes the slice
# (`_word_bytes` in clear_signing.py). Descriptors use this to unpack values
# crammed into one word — e.g. 1inch's `Address` type, a uint256 whose low
# 20 bytes are an address.
# =====================================================================


# Leaf-value kinds used for formatter <-> type compatibility checks.
KIND_ADDRESS = "address"
KIND_NUMERIC = "numeric"  # any uint* / int* — decodes to an int on-device
KIND_BYTES = "bytes"  # bool / bytesN / bytes / string — only `raw` renders these
KIND_OTHER = "other"  # un-indexed array, tuple, or unknown — not one field's value

# Container paths are always exactly `@.<field>`, so they're matched here
# verbatim rather than via `to_path`: the `erc7730` library's grammar only
# knows from/to/value and rejects the spec's `@.chainId`.
# Value: (proto EthereumERC7730ContainerPath, leaf kind).
_CONTAINER_MAP = {
    "@.value": ("VALUE", KIND_NUMERIC),  # native amount (wei)
    "@.from": ("FROM", KIND_ADDRESS),
    "@.to": ("TO", KIND_ADDRESS),
    "@.chainId": ("CHAIN_ID", KIND_NUMERIC),
}

# Mirror core/src/apps/ethereum/clear_signing.py: `.[]` steps in one path.
# Two would display a list of lists, which nothing needs.
_MAX_EACH_STEPS = 1


def _classify_kind(base_type: str, array_depth: int) -> str:
    """Classify a resolved leaf Solidity type into a formatter-compat kind."""
    if array_depth > 0:
        # Still an array (e.g. an un-indexed `uint256[]`): no scalar formatter
        # renders it (a `.[]` iteration peels the dimension first).
        return KIND_OTHER
    if base_type == "address":
        return KIND_ADDRESS
    if base_type.startswith("uint") or base_type.startswith("int"):
        return KIND_NUMERIC
    if base_type == "bool" or base_type == "string" or base_type.startswith("bytes"):
        # A scalar bool / bytesN / bytes / string leaf — the firmware's
        # RawFormatter renders these (bytes as hex, bool as text, string
        # as-is), but no other formatter does.
        return KIND_BYTES
    # tuple / unknown — not representable as a single rendered value.
    return KIND_OTHER


def _nominal_slice_length(start: int | None, end: int | None) -> int | None:
    """Byte length a `[start:end]` slice selects, when statically known.

    `[-20:]` is 20 bytes, `[:1]`/`[0:1]` is 1, `[0:20]` is 20. Mixed-sign
    bounds (`[-20:32]`) depend on the runtime value's length -> None.
    """
    if end is None:
        return -start if (start is not None and start < 0) else None
    s = start or 0
    if (s >= 0) == (end >= 0):
        n = end - s
        return n if n > 0 else None
    return None


def _path_slice(path: ERC7730Path) -> tuple[int | None, int | None] | None:
    """The trailing byte slice `(start, end)` of a data path, or None."""
    steps = path.get("steps")
    if not steps:
        return None
    last = steps[-1]
    if "slice_start" not in last and "slice_end" not in last:
        return None
    return last.get("slice_start"), last.get("slice_end")


def _has_each(path: ERC7730Path) -> bool:
    """Whether a data path iterates an array (has a `.[]` step)."""
    return any("each" in s for s in path.get("steps", ()))


def path_to_dict(path_str: str, inputs: list[Component]) -> tuple[ERC7730Path, str]:
    """Convert an ERC-7730 path string to `(proto path, leaf kind)`.

    One `.[]` per path is supported, anywhere in it: the firmware walks the
    rest of the path on each element and formats every value it reaches, so
    the returned kind is the per-element kind (`amounts.[]` over `uint256[]`
    is numeric, `swaps.[].t` over `(address t, …)[]` is an address).

    A trailing byte slice on a scalar leaf is supported (see the section
    comment): it is the path's last step and the sliced value is bytes
    on-device. The returned kind is KIND_ADDRESS when the slice statically
    selects 20 bytes (`token.[-20:]` — the packed address pattern), else
    KIND_BYTES.

    Every unsupported path raises `UnsupportedFeature` with a distinct feature
    tag, so the drop reason is visible in the log:
      * `descriptor-path` — `$.…` paths (callers resolve constants *before*
        calling; one reaching this function is not a constants lookup we handle)
      * `nested-each-path` — more than one `.[]` (`xs.[].ys.[]`), which would
        display a 2D list
      * `array-slice-path` — a slice we can't represent: applied to an array
        or tuple rather than a scalar word, or with out-of-range bounds
      * `non-trailing-slice` — path elements after a slice (the proto carries
        exactly one trailing slice)
      * `iteration-over-non-array` — a `.[]` applied to a non-array leaf
      * `unknown-path-segment` — a name not present in the ABI signature, or
        a name applied to a value that is not a tuple
      * `unparseable-path` — the path string didn't parse at all
      * `unsupported-container-path` — anything under `@.` other than
        `value` / `from` / `to` / `chainId` (transaction-level,
        security-relevant fields)
      * `fixed-size-array` (via `_split_array_suffix`)
    """
    stripped = path_str.strip()
    if stripped.startswith("@"):
        if stripped not in _CONTAINER_MAP:
            raise UnsupportedFeature(
                "unsupported-container-path",
                f"{path_str} (only {' / '.join(_CONTAINER_MAP)} are supported)",
            )
        container, kind = _CONTAINER_MAP[stripped]
        return {"container_path": container}, kind

    try:
        parsed = to_path(path_str)
    except Exception as e:
        raise UnsupportedFeature("unparseable-path", f"{path_str}: {e}") from e

    if isinstance(parsed, DescriptorPath):
        raise UnsupportedFeature("descriptor-path", path_str)

    if not isinstance(parsed, DataPath):
        raise UnsupportedFeature("unparseable-path", f"{path_str}: not a data path")

    # Walk the signature's components along the path, translating each name to
    # its positional index and tracking the Solidity type of the current leaf.
    steps: list[PathStep] = []
    current = inputs
    leaf_base: str | None = None
    leaf_array_depth = 0
    each_steps = 0
    slice_bounds: tuple[int | None, int | None] | None = None
    for element in parsed.elements:
        if slice_bounds is not None:
            # The proto carries exactly one slice, applied after all indices —
            # so a slice must be the path's final element.
            raise UnsupportedFeature("non-trailing-slice", path_str)
        if isinstance(element, PathField):
            if leaf_base is not None and (leaf_base != "tuple" or leaf_array_depth):
                # Only a tuple has members; `current` would still list the
                # enclosing tuple's (`amounts.[].x` over `uint256[]`).
                raise UnsupportedFeature(
                    "unknown-path-segment",
                    f"{path_str} (segment {element.identifier!r} of a non-tuple)",
                )
            name_to_idx = {p.name: i for i, p in enumerate(current) if p.name}
            if element.identifier not in name_to_idx:
                raise UnsupportedFeature(
                    "unknown-path-segment",
                    f"{path_str} (segment {element.identifier!r})",
                )
            i = name_to_idx[element.identifier]
            steps.append({"field": i})
            sub_component = current[i]
            leaf_base, leaf_array_depth = _split_array_suffix(sub_component.type)
            if sub_component.components:
                current = sub_component.components
        elif isinstance(element, ArrayElement):
            if not -(2**31) <= element.index < 2**31:  # proto field is sint32
                raise UnsupportedFeature(
                    "unparseable-path",
                    f"{path_str} (index {element.index} out of sint32 range)",
                )
            steps.append({"index": element.index})
            if leaf_array_depth > 0:
                leaf_array_depth -= 1  # indexing peels one array dimension
        elif isinstance(element, Array):
            # `.[]` peels one dimension like an index: the rest of the path
            # (if any) walks into each element. A leaf that is *still* an
            # array afterwards (`uint256[][]`) classifies as KIND_OTHER.
            if leaf_array_depth <= 0:
                raise UnsupportedFeature("iteration-over-non-array", path_str)
            each_steps += 1
            if each_steps > _MAX_EACH_STEPS:
                raise UnsupportedFeature(
                    "nested-each-path",
                    f"{path_str} (at most {_MAX_EACH_STEPS} `.[]` per path)",
                )
            steps.append({"each": True})
            leaf_array_depth -= 1
        elif isinstance(element, ArraySlice):
            # A byte slice of a scalar word (`token.[-20:]`): the firmware
            # views the value as big-endian bytes and slices those. Slicing an
            # array or tuple would select *elements* instead — a different
            # feature we don't emit.
            leaf_kind = (
                KIND_OTHER
                if leaf_base is None
                else _classify_kind(leaf_base, leaf_array_depth)
            )
            if leaf_kind == KIND_OTHER:
                raise UnsupportedFeature(
                    "array-slice-path", f"{path_str} (slice of a non-scalar value)"
                )
            start, end = element.start, element.end
            if start is None and end is None:
                raise UnsupportedFeature("unparseable-path", f"{path_str}: empty slice")
            for bound in (start, end):
                # The proto fields are sint32.
                if bound is not None and not -(2**31) <= bound < 2**31:
                    raise UnsupportedFeature(
                        "array-slice-path",
                        f"{path_str} (slice bound {bound} out of sint32 range)",
                    )
            slice_bounds = (start, end)
        else:
            raise UnsupportedFeature(
                "unparseable-path", f"{path_str}: unhandled element {element!r}"
            )

    out: ERC7730Path = {"steps": steps}
    if slice_bounds is not None:
        start, end = slice_bounds
        slice_step: PathStep = {}
        if start is not None:
            slice_step["slice_start"] = start
        if end is not None:
            slice_step["slice_end"] = end
        steps.append(slice_step)
        # The sliced value is bytes on-device. A statically 20-byte slice is
        # the packed-address pattern and renders/behaves as an address.
        kind = KIND_ADDRESS if _nominal_slice_length(start, end) == 20 else KIND_BYTES
        return out, kind

    kind = (
        KIND_OTHER if leaf_base is None else _classify_kind(leaf_base, leaf_array_depth)
    )
    return out, kind


# =====================================================================
# 3. Descriptor-internal references
#
# Two `$.` reference families appear in field definitions:
#   $.metadata.constants.<key>   -> a literal value from metadata.constants
#   $.display.definitions.<key>  -> a shared field definition to merge in
# =====================================================================


def _normalize_hex(s: str) -> str:
    s = s.lower().removeprefix("0x")
    if len(s) % 2 == 1:
        s = "0" + s
    return s


def _is_hex(s: str) -> bool:
    """Whether `s` is a non-empty string of hex digits (no `0x` prefix)."""
    if not s:
        return False
    try:
        int(s, 16)
    except ValueError:
        return False
    return True


def _descriptor_path_parts(path_str: str) -> tuple[str, str, str] | None:
    """Parse a `$.a.b.c` descriptor path into `(a, b, c)`, else None."""
    try:
        parsed = to_path(path_str)
    except Exception:
        return None
    if not isinstance(parsed, DescriptorPath) or len(parsed.elements) != 3:
        return None
    if not all(isinstance(e, PathField) for e in parsed.elements):
        return None
    e0, e1, e2 = parsed.elements
    return e0.identifier, e1.identifier, e2.identifier


def _resolve_constant(path_str: str, constants: dict[str, Any]) -> Any | None:
    """Resolve a `$.metadata.constants.<key>` path against `metadata.constants`.

    Returns the constant value, or None if the path isn't a constants lookup
    or the key is missing.
    """
    parts = _descriptor_path_parts(path_str)
    if parts is None or parts[:2] != ("metadata", "constants"):
        return None
    return constants.get(parts[2])


def _resolve_ref(
    field_def: dict[str, Any],
    definitions: dict[str, Any],
) -> dict[str, Any] | None:
    """Merge a `$.display.definitions.*` reference into a field dict.

    Field-level keys override the definition; `params` dicts are deep-merged
    so the field can add keys (e.g. `tokenPath`) without losing definition
    keys (e.g. `nativeCurrencyAddress`).

    Returns None for an unresolvable `$ref` (not a `$.display.definitions.*`
    path, or a missing definition). The field's display info would come from
    that definition, so leaving the ref unmerged risks silently dropping a
    displayed field; the caller must drop the display format instead.
    """
    ref = field_def.get("$ref")
    if ref is None:
        return field_def

    parts = _descriptor_path_parts(str(ref))
    if parts is None or parts[:2] != ("display", "definitions"):
        LOG.warning("unsupported $ref path: %r", ref)
        return None

    definition = definitions.get(parts[2])
    if definition is None:
        LOG.warning("$ref definition not found: %r", parts[2])
        return None

    merged: dict[str, Any] = {**definition}
    for key, value in field_def.items():
        if key == "$ref":
            continue
        if (
            key == "params"
            and isinstance(value, dict)
            and isinstance(merged.get("params"), dict)
        ):
            merged["params"] = {**merged["params"], **value}
        else:
            merged[key] = value

    return merged


# =====================================================================
# 4. Building one display field
#
# The entry points are `_build_path_field` (field bound to calldata) and
# `_build_non_path_field` (field bound to a constant). Both take the shared
# `_FormatContext` and either return a proto-field dict, return None (hidden
# field), or raise `UnsupportedFeature` (DROP).
# =====================================================================


_FORMATTER_MAP = {
    "addressName": "FORMATTER_ADDRESS_NAME",
    "amount": "FORMATTER_AMOUNT",
    "tokenAmount": "FORMATTER_TOKEN_AMOUNT",
    "unit": "FORMATTER_UNIT",
    "raw": "FORMATTER_RAW",
    "date": "FORMATTER_DATE",
    "duration": "FORMATTER_DURATION",
    "calldata": "FORMATTER_CALLDATA",
    "enum": "FORMATTER_ENUM",
    "chainId": "FORMATTER_CHAIN_ID",
}

# The leaf-value kind(s) each formatter accepts. `_check_kind_or_reinterpret`
# enforces this.
_FORMATTER_VALUE_KIND = {
    "addressName": frozenset({KIND_ADDRESS}),
    "amount": frozenset({KIND_NUMERIC}),
    "tokenAmount": frozenset({KIND_NUMERIC}),
    "unit": frozenset({KIND_NUMERIC}),
    # `raw` renders any scalar leaf; only whole arrays / tuples are rejected.
    "raw": frozenset({KIND_ADDRESS, KIND_NUMERIC, KIND_BYTES}),
    "date": frozenset({KIND_NUMERIC}),
    "duration": frozenset({KIND_NUMERIC}),
    "calldata": frozenset({KIND_BYTES}),
    # enum keys are small uints; KIND_BYTES admits the bool case
    # (True/False keys over a bool value, mapped to 1/0).
    "enum": frozenset({KIND_NUMERIC, KIND_BYTES}),
    # Firmware ChainIdFormatter takes a uint only (rejects byte slices / bools).
    "chainId": frozenset({KIND_NUMERIC}),
}


@dataclasses.dataclass
class _FormatContext:
    """State shared while building the fields of ONE display format.

    `parameter_definitions` is the ABI type tree (section 1) that the fields'
    paths index into; reinterpretations mutate it in place. `adjustments`
    collects the (kind, detail) record of every accepted-but-bent field — the
    caller throws it away if the display format ends up dropped, so only
    adjustments of *emitted* formats are reported.

    `pending_rules` holds the visibility rules of the built fields, to be
    encoded only once every field is built (see `_encode_pending_rules`).
    """

    inputs: list[Component]
    constants: dict[str, Any]
    parameter_definitions: list[ABIValue]
    enums: dict[str, Any] = dataclasses.field(default_factory=dict)
    adjustments: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    pending_rules: list[
        tuple[ERC7730Field, tuple[str, list[Any]], ERC7730Path, str, str]
    ] = dataclasses.field(default_factory=list)
    next_bundle_id: int = 1

    def adjust(self, kind: str, detail: str) -> None:
        LOG.info("adjustment %s: %s", kind, detail)
        self.adjustments.append((kind, detail))

    def new_bundle_id(self) -> int:
        """A `bundle_id` unique within this display format."""
        self.next_bundle_id += 1
        return self.next_bundle_id - 1


_VISIBILITY_RULES = ("ifNotIn", "mustMatch")


def _visibility_rule(field_def: dict[str, Any]) -> tuple[str, list[Any]] | None:
    """Return the field's `(rule, values)` visibility rule object, if any.

    ERC-7730 rule objects carry exactly one of `ifNotIn` (show the field only
    when its value is NOT listed) or `mustMatch` (reject signing if the value is not listed).
    A malformed object raises.
    """
    visible = field_def.get("visible")
    if not isinstance(visible, dict):
        return None
    if len(visible) == 1:
        ((rule, values),) = visible.items()
        if rule in _VISIBILITY_RULES and isinstance(values, list) and values:
            return rule, values
    raise UnsupportedFeature(
        "conditional-visibility",
        f"malformed rule visible={visible!r} (label {field_def.get('label')!r})",
    )


def _field_is_displayed(
    field_def: dict[str, Any], ctx: _FormatContext | None = None
) -> bool:
    """Whether a field must be emitted into the display format.

    Not-emitted fields carry no display information, so we skip them without
    validating their path/formatter/type — they are never "missing fields".
    A field is hidden when it has no `format`, or `visible` is `never`/`false`.

    `visible: optional` means "wallets MAY display this field if possible or
    sensible" (ERC-7730) — hiding it is spec-compliant, so it is skipped like
    `never`, logged as an adjustment.

    The rule objects are emitted and evaluated on-device (`if_not_in` /
    `must_match`, see `_apply_visibility_rule`). A `mustMatch` field is
    emitted even without a `format`: it is never shown, but the firmware must
    still check its value.
    """
    rule = _visibility_rule(field_def)
    if rule is not None and rule[0] == "mustMatch":
        return True
    if field_def.get("format") is None:
        return False
    if rule is not None:
        return True  # ifNotIn
    visible = field_def.get("visible")
    if visible in (False, "never"):
        return False
    if visible in (None, True, "always"):
        return True
    if visible == "optional":
        if ctx is not None:
            ctx.adjust(
                "optional-field-hidden",
                f"visible=optional — hidden (label {field_def.get('label')!r})",
            )
        return False
    raise UnsupportedFeature(
        "conditional-visibility",
        f"visible={visible!r} (label {field_def.get('label')!r})",
    )


def _flatten_field_group(
    group: dict[str, Any], ctx: _FormatContext
) -> list[dict[str, Any]]:
    """Flatten a nested field group into standalone field definitions.

    A group scopes sub-`fields` under a common `path` prefix (Morpho Blue's
    `#.marketParams`, paraswap's `#.swapData`) and itself has no `format`.
    Each sub-field's relative path is joined onto the group's — `loanToken`
    under `#.marketParams` becomes `#.marketParams.loanToken` — after which
    the sub-fields build exactly like top-level ones. A group over an array
    (Morpho's `#.offerFills.[]`) gives per-element sub-fields
    (`#.offerFills.[].units`).

    Path-valued params are relative to the group as well (paraswap's
    `#.swapData` members use `tokenPath: srcToken`), so any `*Path` param
    joins the same way. Sub-paths that are already absolute (`#.`/`@.`/`$.`)
    and constant sub-fields (no path) pass through unchanged. Returned entries may
    themselves be groups; the caller re-queues them. Respects group-level
    visibility (`never` hides the whole group, `optional` hides and logs,
    rule objects drop). Every flattened group is logged as an adjustment.
    Sub-fields of an `iteration: bundled` group carry an internal `_bundle_id`
    (see `_build_path_field`).
    """
    visible = group.get("visible")
    if visible in (False, "never"):
        return []
    if visible == "optional":
        ctx.adjust(
            "optional-field-hidden",
            f"visible=optional — group {group.get('path')!r} hidden",
        )
        return []
    if visible not in (None, True, "always"):
        raise UnsupportedFeature(
            "conditional-visibility",
            f"visible={visible!r} (group {group.get('path')!r})",
        )

    # `iteration: bundled` shows element i of every sub-field together. A
    # plain group nested inside a bundled one stays in its bundle.
    bundle_id = (
        ctx.new_bundle_id()
        if group.get("iteration") == "bundled"
        else group.get("_bundle_id")
    )
    base = str(group.get("path") or "").rstrip(".")
    flattened: list[dict[str, Any]] = []
    for sub in group["fields"]:
        if not isinstance(sub, dict):
            raise UnsupportedFeature(
                "malformed-field-entry", f"{sub!r} (in group {base!r})"
            )
        sub = dict(sub)
        if bundle_id is not None:
            sub["_bundle_id"] = bundle_id  # internal key: `_` avoids spec keys
        if base:

            def _join(p: Any) -> Any:
                if isinstance(p, str) and not p.startswith(("#", "@", "$")):
                    return f"{base}.{p}"
                return p

            if "path" in sub:
                sub["path"] = _join(sub["path"])
            params = sub.get("params")
            if isinstance(params, dict):
                sub["params"] = {
                    k: (_join(v) if k.endswith("Path") else v)
                    for k, v in params.items()
                }
        flattened.append(sub)
    ctx.adjust(
        "nested-fields-flattened",
        f"group {base!r}: {len(flattened)} sub-field(s) hoisted",
    )
    return flattened


# ---------------------------------------------------------------------
# 4a. Constant (non-path) fields
# ---------------------------------------------------------------------


def _build_non_path_field(
    field_def: dict[str, Any], ctx: _FormatContext
) -> ERC7730Field | None:
    """Build a displayed field that has no calldata `path`.

    The only representable shape is a constant: `format: raw` with a `value`
    (a literal or a `$.metadata.constants.*` reference), e.g. a vault's share
    ticker. Hidden fields return None; anything else is a DROP.
    """
    if not _field_is_displayed(field_def, ctx):
        return None
    _reject_rule_on_constant(field_def)
    if "value" not in field_def:
        raise UnsupportedFeature(
            "non-path-field",
            f"{field_def.get('format')} (label {field_def.get('label')!r})",
        )
    label = field_def.get("label", "")
    if not label:
        raise UnsupportedFeature(
            "missing-label", f"constant field {field_def.get('value')!r}"
        )
    return _const_value_field(label, field_def["format"], field_def["value"], ctx)


def _const_value_field(
    label: str,
    fmt: str,
    value: Any,
    ctx: _FormatContext,
    *,
    already_resolved: bool = False,
) -> ERC7730Field:
    """Build a field bound to a constant value instead of a calldata path.

    The value rides in the proto as a `const_value` path, which the firmware
    renders as-is via the raw formatter — hence only `format: raw` is
    representable (every other formatter needs a typed calldata value).
    """
    if not already_resolved and isinstance(value, str) and value.startswith("$"):
        resolved = _resolve_constant(value, ctx.constants)
        if resolved is None:
            raise UnsupportedFeature(
                "unresolvable-constant-value", f"{value!r} (field {label!r})"
            )
        value = resolved

    if fmt != "raw":
        raise UnsupportedFeature(
            "constant-value-formatter",
            f"{fmt} with a constant value (field {label!r}); only raw is supported",
        )

    if isinstance(value, bool):
        rendered = "true" if value else "false"
    elif isinstance(value, (str, int, float)):
        rendered = str(value)
    else:
        raise UnsupportedFeature(
            "invalid-constant-value", f"{value!r} (field {label!r})"
        )
    if not isinstance(value, str):
        ctx.adjust(
            "constant-value-stringified",
            f"{value!r} rendered as {rendered!r} (field {label!r})",
        )
    ctx.adjust(
        "constant-value-field", f"field {label!r} bound to constant {rendered!r}"
    )
    return {
        "path": {"const_value": rendered},
        "label": label,
        "formatter": _FORMATTER_MAP["raw"],
    }


# ---------------------------------------------------------------------
# 4b. Formatter/type compatibility and reinterpretations
#
# Registry authors routinely declare a parameter as `uint256` when the value
# is semantically an address: 1inch's `uniswapV3Swap(..., uint256[] pools)`
# holds pool addresses in the words' low 160 bits, maker orders put the
# receiver in a uint, packed token addresses appear in `tokenPath` targets.
# The firmware's AddressNameFormatter renders `bytes` and raises on `int`, so
# emitting FORMATTER_ADDRESS_NAME over a uint leaf as-is would fail on-device.
#
# The one lever we control is the declared ABI type in parameter_definitions.
# `uintN` and `address` are encoded identically — one static 32-byte word —
# so flipping the leaf's type changes nothing about WHERE anything decodes,
# only how the firmware interprets and renders that word (`parse_address`
# takes the low 20 bytes and requires the high 12 to be zero; a "dirty" value
# raises on-device, which degrades safely to blind signing).
# ---------------------------------------------------------------------


def _check_kind_or_reinterpret(
    fmt: str,
    path: ERC7730Path,
    kind: str,
    path_str: str,
    label: str,
    ctx: _FormatContext,
) -> None:
    """Verify the formatter can render the leaf the path points at.

    A mismatch is normally a DROP. `addressName` gets two reinterpretations
    (see the section comment above), both logged as adjustments:

      * on a uint leaf, the ABI leaf is retyped to `address` in place;
      * on a bytes-like leaf, the field passes through unchanged — the
        firmware's AddressNameFormatter accepts bytes/str and renders hex.

    One exact (non-adjustment) allowance: `date`/`duration` over a byte slice
    (`goodUntil.[-4:]`) — the firmware's DateFormatter/DurationFormatter convert
    the sliced big-endian bytes to the integer timestamp/seconds.
    """
    if kind in _FORMATTER_VALUE_KIND[fmt]:
        return

    if (
        fmt in ("date", "duration")
        and kind == KIND_BYTES
        and _path_slice(path) is not None
    ):
        return

    if fmt == "addressName" and kind == KIND_NUMERIC:
        if _retype_uint_leaf_as_address(ctx.parameter_definitions, path):
            ctx.adjust(
                "address-in-numeric",
                f"{path_str} is numeric but formatted as addressName — "
                f"ABI leaf retyped to address (field {label!r})",
            )
            return
    if fmt == "addressName" and kind == KIND_BYTES:
        if _narrow_word_slice_to_address(path):
            # A 32-byte word slice: the address is the word's low 20 bytes.
            ctx.adjust(
                "address-in-word-slice",
                f"{path_str} slices a 32-byte word — narrowed to its low "
                f"20 bytes (field {label!r})",
            )
            return
        ctx.adjust(
            "addressname-on-bytes",
            f"{path_str} is {kind} but formatted as addressName — "
            f"rendered as hex (field {label!r})",
        )
        return

    raise UnsupportedFeature(
        "formatter-type-mismatch",
        f"{fmt} expects {'/'.join(sorted(_FORMATTER_VALUE_KIND[fmt]))} but "
        f"{path_str!r} is {kind} (field {label!r})",
    )


def _abi_leaf_at(
    parameter_definitions: list[ABIValue], path: ERC7730Path
) -> ABIValue | None:
    """Return the ABI tree node a data path points at, or None.

    None also for container paths and constants, which don't walk calldata.
    A trailing byte slice is ignored: the node returned is the sliced value's.

    The walk mirrors how paths are built in section 2. Worked example for
    `uniswapV3Swap(uint256 amount, uint256 minReturn, uint256[] pools)` with
    path `pools.[-1]`, i.e. steps `[{field: 2}, {index: -1}]`:

        parameter_definitions[2]  == {"array": {"atomic": "ABI_UINT256"}}
        index -1 steps INTO the array; all elements share the one element
        type, so the node becomes   {"atomic": "ABI_UINT256"}   <- the leaf

    An `each` step (`swaps.[].t`) steps into the elements like an index. The
    final unwrap loop covers a path that ends on an array (`x.[]` over
    `uint256[][]`).
    """
    steps = path.get("steps", [])
    if _path_slice(path) is not None:
        steps = steps[:-1]  # the node is the sliced value's
    if not steps:
        return None
    root = steps[0].get("field", steps[0].get("index"))
    if root is None or not 0 <= root < len(parameter_definitions):
        return None
    node = parameter_definitions[root]
    for step in steps[1:]:
        if "array" in node:
            node = node["array"]  # index / each: elements share one type
        elif "tuple" in node:
            idx = step.get("field", step.get("index"))
            fields = node["tuple"]["fields"]
            if idx is None or not 0 <= idx < len(fields):
                return None
            node = fields[idx]
        else:
            return None  # path walks past a scalar leaf — shouldn't happen
    while "array" in node:
        node = node["array"]  # whole-array leaf: the element is what's formatted
    return node


def _narrow_word_slice_to_address(path: ERC7730Path) -> bool:
    """Narrow a statically 32-byte slice to the word's low 20 bytes, in place.

    Descriptors sometimes point an address consumer at a whole ABI-encoded
    *word* rather than the address inside it — paraswap's Balancer payload
    uses `tokenPath: #.data.[292:324]`, a 32-byte slice of a `bytes` blob
    whose word at 292 is a left-zero-padded address. Advancing the start by
    12 (`[292:324]` -> `[304:324]`, `[-32:]` -> `[-20:]`) selects exactly the
    address bytes, mirroring what the firmware's `parse_address` does to a
    static word. The 20-byte result then behaves as a plain address
    everywhere. Callers log the adjustment.

    Returns False (leave the path untouched) unless the path is a data path
    whose trailing slice statically selects 32 bytes.
    """
    slice_ = _path_slice(path)
    if slice_ is None or _nominal_slice_length(*slice_) != 32:
        return False
    path["steps"][-1]["slice_start"] = (slice_[0] or 0) + 12
    return True


def _retype_uint_leaf_as_address(
    parameter_definitions: list[ABIValue], path: ERC7730Path
) -> bool:
    """Flip the uint ABI leaf `path` points at to ABI_ADDRESS, in place.

    See the section 4b comment for why this is sound (identical one-word
    encoding; dirty values degrade to blind signing on-device).

    Deliberate side effect: an array has ONE shared element type, so retyping
    `pools.[-1]` retypes every `pools` element — and any other field reading
    the same leaf sees an address from then on. That matches the author's
    intent (the whole array holds packed addresses) and is logged by the
    caller as an adjustment.

    Returns False if the walk fails, the path isn't a data path, or the leaf
    isn't a uint — the caller then treats the field as a plain formatter/type
    mismatch (DROP).
    """
    node = _abi_leaf_at(parameter_definitions, path)
    if node is None:
        return False
    if node.get("atomic") == "ABI_ADDRESS":
        return True  # another field already retyped this shared leaf
    if str(node.get("atomic", "")).startswith("ABI_UINT"):
        node["atomic"] = "ABI_ADDRESS"
        return True
    return False


# ---------------------------------------------------------------------
# 4c. Conditional visibility (`visible: {ifNotIn | mustMatch: [...]}`)
#
# The listed values ride in the proto as `if_not_in` / `must_match`, each
# entry the byte encoding of one value, typed by the leaf the field's path
# points at. Entries are never decoded on-device: the firmware turns the
# field's walked value into bytes once and checks membership —
#
#   str -> v.encode();  int/bool -> (v % 2**256).to_bytes(32, "big");
#   bytes -> as is
#
# — so each entry is encoded to equal exactly that:
#
#   uintN / intN / @.value / bool    -> the 32-byte ABI word (two's
#                                       complement for negatives; bool is
#                                       0 / 1). Range-checked against the
#                                       leaf (negatives only on intN).
#   address (and 20-byte slices)     -> 20 bytes
#   bytesN / bytes / other slices    -> the raw bytes (length checked when
#                                       statically known); a numeric value
#                                       zero-pads to the static width, and
#                                       without one only `0` is accepted (Lifi),
#                                       as the empty byte string
#   string                           -> UTF-8
#
# Values may be JSON numbers, booleans, strings (decimal or 0x-hex for
# numbers, hex for addresses/bytes) or `$.metadata.constants.*` references.
# ---------------------------------------------------------------------

_LEAF_UINT = "uint"
_LEAF_INT = "int"
_LEAF_ADDRESS = "address"
_LEAF_BOOL = "bool"
_LEAF_BYTES = "bytes"
_LEAF_STRING = "string"


def _rule_leaf_type(
    path: ERC7730Path, kind: str, ctx: _FormatContext
) -> tuple[str, int | None]:
    """The (leaf type, size) a rule's values are encoded as.

    `size` is the bit width for uint/int leaves, the static byte length (or
    None) for bytes leaves, and None otherwise.

    Read from the final ABI tree (rules are encoded after every field is
    built, see `_encode_pending_rules`), so a uint leaf retyped to address —
    by any field's `addressName`, `tokenPath` or `calleePath` — encodes as an
    address.
    """
    if "container_path" in path:
        return (_LEAF_UINT, 256) if kind == KIND_NUMERIC else (_LEAF_ADDRESS, None)
    slice_ = _path_slice(path)
    if slice_ is not None:
        n = _nominal_slice_length(*slice_)
        return (_LEAF_ADDRESS, None) if n == 20 else (_LEAF_BYTES, n)
    node = _abi_leaf_at(ctx.parameter_definitions, path)
    abi = str((node or {}).get("atomic") or (node or {}).get("dynamic") or "")
    if abi == "ABI_ADDRESS":
        return _LEAF_ADDRESS, None
    if abi == "ABI_BOOL":
        return _LEAF_BOOL, None
    if abi.startswith("ABI_UINT"):
        return _LEAF_UINT, int(abi.removeprefix("ABI_UINT"))
    if abi.startswith("ABI_INT"):
        return _LEAF_INT, int(abi.removeprefix("ABI_INT"))
    if abi == "ABI_STRING":
        return _LEAF_STRING, None
    if abi == "ABI_BYTES":
        return _LEAF_BYTES, None
    if abi.startswith("ABI_BYTES"):
        return _LEAF_BYTES, int(abi.removeprefix("ABI_BYTES"))
    raise UnsupportedFeature("conditional-visibility", f"rule on a {abi or kind} leaf")


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        try:
            return int(s, 16) if s.lower().startswith("0x") else int(s, 10)
        except ValueError:
            return None
    return None


def _abi_word(n: int) -> str:
    """`n` as its 32-byte ABI word, hex; two's complement for negatives."""
    return (n % 2**256).to_bytes(32, "big").hex()


def _encode_rule_value(value: Any, leaf: str, size: int | None) -> str | None:
    """Encode one rule value as hex (no `0x`) for `leaf`; None if it can't be (logged and function dropped)."""
    if value is None:
        return None
    if leaf in (_LEAF_UINT, _LEAF_INT):
        n = _parse_int(value)  # JSON value -> int
        assert size is not None  # bit width
        lo, hi = (  # the type's range
            (0, 2**size)
            if leaf == _LEAF_UINT
            else (-(2 ** (size - 1)), 2 ** (size - 1))
        )
        if n is None or not lo <= n < hi:  # unrepresentable: drop
            return None
        return _abi_word(n)
    if leaf == _LEAF_BOOL:
        # Overengineered for all cases but the registry just does "true"/"false" strings. For now :)
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return _abi_word(value.lower() == "true")
        n = _parse_int(value)
        return _abi_word(n) if n in (0, 1) else None
    if leaf == _LEAF_STRING:
        return str(value).encode().hex() if isinstance(value, str) else None
    # address / bytes: a hex string, or (for a numeric literal) a big-endian
    # integer of the leaf's static width.
    width = 20 if leaf == _LEAF_ADDRESS else size
    if isinstance(value, str) and value.lower().startswith("0x"):
        h = _normalize_hex(value)
        if h and not _is_hex(h):
            return None
    else:
        n = _parse_int(value)
        if width is None and n == 0 and not isinstance(value, bool):
            # Dynamic `bytes` has no width to zero-pad to: `0` means
            # "unset", i.e. empty (lifi's `nonEVMReceiver: ifNotIn [0]`).
            # An all-zero payload stays shown — the safe side for a hide rule.
            return ""
        if n is None or n < 0 or width is None or n >= 2 ** (8 * width):
            return None
        h = n.to_bytes(width, "big").hex()
    if width is not None and len(h) != 2 * width:
        return None
    return h


def _apply_visibility_rule(
    out: ERC7730Field,
    rule: tuple[str, list[Any]],
    path: ERC7730Path,
    kind: str,
    label: str,
    ctx: _FormatContext,
) -> None:
    """Encode an `ifNotIn` / `mustMatch` rule into `out` (see section comment)."""
    name, values = rule
    if _has_each(path):
        # The firmware checks a rule against one value, not per element.
        raise UnsupportedFeature(
            "conditional-visibility", f"{name} on a per-element path (field {label!r})"
        )
    leaf, size = _rule_leaf_type(path, kind, ctx)
    encoded: list[str] = []
    for v in values:
        if isinstance(v, str) and v.startswith("$"):
            resolved = _resolve_constant(v, ctx.constants)
            if resolved is None:
                raise UnsupportedFeature(
                    "unresolvable-visibility-value", f"{name} {v!r} (field {label!r})"
                )
            v = resolved
        e = _encode_rule_value(v, leaf, size)
        if e is None:
            raise UnsupportedFeature(
                "invalid-visibility-value",
                f"{name} {v!r} is not a valid {leaf} value (field {label!r})",
            )
        if e not in encoded:
            encoded.append(e)
    out["if_not_in" if name == "ifNotIn" else "must_match"] = encoded
    ctx.adjust(
        "conditional-visibility",
        f"{name} over {leaf}: {len(encoded)} value(s) (field {label!r})",
    )


def _encode_pending_rules(ctx: _FormatContext) -> list[tuple[str, str]]:
    """Encode every deferred visibility rule; return (feature, detail) issues.

    Must run after ALL fields of the format are built. Fields share one ABI
    tree, and a later field can retype a leaf an earlier field's rule reads:
    a `mustMatch` on uint `token` (built as RAW, no retype) followed by a
    `tokenAmount` with `tokenPath: token` (retypes `token` to address).
    Encoding the rule eagerly would emit 32-byte words while the device
    compares the 20-byte address — `ifNotIn` never hides, `mustMatch` never
    passes. Deferring makes the encoding independent of field order.
    """
    issues: list[tuple[str, str]] = []
    for out, rule, path, kind, label in ctx.pending_rules:
        try:
            _apply_visibility_rule(out, rule, path, kind, label, ctx)
        except UnsupportedFeature as e:
            issues.append((e.feature, e.detail))
    ctx.pending_rules.clear()
    return issues


def _reject_rule_on_constant(field_def: dict[str, Any]) -> None:
    """A constant field's value is known statically; a rule on it is a
    descriptor oddity we don't fold away — drop rather than guess."""
    if _visibility_rule(field_def) is not None:
        raise UnsupportedFeature(
            "conditional-visibility",
            f"rule on constant field (label {field_def.get('label')!r})",
        )


def _path_targets_array(
    parameter_definitions: list[ABIValue], indices: list[int]
) -> bool:
    """True if the path ends ON an array (trailing `.[]`), not on a scalar.

    Same walk as `_abi_leaf_at`, minus its final unwrap of array nodes.
    `pools.[-1]` ends on an element (False); `pools.[]` ends on the array
    itself (True).
    """
    if not indices or not 0 <= indices[0] < len(parameter_definitions):
        return False
    node = parameter_definitions[indices[0]]
    for idx in indices[1:]:
        if "array" in node:
            node = node["array"]
        elif "tuple" in node:
            fields = node["tuple"]["fields"]
            if not 0 <= idx < len(fields):
                return False
            node = fields[idx]
        else:
            return False
    return "array" in node


def _reject_rule_on_unsupported_target(
    path: ERC7730Path, path_str: str, label: str, ctx: _FormatContext
) -> None:
    """Drop a rule the device can't evaluate as intended.

    * `@.from` — the firmware resolves it to the sender's account label,
      not a 20-byte address, so no encoded value can ever match.
    * a whole array (`xs.[]`) — the firmware compares one value against
      the list and raises InvalidFormatDefinition on an array ("Arrays not
      expected"), and per-element semantics aren't defined by the spec.
    """
    if path.get("container_path") == "FROM":
        raise UnsupportedFeature(
            "conditional-visibility", f"rule on {path_str} (field {label!r})"
        )
    if "path" in path and _path_targets_array(
        ctx.parameter_definitions, list(path["path"])
    ):
        raise UnsupportedFeature(
            "conditional-visibility",
            f"rule on array {path_str} (field {label!r})",
        )


# ---------------------------------------------------------------------
# 4d. Calldata-bound fields (per-formatter `params` handling: params.py)
# ---------------------------------------------------------------------


def _build_path_field(
    field_def: dict[str, Any], ctx: _FormatContext
) -> ERC7730Field | None:
    """Build a displayed field bound to a calldata (or container) path."""
    # Deferred: `.params` imports back from this module (`_FormatContext`,
    # `_FORMATTER_MAP`, ...), so importing it at module level would be
    # circular. By call time both modules are fully loaded.
    from .params import (
        apply_address_name_params,
        apply_calldata_params,
        apply_date_params,
        apply_enum_params,
        apply_token_amount_params,
        apply_token_ticker_params,
        apply_unit_params,
    )

    if not _field_is_displayed(field_def, ctx):
        return None

    rule = _visibility_rule(field_def)
    must_match = rule is not None and rule[0] == "mustMatch"
    path_str = str(field_def.get("path") or "")
    # A mustMatch field is never shown: it is emitted as RAW (no params, no
    # token lookups) purely so the firmware can check its value. The proto
    # requires a label, but mustMatch fields may omit one (never shown), so
    # fall back to the path for the firmware's mismatch error.
    fmt = "raw" if must_match else field_def["format"]
    # `tokenTicker` is on its way out of the spec. It is rendered as the
    # token's full name instead (addressName + lookup), which reads better
    # anyway — see `apply_token_ticker_params`.
    token_ticker = fmt == "tokenTicker"
    if token_ticker:
        fmt = "addressName"
    label = field_def.get("label") or (path_str if must_match else "")
    if not label:
        raise UnsupportedFeature(
            "missing-label", f"{fmt} field at {field_def.get('path')!r}"
        )
    if not path_str:
        raise UnsupportedFeature("missing-path", f"field {label!r}")

    # A `$.metadata.constants.*` field path is a constant, not calldata.
    if path_str.startswith("$"):
        const = _resolve_constant(path_str, ctx.constants)
        if const is None:
            raise UnsupportedFeature("descriptor-path", f"{path_str} (field {label!r})")
        _reject_rule_on_constant(field_def)
        return _const_value_field(label, fmt, const, ctx, already_resolved=True)

    try:
        path, kind = path_to_dict(path_str, ctx.inputs)
    except UnsupportedFeature as e:
        raise UnsupportedFeature(e.feature, f"{e.detail} (field {label!r})") from None

    if fmt not in _FORMATTER_MAP:
        raise UnsupportedFeature("unsupported-formatter", f"{fmt} (field {label!r})")
    _check_kind_or_reinterpret(fmt, path, kind, path_str, label, ctx)

    out: ERC7730Field = {
        "path": path,
        "label": label,
        "formatter": _FORMATTER_MAP[fmt],
    }
    if "_bundle_id" in field_def and _has_each(path):
        # Only an iterating field has an element i to show with the others'.
        out["bundle_id"] = field_def["_bundle_id"]
    if rule is not None:
        _reject_rule_on_unsupported_target(path, path_str, label, ctx)
        # Encoded later, once the ABI tree is final (`_encode_pending_rules`).
        ctx.pending_rules.append((out, rule, path, kind, label))
    if must_match:
        if field_def.get("format") not in (None, "raw"):
            ctx.adjust(
                "must-match-as-raw",
                f"{path_str}: format {field_def['format']!r} not used, the "
                f"field is never shown (field {label!r})",
            )
        return out
    params = field_def.get("params") or {}
    if token_ticker:
        # TODO: Can be merged with addressName once we start supporting cross-chain lookups.
        apply_token_ticker_params(out, params, path_str, label, ctx)
    elif fmt == "addressName":
        apply_address_name_params(out, params, label, ctx)
    elif fmt == "tokenAmount":
        apply_token_amount_params(out, params, label, ctx)
    elif fmt == "unit":
        apply_unit_params(out, params, label, ctx)
    elif fmt == "date":
        apply_date_params(out, params, path_str, label, ctx)
    elif fmt == "calldata":
        apply_calldata_params(out, params, path_str, label, ctx)
    elif fmt == "enum":
        apply_enum_params(out, params, path_str, label, ctx)
    if not _has_each(path):
        # The firmware pairs a per-element param with the field's elements by
        # index, so a field showing a single value has nothing to pair it with.
        for key, value in out.items():
            if key.endswith("_path") and isinstance(value, dict) and _has_each(value):
                raise UnsupportedFeature(
                    "per-element-param-without-each",
                    f"{key} iterates but {path_str} does not (field {label!r})",
                )
    return out


# =====================================================================
# 5. Descriptor -> display-format records
# =====================================================================


def load_descriptor(path: Path) -> dict[str, Any]:
    """Load an ERC-7730 descriptor, recursively inlining any `includes`.

    Uses the `erc7730` library's merge: the calling file's keys win on
    conflict; `includes` may be a string or a list of sibling paths.
    """
    return read_json_with_includes(path)


def load_display_formats(
    path: Path,
    unsupported: list[tuple[str, str, str]] | None = None,
    adjustments: list[tuple[str, str, str]] | None = None,
) -> list[ERC20DisplayFormat]:
    """Convenience: `load_descriptor` + `build_display_formats`."""
    descriptor = load_descriptor(path)
    source = f"{path.parent.name}/{path.name}"
    return build_display_formats(
        descriptor, source=source, unsupported=unsupported, adjustments=adjustments
    )


def _get_intent(display_format: dict[str, Any]) -> str:
    intent = display_format.get("intent", "")
    if isinstance(intent, dict):
        return intent.get("en") or next(iter(intent.values()), "")
    return intent or ""


def _provider_name(descriptor: dict[str, Any], source: str) -> str | None:
    """Provider name shown on-device alongside the call.

    Track https://github.com/ethereum/clear-signing-erc7730-registry/issues/2671
    for potential changes to schema and an authoritative name.
    """
    metadata = descriptor.get("metadata") or {}
    owner = str(metadata.get("owner") or "").strip()
    if not owner and "/" in source:
        owner = source.split("/", 1)[0]
    contract = str(metadata.get("contractName") or "").strip()
    if owner and contract:
        return _join_owner_and_contract(owner, contract)
    return owner or contract or None


def _join_owner_and_contract(owner: str, contract: str) -> str:
    """ "{owner}: {contract}", unless the contract name already leads with the
    owner as a whole word ("WETH", "Celo Governance"), then just the contract.
    """
    if contract.lower() == owner.lower() or contract.lower().startswith(
        owner.lower() + " "
    ):
        return contract
    return f"{owner}: {contract}"


# One display format ready for deployment expansion:
# (func_sig_hex, intent, parameter_definitions, field_definitions)
_Candidate = tuple[str, str, list[ABIValue], list[ERC7730Field]]


def _build_one_format(
    sig_key: str,
    display_format: dict[str, Any],
    definitions: dict[str, Any],
    constants: dict[str, Any],
    enums: dict[str, Any],
    source: str,
) -> tuple[_Candidate | None, list[tuple[str, str]], list[tuple[str, str]]]:
    """Build ONE display format (one function signature).

    Returns `(candidate, issues, adjustments)`:
      * `candidate` — the buildable display format, or None;
      * `issues` — every unsupported feature hit, as (feature, detail).
        NON-EMPTY MEANS THE FORMAT IS DROPPED — but the field loop keeps
        scanning after the first issue so the log shows everything wrong with
        a signature at once, not just the first find.
      * `adjustments` — (kind, detail) for fields accepted with modification;
        only meaningful when `issues` is empty.
    """
    issues: list[tuple[str, str]] = []

    if sig_key.startswith("0x"):
        # Hex selector — we can't derive parameter types without an ABI.
        issues.append(("selector-only-entry", sig_key))
        return None, issues, []
    try:
        parsed: Function = parse_signature(sig_key)
    except Exception as e:
        issues.append(("unparseable-signature", f"{sig_key}: {e}"))
        return None, issues, []

    func_sig_hex = signature_to_selector(compute_signature(parsed))
    # The selector is our own 4-byte computation; guard the invariant.
    if len(func_sig_hex) != 10 or not _is_hex(func_sig_hex[2:]):
        LOG.warning("%s: skipping %s — bad selector %r", source, sig_key, func_sig_hex)
        return None, issues, []
    if func_sig_hex == ERC20_APPROVE_SELECTOR:
        # Can be removed after https://github.com/trezor/trezor-firmware/issues/8089 is fixed.
        # Formatter already exists inside Firmware so no regression.
        LOG.info("%s: skipping %s — ERC-20 approve", source, sig_key)
        return None, issues, []
    inputs = list(parsed.inputs or [])

    try:
        parameter_definitions = [build_abi_value(p) for p in inputs]
    except UnsupportedFeature as e:
        issues.append((e.feature, f"{sig_key}: {e.detail}"))
        return None, issues, []
    except ValueError as e:
        issues.append(("unrepresentable-params", f"{sig_key}: {e}"))
        return None, issues, []

    ctx = _FormatContext(inputs, constants, parameter_definitions, enums=enums)
    field_defs: list[ERC7730Field] = []
    # A queue rather than a plain loop: a nested field group flattens into its
    # sub-fields, which are pushed back to the FRONT so display order holds.
    queue: list[Any] = list(display_format.get("fields", []))
    while queue:
        f = queue.pop(0)
        if not isinstance(f, dict):
            issues.append(("malformed-field-entry", f"{sig_key}: {f!r}"))
            continue
        resolved = _resolve_ref(f, definitions)
        if resolved is None:
            issues.append(("unresolvable-ref", f"{sig_key}: {f.get('$ref')!r}"))
            continue
        f = resolved
        if isinstance(f.get("fields"), list):
            # A nested field group (a `path` scoping sub-`fields`, e.g.
            # `#.marketParams` in Morpho Blue, `#.swapData` in paraswap):
            # flatten it by joining each sub-field's relative path onto the
            # group's, then build the sub-fields like top-level ones.
            try:
                queue[0:0] = _flatten_field_group(f, ctx)
            except UnsupportedFeature as e:
                issues.append((e.feature, f"{sig_key}: {e.detail}"))
            continue
        try:
            built = (
                _build_path_field(f, ctx)
                if "path" in f
                else _build_non_path_field(f, ctx)
            )
        except UnsupportedFeature as e:
            issues.append((e.feature, f"{sig_key}: {e.detail}"))
            continue
        if built is not None:
            field_defs.append(built)

    # Second pass: every retype has happened, so rule leaf types are final.
    issues.extend(
        (feature, f"{sig_key}: {detail}")
        for feature, detail in _encode_pending_rules(ctx)
    )

    if issues:
        return None, issues, []
    intent = _get_intent(display_format)
    return (
        (func_sig_hex, intent, parameter_definitions, field_defs),
        [],
        ctx.adjustments,
    )


def build_display_formats(
    descriptor: dict[str, Any],
    source: str = "<descriptor>",
    unsupported: list[tuple[str, str, str]] | None = None,
    adjustments: list[tuple[str, str, str]] | None = None,
) -> list[ERC20DisplayFormat]:
    """Turn a single (post-includes) ERC-7730 descriptor into a list of records.

    Yields one record per (deployment x signature) pair.

    Dropping is per display format (signature): a format with any unsupported
    feature is dropped whole — we never emit one with a field silently
    missing — while the other, clean formats in the same file are still
    emitted. Every distinct feature found is appended to `unsupported` as
    `(source, feature, detail)`; every accepted-but-modified field of an
    *emitted* format is appended to `adjustments` as `(source, kind, detail)`.

    If NO display format survives, `UnsupportedFeature` is raised so the
    caller can treat the whole file as skipped.
    """
    context = descriptor.get("context") or {}
    contract = context.get("contract") or {}
    deployments = contract.get("deployments") or []
    display = descriptor.get("display") or {}
    formats = display.get("formats") or {}
    definitions = display.get("definitions") or {}
    metadata = descriptor.get("metadata") or {}
    constants = metadata.get("constants") or {}
    enums = metadata.get("enums") or {}
    # File level drop. Not supported yet. No registry entries so far.
    maps = metadata.get("maps")
    if maps:
        detail = f"{source}: declares metadata.maps"
        if isinstance(maps, dict):
            detail += f" ({', '.join(sorted(maps))})"
        LOG.info("%s: unsupported metadata-maps: %s", source, detail)
        if unsupported is not None:
            unsupported.append((source, "metadata-maps", detail))
        raise UnsupportedFeature("descriptor-skipped", detail)
    if not deployments:
        LOG.info("%s: no deployments, skipping", source)
        return []

    # Distinct (feature, detail) pairs found in THIS file, deduped for the
    # log. The drop decision is per format (issues from _build_one_format),
    # NOT this dedup — a feature repeated across two signatures must drop both.
    file_features: list[tuple[str, str]] = []
    seen_features: set[tuple[str, str]] = set()

    candidates: list[_Candidate] = []
    for sig_key, display_format in formats.items():
        candidate, issues, format_adjustments = _build_one_format(
            sig_key, display_format, definitions, constants, enums, source
        )
        for feature, detail in issues:
            LOG.info("%s: unsupported %s: %s", source, feature, detail)
            if (feature, detail) not in seen_features:
                seen_features.add((feature, detail))
                file_features.append((feature, detail))
        if candidate is None:
            continue
        if adjustments is not None:
            adjustments.extend(
                (source, kind, f"{sig_key}: {detail}")
                for kind, detail in format_adjustments
            )
        candidates.append(candidate)

    # Report every feature found, even when other formats were still emitted.
    if unsupported is not None:
        unsupported.extend((source, feat, detail) for feat, detail in file_features)

    # Nothing representable in the whole file — let the caller skip it.
    if not candidates and file_features:
        raise UnsupportedFeature(
            "descriptor-skipped",
            f"{source}: {len(file_features)} unsupported feature(s)",
        )

    return _expand_deployments(
        candidates, deployments, source, _provider_name(descriptor, source)
    )


def _expand_deployments(
    candidates: list[_Candidate],
    deployments: list[dict[str, Any]],
    source: str,
    provider_name: str | None = None,
) -> list[ERC20DisplayFormat]:
    """Cross the per-signature candidates with the contract's deployments.

    Deployment sanity problems (bad address, bad chain id) skip just that
    deployment with a warning — they are registry data errors on the record
    key, not unsupported display features.
    """
    results: list[ERC20DisplayFormat] = []
    for func_sig_hex, intent, parameter_definitions, field_defs in candidates:
        for deployment in deployments:
            chain_id = deployment.get("chainId")
            address = deployment.get("address")
            if chain_id is None or not address:
                LOG.warning("%s: incomplete deployment %r", source, deployment)
                continue
            try:
                chain_id_int = int(chain_id)
            except (TypeError, ValueError):
                LOG.warning("%s: non-integer chainId %r", source, chain_id)
                continue
            if chain_id_int <= 0:
                LOG.warning("%s: non-positive chainId %r", source, chain_id)
                continue
            address_hex = "0x" + _normalize_hex(address)
            if len(address_hex) != 42 or not _is_hex(address_hex[2:]):
                LOG.warning("%s: invalid address %r", source, address)
                continue
            record: ERC20DisplayFormat = {
                "chain_id": chain_id_int,
                "address": address_hex,
                "func_sig": func_sig_hex,
                "intent": intent,
                "parameter_definitions": parameter_definitions,
                "field_definitions": field_defs,
            }
            if provider_name is not None:
                record["provider_name"] = provider_name
            results.append(record)

    return results
