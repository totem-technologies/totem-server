# tests/test_middleware.py
import zoneinfo
from unittest.mock import Mock

import pytest
from django.contrib.auth import get_user_model
from django.http import HttpRequest, HttpResponseNotFound
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from totem.messaging.middleware import MessagingPrivacyMiddleware
from totem.users.tests.factories import UserFactory
from totem.utils.middleware import TimezoneMiddleware

User = get_user_model()


def test_messaging_api_error_response_is_not_cached():
    middleware = MessagingPrivacyMiddleware(lambda request: HttpResponseNotFound())

    response = middleware(RequestFactory().get("/api/mobile/protected/messages/not-a-route"))

    assert response.status_code == 404
    assert response["Cache-Control"] == "private, no-store, no-cache, max-age=0, must-revalidate"


def test_non_messaging_error_response_cache_headers_are_unchanged():
    middleware = MessagingPrivacyMiddleware(lambda request: HttpResponseNotFound())

    response = middleware(RequestFactory().get("/not-a-messaging-endpoint"))

    assert response.status_code == 404
    assert "Cache-Control" not in response


def test_impersonated_messaging_request_is_hidden():
    middleware = MessagingPrivacyMiddleware(lambda request: pytest.fail("view must not run"))
    request = RequestFactory().get("/api/mobile/protected/messages/conversations")
    request.impersonator = object()

    response = middleware(request)

    assert response.status_code == 404
    assert response["Cache-Control"] == "private, no-store, no-cache, max-age=0, must-revalidate"


@pytest.mark.django_db
def test_csrf_cookie_always_set(client):
    """The frontend reads the csrftoken cookie to authorize POSTs (see bot.ts and
    postData.ts). The login page renders no {% csrf_token %} tag, so the cookie
    must be guaranteed by middleware rather than as a template side effect."""
    response = client.get(reverse("users:login"))
    assert "csrftoken" in response.cookies


@pytest.fixture
def mock_request():
    request = HttpRequest()
    request.COOKIES = {}
    request.user = Mock()
    request.user.is_authenticated = False
    return request


@pytest.fixture
def middleware():
    return TimezoneMiddleware(get_response=lambda r: None)


def test_timezone_middleware_no_timezone_info(middleware, mock_request):
    """Test middleware when no timezone information is available"""
    middleware(mock_request)
    assert timezone.get_current_timezone() == zoneinfo.ZoneInfo("UTC")


def test_timezone_middleware_with_cookie(middleware, mock_request):
    """Test middleware with timezone cookie"""
    mock_request.COOKIES["totem_timezone"] = "America/New_York"
    middleware(mock_request)
    assert timezone.get_current_timezone() == zoneinfo.ZoneInfo("America/New_York")


def test_timezone_middleware_with_invalid_cookie(middleware, mock_request):
    """Test middleware with invalid timezone cookie"""
    mock_request.COOKIES["totem_timezone"] = "Invalid/Timezone"
    middleware(mock_request)
    assert timezone.get_current_timezone() == zoneinfo.ZoneInfo("UTC")


def test_timezone_middleware_with_authenticated_user(middleware, mock_request):
    """Test middleware with authenticated user having timezone set"""
    mock_request.user.is_authenticated = True
    mock_request.user.timezone = zoneinfo.ZoneInfo("Europe/London")
    middleware(mock_request)
    assert timezone.get_current_timezone() == zoneinfo.ZoneInfo("Europe/London")


def test_timezone_middleware_authenticated_user_no_timezone(middleware, mock_request):
    """Test middleware with authenticated user but no timezone set"""
    mock_request.user.is_authenticated = True
    mock_request.user.timezone = None
    mock_request.COOKIES["totem_timezone"] = "Asia/Tokyo"

    middleware(mock_request)

    assert timezone.get_current_timezone() == zoneinfo.ZoneInfo("Asia/Tokyo")
    assert mock_request.user.timezone == zoneinfo.ZoneInfo("Asia/Tokyo")
    mock_request.user.save.assert_called_once()


def test_timezone_middleware_authenticated_user_updates_timezone(middleware, mock_request):
    """Test middleware updates authenticated user's timezone from cookie"""
    mock_request.user.is_authenticated = True
    mock_request.user.timezone = None
    mock_request.COOKIES["totem_timezone"] = "Australia/Sydney"

    middleware(mock_request)

    assert mock_request.user.timezone == zoneinfo.ZoneInfo("Australia/Sydney")
    mock_request.user.save.assert_called_once()


def test_timezone_middleware_authenticated_user_updates_timezone_with_timezone_set(middleware, mock_request):
    """Test middleware updates authenticated user's timezone from cookie"""
    mock_request.user.is_authenticated = True
    mock_request.user.timezone = zoneinfo.ZoneInfo("Asia/Tokyo")
    mock_request.COOKIES["totem_timezone"] = "Australia/Sydney"

    middleware(mock_request)

    assert mock_request.user.timezone == zoneinfo.ZoneInfo("Australia/Sydney")
    mock_request.user.save.assert_called_once()


@pytest.mark.django_db
def test_timezone_middleware_integration():
    """Integration test with actual User model"""
    user = UserFactory(email="test@example.com")
    user.timezone = zoneinfo.ZoneInfo("Europe/Paris")
    user.save()

    request = HttpRequest()
    request.user = user

    middleware = TimezoneMiddleware(get_response=lambda r: None)
    middleware(request)

    assert timezone.get_current_timezone() == zoneinfo.ZoneInfo("Europe/Paris")
