from __future__ import annotations

import logging
from datetime import datetime
from typing import TypeAlias

import firebase_admin
from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils import timezone
from firebase_admin import credentials, exceptions, messaging

from totem.notifications.models import FCMDevice
from totem.notifications.schemas import MessageNotificationPayload, SessionNotificationPayload
from totem.users.models import User

logger = logging.getLogger(__name__)
NotificationPayload: TypeAlias = SessionNotificationPayload | MessageNotificationPayload
DeviceIdentity: TypeAlias = tuple[int, int, str, datetime]
MAX_FCM_BATCH_SIZE = 100


def initialize_firebase() -> bool:
    """
    Initialize Firebase Admin SDK if not already initialized.
    Uses Firebase's built-in app detection instead of a manual flag.
    """
    try:
        firebase_admin.get_app()
        return True
    except ValueError:
        pass

    if not settings.FIREBASE_FCM_CREDENTIALS_SECRET_JSON_B64:
        logger.error("No Firebase credentials configured")
        return False

    try:
        cred = credentials.Certificate(settings.FIREBASE_FCM_CREDENTIALS_SECRET_JSON_B64)
        firebase_admin.initialize_app(cred)
        logger.info("Firebase initialized")
        return True
    except Exception as error:
        logger.error("Failed to initialize Firebase (%s)", type(error).__name__)
        return False


def send_notification_to_user(user: User, title: str, body: str, data: NotificationPayload | None = None) -> bool:
    """Send a notification to all active devices of a user."""
    return send_notification_to_devices(FCMDevice.objects.filter(user=user), title, body, data)


def send_notification_to_devices(
    devices: QuerySet[FCMDevice], title: str, body: str, data: NotificationPayload | None = None
) -> bool:
    """Send a notification to active devices in the queryset."""
    return _deliver_notifications(list(devices.filter(active=True)), title, body, data)


def send_message_notifications(recipients: list[tuple[int, str, str]]) -> None:
    """Send generic message alerts to each recipient's currently-owned active FIDs."""
    payloads = {
        user_id: MessageNotificationPayload(
            type="message_received", conversation_id=conversation_id, message_id=message_id
        )
        for user_id, conversation_id, message_id in recipients
    }
    if not payloads:
        return

    devices = list(FCMDevice.objects.filter(user_id__in=payloads, user__is_active=True, active=True))
    _deliver_notifications(
        devices,
        "Totem",
        "You have a new message.",
        None,
        data_by_user_id=payloads,
    )


def _identity_filter(identities: list[DeviceIdentity]) -> QuerySet[FCMDevice]:
    condition = Q(pk__in=[])
    for device_id, user_id, fid, updated_at in identities:
        condition |= Q(pk=device_id, user_id=user_id, fid=fid, updated_at=updated_at, active=True)
    return FCMDevice.objects.filter(condition)


def _deliver_notifications(
    devices: list[FCMDevice],
    title: str,
    body: str,
    data: NotificationPayload | None,
    *,
    data_by_user_id: dict[int, MessageNotificationPayload] | None = None,
) -> bool:
    if not devices:
        return False

    expected = {(device.pk, device.user_id, device.fid, device.updated_at) for device in devices}
    if not initialize_firebase():
        return False

    current_devices = FCMDevice.objects.filter(pk__in=[identity[0] for identity in expected], active=True)
    if data_by_user_id is not None:
        current_devices = current_devices.filter(user__is_active=True)
    current = [
        device for device in current_devices if (device.pk, device.user_id, device.fid, device.updated_at) in expected
    ]
    if not current:
        return False

    messages = []
    identities: list[DeviceIdentity] = []
    for device in current:
        payload = data_by_user_id.get(device.user_id) if data_by_user_id is not None else data
        messages.append(
            messaging.Message(
                notification=messaging.Notification(title=title, body=body),
                data=payload.model_dump(mode="json") if payload is not None else {},
                fid=device.fid,
            )
        )
        identities.append((device.pk, device.user_id, device.fid, device.updated_at))

    delivered: list[DeviceIdentity] = []
    unregistered: list[DeviceIdentity] = []
    for offset in range(0, len(messages), MAX_FCM_BATCH_SIZE):
        batch_messages = messages[offset : offset + MAX_FCM_BATCH_SIZE]
        batch_identities = identities[offset : offset + MAX_FCM_BATCH_SIZE]
        try:
            response = messaging.send_each(batch_messages)
        except exceptions.InvalidArgumentError:
            logger.warning("Firebase rejected a notification batch; installations remain active")
            continue
        except messaging.SenderIdMismatchError:
            logger.error("FCM sender ID mismatch; check Firebase project credentials")
            continue
        except messaging.ThirdPartyAuthError:
            logger.error("FCM third-party authentication failed (APNs/Web Push)")
            continue
        except Exception as error:
            logger.error("Failed to send FCM notification batch (%s)", type(error).__name__)
            continue

        for identity, result in zip(batch_identities, response.responses, strict=True):
            if result.success:
                delivered.append(identity)
            elif isinstance(result.exception, messaging.UnregisteredError):
                unregistered.append(identity)
            elif isinstance(result.exception, exceptions.InvalidArgumentError):
                logger.warning("Firebase rejected a notification argument; installation remains active")
            elif result.exception is not None:
                logger.error("Failed to send FCM notification (%s)", type(result.exception).__name__)

    if delivered:
        _identity_filter(delivered).update(last_used=timezone.now())
    if unregistered:
        _identity_filter(unregistered).update(active=False)

    return bool(delivered)
