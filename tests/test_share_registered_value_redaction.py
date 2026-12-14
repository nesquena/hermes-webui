"""Public shares mask the Agent's registered exact secret values.

The Agent keeps runtime registries of exact secret values that have no fixed
shape: vault values (``browser_vault`` fills) and values applied from external
secret sources. Its ``redact_sensitive_text`` scrubs them before any pattern
pass. A public share reached them only through WebUI's redaction memo, and a
stored snapshot was served as written:

* a string memoized before a value was registered kept its memoized result, so
  a share built (or refreshed) afterwards published the value;
* a snapshot written before a value was registered served it on every
  anonymous read;
* a pattern pass that ran first could rewrite part of a registered value, so
  the exact value no longer matched and its remainder was published.

Shares now mask the registered values after the credential passes a share
already runs, never before them, so no pass loses the context it needs (a key
label, a URL's user). Where the original title or message text holds a value,
the order must not matter: the same passes over the original with its values
masked first must give the same text, which depends on no piece of a value.
Otherwise (a pass changed part of a value, a memo predates a registration, a
marker stands where a value was) the whole title or message text is withheld
behind the marker (fail closed). A read masks the whole stored title and the whole
text of each message, embedded images included: a registered value inside
image data is masked there too, which only breaks that image. When no
registered value occurs, a share publishes exactly what it did before.
Roles, part types and other schema fields are never scrubbed, so a short
registered value such as "user" or "text" cannot break a share. In prose such
a value is masked like any other registered value, as the Agent does. In-app
API responses are unchanged by this.

All values are synthetic.
"""
import base64
import contextlib
import io
import json
import sys
import types
import urllib.parse
from collections import OrderedDict
from unittest import mock

import pytest

from api import helpers

_VAULT_VALUE = "DUMMYVAULTzq81Kx7pLm"
_SOURCE_VALUE = "DUMMYSRCval9Kq2Wm4Zt"
_VAULT_MASK = "«redacted-vault-secret»"
_SOURCE_MASK = "«redacted:secret-source»"
SID = "s_share_registered_values"


class _FakeHandler:
    """Minimal BaseHTTPRequestHandler stand-in for ``handle_post``/``handle_get``."""

    def __init__(self, body_bytes: bytes = b""):
        self.status = None
        self.sent_headers = []
        self.body = bytearray()
        self.wfile = self
        self.rfile = io.BytesIO(body_bytes)
        self.headers = {"Content-Length": str(len(body_bytes))}
        self.request = None
        self.client_address = ("127.0.0.1", 12345)

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent_headers.append((name, value))

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)

    def json_body(self):
        return json.loads(bytes(self.body).decode("utf-8"))


def _clear_memos():
    helpers._redact_fn_lru.cache_clear()
    helpers._might_contain_sensitive_text_lru.cache_clear()


@pytest.fixture(autouse=True)
def _isolate_memos():
    _clear_memos()
    yield
    _clear_memos()


@pytest.fixture(params=[True, False], ids=["redaction-on", "redaction-off"])
def redaction_setting(request, monkeypatch):
    """``api_redact_enabled`` as the given value; a public share must not depend on it."""
    import api.config as config

    real = config.load_settings
    monkeypatch.setattr(
        config, "load_settings", lambda *a, **k: {**real(*a, **k), "api_redact_enabled": request.param}
    )
    return request.param


@pytest.fixture
def vault():
    """The Agent's vault-value registry for the current profile, emptied before and after."""
    redact = pytest.importorskip("agent.redact", reason="hermes-agent not installed")
    needed = ("register_vault_redaction_value", "clear_vault_redaction_values", "redact_registered_vault_values")
    if not all(hasattr(redact, name) for name in needed):
        pytest.skip("installed agent.redact has no vault value registry")
    redact.clear_vault_redaction_values()
    yield redact
    redact.clear_vault_redaction_values()


@pytest.fixture
def secret_sources():
    """``publish(values)`` for the current profile's secret-source registry, emptied before and after."""
    sources = pytest.importorskip("agent.redact_secret_sources", reason="Agent has no secret-source registry")
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    sources.publish_secret_source_values(home, {})
    yield lambda values: sources.publish_secret_source_values(home, values)
    sources.publish_secret_source_values(home, {})


@pytest.fixture(params=["vault", "secret-source"])
def registry(request):
    """``(register, mask)`` for one of the Agent's two exact-value registries."""
    if request.param == "vault":
        return request.getfixturevalue("vault").register_vault_redaction_value, _VAULT_MASK
    publish = request.getfixturevalue("secret_sources")
    return (lambda value: publish({"DB_PASSWORD": value})), _SOURCE_MASK


_OWNER = "dummyshareowner"  # a named profile only these tests use


@contextlib.contextmanager
def _as_home(home):
    """Run the block with the Agent's per-profile registries read for ``home``."""
    constants = pytest.importorskip("hermes_constants", reason="hermes-agent not installed")
    token = constants.set_hermes_home_override(str(home))
    try:
        yield
    finally:
        constants.reset_hermes_home_override(token)


@pytest.fixture
def owner_home():
    """The home of the named profile ``_OWNER``; the process's home stays the default profile's."""
    import shutil

    from api import profiles

    named = profiles._DEFAULT_HERMES_HOME / "profiles" / _OWNER
    created = not named.exists()
    named.mkdir(parents=True, exist_ok=True)
    (named / "config.yaml").touch()
    try:
        home = profiles.get_hermes_home_for_profile(_OWNER)
        assert str(home) != str(profiles.get_hermes_home_for_profile("default")), "precondition: two homes"
        yield home
    finally:
        if created:
            shutil.rmtree(named, ignore_errors=True)


@pytest.fixture
def owner_vault(vault, owner_home):
    """``register(value)`` into ``_OWNER``'s vault registry, emptied before and after."""
    with _as_home(owner_home):
        vault.clear_vault_redaction_values()

    def register(value):
        with _as_home(owner_home):
            vault.register_vault_redaction_value(value)

    yield register
    with _as_home(owner_home):
        vault.clear_vault_redaction_values()


