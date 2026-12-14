"""Public shares withhold a title or message that holds a registered exact value.

The Agent keeps runtime registries of exact secret values that have no fixed
shape: vault values (``browser_vault`` fills) and values applied from external
secret sources. Its ``redact_sensitive_text`` scrubs them before any pattern
pass. A public share reached them only through WebUI's redaction memo, and a
stored snapshot was served as written:

* a string memoized before a value was registered kept its memoized result, so
  a share built (or refreshed) afterwards published the value;
* a snapshot written before a value was registered served it on every
  anonymous read;
* a pattern pass that ran first could rewrite part of a registered value (or a
  value masked first could hide what a pattern needs), so a piece of the value,
  or of the credential around it, was published.

Whether a title or a message holds a registered value is now decided on its
original text, before any pass runs; a message's text parts are joined as the
share joins them, so a value split across parts counts. Such a title or message
text is withheld whole: the share publishes the marker of the first registry
that holds the value. Every other title and message is published exactly as
before, and is checked once more as published (an embedded image or a path
marker can complete a value). A read withholds a stored title or message text
in which a registered value occurs, so a value registered after publishing is
not served either. When nothing registered occurs, a share publishes exactly
what it did before. Roles, part types and timestamps are never withheld, and a
short registered value such as "user" cannot drop a message. In-app API
responses are unchanged by this.

All values are synthetic.
"""
import base64
import contextlib
import io
import json
import sys
import time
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


@pytest.fixture
def no_registries(monkeypatch):
    """``disable()``: the share then checks no registry, as before registries existed (the Agent still scrubs)."""
    from api import shares

    return lambda: monkeypatch.setattr(shares, "_VALUE_REGISTRIES", ())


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


def _stored(token):
    from api import shares

    return json.loads((shares.SHARES_DIR / f"{token}.json").read_text("utf-8"))


def _snapshot(title, messages, **fields):
    from api import shares

    return shares.build_share_snapshot(types.SimpleNamespace(session_id=SID, title=title, messages=messages, **fields))


def _texts(share):
    return [share["title"]] + [m["content"] for m in share["messages"]]


def _built_stored_and_served(title, messages, **fields):
    """A share built from the session, as written to disk and as an anonymous visitor reads it."""
    from api import shares

    snapshot = _snapshot(title, messages, **fields)
    _save_session("Synthetic", [{"role": "user", "content": "hi"}])
    token = shares.write_share_snapshot(snapshot, source_session_id=SID)["share_token"]
    return snapshot, _stored(token), _public_read(token)


def _pieces(value):
    """``value``, every 6-character piece of it, and its last 4 characters."""
    n = min(6, len(value))
    return {value[i:i + n] for i in range(len(value) - n + 1)} | {value[-4:]}


def _published_pieces(value, *payloads):
    """The pieces of ``value`` (_pieces) that occur anywhere in ``payloads``."""
    text = "".join(json.dumps(p, ensure_ascii=False) for p in payloads)
    return sorted(piece for piece in _pieces(value) if piece in text)


# ── Building a share ────────────────────────────────────────────────────────


def test_a_title_or_message_holding_a_registered_value_is_withheld(vault, secret_sources, redaction_setting):
    """A share built after a registration withholds what holds a value, whatever ``api_redact_enabled`` says."""
    text = f"the field now holds {_VAULT_VALUE} and the job printed {_SOURCE_VALUE}"
    assert helpers._might_contain_sensitive_text(text) is False, "probe must carry no WebUI marker"
    title = f"Run {_VAULT_VALUE}"
    messages = [
        {"role": "user", "content": text, "timestamp": 100},
        {"role": "assistant", "content": [{"type": "text", "text": text}], "timestamp": 101},
        {"role": "user", "content": f"only {_SOURCE_VALUE} here"},
        {"role": "assistant", "content": "done"},
    ]

    # Before the registration nothing withholds the values, and the results are memoized.
    assert _texts(_snapshot(title, messages)) == [title, text, text, f"only {_SOURCE_VALUE} here", "done"]
    assert helpers._redact_fn_lru.cache_info().currsize > 0

    vault.register_vault_redaction_value(_VAULT_VALUE)
    secret_sources({"DB_PASSWORD": _SOURCE_VALUE})

    snapshot = _snapshot(title, messages)
    # The first registry that holds a value names the marker: vault values come first.
    assert _texts(snapshot) == [_VAULT_MASK, _VAULT_MASK, _VAULT_MASK, _SOURCE_MASK, "done"]
    assert [(m["role"], m.get("timestamp")) for m in snapshot["messages"]] == [
        ("user", 100), ("assistant", 101), ("user", None), ("assistant", None),
    ]
    assert _published_pieces(_VAULT_VALUE, snapshot) == _published_pieces(_SOURCE_VALUE, snapshot) == []


