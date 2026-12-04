import datetime
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.core import mail
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from totem.email.exceptions import EmailBounced
from totem.users.tests.factories import UserFactory

from ..actions import JoinSessionAction
from ..models import Space
from .factories import SessionFactory, SpaceFactory


class TestSpaceSocial:
    def test_session_story_image_uses_nine_by_sixteen_canvas(self, client, db):
        session = SessionFactory()
        with patch("totem.spaces.views._make_social_img") as generate:
            generate.return_value.to_jpeg.return_value = b"jpeg"
            response = client.get(
                reverse("spaces:session_social_img", kwargs={"session_slug": session.slug, "image_format": "9to16"})
            )

        assert response.status_code == 200
        image_size = generate.call_args.args[4]
        assert (image_size.width, image_size.height) == (1080, 1920)

    def test_session_schedule_keeps_pacific_date_and_eastern_next_day_label(self, client, db):
        session = SessionFactory(start=datetime.datetime(2026, 6, 16, 4, 30, tzinfo=datetime.UTC))
        with patch("totem.spaces.views._make_social_img") as generate:
            generate.return_value.to_jpeg.return_value = b"jpeg"
            response = client.get(
                reverse("spaces:session_social_img", kwargs={"session_slug": session.slug, "image_format": "square"})
            )

        assert response.status_code == 200
        _, day, time_pst, time_est, _ = generate.call_args.args
        assert day == "June 15, 2026"
        assert time_pst == "9:30 PM PST"
        assert time_est == "12:30 AM EST+1"

    def test_social_card_uses_space_data_not_session_details(self, client, db):
        space = SpaceFactory(title="Evergreen Space Title", subtitle="Evergreen Space Subtitle")
        session = SessionFactory(space=space)
        session.title = "Session-only title"
        session.save()

        response = client.get(reverse("spaces:detail", kwargs={"slug": space.slug}) + "?social=preview")

        assert response.status_code == 200
        assert response.context["object"] == space
        assert "Evergreen Space Title" in response.content.decode()
        assert "Evergreen Space Subtitle" in response.content.decode()
        assert "Session-only title" not in response.content.decode()

    def test_session_social_page_includes_evergreen_downloads(self, client, db):
        session = SessionFactory()
        response = client.get(reverse("spaces:session_social", kwargs={"session_slug": session.slug}))

        assert response.status_code == 200
        content = response.content.decode()
        assert content.index("Session cards") < content.index(f"{session.slug}-square.jpg")
        assert content.index(f"{session.slug}-tall.jpg") < content.index("Space cards")
        assert content.index("Space cards") < content.index(f"{session.space.slug}-evergreen-2a-portrait.jpg")
        assert "Background" in content
        for image_format, filename in (("square", "square"), ("2to1", "wide"), ("4to5", "tall"), ("9to16", "story")):
            image_url = reverse(
                "spaces:session_social_img", kwargs={"session_slug": session.slug, "image_format": image_format}
            )
            assert f'href="{image_url}"' in content
            assert content.count(f'src="{image_url}"') == 1
            assert f'download="{session.slug}-{filename}.jpg"' in content
        for label in ("Download square", "Download landscape", "Download portrait", "Download Story"):
            assert label in content
        assert content.index("Art as the Ground") < content.index("Name First")
        for design in ("2a", "2b"):
            for image_format, orientation in (("4to5", "portrait"), ("2to1", "landscape"), ("9to16", "story")):
                image_url = f"{session.space.get_absolute_url()}?social={design}&format={image_format}"
                escaped_url = image_url.replace("&", "&amp;")
                assert escaped_url in content
                assert content.count(f'src="{escaped_url}"') == 1
                assert f'download="{session.space.slug}-evergreen-{design}-{orientation}.jpg"' in content
                assert f'download="{session.space.slug}-evergreen-{design}-{orientation}.jpg"' in content
                assert f"{session.slug}-evergreen-{design}-{orientation}.jpg" not in content

    def test_space_preview_is_available_without_upcoming_sessions(self, client, db):
        space = SpaceFactory(title="No Sessions Space")
        response = client.get(reverse("spaces:detail", kwargs={"slug": space.slug}) + "?social=preview")

        assert response.status_code == 200
        assert response.context["object"] == space
        content = response.content.decode()
        assert "No Sessions Space" in content
        assert f'download="{space.slug}-evergreen-2a-portrait.jpg"' in content
        assert f'download="{space.slug}-evergreen-2a-story.jpg"' in content
        assert content.count("data-evergreen-color data-default-color=") == 2
        assert content.count('value="pink"') == 2

    def test_unpublished_social_card_matches_existing_staff_access(self, client, db):
        space = SpaceFactory(published=False)

        assert client.get(reverse("spaces:detail", kwargs={"slug": space.slug}) + "?social=preview").status_code == 403
        image_url = reverse("spaces:detail", kwargs={"slug": space.slug}) + "?social=2a&format=4to5"
        story_url = reverse("spaces:detail", kwargs={"slug": space.slug}) + "?social=2a&format=9to16"
        assert client.get(image_url).status_code == 403
        assert client.get(story_url).status_code == 403

        staff = UserFactory(is_staff=True)
        client.force_login(staff)
        assert client.get(reverse("spaces:detail", kwargs={"slug": space.slug}) + "?social=preview").status_code == 200
        response = client.get(image_url)
        assert response.status_code == 200
        assert response["Cache-Control"] == "private, no-store"
        assert client.get(story_url).status_code == 200

    def test_image_uses_space_information(self, client, db):
        space = SpaceFactory(title="Space title", subtitle="Space tagline", recurring="Once a month")
        session = SessionFactory(space=space, title="Session-only title")
        url = reverse("spaces:detail", kwargs={"slug": space.slug}) + "?social=2b&format=4to5"
        with patch("totem.spaces.views.generate_evergreen_space_image") as generate:
            generate.return_value.to_jpeg.return_value = b"image"
            assert client.get(url).status_code == 200
        params = generate.call_args.args[0]
        assert params.title == space.title
        assert params.subtitle == space.subtitle
        assert params.recurring == space.recurring
        assert params.author_name == space.author.name
        assert params.title != session.title
        assert params.title == space.title

    def test_repeated_space_image_requests_are_cached_and_text_changes_invalidate(self, client, db):
        space = SpaceFactory(title="Cacheable Space")
        url = reverse("spaces:detail", kwargs={"slug": space.slug}) + "?social=2a&format=4to5"
        with patch("totem.spaces.views.generate_evergreen_space_image") as generate:
            generate.return_value.to_jpeg.return_value = b"jpeg"
            client.get(url)
            client.get(url)
            assert generate.call_count == 1

            space.title = "Changed Cacheable Space"
            space.save()
            client.get(url)
            assert generate.call_count == 2

            space.author.name = "Updated Keeper"
            space.author.save(update_fields=["name"])
            client.get(url)
            assert generate.call_count == 3

            space.image.name = "spaces/test/updated-artwork.jpg"
            space.save(update_fields=["image"])
            client.get(url)
            assert generate.call_count == 4

            space.author.profile_image.name = "profiles/test/updated-avatar.jpg"
            space.author.save(update_fields=["profile_image"])
            client.get(url)
            assert generate.call_count == 5

    def test_invalid_design_and_format_return_404(self, client, db):
        space = SpaceFactory()
        for design, image_format in (("invalid", "4to5"), ("2a", "square")):
            url = reverse("spaces:detail", kwargs={"slug": space.slug}) + f"?social={design}&format={image_format}"
            assert client.get(url).status_code == 404

    def test_social_card_image_formats_and_designs(self, client, db):
        space = SpaceFactory(title="Evergreen Space Title")

        for design in ("2a", "2b"):
            for image_format in ("2to1", "4to5", "9to16"):
                response = client.get(
                    reverse("spaces:detail", kwargs={"slug": space.slug}) + f"?social={design}&format={image_format}"
                )
                assert response.status_code == 200
                assert response["Content-Type"] == "image/jpeg"
                assert response.content.startswith(b"\xff\xd8")
                assert response["Cache-Control"] == "private, no-store"
                assert response.content[0:2] == b"\xff\xd8"

    def test_story_accepts_supported_background_colors_and_uses_distinct_cache_keys(self, client, db):
        from totem.utils.img_gen import EVERGREEN_BACKGROUND_COLORS

        space = SpaceFactory()
        base = reverse("spaces:detail", kwargs={"slug": space.slug}) + "?social=2a&format=9to16"
        with patch("totem.spaces.views.generate_evergreen_space_image") as generate:
            generate.return_value.to_jpeg.return_value = b"jpeg"
            for color in EVERGREEN_BACKGROUND_COLORS:
                assert client.get(f"{base}&color={color}").status_code == 200
            assert generate.call_count == len(EVERGREEN_BACKGROUND_COLORS)
            assert client.get(f"{base}&color=not-a-color").status_code == 404


