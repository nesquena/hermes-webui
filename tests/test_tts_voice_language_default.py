"""Language-aware Edge voice defaults for /api/tts.

Covers the three behaviours the fix adds, plus the two regressions a review
reproduced on the first head:

* an omitted voice is picked from the text's language (it -> Elsa, en -> Ava);
* the configured default is read through the profile-expanded loader, so a
  ``${VAR}`` reference resolves and an unresolved one degrades instead of
  reaching the allowlist literally;
* the lookup happens INSIDE the Edge branch — an OpenAI/ElevenLabs request and
  a playback-profile rejection never read Edge (or any profile) config.

Same in-process fake-handler pattern as test_issue2931_edge_tts_endpoint.py;
edge_tts is stubbed, so nothing here touches the network.
"""
import io
import json
import sys
from types import SimpleNamespace

import pytest

import api.routes as routes


class _FakeHandler:
    def __init__(self, body: bytes, command: str = "POST", headers=None, client="1.2.3.4"):
        self.command = command
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.headers = headers or {}
        self.headers.setdefault("Content-Length", str(len(body)))
        self.client_address = (client, 12345)
        self.status = None
        self.sent_headers = {}

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.sent_headers[key] = value

    def end_headers(self):
        pass

    def payload(self):
        try:
            return json.loads(self.wfile.getvalue().decode("utf-8"))
        except Exception:
            return None


def _post(body_dict, **kw):
    return _FakeHandler(json.dumps(body_dict).encode(), **kw)


def _reset_limiter():
    if hasattr(routes._handle_tts, "_tts_limiter"):
        del routes._handle_tts._tts_limiter


@pytest.fixture(autouse=True)
def _fresh_tts_limiter(monkeypatch):
    import api.auth as _auth

    monkeypatch.setattr(_auth, "is_auth_enabled", lambda: False)
    monkeypatch.setattr(routes, "is_auth_enabled", lambda: False, raising=False)
    monkeypatch.delenv("HERMES_WEBUI_TRUST_FORWARDED_FOR", raising=False)
    _reset_limiter()
    yield
    _reset_limiter()


def _stub_edge_tts(monkeypatch, captured):
    class FakeCommunicate:
        def __init__(self, text, voice, **kwargs):
            captured["text"] = text
            captured["voice"] = voice

        def stream_sync(self):
            yield {"type": "audio", "data": b"abc"}

    monkeypatch.setitem(sys.modules, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate))


def _patch_profile_config(monkeypatch, cfg):
    """Serve ``cfg`` from the same loader the endpoint must use."""
    import api.profiles as profiles

    monkeypatch.setattr(profiles, "load_profile_config", lambda home, env=None: cfg)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: "/tmp/fake-profile")


# ── language detection ────────────────────────────────────────────────────


# Ordinary Italian replies made only of weak and shared words. Frozen master
# read them as Italian; the configured it voice must keep reading them.
_WEAK_PAIR_ITALIAN_REPLIES = [
    "Come la vedi?",
    "Il test con la build.",
]


# Spanish replies whose only Italian-looking words are the verb "come"
# (eats) and an article Spanish shares with Italian.
_SPANISH_COME_REPLIES = [
    "Come una manzana.",
    "Come la paella.",
    "Come un poco de pan.",
]


# Italian questions whose only Italian-looking words are "come" (how) and
# words Italian shares with Spanish or French, with "come" opening the
# question, after a comma or inside it.
_ITALIAN_COME_QUESTIONS = [
    "Come va la build?",
    "Ciao, come va la build?",
    "Dimmi come va la build?",
    "Ok. Dimmi come va la build?",
]


# English questions with the verb "come", an English word that votes, and a
# word that lowercases to one Italian shares with French or Spanish.
_ENGLISH_COME_QUESTIONS = [
    "Can we come to LA?",
    "Can I come to LA?",
]


