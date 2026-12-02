"""A NAMED launch profile's ``.env`` values stay out of root's scope however the launcher read the file.

With the server launched under a named profile (``HERMES_HOME`` is that profile's directory) and root active,
``api.profiles.operator_env()`` tells the operator's exports apart from the values the launcher sourced from the
launch home's ``.env``. ctl.sh's ``_load_hermes_dotenv`` records the names of the keys it set from that file in
``HERMES_WEBUI_LAUNCH_DOTENV_KEYS`` (#9253) and WebUI keeps exactly those out; without that record (a shell that
sources the file, ``set -a; . file``, or an older ctl.sh) WebUI matches by value as before. A value from another
profile's ``.env`` must not reach root's ``${VAR}`` binding, the runtime env a root background worker applies, or
root's Agent credential scope, while an operator export does.

Each scenario runs the real launcher and the real startup in a fresh interpreter with an explicit minimal env, a
synthetic home and ``DUMMY_*`` values only (harness of ``tests/test_profile_secret_scope_isolation.py``).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_profile_secret_scope_isolation import (
    AGENT_DIR,
    _write,
    bash_truncates_at_nul,
    needs_agent_scopes,
)

REPO = Path(__file__).resolve().parents[1]
# The PATH the launcher runs with (no Homebrew bash on an Apple silicon Mac: /bin/bash 3.2 there).
LAUNCH_PATH = "/usr/local/bin:/usr/bin:/bin"

CHILD = r'''
import json, os, sys
from pathlib import Path

repo = sys.argv[1]
sys.path.insert(0, repo)
if os.environ.get("HERMES_WEBUI_AGENT_DIR"):
    sys.path.insert(1, os.environ["HERMES_WEBUI_AGENT_DIR"])
os.chdir(repo)

KEYS = ("ALPHA_OWN_KEY", "OPENROUTER_API_KEY", "LITELLM_API_KEY", "ANTHROPIC_API_KEY", "OPERATOR_ONLY_TOKEN")
OWNERS = {"DUMMY_KEY_PROFILE_A": "alpha", "DUMMY_KEY\tPROFILE_A": "alpha-decoded",
          "DUMMY_KEY\\tPROFILE_A": "alpha-literal", "DUMMY_OPERATOR_OVERRIDE": "operator-override"}


def owners(mapping):
    return {k: OWNERS.get(str(mapping[k]), "other") for k in KEYS if mapping.get(k) is not None}


obs = {}
try:
    import api.config  # noqa: F401  (real startup: init_profile_state)
    import cron.scheduler as CS
    from agent.secret_scope import current_secret_scope
    from api import profiles as P
    from tui_gateway import launch_profile_policy as LPP

    if not hasattr(CS, "_install_fire_secret_scope"):
        print("RESULT " + json.dumps({"skip": "Agent cron fire scope not available"}), flush=True)
        os._exit(0)
    root = P._DEFAULT_HERMES_HOME
    obs["active_root"] = P._is_root_profile_home(P.get_process_profile_home())
    obs["launch_home"] = Path(P._INITIAL_HERMES_HOME).name
    obs["live"] = owners(os.environ)
    obs["operator_env"] = owners(P.operator_env())
    obs["binding"] = owners(P.profile_env_binding(root))
    raw = {k: "${%s}" % k for k in KEYS}
    expanded = P.expand_profile_config(root, raw)
    obs["root_config"] = owners({k: v for k, v in expanded.items() if "${" not in str(v)})  # unresolved: absent
    runtime = P.get_profile_runtime_env(root)  # root config.yaml maps each key into a terminal setting
    obs["worker_runtime_env"] = sorted(OWNERS.get(v, "other") for k, v in runtime.items() if k.startswith("TERMINAL_"))
    obs["launch_scope"] = owners(LPP.launch_secret_scope(root))
    with P.cron_profile_context_for_home(root):
        tokens = CS._install_fire_secret_scope()
    try:
        obs["fire_scope"] = owners(current_secret_scope() or {})
    finally:
        CS._reset_fire_secret_scope(tokens)
    # alpha's .env loses those keys after startup (a Settings edit): the exported values are still alpha's.
    env_file = Path(P._INITIAL_HERMES_HOME) / ".env"
    kept = [line for line in env_file.read_text(encoding="utf-8").splitlines()
            if line.split("=", 1)[0] not in ("OPENROUTER_API_KEY", "LITELLM_API_KEY", "ANTHROPIC_API_KEY")]
    env_file.write_text("".join(line + "\n" for line in kept), encoding="utf-8")
    obs["binding_after_edit"] = owners(P.profile_env_binding(root))
except Exception as exc:  # surfaced by the parent assertion
    import traceback
    obs["error"] = repr(exc) + traceback.format_exc()[-1200:]
print("RESULT " + json.dumps(obs, sort_keys=True), flush=True)
os._exit(0)
'''

# alpha's .env. OPERATOR_ONLY_TOKEN is re-exported by the operator with a different value after the file is sourced.
ALPHA_ENV = (
    "ALPHA_OWN_KEY=DUMMY_KEY_PROFILE_A\n"
    'OPENROUTER_API_KEY="DUMMY_KEY_PROFILE_A" # provider key\n'
    'LITELLM_API_KEY="DUMMY_KEY\\tPROFILE_A"\n'
    'ANTHROPIC_API_KEY="DUMMY_KEY\\tPROFILE_A" # provider key\n'
    'OPERATOR_ONLY_TOKEN="DUMMY_KEY_PROFILE_A" # shared token\n'
)
ROOT_CONFIG = (
    "model:\n  default: dummy-model\n"
    "terminal:\n"
    "  docker_image: ${OPENROUTER_API_KEY}\n"
    "  modal_image: ${LITELLM_API_KEY}\n"
    "  singularity_image: ${ANTHROPIC_API_KEY}\n"
    "  docker_env: ${ALPHA_OWN_KEY}\n"
    "  cwd: ${OPERATOR_ONLY_TOKEN}\n"
)
# What each launcher exports for alpha's .env (checked against the child's live env).
EXPECTED_LIVE = {
    "ctl_sh": {"ALPHA_OWN_KEY": "alpha", "OPENROUTER_API_KEY": "alpha", "LITELLM_API_KEY": "alpha-decoded",
               "ANTHROPIC_API_KEY": "alpha-decoded", "OPERATOR_ONLY_TOKEN": "operator-override"},
    "shell_sourced": {"ALPHA_OWN_KEY": "alpha", "OPENROUTER_API_KEY": "alpha", "LITELLM_API_KEY": "alpha-literal",
                      "ANTHROPIC_API_KEY": "alpha-literal", "OPERATOR_ONLY_TOKEN": "operator-override"},
}


def _launcher_script(launcher: str, exports: str = "OPERATOR_ONLY_TOKEN=DUMMY_OPERATOR_OVERRIDE", *,
                     marker: bool = True) -> str:
    """Sources the launch home's .env (``$1``) as *launcher* does, with *exports* the operator's.

    ``ctl_sh`` is the real ctl.sh: the operator exported *exports* before running it, and its ``_load_hermes_dotenv``
    loads ``$HERMES_HOME/.env`` (keeping those exports) and records the keys it set; ``marker=False`` drops that
    record, as an older ctl.sh launches. ``shell_sourced`` sources the file (``set -a; . file``) and the operator
    re-exports *exports* after it, with no record."""
    operator = "".join(f"export {item}\n" for item in exports.split())
    if launcher == "ctl_sh":
        source = (operator + f'. "{REPO / "ctl.sh"}" "" >/dev/null\n_load_hermes_dotenv\n'
                  + ("" if marker else "unset HERMES_WEBUI_LAUNCH_DOTENV_KEYS\n"))
    else:
        source = 'set -a; . "$1"; set +a\n' + operator
    return source + 'shift\nexec "$@"\n'


def _run_named_launch_root_active(tmp_path, launcher, child=CHILD, *, alpha_env: str | bytes = ALPHA_ENV, active="root",
                                  others=None, launch="alpha", root_env="ROOT_OWN_KEY=DUMMY_ROOT_KEY\n", exports=None,
                                  locale=None, marker=True):
    """Server launched under *launch* (``alpha`` by default, or ``root``) by *launcher*, which sources that home's
    ``.env`` first; *active* is the saved active profile (root by default); *others* maps further profile names to
    their ``.env`` (text, or bytes written as they are); *exports* are the operator's (``_launcher_script``);
    *locale* replaces ``LANG=C.UTF-8``; ``marker=False``: ctl.sh's record of the keys it set is dropped."""
    run = tmp_path / "run"
    root = run / "home" / ".hermes"
    for d in (root, run / "tmp", run / "state"):
        d.mkdir(parents=True, exist_ok=True)
    _write(root / "config.yaml", ROOT_CONFIG)
    _write(root / ".env", root_env)
    if active != "root":
        _write(root / "active_profile", active + "\n")
    for name, text in {"alpha": alpha_env, **(others or {})}.items():
        home = root / "profiles" / name
        for sub in ("memories", "sessions", "skills", "logs", "cron", "workspace"):
            (home / sub).mkdir(parents=True, exist_ok=True)
        _write(home / "config.yaml", "model:\n  default: dummy-model\n")
        if isinstance(text, bytes):
            (home / ".env").write_bytes(text)
        else:
            _write(home / ".env", text)
    # root_unexported: ctl.sh's default launch, HERMES_HOME unset (ctl.sh falls back to ~/.hermes, unexported).
    launch_home = root if launch in ("root", "root_unexported") else root / "profiles" / launch
    script = run / "launch.sh"
    _write(script, _launcher_script(launcher, marker=marker) if exports is None
           else _launcher_script(launcher, exports, marker=marker))
    env = {
        "PATH": LAUNCH_PATH,
        "HOME": str(run / "home"),
        "TMPDIR": str(run / "tmp"),
        **(locale or {"LANG": "C.UTF-8"}),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HERMES_DISABLE_LAZY_INSTALLS": "1",
        "HERMES_WEBUI_STATE_DIR": str(run / "state"),
        "HERMES_HOME": str(launch_home),
        # Any HTTP client the child might construct goes to a closed local port.
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
    }
    if launch == "root_unexported":
        del env["HERMES_HOME"]
    if AGENT_DIR is not None:
        env["HERMES_WEBUI_AGENT_DIR"] = str(AGENT_DIR)
    cp = subprocess.run(
        ["bash", str(script), str(launch_home / ".env"), sys.executable, "-c", child, str(REPO)],
        env=env, cwd=str(REPO), capture_output=True, text=True, timeout=180,
    )
    lines = [line for line in cp.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, f"child produced no result (rc={cp.returncode}): {cp.stderr[-1500:]}"
    obs = json.loads(lines[-1][len("RESULT "):])
    if "skip" in obs:
        pytest.skip(obs["skip"])
    assert "error" not in obs, obs["error"]
    return obs


@needs_agent_scopes
@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None, reason="needs bash and awk")
@pytest.mark.parametrize(("launcher", "marker"), [("ctl_sh", True), ("ctl_sh", False), ("shell_sourced", False)],
                         ids=["ctl_sh", "ctl_sh_without_record", "shell_sourced"])