def test_a_value_split_across_text_parts_withholds_the_message(state, registry, redaction_setting):
    register, mask = registry
    image = {"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}}
    layouts = [
        [{"type": "text", "text": _VAULT_VALUE[:10]}, {"type": "text", "text": _VAULT_VALUE[10:]}],
        [{"type": "text", "text": f"see {_VAULT_VALUE[:3]}"}, {"type": "text", "text": _VAULT_VALUE[3:9]},
         {"type": "text", "text": _VAULT_VALUE[9:] + " end"}],
        [{"type": "text", "text": _VAULT_VALUE[:7]}, image, {"type": "text", "text": _VAULT_VALUE[7:]}],
    ]
    messages = [{"role": "user", "content": c} for c in layouts]
    messages.append({"role": "user", "content": [
        {"type": "text", "text": "Hello "}, image, {"type": "text", "text": "world"},
    ]})
    _snapshot("t", messages)  # memoized before the registration
    register(_VAULT_VALUE)

    snapshot, stored, served = _built_stored_and_served("t", messages)
    assert [m["content"] for m in snapshot["messages"]] == [mask, mask, mask, "Hello world"]
    assert served["messages"] == stored["messages"]
    assert _published_pieces(_VAULT_VALUE, snapshot, stored, served) == []


def test_a_registered_fallback_title_is_withheld(registry, redaction_setting):
    """The fallback title is checked when the build writes it, not only when a share is read."""
    register, mask = registry
    messages = [{"role": "user", "content": "DUMMYhello"}]
    assert _snapshot("", messages)["title"] == "Untitled"  # memoized before the registration

    register("Untitled")
    assert _snapshot("", messages)["title"] == mask
    assert _snapshot(None, messages)["title"] == mask
    assert _snapshot({"not": "a title"}, messages)["title"] == mask


def test_without_registered_values_text_parts_are_walked_as_before(vault, redaction_setting, no_registries):
    """With nothing registered, a message's text parts are walked one by one, as without the registries."""
    from api import shares

    head = "DUMMYprefix ghp_" + "A" * 36
    messages = [{"role": "user", "content": [{"type": "text", "text": head}, {"type": "text", "text": "DUMMYTAIL"}]}]
    assert shares._VALUE_REGISTRIES, "precondition: the registries are bound"
    published = _snapshot("t", messages)
    if redaction_setting:  # the walker masks the token in the first part alone
        assert published["messages"][0]["content"] == helpers._redact_text(head, _enabled=True) + "DUMMYTAIL"
    no_registries()
    assert published == _snapshot("t", messages)


_OPENAI_TOKEN = "sk-" + "ABCDEFGHIJKLMNOPQRST1234"
_B1_TOKENS = {
    "openai": _OPENAI_TOKEN,
    "password-assignment": "password=hunter2hunter2",
    "token-assignment": "token=abcdEFGH1234ijklMNOP",
    "telegram": "1234567890:AAH" + "x" * 32,
    "github": "ghp_" + "B" * 36,
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "bearer": "Authorization: Bearer " + "abcDEF123" * 3,
}


def _parity_contents():
    image = {"type": "image_url", "image_url": {"url": "https://example.invalid/img.png"}}
    strings = [
        "plain prose", "  with spacing \n", "word", "first\nsecond", "password=hunter2hunter2",
        "postgres://dummy:" + "pw1234567" + "@example.invalid/db", '<img src="data:image/png;base64,QQ==">',
        f"quoted {_VAULT_MASK} and {_SOURCE_MASK}", *_B1_TOKENS.values(),
    ]
    for s in strings:
        yield s
        for cut in sorted({0, 1, len(s) // 2, len(s) - 1, len(s)}):
            yield [{"type": "text", "text": s[:cut]}, image, {"type": "text", "text": s[cut:]}]


def _parity_sessions():
    """``(title, messages)``: the parity contents by role and title, rows held as a tuple, and fallback titles."""
    for content in _parity_contents():
        for role in ("user", "assistant"):
            yield (content if isinstance(content, str) else "Synthetic"), [{"role": role, "content": content}]
    rows = [{"role": "user", "content": c} for c in _parity_contents()]
    yield "Tuple rows", tuple(rows)
    for title in (None, "", 7, {"not": "a title"}, "  "):
        yield title, rows[:3]


@pytest.mark.parametrize("registered", [False, True], ids=["registries-empty", "values-absent-from-every-row"])
def test_with_no_registered_value_in_any_field_the_share_is_unchanged(
    vault, secret_sources, redaction_setting, no_registries, registered,
):
    """Parity: the build equals the build that checks no registry, byte for byte (the walk's per-part
    masking, rows held as a tuple, fallback titles)."""
    if registered:
        vault.register_vault_redaction_value("DUMMYABSENTFROMALLROWS")
        secret_sources({"DB_PASSWORD": "DUMMYABSENTSOURCE99"})
    sessions = list(_parity_sessions())

    def build_all():
        built = []
        for title, messages in sessions:
            _clear_memos()
            built.append(json.dumps(_snapshot(title, messages), ensure_ascii=False))
        return built

    with_registries = build_all()
    no_registries()
    assert len(sessions) == 186
    assert with_registries == build_all()


def test_a_field_without_a_value_beside_one_holding_a_value_is_unchanged(vault, redaction_setting, no_registries):
    """Only the field that holds the value is withheld; every other title and message is published as before."""
    vault.register_vault_redaction_value(_VAULT_VALUE)
    cases = []
    for content in _parity_contents():
        for role in ("user", "assistant"):
            title = content if isinstance(content, str) else "Synthetic"
            holder = {"role": "user", "content": f"it holds {_VAULT_VALUE}"}
            cases.append((title, [holder, {"role": role, "content": content}]))

    def build_all():
        built = []
        for title, messages in cases:
            _clear_memos()
            built.append(_snapshot(title, messages))
        return built

    with_registries = build_all()
    assert {s["messages"][0]["content"] for s in with_registries} == {_VAULT_MASK}
    no_registries()
    without = build_all()
    assert [(s["title"], s["messages"][1:]) for s in with_registries] == [
        (s["title"], s["messages"][1:]) for s in without
    ]


def test_a_build_adds_no_more_memo_entries_than_without_the_registries(
    vault, secret_sources, redaction_setting, no_registries,
):
    """The value check reads the registries' lists and never the redaction memo, so the memo fills no faster."""
    from api import shares

    vault.register_vault_redaction_value(_VAULT_VALUE)
    secret_sources({"DB_PASSWORD": _SOURCE_VALUE})
    messages = [{"role": "user", "content": f"row {i} password=hunter2hunter{i} {_VAULT_VALUE}"} for i in range(40)]
    messages += [{"role": "assistant", "content": f"row {i} ghp_{'B' * 36} and {_SOURCE_VALUE}"} for i in range(40)]
    messages += [{"role": "user", "content": [{"type": "text", "text": f"clean row {i} token=abcdEFGH1234ijkl{i:04d}"}]}
                 for i in range(40)]
    title = f"Job {_VAULT_VALUE} password=hunter2hunter2"

    _clear_memos()
    shares._share_rows(messages, messages)
    assert shares._registry_marker(title) == _VAULT_MASK
    assert helpers._redact_fn_lru.cache_info().currsize == 0, "the value check memoizes nothing"

    _clear_memos()
    _snapshot(title, messages)
    with_registries = helpers._redact_fn_lru.cache_info().currsize
    no_registries()
    _clear_memos()
    _snapshot(title, messages)
    assert with_registries <= helpers._redact_fn_lru.cache_info().currsize


# ── Shapes that published a piece of a value ────────────────────────────────
# Each is withheld at build and on a read, and no 6-character piece of the
# value (nor its last 4 characters) occurs in the snapshot, on disk or in what
# a visitor reads.

_OUTER = "DUMMYprefix ghp_" + "A" * 40 + " DUMMYsuffix"
_OLD = "DUMMYOLDvalue4567"
_LONG = "Vq7xDD7781Zx"
_CUT_TOKEN = "sk-ABC" + "d" * 14 + _LONG  # a pattern keeps its last 4 characters


@pytest.mark.parametrize("shape", ["whole", "parts"])
def test_a_rotated_value_is_withheld_whatever_the_memo_holds(state, secret_sources, shape):
    """The memo holds the text masked for the value the new one replaced; the new value withholds the field."""
    text = f"{_OLD} and {_OUTER}"
    secret_sources({"DB_PASSWORD": _OLD})
    prime = helpers._redact_fn_cached(text)
    assert _SOURCE_MASK in prime and "DUMMYprefix" in prime
    secret_sources({"DB_PASSWORD": _OUTER})
    assert helpers._redact_fn_cached(text) == prime, "precondition: the memo predates the rotation"
    content = text if shape == "whole" else [{"type": "text", "text": text[:23]}, {"type": "text", "text": text[23:]}]
    payloads = _built_stored_and_served(text, [
        {"role": "assistant", "content": content}, {"role": "user", "content": "ok"},
    ])
    assert _texts(payloads[0]) == [_SOURCE_MASK, _SOURCE_MASK, "ok"]
    assert _published_pieces(_OUTER, *payloads) == []


def test_a_rotated_value_is_withheld_through_the_routes_and_on_disk(state, secret_sources, redaction_setting):
    text = f"{_OLD} and {_OUTER}"
    _save_session(text, [{"role": "assistant", "content": text}, {"role": "user", "content": "ok"}])
    _clear_memos()
    secret_sources({"DB_PASSWORD": _OLD})
    prime = helpers._redact_fn_cached(text)
    secret_sources({"DB_PASSWORD": _OUTER})
    assert helpers._redact_fn_cached(text) == prime, "precondition: the memo predates the rotation"
    token = _publish()
    assert _texts(_public_read(token)) == [_SOURCE_MASK, _SOURCE_MASK, "ok"]
    assert _published_pieces(_OUTER, _public_read(token), _stored(token)) == []


@pytest.mark.parametrize("layout", ["whole-with-memo", "across-parts"])
def test_a_patterns_output_registered_as_a_value_cannot_hide_the_outer_value(state, vault, layout):
    token = "ghp_" + "A" * 40
    text = "see " + _OUTER
    shortened = helpers._redact_fn_uncached(token)
    assert shortened != token, "precondition: a pattern shortens the token"
    if layout == "whole-with-memo":
        content = text
        helpers._redact_fn_cached(text)
    else:
        content = [{"type": "text", "text": "see DUMMYprefix "}, {"type": "text", "text": token + " DUMMYsuffix"}]
    vault.register_vault_redaction_value(_OUTER)
    vault.register_vault_redaction_value(shortened)
    payloads = _built_stored_and_served(text, [{"role": "assistant", "content": content}])
    assert _texts(payloads[0]) == [_VAULT_MASK, _VAULT_MASK]
    assert _published_pieces(_OUTER, *payloads) == []


@pytest.mark.parametrize("memo", ["clean", "primed-before-the-registration"])
def test_markers_nested_by_registered_words_are_withheld_with_the_value(state, vault, redaction_setting, memo):
    """With "secret" and "vault" registered the Agent nests its markers; the field holding the value is withheld."""
    text = f"note {_CUT_TOKEN} and my secret"
    for word in ("secret", "vault"):
        vault.register_vault_redaction_value(word)
    if memo != "clean":
        assert "sk-ABC..." + _LONG[-4:] in helpers._redact_fn_cached(text), "precondition: the memo kept the tail"
    vault.register_vault_redaction_value(_LONG)
    payloads = _built_stored_and_served(text, [
        {"role": "assistant", "content": text}, {"role": "user", "content": "ok"},
    ])
    assert _texts(payloads[0]) == [_VAULT_MASK, _VAULT_MASK, "ok"]
    assert _published_pieces(_LONG, *payloads) == []


@pytest.mark.parametrize("words", [(), ("secret", "vault")], ids=["value-alone", "with-words-in-the-markers"])
def test_a_value_across_parts_inside_a_key_assignment_is_withheld(state, vault, redaction_setting, words):
    for word in words + (_LONG,):
        vault.register_vault_redaction_value(word)
    parts = ["my secret note MY_API_KEY=abcdefgh1234Vq7xDD", "7781Zx done"]
    payloads = _built_stored_and_served("t", [
        {"role": "user", "content": [{"type": "text", "text": p} for p in parts]},
    ])
    assert _texts(payloads[0]) == ["t", _VAULT_MASK]
    assert _published_pieces(_LONG, *payloads) == [] and "abcdefgh1234" not in json.dumps(payloads)


_IN_TOKEN = "IJKLMNOP"
_TOKENS_HOLDING_A_VALUE = {
    "openai": "sk-" + "ABCDEFGH" + _IN_TOKEN + "QRST1234",
    "github": "ghp_" + "B" * 12 + _IN_TOKEN + "C" * 16,
    "telegram": "1234567890:AAH" + _IN_TOKEN + "x" * 24,
}


@pytest.mark.parametrize("memo", ["clean", "primed-before-the-registration"])
@pytest.mark.parametrize("token_name", sorted(_TOKENS_HOLDING_A_VALUE))
def test_a_token_that_holds_a_value_is_withheld(state, registry, redaction_setting, token_name, memo):
    """Masked first, the value breaks the token's shape and its tail went out; now the field is withheld."""
    register, mask = registry
    token = _TOKENS_HOLDING_A_VALUE[token_name]
    text = f"connect {token} now"
    if memo != "clean":
        assert _IN_TOKEN not in helpers._redact_fn_cached(text), "precondition: a pattern masks the token"
    register(_IN_TOKEN)
    payloads = _built_stored_and_served(text, [
        {"role": "assistant", "content": text}, {"role": "user", "content": "ok"},
    ])
    assert _texts(payloads[0]) == [mask, mask, "ok"]
    assert _published_pieces(_IN_TOKEN, *payloads) == []
    assert token[-8:] not in json.dumps(payloads) and token[:8] not in json.dumps(payloads)


@pytest.mark.parametrize("rows", [2048, 6000])
def test_a_large_share_built_in_between_cannot_unmask_a_later_one(vault, redaction_setting, rows):
    """The memo holds the target masked before the registration; a share of ``rows`` rows holding the value is
    built in between (about half, then more than the memo's size); the target is withheld either way."""
    from api import shares

    target = "connect sk-" + "ABCDEFGH" + _IN_TOKEN + "QRST1234"
    prime = helpers._redact_fn_cached(target)
    assert "QRST1234" not in prime and _IN_TOKEN not in prime, "precondition: the memo masks the token"
    vault.register_vault_redaction_value(_IN_TOKEN)
    big = [{"role": "user", "content": f"Synthetic row {i} holds {_IN_TOKEN}"} for i in range(rows)]
    published = _snapshot("Synthetic", big)
    assert {m["content"] for m in published["messages"]} == {_VAULT_MASK}
    snapshot = _snapshot("Synthetic", [{"role": "assistant", "content": target}])
    assert snapshot["messages"][0]["content"] == _VAULT_MASK
    assert _published_pieces(_IN_TOKEN, snapshot, shares._public_share_payload(snapshot)) == []
    assert "QRST1234" not in json.dumps(snapshot)


@pytest.mark.parametrize("memo", ["clean", "primed-before-the-registration"])
@pytest.mark.parametrize("field", ["message", "title"])
def test_a_value_inside_a_redacted_path_is_withheld(state, registry, redaction_setting, memo, field):
    """The value is a directory of the workspace path the build redacts, and also occurs in the prose."""
    register, mask = registry
    value = "rvhome-off"
    workspace = state / value / "ws"
    workspace.mkdir(parents=True)
    text = f"my login is {value} and the file is {workspace}/notes.txt"
    title, content = (text, "plain words") if field == "title" else ("Synthetic", text)
    messages = [{"role": "user", "content": content}, {"role": "assistant", "content": "ok"}]
    if memo != "clean":
        _snapshot(title, messages, workspace=str(workspace))
        assert value in helpers._redact_fn_cached(text), "precondition: the memo holds the value"
    register(value)
    payloads = _built_stored_and_served(title, messages, workspace=str(workspace))
    expected = [mask, "plain words", "ok"] if field == "title" else ["Synthetic", mask, "ok"]
    assert _texts(payloads[0]) == expected
    assert _published_pieces(value, *payloads) == []
    assert str(state) not in json.dumps(payloads, ensure_ascii=False)


_REG_VALUE = "DUMMYREGISTERED98"
_REG_HEAD = "DUMMYHEAD88"
_REG_TAIL = "DUMMYTAILPRIVATE77"
_CREDENTIALS = {
    "password": "password=" + _REG_HEAD + _REG_VALUE + _REG_TAIL,
    "bearer": "Authorization: Bearer " + _REG_HEAD + _REG_VALUE + _REG_TAIL,
    "bearer-alone": "Authorization: Bearer " + _REG_VALUE,
    "url-password": "postgres://dummyuser:" + _REG_HEAD + _REG_VALUE + _REG_TAIL + "@example.invalid/db",
    "url-username": "postgres://" + _REG_VALUE + ":" + _REG_TAIL + "@example.invalid/db",
    "key-assignment": "MY_API_KEY=" + _REG_VALUE,
}


@pytest.mark.parametrize("shape", sorted(_CREDENTIALS))
def test_a_credential_holding_a_registered_value_is_withheld(state, registry, redaction_setting, shape):
    """A credential around a registered value, or a URL whose user is one: no part of it is published."""
    register, mask = registry
    register(_REG_VALUE)
    text = f"the job sent {_CREDENTIALS[shape]} and exited"
    _save_session(f"Job {_CREDENTIALS[shape]}", [
        {"role": "user", "content": "please run the job"},
        {"role": "assistant", "content": text},
    ])
    token = _publish()
    served, stored = _public_read(token), _stored(token)
    assert _texts(served) == [mask, "please run the job", mask]
    assert [m["content"] for m in stored["messages"]] == [m["content"] for m in served["messages"]]
    for secret in (_REG_VALUE, _REG_HEAD, _REG_TAIL):
        assert _published_pieces(secret, served, stored) == [], shape


def test_prose_beside_a_held_value_is_withheld_with_it_and_other_messages_keep_theirs(state, vault, monkeypatch):
    import api.config as config

    real = config.load_settings
    monkeypatch.setattr(config, "load_settings", lambda *a, **k: {**real(*a, **k), "api_redact_enabled": True})
    vault.register_vault_redaction_value(_REG_VALUE)
    instructions = "Recover the backup by selecting Restore and confirming the saved archive."
    parts = ["password=hunter2hunter2\n" + instructions + "\npassword=othersecret123\nDUMMYREGIS", "TERED98"]
    _save_session("Synthetic", [
        {"role": "assistant", "content": [{"type": "text", "text": p} for p in parts]},
        {"role": "assistant", "content": instructions + "\npassword=hunter2hunter2"},
    ])
    served = _public_read(_publish())["messages"]
    assert served[0]["content"] == _VAULT_MASK
    assert served[1]["content"].startswith(instructions + "\n")
    assert all(s not in json.dumps(served) for s in ("hunter2hunter2", "othersecret123", "DUMMYREGIS", "TERED98"))


# ── Serving a stored share ──────────────────────────────────────────────────


def test_stored_share_read_withholds_values_registered_after_publishing(
    state, vault, secret_sources, redaction_setting,
):
    from api import shares

    text = f"the field now holds {_VAULT_VALUE} and the job printed {_SOURCE_VALUE}"
    _save_session(f"Run {_VAULT_VALUE}", [
        {"role": "user", "content": text, "timestamp": 100},
        {"role": "assistant", "content": f"printed {_SOURCE_VALUE}", "timestamp": 101},
        {"role": "assistant", "content": "done", "timestamp": 102},
    ])
    token = _publish()
    assert _texts(_public_read(token)) == [f"Run {_VAULT_VALUE}", text, f"printed {_SOURCE_VALUE}", "done"]
    stored = (shares.SHARES_DIR / f"{token}.json").read_bytes()

    vault.register_vault_redaction_value(_VAULT_VALUE)
    secret_sources({"DB_PASSWORD": _SOURCE_VALUE})

    share = _public_read(token)
    assert _texts(share) == [_VAULT_MASK, _VAULT_MASK, _SOURCE_MASK, "done"]
    assert [(m["role"], m["timestamp"]) for m in share["messages"]] == [
        ("user", 100), ("assistant", 101), ("assistant", 102),
    ]
    assert share["message_count"] == 3
    assert shares.load_share(token)["messages"] == share["messages"]
    assert _published_pieces(_VAULT_VALUE, share) == _published_pieces(_SOURCE_VALUE, share) == []
    # Withheld when served; the snapshot on disk is not rewritten by a read.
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
    snapshot = _snapshot("Pic", [{"role": "assistant", "content": prose}], workspace=str(workspace))
    content = snapshot["messages"][0]["content"]
    assert _embed_tag(b64) in content, "precondition: the build embedded the file"
    _save_session("Pic", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}])
    return shares.write_share_snapshot(snapshot, source_session_id=SID)["share_token"], content, b64


def test_stored_share_read_keeps_a_genuine_embedded_image(state, vault):
    """An image the build embedded is served as written when no registered value occurs in its message."""
    token, content, b64 = _built_share_with_image(state, "look MEDIA:pic.png here")
    vault.register_vault_redaction_value("DUMMYnotinimage")
    assert _public_read(token)["messages"][0]["content"] == content


@pytest.mark.parametrize("where", ["prose", "image-data"])
def test_stored_share_read_withholds_a_message_whose_prose_or_image_data_holds_a_value(state, registry, where):
    register, mask = registry
    token, content, b64 = _built_share_with_image(state, f"look MEDIA:pic.png and {_VAULT_VALUE}")
    value = _VAULT_VALUE if where == "prose" else b64[24:36]
    assert content.count(value) == 1, "precondition: the value occurs once"
    register(value)
    share = _public_read(token)
    assert share["messages"][0]["content"] == mask
    assert _published_pieces(value, share) == []


@pytest.mark.parametrize("complete", [True, False], ids=["complete-tag", "unfinished-tag"])
def test_stored_share_read_withholds_a_hand_written_embed_tag_holding_a_value(state, registry, complete):
    """Text shaped like the embed tag, with a PNG signature in its data, is checked like any text."""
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
    assert _public_read(token)["messages"][0]["content"] == mask


@pytest.mark.parametrize("where", ["prose-into-tag", "image-data-into-tag"])
def test_a_value_across_an_embed_tag_boundary_is_withheld_on_read(state, registry, where):
    register, mask = registry
    token, content, b64 = _built_share_with_image(state, "DUMMYprefixMEDIA:pic.png")
    value = 'DUMMYprefix<img src="data:' if where == "prose-into-tag" else b64[-8:] + '" class="msg'
    assert content.count(value) == 1, "precondition: the build wrote the value across the tag boundary"
    register(value)
    assert _public_read(token)["messages"][0]["content"] == mask


@pytest.mark.parametrize("where", ["prose-into-tag", "image-data-into-tag"])
def test_a_value_across_the_embed_tag_the_build_generates_is_withheld(state, registry, redaction_setting, where):
    """The original text does not hold the value; the text as published does, so it is withheld."""
    register, mask = registry
    workspace = state / "ws"
    workspace.mkdir()
    (workspace / "pic.png").write_bytes(_png_bytes())
    b64 = base64.b64encode(_png_bytes()).decode()
    expected = "DUMMYprefix" + _embed_tag(b64)
    value = 'DUMMYprefix<img src="data:' if where == "prose-into-tag" else b64[-8:] + '" class="msg'
    assert expected.count(value) == 1
    register(value)
    messages = [{"role": "assistant", "content": "DUMMYprefixMEDIA:pic.png"}, {"role": "user", "content": "ok"}]
    snapshot = _snapshot("Pic", messages, workspace=str(workspace))
    assert [m["content"] for m in snapshot["messages"]] == [mask, "ok"]


def test_a_value_across_a_redacted_path_in_the_title_is_withheld(state, registry, redaction_setting):
    """A value spanning the title text and the path marker the build writes withholds the title."""
    register, mask = registry
    workspace = state / "ws"
    workspace.mkdir()
    register("DUMMYrun [redacted")
    snapshot = _snapshot(f"DUMMYrun {workspace}", [{"role": "user", "content": "hi"}], workspace=str(workspace))
    assert snapshot["title"] == mask


@pytest.mark.parametrize("prefix", ["X", "_", "meta"])
def test_stored_share_read_withholds_data_uri_lookalikes(state, registry, prefix):
    """Prose that looks like image data is checked on read, in the title and in messages."""
    register, mask = registry
    text = f"{prefix}data:image/png;base64,{_VAULT_VALUE}"
    _save_session(text, [
        {"role": "user", "content": text, "timestamp": 100},
        {"role": "assistant", "content": "ok", "timestamp": 101},
    ])
    token = _publish()
    assert _texts(_public_read(token)) == [text, text, "ok"], "precondition: the build keeps the text"
    register(_VAULT_VALUE)
    assert _texts(_public_read(token)) == [mask, mask, "ok"]


def test_stored_list_content_is_served_as_written(state, vault):
    """Only text a build writes is checked on read; a stored list content is served as written, as before."""
    from api import shares

    listed = [{"type": "text", "text": "listed words"}]
    _save_session("t", [{"role": "user", "content": "hi"}])
    token = shares.write_share_snapshot(
        {"title": "t", "messages": [{"role": "user", "content": listed}], "message_count": 1}, source_session_id=SID,
    )["share_token"]
    vault.register_vault_redaction_value("listed")
    assert _public_read(token)["messages"] == [{"role": "user", "content": listed}]


@pytest.mark.parametrize("vault_words, source_words", [
    (("secret", "vault"), ()),
    (("vault",), ("redacted",)),
    (("source",), ("redacted",)),
], ids=["secret+vault", "vault-vault+source-redacted", "vault-source+source-redacted"])
def test_registered_words_inside_the_markers_withhold_once_and_reads_change_nothing(
    vault, secret_sources, redaction_setting, vault_words, source_words,
):
    from api import shares

    for word in vault_words:
        vault.register_vault_redaction_value(word)
    if source_words:
        secret_sources({f"DB_PASSWORD_{i}": word for i, word in enumerate(source_words)})
    text = "my secret is in the vault source, redacted"
    snapshot = _snapshot(text, [{"role": "user", "content": text}, {"role": "user", "content": "hello"}])
    assert _texts(snapshot) == [_VAULT_MASK, _VAULT_MASK, "hello"]
    payload = snapshot
    for _ in range(3):  # a read, and a read fed back as the stored snapshot, change nothing
        payload = {**snapshot, **shares._public_share_payload(payload)}
        assert _texts(payload) == _texts(snapshot)


def test_a_stored_marker_is_served_as_written_whatever_registry_holds_a_word_in_it(state, vault, secret_sources):
    """A withheld field reads back as written, also when a registry registered later holds a word of its marker."""
    from api import shares

    secret_sources({"DB_PASSWORD": _SOURCE_VALUE})
    snapshot = _snapshot("t", [{"role": "user", "content": f"printed {_SOURCE_VALUE}"}])
    assert snapshot["messages"][0]["content"] == _SOURCE_MASK
    vault.register_vault_redaction_value("secret")  # occurs in both markers
    assert shares._public_share_payload(snapshot)["messages"][0]["content"] == _SOURCE_MASK


@pytest.mark.parametrize("text, held", [
    ("x D.*+?[x](y)|z^$\\ end", True),
    ("x Daaaa(y)z end", False),
], ids=["literal-value", "text-a-pattern-would-match"])
def test_a_value_matches_literally(vault, text, held):
    vault.register_vault_redaction_value("D.*+?[x](y)|z^$\\")
    published = _texts(_snapshot("t", [{"role": "user", "content": text}]))[1]
    assert published == (_VAULT_MASK if held else text)


# ── Short registered values never rewrite the schema ────────────────────────

_SCHEMA_WORDS = ("user", "assistant", "text", "type", "role", "content")


def test_short_registered_values_leave_roles_and_types_intact(state, vault, redaction_setting):
    """Registering ordinary words that equal schema values keeps the share valid.

    Prose that holds one is withheld, as for any registered value: a
    registered value has no minimum length. Roles, part types and timestamps
    stay as they are.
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
        {"role": "assistant", "content": _VAULT_MASK, "timestamp": 101},
    ]
    assert snapshot["title"] == "Hello" and snapshot["message_count"] == 2

    _save_session("Hello", messages)
    share = _public_read(_publish())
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
    """A role, a part type or a hidden-row stamp that holds a registered value is taken from the source message.

    With a plugin pattern registered, redact_session_data sends roles and part
    types through the Agent, which masks a registered "user" or "text". The
    in-app response keeps that behaviour; a share must still build and read.
    """
    for word in ("user", "text", "wakeup"):
        vault.register_vault_redaction_value(word)
    image = {"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}}
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "hello"}], "timestamp": 100},
        {"role": "assistant", "content": "the user said hi", "timestamp": 101},
        {"role": "user", "content": [{"type": "text", "text": "hel"}, image, {"type": "text", "text": "lo"}]},
        {"role": "user", "content": [{"type": "text", "text": "the "}, image, {"type": "text", "text": "user said"}]},
        {"role": "user", "content": "internal handoff", "_source": "delegation_wakeup"},
    ]
    if redaction_setting:
        walked = helpers.redact_session_data({"messages": messages})["messages"]
        assert walked[0]["role"] == _VAULT_MASK, "precondition: the walker masks the role here"
        assert walked[2]["content"][0]["type"] == _VAULT_MASK, "precondition: and the part type"
        assert walked[4]["_source"] != "delegation_wakeup", "precondition: and the hidden-row stamp"

    expected = [
        {"role": "user", "content": "hello", "timestamp": 100},
        {"role": "assistant", "content": _VAULT_MASK, "timestamp": 101},
        {"role": "user", "content": "hello"},
        {"role": "user", "content": _VAULT_MASK},
    ]
    assert _snapshot("Hello", messages)["messages"] == expected
    _save_session("Hello", messages)
    share = _public_read(_publish())
    assert share["messages"] == expected and share["message_count"] == 4


def test_in_app_session_response_does_not_use_the_share_check(state, vault, monkeypatch):
    """The in-app session JSON keeps master's behaviour: the share-only check never runs there."""
    from api import shares

    calls = []
    monkeypatch.setattr(shares, "_VALUE_REGISTRIES", (("«x»", lambda t: calls.append(t) or False),))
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


# ── Rows the walk can't pair with the originals ─────────────────────────────


@pytest.fixture
def unpaired_walk(monkeypatch):
    """The walk returns one row more than the session holds."""
    from api import shares

    walk = shares.redact_session_data
    monkeypatch.setattr(shares, "redact_session_data", lambda session: {
        **walk(session), "messages": list(walk(session).get("messages") or []) + [{"role": "user", "content": "extra"}],
    })


def test_unpaired_rows_are_all_withheld_when_a_row_holds_a_value(vault, unpaired_walk):
    vault.register_vault_redaction_value(_REG_VALUE)
    messages = [{"role": "user", "content": f"it holds {_REG_VALUE}"}, {"role": "user", "content": "ok"}]
    assert [m["content"] for m in _snapshot("t", messages)["messages"]] == [_VAULT_MASK] * 3


def test_unpaired_rows_without_a_value_are_published_as_before(vault, unpaired_walk, no_registries):
    vault.register_vault_redaction_value(_REG_VALUE)
    messages = [{"role": "user", "content": "password=hunter2hunter2"}, {"role": "user", "content": "ok"}]
    published = _snapshot("t", messages)
    assert [m["content"] for m in published["messages"]][1:] == ["ok", "extra"]
    no_registries()
    assert _snapshot("t", messages) == published


def test_rows_held_as_a_tuple_are_checked_like_a_list(vault):
    vault.register_vault_redaction_value(_REG_VALUE)
    messages = ({"role": "user", "content": f"it holds {_REG_VALUE}"}, {"role": "assistant", "content": "ok"})
    assert [m["content"] for m in _snapshot("t", messages)["messages"]] == [_VAULT_MASK, "ok"]


# ── Agents without the registries or their value lists ──────────────────────


def test_agent_without_the_scrubbers_binds_no_registry():
    from api import shares

    no_scrubbers = {"agent.redact": types.ModuleType("agent.redact"), "agent.redact_secret_sources": None}
    with mock.patch.dict(sys.modules, no_scrubbers):
        assert shares._bind_registries() == ()


def test_agent_with_only_the_vault_scrubber_has_it_decide(monkeypatch):
    """An Agent with the vault scrubber but not the value list: the scrubber, called directly, decides."""
    from api import shares

    redact = types.ModuleType("agent.redact")
    redact.redact_registered_vault_values = lambda text: text.replace("DUMMYONLY", "[v]")
    with mock.patch.dict(sys.modules, {"agent.redact": redact, "agent.redact_secret_sources": None}):
        registries = shares._bind_registries()
    assert [marker for marker, _ in registries] == [_VAULT_MASK]
    monkeypatch.setattr(shares, "_VALUE_REGISTRIES", registries)
    snapshot = _snapshot("DUMMYONLY", [
        {"role": "user", "content": "plain DUMMYONLY words"}, {"role": "user", "content": "ok"},
    ])
    assert _texts(snapshot) == [_VAULT_MASK, _VAULT_MASK, "ok"]


def test_without_the_value_lists_the_scrubber_withholds_at_build_and_on_read(state, vault, redaction_setting,
                                                                               monkeypatch):
    """The Agent's scrubber alone, as an older Agent has it: values withhold, marker text holding one too."""
    from api import shares

    monkeypatch.setattr(shares, "_VALUE_REGISTRIES", (
        shares._registry(vault.redact_registered_vault_values, None, None, _VAULT_MASK),
    ))
    late = _snapshot("Plain", [{"role": "user", "content": f"late {_VAULT_VALUE}"}, {"role": "user", "content": "ok"}])
    vault.register_vault_redaction_value(_VAULT_VALUE)
    assert _texts(shares._public_share_payload(late)) == ["Plain", _VAULT_MASK, "ok"]
    messages = [
        {"role": "user", "content": [{"type": "text", "text": _VAULT_VALUE[:5]}, {"type": "text", "text": _VAULT_VALUE[5:]}]},
        {"role": "assistant", "content": "ok"},
    ]
    payloads = _built_stored_and_served(f"Run {_VAULT_VALUE}", messages)
    assert _texts(payloads[0]) == [_VAULT_MASK, _VAULT_MASK, "ok"]
    assert _published_pieces(_VAULT_VALUE, *payloads) == []
    vault.register_vault_redaction_value("secret")
    stored = {"title": "t", "messages": [
        {"role": "user", "content": f"see {_VAULT_MASK}xyz"}, {"role": "user", "content": _VAULT_MASK},
    ]}
    assert _texts(shares._public_share_payload(stored)) == ["t", _VAULT_MASK, _VAULT_MASK]


def test_share_builds_and_reads_without_the_registries(state, redaction_setting, no_registries):
    """An Agent that has neither registry: the share works and reads as before."""
    no_registries()
    text = f"the field now holds {_VAULT_VALUE} ok"
    marked = "see https://example.invalid/ then ghp_" + "A" * 40
    _save_session("Plain title", [
        {"role": "user", "content": [{"type": "text", "text": text}], "timestamp": 100},
        {"role": "assistant", "content": marked, "timestamp": 101},
    ])
    share = _public_read(_publish())
    assert share["title"] == "Plain title"
    assert share["messages"] == [
        {"role": "user", "content": text, "timestamp": 100},
        {"role": "assistant", "content": helpers._redact_fn_uncached(marked), "timestamp": 101},
    ]
    assert "ghp_" + "A" * 40 not in json.dumps(share)


# ── The owner's profile ─────────────────────────────────────────────────────
# The Agent keeps registered values per profile home. A share is checked
# against the registries of the profile that owns the conversation, at build
# and on every anonymous read, whatever profile the process's HERMES_HOME
# names (here the default profile's, as the test process sets it).

_OWNER_TEXT = f"the field now holds {_VAULT_VALUE} ok"
_OTHER_VALUE = "DUMMYOTHERprof5Rt8Wq"


def test_named_owner_share_is_checked_against_the_owners_registry(state, owner_registry, redaction_setting):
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
    share = _public_read(token)  # anonymous: no request profile
    assert _texts(share) == [mask, mask, "done"]
    assert shares.load_share(token) == share
    assert _published_pieces(_VAULT_VALUE, share, _stored(token)) == []


def test_named_owner_from_the_request_profile_is_checked_against_its_registry(state, owner_vault):
    """A session that records no profile belongs to the request's profile; its read binds that owner again."""
    from api import shares

    session = types.SimpleNamespace(
        session_id=SID, title="Work chat", messages=[{"role": "assistant", "content": _OWNER_TEXT}],
    )
    with _request_profile(_OWNER):
        written_before = shares.build_share_snapshot(session)
    assert written_before["messages"][0]["content"] == _OWNER_TEXT and written_before["owner_profile"] == _OWNER
    owner_vault(_VAULT_VALUE)
    with _request_profile(_OWNER):
        snapshot = shares.build_share_snapshot(session)
    assert snapshot["messages"][0]["content"] == _VAULT_MASK
    # An anonymous read of the snapshot written before the registration binds the stored owner.
    assert shares._public_share_payload(written_before)["messages"][0]["content"] == _VAULT_MASK


def test_default_owner_share_is_checked_against_the_default_registry(state, vault, owner_vault, redaction_setting):
    """A default-profile share withholds the default profile's values, and no other profile's."""
    vault.register_vault_redaction_value(_VAULT_VALUE)
    owner_vault(_OTHER_VALUE)
    _save_session("Default chat", [
        {"role": "user", "content": _OWNER_TEXT, "timestamp": 100},
        {"role": "user", "content": f"another profile's {_OTHER_VALUE}", "timestamp": 101},
    ])
    token = _publish()
    expected = [_VAULT_MASK, f"another profile's {_OTHER_VALUE}"]
    assert [m["content"] for m in _stored(token)["messages"]] == expected
    assert [m["content"] for m in _public_read(token)["messages"]] == expected


def test_a_value_inside_the_marker_withholds_once(state, vault, redaction_setting):
    """With "secret" registered, a withheld text reads back as its marker, at build and on every read."""
    from api import shares

    vault.register_vault_redaction_value("secret")
    _save_session("t", [{"role": "assistant", "content": "here is secret", "timestamp": 100}])
    token = _publish()
    stored = _stored(token)
    assert stored["messages"][0]["content"] == _VAULT_MASK
    assert [_public_read(token)["messages"][0]["content"] for _ in range(3)] == [_VAULT_MASK] * 3
    payload = stored
    for _ in range(3):  # a read fed back as the stored snapshot changes nothing either
        payload = {**stored, **shares._public_share_payload(payload)}
        assert payload["messages"][0]["content"] == _VAULT_MASK


def test_the_owner_profile_is_never_published(state, owner_home):
    """The snapshot records its owner for reads; the public JSON and the share page never carry it."""
    from api import shares

    _save_session("Owned chat", [{"role": "user", "content": "plain words", "timestamp": 100}], profile=_OWNER)
    with _request_profile(_OWNER):
        token = _publish()
    assert _stored(token)["owner_profile"] == _OWNER, "internal metadata a read needs"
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
    """Pinned: a snapshot from before owners were recorded is checked against the process home's registries.

    It names no owner, so a value registered only for a named profile is not
    withheld on its read (it never was).
    """
    from api import shares

    _save_session("Legacy chat", [
        {"role": "user", "content": _OWNER_TEXT, "timestamp": 100},
        {"role": "user", "content": f"another profile's {_OTHER_VALUE}", "timestamp": 101},
    ])
    token = _publish()
    path = shares.SHARES_DIR / f"{token}.json"
    legacy = json.loads(path.read_text("utf-8"))
    legacy.pop("owner_profile", None)
    path.write_text(json.dumps(legacy), encoding="utf-8")

    vault.register_vault_redaction_value(_VAULT_VALUE)
    owner_vault(_OTHER_VALUE)
    share = _public_read(token)
    assert [m["content"] for m in share["messages"]] == [_VAULT_MASK, f"another profile's {_OTHER_VALUE}"]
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


def test_a_value_registered_for_the_owner_after_publishing_is_withheld_on_read(state, owner_vault, monkeypatch):
    """Reads use the stored owner's registry, whatever home the process or the request names."""
    from api import shares

    _save_session("Owned chat", [{"role": "user", "content": _OWNER_TEXT, "timestamp": 100}], profile=_OWNER)
    with _request_profile(_OWNER):
        token = _publish()
    assert _public_read(token)["messages"][0]["content"] == _OWNER_TEXT, "nothing registered yet"

    owner_vault(_VAULT_VALUE)
    assert _public_read(token)["messages"][0]["content"] == _VAULT_MASK
    with _request_profile("default"):
        assert shares.load_share(token)["messages"][0]["content"] == _VAULT_MASK
    other_home = state / "another-process-home"
    other_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other_home))
    assert shares.load_share(token)["messages"][0]["content"] == _VAULT_MASK


