from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from totem.notifications.models import FCMDevice
from totem.notifications.notifications import (
    Notification,
    missed_session_notification,
    session_advertisement_notification,
    session_starting_notification,
)
from totem.notifications.schemas import NotificationType, SessionNotificationPayload
from totem.spaces.models import Session
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
from totem.users.models import User
from totem.users.tests.factories import UserFactory


@pytest.mark.parametrize(
    ("builder", "kind", "title", "message"),
    [
        (
            session_starting_notification,
            "session_starting",
            "🚨 Your Space is starting soon!",
            "Space title",
        ),
        (
            session_advertisement_notification,
            "session_advertisement",
            "New Space Available: Session title",
            "A new session by Author has been posted. Reserve a spot now!",
        ),
        (
            missed_session_notification,
            "missed_session",
            "We missed you!",
            "We missed you at the Session title session.",
        ),
    ],
)
def test_session_notification_payload_and_delivery(
    builder: Callable[[Session, User], Notification],
    kind: str,
    title: str,
    message: str,
) -> None:
    user = UserFactory.build()
    space = SpaceFactory.build(title="Space title", slug="space_slug", author__name="Author")
    session = SessionFactory.build(space=space, title="Session title", slug="session-slug")

    notification = builder(session, user)

    assert isinstance(notification.payload, SessionNotificationPayload)
    with patch("totem.notifications.notifications.notify_users") as send:
        notification.send()
    send.assert_called_once_with(
        users=[user],
        title=title,
        body=message,
        data=SessionNotificationPayload(
            type=NotificationType(kind), space_slug="space_slug", session_slug="session-slug"
        ),
    )


@pytest.mark.django_db
def test_session_notification_reaches_firebase() -> None:
    user = UserFactory()
    FCMDevice.objects.create(user=user, fid="installation-id")
    space = SpaceFactory.build(title="Space title", slug="space-slug")
    session = SessionFactory.build(space=space, slug="session-slug")

    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch(
            "totem.notifications.services.messaging.send_each",
            return_value=SimpleNamespace(responses=[SimpleNamespace(success=True, exception=None)]),
        ) as send_each,
    ):
        session_starting_notification(session, user).send()

    send_each.assert_called_once()
    message = send_each.call_args.args[0][0]
    assert message.fid == "installation-id"
    assert message.data == {"type": "session_starting", "space_slug": "space-slug", "session_slug": "session-slug"}
    assert message.notification.title == "🚨 Your Space is starting soon!"
    assert message.notification.body == "Space title"


def test_advertisement_uses_fallback_title() -> None:
    space = SpaceFactory.build(subtitle="Fallback")
    session = SessionFactory.build(space=space, title="")
    notification = session_advertisement_notification(session, UserFactory.build())

    assert notification.title == "New Space Available: Fallback"