def test_root_scope_takes_no_value_the_launcher_sourced_from_the_named_launch_profile_env(tmp_path, launcher, marker):
    obs = _run_named_launch_root_active(tmp_path, launcher, marker=marker)
    assert obs["active_root"] is True, "precondition: root is active"
    assert obs["launch_home"] == "alpha", "precondition: launched under alpha"
    assert obs["live"] == EXPECTED_LIVE[launcher], "precondition: the launcher exported alpha's .env values"
    operator_only = {"OPERATOR_ONLY_TOKEN": "operator-override"}
    assert obs["operator_env"] == operator_only, "a value from alpha's .env reaches operator_env()"
    assert obs["binding"] == operator_only, "a value from alpha's .env reaches root's ${VAR} binding"
    assert obs["root_config"] == operator_only, "a value from alpha's .env resolves in root's config"
    assert obs["worker_runtime_env"] == ["operator-override"], \
        "a value from alpha's .env reaches the runtime env a root background worker applies"
    assert obs["launch_scope"] == operator_only, "a value from alpha's .env reaches root's Agent credential scope"
    assert obs["fire_scope"] == operator_only, "a value from alpha's .env reaches root's cron fire scope"
    assert obs["binding_after_edit"] == operator_only, \
        "a value the launcher sourced from alpha's .env reaches root's ${VAR} binding once the file no longer has it"



# Startup records the Agent's reading of the launch home's .env, even when the Agent builds no launch env from it.
PRIME_CHILD = r"""
import json, os, sys
from pathlib import Path

repo = sys.argv[1]
sys.path.insert(0, repo)
if os.environ.get("HERMES_WEBUI_AGENT_DIR"):
    sys.path.insert(1, os.environ["HERMES_WEBUI_AGENT_DIR"])
os.chdir(repo)
sys.modules["tui_gateway"] = None  # an Agent without the launch-profile policy: startup builds no launch env
obs = {}
try:
    import api.config  # noqa: F401  (real startup: init_profile_state)
    from api import profiles as P

    env_file = Path(P._INITIAL_HERMES_HOME) / ".env"
    env_file.write_text("ALPHA_OWN_KEY=DUMMY_KEY_PROFILE_A\n", encoding="utf-8")  # alpha's .env edited after startup
    obs["alpha_values"] = sorted(k for k, v in P.operator_env().items() if "PROFILE_A" in v)
except Exception as exc:  # surfaced by the parent assertion
    import traceback
    obs["error"] = repr(exc) + traceback.format_exc()[-1200:]
print("RESULT " + json.dumps(obs, sort_keys=True), flush=True)
os._exit(0)
"""


@needs_agent_scopes
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_startup_records_the_agent_reading_before_a_later_edit_of_the_launch_profile_env(tmp_path):
    obs = _run_named_launch_root_active(tmp_path, "shell_sourced", PRIME_CHILD)
    assert obs["alpha_values"] == [], "a value the shell sourced from alpha's .env reaches operator_env()"


def _record_launch_home(monkeypatch, profiles, home):
    """The launch-home state ``api.profiles`` records at import, as if it started with ``HERMES_HOME`` = *home*
    from a launcher that left no record of the keys it set (by-value provenance)."""
    env_file = home / ".env"
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(home))
    monkeypatch.setattr(profiles, "_LAUNCHER_DOTENV_KEYS", None)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME_DOTENV", profiles._read_dotenv_values(env_file))
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME_LAUNCHER_DOTENV", profiles._launcher_dotenv_values(env_file))
    monkeypatch.setattr(profiles, "_NAMED_LAUNCH_HOME_AGENT_READINGS", {})


def test_a_fallback_reading_is_not_reused_once_the_agent_reader_is_available(monkeypatch, tmp_path):
    from api import profiles

    alpha = tmp_path / "profiles" / "alpha"
    _write(alpha / ".env", 'ANTHROPIC_API_KEY="DUMMY_KEY\\tPROFILE_A" # provider key\n')
    shell_export = "DUMMY_KEY\\tPROFILE_A"  # what `set -a; . file` exports: the escape stays literal
    _record_launch_home(monkeypatch, profiles, alpha)
    # Called before the Agent is importable: WebUI's fallback reader.
    monkeypatch.setattr(profiles, "_agent_env_file_reader", lambda: profiles._read_dotenv_values)
    assert not profiles._matches_launch_home_env("ANTHROPIC_API_KEY", shell_export), "precondition: WebUI's reading"
    # The Agent's reader is available afterwards (stand-in with the Agent's reading of that line).
    monkeypatch.setattr(profiles, "_agent_env_file_reader", lambda: lambda path: {"ANTHROPIC_API_KEY": shell_export})
    assert profiles._matches_launch_home_env("ANTHROPIC_API_KEY", shell_export), "the fallback reading was reused"


