from __future__ import annotations

import logging
from datetime import datetime
from typing import TypeAlias

import firebase_admin
from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils import timezone
from firebase_admin import credentials, messaging

from totem.notifications.models import FCMDevice
from totem.notifications.schemas import MessageNotificationPayload, SessionNotificationPayload
from totem.users.models import User

logger = logging.getLogger(__name__)
NotificationPayload: TypeAlias = SessionNotificationPayload | MessageNotificationPayload
DeviceIdentity: TypeAlias = tuple[int, int, str, datetime]


def initialize_firebase() -> bool:
    """Initialize Firebase Admin SDK if it has not already been initialized."""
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


def send_message_notifications(user_id: int) -> bool:
    """Send the generic message alert to the recipient's active devices."""
    devices = FCMDevice.objects.filter(user_id=user_id, user__is_active=True)
    return send_notification_to_devices(
        devices,
        "Totem",
        "You have new messages.",
        MessageNotificationPayload(type="message_received"),
    )


def send_notification_to_devices(
    devices: QuerySet[FCMDevice], title: str, body: str, data: NotificationPayload | None = None
) -> bool:
    """Send a notification to the active devices in the queryset."""
    active_devices = list(devices.filter(active=True).select_related("user"))
    if not active_devices or not initialize_firebase():
        return False

    expected = {(device.pk, device.user.pk, device.fid, device.updated_at) for device in active_devices}
    current = [
        device
        for device in FCMDevice.objects.filter(
            pk__in=[identity[0] for identity in expected], active=True
        ).select_related("user")
        if (device.pk, device.user.pk, device.fid, device.updated_at) in expected
    ]
    data_payload = data.model_dump(mode="json") if data is not None else {}
    delivered: list[DeviceIdentity] = []
    unregistered: list[DeviceIdentity] = []

    for device in current:
        identity = (device.pk, device.user.pk, device.fid, device.updated_at)
        message = messaging.Message(
            notification=messaging.Notification(title=title, body=body), data=data_payload, fid=device.fid
        )
        try:
            messaging.send(message)
            delivered.append(identity)
        except messaging.UnregisteredError as error:
            unregistered.append(identity)
            logger.info("FCM device marked inactive (%s)", type(error).__name__)
        except messaging.SenderIdMismatchError:
            logger.error("FCM sender ID mismatch; check Firebase project credentials")
        except messaging.ThirdPartyAuthError:
            logger.error("FCM third-party authentication failed (APNs/Web Push)")
        except Exception as error:
            logger.error("Failed to send FCM notification (%s)", type(error).__name__)

    if delivered:
        _filter_current_devices(delivered).update(last_used=timezone.now())
    if unregistered:
        _filter_current_devices(unregistered).update(active=False)
    return bool(delivered)


def _filter_current_devices(identities: list[DeviceIdentity]) -> QuerySet[FCMDevice]:
    condition = Q(pk__in=[])
    for device_id, user_id, fid, updated_at in identities:
        condition |= Q(pk=device_id, user_id=user_id, fid=fid, updated_at=updated_at, active=True)
    return FCMDevice.objects.filter(condition)
