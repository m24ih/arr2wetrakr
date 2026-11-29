"""Durable, conservative record of sync writes and their targeted reversal."""

import hashlib
import json
import os
import re
import tempfile
import uuid
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path

from arr2wetrakr.wetrakr import WeTrakrError


def _response_guard(fn):
    @wraps(fn)
    def guarded(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise WeTrakrError('Invalid API response or sync journal; outcome may be uncertain') from None
    return guarded


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _account(client):
    data = client.get('/account/settings')
    account = data.get('id') if isinstance(data, dict) else None
    if type(account) is not int or account <= 0:
        raise WeTrakrError('Cannot identify WeTrakr account')
    return account


def _write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.journal-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(data, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _path(token_path, run_id):
    if not isinstance(run_id, str) or not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise WeTrakrError('Invalid run ID')
    return Path(str(token_path) + '.runs') / (run_id + '.json')


def _unwrap(row, key):
    return row.get(key, row) if isinstance(row, dict) and isinstance(row.get(key), dict) else row


def _tracking(client, kind, media_id):
    rows = list(client.pages('/sync/tracking/planning/' + kind, {'extended': 'interactions', 'limit': 100}))
    matches = [r for r in rows if _unwrap(r, kind[:-1]).get('id') == media_id]
    if not matches:
        return None
    if len(matches) != 1:
        raise WeTrakrError('Ambiguous tracking item')
    row = matches[0]
    item = _unwrap(row, kind[:-1])
    interactions = row.get('interactions') or (item.get('interactions') if isinstance(item, dict) else None) or {}
    last = ((interactions.get('user') or {}).get('tracking') or {}).get('last')
    if not isinstance(last, dict) or last.get('status') != 'planning' or not isinstance(last.get('tracked_at'), str) or not last['tracked_at']:
        raise WeTrakrError('Tracking revision unavailable')
    return last


def _copies(client, kind, media_id):
    try:
        row = client.get('/sync/library/' + kind + '/' + str(media_id))
    except WeTrakrError as exc:
        if exc.status == 404:
            return {}
        raise
    if not isinstance(row, dict) or row.get('id') != media_id or not isinstance(row.get('library', {}).get('copies'), list):
        raise WeTrakrError('Cannot identify library copies')
    copies = row['library']['copies']
    if any(type(c.get('id')) is not int or c['id'] <= 0 for c in copies):
        raise WeTrakrError('Cannot identify library copies')
    return {c['id']: client.get('/sync/library/copies/' + str(c['id'])) for c in copies}


def _membership(client, media_id, copy_id):
    rows = client.pages('/sync/library/episodes', {'ownership': 'all', 'show_id': media_id, 'limit': 100})
    result = []
    for row in rows:
        ep = row.get('episode', row)
        lib = row.get('library') or (ep.get('library') if isinstance(ep, dict) else None) or {}
        if lib.get('copy_id') != copy_id:
            continue
        if type(ep.get('season_number')) is not int or type(ep.get('number')) is not int:
            raise WeTrakrError('Cannot identify copy episodes')
        result.append([ep['season_number'], ep['number']])
    if len(result) != len({tuple(e) for e in result}):
        raise WeTrakrError('Duplicate copy episode')
    return sorted(result)


def _valid_copy(copy, kind, media_id, copy_id):
    if not (isinstance(copy, dict) and copy.get('id') == copy_id and copy.get('target') == kind[:-1]
            and copy.get('media_id') == media_id):
        return False
    stamp = copy.get('updated_at') or copy.get('collected_at')
    return isinstance(stamp, str) and bool(stamp)


def _utc_now():
    return datetime.now(UTC).isoformat(timespec='seconds')


class Recorder:
    def __init__(self, client, token_path):
        self.client = client
        self.run_id = uuid.uuid4().hex
        self.path = _path(token_path, self.run_id)
        self.data = {
            'version': 1,
            'account_id': _account(client),
            'run_id': self.run_id,
            'created_at': _utc_now(),
            'status': 'running',
            'actions': [],
        }

    def save(self):
        _write(self.path, self.data)

    @_response_guard
    def before(self, target, payload):
        entries = []
        for kind in ('movies', 'shows'):
            for row in payload.get(kind, []):
                media_id = row.get('id')
                if type(media_id) is not int or media_id <= 0:
                    raise WeTrakrError('Cannot journal unidentified item')
                entry = {'target': target, 'kind': kind, 'id': media_id, 'request': row, 'state': 'pending'}
                if target == 'library':
                    before = _copies(self.client, kind, media_id)
                    key = row.get('copy_key')
                    matching = [c for c in before.values() if c.get('copy_key') == key]
                    prior = [a for a in self.data['actions'] if a.get('state') == 'ready' and a.get('target') == 'library' and a.get('kind') == kind and a.get('id') == media_id and a.get('request', {}).get('copy_key') == key]
                    own_previous = len(prior) == 1 and len(matching) == 1 and prior[0].get('after') == _digest(matching[0])
                    if not key or len(matching) > 1 or (row.get('new_copy') and matching and not own_previous):
                        raise WeTrakrError('Library copy changed since planning')
                    if not row.get('new_copy') and (len(matching) != 1 or matching[0].get('ownership') != 'owned'):
                        raise WeTrakrError('Managed copy changed since planning')
                    if kind == 'movies' and any(c.get('ownership') == 'owned' for c in before.values()):
                        raise WeTrakrError('Movie became owned since planning')
                    entry['before'] = {str(k): _digest(v) for k, v in before.items()}
                    if kind == 'shows':
                        memberships = {str(k): _membership(self.client, media_id, k) for k in before}
                        requested = {(s['number'], e['number']) for s in row['seasons'] for e in s['episodes']}
                        if any(requested.intersection(map(tuple, memberships[str(k)])) for k, c in before.items() if c.get('ownership') == 'owned'):
                            raise WeTrakrError('Episode became owned since planning')
                        entry['before_membership'] = memberships
                else:
                    statuses = ('planning', 'watched', 'dropped', 'playing') if kind == 'movies' else ('planning', 'watching', 'waiting', 'watched', 'dropped', 'hold')
                    for status in statuses:
                        rows = self.client.pages(f'/sync/tracking/{status}/{kind}', {'compact': 'true', 'limit': 1000})
                        if any(_unwrap(r, kind[:-1]).get('id') == media_id for r in rows):
                            raise WeTrakrError('Tracking item already exists')
                    previous = _tracking(self.client, kind, media_id)
                    if previous is not None:
                        raise WeTrakrError('Tracking item already exists')
                    entry['before'] = None
                entries.append(entry)
        self.data['actions'].extend(entries)
        self.save()
        return entries

    @_response_guard
    def after(self, entries, response, successful):
        if not successful:
            return
        for entry in entries:
            kind, media_id = entry['kind'], entry['id']
            if entry['target'] == 'tracking':
                added = response.get('added', {}).get('planning', {}).get(kind)
                removed = response.get('removed', {})
                def nonzero(value):
                    return any(nonzero(v) for v in value.values()) if isinstance(value, dict) else bool(value)
                if type(added) is not int or added != 1 or nonzero(removed):
                    continue
                after = _tracking(self.client, kind, media_id)
                if entry['before'] is None and after is not None:
                    entry.update(state='ready', after=_digest(after))
            else:
                before = entry['before']
                after = _copies(self.client, kind, media_id)
                changed = [(cid, copy) for cid, copy in after.items() if before.get(str(cid)) != _digest(copy)]
                if len(changed) != 1:
                    continue
                cid, copy = changed[0]
                evidence = [r for r in response.get('copies', []) if isinstance(r, dict) and r.get('id') == cid and r.get('target') == kind[:-1] and r.get('media_id') == media_id]
                if not _valid_copy(copy, kind, media_id, cid) or len(evidence) != 1 or evidence[0].get('result') not in ('added', 'updated', 'added_items'):
                    continue
                if any(copy.get(k) != entry['request'][k] for k in ('ownership', 'digital_source') if k in entry['request']):
                    continue
                metadata = entry['request'].get('metadata', {})
                if not isinstance(copy.get('metadata', {}), dict) or any(copy.get('metadata', {}).get(k) != v for k, v in metadata.items()):
                    continue
                if entry['request'].get('collected_at') == 'unknown' and copy.get('collected_at_unknown') is not True:
                    continue
                old = before.get(str(cid))
                private_fields = ('edition', 'packaging', 'region', 'discs', 'condition', 'barcode', 'location', 'notes', 'purchase', 'loan', 'digital_source_detail', 'video_codec', 'bitrate', 'audio_languages', 'subtitle_languages')
                if old is None and any(copy.get(k) not in (None, '', [], {}) and k not in entry['request'] for k in private_fields):
                    continue
                if old is not None and evidence[0]['result'] not in ('updated', 'added_items'):
                    continue
                if copy.get('ownership') != 'owned':
                    continue
                if entry['request'].get('copy_key') and copy.get('copy_key') != entry['request']['copy_key']:
                    continue
                membership = _membership(self.client, media_id, cid) if kind == 'shows' else []
                if old is None and kind == 'shows':
                    requested = sorted((s['number'], ep['number']) for s in entry['request']['seasons'] for ep in s['episodes'])
                    if sorted(map(tuple, membership)) != requested:
                        continue
                if old is not None:
                    if kind != 'shows' or copy.get('copy_key') != entry['request'].get('copy_key'):
                        continue
                    old_membership = entry['before_membership'].get(str(cid), [])
                    added = sorted(set(map(tuple, membership)) - set(map(tuple, old_membership)))
                    requested = sorted((s['number'], ep['number']) for s in entry['request']['seasons'] for ep in s['episodes'])
                    if not added or added != requested or not set(map(tuple, old_membership)).issubset(set(map(tuple, membership))):
                        continue
                    entry['episodes_remove'] = [{'season': s, 'number': n} for s, n in added]
                entry.update(state='ready', copy_id=cid, after=_digest(copy), membership=membership, new_copy=old is None)
                # Consecutive chunks for the same copy form one reversible action.
                earlier = [e for e in self.data['actions'] if e is not entry and e.get('state') == 'ready' and e.get('copy_id') == cid]
                if len(earlier) == 1 and old == earlier[0]['after']:
                    previous = earlier[0]
                    previous['after'] = entry['after']
                    previous['membership'] = entry['membership']
                    if not previous['new_copy']:
                        previous['episodes_remove'].extend(entry.get('episodes_remove', []))
                    entry['state'] = 'merged'
            self.save()
        return all(entry['state'] in ('ready', 'merged') for entry in entries)

    def finish(self, success):
        if self.data['actions'] or self.path.exists():
            self.data['status'] = 'success' if success else 'partial'
            self.data['finished_at'] = _utc_now()
            self.save()


def list_runs(token_path):
    """Return recorded sync runs sorted newest-first without raising on missing storage."""
    runs_dir = Path(str(token_path) + '.runs')
    if not runs_dir.is_dir():
        return []
    items = []
    for path in runs_dir.glob('*.json'):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec='seconds')
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('run_id'), str):
            continue
        actions = data.get('actions') if isinstance(data.get('actions'), list) else []
        counts = {'ready': 0, 'undone': 0, 'pending': 0, 'merged': 0}
        for action in actions:
            state = action.get('state') if isinstance(action, dict) else None
            if state in counts:
                counts[state] += 1
            elif state == 'undo_pending':
                counts['pending'] += 1
        created_at = data.get('created_at')
        if not isinstance(created_at, str) or not created_at:
            created_at = mtime
        items.append({
            'run_id': data['run_id'],
            'created_at': created_at,
            'finished_at': data.get('finished_at') if isinstance(data.get('finished_at'), str) else None,
            'status': data.get('status') if isinstance(data.get('status'), str) else 'unknown',
            'account_id': data.get('account_id') if type(data.get('account_id')) is int else None,
            'total_actions': len(actions),
            **counts,
        })
    items.sort(key=lambda item: (item['created_at'], item['run_id']), reverse=True)
    return items