# ctl.sh sources these shapes of alpha's .env differently from Python's text handling, and differently per locale
# (an invalid UTF-8 byte defeats bash's regexes in a UTF-8 locale) and per bash (a NUL); whatever it exported is
# alpha's, and its record of the keys it set keeps each out of root's scope without any reading of the file.
PARITY_CHILD = r"""
import json, os, sys

repo = sys.argv[1]
sys.path.insert(0, repo)
if os.environ.get("HERMES_WEBUI_AGENT_DIR"):
    sys.path.insert(1, os.environ["HERMES_WEBUI_AGENT_DIR"])
os.chdir(repo)
obs = {}
try:
    import api.config  # noqa: F401  (real startup: init_profile_state)
    from api import profiles as P

    def alpha_keys(mapping):
        return sorted(k for k, v in mapping.items() if "PROFILE_A" in str(v))

    obs["active_root"] = P._is_root_profile_home(P.get_process_profile_home())
    obs["live"] = alpha_keys(os.environ)
    marker = getattr(P, "_LAUNCHER_DOTENV_KEYS", None)  # None: no record (or a WebUI without the record)
    obs["marker"] = None if marker is None else sorted(marker)
    obs["operator_env"] = alpha_keys(P.operator_env())
    obs["binding"] = alpha_keys(P.profile_env_binding(P._DEFAULT_HERMES_HOME))
except Exception as exc:  # surfaced by the parent assertion
    import traceback
    obs["error"] = repr(exc) + traceback.format_exc()[-1200:]
print("RESULT " + json.dumps(obs, sort_keys=True), flush=True)
os._exit(0)
"""
# The value before the NUL holds alpha's marker, so the export is alpha's whether bash drops the NUL (4 and later) or
# ends the line there (3.2). A no-break space is a blank to macOS's bash, not to glibc's; U+3000 is one to both.
PARITY_ALPHA_ENVS = {
    "byte_not_utf8_elsewhere": b'# DUMMY profile file \xff\nOPENROUTER_API_KEY="DUMMY_KEY\\tPROFILE_A"\n',
    "lone_cr": b"OPENROUTER_API_KEY=DUMMY_KEY_PROFILE_A\rDUMMY_TRAILER=x\n",
    "nul": b"OPENROUTER_API_KEY=DUMMY_KEY_PROFILE_A\x00_TAIL\n",
    "nbsp_after_quoted": 'OPENROUTER_API_KEY="DUMMY_KEY\\tPROFILE_A"\u00a0# provider key\n'.encode(),
    "ideographic_space_before_comment": 'OPENROUTER_API_KEY=DUMMY_KEY_PROFILE_A\u3000# provider key\n'.encode(),
    "em_space_inside_key": 'OPENROUTER\u2003_API_KEY="DUMMY_KEY\\tPROFILE_A"\n'.encode(),
    # The invalid-UTF-8 classes found at the release gate: a UTF-8 locale exports the quoted text literally, glues
    # `export` to the key, or (a dangling lead byte) reads the value on; the C locale decodes each as usual.
    "quoted_invalid_byte": b'OPENROUTER_API_KEY="DUMMY_KEY_PROFILE_A\xff"\n',
    "quoted_escape_latin1_comment": b'OPENROUTER_API_KEY="DUMMY_KEY_PROFILE_A\\n" # caf\xe9 note\n',
    "export_prefix_invalid_byte": b"export OPENROUTER_API_KEY=DUMMY_KEY_PROFILE_A\xff\n",
    "dangling_lead_byte": b"OPENROUTER_API_KEY=DUMMY_KEY_PROFILE_A\xe9\nDUMMY_NEXT=x\n",
    "export_tab": b"export\tOPENROUTER_API_KEY=DUMMY_KEY_PROFILE_A\n",
}
LOCALES = {"C": {"LC_ALL": "C"}, "C.UTF-8": {"LC_ALL": "C.UTF-8"}}


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None, reason="needs bash and awk")
@pytest.mark.parametrize("locale", sorted(LOCALES))
@pytest.mark.parametrize("case", sorted(PARITY_ALPHA_ENVS))
def test_root_scope_takes_no_value_ctl_sh_sourced_from_these_launch_profile_env_shapes(tmp_path, case, locale):
    obs = _run_named_launch_root_active(tmp_path, "ctl_sh", PARITY_CHILD, alpha_env=PARITY_ALPHA_ENVS[case],
                                        locale=LOCALES[locale])
    assert obs["active_root"] is True, "precondition: root is active"
    # In the C locale U+2003 is no blank, so that key is no identifier and ctl.sh exports nothing from the line.
    assert obs["live"] or (case, locale) == ("em_space_inside_key", "C"), "precondition: ctl.sh exported alpha's value"
    assert obs["operator_env"] == [], "a value ctl.sh sourced from alpha's .env reaches operator_env()"
    assert obs["binding"] == [], "a value ctl.sh sourced from alpha's .env reaches root's ${VAR} binding"
    assert set(obs["live"]) <= set(obs["marker"]), "ctl.sh's record misses a key it set from alpha's .env"


# Gateway URL/key provenance (#8432) reads the launch home's .env the same ways.
GATEWAY_ALPHA_ENV = (
    'HERMES_WEBUI_GATEWAY_BASE_URL="http://alpha-gw.invalid/a\\tb" # gateway url\n'
    'API_SERVER_KEY="DUMMY_KEY_PROFILE_A" # gateway key\n'
)
GATEWAY_CHILD = r"""
import json, os, sys

repo = sys.argv[1]
sys.path.insert(0, repo)
if os.environ.get("HERMES_WEBUI_AGENT_DIR"):
    sys.path.insert(1, os.environ["HERMES_WEBUI_AGENT_DIR"])
os.chdir(repo)
NAMES = ("HERMES_WEBUI_GATEWAY_BASE_URL", "API_SERVER_KEY", "HERMES_WEBUI_GATEWAY_API_KEY")
OWNERS = {"http://alpha-gw.invalid/a\tb": "alpha-decoded", "http://alpha-gw.invalid/a\\tb": "alpha-literal",
          "DUMMY_KEY_PROFILE_A": "alpha", "DUMMY_KEY_PROFILE_B": "beta", "DUMMY_KEY_PROFILE_C": "gamma",
          "http://operator-gw.invalid/o": "operator-url", "DUMMY_OPERATOR_OVERRIDE": "operator",
          "http://root-gw.invalid/r": "root-url", "DUMMY_KEY_ROOT": "root"}
obs = {}
try:
    import api.config  # noqa: F401  (real startup: init_profile_state)
    from api import gateway_chat as G
    from api import profiles as P

    home = P.get_process_profile_home()
    obs["process_profile"] = "root" if P._is_root_profile_home(home) else home.name
    obs["live"] = sorted(OWNERS.get(os.environ[k], "other") for k in NAMES if k in os.environ)
    obs["profile_sourced"] = {k: G._env_value_is_profile_sourced(P, k, os.environ[k]) for k in NAMES if k in os.environ}
    gamma = P.get_hermes_home_for_profile("gamma")
    obs["url_may_belong_to_a_profile"] = G._shared_url_may_belong_to_process_profile(gamma)
    obs["gamma_endpoint"] = [OWNERS.get(v, "other") for v in G._gateway_endpoint_for_profile("gamma")]
except Exception as exc:  # surfaced by the parent assertion
    import traceback
    obs["error"] = repr(exc) + traceback.format_exc()[-1200:]
print("RESULT " + json.dumps(obs, sort_keys=True), flush=True)
os._exit(0)
"""