@pytest.fixture(params=["vault", "secret-source"])
def owner_registry(request, owner_home):
    """``(register, mask)`` for one of ``_OWNER``'s registries; the process's registries stay empty."""
    if request.param == "vault":
        return request.getfixturevalue("owner_vault"), _VAULT_MASK
    request.getfixturevalue("secret_sources")
    sources = sys.modules["agent.redact_secret_sources"]
    published = {}

    def register(value):
        published[f"DB_PASSWORD_{len(published)}"] = value
        sources.publish_secret_source_values(owner_home, dict(published))

    request.addfinalizer(lambda: sources.publish_secret_source_values(owner_home, {}))
    return register, _SOURCE_MASK


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Sessions and share snapshots inside tmp_path."""
    import api.models as models
    import api.routes as routes
    import api.shares as shares

    sessions = OrderedDict()
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSIONS", sessions)
    monkeypatch.setattr(routes, "SESSIONS", sessions)
    monkeypatch.setattr(shares, "SHARES_DIR", tmp_path / "shares")
    yield tmp_path


def _save_session(title, messages, profile=None):
    from api import models

    session = models.Session(session_id=SID, title=title, profile=profile)
    session.messages = messages
    session.save(touch_updated_at=False)
    models.SESSIONS.clear()
    return session


def _post(path, body):
    from api.routes import handle_post

    handler = _FakeHandler(json.dumps(body).encode())
    handle_post(handler, urllib.parse.urlparse(path))
    return handler.status, handler.json_body()


def _get(path):
    from api.routes import handle_get

    handler = _FakeHandler()
    handle_get(handler, urllib.parse.urlparse(path))
    return handler.status, handler.json_body()


def _get_raw(path):
    from api.routes import handle_get

    handler = _FakeHandler()
    handle_get(handler, urllib.parse.urlparse(path))
    return handler.status, bytes(handler.body).decode("utf-8")


@contextlib.contextmanager
def _request_profile(name):
    """A request sent with ``name`` as its active profile (the hermes_profile cookie)."""
    from api import profiles

    profiles.set_request_profile(name)
    try:
        yield
    finally:
        profiles.clear_request_profile()


def _publish():
    status, reply = _post("/api/share/create", {"session_id": SID})
    assert status == 200, reply
    return reply["share"]["token"]


def _public_read(token):
    """What an anonymous visitor of the link gets."""
    status, reply = _get(f"/api/share/{token}")
    assert status == 200, reply
    return reply["share"]


def _snapshot(title, messages):
    from api import shares

    return shares.build_share_snapshot(types.SimpleNamespace(session_id=SID, title=title, messages=messages))


def _texts(share):
    return [share["title"]] + [m["content"] for m in share["messages"]]


# ── Building a share ────────────────────────────────────────────────────────


def test_new_share_masks_values_registered_after_the_memo(vault, secret_sources, redaction_setting):
    """A share refreshed after a registration masks the values, whatever ``api_redact_enabled`` says."""
    text = f"the field now holds {_VAULT_VALUE} and the job printed {_SOURCE_VALUE}"
    assert helpers._might_contain_sensitive_text(text) is False, "probe must carry no WebUI marker"
    title = f"Run {_VAULT_VALUE}"
    messages = [{"role": "user", "content": text}, {"role": "assistant", "content": [{"type": "text", "text": text}]}]

    # Before the registration nothing masks the values, and the results are memoized.
    assert _texts(_snapshot(title, messages)) == [title, text, text]
    assert helpers._redact_fn_lru.cache_info().currsize > 0

    vault.register_vault_redaction_value(_VAULT_VALUE)
    secret_sources({"DB_PASSWORD": _SOURCE_VALUE})

    masked = text.replace(_VAULT_VALUE, _VAULT_MASK).replace(_SOURCE_VALUE, _SOURCE_MASK)
    snapshot = _snapshot(title, messages)
    assert _texts(snapshot) == [f"Run {_VAULT_MASK}", masked, masked]
    assert [m["role"] for m in snapshot["messages"]] == ["user", "assistant"]


def test_a_value_a_memoized_pattern_pass_changed_in_part_withholds_the_text(vault, redaction_setting):
    """A pattern that already masked part of a registered value leaves the rest unknown: the text is withheld."""
    outer = "DUMMYprefix ghp_" + "A" * 40 + " DUMMYsuffix"
    marked = "see https://example.invalid/ then " + outer
    messages = [{"role": "user", "content": marked}, {"role": "assistant", "content": "ok"}]

    # In-app view and a first share before the registration: the token inside is
    # masked by a pattern and that partly masked text is memoized.
    partly = helpers._redact_text(marked, _enabled=True)
    assert "ghp_" + "A" * 40 not in partly and "DUMMYprefix" in partly
    assert _texts(_snapshot(marked, messages))[:2] == [partly, partly]

    vault.register_vault_redaction_value(outer)
    assert helpers._redact_fn_cached(marked) == partly, "precondition: the memo predates the registration"

    snapshot = _snapshot(marked, messages)
    assert _texts(snapshot) == [_VAULT_MASK, _VAULT_MASK, "ok"]
    assert all("DUMMYprefix" not in t and "DUMMYsuffix" not in t for t in _texts(snapshot))


def test_new_share_masks_a_value_split_across_text_parts(vault):
    """The text parts of one message are joined before publishing; the joined text is scrubbed too."""
    head, tail = _VAULT_VALUE[:10], _VAULT_VALUE[10:]
    messages = [{"role": "user", "content": [{"type": "text", "text": head}, {"type": "text", "text": tail}]}]
    assert _texts(_snapshot("t", messages))[1] == _VAULT_VALUE  # memoized before the registration

    vault.register_vault_redaction_value(_VAULT_VALUE)
    assert _texts(_snapshot("t", messages))[1] == _VAULT_MASK


def test_new_share_masks_a_registered_value_split_across_text_parts(registry, redaction_setting):
    """A value split across text parts is masked: whole on the joined text, or, where the walk's pattern
    pass masked part of it in one part, by withholding the message."""
    register, mask = registry
    outer = "DUMMYprefix ghp_" + "A" * 40 + " DUMMYsuffix"
    register(outer)
    split = [{"type": "text", "text": "DUMMYprefix "}, {"type": "text", "text": "ghp_" + "A" * 40 + " DUMMYsuffix"}]
    mixed = [
        {"type": "text", "text": "Hello "},
        {"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}},
        {"type": "text", "text": "world"},
    ]
    snapshot = _snapshot("t", [{"role": "user", "content": split}, {"role": "user", "content": mixed}])
    assert snapshot["messages"] == [{"role": "user", "content": mask}, {"role": "user", "content": "Hello world"}]


def test_exact_values_run_in_the_agents_order(vault, secret_sources):
    """Vault values first, then secret-source values, as ``redact_sensitive_text`` does."""
    outer = "DUMMYVAULTouter" + _SOURCE_VALUE + "tail"
    vault.register_vault_redaction_value(outer)
    secret_sources({"DB_PASSWORD": _SOURCE_VALUE})
    text = f"the field now holds {outer} ok"
    expected = vault.redact_sensitive_text(text, force=True)
    assert expected == f"the field now holds {_VAULT_MASK} ok"
    assert _texts(_snapshot("t", [{"role": "user", "content": text}]))[1] == expected


def test_new_share_masks_a_registered_fallback_title(registry, redaction_setting):
    """The fallback title is masked when the build writes it, not only when a share is read."""
    register, mask = registry
    messages = [{"role": "user", "content": "DUMMYhello"}]
    assert _snapshot("", messages)["title"] == "Untitled"  # memoized before the registration

    register("Untitled")
    assert _snapshot("", messages)["title"] == mask
    assert _snapshot(None, messages)["title"] == mask


def test_new_share_without_registered_values_keeps_text_parts_as_they_are(vault, redaction_setting, monkeypatch):
    """With nothing registered, a message's text parts are walked one by one, as without the scrub."""
    from api import shares

    head = "DUMMYprefix ghp_" + "A" * 36
    messages = [{"role": "user", "content": [{"type": "text", "text": head}, {"type": "text", "text": "DUMMYTAIL"}]}]
    if hasattr(shares, "_bind_exact_value_scrubbers"):
        assert shares._EXACT_VALUE_SCRUBBERS, "precondition: the scrubbers are bound"
    published = _snapshot("t", messages)
    if redaction_setting:  # the walker masks the token in the first part alone
        assert published["messages"][0]["content"] == helpers._redact_text(head, _enabled=True) + "DUMMYTAIL"

    monkeypatch.setattr(shares, "_EXACT_VALUE_SCRUBBERS", (), raising=False)
    assert published == _snapshot("t", messages)


# ── Serving a stored share ──────────────────────────────────────────────────


def test_stored_share_read_masks_values_registered_after_publishing(state, vault, secret_sources, redaction_setting):
    from api import shares

    text = f"the field now holds {_VAULT_VALUE} and the job printed {_SOURCE_VALUE}"
    _save_session(f"Run {_VAULT_VALUE}", [
        {"role": "user", "content": text, "timestamp": 100},
        {"role": "assistant", "content": "done", "timestamp": 101},
    ])
    token = _publish()
    assert _texts(_public_read(token)) == [f"Run {_VAULT_VALUE}", text, "done"]
    stored = (shares.SHARES_DIR / f"{token}.json").read_bytes()

    vault.register_vault_redaction_value(_VAULT_VALUE)
    secret_sources({"DB_PASSWORD": _SOURCE_VALUE})

    masked = text.replace(_VAULT_VALUE, _VAULT_MASK).replace(_SOURCE_VALUE, _SOURCE_MASK)
    share = _public_read(token)
    assert _texts(share) == [f"Run {_VAULT_MASK}", masked, "done"]
    assert [(m["role"], m["timestamp"]) for m in share["messages"]] == [("user", 100), ("assistant", 101)]
    assert share["message_count"] == 2
    assert shares.load_share(token)["messages"] == share["messages"]
    # Served masked; the snapshot on disk is not rewritten by a read.
    assert (shares.SHARES_DIR / f"{token}.json").read_bytes() == stored


def _png_bytes():
    return b"\x89PNG\r\n\x1a\n" + bytes(range(256))


def _embed_tag(payload, alt="pic.png"):
    """The tag _embed_share_media writes for a PNG."""
    return f'<img src="data:image/png;base64,{payload}" class="msg-media-img" alt="{alt}" loading="lazy">'


def _built_share_with_image(state, prose):
    """A snapshot the build wrote with ``pic.png`` embedded from the workspace: ``(token, content, b64)``."""
    from api import shares

    workspace = state / "ws"
    workspace.mkdir()
    (workspace / "pic.png").write_bytes(_png_bytes())
    b64 = base64.b64encode(_png_bytes()).decode()
    snapshot = shares.build_share_snapshot(types.SimpleNamespace(
        session_id=SID, title="Pic", messages=[{"role": "assistant", "content": prose}], workspace=str(workspace),
    ))
    content = snapshot["messages"][0]["content"]
    assert _embed_tag(b64) in content, "precondition: the build embedded the file"
    _save_session("Pic", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}])
    return shares.write_share_snapshot(snapshot, source_session_id=SID)["share_token"], content, b64


