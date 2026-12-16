from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("scoring", "0054_scorecard_dispatch")]

    operations = [
        migrations.AddField(
            model_name="scorecardattempt",
            name="message_id",
            field=models.TextField(blank=True, db_default=""),
        ),
    ]