@needs_agent_scopes
@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None, reason="needs bash and awk")
@pytest.mark.parametrize("active", ["root", "beta"])
@pytest.mark.parametrize("launcher", sorted(EXPECTED_LIVE))
def test_gateway_values_the_launcher_sourced_from_the_named_launch_profile_env_are_profile_sourced(
        tmp_path, launcher, active):
    others = {"beta": "BETA_OWN_KEY=DUMMY_KEY_PROFILE_B\n",
              "gamma": "HERMES_WEBUI_GATEWAY_API_KEY=DUMMY_KEY_PROFILE_C\n"}
    obs = _run_named_launch_root_active(tmp_path, launcher, GATEWAY_CHILD, alpha_env=GATEWAY_ALPHA_ENV,
                                        active=active, others=others)
    url_owner = "alpha-decoded" if launcher == "ctl_sh" else "alpha-literal"
    assert obs["process_profile"] == active, "precondition: the saved active profile is the process profile"
    assert obs["live"] == sorted(["alpha", url_owner]), "precondition: the launcher exported alpha's gateway values"
    assert obs["profile_sourced"] == {"HERMES_WEBUI_GATEWAY_BASE_URL": True, "API_SERVER_KEY": True}, \
        "a gateway value from alpha's .env is treated as operator configuration"
    if active != "root":
        # A key-only profile does not pair its own key with a URL that may be alpha's own Gateway (#8432).
        assert obs["url_may_belong_to_a_profile"] is True
        assert obs["gamma_endpoint"] == [url_owner, "alpha"], "gamma's key is sent to alpha's gateway URL"


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None, reason="needs bash and awk")
@pytest.mark.parametrize("active", ["root", "beta"])
@pytest.mark.parametrize("launcher", sorted(EXPECTED_LIVE))
def test_gateway_values_the_operator_exported_over_the_named_launch_profile_env_are_not_profile_sourced(
        tmp_path, launcher, active):
    """alpha's .env sets a Gateway URL and key; the operator exports its own after the launcher sourced that file.
    Neither export is alpha's value, so both stay operator configuration (#8432)."""
    others = {"beta": "BETA_OWN_KEY=DUMMY_KEY_PROFILE_B\n",
              "gamma": "HERMES_WEBUI_GATEWAY_API_KEY=DUMMY_KEY_PROFILE_C\n"}
    exports = "HERMES_WEBUI_GATEWAY_BASE_URL=http://operator-gw.invalid/o API_SERVER_KEY=DUMMY_OPERATOR_OVERRIDE"
    obs = _run_named_launch_root_active(tmp_path, launcher, GATEWAY_CHILD, alpha_env=GATEWAY_ALPHA_ENV,
                                        active=active, others=others, exports=exports)
    assert obs["process_profile"] == active, "precondition: the saved active profile is the process profile"
    assert obs["live"] == ["operator", "operator-url"], "precondition: the operator's exports replaced alpha's"
    assert obs["profile_sourced"] == {"HERMES_WEBUI_GATEWAY_BASE_URL": False, "API_SERVER_KEY": False}, \
        "an operator export is treated as a value from alpha's .env"
    if active != "root":
        assert obs["url_may_belong_to_a_profile"] is False, "the operator's Gateway URL is taken for a profile's"
        assert obs["gamma_endpoint"] == ["operator-url", "gamma"]


# Launched under root: the Gateway values ctl.sh sourced from root's .env are the shared settings.
GATEWAY_ROOT_ENV = "HERMES_WEBUI_GATEWAY_BASE_URL=http://root-gw.invalid/r\nAPI_SERVER_KEY=DUMMY_KEY_ROOT\n"


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None, reason="needs bash and awk")
@pytest.mark.parametrize("launch", ["root", "root_unexported"])
@pytest.mark.parametrize("active", ["root", "beta"])
def test_gateway_values_ctl_sh_sourced_from_the_root_env_stay_shared(tmp_path, active, launch):
    """A key-only profile keeps root's shared URL with its own key; under a named active profile root's values are
    not profile-sourced, while that profile's own Gateway key (mirrored from its .env) is (#8432). With HERMES_HOME
    left unexported (``./ctl.sh start``'s default) ctl.sh's record names root's keys, and WebUI, which then sees no
    launch home, must not take them for a named profile's (#9253)."""
    others = {"beta": "HERMES_WEBUI_GATEWAY_API_KEY=DUMMY_KEY_PROFILE_B\n",
              "gamma": "HERMES_WEBUI_GATEWAY_API_KEY=DUMMY_KEY_PROFILE_C\n"}
    obs = _run_named_launch_root_active(tmp_path, "ctl_sh", GATEWAY_CHILD, alpha_env="ALPHA_OWN_KEY=DUMMY_KEY_PROFILE_A\n",
                                        active=active, others=others, launch=launch, root_env=GATEWAY_ROOT_ENV)
    assert obs["process_profile"] == active, "precondition: the saved active profile is the process profile"
    assert obs["url_may_belong_to_a_profile"] is False, "root's shared Gateway URL is taken for a profile's"
    assert obs["gamma_endpoint"] == ["root-url", "gamma"]
    if active != "root":
        assert obs["live"] == ["beta", "root", "root-url"], "precondition: ctl.sh exported root's values"
        assert obs["profile_sourced"] == {"HERMES_WEBUI_GATEWAY_BASE_URL": False, "API_SERVER_KEY": False,
                                          "HERMES_WEBUI_GATEWAY_API_KEY": True}


def test_the_profile_sourced_check_ignores_an_empty_value_and_fails_closed(monkeypatch, tmp_path):
    from api import gateway_chat, profiles

    alpha = tmp_path / "profiles" / "alpha"
    _write(alpha / ".env", "API_SERVER_KEY=DUMMY_KEY_PROFILE_A\n")
    _record_launch_home(monkeypatch, profiles, alpha)
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())
    assert gateway_chat._env_value_is_profile_sourced(profiles, "API_SERVER_KEY", "DUMMY_KEY_PROFILE_A") is True
    assert gateway_chat._env_value_is_profile_sourced(profiles, "API_SERVER_KEY", "") is False, \
        "an empty value configures nothing"

    def unavailable(*_args, **_kwargs):
        raise OSError("DUMMY: profile home unavailable")

    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", unavailable)
    assert gateway_chat._env_value_is_profile_sourced(profiles, "API_SERVER_KEY", "DUMMY_KEY_PROFILE_A") is True, \
        "an undeterminable launch home is not failed closed"


# Launched under root with a saved active named profile, the Agent's launch env re-reads the keys the launcher
# sourced from root's .env each time it is built (tests/test_profile_secret_scope_isolation.py); stand-in launch
# policy, WebUI's own .env reader.
LAUNCH_ENV_ORDER_CHILD = r"""
import json, os, sys, types
from pathlib import Path

repo = sys.argv[1]
sys.path.insert(0, repo)
os.chdir(repo)
pkg = types.ModuleType("tui_gateway")
pkg.__path__ = []
policy = types.ModuleType("tui_gateway.launch_profile_policy")
policy._launch_env = lambda: {}
pkg.launch_profile_policy = policy
sys.modules.update({"tui_gateway": pkg, "tui_gateway.launch_profile_policy": policy, "agent.secret_scope": None})
from api import profiles as P

alpha = Path(P._DEFAULT_HERMES_HOME) / "profiles" / "alpha"
P.get_process_profile_home = lambda: alpha
P._install_operator_env_as_agent_launch_env()
print("RESULT " + json.dumps(list(policy._launch_env())), flush=True)
"""


def test_the_launch_env_lists_its_keys_in_the_same_order_in_every_process(tmp_path):
    home = tmp_path / "home"
    plain = [f"DUMMY_ROOT_KEY_{i:02d}" for i in range(12)]
    escaped = [f"DUMMY_ROOT_ESC_{i:02d}" for i in range(6)]
    _write(home / ".hermes" / ".env", "".join(f"{k}=DUMMY_VALUE_{k}\n" for k in plain)
           + "".join(f'{k}="DUMMY\\tVALUE_{k}"\n' for k in escaped))
    launched = {**{k: f"DUMMY_VALUE_{k}" for k in plain}, **{k: f"DUMMY\tVALUE_{k}" for k in escaped}}  # ctl.sh's
    orders = []
    for seed in ("1", "2", "3", "4"):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(tmp_path), "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": seed, **launched}
        cp = subprocess.run([sys.executable, "-c", LAUNCH_ENV_ORDER_CHILD, str(REPO)], env=env, cwd=str(REPO),
                            capture_output=True, text=True, timeout=120)
        lines = [line for line in cp.stdout.splitlines() if line.startswith("RESULT ")]
        assert lines, f"child produced no result (rc={cp.returncode}): {cp.stderr[-1500:]}"
        orders.append([k for k in json.loads(lines[-1][len("RESULT "):]) if k.startswith("DUMMY_ROOT_")])
    assert orders[0] == plain + escaped, "the re-read keys are not in launch-env order"
    assert all(order == orders[0] for order in orders), "the launch env's key order depends on the process"


