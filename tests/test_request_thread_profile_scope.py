"""The request-thread profile scope of the synchronous agent endpoints (#9187).

``POST /api/chat`` (``_handle_chat_sync``), ``POST /api/session/handoff-summary``
(``_handle_handoff_summary``) and ``POST /api/session/compress`` (``_handle_session_compress``)
resolve a provider and call an agent on the HTTP request thread. Each runs that span inside
``_session_profile_request_scope``: the session's profile home, its routed Agent secret scope and its
profile env bound to the thread with the process-env fallback blocked, as the streaming worker resolves
and runs a turn. A named profile's custom-provider ``key_env`` and built-in provider keys then come
from that profile, never from the server's ``os.environ`` (which holds the root ``.env``).

These tests run the REAL ``resolve_model_provider`` and ``_resolve_agent_connection_bundle`` against
real profile homes; only the Agent class (and, without an installed Agent, its runtime-provider module)
is a stand-in.
"""
from __future__ import annotations

import ast
import io
import json
import os
import sys
import threading
import types
import uuid
from pathlib import Path

import pytest

import api.config as config_mod
import api.paths as paths
import api.profiles as profiles
from tests.test_named_turn_secret_scope import _AGENT, SENTINEL, needs_agent, tree  # noqa: F401

if _AGENT:
    from tests.test_named_turn_secret_scope import HC, SS

CORP_CONFIG = """model:
  default: corp-model
  provider: custom:corp
custom_providers:
  - name: corp
    base_url: http://127.0.0.1:9/v1
    key_env: CORP_KEY
    model: corp-model
"""
# CORP_KEY / OPENROUTER_API_KEY: root's are in its .env and (loaded at startup) os.environ; alpha has
# its own OPENROUTER_API_KEY but no CORP_KEY; beta has both of its own.
ENV_LINES = {
    "default": {"CORP_KEY": "root-corp-v", "OPENROUTER_API_KEY": "root-or-v"},
    "alpha": {"OPENROUTER_API_KEY": "alpha-or-v"},
    "beta": {"CORP_KEY": "beta-corp-v", "OPENROUTER_API_KEY": "beta-or-v"},
}
HANDLERS = ("chat_sync", "compress", "handoff")
MESSAGES = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"},
            {"role": "user", "content": "three"}, {"role": "assistant", "content": "four"}]


class _Handler:
    def __init__(self):
        self.headers = {}
        self.status = None
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, _name, _value):
        return None

    def end_headers(self):
        return None

    def payload(self):
        raw = self.wfile.getvalue().decode("utf-8")
        return json.loads(raw) if raw else None


def _observe() -> dict:
    """What the agent sees on this thread: WebUI's thread env and, with an Agent, its home and secrets."""
    from api.config import _thread_ctx

    env = getattr(_thread_ctx, "env", None) or {}
    seen = {"thread_corp": env.get("CORP_KEY"), "block": bool(getattr(_thread_ctx, "block_process_env_fallback", False)),
            "thread_home": env.get("HERMES_HOME")}
    if _AGENT:
        seen["home"] = Path(HC.get_hermes_home())
        seen["secret"] = {n: SS.get_secret(n) for n in ("CORP_KEY", "OPENROUTER_API_KEY", "PROOF_ROOT_ONLY")}
    return seen


def _thread_state() -> dict:
    from api.config import _thread_ctx

    state = {"env": dict(getattr(_thread_ctx, "env", None) or {}),
             "block": bool(getattr(_thread_ctx, "block_process_env_fallback", False))}
    if _AGENT:
        state["override"] = HC.get_hermes_home_override()
        state["secret_scope"] = SS.current_secret_scope()
    return state


