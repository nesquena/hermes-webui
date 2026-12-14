"""#9125: under the Gateway backend, a conversation the in-process backend
created is read-only in the WebUI.

The WebUI sidecar records no source for its own conversations, so the
authoritative origin is the owning profile's ``state.db`` row -- the same fact
the Agent's Gateway admission checks (``gateway/session_api.py`` refuses a row
whose source is not ``api_server``).

These fixtures never start a Gateway and never write to a real state.db.
"""
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

import api.gateway_chat as gateway_chat
import api.helpers as helpers
import api.routes as routes


WEBUI_ORIGIN = "webui"
GATEWAY_ORIGIN = "api_server"


def _make_state_db(tmp_path: Path) -> Path:
    """Create an isolated profile home holding a minimal ``sessions`` table."""
    home = tmp_path / "hermes_home"
    home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(home / "state.db"))
    try:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)")
        conn.commit()
    finally:
        conn.close()
    return home


def _set_origin(home: Path, session_id: str, source: str) -> None:
    conn = sqlite3.connect(str(home / "state.db"))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO sessions (id, source) VALUES (?, ?)",
            (session_id, source),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def profile_home(tmp_path, monkeypatch):
    """Point every profile-home resolution at the isolated state.db."""
    home = _make_state_db(tmp_path)
    monkeypatch.setattr(
        "api.profiles.get_hermes_home_for_profile", lambda name=None: home,
    )
    monkeypatch.setattr("api.gateway_sessions.config_for_session", lambda session: {})
    return home


def _project(session_id: str, **extra) -> dict:
    return helpers.public_session_projection({
        "session_id": session_id,
        "profile": "default",
        **extra,
    })


# --------------------------------------------------------------------------
# The reported case: an in-process conversation under the Gateway backend.
# --------------------------------------------------------------------------

def test_gateway_mode_marks_in_process_conversation_read_only(profile_home, monkeypatch):
    _set_origin(profile_home, "sid-inprocess", WEBUI_ORIGIN)
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project("sid-inprocess")

    assert result.get("chat_read_only_reason"), (
        "an in-process conversation must explain its read-only state before sending"
    )
    assert "Gateway" in result["chat_read_only_reason"]
    # There is no client to continue this conversation in, so the composer
    # must not offer a "How to connect" link.
    assert not result.get("chat_read_only_can_connect")


def test_gateway_mode_keeps_gateway_created_conversation_writable(profile_home, monkeypatch):
    _set_origin(profile_home, "sid-gateway", GATEWAY_ORIGIN)
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project("sid-gateway")

    assert not result.get("chat_read_only_reason")


def test_native_bound_webui_origin_remains_writable(tmp_path, monkeypatch):
    """A real Agent native binding makes a webui-source row continuable.

    The source label alone predates the binding and must not override the
    Agent-owned identity. This control passes on frozen master, fails on the
    original #9125 head, and passes once the eligibility repair is present.
    """
    bindings = pytest.importorskip(
        "persistence.authority.bindings",
        reason="installed Agent has no native persistence binding layer",
    )
    identity = pytest.importorskip(
        "persistence.core.identity",
        reason="installed Agent has no native persistence identity layer",
    )
    assembly = pytest.importorskip(
        "persistence_assembly",
        reason="installed Agent has no native persistence assembly",
    )
    NewSessionBinding = bindings.NewSessionBinding
    SessionId = identity.SessionId
    open_persistence = assembly.open_persistence
    profile_scope = assembly.profile_scope

    home = tmp_path / "native_home"
    home.mkdir()
    sid = "native-bound-webui"
    route = f"agent:main:local:dm:{sid}"
    created_at = "2026-12-14T00:00:00+00:00"
    with open_persistence(profile_scope(home=home), eager=True) as store:
        epoch = store.runtime.begin_epoch(instance_id="issue9125-native-binding")
        binding = NewSessionBinding(
            profile_id="default",
            principal_id="uid:501",
            request_id="req-issue9125-native-binding",
            session_id=SessionId(sid),
            route=route,
            entry={
                "session_key": route,
                "session_id": sid,
                "created_at": created_at,
                "updated_at": created_at,
                "origin": {
                    "chat_id": sid,
                    "chat_type": "dm",
                    "user_id": "uid:501",
                    "platform": "local",
                },
            },
            policy={
                "source": WEBUI_ORIGIN,
                "model": "probe-model",
                "cwd": str(home),
                "request_json": "{}",
            },
            created_source=None,
        )
        stored = store.bindings.reserve(epoch=epoch, binding=binding, owner=None)
        assert stored.binding.session_id == sid
        assert store.sessions.get(sid).source == WEBUI_ORIGIN
        assert store.bindings.binding_marks(sid).policy is True

    monkeypatch.setattr(
        "api.profiles.get_hermes_home_for_profile", lambda name=None: home,
    )
    monkeypatch.setattr("api.gateway_sessions.config_for_session", lambda session: {})
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project(sid)

    assert not result.get("chat_read_only_reason")