def test_the_sessions_profile_owns_the_share_over_the_requests(state, vault, owner_vault):
    """A session that records its profile is withheld for that profile's registry; the request's is masked as master masks it."""
    from api import shares

    owner_vault(_VAULT_VALUE)
    vault.register_vault_redaction_value(_OTHER_VALUE)  # the request's (default) profile
    session = types.SimpleNamespace(session_id=SID, title="t", profile=_OWNER, messages=[
        {"role": "user", "content": _OWNER_TEXT},
        {"role": "user", "content": f"the request's {_OTHER_VALUE}"},
    ])
    with _request_profile("default"):
        snapshot = shares.build_share_snapshot(session)
    assert snapshot["owner_profile"] == _OWNER
    assert [m["content"] for m in snapshot["messages"]] == [_VAULT_MASK, f"the request's {_VAULT_MASK}"]


def test_a_named_profiles_share_masks_the_server_profiles_values_as_master_does(state, owner_home, registry, redaction_setting):
    """A value of the server's own profile is masked in place in a named profile's share, as on master, not published."""
    register, mask = registry
    register(_OTHER_VALUE)  # the process's (default) profile; the owner's registries stay empty
    with _request_profile("default"):
        share = _snapshot(f"Run {_OTHER_VALUE}", [
            {"role": "user", "content": f"[alpha] value of default {_OTHER_VALUE} here"},
            {"role": "assistant", "content": "done"},
        ], profile=_OWNER)
    assert share["owner_profile"] == _OWNER
    assert _texts(share) == [f"Run {mask}", f"[alpha] value of default {mask} here", "done"]
    assert _OTHER_VALUE not in json.dumps(share)