def test_stored_share_read_keeps_a_genuine_embedded_image(state, vault):
    """An image the build embedded is served as written when no registered value occurs in it."""
    token, content, b64 = _built_share_with_image(state, f"look MEDIA:pic.png and {_VAULT_VALUE}")
    vault.register_vault_redaction_value(_VAULT_VALUE)
    vault.register_vault_redaction_value("DUMMYnotinimage")
    assert "DUMMYnotinimage" not in content and _VAULT_VALUE not in b64

    served = _public_read(token)["messages"][0]["content"]
    assert served == content.replace(_VAULT_VALUE, _VAULT_MASK)
    assert _embed_tag(b64) in served


def test_stored_share_read_masks_a_registered_value_inside_image_data(state, registry):
    """A registered value inside an embedded image's data is masked too; only that image breaks."""
    from api import shares

    register, mask = registry
    token, content, b64 = _built_share_with_image(state, "look MEDIA:pic.png here")
    chunk = b64[24:36]
    assert content.count(chunk) == 1, "precondition: the value occurs in the image data only"
    register(chunk)

    share = _public_read(token)
    assert share["messages"][0]["content"] == content.replace(chunk, mask)
    assert shares.load_share(token)["messages"] == share["messages"]


@pytest.mark.parametrize("complete", [True, False], ids=["complete-tag", "unfinished-tag"])
def test_stored_share_read_masks_a_hand_written_embed_tag(state, registry, complete):
    """Text shaped like the embed tag, with a PNG signature in its data, is scrubbed like any text."""
    from api import shares

    register, mask = registry
    value = "DUMMYTOKEN12"
    tag = _embed_tag("iVBORw0KGgoA" + value)
    text = tag if complete else tag.split("pic.png")[0]
    _save_session("Tag", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}])
    token = shares.write_share_snapshot(
        {"title": "Tag", "messages": [{"role": "assistant", "content": text}], "message_count": 1},
        source_session_id=SID,
    )["share_token"]
    register(value)

    assert _public_read(token)["messages"][0]["content"] == text.replace(value, mask)


@pytest.mark.parametrize("where", ["prose-into-tag", "image-data-into-tag"])
def test_stored_share_read_masks_a_value_across_an_embed_tag_boundary(state, registry, where):
    """A registered value that starts in prose or image data and ends in the tag around it is masked."""
    register, mask = registry
    token, content, b64 = _built_share_with_image(state, "DUMMYprefixMEDIA:pic.png")
    value = 'DUMMYprefix<img src="data:' if where == "prose-into-tag" else b64[-8:] + '" class="msg'
    assert content.count(value) == 1, "precondition: the build wrote the value across the tag boundary"
    register(value)

    assert _public_read(token)["messages"][0]["content"] == content.replace(value, mask)


@pytest.mark.parametrize("where", ["prose-into-tag", "image-data-into-tag"])
def test_new_share_masks_a_value_across_the_embed_tag_it_generates(state, registry, redaction_setting, where):
    """A value registered before the build that spans the generated embed tag is masked in the build too."""
    from api import shares

    register, mask = registry
    workspace = state / "ws"
    workspace.mkdir()
    (workspace / "pic.png").write_bytes(_png_bytes())
    b64 = base64.b64encode(_png_bytes()).decode()
    expected = "DUMMYprefix" + _embed_tag(b64)
    value = 'DUMMYprefix<img src="data:' if where == "prose-into-tag" else b64[-8:] + '" class="msg'
    assert expected.count(value) == 1
    register(value)

    snapshot = shares.build_share_snapshot(types.SimpleNamespace(
        session_id=SID, title="Pic", messages=[{"role": "assistant", "content": "DUMMYprefixMEDIA:pic.png"}],
        workspace=str(workspace),
    ))
    assert snapshot["messages"][0]["content"] == expected.replace(value, mask)


def test_new_share_masks_a_value_across_a_redacted_path_in_the_title(state, registry, redaction_setting):
    """A value spanning the title text and the path marker the build writes is masked in the build."""
    from api import shares

    register, mask = registry
    workspace = state / "ws"
    workspace.mkdir()
    value = "DUMMYrun [redacted"
    register(value)

    snapshot = shares.build_share_snapshot(types.SimpleNamespace(
        session_id=SID, title=f"DUMMYrun {workspace}", messages=[{"role": "user", "content": "hi"}],
        workspace=str(workspace),
    ))
    assert snapshot["title"] == f"{mask}-path]"


@pytest.mark.parametrize("prefix", ["X", "_", "meta"])
def test_stored_share_read_masks_data_uri_lookalikes(state, registry, prefix):
    """Prose that looks like image data is scrubbed on read, in the title and in messages."""
    register, mask = registry
    text = f"{prefix}data:image/png;base64,{_VAULT_VALUE}"
    _save_session(text, [
        {"role": "user", "content": text, "timestamp": 100},
        {"role": "assistant", "content": "ok", "timestamp": 101},
    ])
    token = _publish()
    assert _texts(_public_read(token)) == [text, text, "ok"], "precondition: the build keeps the text"

    register(_VAULT_VALUE)

    masked = f"{prefix}data:image/png;base64,{mask}"
    assert _texts(_public_read(token)) == [masked, masked, "ok"]


# ── Short registered values never rewrite the schema ────────────────────────

_SCHEMA_WORDS = ("user", "assistant", "text", "type", "role", "content")


def test_short_registered_values_leave_roles_and_types_intact(state, vault, redaction_setting):
    """Registering ordinary words that equal schema values keeps the share valid.

    The words are masked where they occur in prose, exactly as the Agent masks
    a registered value anywhere in a tool result: a registered value has no
    minimum length. Roles, part types and timestamps stay as they are.
    """
    for word in _SCHEMA_WORDS:
        vault.register_vault_redaction_value(word)
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "hello there"}], "timestamp": 100},
        {"role": "assistant", "content": "the user said some text", "timestamp": 101},
    ]

    snapshot = _snapshot("Hello", messages)
    assert snapshot["messages"] == [
        {"role": "user", "content": "hello there", "timestamp": 100},
        {"role": "assistant", "content": f"the {_VAULT_MASK} said some {_VAULT_MASK}", "timestamp": 101},
    ]
    assert snapshot["title"] == "Hello" and snapshot["message_count"] == 2

    _save_session("Hello", messages)
    token = _publish()
    share = _public_read(token)
    assert share["messages"] == snapshot["messages"]
    assert share["title"] == "Hello" and share["message_count"] == 2


@pytest.fixture
def plugin_pattern(vault):
    """A plugin redaction pattern: the generic walker then sends every string through the Agent."""
    if not all(hasattr(vault, n) for n in ("register_redaction_patterns", "_reset_plugin_redaction_patterns")):
        pytest.skip("installed agent.redact has no plugin redaction patterns")
    vault._reset_plugin_redaction_patterns()
    _clear_memos()
    vault.register_redaction_patterns([r"dummyplugin_[a-z0-9]{24}"], source="plugin:share-test")
    yield
    vault._reset_plugin_redaction_patterns()
    _clear_memos()


def test_share_keeps_roles_and_types_the_walker_masked(state, vault, plugin_pattern, redaction_setting):
    """The share takes roles, part types and timestamps from the source message.

    With a plugin pattern registered, redact_session_data sends roles and part
    types through the Agent, which masks a registered "user" or "text". The
    in-app response keeps that behaviour; a share must still build and read.
    """
    for word in ("user", "text"):
        vault.register_vault_redaction_value(word)
    image = {"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}}
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "hello"}], "timestamp": 100},
        {"role": "assistant", "content": "the user said hi", "timestamp": 101},
        # Nothing registered occurs: the parts are walked as they are.
        {"role": "user", "content": [{"type": "text", "text": "hel"}, image, {"type": "text", "text": "lo"}]},
        # A registered word occurs: the text parts are scrubbed joined.
        {"role": "user", "content": [{"type": "text", "text": "the "}, image, {"type": "text", "text": "user said"}]},
    ]
    if redaction_setting:
        walked = helpers.redact_session_data({"messages": messages})["messages"]
        assert walked[0]["role"] == _VAULT_MASK, "precondition: the walker masks the role here"
        assert walked[2]["content"][0]["type"] == _VAULT_MASK, "precondition: and the part type"

    expected = [
        {"role": "user", "content": "hello", "timestamp": 100},
        {"role": "assistant", "content": f"the {_VAULT_MASK} said hi", "timestamp": 101},
        {"role": "user", "content": "hello"},
        {"role": "user", "content": f"the {_VAULT_MASK} said"},
    ]
    assert _snapshot("Hello", messages)["messages"] == expected
    _save_session("Hello", messages)
    share = _public_read(_publish())
    assert share["messages"] == expected and share["message_count"] == 4


