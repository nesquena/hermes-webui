"""#9538: WebUI reads Hermes Agent's MCP ledger whether it lives in module globals or in MCPRuntimeStore.

Hermes Agent 61765a9684b6 (after v0.23.6) replaced the ``tools.mcp_tool`` module globals (``_servers``, ``_lock``,
the scope/adoption/cooldown maps) with one typed ``MCPRuntimeStore`` returned by
``tools.mcp.models.get_runtime_store()``, and maps ``tools.mcp_tool`` to a module without them. ``/reload-mcp`` then
failed its import and answered "MCP runtime unavailable" (HTTP 500). These tests stub both Agent layouts, so they run
with or without a real Agent.
"""
import ast
import io
import sys
import threading
import tokenize
from importlib.util import resolve_name
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from api.mcp_runtime import McpRuntimeView, _STORE_FIELDS, filter_runtime_status_to_view, mcp_ledger

STORE_FIELDS = ('servers', 'lock', 'connecting', 'scope_keys', 'tool_scopes', 'connect_errors',
                'connect_retry_after', 'connect_failures', 'lazy_configs', 'lazy_tool_names')


def _store(**overrides):
    fields = {'servers': {}, 'lock': threading.Lock(), 'connecting': set(), 'scope_keys': {}, 'tool_scopes': {},
              'connect_errors': {}, 'connect_retry_after': {}, 'connect_failures': {}, 'lazy_configs': {},
              'lazy_tool_names': {}}
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _install_agent(monkeypatch, *, store=None, legacy_globals=False, shutdown=None, discover=None):
    """Stub the Agent: tools.mcp_tool (with or without the ledger globals) and, for a store Agent, tools.mcp.models."""
    tools_pkg = ModuleType('tools')
    tools_pkg.__path__ = []
    mcp_tool = ModuleType('tools.mcp_tool')
    if shutdown is not None:
        mcp_tool.shutdown_mcp_servers = shutdown
    if discover is not None:
        mcp_tool.discover_mcp_tools = discover
    if legacy_globals:
        mcp_tool._servers = {}
        mcp_tool._lock = threading.Lock()
    monkeypatch.setitem(sys.modules, 'tools', tools_pkg)
    monkeypatch.setitem(sys.modules, 'tools.mcp_tool', mcp_tool)
    if store is not None:
        mcp_pkg = ModuleType('tools.mcp')
        mcp_pkg.__path__ = []
        models = ModuleType('tools.mcp.models')
        models.get_runtime_store = lambda: store
        monkeypatch.setitem(sys.modules, 'tools.mcp', mcp_pkg)
        monkeypatch.setitem(sys.modules, 'tools.mcp.models', models)
    else:
        monkeypatch.setitem(sys.modules, 'tools.mcp.models', None)  # import raises ImportError
    return mcp_tool


def test_module_globals_are_used_when_present(monkeypatch):
    """Agents up to v0.23.6: the tools.mcp_tool module itself, even if a store module also exists."""
    module = _install_agent(monkeypatch, store=_store(), legacy_globals=True)
    assert mcp_ledger() is module


def test_runtime_store_is_read_under_every_legacy_name(monkeypatch):
    store = _store(servers={'alpha': object()}, connect_retry_after={'alpha': 9.0})
    _install_agent(monkeypatch, store=store)
    core = mcp_ledger()
    assert core is not sys.modules['tools.mcp_tool']
    assert sorted(_STORE_FIELDS.values()) == sorted(STORE_FIELDS)
    for legacy, field in _STORE_FIELDS.items():
        assert getattr(core, legacy) is getattr(store, field), legacy  # the live object, not a copy
    store.servers['beta'] = object()  # in-place mutation by the Agent is seen through the view
    assert set(core._servers) == {'alpha', 'beta'}
    with pytest.raises(AttributeError):
        core._not_a_ledger_name  # noqa: B018 - attribute access is the assertion


def test_a_field_the_store_lacks_degrades_like_a_missing_global(monkeypatch):
    store = _store()
    del store.connect_failures
    _install_agent(monkeypatch, store=store)
    core = mcp_ledger()
    assert getattr(core, '_server_connect_failures', None) is None
    assert core._servers is store.servers


