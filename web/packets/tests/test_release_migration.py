import pytest
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from packets.models import Packet, PacketDistribution
from team.models import Team


@pytest.mark.django_db(transaction=True)
def test_release_migration_preserves_history_and_holds_legacy_uncertainty(current_event):
    before = [("packets", "0010_packet_stored_file")]
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    old_apps = executor.loader.project_state(before).apps
    old_packets = old_apps.get_model("packets", "Packet").objects
    old_distributions = old_apps.get_model("packets", "PacketDistribution").objects
    team = Team.objects.create(team_number=1, team_name="Team 01")
    other_team = Team.objects.create(team_number=2, team_name="Team 02")
    release_time = timezone.now()
    fields = {"title": "Rules", "file_data": b"%PDF", "filename": "rules.pdf", "file_size": 4, "uploaded_by": "gold"}

    try:
        executor.migrate(before)
        unfinished = old_packets.create(
            **fields, status="distributing", event_id=current_event.pk, actual_distribution_time=release_time
        )
        already_sent = old_packets.create(**fields, status="completed", event_id=current_event.pk)
        draft = old_packets.create(**fields, status="draft")
        cancelled = old_packets.create(**fields, status="cancelled")
        record = old_distributions.create(
            packet_id=unfinished.pk, team_id=team.pk, email_error_message="Check delivery", download_count=2
        )
        ambiguous = old_distributions.create(
            packet_id=already_sent.pk,
            team_id=team.pk,
            email_status="failed",
            email_error_message="Connection unexpectedly closed",
            email_sent_to="original@example.edu",
            email_sent_at=release_time,
        )
        untimed = old_distributions.create(
            packet_id=already_sent.pk,
            team_id=other_team.pk,
            email_status="sent",
            email_sent_to="legacy@example.edu",
        )
        refused = old_distributions.create(
            packet_id=cancelled.pk,
            team_id=team.pk,
            email_status="failed",
            email_error_message="No email address for team 1",
        )
        pending = old_distributions.create(packet_id=draft.pk, team_id=team.pk)

        MigrationExecutor(connection).migrate(latest)

        assert set(old_packets.filter(status__in=("distributing", "completed")).values_list("pk", flat=True)) == {
            unfinished.pk,
            already_sent.pk,
        }
        migrated = Packet.objects.get(pk=unfinished.pk)
        assert (migrated.status, migrated.actual_distribution_time, migrated.event_id, migrated.updated_at) == (
            "completed",
            release_time,
            current_event.pk,
            unfinished.updated_at,
        )
        assert Packet.objects.get(pk=draft.pk).status == "draft"
        assert Packet.objects.get(pk=cancelled.pk).status == "cancelled"
        migrated_record = PacketDistribution.objects.get(pk=record.pk)
        assert (migrated_record.email_status, migrated_record.email_error_message, migrated_record.download_count) == (
            "unconfirmed",
            "Check delivery",
            2,
        )
        assert migrated_record.updated_at == record.updated_at
        ambiguous = PacketDistribution.objects.get(pk=ambiguous.pk)
        assert (
            ambiguous.email_status,
            ambiguous.email_error_message,
            ambiguous.email_sent_to,
            ambiguous.email_sent_at,
        ) == (
            "unconfirmed",
            "Connection unexpectedly closed",
            "original@example.edu",
            release_time,
        )
        untimed = PacketDistribution.objects.get(pk=untimed.pk)
        assert untimed.email_sent_at is None
        untimed.mark_as_failed("The mail relay refused the email.")
        assert Packet.objects.with_distribution_stats().get(pk=already_sent.pk).ever_accepted_count == 2
        assert PacketDistribution.objects.get(pk=refused.pk).email_status == "failed"
        assert PacketDistribution.objects.get(pk=pending.pk).email_status == "pending"
        assert PacketDistribution.objects.visible_to(team).filter(packet_id=migrated.pk).exists()

        with pytest.raises(IrreversibleError, match="erase prior email acceptances"):
            MigrationExecutor(connection).migrate(before)
        assert Packet.objects.with_distribution_stats().get(pk=already_sent.pk).ever_accepted_count == 2
    finally:
        MigrationExecutor(connection).migrate(latest)
