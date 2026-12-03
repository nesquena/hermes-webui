"""#9052: server.py caps glibc malloc arenas at startup (startup_memory_limits.py).

Unit cases drive the decision logic with injected environments and a fake
libc, so they never call the real ``mallopt``. The placement cases prove the
call runs while only the main thread exists, before any Agent or api.* import
that could start a thread.
"""

from __future__ import annotations

import ast
import ctypes
import logging
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

import startup_memory_limits as memory_limits
from startup_memory_limits import ENV_KNOB, apply_startup_arena_cap

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_PY = REPO_ROOT / "server.py"
M_ARENA_MAX = -8


class FakeLibc:
    def __init__(self, result: int = 1, exc: Exception | None = None) -> None:
        self.calls: list[tuple[int, int]] = []
        self.result = result
        self.exc = exc

    def mallopt(self, param: int, value: int) -> int:
        self.calls.append((param, value))
        if self.exc is not None:
            raise self.exc
        return self.result


def _apply(environ, launch_environ=None, libc=None):
    """Run the real entry point with injected state; ``launch_environ=None``
    means the exec-time block carried nothing beyond *environ*'s non-arena vars."""
    libc = FakeLibc() if libc is None else libc
    launch = {} if launch_environ is None else launch_environ
    return apply_startup_arena_cap(environ=environ, launch_environ=launch, libc=libc), libc


@pytest.fixture
def info_log(caplog):
    caplog.set_level(logging.DEBUG, logger="startup_memory_limits")
    return caplog


