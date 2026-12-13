import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def keep_historical_scores(apps, schema_editor):
    # Existing approvals might have a copied, edited, missing or unapproved score row. None of
    # those cases can safely be inferred from a check/team match. Keep their existing scoring inputs.
    assignments = apps.get_model("orange_team", "OrangeAssignment")
    assignments.objects.using(schema_editor.connection.alias).filter(status="approved").update(uses_historical_score=True)


def refuse_if_assignments_are_publishing(apps, schema_editor):
    assignments = apps.get_model("orange_team", "OrangeAssignment")
    if (
        assignments.objects.using(schema_editor.connection.alias)
        .filter(status="approved", uses_historical_score=False)
        .exists()
    ):
        raise IrreversibleError("Old releases cannot read published Orange assignment scores.")
    if assignments.objects.using(schema_editor.connection.alias).filter(user__isnull=True).exists():
        raise IrreversibleError("Old releases require each Orange assignment to have an assignee.")


class Migration(migrations.Migration):
    dependencies = [("orange_team", "0012_orangeassignmentresult_points_awarded_and_more")]

    operations = [
        migrations.AddField(
            model_name="orangeassignment",
            name="uses_historical_score",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AlterField(
            model_name="orangeassignment",
            name="user",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="orange_assignments",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(keep_historical_scores, refuse_if_assignments_are_publishing),
    ]