def test_in_app_session_response_does_not_use_the_share_scrub(state, vault, monkeypatch):
    """The in-app session JSON keeps master's behaviour: the share-only scrub never runs there."""
    from api import shares

    calls = []
    monkeypatch.setattr(shares, "_EXACT_VALUE_SCRUBBERS", (lambda t: calls.append(t) or t,), raising=False)
    for word in _SCHEMA_WORDS:
        vault.register_vault_redaction_value(word)
    _save_session("Hello", [
        {"role": "user", "content": [{"type": "text", "text": "hello"}], "timestamp": 100},
        {"role": "assistant", "content": "world", "timestamp": 101},
    ])

    status, reply = _get(f"/api/session?session_id={SID}&messages=1&resolve_model=0")
    assert status == 200, reply
    messages = reply["session"]["messages"]
    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", [{"type": "text", "text": "hello"}]),
        ("assistant", "world"),
    ]
    assert calls == []


# ── Agents without the scrubbers ────────────────────────────────────────────


def test_agent_without_the_scrubbers_binds_none():
    from api import shares

    no_scrubbers = {"agent.redact": types.ModuleType("agent.redact"), "agent.redact_secret_sources": None}
    with mock.patch.dict(sys.modules, no_scrubbers):
        assert shares._bind_exact_value_scrubbers() == ()


def test_agent_with_only_the_vault_scrubber_binds_it_alone(monkeypatch):
    from api import shares

    redact = types.ModuleType("agent.redact")
    redact.redact_registered_vault_values = lambda text: text.replace("DUMMYONLY", "[v]")
    with mock.patch.dict(sys.modules, {"agent.redact": redact, "agent.redact_secret_sources": None}):
        scrubbers = shares._bind_exact_value_scrubbers()
    assert scrubbers == (redact.redact_registered_vault_values,)
    monkeypatch.setattr(shares, "_EXACT_VALUE_SCRUBBERS", scrubbers)
    assert _texts(_snapshot("DUMMYONLY", [{"role": "user", "content": "plain DUMMYONLY words"}])) == [
        "[v]", "plain [v] words",
    ]


def test_share_builds_and_reads_without_the_scrubbers(state, monkeypatch, redaction_setting):
    """An Agent that has neither scrubber: the share works and reads as before."""
    from api import shares

    monkeypatch.setattr(shares, "_EXACT_VALUE_SCRUBBERS", (), raising=False)
    text = f"the field now holds {_VAULT_VALUE} ok"
    marked = "see https://example.invalid/ then ghp_" + "A" * 40
    _save_session("Plain title", [
        {"role": "user", "content": [{"type": "text", "text": text}], "timestamp": 100},
        {"role": "assistant", "content": marked, "timestamp": 101},
    ])
    token = _publish()
    share = _public_read(token)
    assert share["title"] == "Plain title"
    assert share["messages"] == [
        {"role": "user", "content": text, "timestamp": 100},
        {"role": "assistant", "content": helpers._redact_fn_uncached(marked), "timestamp": 101},
    ]
    assert "ghp_" + "A" * 40 not in json.dumps(share)


# ── The owner's profile ─────────────────────────────────────────────────────
# The Agent keeps registered values per profile home. A share is masked with
# the registries of the profile that owns the conversation, at build and on
# every anonymous read, whatever profile the process's HERMES_HOME names (here
# the default profile's, as the test process sets it).

_OWNER_TEXT = f"the field now holds {_VAULT_VALUE} ok"
_OTHER_VALUE = "DUMMYOTHERprof5Rt8Wq"


def test_named_owner_share_is_masked_with_the_owners_registry(state, owner_registry, redaction_setting):
    """A named profile's value never reaches its share, built or read anonymously."""
    from api import shares

    register, mask = owner_registry
    register(_VAULT_VALUE)
    assert helpers._redact_fn_uncached(_OWNER_TEXT) == _OWNER_TEXT, "precondition: not in the process's registries"
    _save_session(f"Run {_VAULT_VALUE}", [
        {"role": "user", "content": _OWNER_TEXT, "timestamp": 100},
        {"role": "assistant", "content": "done", "timestamp": 101},
    ], profile=_OWNER)
    with _request_profile(_OWNER):
        token = _publish()
    stored = (shares.SHARES_DIR / f"{token}.json").read_text("utf-8")
    share = _public_read(token)  # anonymous: no request profile
    assert _texts(share) == [f"Run {mask}", _OWNER_TEXT.replace(_VAULT_VALUE, mask), "done"]
    assert shares.load_share(token) == share
    assert _VAULT_VALUE not in stored
    assert _VAULT_VALUE not in json.dumps(share, ensure_ascii=False)


def test_named_owner_from_the_request_profile_is_masked_with_its_registry(state, owner_vault):
    """A session that records no profile belongs to the request's profile; its read binds that owner again."""
    from api import shares

    owner_vault(_VAULT_VALUE)
    session = types.SimpleNamespace(
        session_id=SID, title="Work chat", messages=[{"role": "assistant", "content": _OWNER_TEXT}],
    )
    with _request_profile(_OWNER):
        snapshot = shares.build_share_snapshot(session)
    public = shares._public_share_payload(snapshot)  # an anonymous read: no request profile
    masked = _OWNER_TEXT.replace(_VAULT_VALUE, _VAULT_MASK)
    assert snapshot["messages"][0]["content"] == masked
    assert public["messages"][0]["content"] == masked
    assert snapshot.get("owner_profile") == _OWNER


def test_default_owner_share_is_masked_with_the_default_registry(state, vault, owner_vault, redaction_setting):
    """A default-profile share masks the default profile's values as before, and no other profile's."""
    from api import shares

    vault.register_vault_redaction_value(_VAULT_VALUE)
    owner_vault(_OTHER_VALUE)
    text = f"{_OWNER_TEXT} and {_OTHER_VALUE}"
    _save_session("Default chat", [{"role": "user", "content": text, "timestamp": 100}])
    token = _publish()
    expected = text.replace(_VAULT_VALUE, _VAULT_MASK)
    stored = json.loads((shares.SHARES_DIR / f"{token}.json").read_text("utf-8"))
    assert stored["messages"][0]["content"] == expected
    assert _public_read(token)["messages"][0]["content"] == expected


def test_a_value_inside_the_marker_is_masked_once(state, vault, redaction_setting):
    """With "secret" registered, the vault marker that holds it is never masked again, at build or on a read."""
    from api import shares

    vault.register_vault_redaction_value("secret")
    _save_session("t", [{"role": "assistant", "content": "here is secret", "timestamp": 100}])
    token = _publish()
    expected = "here is " + _VAULT_MASK  # what master publishes: one marker
    stored = json.loads((shares.SHARES_DIR / f"{token}.json").read_text("utf-8"))
    assert stored["messages"][0]["content"] == expected
    reads = [_public_read(token)["messages"][0]["content"] for _ in range(3)]
    assert reads == [expected] * 3
    # A read fed back as the stored snapshot changes nothing either.
    payload = stored
    for _ in range(3):
        payload = {**stored, **shares._public_share_payload(payload)}
        assert payload["messages"][0]["content"] == expected


def test_the_owner_profile_is_never_published(state, owner_home):
    """The snapshot records its owner for reads; the public JSON and the share page never carry it."""
    from api import shares

    _save_session("Owned chat", [{"role": "user", "content": "plain words", "timestamp": 100}], profile=_OWNER)
    with _request_profile(_OWNER):
        token = _publish()
    stored = json.loads((shares.SHARES_DIR / f"{token}.json").read_text("utf-8"))
    assert stored["owner_profile"] == _OWNER, "internal metadata a read needs"
    status, body = _get_raw(f"/api/share/{token}")
    assert status == 200
    assert "owner_profile" not in body and _OWNER not in body
    assert "owner_profile" not in shares.load_share(token)
    status, page = _get_raw(f"/share/{token}")
    assert status == 200
    assert "owner_profile" not in page and _OWNER not in page


@pytest.mark.parametrize("profile", ["../escape", "Not a profile", 7], ids=["traversal", "not-a-name", "not-a-string"])
def test_unresolved_owner_refuses_to_build(state, profile):
    from api import shares

    session = types.SimpleNamespace(
        session_id=SID, title="t", messages=[{"role": "user", "content": "plain words"}], profile=profile,
    )
    with pytest.raises(shares.ShareOwnerUnresolved) as excinfo:
        shares.build_share_snapshot(session)
    assert str(excinfo.value) == shares.SHARE_OWNER_UNRESOLVED_MESSAGE
    assert isinstance(excinfo.value, ValueError), "the create route answers a ValueError with 400"


def test_unresolved_owner_refuses_the_share_create_route(state, monkeypatch):
    from api import profiles, shares

    _save_session("t", [{"role": "user", "content": "plain words", "timestamp": 100}])
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "../escape")
    status, reply = _post("/api/share/create", {"session_id": SID})
    assert status == 400
    assert shares.SHARE_OWNER_UNRESOLVED_MESSAGE in json.dumps(reply)
    assert not shares.SHARES_DIR.exists() or not any(shares.SHARES_DIR.iterdir())


