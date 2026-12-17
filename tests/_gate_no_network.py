"""A pytest plugin (``-p tests._gate_no_network``) for tests/test_stripe_replay_gate.py: it replaces the connectors ``UrllibTransport``
with one that opens no socket and answers every request 599, so the opt-in live gate test can be run to a FAILING end with no network."""
from __future__ import annotations


class _NoNetwork:
    calls = 0

    def request(self, method, url, *, headers=None, body=None, timeout=30.0):
        from redevops_connectors.transport import Response  # noqa: PLC0415
        type(self).calls += 1
        return Response(status=599, text="no network in this test")


def pytest_configure(config):
    import redevops_connectors  # noqa: PLC0415
    redevops_connectors.UrllibTransport = _NoNetwork