def test_no_ledger_at_all_raises_import_error(monkeypatch):
    _install_agent(monkeypatch, store=None)
    with pytest.raises(ImportError, match='MCP runtime ledger not found'):
        mcp_ledger()


def test_status_rows_are_rebuilt_from_the_runtime_store(monkeypatch):
    """The launch-profile status read (scope None) narrows rows using the store's ledger."""
    live = SimpleNamespace(session=object(), _registered_tool_names=['a', 'b'])
    parked = SimpleNamespace(session=None)
    store = _store(servers={'alpha': live, ('routed-scope', 'gamma'): live, 'parked': parked},
                   connecting={'delta'}, connect_errors={'omega': 'boom'})
    _install_agent(monkeypatch, store=store)
    view = McpRuntimeView(Path('/profile'), trusted=True, legacy=False, registry_scope=None)
    rows = [{'name': name, 'connected': True, 'tools': 99, 'status': 'connected'}
            for name in ('alpha', 'gamma', 'parked', 'delta', 'omega')]
    by_name = {row['name']: row for row in filter_runtime_status_to_view(rows, view)}
    assert (by_name['alpha']['connected'], by_name['alpha']['tools'], by_name['alpha']['status']) == (True, 2, 'connected')
    assert by_name['gamma']['status'] == 'configured'  # another scope's connection is not this profile's
    assert by_name['parked']['status'] == 'configured'
    assert by_name['delta']['status'] == 'connecting'
    assert (by_name['omega']['status'], by_name['omega']['error']) == ('failed', 'boom')


def test_reload_mcp_works_on_a_store_only_agent(monkeypatch):
    """The #9538 failure: no ledger globals on tools.mcp_tool. /reload-mcp used to raise 'MCP runtime unavailable'."""
    store = _store(servers={'alpha': SimpleNamespace(session=object())})
    calls = []

    def shutdown():
        calls.append('shutdown')
        store.servers.clear()

    def discover():
        calls.append('discover')
        store.servers['beta'] = SimpleNamespace(session=object())
        return ['beta_tool']

    _install_agent(monkeypatch, store=store, shutdown=shutdown, discover=discover)
    from api.commands import execute_agent_command

    output = execute_agent_command('/reload-mcp')

    assert calls == ['shutdown', 'discover']
    assert output.splitlines()[0] == 'Reloaded MCP servers from configuration.'
    assert 'beta' in output and 'alpha' in output
    assert '1 tool(s) available across 1 server(s)' in output


def test_manager_homes_serve_an_agent_without_the_discovery_alias(monkeypatch):
    """Agent main maps tools.mcp_tool_discovery to tools.mcp.manager in its compat table today. When that alias goes,
    /reload-mcp and the status read still find discover_mcp_tools and get_mcp_status in tools.mcp.manager."""
    import api.routes as routes

    store = _store(servers={'alpha': SimpleNamespace(session=object())})
    calls = []

    def shutdown():
        calls.append('shutdown')
        store.servers.clear()

    def discover():
        calls.append('discover')
        store.servers['beta'] = SimpleNamespace(session=object())
        return ['beta_tool']

    _install_agent(monkeypatch, store=store)
    for gone in ('tools.mcp_tool_discovery', 'tools.mcp_tool_lifecycle', 'tools.mcp.lifecycle'):
        monkeypatch.setitem(sys.modules, gone, None)  # import raises ImportError
    manager = ModuleType('tools.mcp.manager')
    manager.discover_mcp_tools = discover
    manager.get_mcp_status = lambda: [{'name': 'beta', 'connected': True}]
    runtime = ModuleType('tools.mcp.runtime')
    runtime.shutdown_mcp_servers = shutdown
    monkeypatch.setitem(sys.modules, 'tools.mcp.manager', manager)
    monkeypatch.setitem(sys.modules, 'tools.mcp.runtime', runtime)
    from api.commands import execute_agent_command

    output = execute_agent_command('/reload-mcp')

    assert calls == ['shutdown', 'discover']
    assert output.splitlines()[0] == 'Reloaded MCP servers from configuration.'
    assert routes._mcp_runtime_status_by_name() == {'beta': {'name': 'beta', 'connected': True}}


