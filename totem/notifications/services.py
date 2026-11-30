from __future__ import annotations

import logging

import firebase_admin
from django.conf import settings
from django.db.models import QuerySet
from django.utils import timezone
from firebase_admin import credentials, exceptions, messaging

from totem.notifications.models import FCMDevice
from totem.notifications.schemas import SessionNotificationPayload
from totem.users.models import User

logger = logging.getLogger(__name__)


def initialize_firebase() -> bool:
    """
    Initialize Firebase Admin SDK if not already initialized.
    Uses Firebase's built-in app detection instead of a manual flag.
    """
    try:
        # Check if already initialized
        firebase_admin.get_app()
        return True
    except ValueError:
        # Not initialized yet
        pass

    if not settings.FIREBASE_FCM_CREDENTIALS_SECRET_JSON_B64:
        logger.error("No Firebase credentials configured")
        return False

    try:
        cred = credentials.Certificate(settings.FIREBASE_FCM_CREDENTIALS_SECRET_JSON_B64)
        firebase_admin.initialize_app(cred)
        logger.info("Firebase initialized")
        return True
    except Exception as e:
        logger.error("Failed to initialize Firebase (%s)", type(e).__name__)
        return False


def send_notification_to_user(
    user: User, title: str, body: str, data: SessionNotificationPayload | None = None
) -> bool:
    """Send a notification to all active devices of a user. Returns True if at least one device received it."""
    return send_notification_to_devices(FCMDevice.objects.filter(user=user), title, body, data)


def send_notification_to_devices(
    devices: QuerySet[FCMDevice], title: str, body: str, data: SessionNotificationPayload | None = None
) -> bool:
    """Send a notification to the active devices in the queryset. Returns True if at least one device received it."""
    active_devices = list(devices.filter(active=True))
    if not active_devices or not initialize_firebase():
        return False

    data_payload = data.model_dump(mode="json") if data is not None else {}
    delivered: list[int] = []
    unregistered: list[int] = []

    for device in active_devices:
        try:
            message = messaging.Message(
                notification=messaging.Notification(title=title, body=body), data=data_payload, fid=device.fid
            )
            messaging.send(message)
            delivered.append(device.pk)
        except (messaging.UnregisteredError, exceptions.InvalidArgumentError) as e:
            # Firebase rejects an ID it does not recognise as an invalid argument, and retrying it never succeeds.
            # The app reactivates the device the next time it registers.
            unregistered.append(device.pk)
            logger.info("FCM device marked inactive (%s)", type(e).__name__)
        except messaging.SenderIdMismatchError:
            logger.error("FCM sender ID mismatch; check Firebase project credentials")
        except messaging.ThirdPartyAuthError:
            # This is a server configuration problem, not an invalid device.
            logger.error("FCM third-party authentication failed (APNs/Web Push)")
        except Exception as e:
            # Do not deactivate devices for server-side errors.
            logger.error("Failed to send FCM notification (%s)", type(e).__name__)

    if delivered:
        FCMDevice.objects.filter(pk__in=delivered).update(last_used=timezone.now())
    if unregistered:
        FCMDevice.objects.filter(pk__in=unregistered).update(active=False)

    return bool(delivered)
