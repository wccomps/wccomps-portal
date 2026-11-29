import django.core.serializers.json
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("registration", "0016_remove_teamregistration_edit_token")]

    operations = [
        migrations.AlterField(model_name="eventarchive", name="data", field=models.BinaryField(null=True)),
        migrations.AddField(model_name="eventarchive", name="close_out_data", field=models.BinaryField(null=True)),
        migrations.AddConstraint(
            model_name="eventarchive",
            constraint=models.CheckConstraint(
                condition=models.Q(data__isnull=False) | models.Q(close_out_data__isnull=False),
                name="event_archive_has_payload",
            ),
        ),
        migrations.CreateModel(
            name="EventScoringEvidence",
            fields=[
                (
                    "event",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        serialize=False,
                        to="registration.event",
                    ),
                ),
                ("data", models.JSONField(encoder=django.core.serializers.json.DjangoJSONEncoder)),
            ],
        ),
    ]
