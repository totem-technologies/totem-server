import json
import zoneinfo
from contextvars import ContextVar
from typing import TYPE_CHECKING

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponseNotFound
from django.middleware.csrf import get_token
from django.utils import timezone

if TYPE_CHECKING:
    from totem.users.models import User


_messaging_request_active: ContextVar[bool] = ContextVar("messaging_request_active", default=False)


def is_messaging_request_active() -> bool:
    return _messaging_request_active.get()


class EnsureCsrfCookie:
    """Always send the csrftoken cookie so the JS frontend can read it.

    Forms are submitted by JS (see assets/js/libs/bot.ts and postData.ts) which
    echoes the cookie value back as the CSRF token, and pages don't render a
    {% csrf_token %} tag. CSRF_COOKIE_HTTPONLY is False so the cookie is readable.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        get_token(request)
        return self.get_response(request)


def robotnoindex(get_response):
    def middleware(request: HttpRequest):
        response = get_response(request)

        if settings.ROBOTS_NO_INDEX:
            response["X-Robots-Tag"] = "noindex, nofollow, noarchive, nosnippet, notranslate, noimageindex"

        return response

    return middleware


class TimezoneMiddleware:
    """Set the timezone for the request based on the authenticated user's timezone or the timezone cookie."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        tzname: zoneinfo.ZoneInfo | None = None
        detected_tzname: zoneinfo.ZoneInfo | None = None
        try:
            detected_tzname = zoneinfo.ZoneInfo(request.COOKIES.get("totem_timezone"))
        except (zoneinfo.ZoneInfoNotFoundError, TypeError):
            pass
        user: "User" = request.user
        if user.is_authenticated and user.timezone:
            tzname = user.timezone
        if detected_tzname is not None and detected_tzname != tzname:
            tzname = detected_tzname
            if user.is_authenticated:
                user.timezone = tzname
                user.save()
        if tzname:
            timezone.activate(tzname)
        else:
            timezone.deactivate()
        return self.get_response(request)


class MessagingPrivacyMiddleware:
    """Apply private response caching and redact messaging validation input."""

    prefix = "/api/mobile/protected/messages"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        path = request.path_info
        if path != self.prefix and not path.startswith(f"{self.prefix}/"):
            return self.get_response(request)

        token = _messaging_request_active.set(True)
        try:
            request.sensitive_post_parameters = "__ALL__"
            response = (
                HttpResponseNotFound()
                if getattr(request, "impersonator", None) is not None
                else self.get_response(request)
            )
            if response.status_code == 422:
                try:
                    payload = json.loads(response.content)
                except (TypeError, ValueError):
                    payload = None
                if isinstance(payload, dict) and isinstance(payload.get("detail"), list):
                    safe_details = [
                        {key: error[key] for key in ("loc", "msg", "type") if key in error}
                        for error in payload["detail"]
                        if isinstance(error, dict)
                    ]
                    response.content = json.dumps({"detail": safe_details}).encode()
                    response["Content-Type"] = "application/json"
                    if "Content-Length" in response:
                        response["Content-Length"] = str(len(response.content))

            response["Cache-Control"] = "private, no-store, no-cache, max-age=0, must-revalidate"
            response["Pragma"] = "no-cache"
            response["Expires"] = "0"
            return response
        finally:
            _messaging_request_active.reset(token)


class CDNGuard:
    """Raise a 404 if a request is made from DJANGO_STATIC_HOST for any URL except for the /static/ directory."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.get_host() == settings.STATIC_HOST:
            if not request.build_absolute_uri().startswith(settings.STATIC_URL):
                raise Http404
        return self.get_response(request)
