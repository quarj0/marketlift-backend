"""Resolve commerce categories by UUID or public slug without UUID coercion errors."""

from uuid import UUID

from django.db.models import Q

from categories.models import Category


def get_commerce_category(identifier: str, *, select_parent: bool = False) -> Category:
    value = str(identifier).strip()
    queryset = Category.objects
    if select_parent:
        queryset = queryset.select_related("parent")
    try:
        category_uuid = UUID(value)
    except (TypeError, ValueError, AttributeError):
        return queryset.get(slug=value)
    return queryset.get(Q(pk=category_uuid) | Q(slug=value))