def test_legacy_snapshot_without_an_owner_reads_with_the_process_registries(state, vault, owner_vault):
    """Pinned: a snapshot from before owners were recorded keeps the process-home pass on reads.

    It names no owner, so a value registered only for a named profile is not
    masked on its read (it never was).
    """
    from api import shares

    text = f"{_OWNER_TEXT} and {_OTHER_VALUE}"
    _save_session("Legacy chat", [{"role": "user", "content": text, "timestamp": 100}])
    token = _publish()
    path = shares.SHARES_DIR / f"{token}.json"
    legacy = json.loads(path.read_text("utf-8"))
    legacy.pop("owner_profile", None)
    path.write_text(json.dumps(legacy), encoding="utf-8")

    vault.register_vault_redaction_value(_VAULT_VALUE)
    owner_vault(_OTHER_VALUE)
    share = _public_read(token)
    assert share["messages"][0]["content"] == f"{_OWNER_TEXT.replace(_VAULT_VALUE, _VAULT_MASK)} and {_OTHER_VALUE}"
    assert shares.load_share(token) == share


@pytest.mark.parametrize("owner", ["../escape", "", None, 7], ids=["traversal", "empty", "null", "not-a-string"])
def test_stored_snapshot_with_an_invalid_owner_is_not_served(state, owner):
    from api import shares

    _save_session("t", [{"role": "user", "content": "plain words", "timestamp": 100}])
    token = _publish()
    path = shares.SHARES_DIR / f"{token}.json"
    stored = json.loads(path.read_text("utf-8"))
    stored["owner_profile"] = owner
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert shares.load_share(token) is None
    assert _get_raw(f"/api/share/{token}")[0] == 404


# ── A profile home reached through a symlink ────────────────────────────────
# The Agent's vault registry is keyed by the exact home string it reads, not
# its realpath. WebUI binds a profile's home only through its resolver, which
# resolves a symlinked profiles/<name> (api/profiles.py
# _resolve_named_profile_home): a turn's override and environment mirror
# (api/streaming.py), a background worker (profile_env_for_background_worker),
# and the process HERMES_HOME it writes at startup and on a process-wide switch
# (init_profile_state and switch_profile, through _set_hermes_home). A share
# binds the same resolver, so it reads the registry under the spelling its
# values were registered with, also when the server was launched with
# HERMES_HOME naming the symlink.


@pytest.fixture
def symlinked_profile():
    """``(name, alias)``: the named profile ``dummyalias``, a symlink to ``profiles/dummystorage``."""
    import shutil

    from api import profiles

    root = profiles._DEFAULT_HERMES_HOME / "profiles"
    real, alias = root / "dummystorage", root / "dummyalias"
    real.mkdir(parents=True, exist_ok=True)
    (real / "config.yaml").touch()
    if not alias.is_symlink():
        try:
            alias.symlink_to(real, target_is_directory=True)
        except OSError:
            shutil.rmtree(real, ignore_errors=True)
            pytest.skip("symlinks are not available here")
    try:
        yield "dummyalias", alias
    finally:
        alias.unlink(missing_ok=True)
        shutil.rmtree(real, ignore_errors=True)


@pytest.mark.parametrize("launch", ["symlinked-process-home", "default-process-home"])
def test_symlinked_profile_share_reads_the_registry_its_values_were_registered_under(
    state, vault, symlinked_profile, monkeypatch, launch,
):
    from api import profiles, shares

    name, alias = symlinked_profile
    resolved = profiles.get_hermes_home_for_profile(name)
    assert str(resolved) != str(alias), "precondition: the resolver spells the home differently"
    try:
        if launch == "symlinked-process-home":
            # Launched with HERMES_HOME naming the symlink. Startup replaces it
            # with the active profile's home as the resolver spells it.
            monkeypatch.setenv("HERMES_HOME", str(alias))
            with _request_profile(name):
                monkeypatch.setenv("HERMES_HOME", str(profiles.get_active_hermes_home()))
            vault.register_vault_redaction_value(_VAULT_VALUE)  # no override: the process's home
        else:
            with _as_home(resolved):  # a turn's override
                vault.register_vault_redaction_value(_VAULT_VALUE)
        _save_session(f"Run {_VAULT_VALUE}", [{"role": "user", "content": _OWNER_TEXT, "timestamp": 100}], profile=name)
        with _request_profile(name):
            token = _publish()
        share = _public_read(token)  # anonymous: no request profile
        assert _texts(share) == [f"Run {_VAULT_MASK}", _OWNER_TEXT.replace(_VAULT_VALUE, _VAULT_MASK)]
        assert _VAULT_VALUE not in (shares.SHARES_DIR / f"{token}.json").read_text("utf-8")
    finally:
        with _as_home(resolved):
            vault.clear_vault_redaction_values()


# ── The registered values are masked after the walk's masking ───────────────
# Every message is published from the walk, as without a registered value,
# and the values are masked afterwards, so a credential at the start of a
# later part is masked exactly as without the value.

_B1_VALUE = "Vq7xDD7781Zx"
_B1_ABSENT = "Wm3yEE8892Ay"
_B1_TOKENS = {
    "openai": "sk-ABCDEFGHIJKLMNOPQRST1234",
    "password-assignment": "password=hunter2hunter2",
    "token-assignment": "token=abcdEFGH1234ijklMNOP",
    "telegram": "1234567890:AAH" + "x" * 32,
    "github": "ghp_" + "B" * 36,
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "bearer": "Authorization: Bearer " + "abcDEF123" * 3,
}


def _b1_layouts(word, token):
    image = {"type": "image_url", "image_url": {"url": "https://example.invalid/a.png"}}
    return {
        "word-part-then-token-part": [{"type": "text", "text": f"see {word} here"}, {"type": "text", "text": token}],
        "word-colon-then-token-part": [{"type": "text", "text": f"{word} value:"}, {"type": "text", "text": token}],
        "text-image-text": [{"type": "text", "text": f"see {word} here"}, image, {"type": "text", "text": token}],
        "token-part-then-word-part": [{"type": "text", "text": token}, {"type": "text", "text": f" and {word}"}],
        "three-parts": [{"type": "text", "text": "a"}, {"type": "text", "text": word}, {"type": "text", "text": token}],
        "one-string": f"see {word} here {token}",
    }


_B1_SECRETS = {  # what must not be published where the same message without the value masks it
    "openai": _B1_TOKENS["openai"],
    "password-assignment": "hunter2hunter2",
    "token-assignment": "abcdEFGH1234ijklMNOP",
    "telegram": "AAH" + "x" * 32,
    "github": "B" * 36,
    "aws": _B1_TOKENS["aws"],
    "bearer": "abcDEF123" * 3,
}


# A value that overlaps a credential: (registered value, text parts, the credential's secret).
_B1_OVERLAPS = {
    "value-ends-in-a-key-across-parts": ("DUMMYXpassword=", ["DUMMYX", "password=hunter2hunter2"], "hunter2hunter2"),
    "value-ends-in-sk-across-parts": ("DUMMYXsk-", ["DUMMYX", "sk-ABCDEFGHIJKLMNOPQRST1234"], "DEFGHIJKLMNOPQRST"),
    "value-ends-in-a-key-in-one-part": ("DUMMYXpassword=", ["see DUMMYXpassword=hunter2hunter2"], "hunter2hunter2"),
    "value-starts-inside-a-token": ("BBBBDUMMYZ", ["see ghp_" + "B" * 36, "DUMMYZ rest"], "B" * 36),
    "value-holds-a-token-start": ("DUMMYW ghp_BBBB", ["see DUMMYW gh", "p_" + "B" * 36], "B" * 36),
    "value-spans-three-parts": ("DUMMYQRS", ["see DUM", "MYQ", "RS and password=hunter2hunter2"], "hunter2hunter2"),
    "value-spans-three-parts-into-a-key": ("DUMMYXpassword=", ["DUMMY", "Xpass", "word=hunter2hunter2"],
                                           "hunter2hunter2"),
}


def _b1_cases():
    """``(name, registered value, content, secret)`` over token shapes x layouts, and the overlap shapes."""
    for token_name, token in _B1_TOKENS.items():
        for layout, content in _b1_layouts(_B1_VALUE, token).items():
            yield f"{token_name}/{layout}", _B1_VALUE, content, _B1_SECRETS[token_name]
    for name, (value, parts, secret) in _B1_OVERLAPS.items():
        yield name, value, [{"type": "text", "text": part} for part in parts], secret


def _master_text(content, redaction_on):
    """What master publishes for ``content``: the walk's pass over each text part, then the joined pass."""
    parts = [content] if isinstance(content, str) else [p["text"] for p in content if p.get("type") == "text"]
    walked = [helpers._redact_text(part, _enabled=True) if redaction_on else part for part in parts]
    return helpers._redact_fn_uncached("".join(walked).strip())