def _lines(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def _info_lines(caplog):
    return _lines(caplog, logging.INFO)


def _warning_lines(caplog):
    return _lines(caplog, logging.WARNING)


# ── decision logic ─────────────────────────────────────────────────────────
#
# The contract: any non-blank arena setting that glibc reads from the launch
# environment (MALLOC_ARENA_MAX, or a glibc.malloc.arena_max item in
# GLIBC_TUNABLES) is the operator's, and WebUI never applies a cap over it,
# whatever the value. The module does not work out what glibc made of the
# value; it only warns, once, when the value does not read as a plain positive
# integer in a well-formed setting, because glibc may then have set no cap.
# An item glibc ignores (MALLOC_ARENA_MAX written inside GLIBC_TUNABLES) is no
# setting: WebUI warns and applies its own cap.


def test_default_cap_is_two(info_log):
    applied, libc = _apply({})
    assert applied is True
    assert libc.calls == [(M_ARENA_MAX, 2)]
    assert _info_lines(info_log) == ["malloc arena cap applied: M_ARENA_MAX=2 (default)"]
    assert _warning_lines(info_log) == []


def test_exec_time_malloc_arena_max_steps_aside_without_a_warning(info_log):
    env = {"MALLOC_ARENA_MAX": "4"}
    applied, libc = _apply(env, launch_environ=dict(env))
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == []
    assert _info_lines(info_log) == [
        "malloc arena cap not applied: operator set MALLOC_ARENA_MAX='4' at launch; left to glibc"
    ]


def test_exec_time_glibc_tunable_steps_aside_without_a_warning(info_log):
    env = {"GLIBC_TUNABLES": "glibc.malloc.tcache_count=0:glibc.malloc.arena_max=1"}
    applied, libc = _apply(env, launch_environ=dict(env))
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == []
    assert _info_lines(info_log) == [
        "malloc arena cap not applied: operator set GLIBC_TUNABLES glibc.malloc.arena_max='1' at launch; "
        "left to glibc"
    ]


def test_exec_time_setting_wins_over_webui_knob():
    env = {"MALLOC_ARENA_MAX": "8", ENV_KNOB: "3"}
    applied, libc = _apply(env, launch_environ={"MALLOC_ARENA_MAX": "8"})
    assert applied is False
    assert libc.calls == []


def test_other_tunables_are_not_an_arena_setting(info_log):
    # Only an item named glibc.malloc.arena_max (or its alias) counts, not a lookalike.
    env = {"GLIBC_TUNABLES": "glibc.malloc.arena_test=1:xglibc.malloc.arena_max=9:glibc.malloc.arena_maxx=9"}
    applied, libc = _apply(env, launch_environ=dict(env))
    assert applied is True
    assert libc.calls == [(M_ARENA_MAX, 2)]
    assert _warning_lines(info_log) == []


@pytest.mark.parametrize(
    "env",
    [
        {"MALLOC_ARENA_MAX": ""},
        {"MALLOC_ARENA_MAX": "  "},
        {"MALLOC_ARENA_MAX": "\t"},
        {"GLIBC_TUNABLES": ""},
        {"GLIBC_TUNABLES": "glibc.malloc.arena_max="},
        {"GLIBC_TUNABLES": "glibc.malloc.arena_max= "},
        {"GLIBC_TUNABLES": "glibc.malloc.arena_max=", "MALLOC_ARENA_MAX": ""},
    ],
)
def test_blank_arena_setting_counts_as_unset(env, info_log):
    # An empty or whitespace-only value is no setting (as in #9359): the WebUI
    # default applies, quietly. glibc sets no cap from a blank value either.
    applied, libc = _apply(env, launch_environ=dict(env))
    assert applied is True
    assert libc.calls == [(M_ARENA_MAX, 2)]
    assert _warning_lines(info_log) == []


_MALLOC = pytest.param("MALLOC_ARENA_MAX", "MALLOC_ARENA_MAX", "{}", id="MALLOC_ARENA_MAX")
_TUNABLE_FORM = pytest.param(
    "GLIBC_TUNABLES glibc.malloc.arena_max",
    "GLIBC_TUNABLES",
    "glibc.malloc.tcache_count=0:glibc.malloc.arena_max={}",
    id="GLIBC_TUNABLES",
)
_BOTH_FORMS = [_MALLOC, _TUNABLE_FORM]
_WARNING = "malloc arena cap: {}={!r} is {} and may set no cap; WebUI does not override an operator's arena setting"
_NOT_PLAIN = "not a plain positive integer"


@pytest.mark.parametrize(("shown_name", "var", "template"), _BOTH_FORMS)
@pytest.mark.parametrize(
    "value",
    # Anything that is not a plain positive decimal integer: zero, signs,
    # non-numbers, other bases or leading zeros, fractions, and surrounding
    # whitespace (" 4", "4 ").
    ["0", "-1", "abc", "-3", "00", "08", "010", "0x4", "+4", "2.5", "4abc", "1e3", "4 4",
     " 4", "4 ", "\t4", "4\t", " 4 ", "\uff14"],
)
def test_malformed_launch_value_steps_aside_with_one_warning(shown_name, var, template, value, info_log):
    env = {var: template.format(value), ENV_KNOB: "3", "SOME_SECRET": "do-not-log-me"}
    applied, libc = _apply(env, launch_environ={var: env[var]})
    # Operator-set whatever the value: no cap of WebUI's own, not even the knob's.
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == [_WARNING.format(shown_name, value, _NOT_PLAIN)]
    assert _info_lines(info_log) == [
        f"malloc arena cap not applied: operator set {shown_name}={value!r} at launch; left to glibc"
    ]
    # Only the offending value is shown: no other tunable item, no other variable.
    assert not any("do-not-log-me" in r.getMessage() or "tcache" in r.getMessage() for r in info_log.records)


@pytest.mark.parametrize(("shown_name", "var", "template"), _BOTH_FORMS)
@pytest.mark.parametrize("value", ["4", "1", "64", "99999999999", "18446744073709551616"])
def test_plain_positive_launch_value_steps_aside_without_a_warning(shown_name, var, template, value, info_log):
    env = {var: template.format(value), ENV_KNOB: "3"}
    applied, libc = _apply(env, launch_environ={var: env[var]})
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == []
    assert _info_lines(info_log) == [
        f"malloc arena cap not applied: operator set {shown_name}={value!r} at launch; left to glibc"
    ]


# The three strings from the #9382 review: glibc 2.39 discards each one whole
# ("invalid GLIBC_TUNABLES ...: ignored"), so they may set no cap even though
# the arena item itself reads 3.
_MALFORMED_TUNABLE_STRINGS = [
    pytest.param("glibc.malloc.arena_max=3:", id="trailing-colon"),
    pytest.param("glibc.malloc.arena_max=3:glibc.malloc.tcache_count", id="bare-name"),
    pytest.param("glibc.malloc.arena_max=3:glibc.malloc.tcache_count=0=1", id="second-equals"),
    pytest.param(":glibc.malloc.arena_max=3", id="leading-colon"),
    pytest.param("glibc.malloc.tcache_count=0::glibc.malloc.arena_max=3", id="empty-item"),
    pytest.param("glibc.malloc.arena_max=3:=1", id="item-without-a-name"),
]


@pytest.mark.parametrize("tunables", _MALFORMED_TUNABLE_STRINGS)
def test_malformed_tunables_string_steps_aside_with_one_warning(tunables, info_log):
    env = {"GLIBC_TUNABLES": tunables, ENV_KNOB: "3"}
    applied, libc = _apply(env, launch_environ={"GLIBC_TUNABLES": tunables})
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == [
        _WARNING.format("GLIBC_TUNABLES glibc.malloc.arena_max", "3", "in a malformed GLIBC_TUNABLES string")
    ]
    assert _info_lines(info_log) == [
        "malloc arena cap not applied: operator set GLIBC_TUNABLES glibc.malloc.arena_max='3' at launch; "
        "left to glibc"
    ]
    assert not any("tcache" in r.getMessage() for r in info_log.records)


@pytest.mark.parametrize(
    "tunables",
    [
        pytest.param("glibc.malloc.arena_max=3:glibc.malloc.tcache_count=0", id="review-well-formed"),
        pytest.param("glibc.malloc.arena_max=3", id="single-item"),
        pytest.param("glibc.malloc.tcache_count=:glibc.malloc.arena_max=3", id="other-item-empty-value"),
        pytest.param("glibc.malloc.arena_max=5:glibc.malloc.arena_max=3", id="repeated-item"),
    ],
)
def test_well_formed_tunables_string_steps_aside_without_a_warning(tunables, info_log):
    env = {"GLIBC_TUNABLES": tunables}
    applied, libc = _apply(env, launch_environ=dict(env))
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == []
    assert _info_lines(info_log) == [
        "malloc arena cap not applied: operator set GLIBC_TUNABLES glibc.malloc.arena_max='3' at launch; "
        "left to glibc"
    ]


@pytest.mark.parametrize(
    ("tunables", "shown", "problem"),
    [
        # The arena item itself has a second "=": its value is "3=4".
        pytest.param("glibc.malloc.arena_max=3=4", "'3=4'", _NOT_PLAIN, id="second-equals-in-arena-item"),
        # Any malformed arena item warns, even when a later one is fine.
        pytest.param("glibc.malloc.arena_max=0:glibc.malloc.arena_max=3", "'0'", _NOT_PLAIN, id="zero-then-three"),
        pytest.param("glibc.malloc.arena_max=3:glibc.malloc.arena_max=0", "'0'", _NOT_PLAIN, id="three-then-zero"),
    ],
)
def test_malformed_arena_item_steps_aside_with_one_warning(tunables, shown, problem, info_log):
    env = {"GLIBC_TUNABLES": tunables}
    applied, libc = _apply(env, launch_environ=dict(env))
    assert (applied, libc.calls) == (False, [])
    (warning,) = _warning_lines(info_log)
    assert warning.startswith(f"malloc arena cap: GLIBC_TUNABLES glibc.malloc.arena_max={shown} is {problem} ")


def test_alias_written_inside_glibc_tunables_warns_and_the_default_still_applies(info_log):
    # MALLOC_ARENA_MAX is the tunable's environment alias; glibc does not read
    # it as a GLIBC_TUNABLES item (ld.so --list-tunables shows arena_max 0x0;
    # 32 arenas measured on glibc 2.39), so the string sets no cap. WebUI says
    # so and applies its own default, as master did.
    env = {"GLIBC_TUNABLES": "glibc.malloc.tcache_count=0:MALLOC_ARENA_MAX=4"}
    applied, libc = _apply(env, launch_environ=dict(env))
    assert (applied, libc.calls) == (True, [(M_ARENA_MAX, 2)])
    assert _warning_lines(info_log) == [
        "malloc arena cap: GLIBC_TUNABLES item MALLOC_ARENA_MAX='4' is not a glibc tunable, so glibc "
        "ignores it; set MALLOC_ARENA_MAX as its own variable or use glibc.malloc.arena_max"
    ]
    assert _info_lines(info_log) == ["malloc arena cap applied: M_ARENA_MAX=2 (default)"]


def test_alias_item_beside_a_real_tunable_item_leaves_the_real_one_in_charge(info_log):
    env = {"GLIBC_TUNABLES": "MALLOC_ARENA_MAX=4:glibc.malloc.arena_max=3"}
    applied, libc = _apply(env, launch_environ=dict(env))
    assert (applied, libc.calls) == (False, [])
    assert len(_warning_lines(info_log)) == 1  # the ignored alias item only
    assert _info_lines(info_log) == [
        "malloc arena cap not applied: operator set GLIBC_TUNABLES glibc.malloc.arena_max='3' at launch; "
        "left to glibc"
    ]


def test_long_malformed_value_is_shown_truncated(info_log):
    value = "x" * 100
    applied, libc = _apply({"MALLOC_ARENA_MAX": value}, launch_environ={"MALLOC_ARENA_MAX": value})
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == [_WARNING.format("MALLOC_ARENA_MAX", "x" * 40, _NOT_PLAIN)]


def test_both_forms_set_are_both_named_and_each_malformed_one_warns(info_log):
    env = {"GLIBC_TUNABLES": "glibc.malloc.arena_max=0", "MALLOC_ARENA_MAX": "4"}
    applied, libc = _apply(env, launch_environ=dict(env))
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == [_WARNING.format("GLIBC_TUNABLES glibc.malloc.arena_max", "0", _NOT_PLAIN)]
    assert _info_lines(info_log) == [
        "malloc arena cap not applied: operator set GLIBC_TUNABLES glibc.malloc.arena_max='0' and "
        "MALLOC_ARENA_MAX='4' at launch; left to glibc"
    ]


def test_malformed_launch_value_still_wins_over_the_webui_knob():
    for knob in ("3", "off"):
        env = {"MALLOC_ARENA_MAX": "0", ENV_KNOB: knob}
        applied, libc = _apply(env, launch_environ={"MALLOC_ARENA_MAX": "0"})
        assert (applied, libc.calls) == (False, [])


def test_launch_setting_wins_over_an_in_process_value(info_log):
    # A launch value, even a malformed one, is the operator's; a different value
    # set in os.environ later is not applied over it.
    applied, libc = _apply({"MALLOC_ARENA_MAX": "6"}, launch_environ={"MALLOC_ARENA_MAX": "0"})
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == [_WARNING.format("MALLOC_ARENA_MAX", "0", _NOT_PLAIN)]


def test_same_malformed_value_at_launch_and_in_process_warns_once(info_log):
    env = {"MALLOC_ARENA_MAX": "abc"}
    applied, libc = _apply(env, launch_environ=dict(env))
    assert (applied, libc.calls) == (False, [])
    assert len(_warning_lines(info_log)) == 1


# ── a setting only in os.environ (set after exec; glibc never saw it) ─────


def test_os_environ_only_value_is_applied_with_operator_number(info_log):
    applied, libc = _apply({"MALLOC_ARENA_MAX": "6", ENV_KNOB: "3"}, launch_environ={})
    assert applied is True
    assert libc.calls == [(M_ARENA_MAX, 6)]
    assert _info_lines(info_log) == [
        "malloc arena cap applied: M_ARENA_MAX=6 (MALLOC_ARENA_MAX set after launch)"
    ]
    assert _warning_lines(info_log) == []


def test_os_environ_only_tunable_is_applied():
    applied, libc = _apply({"GLIBC_TUNABLES": "glibc.malloc.arena_max=5"}, launch_environ={})
    assert applied is True
    assert libc.calls == [(M_ARENA_MAX, 5)]


_HUGE_DIGITS = pytest.param("9" * 5000, id="5000-digits")  # past Python's int-string limit


@pytest.mark.parametrize("value", ["2147483648", "18446744073709551615", _HUGE_DIGITS])
def test_os_environ_only_value_past_mallopt_int_is_not_overridden(value, info_log):
    # A plain positive integer, so the operator asked for (at least) that many arenas.
    applied, libc = _apply({"MALLOC_ARENA_MAX": value}, launch_environ={})
    assert (applied, libc.calls) == (False, [])
    (line,) = _info_lines(info_log)
    assert line.endswith("after launch; above mallopt's int range")
    assert _warning_lines(info_log) == []


@pytest.mark.parametrize(("shown_name", "var", "template"), _BOTH_FORMS)
@pytest.mark.parametrize("value", ["0", "-1", "abc", "08", "010", " 4", "4 "])
def test_malformed_os_environ_only_value_is_not_applied_with_one_warning(shown_name, var, template, value, info_log):
    env = {var: template.format(value), ENV_KNOB: "3"}
    applied, libc = _apply(env, launch_environ={})
    assert (applied, libc.calls) == (False, [])
    assert _warning_lines(info_log) == [_WARNING.format(shown_name, value, _NOT_PLAIN)]
    assert _info_lines(info_log) == [
        f"malloc arena cap not applied: operator set {shown_name}={value!r} after launch; {_NOT_PLAIN}"
    ]


@pytest.mark.parametrize("tunables", _MALFORMED_TUNABLE_STRINGS)
def test_malformed_os_environ_only_tunables_string_is_not_applied(tunables, info_log):
    applied, libc = _apply({"GLIBC_TUNABLES": tunables}, launch_environ={})
    assert (applied, libc.calls) == (False, [])
    assert len(_warning_lines(info_log)) == 1


def test_warning_reaches_stderr_without_logging_handlers(capsys, monkeypatch):
    monkeypatch.setattr(memory_limits.logger, "isEnabledFor", lambda level: False)
    env = {"MALLOC_ARENA_MAX": "0"}
    assert apply_startup_arena_cap(environ=env, launch_environ=dict(env), libc=FakeLibc()) is False
    assert capsys.readouterr().err == (
        "[memory] WARNING " + _WARNING.format("MALLOC_ARENA_MAX", "0", _NOT_PLAIN) + "\n"
        "[memory] INFO malloc arena cap not applied: operator set MALLOC_ARENA_MAX='0' at launch; left to glibc\n"
    )


def test_unreadable_proc_environ_treats_os_environ_as_launch_env():
    libc = FakeLibc()
    applied = apply_startup_arena_cap(
        environ={"MALLOC_ARENA_MAX": "4"}, launch_environ=None, libc=libc
    )
    assert applied is False
    assert libc.calls == []


def _write_exec_environ(tmp_path, monkeypatch, *entries: bytes) -> None:
    path = tmp_path / "environ"
    path.write_bytes(b"\0".join(entries) + b"\0")
    monkeypatch.setattr(memory_limits, "_EXEC_ENVIRON", str(path))


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param((b"MALLOC_ARENA_MAX=4", b"MALLOC_ARENA_MAX="), id="setting-then-blank"),
        pytest.param((b"MALLOC_ARENA_MAX=", b"MALLOC_ARENA_MAX=4"), id="blank-then-setting"),
    ],
)
def test_duplicate_exec_time_entries_cannot_hide_a_setting(tmp_path, monkeypatch, entries):
    # A raw execve can pass a variable twice. A blank duplicate must not turn an
    # operator's setting into "unset", or WebUI would cap over it.
    _write_exec_environ(tmp_path, monkeypatch, b"PATH=/usr/bin", *entries, b"SOME_SECRET=x")
    assert memory_limits._launch_environ() == {"MALLOC_ARENA_MAX": "4"}
    libc = FakeLibc()
    assert apply_startup_arena_cap(environ={}, libc=libc) is False
    assert libc.calls == []


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param((b"GLIBC_TUNABLES=glibc.malloc.tcache_count=0", b"GLIBC_TUNABLES=glibc.malloc.arena_max=5"),
                     id="arena-item-only-in-second"),
        pytest.param((b"GLIBC_TUNABLES=glibc.malloc.arena_max=", b"GLIBC_TUNABLES=glibc.malloc.arena_max=5"),
                     id="blank-arena-item-first"),
        pytest.param((b"GLIBC_TUNABLES=glibc.malloc.arena_max=5", b"GLIBC_TUNABLES=glibc.malloc.tcache_count=0"),
                     id="arena-item-first"),
        pytest.param((b"GLIBC_TUNABLES=MALLOC_ARENA_MAX=4", b"GLIBC_TUNABLES=glibc.malloc.arena_max=5"),
                     id="ignored-alias-item-first"),
    ],
)
def test_duplicate_glibc_tunables_entries_cannot_hide_an_arena_item(tmp_path, monkeypatch, entries):
    # glibc finds an arena item in either GLIBC_TUNABLES entry (5 arenas measured
    # for the second-entry case), so the entry without one must not hide it.
    _write_exec_environ(tmp_path, monkeypatch, b"PATH=/usr/bin", *entries, b"SOME_SECRET=x")
    assert memory_limits._launch_environ() == {"GLIBC_TUNABLES": "glibc.malloc.arena_max=5"}
    libc = FakeLibc()
    assert apply_startup_arena_cap(environ={}, libc=libc) is False
    assert libc.calls == []