def test_a_named_profiles_share_leaves_no_unmasked_server_value_in_the_redaction_cache(state, owner_home, vault):
    """Building a named profile's share doesn't memoize the server profile's value text unmasked."""
    vault.register_vault_redaction_value(_OTHER_VALUE)
    text = f"private key note {_OTHER_VALUE} DUMMYcacheonly41"
    assert helpers._might_contain_sensitive_text_uncached(text), "precondition: the text reaches the memoized redactor"
    with _request_profile("default"):
        _snapshot("Synthetic", [{"role": "user", "content": text}], profile=_OWNER)
        assert _OTHER_VALUE not in helpers._redact_text(text, _enabled=True)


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
    from api import profiles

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
        _save_session(f"Run {_VAULT_VALUE}", [
            {"role": "user", "content": _OWNER_TEXT, "timestamp": 100},
            {"role": "assistant", "content": "done", "timestamp": 101},
        ], profile=name)
        with _request_profile(name):
            token = _publish()
        share = _public_read(token)  # anonymous: no request profile
        assert _texts(share) == [_VAULT_MASK, _VAULT_MASK, "done"]
        assert _published_pieces(_VAULT_VALUE, share, _stored(token)) == []
    finally:
        with _as_home(resolved):
            vault.clear_vault_redaction_values()