def test_in_process_backend_keeps_in_process_conversation_writable(profile_home, monkeypatch):
    _set_origin(profile_home, "sid-inprocess", WEBUI_ORIGIN)
    monkeypatch.delenv("HERMES_WEBUI_CHAT_BACKEND", raising=False)

    result = _project("sid-inprocess")

    assert not result.get("chat_read_only_reason")


def test_unknown_origin_is_not_treated_as_in_process(profile_home, monkeypatch):
    # No state.db row at all: a brand-new conversation in Gateway mode has no
    # row until its first turn, so an unknown origin must stay writable.
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project("sid-unknown")

    assert not result.get("chat_read_only_reason")


def test_sidecar_webui_source_with_gateway_origin_stays_writable(profile_home, monkeypatch):
    # The sidecar says WebUI, the owning row says the Gateway owns it. The
    # authoritative row wins: no false read-only for a Gateway conversation.
    _set_origin(profile_home, "sid-mixed", GATEWAY_ORIGIN)
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project("sid-mixed", source_tag="webui", raw_source="webui")

    assert not result.get("chat_read_only_reason")


# --------------------------------------------------------------------------
# Forks: a fork the in-process backend created is equally uncontinuable.
# --------------------------------------------------------------------------

def test_gateway_mode_marks_in_process_fork_read_only(profile_home, monkeypatch):
    _set_origin(profile_home, "sid-fork", WEBUI_ORIGIN)
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project("sid-fork", session_source="fork")

    assert result.get("chat_read_only_reason")


def test_gateway_mode_keeps_gateway_fork_writable(profile_home, monkeypatch):
    _set_origin(profile_home, "sid-fork-ok", GATEWAY_ORIGIN)
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project("sid-fork-ok", session_source="fork")

    assert not result.get("chat_read_only_reason")


def test_unknown_origin_fork_stays_writable(profile_home, monkeypatch):
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project("sid-fork-unknown", session_source="fork")

    assert not result.get("chat_read_only_reason")


@pytest.mark.parametrize("bad_profile", [123, ["default"], {"name": "default"}, True])
def test_malformed_profile_never_raises(profile_home, monkeypatch, bad_profile):
    # A malformed sidecar can carry a non-string profile. Reading the owning
    # row must not be the reason a request 500s, and a malformed owner must
    # resolve exactly like an absent one (the root profile), never differently.
    _set_origin(profile_home, "sid-malformed", WEBUI_ORIGIN)
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    with_bad = _project("sid-malformed", profile=bad_profile)
    without = _project("sid-malformed", profile=None)

    assert with_bad.get("chat_read_only_reason") == without.get("chat_read_only_reason")


