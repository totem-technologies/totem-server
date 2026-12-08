from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from totem.messaging.models import BulkMessageRequest, Conversation, Message, MessagingRateLimit
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


def _post_session_message(client: Client, session, payload: dict):
    return client.post(
        reverse("mobile-api:messages_session_send", kwargs={"session_slug": session.slug}),
        data=payload,
        content_type="application/json",
    )


class TestRecipientDiscovery:
    def test_recipient_pages_are_keyset_ordered_with_latest_session_metadata(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory(name=f"Recipient {index:02}") for index in range(24)]
        base = timezone.now()
        for index, participant in enumerate(participants):
            session = SessionFactory(
                space__author=keeper,
                title="",
                space__title=f"Space {index:02}",
                start=base + timedelta(minutes=index),
            )
            session.attendees.add(participant)
        latest = SessionFactory(
            space__author=keeper,
            title="",
            space__title="Fallback Space Title",
            start=base + timedelta(days=1),
        )
        latest.attendees.add(participants[0])
        client = Client()
        client.force_login(keeper)
        url = reverse("mobile-api:messages_recipients")

        with CaptureQueriesContext(connection) as first_queries:
            first = client.get(url, {"limit": 10}).json()
        with CaptureQueriesContext(connection) as second_queries:
            second = client.get(url, {"limit": 10, "cursor": first["next_cursor"]}).json()
        with CaptureQueriesContext(connection) as third_queries:
            third = client.get(url, {"limit": 10, "cursor": second["next_cursor"]}).json()
        items = first["items"] + second["items"] + third["items"]

        assert len(items) == 24
        assert len({item["slug"] for item in items}) == 24
        assert len(first_queries) == len(second_queries) == len(third_queries)
        assert [item["relevant_session"]["start"] for item in items] == sorted(
            (item["relevant_session"]["start"] for item in items), reverse=True
        )
        first_recipient = next(item for item in items if item["slug"] == participants[0].slug)
        assert first_recipient["relevant_session"]["slug"] == latest.slug
        assert first_recipient["relevant_session"]["title"] == "Fallback Space Title"

    def test_recipient_search_paginates_in_database_without_an_exact_count(self):
        keeper = KeeperProfileFactory().user
        participants = [
            UserFactory(name="Match Older"),
            UserFactory(name="Match Newer"),
            UserFactory(name="Different Name"),
        ]
        base = timezone.now()
        for index, participant in enumerate(participants):
            session = SessionFactory(space__author=keeper, start=base + timedelta(minutes=index))
            session.attendees.add(participant)
        client = Client()
        client.force_login(keeper)
        url = reverse("mobile-api:messages_recipients")

        first = client.get(url, {"search": "Match", "limit": 1}).json()
        second = client.get(url, {"search": "Match", "limit": 1, "cursor": first["next_cursor"]}).json()

        assert [item["name"] for item in first["items"] + second["items"]] == ["Match Newer", "Match Older"]
        assert first["next_cursor"]
        assert second["next_cursor"] is None
        assert "total_count" not in first

    def test_recipient_deleted_between_selection_and_serialization_is_ignored(self, monkeypatch):
        from totem.messaging import api
        from totem.users.models import User

        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        client = Client()
        client.force_login(keeper)
        original_recipient_page = api.recipient_page

        def delete_after_selection(*args, **kwargs):
            result = original_recipient_page(*args, **kwargs)
            User.objects.filter(pk=participant.pk).delete()
            return result

        monkeypatch.setattr(api, "recipient_page", delete_after_selection)
        response = client.get(reverse("mobile-api:messages_recipients"))

        assert response.status_code == 200
        assert response.json()["items"] == []

    def test_recipients_are_limited_to_eligible_relationships_and_omit_email(self):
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
        assert "role" not in items[0]
        assert "can_message" not in items[0]
        assert "email" not in items[0]
        assert unrelated.slug not in {item["slug"] for item in items}

    def test_keeper_recipient_discovery_excludes_session_bans_by_slug(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        from totem.rooms.models import Room

        room = Room.objects.get_or_create_for_session(session)
        room.banned_participants = [participant.slug]
        room.save()
        client = Client()
        client.force_login(keeper)

        response = client.get(reverse("mobile-api:messages_recipients"))

        assert response.status_code == 200
        assert participant.slug not in {item["slug"] for item in response.json()["items"]}


class TestSessionParticipants:
    def test_session_participants_and_profile_are_keeper_only_and_use_real_stats(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory(name="Riley")
        previous_participant = UserFactory(name="Jordan")
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        session.joined.add(participant, previous_participant)
        client = Client()
        client.force_login(keeper)

        participants_url = reverse("mobile-api:messages_session_participants", kwargs={"session_slug": session.slug})
        response = client.get(participants_url)

        assert response.status_code == 200
        data = response.json()
        assert data["total_eligible_participant_count"] == 1
        assert data["items"][0]["slug"] == participant.slug
        assert data["items"][0]["attended_this_session"] is True
        assert data["items"][0]["session_count"] == 1
        assert data["items"][0]["date_joined"]
        assert "email" not in data["items"][0]
        assert "attendance_percent" not in data["items"][0]
        assert "banned" not in data["items"][0]
        searched = client.get(participants_url, {"search": "not a participant"}).json()
        assert searched["total_eligible_participant_count"] == 1
        assert searched["total_matching_participant_count"] == 0

        joined = client.get(participants_url, {"audience": "joined"}).json()
        joined_items = {item["slug"]: item for item in joined["items"]}
        assert set(joined_items) == {participant.slug, previous_participant.slug}
        assert joined_items[participant.slug]["registered"] is True
        assert joined_items[previous_participant.slug]["registered"] is False
        assert joined_items[previous_participant.slug]["attended_this_session"] is True
        assert joined_items[previous_participant.slug]["session_count"] == 1

        profile = client.get(f"{participants_url}/{participant.slug}")
        assert profile.status_code == 200
        assert profile.json()["email"] == participant.email

        outsider = Client()
        outsider.force_login(UserFactory(is_staff=True))
        denied = outsider.get(participants_url)
        assert denied.status_code == 404


class TestBulkMessagingWorkflows:
    def test_bulk_session_message_fans_out_privately_and_retries_once(self):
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
        assert MessagingRateLimit.objects.get(user=keeper, scope="bulk_send").request_count == 1
        conflict = client.post(
            url,
            data=payload | {"body": "different content"},
            content_type="application/json",
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"] == "idempotency_conflict"
        assert Conversation.objects.filter(keeper=keeper).count() == 2
        assert Message.objects.filter(conversation__keeper=keeper).count() == 2
        assert not Conversation.objects.filter(keeper=keeper, participant=participants[1]).exists()

        for recipient in (participants[0], participants[2]):
            recipient_client = Client()
            recipient_client.force_login(recipient)
            inbox = recipient_client.get(reverse("mobile-api:messages_conversations")).json()
            assert len(inbox["items"]) == 1
            assert inbox["items"][0]["peer"]["slug"] == keeper.slug

    def test_bulk_send_uses_validated_audience_for_existing_empty_conversation(self, monkeypatch):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        Conversation.objects.create(keeper=keeper, participant=participant)
        client = Client()
        client.force_login(keeper)
        participants_url = reverse("mobile-api:messages_session_participants", kwargs={"session_slug": session.slug})
        version = client.get(participants_url).json()["audience_version"]

        def unexpected_eligibility_query(*args, **kwargs):
            pytest.fail("Bulk send repeated relationship eligibility lookup for a validated audience member")

        monkeypatch.setattr("totem.messaging.policy.eligible_peer_ids", unexpected_eligibility_query)
        response = _post_session_message(
            client,
            session,
            {
                "body": "Reminder",
                "client_request_id": str(uuid4()),
                "audience_version": version,
                "recipient_slugs": [participant.slug],
            },
        )

        assert response.status_code == 200
        assert response.json()["sent_count"] == 1

    def test_bulk_rejects_stale_audience_and_invalid_subset_atomically(self):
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
        assert stale.json()["detail"] == "audience_changed"
        assert invalid_subset.json()["detail"] == "invalid_recipient_selection"

    def test_large_session_audience_allows_small_selected_and_excluded_subsets(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(101)]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        client = Client()
        client.force_login(keeper)
        participants_url = reverse("mobile-api:messages_session_participants", kwargs={"session_slug": session.slug})
        version = client.get(participants_url).json()["audience_version"]
        send_url = reverse("mobile-api:messages_session_send", kwargs={"session_slug": session.slug})

        selected = client.post(
            send_url,
            data={
                "body": "Selected subset",
                "client_request_id": str(uuid4()),
                "audience_version": version,
                "recipient_slugs": [participants[0].slug, participants[2].slug],
            },
            content_type="application/json",
        )
        excluded = client.post(
            send_url,
            data={
                "body": "All except exclusions",
                "client_request_id": str(uuid4()),
                "audience_version": version,
                "all_recipients": True,
                "excluded_recipient_slugs": [participant.slug for participant in participants[2:]],
            },
            content_type="application/json",
        )

        assert selected.status_code == 200
        assert selected.json()["sent_count"] == 2
        assert excluded.status_code == 200, excluded.content
        assert excluded.json()["sent_count"] == 2
        over_limit = client.post(
            send_url,
            data={
                "body": "Too many",
                "client_request_id": str(uuid4()),
                "audience_version": version,
                "all_recipients": True,
            },
            content_type="application/json",
        )
        assert over_limit.status_code == 422
        assert over_limit.json()["detail"] == "audience_limit_exceeded"
        assert set(Conversation.objects.filter(keeper=keeper).values_list("participant_id", flat=True)) == {
            participants[0].pk,
            participants[1].pk,
            participants[2].pk,
        }
        assert Message.objects.filter(conversation__keeper=keeper).count() == 4

    @pytest.mark.parametrize("change", ["unregister", "deactivate"])
    def test_identical_bulk_retry_survives_recipient_leaving_the_audience(self, change: str):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        client = Client()
        client.force_login(keeper)
        participants_url = reverse("mobile-api:messages_session_participants", kwargs={"session_slug": session.slug})
        version = client.get(participants_url).json()["audience_version"]
        payload = {
            "body": "Reminder",
            "client_request_id": str(uuid4()),
            "audience_version": version,
            "recipient_slugs": [participant.slug],
        }

        first = _post_session_message(client, session, payload)
        assert first.status_code == 200
        if change == "unregister":
            session.attendees.remove(participant)
        else:
            participant.is_active = False
            participant.save(update_fields=["is_active"])

        retry = _post_session_message(client, session, payload)

        assert retry.status_code == 200
        assert retry.json() == {"sent_count": 1}
        assert Message.objects.filter(conversation__participant=participant).count() == 1

    def test_unauthorized_bulk_request_does_not_resolve_audience(self, monkeypatch):
        from totem.messaging import workflows
        from totem.messaging.workflows import SessionForbidden, send_session_message

        keeper = KeeperProfileFactory().user
        outsider = UserFactory()
        session = SessionFactory(space__author=keeper)

        def unexpected_audience_resolution(*_args, **_kwargs):
            raise AssertionError("audience must not be queried for an unauthorized request")

        monkeypatch.setattr(workflows, "session_audience", unexpected_audience_resolution)
        with pytest.raises(SessionForbidden):
            send_session_message(
                outsider,
                session.slug,
                body="Unauthorized",
                client_request_id=uuid4(),
                audience_version="unused",
                audience="attendees",
                recipient_slugs=None,
                all_recipients=True,
                excluded_recipient_slugs=[],
            )

    def test_bulk_does_not_create_a_second_thread_for_role_reversed_history(self):
        former_keeper = KeeperProfileFactory().user
        current_keeper = UserFactory()
        former_session = SessionFactory(space__author=former_keeper)
        former_session.attendees.add(current_keeper)
        old_conversation = Conversation.objects.create(keeper=former_keeper, participant=current_keeper)
        Message.objects.create(conversation=old_conversation, sender=former_keeper, sequence=1, body="History")

        from totem.users.models import KeeperProfile

        KeeperProfile.objects.create(user=current_keeper)
        KeeperProfile.objects.filter(user=former_keeper).delete()
        new_session = SessionFactory(space__author=current_keeper)
        new_session.attendees.add(former_keeper)

        client = Client()
        client.force_login(current_keeper)
        resolved = client.post(
            reverse("mobile-api:messages_conversations"),
            data={"recipient_slug": former_keeper.slug},
            content_type="application/json",
        )
        assert resolved.status_code == 200
        assert resolved.json()["id"] == old_conversation.slug
        assert resolved.json()["can_send"] is False

        participants_url = reverse(
            "mobile-api:messages_session_participants", kwargs={"session_slug": new_session.slug}
        )
        version = client.get(participants_url).json()["audience_version"]
        send = _post_session_message(
            client,
            new_session,
            {
                "body": "New orientation",
                "client_request_id": str(uuid4()),
                "audience_version": version,
                "recipient_slugs": [former_keeper.slug],
            },
        )

        assert send.status_code == 422
        assert send.json()["detail"] == "invalid_recipient_selection"
        assert (
            Conversation.objects.filter(
                keeper_id__in=[former_keeper.pk, current_keeper.pk],
                participant_id__in=[former_keeper.pk, current_keeper.pk],
            ).count()
            == 1
        )

    def test_empty_conversation_can_be_reoriented_for_a_new_eligible_relationship(self):
        former_keeper = KeeperProfileFactory().user
        current_keeper = UserFactory()
        former_session = SessionFactory(space__author=former_keeper)
        former_session.attendees.add(current_keeper)
        conversation = Conversation.objects.create(keeper=former_keeper, participant=current_keeper)

        from totem.users.models import KeeperProfile

        KeeperProfile.objects.create(user=current_keeper)
        KeeperProfile.objects.filter(user=former_keeper).delete()
        new_session = SessionFactory(space__author=current_keeper)
        new_session.attendees.add(former_keeper)

        client = Client()
        client.force_login(current_keeper)
        response = client.post(
            reverse("mobile-api:messages_conversations"),
            data={"recipient_slug": former_keeper.slug},
            content_type="application/json",
        )

        conversation.refresh_from_db()
        assert response.status_code == 200
        assert response.json()["id"] == conversation.slug
        assert response.json()["can_send"] is True
        assert (conversation.keeper_id, conversation.participant_id) == (current_keeper.pk, former_keeper.pk)
        assert (
            Conversation.objects.filter(
                keeper_id__in=[former_keeper.pk, current_keeper.pk],
                participant_id__in=[former_keeper.pk, current_keeper.pk],
            ).count()
            == 1
        )

    def test_bulk_can_reorient_an_empty_conversation_for_a_new_eligible_relationship(self):
        former_keeper = KeeperProfileFactory().user
        current_keeper = UserFactory()
        former_session = SessionFactory(space__author=former_keeper)
        former_session.attendees.add(current_keeper)
        conversation = Conversation.objects.create(keeper=former_keeper, participant=current_keeper)

        from totem.users.models import KeeperProfile

        KeeperProfile.objects.create(user=current_keeper)
        KeeperProfile.objects.filter(user=former_keeper).delete()
        new_session = SessionFactory(space__author=current_keeper)
        new_session.attendees.add(former_keeper)

        client = Client()
        client.force_login(current_keeper)
        participants_url = reverse(
            "mobile-api:messages_session_participants", kwargs={"session_slug": new_session.slug}
        )
        audience_version = client.get(participants_url).json()["audience_version"]
        response = _post_session_message(
            client,
            new_session,
            {
                "body": "New orientation",
                "client_request_id": str(uuid4()),
                "audience_version": audience_version,
                "recipient_slugs": [former_keeper.slug],
            },
        )

        conversation.refresh_from_db()
        assert response.status_code == 200
        assert response.json() == {"sent_count": 1}
        assert (conversation.keeper_id, conversation.participant_id) == (current_keeper.pk, former_keeper.pk)
        assert (
            Conversation.objects.filter(
                keeper_id__in=[former_keeper.pk, current_keeper.pk],
                participant_id__in=[former_keeper.pk, current_keeper.pk],
            ).count()
            == 1
        )
        assert Message.objects.filter(conversation=conversation, sender=current_keeper).count() == 1

    def test_bulk_failure_rolls_back_request_conversations_and_messages(self, monkeypatch):
        from totem.messaging.workflows import send_session_message

        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        client = Client()
        client.force_login(keeper)
        participants_url = reverse("mobile-api:messages_session_participants", kwargs={"session_slug": session.slug})
        audience_version = client.get(participants_url).json()["audience_version"]

        def fail_bulk_create(_manager, *_args, **_kwargs):
            raise RuntimeError("simulated persistence failure")

        monkeypatch.setattr(type(Message.objects), "bulk_create", fail_bulk_create)
        with pytest.raises(RuntimeError, match="simulated persistence failure"):
            send_session_message(
                keeper,
                session.slug,
                body="Atomic send",
                client_request_id=uuid4(),
                audience_version=audience_version,
                audience="attendees",
                recipient_slugs=[participant.slug],
                all_recipients=False,
                excluded_recipient_slugs=[],
            )

        assert not BulkMessageRequest.objects.exists()
        assert not Conversation.objects.exists()
        assert not Message.objects.exists()
