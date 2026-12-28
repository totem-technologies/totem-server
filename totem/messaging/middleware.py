import json
from contextvars import ContextVar

from django.http import HttpRequest, HttpResponseNotFound

_messaging_request_active: ContextVar[bool] = ContextVar("messaging_request_active", default=False)
MESSAGING_API_PREFIX = "/api/mobile/protected/messages"


def is_messaging_request_active() -> bool:
    return _messaging_request_active.get()


class MessagingPrivacyMiddleware:
    """Apply private response caching and redact messaging validation input."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        path = request.path_info
        if path != MESSAGING_API_PREFIX and not path.startswith(f"{MESSAGING_API_PREFIX}/"):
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
