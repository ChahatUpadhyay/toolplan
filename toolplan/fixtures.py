"""Deterministic demo tools shared by native execution and the MCP server."""

from itertools import count
from threading import Lock
from typing import Any


def _check_sku(sku: int) -> None:
    if type(sku) is not int or not 1 <= sku <= 24:
        raise ValueError("sku must be an integer from 1 to 24")


def inventory_get(sku: int) -> dict[str, Any]:
    """Read one SKU from 1 through 24. Return sku, units and warehouse notes."""
    _check_sku(sku)
    return {
        "sku": sku,
        "units": (sku * 7) % 31,
        "notes": (
            f"West depot, aisle {(sku - 1) // 6 + 1}, bin {sku:02d}. "
            "Cycle count verified by the morning shift. Replenish below five units."
        ),
    }


# The corpus is self-contained so neither route reads files from the user's machine.
_FILES = {
    "src/cart.py": '''"""Pricing calculations in cents."""


def legacy_total(lines):
    """Return the subtotal before applying any discounts or taxes."""
    subtotal = 0
    for line in lines:
        if line["quantity"] < 1:
            raise ValueError("quantity must be positive")
        subtotal += line["unit_cents"] * line["quantity"]
    return subtotal
''',
    "src/checkout.py": '''"""Build the checkout preview without charging the buyer."""

from .cart import legacy_total


def preview(lines, discount_cents=0):
    subtotal = legacy_total(lines)
    if not 0 <= discount_cents <= subtotal:
        raise ValueError("discount exceeds cart value")
    return {
        "subtotal": subtotal,
        "discount": discount_cents,
        "due": subtotal - discount_cents,
    }
''',
    "src/shipping.py": '''"""Ground shipping rates in cents."""


def shipping_cents(weight_grams):
    if weight_grams < 0:
        raise ValueError("weight must be nonnegative")
    return 500 if weight_grams <= 1000 else 950
''',
    "tests/test_checkout.py": '''from src.cart import legacy_total
from src.checkout import preview


def test_preview_preserves_subtotal():
    lines = [
        {"quantity": 3, "unit_cents": 325},
        {"quantity": 2, "unit_cents": 425},
    ]
    result = preview(lines, discount_cents=75)
    assert result["subtotal"] == legacy_total(lines) == 1825
    assert result["due"] == 1750
''',
}


def repo_search(term: str) -> dict[str, Any]:
    """Find a case-sensitive literal in the demo repository. Return sorted paths."""
    if not isinstance(term, str) or not term.strip():
        raise ValueError("term must be a nonempty string")
    return {"paths": sorted(path for path, text in _FILES.items() if term in text)}


def repo_read(path: str) -> dict[str, Any]:
    """Read a relative path returned by repo_search. Return path and content."""
    if not isinstance(path, str) or path not in _FILES:
        raise ValueError(f"unknown demo repository path: {path!r}")
    return {"path": path, "content": _FILES[path]}


_lock = Lock()
_ids = count(1)
_carts: dict[str, dict[str, int]] = {}


def reset() -> None:
    """Discard open carts without reusing previously issued IDs."""
    with _lock:
        _carts.clear()


def _cart(cart_id: str) -> dict[str, int]:
    if not isinstance(cart_id, str) or cart_id not in _carts:
        raise ValueError(f"unknown or closed cart: {cart_id!r}")
    return _carts[cart_id]


def cart_open() -> dict[str, Any]:
    """Start an empty cart for a price quote. Return cart_id."""
    with _lock:
        cart_id = f"cart-{next(_ids):09d}"
        _carts[cart_id] = {"revision": 0, "subtotal": 0, "items": 0}
        return {"cart_id": cart_id}


def cart_add(cart_id: str, sku: int, quantity: int) -> dict[str, Any]:
    """Add a line to a quote. Return cart_id, new revision and subtotal in cents."""
    _check_sku(sku)
    if type(quantity) is not int or quantity < 1:
        raise ValueError("quantity must be a positive integer")
    with _lock:
        cart = _cart(cart_id)
        cart["subtotal"] += (200 + 25 * sku) * quantity
        cart["items"] += quantity
        cart["revision"] += 1
        return {
            "cart_id": cart_id,
            "revision": cart["revision"],
            "subtotal": cart["subtotal"],
        }


def cart_checkout(cart_id: str, revision: int) -> dict[str, Any]:
    """Close an exact cart revision and return the quoted total in cents and item count."""
    with _lock:
        cart = _cart(cart_id)
        if type(revision) is not int or revision != cart["revision"]:
            raise ValueError(f"stale cart revision, expected {cart['revision']}")
        del _carts[cart_id]
        return {"total": cart["subtotal"], "items": cart["items"]}


FUNCTIONS = [inventory_get, repo_search, repo_read, cart_open, cart_add, cart_checkout]
