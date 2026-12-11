"""`:latest` must track stable releases only (docs/docker.md).

docker/metadata-action defaults to `flavor: latest=auto`, which adds `latest`
to every `type=match` tag. With the exp-v* match rule that moved `latest` on
each experimental release, so `:latest` pointed at the newest experimental
build instead of the newest stable one.
"""
import csv
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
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

    Entries are split like docker/metadata-action v5 splits them: one record
    per line, each CSV-split on commas (so a quoted ``"latest=auto"`` is still
    read), then each field split on the first ``=``. Keys and values are
    compared without surrounding spaces, so ``latest = false`` counts the same
    as ``latest=false``.
    """
    entries = []
    for line in _lines(_meta_step()["with"].get("flavor")):
        for part in next(csv.reader([line], skipinitialspace=True)):
            key, sep, value = part.partition("=")
            if sep:
                entries.append((key.strip().lower(), value.strip().lower()))
    return entries


def test_metadata_action_never_adds_latest_automatically():
    # The action applies flavor entries in order, so the last ``latest`` wins:
    # a later ``latest=auto`` line would bring the bug back.
    latest = [value for key, value in _flavor_entries() if key == "latest"]
    assert latest and latest[-1] == "false", latest


def _channel_step():
    """The release job's one ``id: channel`` step, checked to run before the
    metadata step that reads its ``is_stable`` output."""
    job, meta = _meta_job_and_step()
    steps = job.get("steps", [])
    channel = [i for i, step in enumerate(steps) if step.get("id") == "channel"]
    assert len(channel) == 1, "expected one step with id: channel in the release job"
    assert channel[0] < steps.index(meta), "the channel step must run before the metadata step"
    return steps[channel[0]]


def test_channel_step_runs_once_before_the_metadata_step():
    assert _channel_step().get("run")


_GITHUB_REF_EXPR = re.compile(r"\$\{\{\s*github\.ref\s*\}\}")


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("ref, stable", [
    ("refs/tags/v0.52.777", "true"),
    ("refs/tags/exp-v0.52.793", "false"),
    ("refs/heads/master", "false"),
])
def test_channel_step_marks_only_v_tags_stable(tmp_path, ref, stable):
    """Run the channel step's own script for a stable tag, an experimental tag
    and a branch, and check the last ``is_stable`` value it writes. Testing what
    the script does, not its text, catches an added branch or a flipped
    ``else`` that would mark experimental releases stable again."""
    script = _GITHUB_REF_EXPR.sub(ref, _channel_step()["run"])
    assert "${{" not in script, "the channel step uses an expression this test cannot evaluate"
    out = tmp_path / "github_output"
    out.write_text("", encoding="utf-8")
    bash = shutil.which("bash")
    assert bash is not None
    subprocess.run(
        [bash, "-e", "-c", script],
        check=True,
        timeout=30,
        env={
            "PATH": os.pathsep.join([os.path.dirname(bash), "/usr/bin", "/bin"]),
            "GITHUB_REF": ref,
            "GITHUB_OUTPUT": str(out),
        },
    )
    values = [
        line.split("=", 1)[1].strip()
        for line in out.read_text(encoding="utf-8").splitlines()
        if line.startswith("is_stable=")
    ]
    assert values and values[-1] == stable, (ref, values)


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