def test_exec_time_environ_is_read_from_proc_by_default(tmp_path, monkeypatch, info_log):
    _write_exec_environ(tmp_path, monkeypatch, b"GLIBC_TUNABLES=glibc.malloc.arena_max=3:", b"OTHER=y")
    libc = FakeLibc()
    assert apply_startup_arena_cap(environ={}, libc=libc) is False
    assert libc.calls == []
    assert len(_warning_lines(info_log)) == 1


@pytest.mark.parametrize("value", ["0", "off", "false", "OFF", " False "])
def test_webui_knob_disables(value, info_log):
    applied, libc = _apply({ENV_KNOB: value})
    assert applied is False
    assert libc.calls == []
    (line,) = _info_lines(info_log)
    assert line.startswith("malloc arena cap not applied: disabled by HERMES_WEBUI_MALLOC_ARENA_MAX=")


def test_webui_knob_three_applies_three(info_log):
    applied, libc = _apply({ENV_KNOB: "3"})
    assert applied is True
    assert libc.calls == [(M_ARENA_MAX, 3)]
    assert _info_lines(info_log) == [
        "malloc arena cap applied: M_ARENA_MAX=3 (HERMES_WEBUI_MALLOC_ARENA_MAX)"
    ]


@pytest.mark.parametrize(
    "value", ["-1", "abc", "2.5", "1e3", "2147483648", "on", "true", "   ", _HUGE_DIGITS]
)
def test_invalid_webui_knob_falls_back_to_two(value, info_log):
    applied, libc = _apply({ENV_KNOB: value})
    assert applied is True
    assert libc.calls == [(M_ARENA_MAX, 2)]
    if value.strip():
        assert any(
            r.levelno == logging.DEBUG and "Ignoring invalid" in r.getMessage()
            for r in info_log.records
        )


