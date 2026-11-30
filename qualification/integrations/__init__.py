"""The integration qualification manifest: one file per record, a validator, and a deterministic generator.

See docs/integrations/QUALIFICATION_MANIFEST.md.
"""
from __future__ import annotations

from pathlib import Path

SCHEMA_ID = "redevops.integration-qualification/v1"
SNAPSHOT_SCHEMA_ID = "redevops.integration-qualification-snapshot/v2"
RELEASES_SCHEMA_ID = "redevops.integration-releases/v2"
GENERATOR = "qualification.integrations/2"
REPOSITORY = "redevops-io/agentic-os"

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RECORDS_DIR = HERE / "records"
RELEASES_FILE = HERE / "releases.json"
SNAPSHOT_FILE = HERE / "snapshot.json"
SCHEMA_FILE = HERE / "schema.json"
