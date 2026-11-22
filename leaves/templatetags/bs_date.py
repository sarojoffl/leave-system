from django import template
from leaves.bs_convert import ad_to_bs_display

register = template.Library()


@register.filter
def to_bs(value, include_year=True):
    try:
        d = value.date() if hasattr(value, 'date') else value
        return ad_to_bs_display(d, include_year=bool(include_year))
    except (ValueError, AttributeError):
        return value


@register.filter
def to_bs_short(value):
    try:
        d = value.date() if hasattr(value, 'date') else value
        return ad_to_bs_display(d, include_year=False)
    except (ValueError, AttributeError):
        return value


@register.simple_tag(takes_context=True)
def param_replace(context, **kwargs):
    """
    Return encoded URL parameters that are the same as current request's
    parameters, only with specified GET parameters added or updated.
    """
    d = context['request'].GET.copy()
    for k, v in kwargs.items():
        d[k] = v
    for k in [k for k, v in d.items() if not v]:
        del d[k]
    return d.urlencode()