# ── Token shapes x layouts ──────────────────────────────────────────────────

_B1_VALUE = "Vq7xDD7781Zx"
_B1_ABSENT = "Wm3yEE8892Ay"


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


# A value that overlaps a credential: (registered value, text parts).
_B1_OVERLAPS = {
    "value-ends-in-a-key-across-parts": ("DUMMYXpassword=", ["DUMMYX", "password=hunter2hunter2"]),
    "value-ends-in-sk-across-parts": ("DUMMYXsk-", ["DUMMYX", _OPENAI_TOKEN]),
    "value-ends-in-a-key-in-one-part": ("DUMMYXpassword=", ["see DUMMYXpassword=hunter2hunter2"]),
    "value-starts-inside-a-token": ("BBBBDUMMYZ", ["see ghp_" + "B" * 36, "DUMMYZ rest"]),
    "value-holds-a-token-start": ("DUMMYW ghp_BBBB", ["see DUMMYW gh", "p_" + "B" * 36]),
    "value-spans-three-parts": ("DUMMYQRS", ["see DUM", "MYQ", "RS and password=hunter2hunter2"]),
    "value-spans-three-parts-into-a-key": ("DUMMYXpassword=", ["DUMMY", "Xpass", "word=hunter2hunter2"]),
}


def _b1_cases():
    """``(name, registered value, content)`` over token shapes x layouts, and the overlap shapes."""
    for token_name, token in _B1_TOKENS.items():
        for layout, content in _b1_layouts(_B1_VALUE, token).items():
            yield f"{token_name}/{layout}", _B1_VALUE, content
    for name, (value, parts) in _B1_OVERLAPS.items():
        yield name, value, [{"type": "text", "text": part} for part in parts]