def test_non_glibc_returns_false_with_a_debug_line_only(info_log):
    assert apply_startup_arena_cap(environ={}, launch_environ={}, libc=None) is False
    assert _info_lines(info_log) == []
    assert _lines(info_log, logging.DEBUG) == ["malloc arena cap not applied: not Linux glibc"]


def test_non_glibc_writes_nothing_to_stderr_without_logging_handlers(capsys, monkeypatch):
    # Every macOS/Windows/musl start takes this path: no line in the WebUI log.
    monkeypatch.setattr(memory_limits.logger, "isEnabledFor", lambda level: False)
    assert apply_startup_arena_cap(environ={}, launch_environ={}, libc=None) is False
    assert capsys.readouterr().err == ""


class _FakeCDLL:
    """``ctypes.CDLL(None)`` stand-in: a libc with ``mallopt`` and, when
    *glibc* is true, ``gnu_get_libc_version`` (musl has no such symbol)."""

    def __init__(self, glibc: bool) -> None:
        self.mallopt_calls: list[tuple[int, int]] = []
        if glibc:
            self.gnu_get_libc_version = lambda: b"2.39"

    def mallopt(self, param: int, value: int) -> int:
        self.mallopt_calls.append((param, value))
        return 1


@pytest.mark.parametrize("glibc", [False, True], ids=["musl-like", "glibc"])
def test_libc_without_gnu_get_libc_version_is_never_given_mallopt(monkeypatch, info_log, glibc):
    """Drive the real detection (no libc= injection) on a fake Linux libc. A
    libc without gnu_get_libc_version (musl) is not glibc even though it may
    export mallopt: mallopt must not be called. The glibc case proves the
    seam reaches mallopt, so the musl case cannot pass vacuously."""
    fake = _FakeCDLL(glibc)
    monkeypatch.setattr(memory_limits.sys, "platform", "linux")
    monkeypatch.setattr(memory_limits, "ctypes", types.SimpleNamespace(CDLL=lambda name: fake))
    applied = apply_startup_arena_cap(environ={}, launch_environ={})
    if glibc:
        assert applied is True
        assert fake.mallopt_calls == [(M_ARENA_MAX, 2)]
    else:
        assert applied is False
        assert fake.mallopt_calls == []
        assert _lines(info_log, logging.DEBUG)[-1] == "malloc arena cap not applied: not Linux glibc"
        assert _info_lines(info_log) == []


