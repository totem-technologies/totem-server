from datetime import timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.messages import get_messages
from django.http import HttpResponseRedirect
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from totem.onboard.tests.factories import OnboardModelFactory
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
from totem.users.models import Feedback, LoginPin, User
from totem.users.tests.factories import KeeperProfileFactory, UserFactory
from totem.users.views import FEEDBACK_SUCCESS_MESSAGE

pytestmark = pytest.mark.django_db


def test_user_update_view(client):
    user = UserFactory(verified=True)
    client.force_login(user)
    response = client.get(reverse("users:profile"))
    assert response.status_code == 200
    response = client.post(
        reverse("users:profile"), {"email": "new@example.com", "name": "New Name", "timezone": "UTC"}
    )
    assert user.email != "new@example.com"
    assert response.status_code == 200  # Response shows success message
    messages = list(get_messages(response.wsgi_request))
    assert len(messages) == 1
    user.refresh_from_db()
    assert user.email == "new@example.com"
    assert user.verified is False


class TestUserRedirectView:
    def test_get_redirect_url(self, client, db):
        user = UserFactory(onboarded=False)
        client.force_login(user)
        url = reverse("users:redirect")
        response = client.get(url)
        assert response.status_code == 302
        assert response.url == reverse("onboard:index")
        OnboardModelFactory(user=user, onboarded=True)
        response = client.get(url)
        assert response.status_code == 302
        assert response.url == reverse("users:dashboard")

    def test_user_index_view_after_login_with_next(self, client, db):
        url = reverse("users:profile")
        user = UserFactory()
        client.force_login(user)
        s = client.session
        s["next"] = url
        s.save()
        response = client.get(reverse("users:index"))
        assert isinstance(response, HttpResponseRedirect)
        assert response.url == reverse("users:profile")

    def test_user_index_view_after_login_with_next_attacker(self, client, db):
        url = "https://attacker.com"
        user = UserFactory()
        client.force_login(user)
        s = client.session
        s["next"] = url
        s.save()
        response = client.get(reverse("users:index"))
        assert isinstance(response, HttpResponseRedirect)
        assert "attacker" not in response.url


class TestUserDetailView:
    def test_authenticated(self, user: User, client):
        user = UserFactory()
        client.force_login(user)
        response = client.get(reverse("users:detail", kwargs={"slug": user.slug}))
        assert response.status_code == 404
        response = client.get(reverse("users:detail", kwargs={"slug": "notreal"}))
        assert response.status_code == 404
        keeper_profile = KeeperProfileFactory()
        response = client.get(reverse("users:detail", kwargs={"slug": keeper_profile.user.slug}))
        assert response.status_code == 200


class TestUserIndexView:
    def test_user_index_view(self, client, db):
        url = reverse("users:profile")
        response = client.get(url)
        assert isinstance(response, HttpResponseRedirect)
        assert response.url == reverse("users:login") + "?next=" + url

        url = reverse("users:index")
        user = UserFactory(onboarded=False)
        client.force_login(user)
        response = client.get(url)
        assert response.status_code == 302
        assert response.url == "/onboard/"
        OnboardModelFactory(user=user, onboarded=True)
        response = client.get(url)
        assert response.status_code == 302
        assert response.url == "/users/dashboard/"