class TestSpaceDetailView:
    def test_past_meet_session_has_no_entry_after_provider_change(self, client, db):
        session = SessionFactory(start=timezone.now() - datetime.timedelta(days=30))
        user = session.space.author
        session.attendees.add(user)
        session.joined.add(user)
        session.space.meeting_provider = Space.MeetingProviderChoices.LIVEKIT
        session.space.save()
        client.force_login(user)

        response = client.get(session.get_absolute_url())

        assert response.status_code == 200
        assert response.context["joinable"] is False

    def test_detail_loggedin(self, client, db):
        user = UserFactory()
        user.save()
        client.force_login(user)
        session = SessionFactory()
        session.add_attendee(user)
        url = reverse("spaces:session_detail", kwargs={"session_slug": session.slug})
        response = client.get(url)
        assert response.status_code == 200

    def test_detail(self, client, db):
        session = SessionFactory()
        url = reverse("spaces:session_detail", kwargs={"session_slug": session.slug})
        response = client.get(url)
        assert response.status_code == 200
        assert "About this Session" not in response.content.decode()

    def test_detail_space(self, client, db):
        session = SessionFactory()
        url = reverse("spaces:detail", kwargs={"slug": session.space.slug})
        response = client.get(url)
        assert response.status_code == 302
        assert response.url == reverse("spaces:session_detail", kwargs={"session_slug": session.slug})

    def test_detail_next_session_space(self, client, db):
        # Make sure the details page still shows a session while it's in the grace period
        session_now = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5))
        url = reverse("spaces:detail", kwargs={"slug": session_now.space.slug})
        response = client.get(url)
        assert response.status_code == 302
        assert "This Space has no upcoming" not in response.content.decode()

    def test_detail_space_skips_unlisted_session(self, client, db):
        # An unlisted session is only reachable by direct link; the space page
        # redirects everyone else to the next listed session.
        space = SpaceFactory()
        unlisted = SessionFactory(space=space, start=timezone.now() + datetime.timedelta(hours=1), listed=False)
        listed = SessionFactory(space=space, start=timezone.now() + datetime.timedelta(days=2))
        url = reverse("spaces:detail", kwargs={"slug": space.slug})
        response = client.get(url)
        assert response.status_code == 302
        assert response.url == reverse("spaces:session_detail", kwargs={"session_slug": listed.slug})

        # Attendees of the unlisted session land on it instead.
        user = UserFactory()
        unlisted.add_attendee(user)
        client.force_login(user)
        response = client.get(url)
        assert response.status_code == 302
        assert response.url == reverse("spaces:session_detail", kwargs={"session_slug": unlisted.slug})

    def test_detail_space_no_session(self, client, db):
        user = UserFactory()
        user.save()
        client.force_login(user)
        space = SpaceFactory()
        url = reverse("spaces:detail", kwargs={"slug": space.slug})
        response = client.get(url)
        assert response.status_code == 200