# Root as the process profile: a key only the launcher's reading of root's .env holds (ctl.sh drops a NUL in
# the key's name; the Agent's reading keeps it) is not in root's own scope, so the launch env must keep it.
ROOT_SCOPE_CHILD = r'''
import json, os, sys, threading
sys.path[:0] = [sys.argv[1], os.environ['HERMES_WEBUI_AGENT_DIR']]
import api.config
import cron.scheduler as CS
from api import profiles as P
from agent.secret_scope import current_secret_scope, get_secret
from tui_gateway import launch_profile_policy as LPP
key = 'OPENROUTER_API_KEY'
root = P._DEFAULT_HERMES_HOME
obs = {'root_active': P._is_root_profile_home(P.get_process_profile_home()),
       'live': os.environ.get(key), 'launch_scope': LPP.launch_secret_scope(root).get(key)}
with P.cron_profile_context_for_home(root):
    tokens = CS._install_fire_secret_scope()
try:
    obs['cron_scope'] = (current_secret_scope() or {}).get(key)
    obs['cron_get_secret'] = get_secret(key)
finally:
    CS._reset_fire_secret_scope(tokens)
entered, release, done = threading.Event(), threading.Event(), threading.Event()
def worker():
    try:
        with P.profile_env_for_background_worker('alpha', 'root scope test', scope_skill_modules=False):
            entered.set()
            release.wait(30)
    finally:
        entered.set()
        done.set()
threading.Thread(target=worker, daemon=True).start()
assert entered.wait(30)
try:
    obs['worker_live'] = os.environ.get(key)
    with P.cron_profile_context_for_home(root):
        tokens = CS._install_fire_secret_scope()
    try:
        obs['cron_during_worker'] = get_secret(key)
    finally:
        CS._reset_fire_secret_scope(tokens)
finally:
    release.set()
    assert done.wait(30)
print('RESULT ' + json.dumps(obs), flush=True)
os._exit(0)
'''

@needs_agent_scopes
@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None, reason="needs bash and awk")
@pytest.mark.parametrize('line', [
    'OPENROU\0TER_API_KEY=DUMMY_ROOT_KEY\n',
    '\0OPENROUTER_API_KEY=DUMMY_ROOT_KEY\n',
], ids=['nul_inside_key', 'nul_before_key'])
def test_root_retains_the_provider_key_the_real_launcher_exported(tmp_path, line):
    obs = _run_named_launch_root_active(tmp_path, 'ctl_sh', ROOT_SCOPE_CHILD, launch='root', root_env=line, exports='',
                                       alpha_env='OPENROUTER_API_KEY=DUMMY_KEY_PROFILE_A\n')
    assert obs['root_active'] is True
    if bash_truncates_at_nul(LAUNCH_PATH):  # bash 3.2 ends the line at the NUL: the launcher exported no such key
        assert obs['live'] is None, obs
        assert obs['worker_live'] == 'DUMMY_KEY_PROFILE_A', obs
        for field in ('launch_scope', 'cron_scope', 'cron_get_secret'):
            assert obs[field] is None, (field, obs)
        return
    assert obs['live'] == 'DUMMY_ROOT_KEY'
    assert obs['worker_live'] == 'DUMMY_KEY_PROFILE_A', obs
    assert obs['cron_during_worker'] == 'DUMMY_ROOT_KEY', obs
    assert obs['launch_scope'] == 'DUMMY_ROOT_KEY', obs
    assert obs['cron_scope'] == 'DUMMY_ROOT_KEY', obs
    assert obs['cron_get_secret'] == 'DUMMY_ROOT_KEY', obs


# An operator export ctl.sh preserved stays the operator's, whatever the launch home's .env says for that key and
# however bash read the line (#9253): ctl.sh restores it after loading the file and leaves it out of its record.
OPERATOR_SCOPE_CHILD = r"""
import json, os, sys
sys.path.insert(0,sys.argv[1])
if os.environ.get('HERMES_WEBUI_AGENT_DIR'):sys.path.insert(1,os.environ['HERMES_WEBUI_AGENT_DIR'])
import api.config
from api import profiles as P
key='OPENROUTER_API_KEY'
root=P._DEFAULT_HERMES_HOME
obs={'live':os.environ.get(key),'operator_env':P.operator_env().get(key),
     'root_binding':P.profile_env_binding(root).get(key),
     'root_config':P.load_profile_config(root)['terminal']['docker_image'],
     'marker':None if getattr(P,'_LAUNCHER_DOTENV_KEYS',None) is None else sorted(P._LAUNCHER_DOTENV_KEYS)}
if os.environ.get('HERMES_WEBUI_AGENT_DIR'):
 from tui_gateway import launch_profile_policy as L
 obs['root_agent_scope']=L.launch_secret_scope(root).get(key)
print('RESULT '+json.dumps(obs),flush=True)
os._exit(0)
"""
OPERATOR = 'DUMMY_OPERATOR_OVERRIDE'
# The release-gate reproduction: a quoted value ending in a \n escape, one Latin-1 byte in its comment. In a UTF-8
# locale bash's regex can't match the byte, so ctl.sh exports the quoted text literally; in the C locale it decodes
# it to exactly the operator's value. Either way the operator's export is the one ctl.sh restored.
RM_GATE_LINE = b'OPENROUTER_API_KEY="DUMMY_OPERATOR_OVERRIDE\\n" # caf\xe9 note\n'
OPERATOR_EXPORT_LINES = {
    'rm_gate_quoted_escape_latin1_comment': RM_GATE_LINE,
    'nbsp_before_comment': b'OPENROUTER_API_KEY=DUMMY_OPERATOR_OVERRIDE\xc2\xa0# provider comment\n',
    'nbsp_inside_key': b'OPENROU\xc2\xa0TER_API_KEY=DUMMY_OPERATOR_OVERRIDE\n',
    'ideographic_space_before_comment': 'OPENROUTER_API_KEY=DUMMY_OPERATOR_OVERRIDE\u3000# provider comment\n'.encode(),
    'unclosed_quote': b'OPENROUTER_API_KEY="DUMMY_OPERATOR_OVERRIDE\n',
}
# An operator export equal to the file's value is left out by value (fail closed), as on master; ctl.sh's record
# only adds to by-value provenance, so it doesn't change that.
SAME_VALUE_LINE = b'OPENROUTER_API_KEY=DUMMY_OPERATOR_OVERRIDE\n'