def test_a_registered_value_never_unmasks_what_master_masks(vault, redaction_setting):
    """Differential over token shapes, layouts, roles and the setting, plus values that overlap a
    credential (ending in its key, starting inside it, holding its start, spanning three parts): the
    share never publishes a secret master masks, the value whole, or a piece of the value."""
    unmasked, leaked = [], []
    for name, value, content, secret in _b1_cases():
        vault.clear_vault_redaction_values()
        vault.register_vault_redaction_value(value)
        for role in ("user", "assistant"):
            _clear_memos()
            got = _texts(_snapshot("t", [{"role": role, "content": content}]))[1]
            _clear_memos()
            master = _master_text(content, redaction_setting)
            if secret in got and secret not in master:
                unmasked.append((name, role, got))
            if any(piece in got for piece in (value, value[:6], value[-6:])):
                leaked.append((name, role, got))
    assert unmasked == [], "\n".join(map(ascii, unmasked))
    assert leaked == [], "\n".join(map(ascii, leaked))


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_a_value_crossing_parts_cannot_unmask_the_credential_whose_key_it_holds(state, registry, role, monkeypatch):
    """The value crosses into the next part and holds the key its credential is recognised by.

    Masked first, the value takes the key with it, so the two orders differ: withheld."""
    import api.config as config
    from api import shares

    real = config.load_settings
    monkeypatch.setattr(config, "load_settings", lambda *a, **k: {**real(*a, **k), "api_redact_enabled": True})
    register, mask = registry
    register("DUMMYXpassword=")
    _save_session("Synthetic", [{"role": role, "content": [
        {"type": "text", "text": "DUMMYX"},
        {"type": "text", "text": "password=hunter2hunter2"},
    ]}])
    token = _publish()
    assert _public_read(token)["messages"][0]["content"] == mask
    assert "hunter2" not in (shares.SHARES_DIR / f"{token}.json").read_text("utf-8")


@pytest.mark.parametrize("crossing", [False, True], ids=["value-in-a-part", "value-across-parts"])
def test_a_long_message_holding_a_registered_value_builds_quickly(vault, redaction_setting, crossing):
    """2,000 parts, 1 MB: the cost grows with the text, not with parts times text."""
    import time

    vault.register_vault_redaction_value("DUMMYREGISTERED98")
    parts = ["x" * 512 for _ in range(2000)]
    if crossing:
        parts[-2] += "DUMMYREGIS"
        parts[-1] = "TERED98" + parts[-1]
    else:
        parts[-1] += "DUMMYREGISTERED98"
    content = [{"type": "text", "text": part} for part in parts]
    start = time.perf_counter()
    published = _texts(_snapshot("t", [{"role": "assistant", "content": content}]))[1]
    elapsed = time.perf_counter() - start
    assert "DUMMYREGIS" not in published and "TERED98" not in published
    assert elapsed < 1.0, f"{elapsed:.2f}s"


def test_a_credential_starting_a_later_part_stays_masked_beside_a_registered_value(vault, redaction_setting):
    """The two reported shapes, with and without a registered value in the message."""
    vault.register_vault_redaction_value(_B1_VALUE)
    shapes = [
        (lambda w: [{"type": "text", "text": f"see {w} here"}, {"type": "text", "text": _B1_TOKENS["openai"]}],
         _B1_TOKENS["openai"]),
        (lambda w: [{"type": "text", "text": f"{w} value:"}, {"type": "text", "text": "password=hunter2hunter2"}],
         "hunter2hunter2"),
    ]
    for content, secret in shapes:
        _clear_memos()
        with_value = _texts(_snapshot("t", [{"role": "assistant", "content": content(_B1_VALUE)}]))[1]
        _clear_memos()
        without = _texts(_snapshot("t", [{"role": "assistant", "content": content(_B1_ABSENT)}]))[1]
        assert with_value == without.replace(_B1_ABSENT, _VAULT_MASK)
        if redaction_setting:
            assert secret not in with_value


# ── Registered words that occur in the markers ──────────────────────────────
# What the credential passes wrote is kept as it is: the Agent masks its values
# one after another, so a later value that occurs in a marker nests it. Only
# the text between markers is masked afterwards, each registry in one
# left-to-right pass, longest first: replaced text is never scanned again, so
# a marker is never rewritten for another value and reads change nothing.

_B3_TEXT = "my secret is in the vault source, redacted"


@pytest.mark.parametrize("vault_words, source_words", [
    (("secret", "vault"), ()),
    (("vault", "redacted"), ()),
    (("secret", "source"), ()),
    (("secret",), ("redacted",)),
    (("vault",), ("redacted",)),
], ids=["secret+vault", "vault+redacted", "secret+source", "vault-secret+source-redacted",
        "vault-vault+source-redacted"])
def test_registered_words_inside_the_markers_are_masked_once(
    vault, secret_sources, redaction_setting, vault_words, source_words,
):
    from api import shares

    for word in vault_words:
        vault.register_vault_redaction_value(word)
    if source_words:
        secret_sources({f"DB_PASSWORD_{i}": word for i, word in enumerate(source_words)})
    passes = helpers._redact_fn_uncached(_B3_TEXT)  # what the credential passes publish for it
    expected = shares._scrub_registered_values(passes)
    snapshot = _snapshot(_B3_TEXT, [{"role": "user", "content": _B3_TEXT}])
    assert _texts(snapshot) == [expected, expected]
    outside = shares._EXACT_VALUE_MARKER_RE.sub("", expected)
    assert " is in the " in outside
    assert not any(word in outside for word in vault_words + source_words), expected
    payload = snapshot
    for _ in range(3):  # a read, and a read fed back as the stored snapshot, change nothing
        payload = {**snapshot, **shares._public_share_payload(payload)}
        assert _texts(payload) == [expected, expected]


@pytest.mark.parametrize("values, text, expected", [
    (("DUMMYover", "DUMMYoverlapLONG"), "a DUMMYoverlapLONG b DUMMYover c", "a {V} b {V} c"),
    (("D.*+?[x](y)|z^$\\",), "x D.*+?[x](y)|z^$\\ and Daaaa(y)z", "x {V} and Daaaa(y)z"),
], ids=["overlapping-values", "regex-characters"])
def test_one_pass_masks_the_longest_value_and_matches_literally(vault, values, text, expected):
    from api import shares

    for value in values:
        vault.register_vault_redaction_value(value)
    expected = expected.format(V=_VAULT_MASK)
    snapshot = _snapshot("t", [{"role": "user", "content": text}])
    assert _texts(snapshot)[1] == expected
    assert _texts(shares._public_share_payload(snapshot))[1] == expected


# ── The read binds the stored owner ─────────────────────────────────────────


def test_a_value_registered_for_the_owner_after_publishing_is_masked_on_read(state, owner_vault, monkeypatch):
    """Reads mask with the stored owner's registry, whatever home the process or the request names."""
    from api import shares

    _save_session("Owned chat", [{"role": "user", "content": _OWNER_TEXT, "timestamp": 100}], profile=_OWNER)
    with _request_profile(_OWNER):
        token = _publish()
    assert _public_read(token)["messages"][0]["content"] == _OWNER_TEXT, "nothing registered yet"

    owner_vault(_VAULT_VALUE)
    masked = _OWNER_TEXT.replace(_VAULT_VALUE, _VAULT_MASK)
    assert _public_read(token)["messages"][0]["content"] == masked
    with _request_profile("default"):
        assert shares.load_share(token)["messages"][0]["content"] == masked
    other_home = state / "another-process-home"
    other_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other_home))
    assert shares.load_share(token)["messages"][0]["content"] == masked


def test_the_sessions_profile_owns_the_share_over_the_requests(state, vault, owner_vault):
    """A session that records its profile is masked with that profile's registry, not the request's."""
    from api import shares

    owner_vault(_VAULT_VALUE)
    vault.register_vault_redaction_value(_OTHER_VALUE)  # the request's (default) profile
    text = f"{_OWNER_TEXT} and {_OTHER_VALUE}"
    session = types.SimpleNamespace(
        session_id=SID, title="t", messages=[{"role": "user", "content": text}], profile=_OWNER,
    )
    with _request_profile("default"):
        snapshot = shares.build_share_snapshot(session)
    assert snapshot["owner_profile"] == _OWNER
    assert snapshot["messages"][0]["content"] == text.replace(_VAULT_VALUE, _VAULT_MASK)


# ── Masked after the credential passes; the order must not matter ──────────
# The credential passes run first and unchanged, and the registered values are
# masked in what they wrote. Where the original holds a value, the same passes
# over the original with its values masked first must give the same text; where
# they don't (a pass changed part of a value, a memo predates a registration),
# its message, or the title, is withheld behind the registry's marker (fail
# closed).