class TestSessionView:
    def test_event_logged_in(self, client, db):
        user = UserFactory()
        user.save()
        client.force_login(user)
        event = SessionFactory()
        event.add_attendee(user)
        url = reverse("spaces:session_detail", kwargs={"session_slug": event.slug})
        response = client.get(url)
        assert response.status_code == 200

    def test_event(self, client, db):
        event = SessionFactory()
        url = reverse("spaces:session_detail", kwargs={"session_slug": event.slug})
        response = client.get(url)
        assert response.status_code == 200

    def test_event_no_attendee(self, client, db):
        event = SessionFactory()
        url = reverse("spaces:session_detail", kwargs={"session_slug": event.slug})
        response = client.get(url)
        assert response.status_code == 200

    def test_event_no_attendee_unauth(self, client, db):
        event = SessionFactory()
        url = reverse("spaces:session_detail", kwargs={"session_slug": event.slug})
        response = client.get(url)
        assert response.status_code == 200

    def test_unlisted_session_page_not_indexable(self, client, db):
        # Unlisted sessions are reachable by direct link but must not be
        # search-indexable.
        listed = SessionFactory(content="A description for this session.")
        response = client.get(reverse("spaces:session_detail", kwargs={"session_slug": listed.slug}))
        assert "noindex" not in response.content.decode()

        unlisted = SessionFactory(listed=False, content="A description for this session.")
        response = client.get(reverse("spaces:session_detail", kwargs={"session_slug": unlisted.slug}))
        assert response.status_code == 200
        assert '<meta name="robots" content="noindex" />' in response.content.decode()

    def test_session_without_own_content_not_indexable(self, client, db):
        # A session with no description of its own is a copy of its space's
        # page with a different date. Keep those out of the index so every
        # session of a recurring space doesn't compete as a duplicate.
        for content in (None, "", "   "):
            session = SessionFactory(content=content)
            response = client.get(reverse("spaces:session_detail", kwargs={"session_slug": session.slug}))
            assert response.status_code == 200
            assert '<meta name="robots" content="noindex" />' in response.content.decode()

    def test_session_page_title_and_description_are_session_specific(self, client, db):
        space = SpaceFactory(title="What is Love?", content="Space level description of the topic.")
        start = timezone.make_aware(datetime.datetime(2026, 9, 12, 17, 0))

        titled = SessionFactory(space=space, start=start, title="Week 3: Boundaries", content="Session text here.")
        content = client.get(reverse("spaces:session_detail", kwargs={"session_slug": titled.slug})).content.decode()
        assert "Week 3: Boundaries - Sep 12, 2026 - Totem Spaces" in content
        assert 'content="Session text here." />' in content

        untitled = SessionFactory(space=space, start=start, content="Session text here.")
        content = client.get(reverse("spaces:session_detail", kwargs={"session_slug": untitled.slug})).content.decode()
        assert "What is Love? - Sep 12, 2026 - Totem Spaces" in content

        empty = SessionFactory(space=space, start=start + datetime.timedelta(days=7), content=None)
        content = client.get(reverse("spaces:session_detail", kwargs={"session_slug": empty.slug})).content.decode()
        assert 'content="Space level description of the topic." />' in content

    # def test_event_with_token(self, client, db):
    #     event = SessionFactory()
    #     user = UserFactory()
    #     user.save()
    #     url = AttendSpaceAction(user=user, parameters={"session_slug": event.slug}).build_url()
    #     response = client.get(url)
    #     assert response.status_code == 200
    #     assert user in event.attendees.all()
    #     assert "successfully reserved" in list(get_messages(response.wsgi_request))[0].message

    # def test_event_with_token_wrong_user(self, client, db):
    #     event = SessionFactory()
    #     user = UserFactory()
    #     user.save()
    #     client.force_login(user)
    #     user2 = UserFactory()
    #     user2.save()
    #     url = AttendSpaceAction(user=user2, parameters={"session_slug": event.slug}).build_url()
    #     response = client.get(url)
    #     assert response.status_code == 200
    #     assert user not in event.attendees.all()
    #     assert user2 not in event.attendees.all()

    # def test_event_with_token_user_already_attending(self, client, db):
    #     event = SessionFactory()
    #     user = UserFactory()
    #     user.save()
    #     event.add_attendee(user)
    #     url = AttendSpaceAction(user=user, parameters={"session_slug": event.slug}).build_url()
    #     response = client.get(url)
    #     assert response.status_code == 200
    #     assert user in event.attendees.all()
    #     assert list(get_messages(response.wsgi_request))[0].message == "You are already attending this session"

    # def test_event_with_token_wrong_event(self, client, db):
    #     event = SessionFactory()
    #     user = UserFactory()
    #     user.save()
    #     url = AttendSpaceAction(user=user, parameters={"session_slug": "wrong"}).build_url()
    #     token = url.split("=")[-1]
    #     bad_url = event.get_absolute_url() + f"?token={token}"
    #     response = client.get(bad_url)
    #     assert response.status_code == 200
    #     assert user not in event.attendees.all()
    #     assert "Invalid or expired link" in list(get_messages(response.wsgi_request))[0].message

    # def test_auto_rsvp_already_going(self, client, db):
    #     event = SessionFactory()
    #     user = UserFactory()
    #     user.save()
    #     event.add_attendee(user)
    #     event.save()
    #     client.force_login(user)
    #     session = client.session
    #     session[AUTO_RSVP_SESSION_KEY] = event.slug
    #     session.save()
    #     response = client.get(reverse("spaces:session_detail", kwargs={"session_slug": event.slug}))
    #     assert response.status_code == 200
    #     assert user in event.attendees.all()
    #     assert list(get_messages(response.wsgi_request))[0].message == "You are already attending this session"


