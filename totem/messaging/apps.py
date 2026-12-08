from django.apps import AppConfig


class MessagingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "totem.messaging"

    def ready(self) -> None:
        from . import signals  # noqa: F401
