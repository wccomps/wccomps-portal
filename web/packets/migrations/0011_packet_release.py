from django.db import migrations, models


def normalize_released_packets(apps, schema_editor):
    Packet = apps.get_model("packets", "Packet")
    # Both values are readable by old processes. Do not change the release time or any distribution rows.
    Packet.objects.using(schema_editor.connection.alias).filter(status="distributing").update(status="completed")


class Migration(migrations.Migration):
    dependencies = [("packets", "0010_packet_stored_file")]

    operations = [
        migrations.RunPython(normalize_released_packets, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="packet",
            name="status",
            field=models.CharField(
                choices=[("draft", "Draft"), ("completed", "Released"), ("cancelled", "Cancelled")],
                db_index=True,
                default="draft",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="packetdistribution",
            name="email_attempts",
            field=models.PositiveIntegerField(db_default=0, default=0, editable=False),
        ),
    ]