def test_status_hides_runtime_state_when_no_ledger_is_found(monkeypatch):
    """An Agent with neither the module globals nor a store fails closed."""
    _install_agent(monkeypatch, store=None)
    view = McpRuntimeView(Path("/profile"), trusted=True, legacy=False, registry_scope=None)
    rows = [{"name": "srv", "connected": True, "tools": 7, "status": "connected"}]
    assert filter_runtime_status_to_view(rows, view) == []


# ── Follow-ups from the review of #9554 ─────────────────────────────────────
# The first four tests below come from that review (its status test landed
# with #9554, above); each fails under the change it names.


def _rows(*names):
    return [{'name': name, 'connected': False, 'tools': 0, 'status': 'configured'} for name in names]


def test_owner_and_adopter_maps_are_read_from_their_own_store_fields(monkeypatch):
    """scope_keys names the owner of a connection, tool_scopes the profiles that adopted it."""
    live = SimpleNamespace(session=object(), _registered_tool_names=['a'])
    store = _store(
        servers={'shared': live, ('p', 'mine'): live, ('other', 'theirs'): live},
        scope_keys={'shared': None, ('p', 'mine'): 'p', ('other', 'theirs'): 'other'},
        tool_scopes={'shared': {'p'}},  # profile p adopted the launch profile's connection
    )
    _install_agent(monkeypatch, store=store)

    def connected(scope):
        view = McpRuntimeView(Path('/profile'), trusted=True, legacy=False, registry_scope=scope)
        rows = filter_runtime_status_to_view(_rows('shared', 'mine', 'theirs'), view)
        return {row['name'] for row in rows if row['connected']}

    assert connected('p') == {'shared', 'mine'}
    assert connected(None) == {'shared'}
    assert connected('other') == {'theirs'}


def test_lazy_servers_are_counted_from_the_store(monkeypatch):
    store = _store(lazy_configs={'lz': {'command': 'x'}}, lazy_tool_names={'lz': ['a', 'b', 'c']})
    _install_agent(monkeypatch, store=store)
    view = McpRuntimeView(Path('/profile'), trusted=True, legacy=False, registry_scope=None)
    (row,) = filter_runtime_status_to_view(_rows('lz'), view)
    assert (row['status'], row['tools']) == ('lazy', 3)


def test_a_module_with_only_one_of_the_two_names_falls_through_to_the_store(monkeypatch):
    store = _store()
    module = _install_agent(monkeypatch, store=store)
    module._servers = {}
    assert mcp_ledger()._lock is store.lock


def test_overlay_reconcile_is_found_in_the_manager_home(monkeypatch):
    """A routed profile's reload reconciles its overlay; without the discovery alias that lives in tools.mcp.manager."""
    from contextlib import contextmanager

    import api.mcp_runtime as mcp_runtime

    store = _store(servers={('p', 'alpha'): SimpleNamespace(session=object())}, scope_keys={('p', 'alpha'): 'p'})
    calls = []

    def shutdown(*, scope=None, names=None):
        calls.append(('shutdown', scope, set(names)))

    _install_agent(monkeypatch, store=store)
    for gone in ('tools.mcp_tool_discovery', 'tools.mcp_tool_lifecycle', 'tools.mcp.lifecycle'):
        monkeypatch.setitem(sys.modules, gone, None)
    manager = ModuleType('tools.mcp.manager')
    manager.discover_mcp_tools = lambda: calls.append(('discover',)) or []
    manager.register_mcp_servers = lambda servers: calls.append(('register', servers)) or []
    runtime = ModuleType('tools.mcp.runtime')
    runtime.shutdown_mcp_servers = shutdown
    monkeypatch.setitem(sys.modules, 'tools.mcp.manager', manager)
    monkeypatch.setitem(sys.modules, 'tools.mcp.runtime', runtime)

    @contextmanager
    def routed_scope(purpose):
        yield McpRuntimeView(Path('/profile'), trusted=True, legacy=False, registry_scope='p')

    monkeypatch.setattr(mcp_runtime, 'mcp_runtime_scope', routed_scope)
    from api.commands import execute_agent_command

    execute_agent_command('/reload-mcp')

    assert calls == [('shutdown', 'p', {'alpha'}), ('register', {}), ('discover',)]


