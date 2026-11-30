from .models import DashboardThemeSelection, Order, Restaurant
from .prism_themes import resolve_prism_preset


def dashboard_context(request):
    """
    Provides the active Glassy Prism theme + color type (including body class
    and CSS custom properties), all restaurants for the switcher, and the
    currently selected restaurant across all dashboard templates.
    """
    if not request.user.is_authenticated:
        resolved = resolve_prism_preset(
            DashboardThemeSelection.THEME_AURORA_FROST,
            DashboardThemeSelection.COLOR_GLACIER_INDIGO,
        )
        return {
            'active_dashboard_theme': resolved['theme'],
            'active_dashboard_color': resolved['color_type'],
            'active_dashboard_theme_class': resolved['body_classes'],
            'active_dashboard_theme_label': resolved['theme_meta']['name'],
            'active_dashboard_color_label': resolved['color_meta']['label'],
            'dashboard_prism_vars': resolved['css_vars'],
            'dashboard_body_style': resolved['body_style'],
            'all_restaurants': [],
            'active_restaurant': None,
            'pending_orders_count': 0,
            'sidebar_pending_orders_count': 0,
            'latest_order_id': 0,
        }

    config = DashboardThemeSelection.get_active_config()
    resolved = resolve_prism_preset(config.theme, config.color_type)

    if (
        request.session.get('dashboard_theme') != resolved['theme']
        or request.session.get('dashboard_color_type') != resolved['color_type']
    ):
        request.session['dashboard_theme'] = resolved['theme']
        request.session['dashboard_color_type'] = resolved['color_type']

    restaurants = list(Restaurant.objects.filter(owner=request.user))
    active_restaurant = None
    active_id = request.session.get('active_restaurant_id')
    if active_id:
        active_restaurant = next((r for r in restaurants if r.id == active_id), None)
    if active_restaurant is None and restaurants:
        active_restaurant = restaurants[0]
        request.session['active_restaurant_id'] = active_restaurant.id

    pending_orders_count = 0
    latest_order_id = 0
    if active_restaurant:
        pending_orders_count = active_restaurant.orders.filter(
            status=Order.STATUS_PENDING,
        ).count()
        latest_order_id = (
            active_restaurant.orders.order_by('-id').values_list('id', flat=True).first()
            or 0
        )

    return {
        'active_dashboard_theme': resolved['theme'],
        'active_dashboard_color': resolved['color_type'],
        'active_dashboard_theme_class': resolved['body_classes'],
        'active_dashboard_theme_label': resolved['theme_meta']['name'],
        'active_dashboard_color_label': resolved['color_meta']['label'],
        'dashboard_prism_vars': resolved['css_vars'],
        'dashboard_body_style': resolved['body_style'],
        'all_restaurants': restaurants,
        'active_restaurant': active_restaurant,
        'pending_orders_count': pending_orders_count,
        'sidebar_pending_orders_count': pending_orders_count,
        'latest_order_id': latest_order_id,
    }