@_response_guard
def undo(client, token_path, run_id, apply=False):
    path = _path(token_path, run_id)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise WeTrakrError('Cannot read sync journal') from None
    if not isinstance(data, dict) or data.get('version') != 1 or data.get('run_id') != run_id or data.get('account_id') != _account(client) or not isinstance(data.get('actions'), list):
        raise WeTrakrError('Invalid journal or different account')
    result = {'run_id': run_id, 'mode': 'apply' if apply else 'preview', 'ready': 0, 'skipped': 0, 'undone': 0}
    for entry in reversed(data['actions']):
        if entry.get('state') != 'ready':
            result['skipped'] += 1
            continue
        kind, media_id = entry['kind'], entry['id']
        if entry['target'] == 'tracking':
            safe = (current_tracking := _tracking(client, kind, media_id)) is not None and _digest(current_tracking) == entry['after']
        else:
            cid = entry['copy_id']
            try:
                current = client.get('/sync/library/copies/' + str(cid))
            except WeTrakrError as exc:
                if exc.status != 404:
                    raise
                current = None
            safe = (_valid_copy(current, kind, media_id, cid) and _digest(current) == entry['after'] and
                    (kind != 'shows' or _membership(client, media_id, cid) == entry['membership']))
        if not safe:
            result['skipped'] += 1
            continue
        result['ready'] += 1
        if not apply:
            continue
        # A crash or uncertain response after this point must never be replayed automatically.
        entry['state'] = 'undo_pending'
        _write(path, data)
        if entry['target'] == 'tracking':
            response = client.post('/sync/tracking/remove', {kind: [{'id': media_id, 'status': 'planning'}]})
            removed_count = response.get('removed', {}).get('planning', {}).get(kind) if isinstance(response, dict) else None
            if not isinstance(response, dict) or type(removed_count) is not int or removed_count != 1 or response.get('notFound', {}).get(kind):
                raise WeTrakrError('Undo result uncertain')
        elif entry['new_copy']:
            response = client.delete('/sync/library/copies/' + str(cid))
            deleted_count = response.get('deleted', {}).get('copies') if isinstance(response, dict) else None
            if not isinstance(response, dict) or type(deleted_count) is not int or deleted_count != 1:
                raise WeTrakrError('Undo result uncertain')
        else:
            client.put('/sync/library/copies/' + str(cid), {'episodes_remove': entry['episodes_remove']})
            removed = {(e['season'], e['number']) for e in entry['episodes_remove']}
            expected = sorted(set(map(tuple, entry['membership'])) - removed)
            if sorted(map(tuple, _membership(client, media_id, cid))) != expected:
                raise WeTrakrError('Undo result uncertain')
        if entry['target'] == 'tracking' and _tracking(client, kind, media_id) is not None:
            raise WeTrakrError('Undo result uncertain')
        if entry['target'] == 'library' and entry['new_copy']:
            try:
                client.get('/sync/library/copies/' + str(cid))
            except WeTrakrError as exc:
                if exc.status != 404:
                    raise
            else:
                raise WeTrakrError('Undo result uncertain')
        entry['state'] = 'undone'
        _write(path, data)
        result['undone'] += 1
    return result