def _assert_operator_value_kept(obs):
    assert obs['live'] == OPERATOR, "precondition: ctl.sh kept the operator's export"
    for field in ('operator_env', 'root_binding', 'root_config'):
        assert obs[field] == OPERATOR, (field, obs)
    if 'root_agent_scope' in obs:
        assert obs['root_agent_scope'] == OPERATOR, obs


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None, reason="needs bash and awk")
@pytest.mark.parametrize('locale', sorted(LOCALES))
@pytest.mark.parametrize('case', list(OPERATOR_EXPORT_LINES))
def test_an_operator_export_ctl_sh_preserved_stays_the_operators(tmp_path, case, locale):
    obs = _run_named_launch_root_active(tmp_path, 'ctl_sh', OPERATOR_SCOPE_CHILD, locale=LOCALES[locale],
                                        alpha_env=b'# DUMMY non-UTF8 comment \xff\n' + OPERATOR_EXPORT_LINES[case],
                                        exports=f'OPENROUTER_API_KEY={OPERATOR}')
    _assert_operator_value_kept(obs)
    assert 'OPENROUTER_API_KEY' not in obs['marker'], "ctl.sh recorded the operator's export as the file's"


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None, reason="needs bash and awk")
@pytest.mark.parametrize('marker', [True, False], ids=['ctl_sh_record', 'no_record'])
@pytest.mark.parametrize('locale', sorted(LOCALES))
def test_rm_gate_operator_credential_is_kept_with_and_without_ctl_sh_record(tmp_path, locale, marker):
    """Regression (#9253 release gate): alpha's .env holds exactly ``RM_GATE_LINE`` and the operator exported the
    valid ``OPENROUTER_API_KEY``; the real ctl.sh loads alpha's .env. The operator's value stays in operator_env(),
    root's ${VAR} binding and config, and root's Agent scope, with ctl.sh's record and (an older ctl.sh) without."""
    obs = _run_named_launch_root_active(tmp_path, 'ctl_sh', OPERATOR_SCOPE_CHILD, alpha_env=RM_GATE_LINE,
                                        exports=f'OPENROUTER_API_KEY={OPERATOR}', locale=LOCALES[locale],
                                        marker=marker)
    _assert_operator_value_kept(obs)
    assert obs['marker'] == ([] if marker else None), obs


# ── ctl.sh's record of the keys it set (HERMES_WEBUI_LAUNCH_DOTENV_KEYS), from a real ctl.sh run ──

def _ctl_sh_record(tmp_path, data, *, locale="C.UTF-8", operator=None, keys=(), extra_env=None, reload_with=None):
    """Runs the real ctl.sh's ``_load_hermes_dotenv`` for a launch home whose .env holds *data* (None: no file), in a
    clean env (PATH, LC_ALL, HOME, HERMES_HOME, the *operator*'s exports and *extra_env*); with *reload_with*, the
    file then holds those bytes and it loads again (``restart`` = stop + start). Returns the marker (None: unset)
    and the values of *keys* only (None: unset); nothing else of the child's env is printed."""
    home = tmp_path / "launch-home"
    home.mkdir(parents=True, exist_ok=True)
    if data is not None:
        (home / ".env").write_bytes(data)
    again = ""
    if reload_with is not None:
        (tmp_path / "next.env").write_bytes(reload_with)
        again = 'cp "$HOME/next.env" "$HERMES_HOME/.env"; _load_hermes_dotenv\n'
    script = (f'. "{REPO / "ctl.sh"}" "" >/dev/null\n_load_hermes_dotenv\n{again}'
              'printf "%s\\0" "${HERMES_WEBUI_LAUNCH_DOTENV_KEYS-<unset>}"\n'
              'for k in "$@"; do if [[ -n "${!k+x}" ]]; then printf "%s=%s\\0" "$k" "${!k}"; fi; done\n')
    env = {"PATH": LAUNCH_PATH, "LC_ALL": locale, "HOME": str(tmp_path), "HERMES_HOME": str(home),
           **(operator or {}), **(extra_env or {})}
    cp = subprocess.run(["bash", "-c", script, "_", *keys], env=env, capture_output=True, timeout=60)
    assert cp.returncode == 0, cp.stderr.decode(errors="replace")[-1500:]
    marker, *pairs = cp.stdout.decode("utf-8", "surrogateescape").split("\0")[:-1]
    values = dict.fromkeys(keys)
    values.update(pair.split("=", 1) for pair in pairs)
    return (None if marker == "<unset>" else marker), values


needs_bash = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None,
                                reason="needs bash and awk")


@needs_bash
@pytest.mark.parametrize('locale', sorted(LOCALES))
def test_ctl_sh_records_the_keys_it_set_and_not_the_operators(tmp_path, locale):
    data = (b'A1=DUMMY_A1\nOPENROUTER_API_KEY=DUMMY_FILE_KEY\n'
            b'Q1="DUMMY\\tQ1" # comment\nQ2=\'DUMMY Q2\'\nQ3="DUMMY_Q3\\n"\nQ4=DUMMY_Q4 # comment\n'
            b'export\tTABKEY=DUMMY_TAB\nexport\tEMPTYKEY=\n# A9=DUMMY_COMMENTED\n')
    keys = ("A1", "OPENROUTER_API_KEY", "Q1", "Q2", "Q3", "Q4", "TABKEY", "EMPTYKEY", "A9")
    marker, values = _ctl_sh_record(tmp_path, data, locale=LOCALES[locale]["LC_ALL"], keys=keys,
                                    operator={"OPENROUTER_API_KEY": OPERATOR})
    assert marker == "A1 Q1 Q2 Q3 Q4 TABKEY EMPTYKEY"
    assert values == {"A1": "DUMMY_A1", "OPENROUTER_API_KEY": OPERATOR, "Q1": "DUMMY\tQ1", "Q2": "DUMMY Q2",
                      "Q3": "DUMMY_Q3", "Q4": "DUMMY_Q4", "TABKEY": "DUMMY_TAB", "EMPTYKEY": "", "A9": None}


@needs_bash
@pytest.mark.parametrize('locale', sorted(LOCALES))
def test_ctl_sh_records_the_key_it_set_from_a_line_with_an_invalid_utf8_byte(tmp_path, locale):
    """In a UTF-8 locale bash glues ``export`` to the key of a line its regex can't match; in C it doesn't. The
    record names whichever key bash actually set, and a pre-set variable the file overwrote under that name."""
    data = b'export BAD=DUMMY_BAD\xff\nGOOD="DUMMY_GOOD\xff"\n'
    keys = ("BAD", "exportBAD", "GOOD")
    marker, values = _ctl_sh_record(tmp_path, data, locale=LOCALES[locale]["LC_ALL"], keys=keys)
    assert marker.split() == [k for k in keys if values[k] is not None]
    if locale == "C":
        assert values["BAD"] is not None and values["exportBAD"] is None, values
    else:  # glibc's bash: exportBAD; the record follows whichever name this host's bash set
        assert (values["BAD"] is None) != (values["exportBAD"] is None), values
    # A variable set before ctl.sh under the name bash then writes is overwritten, not preserved: it is recorded.
    marker, values = _ctl_sh_record(tmp_path, data, locale=LOCALES[locale]["LC_ALL"], keys=keys,
                                    operator={"exportBAD": "DUMMY_PRESET", "BAD": "DUMMY_PRESET"})
    for key in ("BAD", "exportBAD"):
        assert (key in marker.split()) == (values[key] not in (None, "DUMMY_PRESET")), (key, marker, values)


@needs_bash
@pytest.mark.parametrize(('data', 'extra_env'), [
    (b'A1=DUMMY_A1\n', {"HERMES_WEBUI_NO_DOTENV": "1"}),
    (None, {}),
    (b'# DUMMY comments only\n', {}),
], ids=['no_dotenv', 'absent_file', 'no_keys'])
def test_ctl_sh_records_no_keys_when_it_loads_none(tmp_path, data, extra_env):
    stale = {"HERMES_WEBUI_LAUNCH_DOTENV_KEYS": "OPERATOR_ONLY_TOKEN STALE_KEY"}
    for inherited in ({}, stale):
        marker, values = _ctl_sh_record(tmp_path, data, keys=("A1",), extra_env={**extra_env, **inherited})
        assert marker == "", "ctl.sh ran without recording that it set nothing (or kept an inherited record)"
        assert values == {"A1": None}


