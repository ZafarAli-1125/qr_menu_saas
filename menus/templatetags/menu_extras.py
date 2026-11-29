from django import template

register = template.Library()


@register.filter
def currency(value):
    """Format a decimal/number cleanly as currency."""
    if value is None or value == '':
        return ''
    try:
        num = float(value)
        if num.is_integer():
            return f'PKR {int(num)}'
        return f'PKR {num:,.2f}'
    except (ValueError, TypeError):
        return f'PKR {value}'
