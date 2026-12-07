import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("registration", "0018_merge_closeout_evidence_finalreport"),
    ]

    operations = [
        migrations.CreateModel(
            name="EventScoreSlot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("event", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="registration.event")),
                (
                    "owner",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="registration.eventteamassignment",
                    ),
                ),
                (
                    "owner_school",
                    models.ForeignKey(
                        null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="registration.school"
                    ),
                ),
                ("team", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="team.team")),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("event", "team"), name="one_live_score_owner_per_event_slot")
                ]
            },
        ),
        migrations.AddField(
            model_name="eventresult",
            name="email_ownership_verified",
            field=models.BooleanField(default=True),
        ),
        migrations.AlterField(
            model_name="eventresult",
            name="email_ownership_verified",
            field=models.BooleanField(default=False),
        ),
    ]