def test_libc_load_failure_is_treated_as_non_glibc(monkeypatch):
    def broken(name):
        raise OSError("no libc")

    monkeypatch.setattr(memory_limits.sys, "platform", "linux")
    monkeypatch.setattr(memory_limits, "ctypes", types.SimpleNamespace(CDLL=broken))
    assert apply_startup_arena_cap(environ={}, launch_environ={}) is False


def test_non_linux_platform_has_no_glibc(monkeypatch):
    monkeypatch.setattr(memory_limits.sys, "platform", "darwin")
    assert memory_limits._glibc_malloc() is None


def test_mallopt_exception_returns_false_without_raising(info_log):
    libc = FakeLibc(exc=OSError("boom"))
    applied, _ = _apply({}, libc=libc)
    assert applied is False
    assert libc.calls == [(M_ARENA_MAX, 2)]
    (line,) = _info_lines(info_log)
    assert line.startswith("malloc arena cap not applied: mallopt(M_ARENA_MAX, 2) failed")


def test_mallopt_zero_return_is_false():
    applied, _ = _apply({}, libc=FakeLibc(result=0))
    assert applied is False


def test_unexpected_error_never_raises():
    class BadEnv(dict):
        def get(self, *a, **k):
            raise RuntimeError("bad env")

    assert apply_startup_arena_cap(environ=BadEnv(), launch_environ={}, libc=FakeLibc()) is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux only")
