from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("team", "0018_team_channels_need_clearing")]

    operations = [
        migrations.AddField(
            model_name="team",
            name="school_revision",
            field=models.PositiveBigIntegerField(db_default=0, default=0, editable=False),
        ),
    ]