# Italian replies opening with a quotation mark ('...', ‘...’ and ’...’),
# at the start of the text, after a line break or in the middle of a sentence.
_QUOTED_ITALIAN_REPLIES = [
    "'La build non passa.'",
    "'Il file non passa.'",
    "‘La build non passa.’",
    "‘Il file non passa.’",
    "’La build non passa.’",
    "Ho scritto 'la build non passa' nel ticket.",
    "Risposta:\n'La build non passa.'",
    "Errore: 'la build non passa'.",
]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Ciao, come stai oggi? Questo è un test della voce italiana.", "it"),
        ("The build is green and I will merge it now.", "en"),
        ("Fatto, riavviato il servizio e ora è attivo.", "it"),
        ("Ok", ""),
        ("Sì", ""),
        # #9065: French, Spanish and Portuguese no longer vote Italian.
        ("Le chat est là, et la maison est très belle.", ""),
        ("La casa es muy grande y tiene un jardín con flores.", ""),
        ("Ela é uma pessoa muito boa e você sabe disso.", ""),
        ("Il est allé à la maison avec son ami.", ""),
        ("Nous avons déjà réglé la connexion et la configuration.", ""),
        ("Ella ha estado en la casa todo el día con su familia.", ""),
        ("He encontrado un error en la función del inicio.", ""),
        ("Ele já fez o almoço na casa da avó.", ""),
        ("Alle Dateien wurden gespeichert. Alle Dienste laufen wieder.", ""),
        ("Alla filer har sparats och alla tjänster körs igen.", ""),
        # Shared la/le/un/una/con back up only a strongly Italian word.
        ("Il a fini la configuration.", ""),
        ("Di la verdad con una sonrisa.", ""),
        ("Lo hago con una herramienta.", ""),
        ("Cosa hago con una herramienta?", ""),
        ("Cuando la build termina?", ""),
        # Weak + shared words that one other language also uses together.
        ("Il voit la build.", ""),
        ("Lo veo con la build.", ""),
        ("Come with the build.", "en"),
        # Spanish and Portuguese "come" is the verb "eats": with a shared
        # article it is no Italian-only pair.
        *[(text, "") for text in _SPANISH_COME_REPLIES],
        ("Come uma maçã.", ""),
        # Spanish opens a question with "¿" and spells "how" as "cómo".
        ("¿Come la paella?", ""),
        ("¿Cómo la ves?", ""),
        # An unaccented "come" in a question without "¿" is the Italian "how",
        # wherever it stands in the question.
        *[(text, "it") for text in _ITALIAN_COME_QUESTIONS],
        # With an English word voting, "come" in a question can be the
        # English verb, so "LA" lowercased to the shared "la" stays weak.
        *[(text, "") for text in _ENGLISH_COME_QUESTIONS],
        ("Quando a build termina?", ""),
        ("Je ne sais pas, non, la build est verte.", ""),
        # French "non" as interjection before punctuation does not anchor Italian backup.
        ("Non, le service fonctionne.", ""),
        ("Non, la connexion fonctionne.", ""),
        ("Non, la compilation fonctionne.", ""),
        # Accented foreign markers survive tokenization: não blocks the backup.
        ("Ho letto la guida, não entendi.", ""),
        # ...while short Italian replies that lost la/un/con still vote Italian.
        *[(text, "it") for text in [
            "La connessione è stata ripristinata.",
            "Ho aggiornato la configurazione e riavviato il server.",
            "Ho trovato un errore nella funzione di login.",
            "Fatto! Ho sistemato il bug con una patch.",
            "Ecco la configurazione aggiornata.",
            "Le modifiche sono pronte.",
            "Va bene, procedo con le modifiche.",
            "Perfetto, la build è verde.",
            "Lo faccio con una patch.",
            "Cosa faccio con una patch?",
            "Quando la build termina?",
            "La connessione non funziona.",
            "La build non passa.",
            "Non la trovo.",
            "Non le vedo.",
            "La patch è su GitHub.",
            "Questa cache tiene le sessioni.",
            "C'è un errore.",
            "C'è un problema con la build.",
            "Non c'è problema.",
            "Dov'è il file?",
            "Com'è andata la build?",
            "Perché fallisce sempre?",
            "Con la nuova patch funziona.",
            # Only weak and shared words, but no other language uses them
            # together: come (it/en) + la, il (it/fr) + con (it/es).
            *_WEAK_PAIR_ITALIAN_REPLIES,
        ]],
        # Splitting on the apostrophe must not make French elisions vote Italian.
        ("C'est la configuration.", ""),
        ("Qu'il a déjà la connexion.", ""),
        ("Le marché est fermé.", ""),
        # A French elision (s'il, qu'il, lorsqu'il, d'un...) leaves weak Italian
        # tokens; two of them must not win the final vote on their own.
        *[(text, "") for text in [
            "S'il accepte, dites-lui qu'il peut commencer.",
            "S’il accepte, dites-lui qu’il peut commencer.",
            "Qu'il vienne s'il peut.",
            "Lorsqu'il arrive, dites-lui qu'il attende.",
            "D'accord, s'il le faut, qu'il le fasse.",
            "Je pense qu'il faut le redémarrer s'il bloque.",
            "Puisqu'il le dit, qu'il le fasse.",
            "L'erreur n'apparaît que s'il redémarre.",
        ]],
        # Italian elisions still vote.
        ("L'errore è stato corretto.", "it"),
        ("Dell'errore ho già parlato.", "it"),
        ("Nell'ultima build l'errore non c'è.", "it"),
        # An opening quotation mark is no elision: the quoted first word votes.
        *[(text, "it") for text in _QUOTED_ITALIAN_REPLIES],
        ("", ""),
    ],
)
def test_detect_text_lang(text, expected):
    assert routes._detect_text_lang(text) == expected