def test_launch_environ_keeps_only_the_arena_keys():
    launch = memory_limits._launch_environ()
    assert launch is not None
    assert set(launch) <= {"MALLOC_ARENA_MAX", "GLIBC_TUNABLES"}


def test_never_exports_malloc_arena_max(monkeypatch):
    monkeypatch.delenv("MALLOC_ARENA_MAX", raising=False)
    monkeypatch.delenv("GLIBC_TUNABLES", raising=False)
    monkeypatch.delenv(ENV_KNOB, raising=False)
    apply_startup_arena_cap(launch_environ={}, libc=FakeLibc())
    assert "MALLOC_ARENA_MAX" not in os.environ
    assert "GLIBC_TUNABLES" not in os.environ


def test_one_line_reaches_stderr_without_logging_handlers(capsys, monkeypatch):
    """WebUI configures no logging handlers; the INFO line must still be written."""
    monkeypatch.setattr(memory_limits.logger, "isEnabledFor", lambda level: False)
    assert apply_startup_arena_cap(environ={}, launch_environ={}, libc=FakeLibc()) is True
    err = capsys.readouterr().err
    assert err == "[memory] INFO malloc arena cap applied: M_ARENA_MAX=2 (default)\n"


# ── placement in server.py ────────────────────────────────────────────────


