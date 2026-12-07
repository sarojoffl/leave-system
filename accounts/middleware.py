# accounts/middleware.py
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from accounts.maintenance import get_maintenance_info


class MaintenanceModeMiddleware:
    """
    When maintenance mode is active (maintenance.flag exists):
    - Always allows biometric iClock endpoints (/iclock/), static files, /admin/, and auth login/logout.
    - Allows authenticated managers / system admins / superusers to browse & verify the site.
    - Returns HTTP 503 with a maintenance screen (or JSON for API requests) for everyone else.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        info = get_maintenance_info()
        if info is not None:
            path = request.path
            static_prefix = "/" + (getattr(settings, "STATIC_URL", "/static/") or "/static/").lstrip("/")
            exempt_paths = {
                reverse("login"),
                reverse("logout"),
                reverse("password_reset"),
                reverse("password_reset_done"),
                reverse("password_reset_complete"),
            }

            is_exempt_path = (
                path.startswith("/iclock/")
                or path.startswith(static_prefix)
                or path.startswith("/admin/")
                or path.startswith("/accounts/reset/")
                or path in exempt_paths
            )

            user = getattr(request, "user", None)
            is_privileged_user = bool(
                user is not None
                and user.is_authenticated
                and (user.is_superuser or getattr(user, "has_management_access", False))
            )

            if not is_exempt_path and not is_privileged_user:
                wants_json = (
                    path.startswith("/leaves/api/")
                    or request.headers.get("X-Requested-With") == "XMLHttpRequest"
                    or "application/json" in request.headers.get("Accept", "")
                )
                if wants_json:
                    return JsonResponse(
                        {
                            "maintenance": True,
                            "error": info["message"],
                            "eta": info["eta"],
                        },
                        status=503,
                    )

                response = render(
                    request,
                    "accounts/maintenance.html",
                    {"maintenance": info},
                    status=503,
                )
                response["Retry-After"] = "300"
                return response

        return self.get_response(request)


class ForcePasswordChangeMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        exempt = {reverse("change_password"), reverse("logout")}
        if (
            request.user.is_authenticated
            and getattr(request.user, "must_change_password", False)
            and request.path not in exempt
        ):
            return redirect("change_password")
        return self.get_response(request)