def test_every_layout_holding_a_value_is_withheld_and_the_same_text_without_it_is_unchanged(
    vault, redaction_setting, monkeypatch,
):
    """Token shapes x layouts x roles, and values that overlap a credential (ending in its key, starting inside
    it, holding its start, spanning three parts): the message holding the value is withheld and publishes no
    piece of it; the same message with an unregistered word in its place publishes as before."""
    from api import shares

    registries = shares._VALUE_REGISTRIES
    not_withheld, leaked, changed = [], [], []
    for name, value, content in _b1_cases():
        vault.clear_vault_redaction_values()
        vault.register_vault_redaction_value(value)
        absent = json.loads(json.dumps(content).replace(value, _B1_ABSENT)) if value == _B1_VALUE else None
        for role in ("user", "assistant"):
            _clear_memos()
            snapshot = _snapshot("t", [{"role": role, "content": content}])
            got = snapshot["messages"][0]["content"]
            if got != _VAULT_MASK:
                not_withheld.append((name, role, got))
            if _published_pieces(value, snapshot, shares._public_share_payload(snapshot)):
                leaked.append((name, role, got))
            if absent is None:
                continue
            _clear_memos()
            checked = _snapshot("t", [{"role": role, "content": absent}])
            monkeypatch.setattr(shares, "_VALUE_REGISTRIES", ())
            _clear_memos()
            if checked != _snapshot("t", [{"role": role, "content": absent}]):
                changed.append((name, role))
            monkeypatch.setattr(shares, "_VALUE_REGISTRIES", registries)
    assert not_withheld == [], "\n".join(map(ascii, not_withheld))
    assert leaked == [], "\n".join(map(ascii, leaked))
    assert changed == [], changed