def _module_level_lines(tree: ast.Module):
    """Line of the module-level call and of the first import that is not stdlib
    (WebUI's ``api.*``, ``managed_agent_startup`` or anything Agent-side)."""
    call_line = first_non_stdlib_import = None
    for node in tree.body:
        if (
            call_line is None
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", None) == "apply_startup_arena_cap"
        ):
            call_line = node.lineno
        if isinstance(node, ast.ImportFrom) and node.module:
            roots = [node.module.split(".")[0]]
        elif isinstance(node, ast.Import):
            roots = [alias.name.split(".")[0] for alias in node.names]
        else:
            continue
        if first_non_stdlib_import is None and any(
            r not in sys.stdlib_module_names and r != "startup_memory_limits" for r in roots
        ):
            first_non_stdlib_import = node.lineno
    return call_line, first_non_stdlib_import


def test_server_calls_cap_before_any_agent_or_api_import():
    tree = ast.parse(SERVER_PY.read_text(encoding="utf-8"))
    call_line, first_import = _module_level_lines(tree)
    assert call_line is not None, "server.py must call apply_startup_arena_cap() at module level"
    assert first_import is not None
    assert call_line < first_import, (
        f"apply_startup_arena_cap() (line {call_line}) must run before the first "
        f"non-stdlib import (line {first_import})"
    )
    # Nothing before the call may start a thread (no threading.Thread(...) etc).
    prefix = SERVER_PY.read_text(encoding="utf-8").splitlines()[:call_line]
    assert not any("Thread(" in line or "start_new_thread" in line for line in prefix)


