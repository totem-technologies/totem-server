# Generated initial messaging schema; the feature has not been deployed.

import django.db.models.deletion
import django.db.models.functions.comparison
import totem.utils.models
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL)]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.CreateModel(
                    name="Conversation",
                    fields=[
                        ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                        ("date_created", models.DateTimeField(auto_now_add=True)),
                        ("date_modified", models.DateTimeField(auto_now=True)),
                        ("slug", models.SlugField(blank=True, default=totem.utils.models.make_slug, editable=False, unique=True)),
                        ("keeper", models.ForeignKey(db_constraint=False, on_delete=django.db.models.deletion.CASCADE, related_name="keeper_conversations", to=settings.AUTH_USER_MODEL)),
                        ("participant", models.ForeignKey(db_constraint=False, on_delete=django.db.models.deletion.CASCADE, related_name="participant_conversations", to=settings.AUTH_USER_MODEL)),
                    ],
                ),
            ],
            state_operations=[
                migrations.CreateModel(
                    name="Conversation",
                    fields=[
                        ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                        ("date_created", models.DateTimeField(auto_now_add=True)),
                        ("date_modified", models.DateTimeField(auto_now=True)),
                        ("slug", models.SlugField(blank=True, default=totem.utils.models.make_slug, editable=False, unique=True)),
                        ("keeper", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="keeper_conversations", to=settings.AUTH_USER_MODEL)),
                        ("participant", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="participant_conversations", to=settings.AUTH_USER_MODEL)),
                    ],
                ),
            ],
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.CreateModel(
                    name="Message",
                    fields=[
                        ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                        ("date_created", models.DateTimeField(auto_now_add=True)),
                        ("date_modified", models.DateTimeField(auto_now=True)),
                        ("slug", models.SlugField(blank=True, default=totem.utils.models.make_slug, editable=False, unique=True)),
                        ("text", models.CharField(max_length=4000)),
                        ("client_message_id", models.UUIDField(default=uuid.uuid4)),
                        ("read_at", models.DateTimeField(blank=True, null=True)),
                        ("notification_claimed_at", models.DateTimeField(blank=True, null=True)),
                        ("conversation", models.ForeignKey(db_constraint=False, on_delete=django.db.models.deletion.CASCADE, related_name="messages", to="messaging.conversation")),
                        ("sender", models.ForeignKey(db_constraint=False, on_delete=django.db.models.deletion.CASCADE, related_name="sent_messages", to=settings.AUTH_USER_MODEL)),
                    ],
                ),
            ],
            state_operations=[
                migrations.CreateModel(
                    name="Message",
                    fields=[
                        ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                        ("date_created", models.DateTimeField(auto_now_add=True)),
                        ("date_modified", models.DateTimeField(auto_now=True)),
                        ("slug", models.SlugField(blank=True, default=totem.utils.models.make_slug, editable=False, unique=True)),
                        ("text", models.CharField(max_length=4000)),
                        ("client_message_id", models.UUIDField(default=uuid.uuid4)),
                        ("read_at", models.DateTimeField(blank=True, null=True)),
                        ("notification_claimed_at", models.DateTimeField(blank=True, null=True)),
                        ("conversation", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="messages", to="messaging.conversation")),
                        ("sender", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="sent_messages", to=settings.AUTH_USER_MODEL)),
                    ],
                ),
            ],
        ),
        migrations.AddIndex(model_name="conversation", index=models.Index(fields=["keeper", "-date_modified"], name="msg_conv_keeper_activity")),
        migrations.AddIndex(model_name="conversation", index=models.Index(fields=["participant", "-date_modified"], name="msg_conv_part_activity")),
        migrations.AddConstraint(model_name="conversation", constraint=models.UniqueConstraint(django.db.models.functions.comparison.Least("keeper", "participant"), django.db.models.functions.comparison.Greatest("keeper", "participant"), name="messaging_unique_user_pair")),
        migrations.AddConstraint(model_name="conversation", constraint=models.CheckConstraint(condition=~models.Q(keeper=models.F("participant")), name="messaging_no_self_conversation")),
        migrations.AddIndex(model_name="message", index=models.Index(fields=["conversation", "-date_created", "-id"], name="msg_message_thread_page")),
        migrations.AddIndex(model_name="message", index=models.Index(fields=["read_at", "notification_claimed_at", "id"], name="msg_message_notify_pending")),
        migrations.AddConstraint(model_name="message", constraint=models.UniqueConstraint(fields=["sender", "conversation", "client_message_id"], name="messaging_unique_client_message")),
        migrations.RunSQL(
            sql=(
                "ALTER TABLE messaging_conversation ADD CONSTRAINT messaging_conversation_keeper_id_5d5d7fd5_fk_users_user_id "
                "FOREIGN KEY (keeper_id) REFERENCES users_user(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED; "
                "ALTER TABLE messaging_conversation ADD CONSTRAINT messaging_conversation_participant_id_0d1ec179_fk_users_user_id "
                "FOREIGN KEY (participant_id) REFERENCES users_user(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED; "
                "ALTER TABLE messaging_message ADD CONSTRAINT messaging_message_conversation_id_3db4d3d1_fk_messaging "
                "FOREIGN KEY (conversation_id) REFERENCES messaging_conversation(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED; "
                "ALTER TABLE messaging_message ADD CONSTRAINT messaging_message_sender_id_7a7088e6_fk_users_user_id "
                "FOREIGN KEY (sender_id) REFERENCES users_user(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED"
            ),
            reverse_sql=(
                "ALTER TABLE messaging_message DROP CONSTRAINT messaging_message_sender_id_7a7088e6_fk_users_user_id; "
                "ALTER TABLE messaging_message DROP CONSTRAINT messaging_message_conversation_id_3db4d3d1_fk_messaging; "
                "ALTER TABLE messaging_conversation DROP CONSTRAINT messaging_conversation_participant_id_0d1ec179_fk_users_user_id; "
                "ALTER TABLE messaging_conversation DROP CONSTRAINT messaging_conversation_keeper_id_5d5d7fd5_fk_users_user_id"
            ),
        ),
    ]
