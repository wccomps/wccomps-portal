import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("registration", "0016_remove_teamregistration_edit_token")]

    operations = [
        migrations.CreateModel(
            name="FinalReport",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("snapshot_digest", models.CharField(max_length=64)),
                ("pdf", models.BinaryField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("issued_at", models.DateTimeField(null=True)),
                ("expires_at", models.DateTimeField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                (
                    "result",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="final_reports",
                        to="registration.eventresult",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(issued_at=None), fields=("result",), name="one_report_draft"
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(issued_at__isnull=False, revoked_at=None),
                        fields=("result",),
                        name="one_unrevoked_report",
                    ),
                ],
            },
        ),
    ]