# ── default voice resolution ──────────────────────────────────────────────


def test_omitted_voice_is_italian_for_italian_text(monkeypatch):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "it-IT-ElsaNeural"}}})
    assert routes._default_edge_voice("Questo è un test con abbastanza parole.") == "it-IT-ElsaNeural"


def test_omitted_voice_is_english_for_english_text(monkeypatch):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "it-IT-ElsaNeural"}}})
    assert routes._default_edge_voice("This is a test with enough words here.") == "en-US-AvaNeural"


def test_per_language_config_wins_over_builtin(monkeypatch):
    cfg = {"tts": {"edge": {"voices": {"it": "it-IT-IsabellaNeural"}}}}
    _patch_profile_config(monkeypatch, cfg)
    assert routes._default_edge_voice("Questo è un test con abbastanza parole.") == "it-IT-IsabellaNeural"


def test_unresolved_env_reference_is_treated_as_absent(monkeypatch):
    # load_profile_config leaves an unresolvable ${VAR} literal; forwarding it
    # would trip the allowlist, so it must degrade to the built-in default.
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "${REVIEW_VOICE}"}}})
    assert routes._default_edge_voice("Ok") == "en-US-AvaMultilingualNeural"


@pytest.mark.parametrize("cfg", [{}, {"tts": "edge"}, {"tts": {"edge": True}}, {"tts": {"edge": {"voice": 7}}}])
def test_malformed_config_shapes_never_crash(monkeypatch, cfg):
    _patch_profile_config(monkeypatch, cfg)
    assert routes._default_edge_voice("Ok") == "en-US-AvaMultilingualNeural"


# #9065: a configured voice outranks the built-in per-language defaults,
# unless it speaks the other language the detector knows.


@pytest.mark.parametrize(
    "text",
    [
        "Le chat est là, et la maison est très belle.",
        # Detected as Italian, still read with the configured French voice:
        # the detector cannot tell French from Italian reliably.
        "Questo è un test con abbastanza parole.",
        "Ok",
    ],
)
def test_configured_voice_in_another_language_always_wins(monkeypatch, text):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "fr-FR-DeniseNeural"}}})
    assert routes._default_edge_voice(text) == "fr-FR-DeniseNeural"


def test_configured_english_voice_yields_to_italian_text(monkeypatch):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "en-US-GuyNeural"}}})
    assert routes._default_edge_voice("Questo è un test con abbastanza parole.") == "it-IT-ElsaNeural"
    assert routes._default_edge_voice("This is a test with enough words here.") == "en-US-GuyNeural"


def test_configured_multilingual_voice_always_wins(monkeypatch):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "en-US-AndrewMultilingualNeural"}}})
    assert (
        routes._default_edge_voice("Questo è un test con abbastanza parole.")
        == "en-US-AndrewMultilingualNeural"
    )


