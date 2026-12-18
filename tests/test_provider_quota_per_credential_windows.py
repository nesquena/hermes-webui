"""Per-credential quota windows for /api/provider/quota (card #14527).

A credential pool can hold several OpenCode Go plans. The top-level
``account_limits.windows`` stays the aggregate the composer chip reads; the
additive ``credentials`` list carries one entry per credential so the Settings
panel can show every plan. One credential must answer exactly as before.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import api.config as config
import api.profiles as profiles

ROOT = Path(__file__).resolve().parents[1]

_ENV_KEYS = ("OPENCODE_GO_API_KEY", "OPENCODE_API_KEY")
_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
_AGGREGATE_KEY = "private-aggregate-key"
_CRED_A = "private-credential-a"
_CRED_B = "private-credential-b"


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        return self._payload if size is None or size < 0 else self._payload[:size]


def _with_config(model=None, providers=None):
    old_cfg = dict(config.cfg)
    old_mtime = config._cfg_mtime
    old_path = getattr(config, "_cfg_path", None)
    config.cfg.clear()
    config.cfg["model"] = model or {}
    if providers is not None:
        config.cfg["providers"] = providers
    try:
        config._cfg_mtime = Path(config._get_config_path()).stat().st_mtime
    except Exception:
        config._cfg_mtime = 0.0
    config._cfg_path = config._get_config_path()
    return old_cfg, (old_mtime, old_path)


def _restore_config(old_cfg, old_mtime):
    if isinstance(old_mtime, tuple):
        old_mtime, old_path = old_mtime
    else:
        old_path = getattr(config, "_cfg_path", None)
    config.cfg.clear()
    config.cfg.update(old_cfg)
    config._cfg_mtime = old_mtime
    config._cfg_path = old_path


def _entry(label, token, *, entry_id=None, status="ok"):
    return {
        "id": entry_id or ("id-" + label),
        "label": label,
        "runtime_api_key": token,
        "last_status": status,
    }


def _opener(responses, calls):
    """An opener that answers by bearer token; a missing token raises a network error."""

    def open(req, timeout=None):
        auth = req.headers.get("Authorization")
        calls.append({
            "url": req.full_url,
            "authorization": auth,
            "session": req.headers.get("X-opencode-session"),
        })
        body = responses.get(auth)
        if body is None:
            raise OSError("probe unavailable")
        return _FakeResponse(json.dumps(body).encode("utf-8"))

    return open


@pytest.fixture(autouse=True)
def _fresh_caches():
    """Both caches are process-wide; never let one test's payload reach another."""
    import api.providers as providers

    config._CREDENTIAL_POOL_CACHE.clear()
    providers._POOL_USAGE_CACHE.clear()
    getattr(providers, "_POOL_USAGE_CACHE_CLAIMS", {}).clear()
    yield
    config._CREDENTIAL_POOL_CACHE.clear()
    providers._POOL_USAGE_CACHE.clear()
    getattr(providers, "_POOL_USAGE_CACHE_CLAIMS", {}).clear()


def _idless_entry(label, token, *, status="ok"):
    """A credential-pool entry the auth store never gave an id."""
    entry = {
        "runtime_api_key": token,
        "last_status": status,
    }
    if label:
        entry["label"] = label
    return entry


def _quota(
    monkeypatch,
    tmp_path,
    *,
    pool_payloads,
    responses,
    key=_AGGREGATE_KEY,
    provider="opencode-go",
    refresh=False,
    home=None,
    opener=None,
):
    """Run get_provider_quota() for opencode-go with a pinned pool and probe responses."""
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home or tmp_path)
    for env_var in _ENV_KEYS:
        monkeypatch.delenv(env_var, raising=False)
    if key:
        monkeypatch.setenv("OPENCODE_GO_API_KEY", key)
    old_cfg, old_mtime = _with_config(model={"provider": provider})
    import api.providers as providers

    real_env_var_for = providers._provider_env_var_for
    monkeypatch.setattr(
        providers, "_provider_env_var_for",
        lambda pid: "OPENCODE_GO_API_KEY" if pid == "opencode-go" else real_env_var_for(pid),
    )
    calls = []
    monkeypatch.setattr(
        providers, "_BEARER_QUOTA_OPENER",
        SimpleNamespace(open=opener or _opener(responses, calls)),
    )
    if isinstance(pool_payloads, Exception):
        def _fail(_provider):
            raise pool_payloads

        monkeypatch.setattr(providers, "_pool_entry_payloads", _fail)
    else:
        monkeypatch.setattr(providers, "_pool_entry_payloads", lambda _provider: list(pool_payloads))
    try:
        result = providers.get_provider_quota(refresh=refresh)
    finally:
        _restore_config(old_cfg, old_mtime)
    return result, calls


