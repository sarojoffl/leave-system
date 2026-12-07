from django.conf import settings

from .maintenance import get_maintenance_info
from .utils import get_view_mode


def view_mode(request):
    if not request.user.is_authenticated:
        return {}
    is_proxy_logger = request.user.username in getattr(settings, "STAFF_MOVEMENT_PROXY_LOGGER_USERNAMES", [])
    maintenance_info = get_maintenance_info()
    return {
        "view_mode": get_view_mode(request),
        "is_proxy_logger": is_proxy_logger,
        "maintenance_mode_active": maintenance_info is not None,
        "maintenance_info": maintenance_info,
    }