def test_per_language_config_wins_over_configured_voice(monkeypatch):
    cfg = {"tts": {"edge": {"voice": "fr-FR-DeniseNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}}
    _patch_profile_config(monkeypatch, cfg)
    assert routes._default_edge_voice("Questo è un test con abbastanza parole.") == "it-IT-IsabellaNeural"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("La casa es muy grande y tiene un jardín con flores.", "en-US-AvaMultilingualNeural"),
        ("Ok", "en-US-AvaMultilingualNeural"),
        ("Questo è un test con abbastanza parole.", "it-IT-ElsaNeural"),
        ("This is a test with enough words here.", "en-US-AvaNeural"),
        ("C'è un errore.", "it-IT-ElsaNeural"),
        ("C'è un problema con la build.", "it-IT-ElsaNeural"),
        ("Non c'è problema.", "it-IT-ElsaNeural"),
        ("Dov'è il file?", "it-IT-ElsaNeural"),
        ("Com'è andata la build?", "it-IT-ElsaNeural"),
        ("Perché fallisce sempre?", "it-IT-ElsaNeural"),
        ("Con la nuova patch funziona.", "it-IT-ElsaNeural"),
    ],
)
def test_no_configured_voice(monkeypatch, text, expected):
    _patch_profile_config(monkeypatch, {})
    assert routes._default_edge_voice(text) == expected


# ── handler: ordering regressions ─────────────────────────────────────────


def _fail_if_called(*_a, **_kw):
    raise AssertionError("Edge voice resolution ran where it must not")


def _deny_provider_credentials(monkeypatch, *keys):
    """Make the missing-key precondition explicit instead of environmental.

    The credential check falls back to ``_load_env_file(profile_home/".env")``
    when the variable is unset, so clearing ``os.environ`` alone is not
    isolation: a real key on the host would let the request reach provider I/O
    (measured: with ``OPENAI_API_KEY`` set, the handler resolves the provider
    host and raises before this test's 503 assertion). Clear every key the
    branch reads and stub the env-file loader, as
    ``tests/test_issue4982_openai_tts.py`` does.
    """
    import api.onboarding as onboarding

    for key in keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(onboarding, "_load_env_file", lambda *_a, **_kw: {})


def test_openai_request_never_reads_edge_config(monkeypatch):
    monkeypatch.setattr(routes, "_default_edge_voice", _fail_if_called)
    _deny_provider_credentials(monkeypatch, "OPENAI_API_KEY", "VOICE_TOOLS_OPENAI_KEY")
    h = _post({"text": "hello", "engine": "openai"}, client="10.42.0.1")
    routes._handle_tts(h, None)
    # No OpenAI credential anywhere: the request stops at the credential check.
    assert h.status == 503, h.payload()
    assert "OpenAI API key not configured" in (h.payload() or {}).get("error", "")


def test_elevenlabs_request_never_reads_edge_config(monkeypatch):
    monkeypatch.setattr(routes, "_default_edge_voice", _fail_if_called)
    _deny_provider_credentials(monkeypatch, "ELEVENLABS_API_KEY")
    h = _post({"text": "hello", "engine": "elevenlabs"}, client="10.42.0.2")
    routes._handle_tts(h, None)
    assert h.status == 503, h.payload()
    assert "ELEVENLABS_API_KEY not configured" in (h.payload() or {}).get("error", "")


def test_profile_mismatch_is_409_without_reading_config(monkeypatch):
    monkeypatch.setattr(routes, "_default_edge_voice", _fail_if_called)
    import api.profiles as profiles

    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "alpha")
    monkeypatch.setattr(profiles, "_profiles_match", lambda a, b: False)
    h = _post({"text": "hello", "profile": "beta"}, client="10.42.0.3")
    routes._handle_tts(h, None)
    assert h.status == 409


# ── handler: end-to-end default selection ─────────────────────────────────


def test_omitted_voice_synthesizes_in_italian(monkeypatch):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "it-IT-ElsaNeural"}}})
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": "Questo è un test con abbastanza parole italiane."}, client="10.42.1.1")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "it-IT-ElsaNeural"


def test_omitted_voice_synthesizes_in_english(monkeypatch):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "it-IT-ElsaNeural"}}})
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": "This is a test with enough English words."}, client="10.42.1.2")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "en-US-AvaNeural"


_SHORT_ITALIAN_REPLIES = [
    "La connessione è stata ripristinata.",
    "Ho aggiornato la configurazione e riavviato il server.",
    "Ho trovato un errore nella funzione di login.",
    "Fatto! Ho sistemato il bug con una patch.",
    "Le modifiche sono pronte.",
    "Va bene, procedo con le modifiche.",
    "Perfetto, la build è verde.",
    "Lo faccio con una patch.",
    "Cosa faccio con una patch?",
    "Quando la build termina?",
    "La connessione non funziona.",
    "La build non passa.",
    "Non la trovo.",
    "Non le vedo.",
    "La patch è su GitHub.",
    "Questa cache tiene le sessioni.",
    "C'è un errore.",
    "C'è un problema con la build.",
    "Non c'è problema.",
    "Dov'è il file?",
    "Com'è andata la build?",
    "Perché fallisce sempre?",
    "Con la nuova patch funziona.",
    *_WEAK_PAIR_ITALIAN_REPLIES,
]