_AGGREGATE_RESPONSE = {"usage": {"weekly": {"percent": 30}}}
_CRED_A_RESPONSE = {
    "usage": {
        "rolling": {"percent": 40, "status": "ok", "resetsAt": "2030-03-17T17:30:00Z"},
        "weekly": {"percent": 70, "status": "ok", "resetsAt": "2030-03-24T12:30:00Z"},
    },
}
_CRED_B_RESPONSE = {"usage": {"weekly": {"percent": 10}}, "plan": "Team"}


def test_single_credential_payload_is_unchanged(monkeypatch, tmp_path):
    """One configured credential keeps the exact single-window payload (no credentials key)."""
    result, calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=[_entry("only", _CRED_A)],
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
        },
    )

    assert "credentials" not in result
    assert [w["label"] for w in result["account_limits"]["windows"]] == ["Weekly"]
    assert result["account_limits"]["pool"]["total_credentials"] == 1
    assert result["account_limits"]["pool"]["credentials"][0]["windows"] == []
    # A one-credential pool is not probed: only the aggregate usage call went out.
    assert [call["authorization"] for call in calls] == ["Bearer " + _AGGREGATE_KEY]


def test_two_credentials_get_aggregate_plus_per_credential_windows(monkeypatch, tmp_path):
    result, calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=[_entry("primary", _CRED_A), _entry("backup", _CRED_B)],
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: _CRED_A_RESPONSE,
            "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        },
    )

    # The aggregate is untouched: the chip still reads this exact window.
    assert [w["label"] for w in result["account_limits"]["windows"]] == ["Weekly"]
    assert result["account_limits"]["windows"][0]["remaining_percent"] == 70.0

    assert [c["label"] for c in result["credentials"]] == ["primary", "backup"]
    first, second = result["credentials"]
    assert [w["label"] for w in first["windows"]] == ["5-hour", "Weekly"]
    assert [w["remaining_percent"] for w in first["windows"]] == [60.0, 30.0]
    assert first["plan"] == "primary"
    assert second["plan"] == "Team"
    assert [w["remaining_percent"] for w in second["windows"]] == [90.0]

    # Every pool probe carries the mandatory session header and hits the usage URL.
    pool_calls = [call for call in calls if call["authorization"] != "Bearer " + _AGGREGATE_KEY]
    assert len(pool_calls) == 2
    assert all(call["url"] == _USAGE_URL for call in pool_calls)
    assert all(call["session"] for call in pool_calls)


def test_credentials_payload_never_contains_tokens(monkeypatch, tmp_path):
    result, _calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=[_entry("primary", _CRED_A), _entry("backup", _CRED_B)],
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: _CRED_A_RESPONSE,
            "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        },
    )

    serialized = json.dumps(result)
    for secret in (_AGGREGATE_KEY, _CRED_A, _CRED_B):
        assert secret not in serialized
    assert set(result["credentials"][0]) == {
        "label", "status", "plan", "windows", "details", "unavailable_reason", "retry_after",
    }


def test_failed_probe_leaves_only_that_row_without_windows(monkeypatch, tmp_path):
    result, _calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=[_entry("primary", _CRED_A), _entry("backup", _CRED_B)],
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: _CRED_A_RESPONSE,
            # _CRED_B raises: the probe must degrade, not fail the endpoint.
        },
    )

    assert result["status"] == "available"
    primary, backup = result["credentials"]
    assert len(primary["windows"]) == 2
    assert backup["windows"] == []
    assert backup["plan"] is None


@pytest.mark.parametrize("pool_failure", [OSError("unreadable"), None])
def test_missing_or_unreadable_credentials_file_still_answers(monkeypatch, tmp_path, pool_failure):
    result, _calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=pool_failure if pool_failure is not None else [],
        responses={},  # the aggregate call fails too: a degraded answer, never a 500
    )

    assert result["ok"] is False
    assert result["status"] == "unavailable"
    assert result["account_limits"] is None
    assert "credentials" not in result