def _capture_agent_cls(record, *, fail):
    """A stand-in AIAgent recording its constructor kwargs and what its agent call sees; *fail* raises there."""

    def call(_self):
        record["call"] = _observe()
        if fail:
            raise RuntimeError(SENTINEL)

    class _Completions:
        def create(self, **_kw):
            call(None)
            message = types.SimpleNamespace(content="- Finish the setup and reply to the open question.")
            return types.SimpleNamespace(choices=[types.SimpleNamespace(
                message=message, finish_reason="stop", stop_reason=None)])

    class CaptureAgent:
        def __init__(self, **kwargs):
            record["kwargs"] = kwargs
            record["construct"] = _observe()
            self.session_id = kwargs.get("session_id")
            self.model = kwargs.get("model")
            self.provider = kwargs.get("provider")
            self.base_url = kwargs.get("base_url")
            self._memory_manager = None
            self.reasoning_config = None
            self.context_compressor = types.SimpleNamespace(compress=self._compress)

        def run_conversation(self, **kwargs):  # POST /api/chat
            call(self)
            history = list(kwargs.get("conversation_history") or [])
            return {"messages": history + [{"role": "user", "content": kwargs["persist_user_message"]},
                                           {"role": "assistant", "content": "ok"}],
                    "final_response": "ok", "completed": True}

        def _compress(self, messages, current_tokens=None, focus_topic=None):  # /api/session/compress
            call(self)
            return [messages[0], messages[-1]]

        def _build_api_kwargs(self, api_messages):  # /api/session/handoff-summary
            return {"model": self.model, "messages": api_messages}

        def _ensure_primary_openai_client(self, reason=None):
            return types.SimpleNamespace(chat=types.SimpleNamespace(completions=_Completions()))

        def release_clients(self):
            return None

    return CaptureAgent


@pytest.fixture
def routes_env(monkeypatch, tree):  # noqa: F811
    """Real profile homes with a ``custom:corp`` record (``key_env: CORP_KEY``) in every profile, the
    session store, and the route seams that are not provider resolution."""
    import api.models as models
    import api.routes as routes
    import api.state_sync as state_sync

    for name, lines in ENV_LINES.items():
        home = tree[name]
        (home / "config.yaml").write_text(CORP_CONFIG, encoding="utf-8")
        with (home / ".env").open("a", encoding="utf-8") as fh:
            fh.write("".join(f"{k}={v}\n" for k, v in lines.items()))
    for key, value in ENV_LINES["default"].items():
        monkeypatch.setenv(key, value)  # the root .env as startup loads it into os.environ
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    monkeypatch.delenv("CUSTOM_CORP_API_KEY", raising=False)
    homes = {"alpha": tree["alpha"], "beta": tree["beta"]}
    monkeypatch.setattr(profiles, "_resolve_profile_home_for_name",
                        lambda name: homes.get(name or "", tree["default"]))

    state = tree["ws"].parent / "route-state"
    (state / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(models, "SESSION_DIR", state / "sessions")
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state / "session_index.json")
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", state / "session_index.json")
    monkeypatch.setattr(routes, "refuse_on_gateway_backend", lambda *a, **k: False)
    monkeypatch.setattr(routes, "run_admission_closed_response", lambda: None)
    monkeypatch.setattr(routes, "_agent_runtime_barrier_response", lambda **kw: None)
    monkeypatch.setattr(routes, "ensure_agent_runtime_current", lambda *a, **kw: None)
    monkeypatch.setattr(routes, "_session_is_subagent_view_only", lambda sid: False)
    monkeypatch.setattr(routes, "_read_profile_model_config", lambda *a: (None, None, {}))
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda *a, **kw: tree["ws"])
    monkeypatch.setattr(routes, "load_settings", lambda: {})
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])
    monkeypatch.setattr(state_sync, "sync_session_cwd_background", lambda *a: None)
    persisted: list = []
    monkeypatch.setattr(routes, "_persist_handoff_summary",
                        lambda sid, summary, channel, rounds, fallback=False: persisted.append(fallback) or {})
    monkeypatch.setattr(models, "count_conversation_rounds", lambda sid, since=None: models.CONVERSATION_ROUND_THRESHOLD)
    monkeypatch.setattr(models, "get_cli_session_messages",
                        lambda sid, **kw: [dict(m, timestamp=float(i + 1)) for i, m in enumerate(MESSAGES)])
    try:
        import hermes_cli.runtime_provider  # noqa: F401
    except Exception:
        # No Agent (CI): the handlers import its runtime-provider module; this one resolves nothing.
        fake = types.ModuleType("hermes_cli.runtime_provider")
        fake.resolve_runtime_provider = lambda requested=None, **kw: {}
        pkg = types.ModuleType("hermes_cli")
        pkg.__path__ = []
        pkg.runtime_provider = fake
        monkeypatch.setitem(sys.modules, "hermes_cli", pkg)
        monkeypatch.setitem(sys.modules, "hermes_cli.runtime_provider", fake)

    def drive(handler_name, *, profile, provider="custom:corp", model="corp-model", fail=False):
        """Run *handler_name* for a fresh session of *profile*, with the request profile (the cookie) set to
        it; returns ``(status, payload, record)``, ``record["kwargs"]`` only when an agent was built."""
        session = models.Session(
            session_id=f"rtps-{handler_name}-{profile or 'root'}-{uuid.uuid4().hex[:8]}", workspace=str(tree["ws"]),
            messages=[dict(m) for m in MESSAGES] if handler_name.startswith("compress") else [], context_messages=[],
            model=model, model_provider=provider, profile=profile,
        )
        session.save(touch_updated_at=False)
        monkeypatch.setattr(routes, "get_session", lambda sid, *a, **kw: session)
        monkeypatch.setattr(models, "get_session", lambda sid, *a, **kw: session)
        monkeypatch.setattr(routes, "_resolve_compatible_session_model_state", lambda *a, **kw: (model, provider))
        record: dict = {}
        drive.last_record = record  # still readable when the route raises
        monkeypatch.setattr(routes, "require_ai_agent_class", lambda: _capture_agent_cls(record, fail=fail))
        handler = _Handler()
        body = {"session_id": session.session_id}
        persisted.clear()
        if handler_name == "compress_job":  # /compress/start's job, on its own worker thread
            jobs = {session.session_id: {"status": "running"}}
            monkeypatch.setattr(routes, "_MANUAL_COMPRESSION_JOBS", jobs)
            job_thread = threading.Thread(target=routes._run_manual_compression_job, args=(session.session_id, body))
            job_thread.start()
            job_thread.join(30)
            assert not job_thread.is_alive(), "the compression job did not finish"
            return jobs[session.session_id]["status"], jobs[session.session_id], record
        profiles.set_request_profile(profile or "default")
        try:
            if handler_name == "chat_sync":
                routes._handle_chat_sync(handler, dict(body, message="hi"))
            elif handler_name == "compress":
                routes._handle_session_compress(handler, body)
            else:
                routes._handle_handoff_summary(handler, body)
        finally:
            profiles.clear_request_profile()
        payload = handler.payload()
        if handler_name == "handoff" and persisted:
            record["fallback"] = persisted[-1]
        return handler.status, payload, record

    return drive


