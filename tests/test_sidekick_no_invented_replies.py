"""Sidekick must not answer from the hosted demo's scripts on a deployment that serves real (or no) data.

A website review found, on the published 0.1.7 desktop, invented facts on an empty install ("Mission #4821", "billing.refund.execute is a tier-4 action",
"Slack/HubSpot/Stripe are connected"). The packaged 0.1.8 app mounts the person's own context, which already stops these scripts; this test pins the second
guard: the scripts need a provider that serves the sample fixtures, even when no context is mounted.
"""
from agentic_os.projects_api import LiveProjectionProvider, SampleProjectionProvider, sidekick_reply

QUESTIONS = (
    "Which active mission is affected?",
    "Why does this need approval?",
    "Can you handle refunds on WhatsApp?",
    "should refunds above $500 need two approvers?",
)
INVENTED = ("#4821", "tier-4", "Slack/HubSpot/Stripe", "refunds above $500 require two approvers", "Pause scheduled")


def test_a_deployment_that_serves_real_data_never_answers_from_the_demo_scripts():
    prov = LiveProjectionProvider()
    assert prov.serves_fixtures is False
    for q in QUESTIONS:
        r = sidekick_reply({"section": "Missions"}, q, prov, context=None)
        blob = (r.get("text", "") + " " + " ".join(a.get("label", "") for a in r.get("actions", []))).lower()
        for bad in INVENTED:
            assert bad.lower() not in blob, (q, bad, r)


def test_the_hosted_demo_keeps_its_scripts():
    prov = SampleProjectionProvider()
    assert prov.serves_fixtures is True
    assert "tier-4" in sidekick_reply({"section": "Missions"}, "why does this need approval?", prov, context=None)["text"].lower()