class TestJoinView:
    def test_join_unauth(self, client, db):
        event = SessionFactory()
        response = client.get(reverse("spaces:join", kwargs={"session_slug": event.slug}))
        assert response.status_code == 302
        assert reverse("users:login") in response.url

    def test_join_not_attend(self, client, db):
        event = SessionFactory()
        user = UserFactory()
        user.save()
        client.force_login(user)
        response = client.get(reverse("spaces:join", kwargs={"session_slug": event.slug}))
        assert response.status_code == 302
        assert event.slug in response.url
        assert user not in event.joined.all()

    def test_join_attending(self, client, db):
        event = SessionFactory(
            start=timezone.now() + datetime.timedelta(minutes=14),
        )
        event.save()
        user = UserFactory()
        user.save()
        event.add_attendee(user)
        client.force_login(user)
        response = client.get(reverse("spaces:join", kwargs={"session_slug": event.slug}))
        assert response.status_code == 302
        assert event.room_url() in response.url
        assert user in event.joined.all()

    def test_join_attending_late(self, client, db):
        event = SessionFactory(start=timezone.now() + datetime.timedelta(minutes=20))
        event.save()
        user = UserFactory()
        user.save()
        event.add_attendee(user)
        client.force_login(user)
        event.start = timezone.now() - datetime.timedelta(minutes=30)
        event.save()
        response = client.get(reverse("spaces:join", kwargs={"session_slug": event.slug}))
        assert response.status_code == 302
        assert event.slug in response.url
        assert user not in event.joined.all()

    def test_join_with_token(self, client, db):
        event = SessionFactory(start=timezone.now() + datetime.timedelta(minutes=14))
        event.save()
        user = UserFactory()
        user.save()
        # Don't log in, just use the token
        event.add_attendee(user)
        url = JoinSessionAction(user=user, parameters={"session_slug": event.slug}).build_url()
        response = client.get(url)
        assert response.status_code == 302
        assert event.room_url() in response.url
        assert user in event.joined.all()