@needs_bash
def test_a_file_line_cannot_rewrite_ctl_sh_loader_state(tmp_path):
    """A .env line naming ctl.sh's own loader variables must not change which keys were restored or recorded: a
    line ``preserved=KEY`` (the loader's old local name) or ``_ctl_preserved=KEY`` could otherwise make ctl.sh
    "restore" the file's own KEY, leaving it out of the record so its value reaches root's scope."""
    data = (b'_ctl_preserved=SECRET_FROM_FILE\npreserved=SECRET_FROM_FILE\n_ctl_dotenv_applied=OPENROUTER_API_KEY\n'
            b'_ctl_launch_dotenv_keys=OPENROUTER_API_KEY\nSECRET_FROM_FILE=DUMMY_FILE_SECRET\n'
            b'OPENROUTER_API_KEY=DUMMY_FILE_KEY\n')
    keys = ("SECRET_FROM_FILE", "OPENROUTER_API_KEY", "_ctl_preserved", "preserved")
    marker, values = _ctl_sh_record(tmp_path, data, keys=keys, operator={"OPENROUTER_API_KEY": OPERATOR})
    assert marker.split() == ["preserved", "SECRET_FROM_FILE"], marker
    assert values == {"SECRET_FROM_FILE": "DUMMY_FILE_SECRET", "OPENROUTER_API_KEY": OPERATOR,
                      "_ctl_preserved": None, "preserved": "SECRET_FROM_FILE"}


@needs_bash
def test_a_line_named_after_a_parser_local_does_not_change_the_record(tmp_path):
    """``key=OPENROUTER_API_KEY`` assigns the parser's local ``key`` on export; the record must still name the
    line's own key, not the operator's credential (which would then be dropped from root's scope)."""
    marker, values = _ctl_sh_record(tmp_path, b'key=OPENROUTER_API_KEY\nvalue=X\nline=Y\nA1=DUMMY_A1\n',
                                    keys=("OPENROUTER_API_KEY", "A1"), operator={"OPENROUTER_API_KEY": OPERATOR})
    assert "OPENROUTER_API_KEY" not in marker.split(), marker
    # key/value/line only ever assign _apply_env_file_safely's locals (never exported to the server); naming them
    # leaves nothing else out.
    assert marker.split() == ["key", "value", "line", "A1"], marker
    assert values == {"OPENROUTER_API_KEY": OPERATOR, "A1": "DUMMY_A1"}


@needs_bash
def test_an_operator_export_named_after_a_parser_local_stays_the_operators(tmp_path):
    """An operator export named ``value``, ``key`` or ``line`` must be seen as the operator's even when the file
    sets the same name first: a loader local of that name would hide it, so it was recorded as the file's and
    dropped from root's scope."""
    operator = {"value": "DUMMY_OPERATOR_VALUE", "key": "DUMMY_OPERATOR_KEY", "line": "DUMMY_OPERATOR_LINE"}
    marker, values = _ctl_sh_record(tmp_path, b'value=X\nkey=K\nline=L\nA1=DUMMY_A1\n',
                                    keys=("value", "key", "line", "A1"), operator=operator)
    assert marker.split() == ["A1"], marker
    assert values == {**operator, "A1": "DUMMY_A1"}


NAMED_KEY = "DUMMY_KEY_PROFILE_A"


@needs_bash
def test_restored_exports_named_after_loader_variables_do_not_change_the_record(tmp_path):
    """Operator exports named like the loader's old bookkeeping (``restored``, ``assignment``) are restored after the
    file loads; they must not change the record (the file's credential would leave it and reach root's scope),
    and a file key named ``name`` is still exported."""
    data = b'restored=DUMMY_FILE\nassignment=DUMMY_FILE\nname=DUMMY_NAME\nOPENROUTER_API_KEY=DUMMY_FILE_KEY\n'
    keys = ("OPENROUTER_API_KEY", "name", "restored", "assignment")
    marker, values = _ctl_sh_record(tmp_path, data, keys=keys,
                                    operator={"restored": " OPENROUTER_API_KEY ", "assignment": "OPENROUTER_API_KEY"})
    assert marker.split() == ["name", "OPENROUTER_API_KEY"], marker
    assert values == {"OPENROUTER_API_KEY": "DUMMY_FILE_KEY", "name": "DUMMY_NAME",
                      "restored": " OPENROUTER_API_KEY ", "assignment": "OPENROUTER_API_KEY"}


@needs_bash
def test_a_repo_env_that_is_the_launch_home_env_is_recorded(tmp_path):
    """A repo .env linked to the launch home's .env: ctl.sh leaves it to _load_hermes_dotenv, which records its
    keys; loaded by the repo loader first, they looked like operator exports and went unrecorded."""
    repo = tmp_path / "repo"
    (repo / "scripts" / "lib").mkdir(parents=True)
    shutil.copy2(REPO / "ctl.sh", repo / "ctl.sh")
    shutil.copy2(REPO / "scripts" / "lib" / "health_probe.sh", repo / "scripts" / "lib" / "health_probe.sh")
    home = tmp_path / "launch-home"
    home.mkdir()
    (home / ".env").write_bytes(b'OPENROUTER_API_KEY=DUMMY_FILE_KEY\nA1=DUMMY_A1\n')
    (repo / ".env").symlink_to(home / ".env")
    script = (f'. "{repo / "ctl.sh"}" "" >/dev/null\n_load_repo_dotenv_preserving_env\n_load_hermes_dotenv\n'
              'printf "%s|%s|%s" "${HERMES_WEBUI_LAUNCH_DOTENV_KEYS-<unset>}" "${OPENROUTER_API_KEY-}" "${A1-}"\n')
    env = {"PATH": LAUNCH_PATH, "LC_ALL": "C.UTF-8", "HOME": str(tmp_path), "HERMES_HOME": str(home)}
    cp = subprocess.run(["bash", "-c", script], env=env, capture_output=True, timeout=60)
    assert cp.returncode == 0, cp.stderr.decode(errors="replace")[-1500:]
    marker, key, a1 = cp.stdout.decode().split("|")
    assert marker.split() == ["OPENROUTER_API_KEY", "A1"], marker
    assert (key, a1) == ("DUMMY_FILE_KEY", "DUMMY_A1")