def test_status_hides_runtime_state_for_a_routed_profile_when_no_ledger_is_found(monkeypatch):
    """As the no-ledger status test above, for a routed profile's view: no row is attributed to it either."""
    _install_agent(monkeypatch, store=None)
    view = McpRuntimeView(Path('/profile'), trusted=True, legacy=False, registry_scope='p')
    rows = [{'name': 'srv', 'connected': True, 'tools': 7, 'status': 'connected'}]
    assert filter_runtime_status_to_view(rows, view) == []


def test_a_failing_mcp_tool_import_stays_the_cause_of_the_ledger_error(monkeypatch):
    """On a module-global Agent whose tools.mcp_tool import fails, that failure is what the log should show."""
    reason = RuntimeError('broken optional dependency in tools.mcp_tool')

    tools_pkg = ModuleType('tools')
    tools_pkg.__path__ = []
    monkeypatch.setitem(sys.modules, 'tools', tools_pkg)
    monkeypatch.delitem(sys.modules, 'tools.mcp_tool', raising=False)
    monkeypatch.setitem(sys.modules, 'tools.mcp.models', None)

    import importlib

    real_import = importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name == 'tools.mcp_tool':
            raise reason
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, 'import_module', fake_import)
    with pytest.raises(ImportError) as info:
        mcp_ledger()
    assert info.value.__cause__ is reason


def _ledger_error_cause(monkeypatch, core_failure, store_failure, *, store_module_missing=False, pre_store=False):
    """__cause__ of mcp_ledger()'s ImportError. Importing tools.mcp_tool raises *core_failure* (None: it imports,
    without ledger globals); *store_failure* is raised by importing tools.mcp.models (*store_module_missing*) or by
    its get_runtime_store(). *pre_store*: tools.mcp.models has no get_runtime_store at all."""
    import importlib

    def get_runtime_store():
        raise store_failure

    for name in ('tools', 'tools.mcp', 'tools.mcp.models', 'tools.mcp_tool'):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    sys.modules['tools'].__path__ = sys.modules['tools.mcp'].__path__ = []
    if not pre_store:
        sys.modules['tools.mcp.models'].get_runtime_store = get_runtime_store
    real_import = importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name == 'tools.mcp_tool' and core_failure is not None:
            raise core_failure
        if name == 'tools.mcp.models' and store_module_missing:
            raise store_failure
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, 'import_module', fake_import)
    with pytest.raises(ImportError, match='MCP runtime ledger not found') as info:
        mcp_ledger()
    return info.value.__cause__


@pytest.mark.parametrize('missing', ['tools', 'tools.mcp', 'tools.mcp.models'])
def test_a_missing_store_home_keeps_the_mcp_tool_import_failure_as_the_cause(monkeypatch, missing):
    core = RuntimeError('broken optional dependency in tools.mcp_tool')
    no_store = ModuleNotFoundError(f'No module named {missing!r}', name=missing)
    assert _ledger_error_cause(monkeypatch, core, no_store, store_module_missing=True) is core


def test_a_failing_runtime_store_is_its_own_cause(monkeypatch):
    """The store exists and fails: that error, not the earlier tools.mcp_tool import failure, is what the log shows."""
    store_error = RuntimeError('runtime store failed to initialise')
    assert _ledger_error_cause(monkeypatch, RuntimeError('tools.mcp_tool import failed'), store_error) is store_error


@pytest.mark.parametrize('missing', ['yaml', 'tools.mcp.state'])
def test_a_missing_dependency_inside_the_store_is_its_own_cause(monkeypatch, missing):
    """A ModuleNotFoundError for some other module (not a missing store home) is a store failure too, including a
    sibling under tools.mcp (tools.mcp.models imports tools.mcp.state)."""
    store_error = ModuleNotFoundError(f'No module named {missing!r}', name=missing)
    assert _ledger_error_cause(monkeypatch, RuntimeError('tools.mcp_tool import failed'), store_error) is store_error


@pytest.mark.parametrize('store_module_missing', [True, False])
def test_with_tools_mcp_tool_imported_the_store_error_is_the_cause(monkeypatch, store_module_missing):
    store_error = (ModuleNotFoundError("No module named 'tools.mcp.models'", name='tools.mcp.models')
                   if store_module_missing else RuntimeError('runtime store failed to initialise'))
    cause = _ledger_error_cause(monkeypatch, None, store_error, store_module_missing=store_module_missing)
    assert cause is store_error


