import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from api import model_preferences as mp


@pytest.fixture
def store(tmp_path, monkeypatch):
    # Isolate the profile resolver too: a pin write for the named 'work'
    # profile now proves that profile's home exists, and that check must read a
    # throwaway home, never the real one (#8622 deleted-profile writes).
    from api import profiles as profiles
    home = tmp_path / 'hermes-home'
    (home / 'profiles' / 'work').mkdir(parents=True)
    monkeypatch.setattr(profiles, '_DEFAULT_HERMES_HOME', home)
    monkeypatch.setattr(profiles, '_root_profile_name_cache', {'default'})
    monkeypatch.setattr(profiles, '_root_profile_name_cache_loaded', True)
    monkeypatch.setattr(mp, '_state_dir', lambda: tmp_path)
    monkeypatch.setattr(mp, '_request_profile', lambda: 'default')
    mp._scan_cache.clear()
    return tmp_path


def test_pin_input_types_capacity_and_corrupt_file(store):
    for model, provider, pinned in [(123, 'p', True), ('m', [], True), ('m', 'p', 'yes')]:
        with pytest.raises(mp.PreferencesError):
            mp.apply_preferences(model, provider, pinned)
    for i in range(6):
        mp.apply_preferences(f'm{i}', 'p', True)
    with pytest.raises(mp.PreferencesError):
        mp.apply_preferences('seventh', 'p', True)
    path = mp._pins_file(store)
    path.write_text('{broken')
    with pytest.raises(mp.PreferencesError):
        mp.apply_preferences('m', 'p', True)
    assert path.read_text() == '{broken'


def test_pins_are_profile_scoped_and_concurrent(store, monkeypatch):
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda i: mp.apply_preferences(f'm{i}', 'p', True), range(6)))
    assert len(mp.get_preferences()['pins']) == 6
    monkeypatch.setattr(mp, '_request_profile', lambda: 'work')
    assert mp.get_preferences()['pins'] == []
    mp.apply_preferences('work-m', 'p', True)
    monkeypatch.setattr(mp, '_request_profile', lambda: 'default')
    assert len(mp.get_preferences()['pins']) == 6


def seed(store):
    sessions = store / 'sessions'
    journals = sessions / '_turn_journal'
    journals.mkdir(parents=True)
    entries = [{'session_id': 'legacy'}, {'session_id': 'work', 'profile': 'work'}]
    (sessions / '_index.json').write_text(json.dumps(entries))
    for entry in entries:
        sid = entry['session_id']
        (sessions / f'{sid}.json').write_text('{}')
        events = [dict(event='submitted', session_id=sid, stream_id=f's-{i}',
                       model=f'{sid}-m{i}', model_provider='p', created_at=9000)
                  for i in range(8)]
        events += [dict(event='submitted', model=['invalid'], model_provider='p',
                        stream_id='bad', created_at=9000)]
        (journals / f'{sid}~1.jsonl').write_text('\n'.join(map(json.dumps, events)) + '\n')
    return journals


def test_full_ranking_before_available_filter_and_cache_profile(store, monkeypatch):
    monkeypatch.setattr(mp.time, 'time', lambda: 10000)
    seed(store)
    data = mp.get_preferences()
    assert len(data['usage']) == 8
    monkeypatch.setattr(mp, '_request_profile', lambda: 'work')
    data = mp.get_preferences()
    assert len(data['usage']) == 8
    assert all(u['model'].startswith('work-') for u in data['usage'])