@pytest.mark.parametrize("crossing", [False, True], ids=["value-in-a-part", "value-across-parts"])
def test_a_long_message_holding_a_registered_value_builds_quickly(vault, redaction_setting, crossing):
    """2,000 parts, 1 MB: the cost grows with the text, not with parts times text."""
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
    assert published == _VAULT_MASK
    assert elapsed < 1.0, f"{elapsed:.2f}s"


@pytest.fixture
def plugin_patterns():
    """The Agent's plugin redaction patterns, reset before and after."""
    redact = pytest.importorskip("agent.redact", reason="hermes-agent not installed")
    if not all(hasattr(redact, n) for n in ("register_redaction_patterns", "_reset_plugin_redaction_patterns")):
        pytest.skip("installed agent.redact has no plugin redaction patterns")
    redact._reset_plugin_redaction_patterns()
    yield redact
    redact._reset_plugin_redaction_patterns()


_SCHEMA_ROWS = {
    "role": [{"role": "user", "content": "Visible question"}, {"role": "assistant", "content": "Visible answer"}],
    "type": [{"role": "user", "content": [{"type": "text", "text": "Visible question"}]},
             {"role": "assistant", "content": "Visible answer"}],
    "_source": [{"role": "user", "content": "Public question"},
                {"role": "user", "content": "DUMMYPRIVATEHANDOFF98", "_source": "delegation_wakeup"}],
}