def test_probe_results_are_cached_per_credential(monkeypatch, tmp_path):
    import api.providers as providers

    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
    calls = []
    monkeypatch.setattr(
        providers, "_BEARER_QUOTA_OPENER",
        SimpleNamespace(open=_opener({"Bearer " + _CRED_A: _CRED_A_RESPONSE}, calls)),
    )
    payloads = [_entry("primary", _CRED_A), _entry("backup", _CRED_B)]
    monkeypatch.setattr(providers, "_pool_entry_payloads", lambda _provider: payloads)

    first = providers._local_pool_snapshot("opencode-go")
    second = providers._local_pool_snapshot("opencode-go")

    assert len(calls) == 2, "both credentials probed once"
    assert first.pool["credentials"][0]["windows"] == second.pool["credentials"][0]["windows"]
    assert len(second.pool["credentials"][0]["windows"]) == 2


def test_cached_windows_are_scoped_to_the_active_profile(monkeypatch, tmp_path):
    """A cloned profile copies auth.json, so entry ids repeat: the cache must not."""
    payloads = [_entry("primary", _CRED_A), _entry("backup", _CRED_B)]
    first, _first_calls = _quota(
        monkeypatch, tmp_path, home=tmp_path / "profile-a",
        pool_payloads=payloads,
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: _CRED_A_RESPONSE,
            "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        },
    )
    assert [w["remaining_percent"] for w in first["credentials"][0]["windows"]] == [60.0, 30.0]

    # Same entry ids (the copied auth.json), different usage behind them.
    changed_a = {"usage": {"rolling": {"percent": 95, "status": "ok"}}}
    second, second_calls = _quota(
        monkeypatch, tmp_path, home=tmp_path / "profile-b",
        pool_payloads=payloads,
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: changed_a,
            "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        },
    )

    assert [w["remaining_percent"] for w in second["credentials"][0]["windows"]] == [5.0]
    pool_calls = [c for c in second_calls if c["authorization"] != "Bearer " + _AGGREGATE_KEY]
    assert len(pool_calls) == 2, "profile B probed its own credentials instead of reusing A's"


def test_two_id_less_entries_do_not_share_a_cached_probe(monkeypatch, tmp_path):
    """Entries with no id are distinct credentials even when their label matches."""
    payloads = [_idless_entry("shared", _CRED_A), _idless_entry("shared", _CRED_B)]
    result, calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=payloads,
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: _CRED_A_RESPONSE,
            "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        },
    )

    first, second = result["credentials"]
    assert [w["remaining_percent"] for w in first["windows"]] == [60.0, 30.0]
    assert [w["remaining_percent"] for w in second["windows"]] == [90.0]
    pool_calls = [c for c in calls if c["authorization"] != "Bearer " + _AGGREGATE_KEY]
    assert len(pool_calls) == 2


def test_an_id_less_entry_does_not_collide_with_a_labelled_one(monkeypatch, tmp_path):
    """An entry id and a label are different namespaces, even for the same string."""
    payloads = [
        {"id": "shared", "label": "alpha", "runtime_api_key": _CRED_A, "last_status": "ok"},
        _idless_entry("shared", _CRED_B),
    ]
    result, _calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=payloads,
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: _CRED_A_RESPONSE,
            "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        },
    )

    first, second = result["credentials"]
    assert [w["remaining_percent"] for w in first["windows"]] == [60.0, 30.0]
    assert [w["remaining_percent"] for w in second["windows"]] == [90.0]


def test_refresh_reprobes_windows_and_a_fixed_credential(monkeypatch, tmp_path):
    """refresh=True must bypass the cache read, cached failures included."""
    payloads = [_entry("primary", _CRED_A), _entry("backup", _CRED_B)]
    first, _first_calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=payloads,
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: _CRED_A_RESPONSE,
            # _CRED_B raises: its empty row is cached as a failure.
        },
    )
    assert [w["remaining_percent"] for w in first["credentials"][0]["windows"]] == [60.0, 30.0]
    assert first["credentials"][1]["windows"] == []

    changed_a = {"usage": {"rolling": {"percent": 95, "status": "ok"}}}
    second, second_calls = _quota(
        monkeypatch, tmp_path, refresh=True,
        pool_payloads=payloads,
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: changed_a,
            "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        },
    )
    pool_calls = [c for c in second_calls if c["authorization"] != "Bearer " + _AGGREGATE_KEY]
    assert len(pool_calls) == 2, "refresh re-probed both credentials"
    assert [w["remaining_percent"] for w in second["credentials"][0]["windows"]] == [5.0]
    assert [w["remaining_percent"] for w in second["credentials"][1]["windows"]] == [90.0]

    # The refreshed values replaced the cached ones: a plain read sees them, not the
    # superseded payload and not the stale failure.
    third, third_calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=payloads,
        responses={"Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE},
    )
    assert [w["remaining_percent"] for w in third["credentials"][0]["windows"]] == [5.0]
    assert [w["remaining_percent"] for w in third["credentials"][1]["windows"]] == [90.0]
    assert [c for c in third_calls if c["authorization"] != "Bearer " + _AGGREGATE_KEY] == []


