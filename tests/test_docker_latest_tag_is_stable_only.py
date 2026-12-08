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
    return _meta_job_and_step()[1]


def _meta_job_and_step():
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in data["jobs"].values():
        for step in job.get("steps", []):
            if str(step.get("uses", "")).startswith("docker/metadata-action@"):
                return job, step
    raise AssertionError("release.yml has no docker/metadata-action step")


def _lines(value):
    return [line.strip() for line in str(value or "").splitlines() if line.strip()]


def _flavor_entries():
    """``(key, value)`` pairs of the metadata step's flavor input, in order.

    Entries may be split by newlines or commas, and keys and values are
    compared without surrounding spaces, so ``latest = false`` counts the same
    as ``latest=false``.
    """
    entries = []
    for line in _lines(_meta_step()["with"].get("flavor")):
        for part in line.split(","):
            key, sep, value = part.partition("=")
            if sep:
                entries.append((key.strip().lower(), value.strip().lower()))
    return entries


def test_metadata_action_never_adds_latest_automatically():
    # The action applies flavor entries in order, so the last ``latest`` wins:
    # a later ``latest=auto`` line would bring the bug back.
    latest = [value for key, value in _flavor_entries() if key == "latest"]
    assert latest and latest[-1] == "false", latest


def test_only_v_tags_count_as_stable_releases():
    """The ``latest`` rule is gated on the channel step; only a ``v*`` tag
    may set ``is_stable=true``, and that step runs before the metadata step."""
    job, meta = _meta_job_and_step()
    steps = job.get("steps", [])
    channel = [i for i, step in enumerate(steps) if step.get("id") == "channel"]
    assert len(channel) == 1, "expected one step with id: channel in the release job"
    assert channel[0] < steps.index(meta), "the channel step must run before the metadata step"
    run = _lines(steps[channel[0]]["run"])
    assert run[:2] == [
        'if [[ "${{ github.ref }}" == refs/tags/v* ]]; then',
        'echo "is_stable=true" >> "$GITHUB_OUTPUT"',
    ], run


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
