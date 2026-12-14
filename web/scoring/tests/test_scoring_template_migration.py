import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

BEFORE = [("scoring", "0056_orange_adjustment_origin")]
AFTER = [("scoring", "0057_seed_scoring_template")]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("has_templates", [False, True])
def test_migration_seeds_only_when_there_is_no_saved_scoring_setup(has_templates):
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        old = executor.migrate(BEFORE).apps.get_model("scoring", "ScoringTemplate")
        old.objects.all().delete()
        if has_templates:
            old.objects.create(service_weight=50, inject_weight=30, service_max=1000, inject_max=500)
            old.objects.create(service_weight=30, inject_weight=50, service_max=2000, inject_max=700)
        before = list(old.objects.order_by("pk").values())

        new = MigrationExecutor(connection).migrate(AFTER).apps.get_model("scoring", "ScoringTemplate")
        if has_templates:
            assert list(new.objects.order_by("pk").values()) == before
        else:
            assert new.objects.values_list(
                "service_weight", "inject_weight", "orange_weight", "service_max", "inject_max"
            ).get() == (40, 40, 20, 11454, 3060)
    finally:
        MigrationExecutor(connection).migrate(latest)
