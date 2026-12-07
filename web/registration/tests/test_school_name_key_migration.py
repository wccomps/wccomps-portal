"""Migration 0010 makes School.name_key unlimited; going back refuses rather than cut longer keys to 255."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = ("registration", "0009_forget_unused_event_fields")
AFTER = ("registration", "0010_school_name_key_unlimited")


def _migrate(targets: list[tuple[str, str]]) -> ProjectState:
    return MigrationExecutor(connection).migrate(targets)


def _latest() -> list[tuple[str, str]]:
    return MigrationExecutor(connection).loader.graph.leaf_nodes()


def test_reversing_with_a_key_longer_than_255_stops_and_names_the_school() -> None:
    latest = _latest()
    try:
        School = _migrate([AFTER]).apps.get_model("registration", "School")
        name, key = "ß" * 200, "ss" * 200
        school = School.objects.create(name=name, name_key=key)
        try:
            with pytest.raises(RuntimeError, match=rf"longer than 255.*{name}"):
                _migrate([BEFORE])
            assert School.objects.get(pk=school.pk).name_key == key
        finally:
            School.objects.filter(pk=school.pk).delete()
    finally:
        _migrate(latest)


def test_reversing_with_short_keys_goes_back_and_forward() -> None:
    latest = _latest()
    try:
        School = _migrate([AFTER]).apps.get_model("registration", "School")
        school = School.objects.create(name="Short", name_key="short")
        old_school = _migrate([BEFORE]).apps.get_model("registration", "School")
        assert old_school.objects.get(pk=school.pk).name_key == "short"
        new_school = _migrate([AFTER]).apps.get_model("registration", "School")
        assert new_school.objects.get(pk=school.pk).name_key == "short"
    finally:
        _migrate(latest)