class TestPinVerification:
    def test_verify_pin_success(self, client):
        user = UserFactory(verified=False)
        pin = LoginPin.objects.generate_pin(user)

        response = client.post(reverse("users:verify-pin"), {"email": user.email, "pin": pin.pin})
        assert response.status_code == 302
        assert response.url == reverse("users:redirect")

        user.refresh_from_db()
        assert user.verified is True

    def test_verify_pin_invalid(self, client):
        user = UserFactory(verified=False)
        LoginPin.objects.generate_pin(user)

        response = client.post(
            reverse("users:verify-pin"),
            {"email": user.email, "pin": "000000"},  # Wrong PIN
        )
        assert response.status_code == 200
        assert b"Invalid or expired verification code" in response.content

        user.refresh_from_db()
        assert user.verified is False

    def test_verify_pin_expired(self, client):
        user = UserFactory(verified=False)
        pin = LoginPin.objects.generate_pin(user)
        # Manually set expiration to the past
        pin.expires_at = timezone.now() - timedelta(minutes=30)
        pin.save()

        response = client.post(reverse("users:verify-pin"), {"email": user.email, "pin": pin.pin})
        assert response.status_code == 200
        assert b"Invalid or expired verification code" in response.content

        user.refresh_from_db()
        assert user.verified is False

    def test_verify_pin_nonexistent_user(self, client):
        response = client.post(reverse("users:verify-pin"), {"email": "nonexistent@example.com", "pin": "123456"})
        assert response.status_code == 200
        assert b"Invalid or expired verification code" in response.content

    def test_verify_pin_works_after_resend(self, client):
        # Regression: requesting a second code must not kill the first one.
        user = UserFactory(verified=False)
        first = LoginPin.objects.generate_pin(user)
        LoginPin.objects.generate_pin(user)

        response = client.post(reverse("users:verify-pin"), {"email": user.email, "pin": first.pin})
        assert response.status_code == 302
        assert response.url == reverse("users:redirect")

    def test_verify_pin_redirects_authenticated_user(self, client):
        # A user already logged in (e.g. by a parallel attempt) should not be
        # shown the code form or a spurious "invalid code" error.
        user = UserFactory()
        client.force_login(user)

        response = client.get(reverse("users:verify-pin"))
        assert response.status_code == 302
        assert response.url == reverse("users:redirect")

        response = client.post(reverse("users:verify-pin"), {"email": user.email, "pin": "000000"})
        assert response.status_code == 302
        assert response.url == reverse("users:redirect")

    def test_verify_pin_failure_is_logged_with_reason(self, client, caplog):
        user = UserFactory(verified=False)
        pin = LoginPin.objects.generate_pin(user)
        wrong = "999999" if pin.pin != "999999" else "999998"

        with caplog.at_level("INFO", logger="totem.users.views"):
            client.post(reverse("users:verify-pin"), {"email": user.email, "pin": wrong})

        records = [r for r in caplog.records if getattr(r, "reason", None) is not None]
        assert len(records) == 1
        assert records[0].reason == "mismatch"
        assert records[0].email == user.email

    def test_verify_pin_success_is_logged(self, client, caplog):
        user = UserFactory(verified=False)
        pin = LoginPin.objects.generate_pin(user)

        with caplog.at_level("INFO", logger="totem.users.views"):
            client.post(reverse("users:verify-pin"), {"email": user.email, "pin": pin.pin})

        assert any("PIN login succeeded" in r.message for r in caplog.records)


class UserProfileViewTest(TestCase):
    def setUp(self):
        self.user = user = UserFactory()
        space = SpaceFactory(author=user)
        event = SessionFactory(space=space)
        event.attendees.add(user)
        event.record_join(user)
        space.subscribed.add(user)
        self.client.force_login(user)

    def test_user_profile_view(self):
        url = reverse("users:profile")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "users/profile.html")
        self.assertEqual(response.context["object"], self.user)
        self.assertEqual(len(response.context["subscribed_spaces"]), 1)
        self.assertEqual(len(response.context["session_history"]), 1)
        self.assertEqual(response.context["space_count"], 1)

    def test_profile_history_hides_unpublished_drafts(self):
        # Unpublished spaces are staff-only drafts; they drop out of a normal
        # user's history entirely so there's no listing that 403s on click.
        draft = SessionFactory(space=SpaceFactory(published=False))
        draft.record_join(self.user)
        response = self.client.get(reverse("users:profile"))
        self.assertNotIn(draft, list(response.context["session_history"]))
        self.assertEqual(response.context["space_count"], 1)

    def test_profile_history_staff_sees_unpublished(self):
        staff = UserFactory(is_staff=True)
        draft = SessionFactory(space=SpaceFactory(published=False))
        draft.record_join(staff)
        self.client.force_login(staff)
        response = self.client.get(reverse("users:profile"))
        self.assertIn(draft, list(response.context["session_history"]))