def _assert_refused(handler_name, status, payload, record):
    """Each handler's refusal of an unroutable custom route: no agent is built."""
    assert "kwargs" not in record, f"{handler_name} built an agent with {record.get('kwargs', {}).get('api_key')!r}"
    if handler_name == "chat_sync":
        assert (status, payload["type"]) == (400, "custom_provider_unroutable"), payload
    elif handler_name == "compress":
        assert status == 400 and payload["error"].startswith("Compression failed:"), payload
    else:  # the handoff summary degrades to its local fallback
        assert status == 200 and payload["fallback"] is True and "warning" in payload, payload


@pytest.mark.parametrize("handler_name", HANDLERS)
def test_named_custom_key_env_only_root_holds_is_refused(routes_env, handler_name):
    status, payload, record = routes_env(handler_name, profile="alpha")
    _assert_refused(handler_name, status, payload, record)
    assert _thread_state()["env"] == {} and not _thread_state()["block"]


@pytest.mark.parametrize("handler_name", HANDLERS)
def test_named_custom_key_env_uses_the_profiles_own_value(routes_env, handler_name):
    status, payload, record = routes_env(handler_name, profile="beta")
    assert status == 200, payload
    assert record["kwargs"]["api_key"] == "beta-corp-v", "the agent got another profile's key"
    assert record["kwargs"]["base_url"] == "http://127.0.0.1:9/v1"
    assert record["call"]["thread_corp"] == "beta-corp-v" and record["call"]["block"]


@needs_agent
@pytest.mark.parametrize("handler_name", HANDLERS)
def test_named_builtin_provider_key_and_agent_view_are_the_profiles(routes_env, tree, handler_name):  # noqa: F811
    status, payload, record = routes_env(handler_name, profile="alpha", provider="openrouter",
                                         model="openai/gpt-test")
    assert status == 200, payload
    assert record["kwargs"]["api_key"] == "alpha-or-v", "the agent got the root .env key"
    for stage in ("construct", "call"):
        seen = record[stage]
        assert seen["home"] == tree["alpha"], (stage, seen)
        assert seen["secret"] == {"CORP_KEY": None, "OPENROUTER_API_KEY": "alpha-or-v", "PROOF_ROOT_ONLY": None}, \
            (stage, seen)