@pytest.mark.parametrize("text", _SHORT_ITALIAN_REPLIES)
def test_short_italian_reply_uses_configured_italian_voice(monkeypatch, text):
    cfg = {"tts": {"edge": {"voice": "en-US-GuyNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}}
    _patch_profile_config(monkeypatch, cfg)
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client="10.42.1.4")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "it-IT-IsabellaNeural"


def test_english_reply_keeps_configured_voice_next_to_italian_entry(monkeypatch):
    cfg = {"tts": {"edge": {"voice": "en-US-GuyNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}}
    _patch_profile_config(monkeypatch, cfg)
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": "The connection was restored and the server is up."}, client="10.42.1.5")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "en-US-GuyNeural"


@pytest.mark.parametrize(
    "text",
    ["Lo hago con una herramienta.", "Cosa hago con una herramienta?", "Ho letto la guida, não entendi."],
)
def test_foreign_reply_does_not_take_the_italian_entry(monkeypatch, text):
    cfg = {"tts": {"edge": {"voice": "en-US-GuyNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}}
    _patch_profile_config(monkeypatch, cfg)
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client="10.42.1.6")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "en-US-GuyNeural"


_FRENCH_NON_REPLIES = [
    "Non, le service fonctionne.",
    "Non, la connexion fonctionne.",
    "Non, la compilation fonctionne.",
]


@pytest.mark.parametrize("text", _QUOTED_ITALIAN_REPLIES)
@pytest.mark.parametrize(
    "cfg, expected",
    [
        ({}, "it-IT-ElsaNeural"),
        (
            {"tts": {"edge": {"voice": "en-US-GuyNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}},
            "it-IT-IsabellaNeural",
        ),
    ],
)
def test_quoted_italian_reply_selects_an_italian_voice(monkeypatch, text, cfg, expected):
    _patch_profile_config(monkeypatch, cfg)
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client="10.42.1.10")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == expected


@pytest.mark.parametrize("text", _SPANISH_COME_REPLIES)
@pytest.mark.parametrize(
    "cfg, expected",
    [
        ({}, "en-US-AvaMultilingualNeural"),
        ({"tts": {"edge": {"voice": "en-US-GuyNeural"}}}, "en-US-GuyNeural"),
        (
            {"tts": {"edge": {"voice": "en-US-GuyNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}},
            "en-US-GuyNeural",
        ),
    ],
)
def test_spanish_come_reply_does_not_select_an_italian_voice(monkeypatch, text, cfg, expected):
    _patch_profile_config(monkeypatch, cfg)
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client="10.42.1.12")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == expected


@pytest.mark.parametrize("text", _ITALIAN_COME_QUESTIONS)
def test_italian_come_question_keeps_the_configured_italian_voice(monkeypatch, text):
    _patch_profile_config(
        monkeypatch,
        {"tts": {"edge": {"voice": "en-US-GuyNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}},
    )
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client="10.42.1.13")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "it-IT-IsabellaNeural"


@pytest.mark.parametrize("text", _ENGLISH_COME_QUESTIONS)
def test_english_come_question_does_not_select_an_italian_voice(monkeypatch, text):
    _patch_profile_config(
        monkeypatch,
        {"tts": {"edge": {"voice": "en-US-GuyNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}},
    )
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client="10.42.1.14")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "en-US-GuyNeural"


_FRENCH_ELISION_REPLIES = [
    "S'il accepte, dites-lui qu'il peut commencer.",
    "D'accord, s'il le faut, qu'il le fasse.",
    "Lorsqu'il arrive, dites-lui qu'il attende.",
]


@pytest.mark.parametrize("text", _FRENCH_ELISION_REPLIES)
@pytest.mark.parametrize(
    "cfg, expected",
    [
        ({}, "en-US-AvaMultilingualNeural"),
        ({"tts": {"edge": {"voice": "en-US-GuyNeural"}}}, "en-US-GuyNeural"),
        (
            {"tts": {"edge": {"voice": "en-US-GuyNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}},
            "en-US-GuyNeural",
        ),
    ],
)
def test_french_elision_reply_does_not_select_an_italian_voice(monkeypatch, text, cfg, expected):
    _patch_profile_config(monkeypatch, cfg)
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client="10.42.1.9")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == expected


@pytest.mark.parametrize("text", _FRENCH_NON_REPLIES)
def test_french_non_reply_selects_multilingual_ava_with_no_configured_voice(monkeypatch, text):
    _patch_profile_config(monkeypatch, {})
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client="10.42.1.7")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "en-US-AvaMultilingualNeural"


@pytest.mark.parametrize("text", _FRENCH_NON_REPLIES)
def test_french_non_reply_keeps_configured_voice_next_to_italian_entry(monkeypatch, text):
    cfg = {"tts": {"edge": {"voice": "en-US-GuyNeural", "voices": {"it": "it-IT-IsabellaNeural"}}}}
    _patch_profile_config(monkeypatch, cfg)
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client="10.42.1.8")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "en-US-GuyNeural"


def test_explicit_voice_override_still_wins(monkeypatch):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "it-IT-ElsaNeural"}}})
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post(
        {"text": "This is a test with enough English words.", "voice": "fr-FR-DeniseNeural"},
        client="10.42.1.3",
    )
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "fr-FR-DeniseNeural"


# ── gate EDGE-B1: a configured voice outside the allowlist is skipped ─────
# With no voice in the request, the configured voice is chosen before the
# built-in default, but the handler then rejects a voice outside the Edge
# allowlist: working TTS turned into 400 "invalid voice". Selection now skips
# such a voice and keeps the normal fallback. An explicit request voice is
# still validated as before.


@pytest.mark.parametrize(
    "configured,text,expected,client",
    [
        ("en-US-ChristopherNeural", "The connection was restored and the server is up.",
         "en-US-AvaNeural", "10.42.9.1"),
        ("de-DE-KatjaNeural", "Questo è un test con abbastanza parole.", "it-IT-ElsaNeural", "10.42.9.2"),
        ("de-DE-KatjaNeural", "Ok", "en-US-AvaMultilingualNeural", "10.42.9.3"),
    ],
)
def test_unsupported_configured_voice_falls_back_instead_of_failing(monkeypatch, configured, text, expected, client):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": configured}}})
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text}, client=client)
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == expected


def test_unsupported_per_language_voice_falls_back_to_the_configured_voice(monkeypatch):
    cfg = {"tts": {"edge": {"voice": "fr-FR-DeniseNeural", "voices": {"it": "it-IT-GianniNeural"}}}}
    _patch_profile_config(monkeypatch, cfg)
    assert routes._default_edge_voice("Questo è un test con abbastanza parole.") == "fr-FR-DeniseNeural"


def test_skipped_configured_voice_is_named_in_a_debug_log(monkeypatch, caplog):
    cfg = {"tts": {"edge": {"voice": "de-DE-KatjaNeural", "voices": {"it": "it-IT-ElsaNeural"}}}}
    _patch_profile_config(monkeypatch, cfg)
    with caplog.at_level("DEBUG", logger=routes.logger.name):
        assert routes._default_edge_voice("Ok") == "en-US-AvaMultilingualNeural"
        assert routes._default_edge_voice("Questo è un test con abbastanza parole.") == "it-IT-ElsaNeural"
    skipped = [r.getMessage() for r in caplog.records if "allowlist" in r.getMessage()]
    # Only the voice that was skipped is logged, once per lookup that reached it.
    assert len(skipped) == 1
    assert "de-DE-KatjaNeural" in skipped[0]


def test_explicit_unsupported_voice_is_still_rejected(monkeypatch):
    _patch_profile_config(monkeypatch, {"tts": {"edge": {"voice": "it-IT-ElsaNeural"}}})
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": "The connection was restored and the server is up.", "voice": "en-US-ChristopherNeural"},
              client="10.42.9.4")
    routes._handle_tts(h, None)
    assert h.status == 400, h.payload()
    assert "voice" not in captured


def test_selection_and_handler_share_one_allowlist():
    assert "it-IT-ElsaNeural" in routes._EDGE_TTS_ALLOWED_VOICES
    assert "en-US-ChristopherNeural" not in routes._EDGE_TTS_ALLOWED_VOICES


@pytest.mark.parametrize("text", _WEAK_PAIR_ITALIAN_REPLIES)
def test_weak_pair_italian_reply_keeps_italian_voice_through_profile_file(monkeypatch, tmp_path, text):
    # The real profile-file loader: only the active home is pointed at tmp_path.
    import api.profiles as profiles

    (tmp_path / "config.yaml").write_text(
        "tts:\n"
        "  edge:\n"
        "    voice: en-US-GuyNeural\n"
        "    voices:\n"
        "      it: it-IT-IsabellaNeural\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: str(tmp_path))
    assert routes._detect_text_lang(text) == "it"
    captured = {}
    _stub_edge_tts(monkeypatch, captured)
    h = _post({"text": text, "engine": "edge"}, client="10.42.1.11")
    routes._handle_tts(h, None)
    assert h.status == 200, h.payload()
    assert captured["voice"] == "it-IT-IsabellaNeural"