_REG_VALUE = "DUMMYREGISTERED98"
_REG_TAIL = "DUMMYTAILPRIVATE77"
_INSTRUCTIONS = "Recover the backup by selecting Restore and confirming the saved archive."


def _published_and_stored(token):
    from api import shares

    public = _public_read(token)["messages"][0]["content"]
    stored = json.loads((shares.SHARES_DIR / f"{token}.json").read_text("utf-8"))["messages"][0]["content"]
    return public, stored


@pytest.mark.parametrize("shape", ["password", "bearer", "url", "url-username"])
def test_a_credential_holding_a_registered_value_stays_masked(state, registry, redaction_setting, shape):
    """A credential around a registered value, or a URL whose user is one: no part of it is published."""
    register, _ = registry
    register(_REG_VALUE)
    credential = "DUMMYHEAD88" + _REG_VALUE + _REG_TAIL
    text = {
        "password": "password=" + credential,
        "bearer": "Authorization: Bearer " + credential,
        "url": "postgres://dummyuser:" + credential + "@example.invalid/db",
        "url-username": "postgres://" + _REG_VALUE + ":" + _REG_TAIL + "@example.invalid/db",
    }[shape]
    _save_session("Synthetic", [{"role": "assistant", "content": text}])
    public, stored = _published_and_stored(_publish())
    assert public == stored
    assert _REG_TAIL not in public, public
    assert _REG_VALUE not in public and "DUMMYHEAD88" not in public, public


def test_instructions_between_separate_credentials_survive(state, vault, monkeypatch):
    """A value across parts beside two credentials: the prose between the credentials is published."""
    import api.config as config

    real = config.load_settings
    monkeypatch.setattr(config, "load_settings", lambda *a, **k: {**real(*a, **k), "api_redact_enabled": True})
    vault.register_vault_redaction_value(_REG_VALUE)
    parts = ["password=hunter2hunter2\n" + _INSTRUCTIONS + "\npassword=othersecret123\nDUMMYREGIS", "TERED98"]
    _save_session("Synthetic", [{"role": "assistant", "content": [{"type": "text", "text": p} for p in parts]}])
    public, stored = _published_and_stored(_publish())
    assert public == stored
    assert _INSTRUCTIONS in public, public
    assert all(s not in public for s in ("hunter2hunter2", "othersecret123", "DUMMYREGIS", "TERED98")), public


def test_a_registered_url_user_masks_user_and_password_and_keeps_the_rest(state, registry, redaction_setting):
    """postgres://VALUE:password@host: the URL pass sees the URL whole, then the user is masked."""
    register, mask = registry
    register(_REG_VALUE)
    text = f"connect with postgres://{_REG_VALUE}:{_REG_TAIL}@example.invalid/db then migrate"
    _save_session("Synthetic", [{"role": "assistant", "content": text}])
    public, stored = _published_and_stored(_publish())
    assert public == stored
    assert _REG_VALUE not in public and _REG_TAIL not in public, public
    if mask == _VAULT_MASK:
        assert public.startswith(f"connect with postgres://{mask}:") and public.endswith("@example.invalid/db then migrate")
    else:  # the URL pass takes the ":" inside this marker for the password's, in either order: master's text
        assert public == _master_text(text, redaction_setting)
        assert public.startswith("connect with postgres://«redacted:")
        assert public.endswith("@example.invalid/db then migrate")


@pytest.mark.parametrize("split", [False, True], ids=["one-part", "across-parts"])
def test_prose_between_two_registered_values_survives(vault, secret_sources, redaction_setting, split):
    first, second = "DUMMYFIRSTval1234", "DUMMYSECONDval5678"
    vault.register_vault_redaction_value(first)
    secret_sources({"DB_PASSWORD": second})
    prose = f"{first}\n{_INSTRUCTIONS}\n{second}"
    content = prose
    if split:  # both values cross a part boundary
        content = [{"type": "text", "text": t} for t in (prose[:9], prose[9:-5], prose[-5:])]
    published = _texts(_snapshot("t", [{"role": "assistant", "content": content}]))[1]
    assert published == f"{_VAULT_MASK}\n{_INSTRUCTIONS}\n{_SOURCE_MASK}"


@pytest.mark.parametrize("shape", [
    "Authorization: Bearer {}", "postgres://dummyuser:{}@example.invalid/db", "MY_API_KEY={}",
    "Authorization: Bearer DUMMYHEAD88{}" + _REG_TAIL,
], ids=["bearer", "url-password", "key-assignment", "bearer-around-the-value"])
def test_a_value_inside_a_credential_the_passes_mask_whole_publishes_their_text(registry, redaction_setting, shape):
    """Masked first or not, the pattern masks the whole credential (Bearer ***): master's text, in that text only."""
    register, mask = registry
    register(_REG_VALUE)
    credential = shape.format(_REG_VALUE)
    title, text = f"Job {credential}", f"the job sent {credential} and exited"
    messages = [
        {"role": "user", "content": "please run the job"},
        {"role": "assistant", "content": text},
        {"role": "user", "content": f"thanks, {_REG_VALUE} works"},
    ]
    published = _texts(_snapshot(title, messages))
    assert published == [_master_text(title, redaction_setting), "please run the job",
                         _master_text(text, redaction_setting), f"thanks, {mask} works"]
    assert mask not in published[:3]
    leaked = [t for t in published for p in (_REG_VALUE, _REG_VALUE[:6], _REG_VALUE[-6:], _REG_TAIL) if p in t]
    assert leaked == [], published