@pytest.mark.parametrize("handler_name", HANDLERS)
@pytest.mark.parametrize("profile", [None, "default"])
def test_default_session_is_unchanged(routes_env, tree, handler_name, profile):  # noqa: F811
    status, payload, record = routes_env(handler_name, profile=profile)
    assert status == 200, payload
    assert record["kwargs"]["api_key"] == "root-corp-v"
    assert record["call"]["thread_corp"] is None and not record["call"]["block"], "a root session got a thread scope"
    if _AGENT:
        assert record["call"]["home"] == tree["default"]
        assert record["call"]["secret"]["CORP_KEY"] == "root-corp-v"
        assert record["call"]["secret"]["PROOF_ROOT_ONLY"] == "root-only-v"


def _assert_named_exit(handler_name, exit_path, outcome, tree):  # noqa: F811
    status, payload, record = outcome
    if exit_path == "refusal":
        _assert_refused(handler_name, status, payload, record)
        return
    assert record["call"]["thread_corp"] == "beta-corp-v" and record["call"]["block"], record["call"]
    assert record["call"]["thread_home"] == str(tree["beta"])
    if _AGENT:
        assert record["call"]["home"] == tree["beta"] and record["call"]["secret"]["CORP_KEY"] == "beta-corp-v"
    if exit_path == "raise" and handler_name == "compress":
        assert status == 400 and SENTINEL in payload["error"], payload
    elif exit_path == "raise" and handler_name == "handoff":
        assert status == 200 and payload["fallback"] is True, payload


@pytest.mark.parametrize("handler_name", HANDLERS)
@pytest.mark.parametrize("exit_path", ["normal", "raise", "refusal"])
def test_scope_is_released_on_every_exit_and_the_next_request_sees_nothing_bound(
        routes_env, tree, handler_name, exit_path):  # noqa: F811
    before = _thread_state()
    profile = "alpha" if exit_path == "refusal" else "beta"
    if exit_path == "raise" and handler_name == "chat_sync":
        with pytest.raises(RuntimeError, match=SENTINEL):  # the synchronous chat route lets a raised turn propagate
            routes_env(handler_name, profile=profile, fail=True)
        _assert_named_exit(handler_name, exit_path, (None, None, routes_env.last_record), tree)
    else:
        outcome = routes_env(handler_name, profile=profile, fail=exit_path == "raise")
        _assert_named_exit(handler_name, exit_path, outcome, tree)
    assert _thread_state() == before, "the request left its profile scope bound on the thread"
    # The next request on this thread, for a root session, starts from nothing bound.
    status, payload, record = routes_env(handler_name, profile=None)
    assert status == 200, payload
    assert record["kwargs"]["api_key"] == "root-corp-v"
    assert record["call"]["thread_corp"] is None and not record["call"]["block"]
    if _AGENT:
        assert record["call"]["home"] == tree["default"] and record["call"]["secret"]["CORP_KEY"] == "root-corp-v"
    assert _thread_state() == before


# ── A server launched on a named profile keeps that profile's own launch env readable ──────────────────

LAUNCH_CORP = "launch-corp-v"


@pytest.fixture
def alpha_is_the_process_profile(monkeypatch, tree, routes_env):  # noqa: F811
    """The server was launched on alpha (its home is the process home); CORP_KEY came only with the launch
    env (os.environ), and no profile's .env holds it. Applied over ``routes_env``'s root-launched setup."""
    alpha = tree["alpha"]
    for name in ("default", "alpha", "beta"):
        env_file = tree[name] / ".env"
        lines = env_file.read_text(encoding="utf-8").splitlines(keepends=True)
        env_file.write_text("".join(ln for ln in lines if not ln.startswith("CORP_KEY=")), encoding="utf-8")
    monkeypatch.delenv("HERMES_WEBUI_ISOLATED_PROFILE", raising=False)
    monkeypatch.setattr(profiles, "_active_profile", "alpha")
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(alpha))
    monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", str(alpha))
    monkeypatch.setattr(paths, "STARTUP_ENV", types.MappingProxyType({"CORP_KEY": LAUNCH_CORP, "HERMES_HOME": str(alpha)}))
    monkeypatch.setenv("HERMES_HOME", str(alpha))
    monkeypatch.setenv("CORP_KEY", LAUNCH_CORP)
    if _AGENT:
        monkeypatch.setattr(HC, "_PINNED_PROCESS_HERMES_HOME", str(alpha))
    assert profiles._is_process_profile_home(alpha)
    for name in ("default", "alpha", "beta"):
        assert "CORP_KEY" not in profiles._read_profile_dotenv(tree[name]), name
    return alpha