@needs_bash
def test_an_oversized_record_is_dropped_for_by_value_provenance(tmp_path):
    """A record past the per-variable exec limit would stop the server from starting: above 64 KiB ctl.sh exports
    none (WebUI falls back to by-value provenance), and the server's exec still works."""
    names = [f"K{i:03d}_" + "X" * 1000 for i in range(132)]
    data = "".join(f"{n}=DUMMY\n" for n in names).encode()
    marker, values = _ctl_sh_record(tmp_path, data, keys=(names[0], names[-1]))
    assert marker is None, "an oversized record was exported"
    assert values == {names[0]: "DUMMY", names[-1]: "DUMMY"}
    home = tmp_path / "launch-home"  # the file _ctl_sh_record wrote; now exec a child with the loaded env
    cp = subprocess.run(["bash", "-c", f'. "{REPO / "ctl.sh"}" "" >/dev/null\n_load_hermes_dotenv\nexec env true\n'],
                        env={"PATH": LAUNCH_PATH, "LC_ALL": "C.UTF-8", "HOME": str(tmp_path), "HERMES_HOME": str(home)},
                        capture_output=True, timeout=60)
    assert cp.returncode == 0, cp.stderr.decode(errors="replace")[-500:]
    marker, _ = _ctl_sh_record(tmp_path, data[: len(data) // 4], keys=())
    assert marker is not None and len(marker.split()) == 33


@needs_bash
@pytest.mark.parametrize('launcher', ['shell_sourced', 'ctl_sh'])
@pytest.mark.parametrize('record_line', ['HERMES_WEBUI_LAUNCH_DOTENV_KEYS=\n',
                                         'export HERMES_WEBUI_LAUNCH_DOTENV_KEYS="ALPHA_OWN_KEY"\n'],
                         ids=['empty_record', 'partial_record'])
def test_a_record_written_by_the_launch_home_env_lets_nothing_through(tmp_path, launcher, record_line):
    """Regression (#9253 review): a launcher that shell-sources the named launch home's .env takes a record that
    file wrote; an empty (or partial) one must not let the file's credential into root's scope. The record only
    adds to by-value provenance, which still catches it."""
    obs = _run_named_launch_root_active(tmp_path, launcher, OPERATOR_SCOPE_CHILD, exports='',
                                        alpha_env=f'OPENROUTER_API_KEY={NAMED_KEY}\n{record_line}')
    assert obs['live'] == NAMED_KEY, "precondition: the launcher exported the named profile's key"
    for field in ('operator_env', 'root_binding'):
        assert obs[field] is None, (field, obs)
    assert obs['root_config'] != NAMED_KEY, obs
    assert obs.get('root_agent_scope') in (None, ''), obs


@needs_bash
def test_a_record_written_by_the_launch_home_env_drops_no_operator_credential(tmp_path):
    """Regression (#9253 review): a launch home .env naming an operator credential in the record (loaded by a
    non-ctl launcher) must not drop the operator's export from root's scope; the record is ignored."""
    obs = _run_named_launch_root_active(tmp_path, 'shell_sourced', OPERATOR_SCOPE_CHILD,
                                        exports=f'OPENROUTER_API_KEY={OPERATOR}',
                                        alpha_env='HERMES_WEBUI_LAUNCH_DOTENV_KEYS=OPENROUTER_API_KEY\nA1=DUMMY_A1\n')
    assert obs['marker'] is None, obs
    _assert_operator_value_kept(obs)


@needs_bash
def test_ctl_sh_replaces_an_inherited_record(tmp_path):
    data = b'A1=DUMMY_A1\nHERMES_WEBUI_LAUNCH_DOTENV_KEYS=OPERATOR_ONLY_TOKEN\n'
    marker, values = _ctl_sh_record(tmp_path, data, keys=("A1", "OPERATOR_ONLY_TOKEN"),
                                    operator={"OPERATOR_ONLY_TOKEN": OPERATOR},
                                    extra_env={"HERMES_WEBUI_LAUNCH_DOTENV_KEYS": "OPERATOR_ONLY_TOKEN STALE_KEY"})
    assert marker == "A1", "an inherited record, or one in the file, survived ctl.sh's load"
    assert values == {"A1": "DUMMY_A1", "OPERATOR_ONLY_TOKEN": OPERATOR}


@needs_bash
def test_ctl_sh_records_the_file_keys_again_on_restart(tmp_path):
    """``restart`` loads the file in stop and again in start: the second load must not take the keys the first
    one set for the operator's, and a key removed in between is gone."""
    first = b'A1=DUMMY_A1\nA2=DUMMY_A2\nOPENROUTER_API_KEY=DUMMY_FILE_KEY\n'
    keys = ("A1", "A2", "OPENROUTER_API_KEY")
    operator = {"OPENROUTER_API_KEY": OPERATOR}
    marker, values = _ctl_sh_record(tmp_path, first, keys=keys, operator=operator, reload_with=first)
    assert (marker, values) == ("A1 A2", {"A1": "DUMMY_A1", "A2": "DUMMY_A2", "OPENROUTER_API_KEY": OPERATOR})
    marker, values = _ctl_sh_record(tmp_path, first, keys=keys, operator=operator,
                                    reload_with=b'A1=DUMMY_A1_EDITED\nOPENROUTER_API_KEY=DUMMY_FILE_KEY\n')
    assert (marker, values) == ("A1", {"A1": "DUMMY_A1_EDITED", "A2": None, "OPENROUTER_API_KEY": OPERATOR})


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("awk") is None, reason="needs bash and awk")
@pytest.mark.parametrize('locale', sorted(LOCALES))
def test_an_operator_export_equal_to_the_file_value_is_left_out_as_on_master(tmp_path, locale):
    obs = _run_named_launch_root_active(tmp_path, 'ctl_sh', OPERATOR_SCOPE_CHILD, locale=LOCALES[locale],
                                        alpha_env=SAME_VALUE_LINE, exports=f'OPENROUTER_API_KEY={OPERATOR}')
    assert obs['live'] == OPERATOR
    assert 'OPENROUTER_API_KEY' not in obs['marker'], "ctl.sh recorded the operator's export as the file's"
    for field in ('operator_env', 'root_binding'):
        assert obs[field] is None, (field, obs)


# ── a record only adds to by-value provenance: whatever it holds, nothing gets through that by-value catches ──

def test_a_record_only_adds_to_by_value_provenance(monkeypatch, tmp_path):
    import api.paths as paths
    from api import profiles

    alpha = tmp_path / "profiles" / "alpha"
    _write(alpha / ".env", "ALPHA_OWN_KEY=DUMMY_KEY_PROFILE_A\nOPERATOR_ONLY_TOKEN=DUMMY_OPERATOR_TOKEN\n")
    startup = {"OPERATOR_ONLY_TOKEN": "DUMMY_OPERATOR_TOKEN", "OPENROUTER_API_KEY": OPERATOR,
               "ALPHA_OWN_KEY": "DUMMY_KEY_PROFILE_A", profiles._LAUNCH_DOTENV_KEYS_ENV: "ANY"}
    monkeypatch.setattr(paths, "STARTUP_ENV", startup)
    # Startup readings of alpha's .env, so the check doesn't depend on the Agent's reader being importable.
    _record_launch_home(monkeypatch, profiles, alpha)
    by_value = profiles.operator_env()
    assert "ALPHA_OWN_KEY" not in by_value and "OPENROUTER_API_KEY" in by_value, by_value
    for record in (set(), {"OPERATOR_ONLY_TOKEN"}, {"NOT_IN_THE_ENV", "OPENROUTER_API_KEY"}, set(startup)):
        monkeypatch.setattr(profiles, "_LAUNCHER_DOTENV_KEYS", frozenset(record))
        env = profiles.operator_env()
        assert env == {k: v for k, v in by_value.items() if k not in record}, record
        assert env.items() <= startup.items(), "a record added a key or changed a value"


FORGED_CHILD = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1])
from api import profiles as P
env = P.operator_env()
print("RESULT " + json.dumps({"marker": sorted(P._LAUNCHER_DOTENV_KEYS),
      "operator_env": sorted(k for k in env if k.startswith(("OPERATOR_", "ALPHA_", "OPENROUTER_"))),
      "record_in_operator_env": P._LAUNCH_DOTENV_KEYS_ENV in env,
      "record_in_environ": P._LAUNCH_DOTENV_KEYS_ENV in os.environ}), flush=True)
os._exit(0)
"""


def test_a_record_set_without_ctl_sh_is_validated_kept_out_and_not_inherited(tmp_path):
    """A launcher other than ctl.sh (which rewrites the record) hands over a forged one: names that aren't
    identifiers are ignored, the named keys only leave the operator env, and the record itself reaches neither
    the operator env nor any process WebUI starts (it is taken out of os.environ at import)."""
    alpha = tmp_path / "home" / ".hermes" / "profiles" / "alpha"
    _write(alpha / ".env", "ALPHA_OWN_KEY=DUMMY_KEY_PROFILE_A\n")
    env = {"PATH": LAUNCH_PATH, "HOME": str(tmp_path / "home"), "TMPDIR": str(tmp_path), "LANG": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", "HERMES_DISABLE_LAZY_INSTALLS": "1", "HERMES_HOME": str(alpha),
           "HERMES_WEBUI_STATE_DIR": str(tmp_path / "state"), "HTTP_PROXY": "http://127.0.0.1:9",
           "HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9",
           "HERMES_WEBUI_LAUNCH_DOTENV_KEYS": "OPERATOR_ONLY_TOKEN not-a-name 9X =",
           "OPERATOR_ONLY_TOKEN": "DUMMY_OPERATOR_TOKEN", "OPENROUTER_API_KEY": OPERATOR}
    cp = subprocess.run([sys.executable, "-c", FORGED_CHILD, str(REPO)], env=env, cwd=str(REPO),
                        capture_output=True, text=True, timeout=120)
    lines = [line for line in cp.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, f"child produced no result (rc={cp.returncode}): {cp.stderr[-1500:]}"
    assert json.loads(lines[-1][len("RESULT "):]) == {
        "marker": ["OPERATOR_ONLY_TOKEN"], "operator_env": ["OPENROUTER_API_KEY"],
        "record_in_operator_env": False, "record_in_environ": False}