def test_probes_run_concurrently_under_one_shared_deadline(monkeypatch, tmp_path):
    """Five slow credentials must overlap: the endpoint waits ~once, not five times."""
    tokens = ["concurrent-credential-" + str(index) for index in range(1, 6)]

    def slow_opener(req, timeout=None):
        if req.headers.get("Authorization") == "Bearer " + _AGGREGATE_KEY:
            return _FakeResponse(json.dumps(_AGGREGATE_RESPONSE).encode("utf-8"))
        time.sleep(0.4)
        return _FakeResponse(json.dumps({"usage": {"weekly": {"percent": 10}}}).encode("utf-8"))

    started = time.monotonic()
    result, _calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=[_entry("c" + str(i), token) for i, token in enumerate(tokens, 1)],
        responses={},
        opener=slow_opener,
    )
    elapsed = time.monotonic() - started

    assert [len(row["windows"]) for row in result["credentials"]] == [1] * 5
    # Serial probing costs 5 x 0.4 s = 2.0 s; one shared deadline costs ~0.4 s.
    assert elapsed < 1.2, "probes did not overlap (%.2fs for five 0.4s probes)" % elapsed


def test_a_timed_out_probe_still_yields_its_row_as_a_failure(monkeypatch, tmp_path):
    """The shared deadline bounds the endpoint and a slow credential keeps its row."""
    import api.providers as providers

    monkeypatch.setattr(providers, "_PROVIDER_QUOTA_TIMEOUT_SECONDS", 0.25)

    def uneven_opener(req, timeout=None):
        auth = req.headers.get("Authorization")
        if auth == "Bearer " + _AGGREGATE_KEY:
            return _FakeResponse(json.dumps(_AGGREGATE_RESPONSE).encode("utf-8"))
        if auth == "Bearer " + _CRED_A:
            time.sleep(0.6)  # outlives the deadline
            return _FakeResponse(json.dumps(_CRED_A_RESPONSE).encode("utf-8"))
        return _FakeResponse(json.dumps(_CRED_B_RESPONSE).encode("utf-8"))

    started = time.monotonic()
    result, _calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=[_entry("primary", _CRED_A), _entry("backup", _CRED_B)],
        responses={},
        opener=uneven_opener,
    )
    elapsed = time.monotonic() - started

    assert [row["label"] for row in result["credentials"]] == ["primary", "backup"]
    assert result["credentials"][0]["windows"] == [], "a timed-out probe is a failure row"
    assert [w["remaining_percent"] for w in result["credentials"][1]["windows"]] == [90.0]
    assert elapsed < 0.6, "the deadline, not the slow probe, bounded the endpoint"


def test_non_opencode_go_multi_credential_pool_keeps_its_payload_shape(monkeypatch, tmp_path):
    """Only opencode-go is widened: other pools keep the pre-PR payload."""
    result, calls = _quota(
        monkeypatch, tmp_path, provider="zai", key=None,
        pool_payloads=[_entry("primary", _CRED_A), _entry("backup", _CRED_B)],
        responses={},
    )

    assert result["provider"] == "zai"
    assert "credentials" not in result
    assert len(result["account_limits"]["pool"]["credentials"]) == 2
    assert calls == []


# --- Refresh versus a superseded probe ---------------------------------------
#
# A probe whose request already timed out keeps running. If Refresh completes before
# it, the older probe must not publish: it would replace the refreshed windows (or the
# refreshed rows, on a late failure) for another full cache lifetime. Ownership is a
# generation claimed before the network work starts; a completion timestamp cannot do
# this job because the superseded worker finishes last and would look newest.