@pytest.mark.parametrize('core_failure', [RuntimeError('broken optional dependency in tools.mcp_tool'), None],
                         ids=['mcp_tool-import-failed', 'mcp_tool-imported'])
def test_a_store_module_without_get_runtime_store_counts_as_no_store(monkeypatch, core_failure):
    """Agent main e4a266ea3753 through f9660bdf14bf ship tools.mcp.models without get_runtime_store (the ledger is
    still in module globals). A failed tools.mcp_tool import stays the cause; with it imported, the missing name is."""
    cause = _ledger_error_cause(monkeypatch, core_failure, None, pre_store=True)
    if core_failure is not None:
        assert cause is core_failure
    else:
        assert isinstance(cause, AttributeError) and cause.name == 'get_runtime_store'


class _EqualToEverything:
    def __eq__(self, other):
        return True

    __hash__ = object.__hash__


def _attribute_error(obj, name):
    """The AttributeError Python raises for ``obj.<name>``, with its ``name`` and ``obj`` set."""
    try:
        getattr(obj, name)
    except AttributeError as exc:
        return exc
    raise AssertionError(f'{obj!r} has {name!r}')


@pytest.mark.parametrize('owner, name', [
    pytest.param(SimpleNamespace(), 'runtime', id='another-name'),
    pytest.param(SimpleNamespace(), 'get_runtime_store', id='same-name-on-another-object'),
    pytest.param(_EqualToEverything(), 'get_runtime_store', id='same-name-on-an-object-equal-to-anything'),
])
def test_an_attribute_error_inside_get_runtime_store_is_its_own_cause(monkeypatch, owner, name):
    """Only the store module's own missing get_runtime_store means "no store". An AttributeError raised while the store
    initialises is a store failure, even for the same name on another object."""
    store_error = _attribute_error(owner, name)
    assert _ledger_error_cause(monkeypatch, RuntimeError('tools.mcp_tool import failed'), store_error) is store_error


# ── Where WebUI names the Agent's MCP function homes ────────────────────────
_FUNCTION_HOMES = ('tools.mcp_tool_discovery', 'tools.mcp.manager')


def _code_without_comments(source):
    """*source* with its comments blanked: comments may explain the history; only code is checked."""
    lines = source.splitlines(keepends=True)
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            row, col = token.start
            lines[row - 1] = lines[row - 1][:col] + '\n'
    return ''.join(lines)


def _folded_str(node):
    """The value of a str expression built from constants (``+``, implicit and f-string concatenation), else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _folded_str(node.left), _folded_str(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr):
        parts = [_folded_str(v.value if isinstance(v, ast.FormattedValue) else v) for v in node.values]
        return None if None in parts else ''.join(parts)
    return None


def _module_names(source):
    """Every folded str constant in *source*, every imported module path (``from pkg import mod`` as ``pkg.mod``) and
    every relative ``import_module(name, package)`` target, resolved."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield from (f'{node.module}.{alias.name}' for alias in node.names)
        elif isinstance(node, ast.Call) and node.args:
            name = _folded_str(node.args[0])
            package = next((_folded_str(kw.value) for kw in node.keywords if kw.arg == 'package'),
                           _folded_str(node.args[1]) if len(node.args) > 1 else None)
            if name and package and name.startswith('.'):
                try:
                    yield resolve_name(name, package)
                except (ImportError, ValueError):
                    pass
        value = _folded_str(node)
        if value is not None:
            yield value


def _names_a_home_in_code(source):
    code = _code_without_comments(source)
    return any(home in code for home in _FUNCTION_HOMES)


def _names_a_home_in_ast(source):
    return any(home in name for name in _module_names(source) for home in _FUNCTION_HOMES)