def test_cap_module_is_stdlib_only():
    tree = ast.parse((REPO_ROOT / "startup_memory_limits.py").read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
    assert roots and roots <= set(sys.stdlib_module_names) | {"__future__"}, roots


def _is_glibc() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        return hasattr(ctypes.CDLL(None), "gnu_get_libc_version")
    except Exception:
        return False


def _clean_env(**extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("MALLOC_ARENA_MAX", "GLIBC_TUNABLES", ENV_KNOB, "PYTHONSTARTUP")
    }
    env.update(extra)
    return env


def _run_python(script: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.skipif(not _is_glibc(), reason="Linux glibc only")
def test_server_runs_cap_with_only_the_main_thread(tmp_path):
    """Run the real server.py in a fresh interpreter and stop inside the call:
    record ``threading.active_count()`` there, which local modules are already
    loaded, and the real ``mallopt`` result."""
    script = f"""
        import runpy, sys, threading
        sys.path.insert(0, {str(REPO_ROOT)!r})
        assert threading.active_count() == 1
        import startup_memory_limits as m
        assert threading.active_count() == 1, "importing startup_memory_limits started a thread"
        real = m.apply_startup_arena_cap
        def probe(**kw):
            count = threading.active_count()
            applied = real(**kw)
            early = sorted(n for n in sys.modules
                           if n in ("api", "managed_agent_startup") or n.startswith("api."))
            print(f"active_count_at_call={{count}} applied={{applied}} early_local_modules={{early}}")
            raise SystemExit(0)  # stop server.py right after the call
        m.apply_startup_arena_cap = probe
        runpy.run_path({str(SERVER_PY)!r}, run_name="_server_probe")
        raise SystemExit("apply_startup_arena_cap() was never called")
    """
    result = _run_python(script, _clean_env(), tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "active_count_at_call=1 applied=True early_local_modules=[]" in result.stdout
    assert "[memory] INFO malloc arena cap applied: M_ARENA_MAX=2 (default)" in result.stderr


@pytest.mark.skipif(not _is_glibc(), reason="Linux glibc only")
@pytest.mark.parametrize(
    ("launch_env", "set_in_process", "expected"),
    [
        ({"MALLOC_ARENA_MAX": "4"}, None,
         "not applied: operator set MALLOC_ARENA_MAX='4' at launch; left to glibc"),
        ({"MALLOC_ARENA_MAX": "4"}, "6",
         "not applied: operator set MALLOC_ARENA_MAX='4' at launch; left to glibc"),
        ({"GLIBC_TUNABLES": "glibc.malloc.arena_max=1"}, None,
         "not applied: operator set GLIBC_TUNABLES glibc.malloc.arena_max='1' at launch; left to glibc"),
        ({}, "3", "applied: M_ARENA_MAX=3 (MALLOC_ARENA_MAX set after launch)"),
        ({ENV_KNOB: "off"}, None, "not applied: disabled by HERMES_WEBUI_MALLOC_ARENA_MAX='off'"),
        ({"MALLOC_ARENA_MAX": ""}, None, "applied: M_ARENA_MAX=2 (default)"),
        ({"MALLOC_ARENA_MAX": "0"}, None, "not applied: operator set MALLOC_ARENA_MAX='0' at launch; left to glibc"),
    ],
)
def test_real_exec_time_env_versus_in_process_env(tmp_path, launch_env, set_in_process, expected):
    """Real /proc/self/environ and real mallopt: an exec-time setting is left to
    glibc; one set only in os.environ after exec is applied."""
    script = f"""
        import os, sys
        sys.path.insert(0, {str(REPO_ROOT)!r})
        if {set_in_process!r} is not None:
            os.environ["MALLOC_ARENA_MAX"] = {set_in_process!r}
        import startup_memory_limits as m
        print("applied=%s" % m.apply_startup_arena_cap())
    """
    result = _run_python(script, _clean_env(**launch_env), tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"[memory] INFO malloc arena cap {expected}" in result.stderr
    assert ("applied=True" in result.stdout) is expected.startswith("applied")


@pytest.mark.skipif(not _is_glibc(), reason="Linux glibc only")
@pytest.mark.parametrize(
    ("launch_env", "shown", "problem"),
    [
        ({"MALLOC_ARENA_MAX": "0"}, "MALLOC_ARENA_MAX='0'", "not a plain positive integer"),
        ({"MALLOC_ARENA_MAX": "4 "}, "MALLOC_ARENA_MAX='4 '", "not a plain positive integer"),
        ({"GLIBC_TUNABLES": "glibc.malloc.arena_max=abc"}, "GLIBC_TUNABLES glibc.malloc.arena_max='abc'",
         "not a plain positive integer"),
        ({"GLIBC_TUNABLES": "glibc.malloc.arena_max=3:"}, "GLIBC_TUNABLES glibc.malloc.arena_max='3'",
         "in a malformed GLIBC_TUNABLES string"),
    ],
)
def test_real_malformed_launch_value_warns_once_and_steps_aside(tmp_path, launch_env, shown, problem):
    """Real exec-time env and real mallopt: the operator's setting is left in
    charge whatever glibc made of it, and one warning says it may set no cap."""
    script = f"""
        import sys
        sys.path.insert(0, {str(REPO_ROOT)!r})
        import startup_memory_limits as m
        print("applied=%s" % m.apply_startup_arena_cap())
    """
    result = _run_python(script, _clean_env(**launch_env, **{ENV_KNOB: "3"}), tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "applied=False" in result.stdout
    warnings = [line for line in result.stderr.splitlines() if line.startswith("[memory] WARNING")]
    assert warnings == [
        f"[memory] WARNING malloc arena cap: {shown} is {problem} and may set no cap; "
        "WebUI does not override an operator's arena setting"
    ]


@pytest.mark.skipif(not _is_glibc(), reason="Linux glibc only")
def test_real_default_cap_holds_with_many_allocating_threads(tmp_path):
    """Measured, not assumed: with no arena setting the server applies its cap,
    and real threads allocating at once end up sharing at most two arenas."""
    script = f"""
        import ctypes, os, sys, tempfile, threading
        sys.path.insert(0, {str(REPO_ROOT)!r})
        import startup_memory_limits as m
        applied = m.apply_startup_arena_cap()
        libc = ctypes.CDLL(None)
        libc.malloc.restype = ctypes.c_void_p
        libc.malloc.argtypes = [ctypes.c_size_t]
        n = 16
        barrier = threading.Barrier(n + 1)
        done = threading.Event()
        def work():
            libc.malloc(4096)
            barrier.wait()
            done.wait()
        threads = [threading.Thread(target=work) for _ in range(n)]
        for t in threads:
            t.start()
        barrier.wait()
        sys.stderr.flush()
        saved = os.dup(2)
        with tempfile.TemporaryFile() as fh:
            os.dup2(fh.fileno(), 2)
            try:
                libc.malloc_stats()
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            fh.seek(0)
            text = fh.read().decode()
        done.set()
        for t in threads:
            t.join()
        arenas = sum(1 for line in text.splitlines() if line.startswith("Arena "))
        print(f"applied={{applied}} arenas={{arenas}}")
    """
    result = _run_python(script, _clean_env(), tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "applied=True" in result.stdout, result.stdout + result.stderr
    arenas = int(result.stdout.rsplit("arenas=", 1)[1].split()[0])
    assert 1 <= arenas <= 2, result.stdout
    assert "[memory] WARNING" not in result.stderr
