from urllib.parse import urlencode

from django.core.paginator import Paginator


def paginate(request, queryset, per_page):
    """Returns (page_obj, query) where `query` is the current filter string without `page`."""
    page = Paginator(queryset, per_page).get_page(request.GET.get('page'))
    params = request.GET.copy()
    params.pop('page', None)
    return page, urlencode(params)
