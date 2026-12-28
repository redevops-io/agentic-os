"""Crash and recovery harness for the Mission Runtime (increment 1). Test and tool code only; nothing here ships.

    python -m tests.runtime_faults.run --out DIR [--subset fast|full] [--seed N]

``run.py`` has the usage and the exit codes, ``catalogue.py`` the scenarios, ``declaration.json`` the counts that are declared before a run,
``judge.py`` the invariants, ``observer.py`` the external provider and ``backends/`` the adapter seam for the runtime under test. POSIX only
(SIGKILL). Synthetic data, loopback only.
"""