def _parity_contents():
    image = {"type": "image_url", "image_url": {"url": "https://example.invalid/img.png"}}
    strings = [
        "plain prose", "  with spacing \n", "word", "first\nsecond", "password=hunter2hunter2",
        "postgres://dummy:pw1234567@example.invalid/db", '<img src="data:image/png;base64,QQ==">',
        f"quoted {_VAULT_MASK} and {_SOURCE_MASK}", *_B1_TOKENS.values(),
    ]
    for s in strings:
        yield s
        for cut in sorted({0, 1, len(s) // 2, len(s) - 1, len(s)}):
            yield [{"type": "text", "text": s[:cut]}, image, {"type": "text", "text": s[cut:]}]


def test_with_no_registered_value_in_the_text_the_share_is_unchanged(vault, secret_sources, redaction_setting,
                                                                     monkeypatch):
    """Parity: registered values absent from every row; titles and messages publish as without the registries."""
    from api import shares

    vault.register_vault_redaction_value("DUMMYABSENTFROMALLROWS")
    secret_sources({"DB_PASSWORD": "DUMMYABSENTSOURCE99"})
    cases = [(c, role) for c in _parity_contents() for role in ("user", "assistant")]

    def build_all():
        built = []
        for content, role in cases:
            _clear_memos()
            title = content if isinstance(content, str) else "Synthetic"
            built.append(_snapshot(title, [{"role": role, "content": content}]))
        return built

    with_registries = build_all()
    monkeypatch.setattr(shares, "_EXACT_VALUE_SCRUBBERS", ())
    assert len(cases) == 180
    assert with_registries == build_all()


def test_values_a_memoized_pass_left_whole_are_masked_longest_first(vault, redaction_setting):
    text = "a DUMMYoverlapLONG b DUMMYover c"
    messages = [{"role": "user", "content": text}]
    assert _texts(_snapshot("t", messages))[1] == text  # memoized before the registration
    for value in ("DUMMYover", "DUMMYoverlapLONG"):
        vault.register_vault_redaction_value(value)
    assert helpers._redact_fn_cached(text) == text, "precondition: the memo predates the registration"
    assert _texts(_snapshot("t", messages))[1] == f"a {_VAULT_MASK} b {_VAULT_MASK} c"


def test_a_value_left_across_a_marker_withholds_the_text(vault, redaction_setting):
    """No registered value may remain in the published text, also one that only appears where a marker ends."""
    from api import shares

    vault.register_vault_redaction_value("DUMMYaaaa")
    vault.register_vault_redaction_value("secret»xyz")  # the vault marker's end, then "xyz"
    text = "see DUMMYaaaaxyz"
    assert helpers._redact_fn_uncached(text) == f"see {_VAULT_MASK}xyz", "precondition: the passes write it"
    snapshot = _snapshot("t", [{"role": "user", "content": text}, {"role": "assistant", "content": "ok"}])
    assert _texts(snapshot) == ["t", _VAULT_MASK, "ok"]
    stored = {"title": "t", "messages": [{"role": "user", "content": f"see {_VAULT_MASK}xyz"}]}
    assert _texts(shares._public_share_payload(stored)) == ["t", _VAULT_MASK]


# ── Only the field's own value counts ───────────────────────────────────────
# Whether the two orders agree is decided per title and per message text, so a
# marker written for another value, by a memo from another registry, by the
# Agent nesting its markers, or where a pattern's output is registered, can't
# stand in for a value a pattern cut.

_OUTER = "DUMMYprefix ghp_" + "A" * 40 + " DUMMYsuffix"
_OLD = "DUMMYOLDvalue4567"
_LONG = "Vq7xDD7781Zx"
_CUT_TOKEN = "sk-ABC" + "d" * 14 + _LONG  # a pattern keeps its last 4 characters


def _outer_published(texts):
    return [t for t in texts if "DUMMYprefix" in t or "DUMMYsuffix" in t]


def _long_published(texts):
    return [t for t in texts if any(p in t for p in (_LONG, _LONG[:6], _LONG[-6:], _LONG[-4:]))]


@pytest.mark.parametrize("shape", ["whole", "parts"])
def test_a_rotated_value_cannot_count_the_marker_of_the_value_it_replaced(secret_sources, shape):
    from api import shares

    text = f"{_OLD} and {_OUTER}"
    secret_sources({"DB_PASSWORD": _OLD})
    prime = helpers._redact_fn_cached(text)
    assert _SOURCE_MASK in prime and "DUMMYprefix" in prime
    secret_sources({"DB_PASSWORD": _OUTER})
    assert helpers._redact_fn_cached(text) == prime, "precondition: the memo predates the rotation"
    content = text if shape == "whole" else [{"type": "text", "text": text[:23]}, {"type": "text", "text": text[23:]}]
    snapshot = _snapshot(text, [{"role": "assistant", "content": content}, {"role": "user", "content": "ok"}])
    assert _outer_published(_texts(snapshot) + _texts(shares._public_share_payload(snapshot))) == []
    assert _texts(snapshot) == [_SOURCE_MASK, _SOURCE_MASK, "ok"]


def test_a_rotated_value_stays_masked_through_the_routes_and_on_disk(state, secret_sources, redaction_setting):
    from api import shares

    text = f"{_OLD} and {_OUTER}"
    _save_session(text, [{"role": "assistant", "content": text}, {"role": "user", "content": "ok"}])
    _clear_memos()
    secret_sources({"DB_PASSWORD": _OLD})
    prime = helpers._redact_fn_cached(text)
    secret_sources({"DB_PASSWORD": _OUTER})
    assert helpers._redact_fn_cached(text) == prime, "precondition: the memo predates the rotation"
    token = _publish()
    stored = json.loads((shares.SHARES_DIR / f"{token}.json").read_text("utf-8"))
    assert _outer_published(_texts(_public_read(token)) + _texts(stored)) == []


def test_a_patterns_output_registered_as_a_value_cannot_stand_in_for_the_outer_value(vault):
    text = "see " + _OUTER
    shortened = helpers._redact_fn_cached(text).removeprefix("see DUMMYprefix ").removesuffix(" DUMMYsuffix")
    assert shortened != "ghp_" + "A" * 40, "precondition: a pattern shortened the token"
    vault.register_vault_redaction_value(_OUTER)
    vault.register_vault_redaction_value(shortened)
    assert _texts(_snapshot(text, [{"role": "assistant", "content": text}])) == [_VAULT_MASK, _VAULT_MASK]


def test_a_patterns_output_registered_as_a_value_cannot_stand_in_across_parts(vault):
    """No memo: the outer value crosses the parts, and the walk's pattern shortens the token in the second."""
    token = "ghp_" + "A" * 40
    vault.register_vault_redaction_value(_OUTER)
    vault.register_vault_redaction_value(helpers._redact_fn_uncached(token))
    content = [{"type": "text", "text": "see DUMMYprefix "}, {"type": "text", "text": token + " DUMMYsuffix"}]
    assert _texts(_snapshot("Synthetic", [{"role": "assistant", "content": content}])) == ["Synthetic", _VAULT_MASK]


def test_markers_nested_by_registered_words_cannot_stand_in_for_a_cut_value(vault, redaction_setting):
    """With "secret" and "vault" registered the Agent nests its markers. A memo from before the long value
    was registered holds the token a pattern cut, with the value's tail: withheld. With a clean memo master's
    passes mask the value before the pattern runs, and that text publishes."""
    from api import shares

    text = f"note {_CUT_TOKEN} and my secret"
    messages = [{"role": "assistant", "content": text}]
    for word in ("secret", "vault"):
        vault.register_vault_redaction_value(word)
    _snapshot(text, messages)
    assert "sk-ABC..." + _LONG[-4:] in helpers._redact_fn_cached(text), "precondition: the memo kept the tail"
    vault.register_vault_redaction_value(_LONG)
    assert _texts(_snapshot(text, messages)) == [_VAULT_MASK, _VAULT_MASK]
    _clear_memos()
    fresh = _texts(_snapshot(text, messages))
    master = _master_text(text, redaction_setting)
    assert shares._collapse_nested_markers(fresh[1]) == shares._collapse_nested_markers(master)
    assert _long_published(fresh) == [], fresh


@pytest.mark.parametrize("words", [(), ("secret", "vault")], ids=["value-alone", "with-words-in-the-markers"])
def test_a_value_across_parts_inside_a_key_assignment_publishes_no_piece_of_it(vault, redaction_setting, words):
    from api import shares

    for word in words + (_LONG,):
        vault.register_vault_redaction_value(word)
    parts = ["my secret note MY_API_KEY=abcdefgh1234Vq7xDD", "7781Zx done"]
    snapshot = _snapshot("t", [{"role": "user", "content": [{"type": "text", "text": p} for p in parts]}])
    published = _texts(snapshot) + _texts(shares._public_share_payload(snapshot))
    assert _long_published(published) == [] and not any("abcdefgh1234" in t for t in published), published


@pytest.mark.parametrize("memo", ["before-the-registration", "after-the-value-was-dropped", "under-another-profile"])
def test_a_memo_the_registry_does_not_key_publishes_no_piece_of_a_value(vault, owner_home, memo):
    """The memo is keyed by the text alone, so the passes' text can come from any registry state."""
    from api import shares

    text = f"note {_CUT_TOKEN} and {_LONG} alone"
    if memo == "after-the-value-was-dropped":
        vault.register_vault_redaction_value(_LONG)
        vault.clear_vault_redaction_values()
    with _as_home(owner_home) if memo == "under-another-profile" else contextlib.nullcontext():
        primed = helpers._redact_fn_cached(text)
    assert _LONG in primed, "precondition: nothing masked the value in the memo"
    vault.register_vault_redaction_value(_LONG)
    assert helpers._redact_fn_cached(text) == primed, "precondition: the memo is served"
    snapshot = _snapshot(text, [{"role": "assistant", "content": text}])
    assert _texts(snapshot) == [_VAULT_MASK, _VAULT_MASK]
    assert _long_published(_texts(shares._public_share_payload(snapshot))) == []


def test_without_the_value_lists_a_value_across_a_marker_still_withholds(vault, redaction_setting, monkeypatch):
    """An older Agent has the vault scrubber but not its value list: the scrubber itself finds the value."""
    from api import shares

    monkeypatch.setattr(shares, "_EXACT_VALUE_SCRUBBERS", (vault.redact_registered_vault_values,))
    vault.register_vault_redaction_value("DUMMYaaaa")
    vault.register_vault_redaction_value("secret»xyz")
    snapshot = _snapshot("t", [{"role": "user", "content": "see DUMMYaaaaxyz"}, {"role": "assistant", "content": "ok"}])
    assert _texts(snapshot) == ["t", _VAULT_MASK, "ok"]
    stored = {"title": "t", "messages": [{"role": "user", "content": f"see {_VAULT_MASK}xyz"}]}
    assert _texts(shares._public_share_payload(stored)) == ["t", _VAULT_MASK]
    vault.clear_vault_redaction_values()
    vault.register_vault_redaction_value("secret")  # nested by the Agent's own scrub, nothing else differs
    assert _texts(_snapshot("t", [{"role": "user", "content": "here is secret"}]))[1] == f"here is {_VAULT_MASK}"


def test_rows_the_walk_cannot_pair_with_the_originals_are_withheld(vault, monkeypatch):
    from api import shares

    walk = shares.redact_session_data
    monkeypatch.setattr(shares, "redact_session_data", lambda session: {
        **walk(session), "messages": walk(session).get("messages", []) + [{"role": "user", "content": "extra"}],
    })
    vault.register_vault_redaction_value(_REG_VALUE)
    messages = [{"role": "user", "content": f"it holds {_REG_VALUE}"}, {"role": "user", "content": "ok"}]
    snapshot = _snapshot("t", messages)
    assert [m["content"] for m in snapshot["messages"]] == [_VAULT_MASK] * 3
