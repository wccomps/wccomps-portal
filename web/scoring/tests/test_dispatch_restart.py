"""Kill the real queue consumer after a local relay takes DATA but before it returns its acknowledgement."""

import os
import socketserver
import subprocess
import sys
import threading
from contextlib import contextmanager
from datetime import date
from email import policy
from email.parser import BytesParser

import pytest
from django.db import connection
from registration.close_out_checks import close_out_warnings
from registration.models import Event, Season
from registration.services import set_team_school
from registration.stage import event_stage

from scoring.dispatch import dispatch_overview, queue_unsent
from scoring.models import ScorecardAttempt, ServiceScore
from team.models import Team

pytestmark = pytest.mark.django_db(transaction=True)


@contextmanager
def interrupted_relay():
    stored, release_reply = threading.Event(), threading.Event()
    messages = []

    class Relay(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(15)
            self.wfile.write(b"220 localhost\r\n")
            authenticated = False
            while command := self.rfile.readline():
                verb = command.split()[0].upper()
                if verb == b"EHLO":
                    self.wfile.write(b"250-localhost\r\n250 AUTH PLAIN\r\n")
                    continue
                if verb == b"AUTH":
                    authenticated = True
                    self.wfile.write(b"235 authenticated\r\n")
                    continue
                if not authenticated:
                    self.wfile.write(b"530 authentication required\r\n")
                    continue
                if verb == b"DATA":
                    self.wfile.write(b"354 continue\r\n")
                    chunks = []
                    while (line := self.rfile.readline()) not in (b".\r\n", b""):
                        chunks.append(line[1:] if line.startswith(b"..") else line)
                    if not line:
                        return
                    messages.append(BytesParser(policy=policy.default).parsebytes(b"".join(chunks)))
                    if len(messages) == 1:
                        stored.set()
                        release_reply.wait(15)
                elif verb == b"QUIT":
                    self.wfile.write(b"221 bye\r\n")
                    return
                self.wfile.write(b"250 OK\r\n")

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Relay) as server:
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address[1], stored, release_reply, messages
        finally:
            release_reply.set()
            server.shutdown()
            thread.join()


def test_worker_death_after_relay_takes_one_card_is_not_a_second_send():
    event = Event.objects.create(
        season=Season.objects.create(name="Season", year=2026), date=date(2026, 10, 3), name="Inv", is_active=True
    )
    for n in (1, 2):
        team = Team.objects.create(team_number=n, team_name=f"Team {n}", is_active=True)
        set_team_school(team, f"School {n}", contact_email=f"school{n}@example.invalid")
        ServiceScore.objects.create(team=team, service_points=100 * n)
    event.roster_state = Event.RosterState.FROZEN
    event.save(update_fields=["roster_state"])

    def queue():
        return queue_unsent(
            event_id=event.pk,
            roster_token=dispatch_overview().roster_token,
            actor="gold",
            custom_message="",
            confirm_legacy=False,
            team_number=None,
        )

    assert queue() == 2
    assert queue() == 0
    # pytest's test DB (including its xdist suffix); never run the child's queue against the ordinary DB.
    db_name = connection.settings_dict["NAME"]
    assert db_name.startswith("test_")
    program = (
        "import django; django.setup(); import asyncio; from core.worker_tasks import WorkerQueueProcessor\n"
        "async def consume():\n"
        " p=WorkerQueueProcessor(); await p.recover_stranded(); await p.process_pending()\n"
        "asyncio.run(consume())"
    )
    with interrupted_relay() as (port, stored, release_reply, messages):
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "portal.test_settings",
            "DB_NAME": db_name,
            "EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "EMAIL_HOST": "127.0.0.1",
            "EMAIL_PORT": str(port),
            "DEFAULT_FROM_EMAIL": "scorecards@example.invalid",
            "EMAIL_HOST_USER": "fixture-mailer",
            "EMAIL_HOST_PASSWORD": "fixture-only",
            "EMAIL_USE_TLS": "false",
            "EMAIL_USE_SSL": "false",
            "SCORECARD_SEND_CONCURRENCY": "1",
        }
        cmd = [sys.executable, "-c", program]
        with subprocess.Popen(cmd, env=env) as process:  # noqa: S603 -- fixed local test worker
            try:
                assert stored.wait(15), "No complete message reached the local relay"
            finally:
                process.kill()
                process.wait(timeout=5)
                release_reply.set()
        subprocess.run(cmd, env=env, timeout=20, check=True)  # noqa: S603
        assert queue() == 0
        subprocess.run(cmd, env=env, timeout=20, check=True)  # noqa: S603

    assert sorted(str(m["To"]) for m in messages) == ["school1@example.invalid", "school2@example.invalid"]
    assert all(next(m.iter_attachments()).get_payload(decode=True).startswith(b"%PDF-") for m in messages)
    results = dict(ScorecardAttempt.objects.values_list("address", "status"))
    assert results == {str(messages[0]["To"]): "unknown", str(messages[1]["To"]): "accepted"}
    assert not event_stage().scorecards_emailed
    assert any("1 address still needs delivery review" in w.text for w in close_out_warnings(event))