def _superseded_probe_scenario(monkeypatch, tmp_path, *, late_returns_payload):
    """Ordinary request times out while A's probe is in flight, then Refresh runs.

    ``late_returns_payload`` is what the superseded probe finally answers, or an
    exception instance for the stale-failure schedule. Returns the result the next
    ordinary poll reads after the superseded probe has finished.
    """
    import threading

    import api.providers as providers

    monkeypatch.setattr(providers, "_PROVIDER_QUOTA_TIMEOUT_SECONDS", 0.4)
    a_started = threading.Event()
    release = threading.Event()
    late_returns = threading.Event()
    state = {"a_calls": 0}
    fresh = {"usage": {"rolling": {"percent": 10, "status": "ok"}}}   # 90 left

    def opener(req, timeout=None):
        auth = req.headers.get("Authorization")
        if auth == "Bearer " + _AGGREGATE_KEY:
            return _FakeResponse(json.dumps(_AGGREGATE_RESPONSE).encode("utf-8"))
        if auth == "Bearer " + _CRED_B:
            return _FakeResponse(json.dumps(_CRED_B_RESPONSE).encode("utf-8"))
        state["a_calls"] += 1
        if state["a_calls"] == 1:
            a_started.set()
            try:
                release.wait(5.0)
                if isinstance(late_returns_payload, Exception):
                    raise late_returns_payload
                return _FakeResponse(json.dumps(late_returns_payload).encode("utf-8"))
            finally:
                late_returns.set()
        return _FakeResponse(json.dumps(fresh).encode("utf-8"))

    payloads = [_entry("primary", _CRED_A), _entry("backup", _CRED_B)]
    first = {}

    def ordinary_request():
        first["result"], _calls = _quota(
            monkeypatch, tmp_path, pool_payloads=payloads,
            responses={"Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE}, opener=opener,
        )

    worker = threading.Thread(target=ordinary_request, name="ordinary-quota-request")
    worker.start()
    assert a_started.wait(5.0), "the credential probe never started"
    worker.join(10.0)
    assert not worker.is_alive()
    assert first["result"]["credentials"][0]["windows"] == [], "the request returned at its deadline"

    refreshed, _refresh_calls = _quota(
        monkeypatch, tmp_path, refresh=True, pool_payloads=payloads,
        responses={"Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE}, opener=opener,
    )
    assert [w["remaining_percent"] for w in refreshed["credentials"][0]["windows"]] == [90.0]

    # Let the superseded probe finish now, strictly after Refresh has answered.
    release.set()
    assert late_returns.wait(5.0), "the superseded probe never returned"
    time.sleep(1.0)  # its publication is the next statement after the response is read

    calls = []
    third, _third_calls = _quota(
        monkeypatch, tmp_path, pool_payloads=payloads,
        responses={"Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE},
        opener=_opener({"Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE}, calls),
    )
    return third, calls


def test_a_superseded_probe_cannot_undo_refreshed_windows(monkeypatch, tmp_path):
    """A stale success finishing after Refresh must not replace the refreshed windows."""
    third, calls = _superseded_probe_scenario(
        monkeypatch, tmp_path,
        late_returns_payload={"usage": {"rolling": {"percent": 60, "status": "ok"}}},
    )

    assert [w["remaining_percent"] for w in third["credentials"][0]["windows"]] == [90.0], \
        "an ordinary poll read the superseded probe instead of the refreshed windows"
    assert [c for c in calls if c["authorization"] != "Bearer " + _AGGREGATE_KEY] == [], \
        "the cache answered: the stale result was not stored and no re-probe was needed"


def test_a_superseded_failure_cannot_blank_refreshed_windows(monkeypatch, tmp_path):
    """A stale failure finishing after Refresh must not cache a failure over the value."""
    third, _calls = _superseded_probe_scenario(
        monkeypatch, tmp_path, late_returns_payload=OSError("probe unavailable"),
    )

    assert [w["remaining_percent"] for w in third["credentials"][0]["windows"]] == [90.0], \
        "a late failure blanked the refreshed credential row"


def test_a_probe_that_finishes_before_refresh_is_superseded_too(monkeypatch, tmp_path):
    """Reverse completion order: the earlier probe stores, Refresh still wins."""
    payloads = [_entry("primary", _CRED_A), _entry("backup", _CRED_B)]
    responses = {
        "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
        "Bearer " + _CRED_A: {"usage": {"rolling": {"percent": 60, "status": "ok"}}},
        "Bearer " + _CRED_B: _CRED_B_RESPONSE,
    }
    first, _first_calls = _quota(
        monkeypatch, tmp_path, pool_payloads=payloads, responses=responses,
    )
    assert [w["remaining_percent"] for w in first["credentials"][0]["windows"]] == [40.0]

    second, _second_calls = _quota(
        monkeypatch, tmp_path, refresh=True, pool_payloads=payloads,
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: {"usage": {"rolling": {"percent": 10, "status": "ok"}}},
            "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        },
    )
    assert [w["remaining_percent"] for w in second["credentials"][0]["windows"]] == [90.0]

    calls = []
    third, _third_calls = _quota(
        monkeypatch, tmp_path, pool_payloads=payloads,
        responses={"Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE},
        opener=_opener({"Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE}, calls),
    )
    assert [w["remaining_percent"] for w in third["credentials"][0]["windows"]] == [90.0]
    assert [c for c in calls if c["authorization"] != "Bearer " + _AGGREGATE_KEY] == []


# --- Pool summary derives from its own rows ----------------------------------


def test_pool_summary_describes_the_rows_it_ships(monkeypatch, tmp_path):
    """queried/plans/best-remaining must not read zero/empty beside populated rows."""
    result, _calls = _quota(
        monkeypatch, tmp_path,
        pool_payloads=[_entry("primary", _CRED_A), _entry("backup", _CRED_B)],
        responses={
            "Bearer " + _AGGREGATE_KEY: _AGGREGATE_RESPONSE,
            "Bearer " + _CRED_A: _CRED_A_RESPONSE,
            "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        },
    )
    pool = result["account_limits"]["pool"]

    assert pool["queried_credentials"] == 2
    assert pool["plans"] == ["primary", "Team"], "plans come from the row results, in row order"
    best = pool["best_remaining_by_window"]
    assert len(best) == 2
    assert sorted(row["remaining_percent"] for row in best) == [60.0, 90.0]
    assert {row["credential_label"] for row in best} == {"primary", "backup"}
    assert pool["next_reset_at"] is not None


def test_pool_summary_stays_historical_without_probes(monkeypatch, tmp_path):
    """A pool whose rows carry no windows keeps the pre-PR summary payload."""
    result, _calls = _quota(
        monkeypatch, tmp_path, provider="zai", key=None,
        pool_payloads=[_entry("primary", _CRED_A), _entry("backup", _CRED_B)],
        responses={},
    )
    pool = result["account_limits"]["pool"]

    assert pool["queried_credentials"] == 0
    assert pool["plans"] == []
    assert pool["best_remaining_by_window"] == []
    assert pool["next_reset_at"] is None
    assert pool["failed_credentials"] == 0


def test_a_credential_pool_change_invalidates_cached_windows(monkeypatch, tmp_path):
    """The credential-pool invalidators must drop the per-credential probe cache.

    The cached rows are derived from the pool that a configuration change just
    replaced; serving the previous pool's windows for the rest of the TTL is a
    stale projection of the added per-credential feature.
    """
    import api.providers as providers

    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
    responses = {
        "Bearer " + _CRED_A: _CRED_A_RESPONSE,
        "Bearer " + _CRED_B: _CRED_B_RESPONSE,
        "Bearer " + "private-credential-c": {"usage": {"weekly": {"percent": 5}}, "plan": "Team"},
    }
    calls = []
    monkeypatch.setattr(
        providers, "_BEARER_QUOTA_OPENER",
        SimpleNamespace(open=_opener(responses, calls)),
    )
    pool = [_entry("primary", _CRED_A), _entry("backup", _CRED_B)]
    monkeypatch.setattr(providers, "_pool_entry_payloads", lambda _provider: list(pool))

    first = providers._local_pool_snapshot("opencode-go")
    assert len(calls) == 2, "both credentials probed once"
    assert [w["remaining_percent"] for w in first.pool["credentials"][1]["windows"]] == [90.0]

    # The pool changes under the same entry id (a replaced credential) and the
    # production invalidators run, as set_provider_key / the credential
    # self-heal path does through the credential-pool invalidation.
    pool[:] = [_entry("primary", _CRED_A), _entry("backup", "private-credential-c")]
    config.invalidate_credential_pool_cache("opencode-go")
    providers.invalidate_account_usage_status_cache("opencode-go")

    second = providers._local_pool_snapshot("opencode-go")
    assert any(c["authorization"] == "Bearer private-credential-c" for c in calls), (
        "the invalidated credential must be re-probed instead of served from the "
        "previous pool's cached windows"
    )
    assert [w["remaining_percent"] for w in second.pool["credentials"][1]["windows"]] == [95.0]