@pytest.mark.parametrize("handler_name", HANDLERS)
def test_process_profile_session_uses_its_own_launch_env_custom_key(
        routes_env, alpha_is_the_process_profile, handler_name):
    status, payload, record = routes_env(handler_name, profile="alpha")
    assert status == 200, payload
    assert record["kwargs"]["api_key"] == LAUNCH_CORP, "the process profile lost its own launch-env key"
    assert record["call"]["thread_corp"] is None and not record["call"]["block"], record["call"]
    if _AGENT:
        assert record["call"]["home"] == alpha_is_the_process_profile
        assert record["call"]["secret"]["CORP_KEY"] == LAUNCH_CORP
    assert _thread_state()["env"] == {} and not _thread_state()["block"]


@pytest.mark.parametrize("handler_name", HANDLERS)
def test_process_profile_keeps_its_own_dotenv_key_while_another_profiles_worker_mirrors_its_env(
        routes_env, alpha_is_the_process_profile, tree, monkeypatch, handler_name):  # noqa: F811
    for name, value in (("alpha", "alpha-own-corp-v"), ("beta", "beta-own-corp-v")):
        with (tree[name] / ".env").open("a", encoding="utf-8") as fh:
            fh.write(f"CORP_KEY={value}\n")
    monkeypatch.setenv("CORP_KEY", "alpha-own-corp-v")  # startup loaded the process profile's own .env
    entered, release = threading.Event(), threading.Event()
    failures: list = []

    def beta_worker():  # a background worker for beta mirrors beta's env into os.environ while it runs
        try:
            with profiles.profile_env_for_background_worker("beta", "concurrent worker", scope_skill_modules=False):
                entered.set()
                if not release.wait(15):
                    raise AssertionError("release barrier timed out")
        except BaseException as exc:  # noqa: BLE001 - reported on the test thread
            failures.append(exc)
            entered.set()

    worker = threading.Thread(target=beta_worker, daemon=True)
    worker.start()
    try:
        assert entered.wait(15) and not failures, failures
        assert os.environ["CORP_KEY"] == "beta-own-corp-v", "the worker's mirror is not live"
        status, payload, record = routes_env(handler_name, profile="alpha")
    finally:
        release.set()
        worker.join(timeout=15)
    assert not worker.is_alive() and not failures, failures
    assert status == 200, payload
    assert record["kwargs"]["api_key"] == "alpha-own-corp-v", "the process profile used the concurrent worker's key"
    assert record["call"]["thread_corp"] == "alpha-own-corp-v" and not record["call"]["block"], record["call"]
    assert os.environ["CORP_KEY"] == "alpha-own-corp-v"
    assert _thread_state()["env"] == {} and not _thread_state()["block"]


# ── profile_env_for_thread_readonly: the process-env fallback is opt-in, for the request scope only ────

def _thread_ctx_state():
    from api.config import _thread_ctx

    return dict(getattr(_thread_ctx, "env", None) or {}), bool(getattr(_thread_ctx, "block_process_env_fallback", False))


@pytest.fixture
def prior_thread_env():
    """An enclosing scope's thread env, so each test proves the exact restore."""
    from api.config import _thread_ctx

    saved = (getattr(_thread_ctx, "env", None), bool(getattr(_thread_ctx, "block_process_env_fallback", False)))
    _thread_ctx.env, _thread_ctx.block_process_env_fallback = {"PRIOR": "prior-v"}, False
    yield {"PRIOR": "prior-v"}
    _thread_ctx.env, _thread_ctx.block_process_env_fallback = saved[0] or {}, saved[1]


