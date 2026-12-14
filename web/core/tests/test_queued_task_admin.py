"""The QueuedTask admin's actions."""

import pytest
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.sites import site
from django.test import RequestFactory
from django.urls import reverse

from core.models import QueuedTask
from core.queued_tasks import SendScorecardTeam

pytestmark = pytest.mark.django_db


def test_retrying_failed_tasks_leaves_a_scrubbed_start_broadcast_failed(admin_user):
    """Its placeholder would go to every team."""
    from django.contrib.messages.storage.fallback import FallbackStorage
    from registration.services import START_MESSAGE_SCRUBBED

    scrubbed = QueuedTask.objects.create(
        task_type="broadcast_message",
        payload={"target": "all-teams", "message": START_MESSAGE_SCRUBBED, "sender": "Black Team"},
        status="failed",
    )
    other = QueuedTask.objects.create(task_type="log_to_channel", payload={"message": "hi"}, status="failed")
    request = RequestFactory().post("/")
    request.user = admin_user
    request.session = {}
    request._messages = FallbackStorage(request)

    site._registry[QueuedTask].retry_failed_tasks(request, QueuedTask.objects.all())

    statuses = dict(QueuedTask.objects.values_list("pk", "status"))
    assert statuses == {scrubbed.pk: "failed", other.pk: "pending"}
    assert "1 start broadcasts scrubbed when the event ended are not retried" in str(list(request._messages)[0])


def test_generic_retry_action_leaves_scorecard_delivery_failed(admin_client):
    (task,) = QueuedTask.enqueue(SendScorecardTeam(card_id=1))
    QueuedTask.objects.filter(pk=task.pk).update(status="failed", retry_count=5)
    other = QueuedTask.objects.create(task_type="log_to_channel", payload={"message": "hi"}, status="failed")

    response = admin_client.post(
        reverse("admin:core_queuedtask_changelist"),
        {"action": "retry_failed_tasks", "index": "0", ACTION_CHECKBOX_NAME: [task.pk, other.pk]},
        follow=True,
    )

    assert b"Reconcile unknown outcomes before sending again." in response.content
    task.refresh_from_db()
    other.refresh_from_db()
    assert (task.status, task.retry_count) == ("failed", 5)
    assert other.status == "pending"


@pytest.mark.parametrize("status", ["pending", "processing"])
def test_admin_cannot_delete_an_active_scorecard_job(admin_client, status):
    (task,) = QueuedTask.enqueue(SendScorecardTeam(card_id=1))
    QueuedTask.objects.filter(pk=task.pk).update(status=status)

    response = admin_client.post(reverse("admin:core_queuedtask_delete", args=[task.pk]), {"post": "yes"})

    assert response.status_code == 403
    assert QueuedTask.objects.filter(pk=task.pk, status=status).exists()


def test_admin_can_inspect_but_not_rewrite_or_delete_tasks(admin_client):
    task = QueuedTask.objects.create(task_type="log_to_channel", payload={"message": "original"}, status="completed")
    change = reverse("admin:core_queuedtask_change", args=[task.pk])
    assert b"original" in admin_client.get(change).content
    assert admin_client.post(reverse("admin:core_queuedtask_add"), {}).status_code == 403
    assert admin_client.post(change, {"status": "pending"}).status_code == 403
    delete = reverse("admin:core_queuedtask_delete", args=[task.pk])
    assert admin_client.post(delete, {"post": "yes"}).status_code == 403
    admin_client.post(
        reverse("admin:core_queuedtask_changelist"),
        {"action": "delete_selected", ACTION_CHECKBOX_NAME: [task.pk], "post": "yes"},
    )
    task.refresh_from_db()
    assert task.status == "completed"
