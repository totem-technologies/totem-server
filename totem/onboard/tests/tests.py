# Create your tests here.
from datetime import datetime
from unittest.mock import patch

import pytest
from django.urls import reverse

from totem.onboard.tests.factories import OnboardModelFactory
from totem.onboard.views import OnboardForm
from totem.users.tests.factories import UserFactory
from totem.utils.utils import full_url

pytestmark = pytest.mark.django_db


def test_onboard_form_valid(db):
    user = UserFactory(onboarded=False)
    form_data = {
        "name": "John",
        "age": 25,
        "hopes": "I hope to learn a lot!",
    }
    form = OnboardForm(data=form_data)
    onboard = OnboardModelFactory(user=user)
    assert form.is_valid()
    form.save(user=user, onboard=onboard)
    assert user.name == "John"
    assert onboard.year_born == datetime.now().year - 25
    assert onboard.hopes == "I hope to learn a lot!"
    assert onboard.onboarded is True


def test_onboard_form_invalid(db):
    form_data = {
        "name": "",
        "age": 10,
        "hopes": "I hope to learn a lot!",
    }
    form = OnboardForm(data=form_data)
    assert not form.is_valid()
    assert "name" in form.errors
    assert "age" in form.errors
    assert "hopes" not in form.errors


def test_onboard_slack_notification_links_user_and_onboard_admin(db):
    user = UserFactory(onboarded=False)
    onboard = OnboardModelFactory(user=user)
    form = OnboardForm(data={"name": "John", "age": 25})
    assert form.is_valid()
    with patch("totem.onboard.views.notify_slack") as mock_notify_slack:
        form.save(user=user, onboard=onboard)
    message = mock_notify_slack.call_args.args[0]
    user_url = full_url(user.get_admin_url())
    onboard_url = full_url(reverse("admin:onboard_onboardmodel_change", args=(onboard.pk,)))
    assert f"<{user_url}|John>" in message
    assert f"<{onboard_url}|onboarded>" in message