def _own_runtime_env(home):
    return dict(profiles.filter_runtime_env_for_gateway_parity(profiles.get_profile_runtime_env(home)))


def test_readonly_scope_without_the_new_keyword_is_unchanged_for_a_named_profile(routes_env, tree, prior_thread_env):  # noqa: F811
    expected = dict(_own_runtime_env(tree["alpha"]), HERMES_HOME=str(tree["alpha"]))
    with profiles.profile_env_for_thread_readonly("alpha", "default-off probe"):
        env, block = _thread_ctx_state()
        assert env == expected and block is True
        assert env["ALPHA_OWN"] == "alpha-own-v" and "PROOF_ROOT_ONLY" not in env
        assert "PROOF_LAUNCH_ONLY" not in env, "the shared launch layer is opt-in"
        assert config_mod._thread_local_env_value("PROOF_ROOT_ONLY") == "", "the process env was not blocked"
    assert _thread_ctx_state() == (prior_thread_env, False)


def test_readonly_scope_without_the_new_keyword_is_unchanged_for_root(routes_env, tree, prior_thread_env, monkeypatch):  # noqa: F811
    launcher = {"PROOF_LAUNCH_ONLY": "launch-v", "PROOF_ROOT_ONLY": "stale-launch-v"}
    monkeypatch.setattr(profiles, "_INITIAL_PROCESS_ENV", launcher)
    with profiles.profile_env_for_thread_readonly("default", "default-off probe"):
        assert _thread_ctx_state() == (prior_thread_env, False), "a root read without include_root bound something"
    expected = dict(launcher)
    expected.update(_own_runtime_env(tree["default"]))
    expected["HERMES_HOME"] = str(tree["default"])
    with profiles.profile_env_for_thread_readonly("default", "default-off probe", include_root=True):
        env, block = _thread_ctx_state()
        assert env == expected and block is True
        assert env["PROOF_LAUNCH_ONLY"] == "launch-v" and env["PROOF_ROOT_ONLY"] == "root-only-v"
    assert _thread_ctx_state() == (prior_thread_env, False)


