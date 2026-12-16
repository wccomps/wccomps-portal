from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def normalize_released_packets(apps, schema_editor):
    Packet = apps.get_model("packets", "Packet")
    Packet.objects.using(schema_editor.connection.alias).filter(status="distributing").update(status="completed")

    distributions = apps.get_model("packets", "PacketDistribution").objects.using(schema_editor.connection.alias)
    distributions.filter(email_status="sent", email_sent_at__isnull=True).update(legacy_email_accepted=True)

    # Legacy failures can hide a relay acceptance; retry only when non-submission is known.
    legacy_uncertain = models.Q(email_status="pending") & ~models.Q(email_error_message="")
    legacy_uncertain |= models.Q(email_status="failed") & ~models.Q(
        models.Q(
            email_error_message__in=(
                "Mail relay authentication failed.",
                "The mail relay refused the email.",
                "The mail backend did not send the email.",
                "Email was not sent.",
            )
        )
        | models.Q(email_error_message__startswith="No email address for team ")
        | models.Q(email_error_message__startswith="Failed to set Authentik password for team ")
    )
    distributions.filter(legacy_uncertain).update(email_status="unconfirmed")


def preserve_untimed_acceptances(apps, schema_editor):
    distributions = apps.get_model("packets", "PacketDistribution").objects.using(schema_editor.connection.alias)
    untimed = distributions.filter(legacy_email_accepted=True, email_sent_at__isnull=True)
    if untimed.exclude(email_status="sent").exists():
        raise IrreversibleError("Reversing packet migration 0011 would erase prior email acceptances.")


class Migration(migrations.Migration):
    dependencies = [("packets", "0010_packet_stored_file")]

    operations = [
        migrations.AddField(
            model_name="packetdistribution",
            name="legacy_email_accepted",
            field=models.BooleanField(db_default=False, default=False, editable=False),
        ),
        migrations.RunPython(normalize_released_packets, preserve_untimed_acceptances),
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
        migrations.AlterField(
            model_name="packet",
            name="event",
            field=models.ForeignKey(
                "registration.event",
                blank=True,
                help_text="Set to the open event when the packet is released",
                null=True,
                on_delete=models.SET_NULL,
                related_name="packets",
            ),
        ),
        migrations.AlterField(
            model_name="packet",
            name="actual_distribution_time",
            field=models.DateTimeField(blank=True, help_text="When the packet was released", null=True),
        ),
        migrations.AlterField(
            model_name="packetdistribution",
            name="email_status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("sent", "Accepted"),
                    ("failed", "Failed"),
                    ("unconfirmed", "Check delivery"),
                ],
                db_index=True,
                default="pending",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="packetdistribution",
            name="email_attempts",
            field=models.PositiveIntegerField(db_default=0, default=0, editable=False),
        ),
    ]