class UserFeedbackViewTest(TestCase):
    def test_user_feedback_view_authenticated(self):
        user = UserFactory()
        self.client.force_login(user)
        response = self.client.post(reverse("users:feedback"), data={"message": "Test feedback"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Feedback.objects.count(), 1)
        feedback = Feedback.objects.first()
        assert feedback
        self.assertEqual(feedback.user, user)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn(FEEDBACK_SUCCESS_MESSAGE, messages)

    def test_user_feedback_view_anonymous(self):
        response = self.client.post(reverse("users:feedback"), data={"message": "Test feedback"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Feedback.objects.count(), 1)
        feedback = Feedback.objects.first()
        assert feedback
        self.assertIsNone(feedback.user)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn(FEEDBACK_SUCCESS_MESSAGE, messages)

    def test_user_feedback_view_invalid_form(self):
        response = self.client.post(reverse("users:feedback"), data={"message": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Feedback.objects.count(), 0)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertNotIn(FEEDBACK_SUCCESS_MESSAGE, messages)

    @patch("totem.users.views.notify_slack")
    def test_user_feedback_notifies_feedback_channel(self, mock_notify_slack):
        user = UserFactory()
        self.client.force_login(user)
        response = self.client.post(reverse("users:feedback"), data={"message": "Test feedback"})
        self.assertEqual(response.status_code, 200)
        mock_notify_slack.assert_called_once()
        self.assertEqual(mock_notify_slack.call_args.kwargs["channel"], settings.SLACK_FEEDBACK_CHANNEL_ID)


class TestDashboard:
    """The dashboard body is the <t-dashboard> mini app (see
    assets/js/components/dashboard.test.tsx for its behavior); the view
    only supplies the shell and greeting."""

    def test_dashboard_200(self, client):
        user = UserFactory()
        client.force_login(user)
        response = client.get(reverse("users:dashboard"))
        assert response.status_code == 200

    def test_dashboard_renders_mini_app(self, client):
        user = UserFactory(name="Chidi Anagonye Jr.")
        client.force_login(user)
        response = client.get(reverse("users:dashboard"))
        content = response.content.decode()
        assert "<t-dashboard" in content
        # the full name as entered, never split into first/last
        assert 'name="Chidi Anagonye Jr."' in content
        # the calendar library must be loaded for the add-to-calendar buttons
        assert "atcb.min.js" in content

    def test_dashboard_name_fallback(self, client):
        user = UserFactory(name="")
        client.force_login(user)
        response = client.get(reverse("users:dashboard"))
        assert 'name="friend"' in response.content.decode()


class TestDeleteUser:
    def test_delete_user(self, client):
        user = UserFactory()
        client.force_login(user)
        response = client.post(reverse("users:profile-delete"))
        assert response.status_code == 302
        assert response.url == reverse("pages:home")
        with pytest.raises(User.DoesNotExist):
            user.refresh_from_db()


class TestLogoutView:
    def test_get_shows_confirmation_without_logging_out(self, client):
        user = UserFactory()
        client.force_login(user)
        response = client.get(reverse("users:logout"))
        assert response.status_code == 200
        assert "_auth_user_id" in client.session

    def test_post_logs_out_and_redirects_home(self, client):
        user = UserFactory()
        client.force_login(user)
        response = client.post(reverse("users:logout"))
        assert response.status_code == 302
        assert response.url == reverse("pages:home")
        assert "_auth_user_id" not in client.session


@pytest.mark.parametrize("path", ["/accounts/signup/", "/accounts/login/", "/accounts/password/reset/"])
def test_password_account_routes_are_gone(client, path):
    response = client.get(path)
    assert response.status_code == 404
