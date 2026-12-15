from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("messaging", "0002_remove_conversation_messaging_unique_keeper_participant_and_more"),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name="conversation",
            name="msg_keeper_sync_rev",
        ),
        migrations.RemoveIndex(
            model_name="conversation",
            name="msg_part_sync_rev",
        ),
        migrations.RemoveField(
            model_name="conversation",
            name="keeper_revision",
        ),
        migrations.RemoveField(
            model_name="conversation",
            name="participant_revision",
        ),
        migrations.DeleteModel(
            name="InboxState",
        ),
    ]