def test_dedup_window_compensation_and_exact_identity(store, monkeypatch):
    now = 3000000
    monkeypatch.setattr(mp.time, 'time', lambda: now)
    root = seed(store)
    events = [dict(event='submitted', stream_id='ok', model='@p:Model/x-y', model_provider='p', created_at=now-1),
              dict(event='submitted', stream_id='other-p', model='Model/x-y', model_provider='P', created_at=now-1),
              dict(event='submitted', stream_id='future', model='future', model_provider='p', created_at=now+1),
              dict(event='submitted', stream_id='old', model='old', model_provider='p', created_at=now-30*86400-1),
              dict(event='submitted', stream_id='comp', model='failed', model_provider='p', created_at=now-1),
              dict(event='submitted', stream_id='background', model='bg', model_provider='p', source='process_wakeup', created_at=now-1),
              dict(event='submitted', stream_id='legacy-wake', model='bg', model_provider='p', content='[ASYNC DELEGATION BATCH COMPLETE — d]\nresults', created_at=now-1),
              dict(event='submitted', stream_id='legacy-process', model='bg', model_provider='p', content='[IMPORTANT: Background process 123 completed normally (exit code 0).\nOutput: done]', created_at=now-1)]
    for name in ['legacy~1.jsonl', 'legacy~2.jsonl']:
        (root/name).write_text('\n'.join(map(json.dumps, events)))
    (root/'legacy~3.jsonl').write_text(json.dumps(dict(event='interrupted',stream_id='comp',reason='start_compensated')))
    rows=mp.get_preferences()['usage']
    assert {(r['model'],r['provider'],r['count']) for r in rows} == {('Model/x-y','p',1),('Model/x-y','P',1)}


class _JournalReadProbe:
    """Count UTF-8 bytes read from journal files without replacing their I/O."""

    def __init__(self, fh, reads):
        self._fh = fh
        self._reads = reads

    def __enter__(self):
        self._fh.__enter__()
        return self

    def __exit__(self, *args):
        return self._fh.__exit__(*args)

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def readline(self):
        line = self._fh.readline()
        if line:
            self._reads.append(len(line.encode('utf-8')))
        return line

    def __getattr__(self, name):
        return getattr(self._fh, name)