def test_readonly_scope_process_env_fallback_layers_only_the_profiles_own_values(
        routes_env, tree, prior_thread_env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(profiles, "_INITIAL_PROCESS_ENV", {"PROOF_LAUNCH_ONLY": "launch-v"})
    with profiles.profile_env_for_thread_readonly("default", "fallback probe", include_root=True,
                                                  allow_process_env_fallback=True):
        env, block = _thread_ctx_state()
        assert env == dict(_own_runtime_env(tree["default"]), HERMES_HOME=str(tree["default"])) and block is False
        assert config_mod._thread_local_env_value("PROOF_LAUNCH_ONLY") == "launch-v"  # from os.environ
    assert _thread_ctx_state() == (prior_thread_env, False)


def _readonly_scope_calls():
    """Every ``profile_env_for_thread_readonly(...)`` call under api/: (file, enclosing function, keywords)."""
    calls = []

    class Visitor(ast.NodeVisitor):
        def __init__(self, filename):
            self.filename = filename
            self.stack: list = []

        def visit_FunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name == "profile_env_for_thread_readonly":
                calls.append((self.filename, self.stack[-1] if self.stack else "<module>",
                              {k.arg for k in node.keywords}))
            self.generic_visit(node)

    for path in sorted((Path(__file__).resolve().parent.parent / "api").rglob("*.py")):
        Visitor(path.name).visit(ast.parse(path.read_text(encoding="utf-8")))
    return calls


@pytest.mark.parametrize("keyword", ["allow_process_env_fallback", "include_shared_launch_env"])
def test_only_the_request_scope_opts_into_the_process_env_fallback(keyword):
    calls = _readonly_scope_calls()
    assert len(calls) >= 3, calls
    opted_in = [c for c in calls if keyword in c[2]]
    assert [(f, fn) for f, fn, _ in opted_in] == [("routes.py", "_session_profile_request_scope")], calls


def test_sync_routing_caller_still_blocks_inside_the_process_profiles_request_scope(
        routes_env, alpha_is_the_process_profile, tree, monkeypatch):  # noqa: F811
    import api.routes as routes

    real, seen = routes._sync_routing_kwargs, {}

    def recording(*args, **kwargs):
        seen["routing"] = _thread_ctx_state()
        return real(*args, **kwargs)

    monkeypatch.setattr(routes, "_sync_routing_kwargs", recording)
    status, payload, record = routes_env("chat_sync", profile="alpha")
    assert status == 200, payload
    env, block = seen["routing"]
    assert block is True and env["HERMES_HOME"] == str(tree["alpha"]), "the routing caller lost its blocked scope"
    assert not record["call"]["block"], "the request scope did not restore its own state after the routing scope"


# ── A nested request scope never lifts an enclosing fallback block ────────────────────────────────────

def test_async_compression_job_keeps_the_process_profiles_own_fallback_key_while_another_worker_mirrors(
        routes_env, alpha_is_the_process_profile, tree, monkeypatch):  # noqa: F811
    """The real /compress/start job runs the handler inside alpha's background-worker scope (fallback blocked);
    the handler's request scope must keep that block, so ``key_env: CORP_KEY`` (unset for alpha) falls to
    alpha's own ``CUSTOM_CORP_API_KEY`` instead of the CORP_KEY a concurrent beta worker mirrored."""
    import api.routes as routes

    with (tree["alpha"] / ".env").open("a", encoding="utf-8") as fh:
        fh.write("CUSTOM_CORP_API_KEY=alpha-fallback-v\n")
    with (tree["beta"] / ".env").open("a", encoding="utf-8") as fh:
        fh.write("CORP_KEY=beta-worker-v\n")
    real_handler = routes._handle_session_compress
    entered, release = threading.Event(), threading.Event()
    failures: list = []
    seen: dict = {}

    def beta_worker():
        try:
            with profiles.profile_env_for_background_worker("beta", "concurrent worker", scope_skill_modules=False):
                entered.set()
                if not release.wait(15):
                    raise AssertionError("release barrier timed out")
        except BaseException as exc:  # noqa: BLE001 - reported on the test thread
            failures.append(exc)
            entered.set()

    def handler_once_beta_mirrors(handler, body):  # called by the real job inside its own worker scope
        seen["outer_block"] = _thread_ctx_state()[1]
        worker = threading.Thread(target=beta_worker, daemon=True)
        worker.start()
        try:
            if entered.wait(15) and not failures:
                seen["mirrored"] = os.environ.get("CORP_KEY")
            return real_handler(handler, body)
        finally:
            release.set()
            worker.join(15)
            seen["worker_done"] = not worker.is_alive()

    monkeypatch.setattr(routes, "_handle_session_compress", handler_once_beta_mirrors)
    status, job, record = routes_env("compress_job", profile="alpha")
    assert not failures, failures
    assert seen == {"outer_block": True, "mirrored": "beta-worker-v", "worker_done": True}, seen
    assert status == "done", job
    assert record["kwargs"]["api_key"] == "alpha-fallback-v", "the job used the concurrent worker's key"
    assert record["call"]["block"] is True, "the request scope lifted the job's fallback block"


@pytest.mark.parametrize("profile, include_root", [("alpha", False), ("default", True)])
def test_readonly_scope_opt_in_keeps_an_enclosing_block_and_restores_it(
        routes_env, tree, monkeypatch, profile, include_root):  # noqa: F811
    from api.config import _thread_ctx

    monkeypatch.setattr(_thread_ctx, "env", {"OUTER": "outer-v"}, raising=False)
    monkeypatch.setattr(_thread_ctx, "block_process_env_fallback", True, raising=False)
    with profiles.profile_env_for_thread_readonly(profile, "nested probe", include_root=include_root,
                                                  allow_process_env_fallback=True):
        env, block = _thread_ctx_state()
        assert block is True, "a nested opt-in lifted the enclosing block"
        assert env["HERMES_HOME"] == str(tree[profile])
        assert config_mod._thread_local_env_value("PROOF_LAUNCH_ONLY") == "", "os.environ was readable"
    assert _thread_ctx_state() == ({"OUTER": "outer-v"}, True)
    with pytest.raises(RuntimeError, match="nested raise"):
        with profiles.profile_env_for_thread_readonly(profile, "nested probe", include_root=include_root,
                                                      allow_process_env_fallback=True):
            raise RuntimeError("nested raise")
    assert _thread_ctx_state() == ({"OUTER": "outer-v"}, True)


# ── A named profile's request scope keeps the shared start-up values beneath its own ───────────────────

OPERATOR_CORP = "operator-export-v"


def _launch_with(monkeypatch, tree, startup_extra, *, strip_corp_from=("default", "alpha", "beta")):  # noqa: F811
    """Make *startup_extra* part of the start-up snapshot (and os.environ), with CORP_KEY removed from the
    named .env files; the root .env as startup first read it is re-recorded from the files as they are now."""
    for name in strip_corp_from:
        env_file = tree[name] / ".env"
        lines = env_file.read_text(encoding="utf-8").splitlines(keepends=True)
        env_file.write_text("".join(ln for ln in lines if not ln.startswith("CORP_KEY=")), encoding="utf-8")
    monkeypatch.setattr(paths, "STARTUP_ENV", types.MappingProxyType({**paths.STARTUP_ENV, **startup_extra}))
    for key, value in startup_extra.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(profiles, "_ROOT_ENV_LAUNCH_READINGS", {}, raising=False)
    assert not profiles._is_process_profile_home(tree["alpha"])


@pytest.mark.parametrize("handler_name", HANDLERS)
def test_named_profile_uses_an_operator_exported_custom_key_from_the_shared_launch_env(
        routes_env, tree, monkeypatch, handler_name):  # noqa: F811
    _launch_with(monkeypatch, tree, {"CORP_KEY": OPERATOR_CORP})
    status, payload, record = routes_env(handler_name, profile="alpha")
    assert status == 200, payload
    assert record["kwargs"]["api_key"] == OPERATOR_CORP, "the named profile lost the shared operator export"
    assert record["call"]["thread_corp"] == OPERATOR_CORP and record["call"]["block"], record["call"]
    if handler_name == "handoff":
        assert record.get("fallback") is False, payload


@pytest.mark.parametrize("handler_name", HANDLERS)
def test_named_profiles_own_value_wins_over_the_shared_launch_env(routes_env, tree, monkeypatch, handler_name):  # noqa: F811
    _launch_with(monkeypatch, tree, {"CORP_KEY": OPERATOR_CORP}, strip_corp_from=("default",))
    with (tree["alpha"] / ".env").open("a", encoding="utf-8") as fh:
        fh.write("CORP_KEY=alpha-own-corp-v\n")
    status, payload, record = routes_env(handler_name, profile="alpha")
    assert status == 200, payload
    assert record["kwargs"]["api_key"] == "alpha-own-corp-v"
    assert record["call"]["thread_corp"] == "alpha-own-corp-v" and record["call"]["block"]


@pytest.mark.parametrize("handler_name", HANDLERS)
def test_a_root_env_value_the_launcher_sourced_is_not_inherited_by_a_named_profile(
        routes_env, tree, monkeypatch, handler_name):  # noqa: F811
    # The launcher sourced the root .env, so CORP_KEY=root-corp-v is in the start-up snapshot too.
    _launch_with(monkeypatch, tree, {"CORP_KEY": "root-corp-v"}, strip_corp_from=())
    assert "CORP_KEY" not in profiles._shared_launch_env_split()[0], "the root .env value counted as shared"
    status, payload, record = routes_env(handler_name, profile="alpha")
    _assert_refused(handler_name, status, payload, record)


def test_readonly_scope_shared_launch_layer_is_the_filtered_split_beneath_the_profiles_own(
        routes_env, tree, prior_thread_env):  # noqa: F811
    shared = profiles._shared_launch_env_split()[0]
    assert shared["PROOF_LAUNCH_ONLY"] == "launch-v"
    assert "PROOF_ROOT_LAUNCHED" not in shared and "PROOF_ROOT_ONLY" not in shared, "root .env values counted as shared"
    expected = dict(shared)
    expected.update(_own_runtime_env(tree["alpha"]))
    expected["HERMES_HOME"] = str(tree["alpha"])
    with profiles.profile_env_for_thread_readonly("alpha", "shared probe", include_shared_launch_env=True):
        env, block = _thread_ctx_state()
        assert env == expected and block is True
        assert env["PROOF_OVERRIDDEN"] == "alpha-over-v", "the profile's own value must win"
        assert config_mod._thread_local_env_value("BETA_SAVED") == "", "the live process env was readable"
    assert _thread_ctx_state() == (prior_thread_env, False)
