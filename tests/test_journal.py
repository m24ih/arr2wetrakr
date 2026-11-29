import json
from copy import deepcopy
from pathlib import Path

import pytest

from arr2wetrakr.journal import Recorder, undo
from arr2wetrakr.wetrakr import WeTrakrError


class Client:
    def __init__(self):
        self.copy = None
        self.track = None
        self.deleted = 0

    def get(self, path):
        if path == '/account/settings':
            return {'id': 7}
        if self.copy is None:
            raise WeTrakrError('missing', 404)
        if path.startswith('/sync/library/movies/'):
            return {'id': 3, 'library': {'copies': [deepcopy(self.copy)]}}
        return deepcopy(self.copy)

    def pages(self, path, params):
        if path.startswith('/sync/tracking/'):
            return iter([{'id': 3, 'interactions': {'user': {'tracking': {'last': self.track}}}}] if self.track else [])
        if path == '/sync/library/movies':
            return iter([{'id': 3, 'library': {'copies': [self.copy]}}] if self.copy else [])
        return iter([])

    def delete(self, path):
        self.copy = None
        self.deleted += 1
        return {'deleted': {'copies': 1}}

    def post(self, path, payload):
        self.track = None
        return {'removed': {'planning': {'movies': 1}}, 'notFound': {}}


def new_copy():
    return {'id': 4, 'target': 'movie', 'media_id': 3, 'ownership': 'owned', 'copy_key': 'arr2wetrakr:x', 'updated_at': 'v1'}


