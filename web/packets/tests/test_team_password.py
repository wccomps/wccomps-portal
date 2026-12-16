"""A packet email carries the team's password: concurrent sends set it once and share it."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import close_old_connections
from registration.models import School

from packets.models import Packet
from packets.services import PacketDistributionService
from team.models import SchoolInfo, Team

# The two sends run in their own threads, which see only committed rows
pytestmark = pytest.mark.django_db(transaction=True)


def test_two_concurrent_sends_reset_the_password_once():
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    SchoolInfo.objects.create(team=team, school=School.for_name("School One"), contact_email="c@example.edu")
    packet = Packet.with_file(b"%PDF", "rules.pdf", title="Rules")
    start = Barrier(2, timeout=5)

    def send(address):
        try:
            start.wait()
            PacketDistributionService().send_test_packet_email(packet, team, address)
        finally:
            close_old_connections()

    with (
        patch("core.authentik_utils.AuthentikManager") as cls,
        patch("packets.services.EmailMultiAlternatives.send", autospec=True, return_value=1) as submit,
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        manager = cls.return_value.__enter__.return_value
        manager.find_user.return_value = {"pk": 5, "username": "team01", "uid": "sub-01"}
        sends = [executor.submit(send, address) for address in ("first@example.edu", "second@example.edu")]
        for result in sends:
            result.result(timeout=5)

    manager.set_password.assert_called_once()
    password = manager.set_password.call_args.args[1]
    assert SchoolInfo.objects.get(team=team).password == password
    sent = {call.args[0].to[0]: call.args[0].body for call in submit.call_args_list}
    assert set(sent) == {"first@example.edu", "second@example.edu"}
    assert all(password in body for body in sent.values())