def _probe_journal_reads(monkeypatch):
    reads = []
    original_open = Path.open

    def probing_open(path, *args, **kwargs):
        fh = original_open(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get('mode', 'r')
        if '_turn_journal' in path.parts and 'r' in mode and 'b' not in mode:
            return _JournalReadProbe(fh, reads)
        return fh

    monkeypatch.setattr(Path, 'open', probing_open)
    return reads


def test_index_stamp_change_reuses_scanned_journal_prefix(store, monkeypatch):
    clock = [10000]
    monkeypatch.setattr(mp.time, 'time', lambda: clock[0])
    journals = seed(store)
    reads = _probe_journal_reads(monkeypatch)

    assert len(mp.get_preferences()['usage']) == 8
    assert sum(reads) > 0
    path = journals / 'legacy~1.jsonl'
    event = dict(event='submitted', stream_id='appended', model='appended-模型',
                 model_provider='p', created_at=9999)
    line = json.dumps(event, ensure_ascii=False) + '\n'
    with path.open('a', encoding='utf-8') as fh:
        fh.write(line)
    index = store / 'sessions' / '_index.json'
    index.write_text(index.read_text(encoding='utf-8') + ' ', encoding='utf-8')

    reads.clear()
    rows = mp.get_preferences()['usage']
    assert sum(reads) == len(line.encode('utf-8'))
    assert any(row['model'] == 'appended-模型' for row in rows)

    # Another index-only save must not reopen unchanged journals at all.
    reads.clear()
    index.write_text(index.read_text(encoding='utf-8') + '  ', encoding='utf-8')
    assert len(mp.get_preferences()['usage']) == 9
    assert reads == []

    # TTL expiry is also a cache miss, but unchanged files still cost no I/O.
    clock[0] += 16
    reads.clear()
    assert len(mp.get_preferences()['usage']) == 9
    assert reads == []


def test_replaced_journal_is_rescanned_instead_of_reusing_stale_offset(store, monkeypatch):
    monkeypatch.setattr(mp.time, 'time', lambda: 10000)
    journals = seed(store)
    reads = _probe_journal_reads(monkeypatch)
    assert len(mp.get_preferences()['usage']) == 8

    path = journals / 'legacy~1.jsonl'
    line = json.dumps(dict(event='submitted', stream_id='replacement',
                           model='replacement-model', model_provider='p',
                           created_at=9999)) + '\n'
    path.write_text(line, encoding='utf-8')
    index = store / 'sessions' / '_index.json'
    index.write_text(index.read_text(encoding='utf-8') + ' ', encoding='utf-8')

    reads.clear()
    rows = mp.get_preferences()['usage']
    assert sum(reads) == len(line.encode('utf-8'))
    assert [(row['model'], row['count']) for row in rows] == [('replacement-model', 1)]


def test_partial_journal_append_is_completed_without_losing_the_row(store, monkeypatch):
    monkeypatch.setattr(mp.time, 'time', lambda: 10000)
    journals = seed(store)
    assert len(mp.get_preferences()['usage']) == 8
    path = journals / 'legacy~1.jsonl'
    line = json.dumps(dict(event='submitted', stream_id='partial',
                           model='partial-model', model_provider='p',
                           created_at=9999)) + '\n'
    with path.open('a', encoding='utf-8') as fh:
        fh.write(line[:20])
    index = store / 'sessions' / '_index.json'
    index.write_text(index.read_text(encoding='utf-8') + ' ', encoding='utf-8')
    assert len(mp.get_preferences()['usage']) == 8

    with path.open('a', encoding='utf-8') as fh:
        fh.write(line[20:])
    index.write_text(index.read_text(encoding='utf-8') + ' ', encoding='utf-8')
    rows = mp.get_preferences()['usage']
    assert len(rows) == 9
    assert sum(row['count'] for row in rows if row['model'] == 'partial-model') == 1


def test_appended_compensation_uses_the_incremental_submitted_summary(store, monkeypatch):
    now = 10000
    monkeypatch.setattr(mp.time, 'time', lambda: now)
    journals = seed(store)
    reads = _probe_journal_reads(monkeypatch)
    assert len(mp.get_preferences()['usage']) == 8

    line = json.dumps(dict(event='interrupted', stream_id='s-0',
                           reason='start_compensated')) + '\n'
    with (journals / 'legacy~1.jsonl').open('a', encoding='utf-8') as fh:
        fh.write(line)
    index = store / 'sessions' / '_index.json'
    index.write_text(index.read_text(encoding='utf-8') + ' ', encoding='utf-8')

    reads.clear()
    rows = mp.get_preferences()['usage']
    assert sum(reads) == len(line.encode('utf-8'))
    assert len(rows) == 7
    assert all(row['model'] != 'legacy-m0' for row in rows)


@pytest.mark.parametrize('damaged_index', ['{broken', '{}'])
def test_completed_pin_write_survives_damaged_usage_index(store, damaged_index):
    sessions = store / 'sessions'
    sessions.mkdir()
    (sessions / '_index.json').write_text(damaged_index, encoding='utf-8')

    result = mp.apply_preferences('saved-despite-usage', 'p', True)
    assert result['pins'] == [{'model': 'saved-despite-usage', 'provider': 'p'}]
    assert result['usage'] == []
    assert mp.read_pins(store) == result['pins']

    (sessions / '_index.json').write_text('[]', encoding='utf-8')
    assert mp.get_preferences()['pins'] == result['pins']


def test_completed_pin_write_survives_journal_read_failure(store, monkeypatch):
    sessions = store / 'sessions'
    journals = sessions / '_turn_journal'
    journals.mkdir(parents=True)
    (sessions / '_index.json').write_text(json.dumps([{'session_id': 'legacy'}]), encoding='utf-8')
    (sessions / 'legacy.json').write_text('{}', encoding='utf-8')
    (journals / 'legacy~1.jsonl').write_text('', encoding='utf-8')
    original_open = Path.open

    def blocked_journal_open(path, *args, **kwargs):
        if '_turn_journal' in path.parts:
            raise OSError('journal unavailable')
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', blocked_journal_open)
    result = mp.apply_preferences('saved-despite-journal', 'p', True)
    assert result['pins'] == [{'model': 'saved-despite-journal', 'provider': 'p'}]
    assert result['usage'] == []
    assert mp.read_pins(store) == result['pins']