def test_new_copy_undo_is_guarded_and_idempotent(tmp_path):
    client = Client()
    recorder = Recorder(client, tmp_path / 'token')
    entries = recorder.before('library', {'movies': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': True}]})
    client.copy = new_copy()
    recorder.after(entries, {'copies': [{'id': 4, 'target': 'movie', 'media_id': 3, 'result': 'added'}]}, True)
    recorder.finish(True)
    path = Path(str(tmp_path / 'token') + '.runs') / (recorder.run_id + '.json')
    assert path.stat().st_mode & 0o777 == 0o600
    assert undo(client, tmp_path / 'token', recorder.run_id)['ready'] == 1
    client.copy['updated_at'] = 'v2'
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['skipped'] == 1
    client.copy = new_copy()
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['undone'] == 1
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['undone'] == 0
    assert client.deleted == 1


def test_pending_and_wrong_account_fail_closed(tmp_path):
    client = Client()
    recorder = Recorder(client, tmp_path / 'token')
    recorder.before('library', {'movies': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': True}]})
    client.copy = new_copy()
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['skipped'] == 1
    assert client.deleted == 0
    data = json.loads(recorder.path.read_text())
    data['account_id'] = 99
    recorder.path.write_text(json.dumps(data))
    with pytest.raises(WeTrakrError):
        undo(client, tmp_path / 'token', recorder.run_id, True)
    with pytest.raises(WeTrakrError):
        undo(client, tmp_path / 'token', '../outside', True)


def test_planning_change_is_preserved(tmp_path):
    client = Client()
    recorder = Recorder(client, tmp_path / 'token')
    entries = recorder.before('tracking', {'movies': [{'id': 3, 'status': 'planning'}]})
    client.track = {'status': 'planning', 'tracked_at': 'one'}
    recorder.after(entries, {'added': {'planning': {'movies': 1}}, 'removed': {}}, True)
    client.track['tracked_at'] = 'two'
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['skipped'] == 1
    client.track['tracked_at'] = 'one'
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['undone'] == 1


def test_malformed_tracking_and_missing_response_proof_are_never_undone(tmp_path):
    client = Client()
    client.track = {'status': 'planning'}
    recorder = Recorder(client, tmp_path / 'token')
    with pytest.raises(WeTrakrError):
        recorder.before('tracking', {'movies': [{'id': 3, 'status': 'planning'}]})
    client.track = None
    entries = recorder.before('tracking', {'movies': [{'id': 3, 'status': 'planning'}]})
    client.track = {'status': 'planning', 'tracked_at': 'one'}
    recorder.after(entries, {'added': {}}, True)
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['skipped'] == 1
    assert client.track is not None


def test_show_chunks_merge_without_losing_earlier_episodes(tmp_path):
    class ShowClient(Client):
        def __init__(self):
            super().__init__()
            self.episodes = []
        def get(self, path):
            if path.startswith('/sync/library/shows/'):
                if self.copy is None:
                    raise WeTrakrError('missing', 404)
                return {'id': 3, 'library': {'copies': [deepcopy(self.copy)]}}
            return super().get(path)
        def pages(self, path, params):
            if path == '/sync/library/episodes':
                return iter([{'episode': {'season_number': s, 'number': n}, 'library': {'copy_id': 4}} for s, n in self.episodes])
            return super().pages(path, params)
    client = ShowClient()
    recorder = Recorder(client, tmp_path / 'token')
    first = recorder.before('library', {'shows': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': True, 'seasons': [{'number': 1, 'episodes': [{'number': 1}]}]}]})
    client.copy = {'id': 4, 'target': 'show', 'media_id': 3, 'ownership': 'owned', 'copy_key': 'arr2wetrakr:x', 'updated_at': 'v1'}
    client.episodes = [(1, 1)]
    recorder.after(first, {'copies': [{'id': 4, 'target': 'show', 'media_id': 3, 'result': 'added'}]}, True)
    second = recorder.before('library', {'shows': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': True, 'seasons': [{'number': 1, 'episodes': [{'number': 2}]}]}]})
    client.copy['updated_at'] = 'v2'
    client.episodes.append((1, 2))
    recorder.after(second, {'copies': [{'id': 4, 'target': 'show', 'media_id': 3, 'result': 'added_items'}]}, True)
    assert [a['state'] for a in recorder.data['actions']] == ['ready', 'merged']
    assert recorder.data['actions'][0]['membership'] == [[1, 1], [1, 2]]
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['undone'] == 1


def test_new_copy_with_concurrent_note_stays_pending(tmp_path):
    client = Client()
    recorder = Recorder(client, tmp_path / 'token')
    entries = recorder.before('library', {'movies': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': True}]})
    client.copy = {**new_copy(), 'notes': 'Keep this'}
    result = recorder.after(entries, {'copies': [{'id': 4, 'target': 'movie', 'media_id': 3, 'result': 'added'}]}, True)
    assert not result
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['skipped'] == 1
    assert client.deleted == 0


def test_malformed_api_response_is_sanitized_and_remains_pending(tmp_path):
    client = Client()
    recorder = Recorder(client, tmp_path / 'token')
    entries = recorder.before('tracking', {'movies': [{'id': 3, 'status': 'planning'}]})
    with pytest.raises(WeTrakrError, match='Invalid API response'):
        recorder.after(entries, {'added': []}, True)
    assert entries[0]['state'] == 'pending'


def test_existing_copy_incremental_episodes_undo_via_put(tmp_path):
    class ExistingShowClient(Client):
        def __init__(self):
            super().__init__()
            self.copy = {'id': 4, 'target': 'show', 'media_id': 3, 'ownership': 'owned', 'copy_key': 'arr2wetrakr:x', 'updated_at': 'v1'}
            self.episodes = [(1, 1)]
            self.puts = []

        def get(self, path):
            if path.startswith('/sync/library/shows/'):
                return {'id': 3, 'library': {'copies': [deepcopy(self.copy)]}}
            return super().get(path)

        def pages(self, path, params):
            if path == '/sync/library/episodes':
                return iter([{'episode': {'season_number': s, 'number': n}, 'library': {'copy_id': 4}} for s, n in self.episodes])
            return super().pages(path, params)

        def put(self, path, payload):
            self.puts.append((path, deepcopy(payload)))
            to_remove = {(e['season'], e['number']) for e in payload.get('episodes_remove', [])}
            self.episodes = [ep for ep in self.episodes if ep not in to_remove]
            return {'id': 4}

    client = ExistingShowClient()
    recorder = Recorder(client, tmp_path / 'token')
    entries = recorder.before('library', {'shows': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': False, 'seasons': [{'number': 1, 'episodes': [{'number': 2}, {'number': 3}]}]}]})
    client.copy['updated_at'] = 'v2'
    client.episodes.extend([(1, 2), (1, 3)])
    assert recorder.after(entries, {'copies': [{'id': 4, 'target': 'show', 'media_id': 3, 'result': 'added_items'}]}, True)
    recorder.finish(True)
    res = undo(client, tmp_path / 'token', recorder.run_id, True)
    assert res['undone'] == 1
    assert client.puts == [('/sync/library/copies/4', {'episodes_remove': [{'season': 1, 'number': 2}, {'season': 1, 'number': 3}]})]
    assert client.episodes == [(1, 1)]


def test_nested_tracking_and_episode_library_fallback(tmp_path):
    class NestedClient(Client):
        def __init__(self):
            super().__init__()
            self.copy = {'id': 4, 'target': 'show', 'media_id': 3, 'ownership': 'owned', 'copy_key': 'arr2wetrakr:x', 'updated_at': 'v1'}
            self.episodes = [(1, 1)]

        def get(self, path):
            if path.startswith('/sync/library/shows/'):
                return {'id': 3, 'library': {'copies': [deepcopy(self.copy)]}}
            return super().get(path)

        def pages(self, path, params):
            if path == '/sync/tracking/planning/movies':
                return iter([{'movie': {'id': 3}, 'interactions': {'user': {'tracking': {'last': self.track}}}}] if self.track else [])
            if path == '/sync/library/episodes':
                return iter([{'episode': {'season_number': s, 'number': n, 'library': {'copy_id': 4}}} for s, n in self.episodes])
            return super().pages(path, params)

    client = NestedClient()
    recorder = Recorder(client, tmp_path / 'token')
    entries = recorder.before('tracking', {'movies': [{'id': 3, 'status': 'planning'}]})
    client.track = {'status': 'planning', 'tracked_at': 'one'}
    assert recorder.after(entries, {'added': {'planning': {'movies': 1}}, 'removed': {}}, True)
    assert undo(client, tmp_path / 'token', recorder.run_id)['ready'] == 1

    ep_entries = recorder.before('library', {'shows': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': False, 'seasons': [{'number': 1, 'episodes': [{'number': 2}]}]}]})
    client.copy['updated_at'] = 'v2'
    client.episodes.append((1, 2))
    assert recorder.after(ep_entries, {'copies': [{'id': 4, 'target': 'show', 'media_id': 3, 'result': 'added_items'}]}, True)


def test_noop_recorder_creates_no_journal_file(tmp_path):
    client = Client()
    recorder = Recorder(client, tmp_path / 'token')
    recorder.finish(True)
    assert not recorder.path.exists()


def test_copy_with_collected_at_and_no_updated_at_is_verified_and_undone(tmp_path):
    client = Client()
    recorder = Recorder(client, tmp_path / 'token')
    entries = recorder.before('library', {'movies': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': True}]})
    client.copy = {'id': 4, 'target': 'movie', 'media_id': 3, 'ownership': 'owned', 'copy_key': 'arr2wetrakr:x', 'collected_at': '2026-11-29T14:27:43.250Z', 'status': 'created'}
    assert recorder.after(entries, {'copies': [{'id': 4, 'target': 'movie', 'media_id': 3, 'result': 'added'}]}, True)
    recorder.finish(True)
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['undone'] == 1
    assert client.deleted == 1


def test_restored_copy_with_updated_result_is_verified_and_undone(tmp_path):
    client = Client()
    recorder = Recorder(client, tmp_path / 'token')
    entries = recorder.before('library', {'movies': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': True}]})
    client.copy = new_copy()
    assert recorder.after(entries, {'copies': [{'id': 4, 'target': 'movie', 'media_id': 3, 'result': 'updated'}]}, True)
    recorder.finish(True)
    assert undo(client, tmp_path / 'token', recorder.run_id, True)['undone'] == 1
    assert client.deleted == 1


def test_list_runs_returns_newest_first_and_handles_missing_dir(tmp_path):
    from arr2wetrakr.journal import list_runs

    token_path = tmp_path / 'token'
    assert list_runs(token_path) == []

    client = Client()
    r1 = Recorder(client, token_path)
    entries = r1.before('library', {'movies': [{'id': 3, 'copy_key': 'arr2wetrakr:x', 'new_copy': True}]})
    client.copy = new_copy()
    r1.after(entries, {'copies': [{'id': 4, 'target': 'movie', 'media_id': 3, 'result': 'added'}]}, True)
    r1.data['created_at'] = '2026-11-28T10:00:00+00:00'
    r1.finish(True)

    r2 = Recorder(client, token_path)
    r2.data['created_at'] = '2026-11-29T10:00:00+00:00'
    r2.save()
    r2.finish(False)

    runs = list_runs(token_path)
    assert [r['run_id'] for r in runs] == [r2.run_id, r1.run_id]
    assert runs[0]['status'] == 'partial'
    assert runs[1]['status'] == 'success'
    assert runs[1]['ready'] == 1
    assert runs[1]['finished_at'] is not None
