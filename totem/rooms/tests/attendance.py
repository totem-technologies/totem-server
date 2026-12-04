from totem.rooms.models import AdmissionEvent, SessionAdmission


def mark_joined(session, *users):
    SessionAdmission.objects.bulk_create(
        [SessionAdmission(session=session, user=user, event=AdmissionEvent.JOINED) for user in users]
    )


def joined_slugs(session):
    return set(
        SessionAdmission.objects.filter(session=session, event=AdmissionEvent.JOINED).values_list(
            "user__slug", flat=True
        )
    )
