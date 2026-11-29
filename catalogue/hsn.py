"""HSN code suggestions for sellers, shown while they add a product.

Suggestions are advisory. Nothing here sets a variant's hsn_code. The seller
reads the suggestions and picks one (or types their own) when saving the variant.

The source is pluggable. The default provider returns nothing until a real
source is configured with set_hsn_provider(). Providers receive only the
product's title, description and category name. Never pass seller identity,
documents or contact details to a provider.
"""
from dataclasses import dataclass

from django.core.exceptions import ValidationError

from .validators import validate_hsn_code


@dataclass(frozen=True)
class HSNSuggestion:
    code: str
    description: str
    source: str
    confidence: float = 0.0


class HSNSuggestionProvider:
    """Interface. Subclasses implement `suggest` and return a list of HSNSuggestion."""

    name = 'base'

    def suggest(self, *, title, description, category_name):
        raise NotImplementedError


class NullHSNProvider(HSNSuggestionProvider):
    name = 'none'

    def suggest(self, *, title, description, category_name):
        return []


_provider = NullHSNProvider()


def set_hsn_provider(provider):
    global _provider
    _provider = provider


def get_hsn_provider():
    return _provider


def _is_valid_code(code):
    try:
        validate_hsn_code(code)
    except ValidationError:
        return False
    return True


def suggest_hsn_codes(*, title, description='', category_name='', provider=None, limit=5):
    """Return up to `limit` valid, de-duplicated suggestions. Never raises on provider output."""
    active = provider or get_hsn_provider()
    raw = active.suggest(title=title, description=description, category_name=category_name) or []
    seen = set()
    results = []
    for suggestion in sorted(raw, key=lambda item: item.confidence, reverse=True):
        if suggestion.code in seen or not _is_valid_code(suggestion.code):
            continue
        seen.add(suggestion.code)
        results.append(suggestion)
        if len(results) == limit:
            break
    return results
