"""Ad-hoc probe: physical prefix-read count + save timing per save (#8796).

Not a committed test -- a measurement harness for the acceptance report.
Run:  .venv/bin/python scripts/probe_8796_prefix_reads.py

The same fixture is measured for two shapes:
  * ordinary   -- a normal sidecar (metadata prefix well inside the budget)
  * oversized  -- a sidecar whose metadata field is 1.1 MB, i.e. the prefix
    reader has to walk the whole budget to find the stop key

For the oversized shape the blob is re-injected BEFORE every save, because
save() replaces the sidecar: without the re-injection the second save would
read a normal-sized file and the group would measure nothing.
"""
import json
import pathlib
import sys
import tempfile
import time
from collections import OrderedDict

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import api.models as M  # noqa: E402

BLOB_BYTES = 1_100_000


def _msgs(n):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(n)]


def _install_counter():
    real = M._read_metadata_json_prefix
    calls = []

    def counted(path, *a, **k):
        calls.append(str(path))
        return real(path, *a, **k)

    M._read_metadata_json_prefix = counted
    return calls, real


def _inject_blob(path, blob_bytes):
    """Put a large metadata field BEFORE ``messages`` in the sidecar."""
    body = json.loads(path.read_text(encoding="utf-8"))
    ordered = {}
    for k, v in body.items():
        if k == "messages":
            ordered["blob"] = "x" * blob_bytes
        ordered[k] = v
    path.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")


def measure(label, *, blob_bytes=0, n_saves=5):
    with tempfile.TemporaryDirectory() as d:
        sdir = pathlib.Path(d) / "sessions"
        sdir.mkdir(parents=True, exist_ok=True)
        old_dir, old_sessions, old_index = M.SESSION_DIR, M.SESSIONS, M.SESSION_INDEX_FILE
        M.SESSION_DIR = sdir
        M.SESSIONS = OrderedDict()
        M.SESSION_INDEX_FILE = sdir / "_index.json"
        try:
            sid = f"sess-8796-{label}"
            s = M.Session(session_id=sid, title="T", workspace=d, model="glm", messages=_msgs(2))
            s.save()
            path = sdir / f"{sid}.json"

            calls, real = _install_counter()
            try:
                counts = []
                timings = []
                sizes = []
                for _ in range(n_saves):
                    if blob_bytes:
                        _inject_blob(path, blob_bytes)
                    sizes.append(path.stat().st_size)
                    calls.clear()
                    t0 = time.perf_counter()
                    s.save()
                    timings.append((time.perf_counter() - t0) * 1000.0)
                    counts.append(len(calls))
            finally:
                M._read_metadata_json_prefix = real

            ordered_t = sorted(timings)
            median = ordered_t[len(ordered_t) // 2]
            print(f"[{label}] sidecar_bytes={sizes[0]} reads_per_save={counts} "
                  f"median_save_ms={median:.2f} all_ms={[round(t, 2) for t in timings]}")
            return {
                "label": label,
                "sidecar_bytes": sizes[0],
                "reads_per_save": counts,
                "median_save_ms": round(median, 2),
                "all_save_ms": [round(t, 2) for t in timings],
            }
        finally:
            M.SESSION_DIR, M.SESSIONS, M.SESSION_INDEX_FILE = old_dir, old_sessions, old_index


if __name__ == "__main__":
    results = [
        measure("ordinary"),
        measure("oversized", blob_bytes=BLOB_BYTES),
    ]
    print()
    print(json.dumps(results, indent=2))