def _assert_schema_kept(schema, share):
    published = json.dumps(share)
    if schema == "_source":
        assert _texts(share)[1:] == ["Public question"]
        assert "DUMMYPRIVATEHANDOFF98" not in published
    else:
        assert [m["role"] for m in share["messages"]] == ["user", "assistant"]
        assert "Visible question" in published and "Visible answer" in published


@pytest.mark.parametrize("schema", ["role", "type", "_source"])
def test_a_schema_field_masked_by_an_earlier_registration_keeps_the_transcript(vault, plugin_patterns, schema):
    plugin_patterns.register_redaction_patterns([r"dummyplugin_[a-z0-9]{24}"], source="test")
    word = {"role": "user", "type": "text", "_source": "wakeup"}[schema]
    original = "delegation_wakeup" if schema == "_source" else word
    vault.register_vault_redaction_value(word)
    primed = helpers._redact_text(original, _enabled=True)
    assert primed != original
    vault.clear_vault_redaction_values()
    _assert_schema_kept(schema, _snapshot("Synthetic", _SCHEMA_ROWS[schema]))


@pytest.mark.parametrize("schema,pattern", [("role", r"user"), ("type", r"text"), ("_source", r"delegation_wakeup")])
def test_a_schema_field_a_plugin_pattern_matches_keeps_the_transcript(plugin_patterns, schema, pattern):
    plugin_patterns.register_redaction_patterns([pattern], source="test")
    _assert_schema_kept(schema, _snapshot("Synthetic", _SCHEMA_ROWS[schema]))
