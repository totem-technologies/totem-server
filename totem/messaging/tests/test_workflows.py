from uuid import uuid4

import pytest
from django.test import Client
from django.urls import reverse

from totem.messaging.models import Conversation, Message
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


def test_recipients_are_limited_to_eligible_relationships_and_omit_email():
    keeper = KeeperProfileFactory().user
    participant = UserFactory(name="Participant")
    unrelated = KeeperProfileFactory().user
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    client = Client()
    client.force_login(participant)

    response = client.get(reverse("mobile-api:messages_recipients"))

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["slug"] for item in items] == [keeper.slug]
    assert items[0]["role"] == "keeper"
    assert items[0]["can_message"] is True
    assert "email" not in items[0]
    assert unrelated.slug not in {item["slug"] for item in items}


def test_session_participants_and_profile_are_keeper_only_and_use_real_stats():
    keeper = KeeperProfileFactory().user
    participant = UserFactory(name="Riley")
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    session.joined.add(participant)
    client = Client()
    client.force_login(keeper)

    participants_url = reverse("mobile-api:messages_session_participants", kwargs={"session_slug": session.slug})
    response = client.get(participants_url)

    assert response.status_code == 200
    data = response.json()
    assert data["total_eligible_participant_count"] == 1
    assert data["items"][0]["slug"] == participant.slug
    assert data["items"][0]["attended_this_session"] is True
    assert data["items"][0]["attended"] == 1
    assert "email" not in data["items"][0]

    profile = client.get(f"{participants_url}/{participant.slug}")
    assert profile.status_code == 200
    assert profile.json()["email"] == participant.email

    outsider = Client()
    outsider.force_login(UserFactory(is_staff=True))
    denied = outsider.get(participants_url)
    assert denied.status_code == 404


def test_bulk_session_message_fans_out_privately_and_retries_once():
    keeper = KeeperProfileFactory().user
    participants = [UserFactory() for _ in range(3)]
    session = SessionFactory(space__author=keeper)
    session.attendees.add(*participants)
    client = Client()
    client.force_login(keeper)
    participants_url = reverse("mobile-api:messages_session_participants", kwargs={"session_slug": session.slug})
    audience_version = client.get(participants_url).json()["audience_version"]
    url = reverse("mobile-api:messages_session_send", kwargs={"session_slug": session.slug})
    payload = {
        "body": "Session details",
        "client_request_id": str(uuid4()),
        "audience_version": audience_version,
        "all_recipients": True,
        "excluded_recipient_slugs": [participants[1].slug],
    }

    first = client.post(url, data=payload, content_type="application/json")
    retry = client.post(url, data=payload, content_type="application/json")

    assert first.status_code == 200
    assert first.json()["sent_count"] == 2
    assert retry.status_code == 200
    assert retry.json()["sent_count"] == 2
    assert Conversation.objects.filter(keeper=keeper).count() == 2
    assert Message.objects.filter(conversation__keeper=keeper).count() == 2
    assert not Conversation.objects.filter(keeper=keeper, participant=participants[1]).exists()

    for recipient in (participants[0], participants[2]):
        recipient_client = Client()
        recipient_client.force_login(recipient)
        inbox = recipient_client.get(reverse("mobile-api:messages_conversations")).json()
        assert len(inbox["items"]) == 1
        assert inbox["items"][0]["peer"]["slug"] == keeper.slug


def test_bulk_selected_recipients_are_independent_and_exclude_unselected_users():
    keeper = KeeperProfileFactory().user
    participants = [UserFactory() for _ in range(3)]
    session = SessionFactory(space__author=keeper)
    session.attendees.add(*participants)
    client = Client()
    client.force_login(keeper)
    participants_url = reverse("mobile-api:messages_session_participants", kwargs={"session_slug": session.slug})
    version = client.get(participants_url).json()["audience_version"]

    response = client.post(
        reverse("mobile-api:messages_session_send", kwargs={"session_slug": session.slug}),
        data={
            "body": "Selected recipients only",
            "client_request_id": str(uuid4()),
            "audience_version": version,
            "recipient_slugs": [participants[0].slug, participants[2].slug],
        },
        content_type="application/json",
    )

    assert response.status_code == 200
    assert response.json()["sent_count"] == 2
    assert set(Conversation.objects.filter(keeper=keeper).values_list("participant_id", flat=True)) == {
        participants[0].pk,
        participants[2].pk,
    }
    assert Message.objects.filter(conversation__keeper=keeper).count() == 2


def test_bulk_rejects_stale_audience_and_invalid_subset_atomically():
    keeper = KeeperProfileFactory().user
    first = UserFactory()
    late_attendee = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(first)
    client = Client()
    client.force_login(keeper)
    participants_url = reverse("mobile-api:messages_session_participants", kwargs={"session_slug": session.slug})
    version = client.get(participants_url).json()["audience_version"]
    session.attendees.add(late_attendee)
    url = reverse("mobile-api:messages_session_send", kwargs={"session_slug": session.slug})
    base = {
        "body": "Notice",
        "client_request_id": str(uuid4()),
        "audience_version": version,
    }

    stale = client.post(
        url,
        data=base | {"all_recipients": True},
        content_type="application/json",
    )
    assert stale.status_code == 409
    assert Message.objects.count() == 0

    current_version = client.get(participants_url).json()["audience_version"]
    invalid_subset = client.post(
        url,
        data=base
        | {
            "client_request_id": str(uuid4()),
            "audience_version": current_version,
            "recipient_slugs": [first.slug, UserFactory().slug],
        },
        content_type="application/json",
    )
    assert invalid_subset.status_code == 422
    assert Message.objects.count() == 0