@pytest.mark.parametrize("isolated", [False, True], ids=["root", "isolated"])
@pytest.mark.parametrize("bad_profile", [123, ["default"], {"name": "default"}, True])
def test_malformed_profile_resolver_matches_absent(
    tmp_path, monkeypatch, isolated, bad_profile,
):
    """The shared resolver itself must accept malformed owners, not just callers."""
    from api import profiles

    monkeypatch.setattr(profiles, "_is_isolated_profile_mode", lambda: isolated)
    monkeypatch.setattr(profiles, "_INITIAL_HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(profiles, "_isolated_profile_name", lambda: "pinned")

    assert profiles._resolve_profile_home_for_name(bad_profile) == (
        profiles._resolve_profile_home_for_name(None)
    )


# --------------------------------------------------------------------------
# The write path refuses before the Agent's own 409.
# --------------------------------------------------------------------------

def test_chat_start_refuses_in_process_conversation_under_gateway(profile_home, monkeypatch):
    _set_origin(profile_home, "sid-inprocess", WEBUI_ORIGIN)
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")
    monkeypatch.setattr(routes, "_agent_runtime_barrier_response", lambda **kw: None)
    monkeypatch.setattr(routes, "_session_visible_to_active_profile", lambda *args: True)

    session = SimpleNamespace(
        session_id="sid-inprocess",
        profile="default",
        is_cli_session=False,
        read_only=False,
        source_tag=None,
        raw_source=None,
        session_source=None,
    )
    monkeypatch.setattr(routes, "get_session", lambda sid: session)
    monkeypatch.setattr(routes, "_resolve_cli_import_metadata", lambda sid: {})
    monkeypatch.setattr(routes, "_is_subagent_child_session_id", lambda sid: False)

    result = {}
    monkeypatch.setattr(
        routes, "j",
        lambda h, payload, **kw: result.update(payload=payload, **kw) or True,
    )
    routes._handle_chat_start(
        SimpleNamespace(), {"session_id": "sid-inprocess", "message": "ping"},
    )

    assert result.get("status") == 409
    assert result["payload"]["code"] == "gateway_external_session_read_only"


def test_read_only_reason_is_not_written_into_the_session_payload(profile_home, monkeypatch):
    _set_origin(profile_home, "sid-inprocess", WEBUI_ORIGIN)
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    session = {"session_id": "sid-inprocess", "profile": "default"}
    projected = helpers.public_session_projection(session)

    assert not session.get("chat_read_only_reason")
    assert projected["chat_read_only_reason"]


def test_in_process_origin_under_gateway_is_refused_by_the_write_path(profile_home, monkeypatch):
    # The same conversation under the in-process backend stays writable, so
    # the refusal is a property of the backend, not of the conversation.
    _set_origin(profile_home, "sid-inprocess", WEBUI_ORIGIN)
    monkeypatch.delenv("HERMES_WEBUI_CHAT_BACKEND", raising=False)
    assert not gateway_chat.gateway_session_chat_read_only_reason(
        {"session_id": "sid-inprocess", "profile": "default"},
        config_data={},
    )


def test_gateway_owned_source_is_never_read_only(profile_home, monkeypatch):
    # The Agent writes "api_server"; a conversation it owns is continuable.
    _set_origin(profile_home, "sid-api", "api_server")
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project("sid-api")

    assert not result.get("chat_read_only_reason")


def test_foreign_origin_is_not_read_only(profile_home, monkeypatch):
    # A messaging/CLI row is handled by the external-session path, never by
    # the in-process-origin rule.
    _set_origin(profile_home, "sid-cli", "cli")
    monkeypatch.setenv("HERMES_WEBUI_CHAT_BACKEND", "gateway")

    result = _project("sid-cli", source_tag="cli", raw_source="cli")

    assert result.get("chat_read_only_reason")
    assert "Continue in CLI." in result["chat_read_only_reason"]


# --------------------------------------------------------------------------
# The composer: read-only input, disabled send, and an explanation.
# --------------------------------------------------------------------------

def test_composer_is_read_only_and_explains_the_in_process_origin():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for frontend behavior test")
    ui = Path("static", "ui.js").read_text(encoding="utf-8")

    def function(name):
        start = re.search(rf"^(?:async )?function {name}\(", ui, re.M).start()
        end = re.search(r"^(?:async )?function \w+\(", ui[start + 1:], re.M)
        return ui[start:start + 1 + end.start()] if end else ui[start:]

    functions = "\n".join(function(name) for name in (
        "getComposerPrimaryAction", "updateSendBtn", "_applyBusyComposerPlaceholder",
    ))
    script = r"""
const assert=require('node:assert/strict');
const reason='Read-only in WebUI. This conversation was created before Gateway mode; start a new conversation to continue in Gateway mode.';
const S={session:{chat_read_only_reason:reason},busy:false,activeStreamId:null,pendingFiles:[]};
const attrs={'aria-describedby':'composerWorkspaceContext'};
const msg={value:'',dataset:{},disabled:false,readOnly:false,getAttribute:k=>attrs[k],setAttribute:(k,v)=>attrs[k]=v,removeAttribute:k=>delete attrs[k]};
const btn={dataset:{},style:{},classList:{toggle(){},remove(){},contains(){return true}},setAttribute(){}};
const notice={hidden:true};
let reasonText='';
const reasonNode={get textContent(){return reasonText},set textContent(v){reasonText=v}};
const help={hidden:true};
let _compressionPlaceholderSaved=null;
const assistantDisplayName=()=> 'Hermes';
const elements={msg,btnSend:btn,composerChatReadOnlyNotice:notice,composerChatReadOnlyReason:reasonNode,composerChatReadOnlyHelp:help};
const $=id=>elements[id];
const _composerHasContent=()=>!!msg.value;
const _getExplicitBusyCommandAction=()=>null;
const _setComposerPrimaryButtonIcon=()=>{};
const window={};
const requestAnimationFrame=fn=>fn();
""" + functions + r"""
updateSendBtn();
assert.equal(msg.readOnly,true);
assert.equal(btn.disabled,true);
assert.equal(notice.hidden,false);
assert.equal(reasonText,'This conversation was created before Gateway mode; start a new conversation to continue in Gateway mode.');
assert.equal(msg.placeholder,'Read-only in WebUI');
assert.equal(help.hidden,true);
assert.match(attrs['aria-describedby'],/composerChatReadOnlyReason/);
assert.equal(btn.title,reason);
console.log('ok');
"""
    result = subprocess.run([node, "-"], input=script, encoding="utf-8", capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"