class AnonSubscribeViewTest(TestCase):
    def setUp(self):
        self.user = UserFactory()
        self.space = SpaceFactory()
        self.token_url = self.space.subscribe_url(self.user, subscribe=True)
        self.token_url_unsub = self.space.subscribe_url(self.user, subscribe=False)

    def test_anon_subscribe(self):
        self.assertFalse(self.user in self.space.subscribed.all())
        response = self.client.get(self.token_url)
        assert response.status_code == 302
        self.assertTrue(self.user in self.space.subscribed.all())

    def test_anon_subscribe_wrong_token(self):
        self.assertFalse(self.user in self.space.subscribed.all())
        response = self.client.get(self.token_url[:-3])
        assert response.status_code == 302
        self.assertFalse(self.user in self.space.subscribed.all())

    def test_anon_subscribe_no_token(self):
        self.assertFalse(self.user in self.space.subscribed.all())
        url = reverse("spaces:subscribe", args=[self.space.slug])
        response = self.client.get(url)
        assert response.status_code == 302
        self.assertFalse(self.user in self.space.subscribed.all())

    def test_anon_subscribe_unsubscribe(self):
        self.space.subscribe(self.user)
        self.assertTrue(self.user in self.space.subscribed.all())
        response = self.client.get(self.token_url_unsub)
        assert response.status_code == 302
        self.assertFalse(self.user in self.space.subscribed.all())


