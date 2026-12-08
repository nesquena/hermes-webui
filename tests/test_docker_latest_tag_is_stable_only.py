"""`:latest` must track stable releases only (docs/docker.md).

docker/metadata-action defaults to `flavor: latest=auto`, which adds `latest`
to every `type=match` tag. With the exp-v* match rule that moved `latest` on
each experimental release, so `:latest` pointed at the newest experimental
build instead of the newest stable one.
"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"


def _meta_step():
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in data["jobs"].values():
        for step in job.get("steps", []):
            if str(step.get("uses", "")).startswith("docker/metadata-action@"):
                return step
    raise AssertionError("release.yml has no docker/metadata-action step")


def _lines(value):
    return [line.strip() for line in str(value or "").splitlines() if line.strip()]


def test_metadata_action_never_adds_latest_automatically():
    flavor = _lines(_meta_step()["with"].get("flavor"))
    assert "latest=false" in flavor


def test_only_the_stable_raw_rule_sets_latest():
    tags = _lines(_meta_step()["with"]["tags"])
    latest = [t for t in tags if "value=latest" in t]
    assert latest == ["type=raw,value=latest,enable=${{ steps.channel.outputs.is_stable == 'true' }}"]


def test_experimental_tag_stays_gated_to_experimental_releases():
    tags = _lines(_meta_step()["with"]["tags"])
    assert "type=raw,value=experimental,enable=${{ steps.channel.outputs.is_stable == 'false' }}" in tags


def test_docs_still_say_latest_is_stable():
    docs = (ROOT / "docs" / "docker.md").read_text(encoding="utf-8")
    assert "| `:latest` | stable |" in docs