def test_only_mcp_runtime_names_the_agent_mcp_function_homes():
    """MCP_FUNCTION_HOMES is the one place WebUI names these Agent modules. No other api/ module names one in its code
    (comments stripped; docstrings and log messages count), in a str constant once ``+``, implicit and f-string
    concatenation of constants are folded, as an imported module (``from tools.mcp import manager``) or as a relative
    ``import_module(name, package)`` target. A name assembled at run time (from variables, ``str.join``, ``%`` or
    ``format``) is not seen; test_every_mcp_function_lookup_uses_the_shared_homes covers the agent_attr lookups."""
    api_dir = Path(__file__).resolve().parents[1] / 'api'
    sources = {path.relative_to(api_dir.parent).as_posix(): path.read_text(encoding='utf-8')
               for path in sorted(api_dir.rglob('*.py'))}
    assert all(home in _code_without_comments(sources['api/mcp_runtime.py']) for home in _FUNCTION_HOMES)
    assert {name for name, source in sources.items() if _names_a_home_in_code(source)} == {'api/mcp_runtime.py'}
    assert {name for name, source in sources.items() if _names_a_home_in_ast(source)} == {'api/mcp_runtime.py'}


@pytest.mark.parametrize('source, in_code, in_ast', [
    pytest.param('agent_attr("tools.mcp_tool", "discover_mcp_tools", home="tools.mcp.manager")', True, True,
                 id='keyword-arg'),
    pytest.param('import tools.mcp.manager', True, True, id='import-statement'),
    pytest.param('from tools.mcp.manager import discover_mcp_tools', True, True, id='from-module-import-name'),
    pytest.param('def f():\n    """Agent main moved these to tools.mcp.manager."""', True, True, id='docstring'),
    pytest.param('from tools.mcp import manager', False, True, id='from-package-import-module'),
    pytest.param('from tools import mcp_tool_discovery as d', False, True, id='from-tools-import-alias'),
    pytest.param('importlib.import_module(".manager", "tools.mcp")', False, True, id='relative-import_module'),
    pytest.param('importlib.import_module(".manager", package="tools.mcp")', False, True,
                 id='relative-import_module-keyword-package'),
    pytest.param('importlib.import_module("..mcp.manager", "tools.x")', False, True, id='relative-import_module-up'),
    pytest.param('importlib.import_module("tools.mcp" + ".manager")', False, True, id='plus-concatenation'),
    pytest.param('importlib.import_module(f"tools.mcp.{\'manager\'}")', False, True, id='f-string'),
    pytest.param('importlib.import_module("tools.mcp" ".manager")', False, True, id='implicit-concatenation'),
    pytest.param('importlib.import_module("tools.mcp_tool" "_discovery")', False, True,
                 id='implicit-concatenation-discovery'),
    pytest.param('x = 1  # see tools.mcp.manager', False, False, id='comment-only'),
    pytest.param('from tools.mcp import models', False, False, id='sibling-module'),
    pytest.param('importlib.import_module(".models", "tools.mcp")', False, False, id='relative-sibling'),
    pytest.param('importlib.import_module("tools.mcp" + ".models")', False, False, id='concatenated-sibling'),
])
def test_the_home_guard_sees_each_spelling_of_a_home(source, in_code, in_ast):
    """The checks used above, on one snippet each: in_code is the comment-stripped text scan, in_ast the AST pass that
    folds constants and resolves imports (the spellings the text scan misses)."""
    assert (_names_a_home_in_code(source), _names_a_home_in_ast(source)) == (in_code, in_ast)


def test_every_mcp_function_lookup_uses_the_shared_homes():
    """discover/register/get_mcp_status lookups all use MCP_FUNCTION_HOMES, so none misses tools.mcp.manager."""
    import ast

    from api.mcp_runtime import MCP_FUNCTION_HOMES

    assert MCP_FUNCTION_HOMES[-1] == 'tools.mcp.manager'
    names = {'discover_mcp_tools', 'register_mcp_servers', 'get_mcp_status'}
    found = []
    for path in sorted(Path(__file__).resolve().parents[1].joinpath('api').glob('*.py')):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if not (isinstance(node, ast.Call) and len(node.args) >= 3):
                continue
            func = node.func
            if (func.id if isinstance(func, ast.Name) else getattr(func, 'attr', None)) != 'agent_attr':
                continue
            owner, name, home = node.args[:3]
            if not (isinstance(owner, ast.Constant) and owner.value == 'tools.mcp_tool'):
                continue
            if isinstance(name, ast.Constant) and name.value in names:
                found.append((path.name, name.value))
                assert isinstance(home, ast.Name) and home.id == 'MCP_FUNCTION_HOMES', (path.name, name.value)
    assert ('streaming.py', 'discover_mcp_tools') in found
    assert {n for _, n in found} == names
