"""Keep the version reported to Perch in step with Home Assistant."""

import json
from pathlib import Path

from custom_components.perch import const


def test_companion_version_matches_manifest() -> None:
    manifest = Path(const.__file__).with_name("manifest.json")
    assert const.COMPANION_VERSION == json.loads(manifest.read_text(encoding="utf-8"))["version"]