class CalendarViewTest(TestCase):
    def setUp(self):
        self.user = UserFactory()
        self.space = SpaceFactory()
        self.event = SessionFactory(space=self.space)
        self.event.add_attendee(self.user)

    def test_calendar(self):
        url = reverse("spaces:calendar", args=[self.event.slug])
        response = self.client.get(url)
        assert response.status_code == 200
        self.assertTemplateUsed(response, "spaces/calendaradd.html")
        self.assertTrue(self.user in self.event.attendees.all())

    def test_calendar_unauth(self):
        self.client.logout()
        url = reverse("spaces:calendar", args=[self.event.slug])
        response = self.client.get(url)
        assert response.status_code == 200
        assert self.space.title in response.content.decode()

    def test_calendar_unsubscribed(self):
        self.space.unsubscribe(self.user)
        url = reverse("spaces:calendar", args=[self.event.slug])
        response = self.client.get(url)
        assert response.status_code == 200
        assert self.space.title in response.content.decode()


class TestSpaceListView:
    def test_list(self, client, db):
        url = reverse("spaces:list")
        response = client.get(url)
        assert response.status_code == 200

    def test_list_loggedin(self, client, db):
        user = UserFactory()
        user.save()
        client.force_login(user)
        session = SessionFactory()
        session.add_attendee(user)
        url = reverse("spaces:list")
        response = client.get(url)
        assert response.status_code == 200


