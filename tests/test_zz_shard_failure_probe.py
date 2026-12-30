"""THROWAWAY (PR #1326): proves that one failing shard turns the required `pytest` check red. Reverted in the next commit."""


def test_deliberate_failure_to_prove_the_aggregator_fails():
    assert False, "deliberate failure: the `pytest` aggregator must be red for this run"