class TestRSVPView:
    def test_rsvp_unauth(self, client, db):
        event = SessionFactory()
        response = client.get(reverse("spaces:rsvp", kwargs={"session_slug": event.slug}))
        assert response.status_code == 302
        assert reverse("users:login") in response.url

    def test_rsvp_not_attend(self, client, db):
        event = SessionFactory()
        user = UserFactory()
        user.save()
        event.add_attendee(user)
        client.force_login(user)
        response = client.post(reverse("spaces:rsvp", kwargs={"session_slug": event.slug}), data={"action": "no"})
        assert response.status_code == 302
        assert event.slug in response.url
        assert user not in event.joined.all()

    def test_rsvp_unpublished_draft_rejected(self, client, db):
        user = UserFactory()
        client.force_login(user)
        session = SessionFactory(space__published=False)
        response = client.post(
            reverse("spaces:rsvp", kwargs={"session_slug": session.slug}),
            {"action": "add"},
            HTTP_ACCEPT="application/json",
        )
        assert response.status_code == 400
        assert not session.attendees.filter(pk=user.pk).exists()

    def test_subscribe_unpublished_draft_rejected(self, client, db):
        user = UserFactory()
        client.force_login(user)
        space = SpaceFactory(published=False)
        response = client.post(reverse("spaces:subscribe", kwargs={"slug": space.slug}), {"action": "subscribe"})
        assert response.status_code == 403
        assert not space.subscribed.filter(pk=user.pk).exists()

    def test_rsvp_attending(self, client, db):
        event = SessionFactory(start=timezone.now() + datetime.timedelta(minutes=20))
        user = UserFactory()
        user.save()
        client.force_login(user)
        response = client.post(reverse("spaces:rsvp", kwargs={"session_slug": event.slug}), data={"action": "yes"})
        assert response.status_code == 302
        assert event.slug in response.url
        assert user in event.attendees.all()

    def test_rsvp_ajax_email_bounced_still_succeeds(self, client, db, django_capture_on_commit_callbacks):
        """The signup email is best effort: a bounce changes neither the spot
        nor the space subscription."""
        event = SessionFactory(start=timezone.now() + datetime.timedelta(days=1))
        user = UserFactory()
        client.force_login(user)
        with patch("totem.spaces.models.notify_session_signup") as mock_email:
            mock_email.return_value.send.side_effect = EmailBounced()
            with django_capture_on_commit_callbacks(execute=True):
                response = client.post(
                    reverse("spaces:rsvp", kwargs={"session_slug": event.slug}),
                    data={"action": "yes"},
                    headers={"Accept": "application/json"},
                )
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        assert user in event.attendees.all()
        assert user in event.space.subscribed.all()

    def test_rsvp_ajax_returns_conflicting_sessions(self, client, db):
        start = timezone.now() + datetime.timedelta(days=1)
        event = SessionFactory(title="New Session", start=start, duration_minutes=60)
        first = SessionFactory(title="Earlier Conflict", start=start, duration_minutes=30)
        second = SessionFactory(
            title="Later Conflict",
            start=start + datetime.timedelta(minutes=30),
            duration_minutes=60,
        )
        user = UserFactory()
        first.attendees.add(user)
        second.attendees.add(user)
        client.force_login(user)

        response = client.post(
            reverse("spaces:rsvp", kwargs={"session_slug": event.slug}),
            data={"action": "yes"},
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 409
        data = response.json()
        assert data["message"] == "This session conflicts with one or more sessions you are attending"
        assert data["error"] == "This session conflicts with another one you're attending."
        assert [session["slug"] for session in data["conflicting_sessions"]] == [first.slug, second.slug]
        assert [session["title"] for session in data["conflicting_sessions"]] == [
            "Earlier Conflict",
            "Later Conflict",
        ]
        assert not event.attendees.filter(pk=user.pk).exists()

    def test_rsvp_ajax_conflict_queries_do_not_scale_with_conflicts(self, client, db):
        start = timezone.now() + datetime.timedelta(days=1)
        event = SessionFactory(start=start, duration_minutes=60)
        first = SessionFactory(start=start, duration_minutes=60)
        user = UserFactory()
        first.attendees.add(user)
        client.force_login(user)
        url = reverse("spaces:rsvp", kwargs={"session_slug": event.slug})

        with CaptureQueriesContext(connection) as one_conflict_queries:
            one_conflict_response = client.post(url, data={"action": "yes"}, HTTP_ACCEPT="application/json")

        second = SessionFactory(start=start + datetime.timedelta(minutes=30), duration_minutes=60)
        second.attendees.add(user)
        with CaptureQueriesContext(connection) as two_conflict_queries:
            two_conflict_response = client.post(url, data={"action": "yes"}, HTTP_ACCEPT="application/json")

        assert one_conflict_response.status_code == 409
        assert two_conflict_response.status_code == 409
        assert len(two_conflict_queries) == len(one_conflict_queries)

    def test_rsvp_attending_late(self, client, db):
        event = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=20))
        event.save()
        user = UserFactory()
        user.save()
        client.force_login(user)
        response = client.post(reverse("spaces:rsvp", kwargs={"session_slug": event.slug}), data={"action": "yes"})
        message = list(get_messages(response.wsgi_request))
        assert message[0].message == "We couldn't update your RSVP right now. Please try again."
        assert response.status_code == 302
        assert event.slug in response.url
        assert user not in event.joined.all()
        assert user not in event.attendees.all()

    def test_rsvp_remove_redirects_to_next(self, client, db):
        event = SessionFactory()
        user = UserFactory()
        user.save()
        event.add_attendee(user)
        client.force_login(user)
        response = client.post(
            reverse("spaces:rsvp", kwargs={"session_slug": event.slug}),
            data={"action": "remove", "next": reverse("users:dashboard")},
        )
        assert response.status_code == 302
        assert response.url == reverse("users:dashboard")
        assert user not in event.attendees.all()

    def test_rsvp_unsafe_next_ignored(self, client, db):
        event = SessionFactory()
        user = UserFactory()
        user.save()
        event.add_attendee(user)
        client.force_login(user)
        response = client.post(
            reverse("spaces:rsvp", kwargs={"session_slug": event.slug}),
            data={"action": "remove", "next": "https://evil.example.com/"},
        )
        assert response.status_code == 302
        assert event.slug in response.url
        assert user not in event.attendees.all()

    # def test_rsvp_auto_rsvp(self, client, db):
    #     """Test auto rsvp when user is not logged in, but then makes an account and goes back to the event page."""
    #     event = SessionFactory()
    #     response = client.post(reverse("spaces:rsvp", kwargs={"session_slug": event.slug}), data={"action": "yes"})
    #     assert response.status_code == 302
    #     assert "signup" in response.url
    #     assert event.slug in response.url
    #     session = client.session
    #     assert session[AUTO_RSVP_SESSION_KEY] == event.slug
    #     user = UserFactory()
    #     user.save()
    #     client.force_login(user)
    #     response = client.get(reverse("spaces:session_detail", kwargs={"session_slug": event.slug}))
    #     assert response.status_code == 200
    #     assert user in event.attendees.all()
    #     message = list(get_messages(response.wsgi_request))
    #     assert "spot" in message[0].message.lower()
    #     assert client.session.get(AUTO_RSVP_SESSION_KEY) is None

    def test_attending_email_sent(self, client, db, django_capture_on_commit_callbacks):
        # test that notify_session_signup is called when user RSVPs
        event = SessionFactory()
        event.save()
        user = UserFactory()
        user.save()
        client.force_login(user)
        with django_capture_on_commit_callbacks(execute=True):
            client.post(reverse("spaces:rsvp", kwargs={"session_slug": event.slug}), data={"action": "yes"})
        assert mail.outbox[0].to == [user.email]
        assert "Spot Saved" in mail.outbox[0].body

    def test_attending_and_can_join_email_sent(self, client, db, django_capture_on_commit_callbacks):
        # test that notify_session_starting is called when user RSVPs and the session is starting soon
        event = SessionFactory(notified=True, start=timezone.now() + datetime.timedelta(minutes=10))
        event.save()
        user = UserFactory()
        user.save()
        client.force_login(user)
        with django_capture_on_commit_callbacks(execute=True):
            client.post(reverse("spaces:rsvp", kwargs={"session_slug": event.slug}), data={"action": "yes"})
        assert mail.outbox[0].to == [user.email]
        assert "Spot Saved" not in mail.outbox[0].body
        assert "Get Ready" in mail.outbox[0].body


class TestLegacyRedirects:
    """Tests for legacy URL redirects from the circles->spaces rename."""

    def test_events_redirect(self, client, db):
        """Test that /spaces/events/ redirects to /spaces/sessions/."""
        response = client.get("/spaces/events/")
        assert response.status_code == 301
        assert response.url == reverse("spaces:sessions")

    def test_event_detail_redirect(self, client, db):
        """Test that /spaces/event/<slug>/ redirects to /spaces/session/<slug>/."""
        event = SessionFactory()
        response = client.get(f"/spaces/event/{event.slug}/")
        assert response.status_code == 301
        assert response.url == reverse("spaces:session_detail", kwargs={"session_slug": event.slug})
