"""Generation-specific process closure shared by resume and cleanup inspection."""
import json
import time
from .process import owned_status


def release_status(journal, row, *, check_controller=True):
    path = journal.root/'workers'/(row['worker_id']+'.json')
    never = journal.one("SELECT payload_json FROM events WHERE subject_id=? AND kind='controller-not-created' AND json_extract(payload_json,'$.generation')=? ORDER BY sequence DESC LIMIT 1", (row['worker_id'], row['generation']))
    if never:
        proof = json.loads(never['payload_json'])
        if proof.get('controller_created') is False and all(proof.get(k)==row[k] for k in ('worker_id','native_id','cwd','generation')):
            if not path.exists() or json.loads(path.read_text()).get('generation')!=row['generation']:
                return dict(released=True, generation=row['generation'], basis='controller-never-created', processes=[], reasons=[])
    result = dict(released=False, generation=row['generation'], basis='captured-process-and-pipe-closure', processes=[], reasons=[])
    if not path.exists():
        result['reasons'].append('Current-generation process manifest is missing')
        return result
    manifest = json.loads(path.read_text())
    if any(manifest.get(k) != row[k] for k in ('worker_id', 'generation', 'native_id')):
        result['reasons'].append('Process manifest does not match the current generation/history')
        return result
    records = ([manifest.get('owner')] if check_controller else []) + [manifest.get('native_process'), *manifest.get('native_descendants', [])]
    result['processes'] = [dict(pid=r['pid'], start=r['start'], state=owned_status(r)) for r in records if r]
    if any(r['state'] != 'DEAD' for r in result['processes']):
        result['reasons'].append('A captured process birth is live or cannot be inspected')
    cleanup = manifest.get('cleanup') or {}
    result['cleanup'] = cleanup
    if cleanup.get('state') != 'CLOSED' or cleanup.get('output_eof') is not True:
        result['reasons'].append('Positive native process and stdout/stderr EOF closure is missing')
    result['released'] = not result['reasons']
    return result


def _births(manifest, cleanup):
    records = [manifest.get('owner'), manifest.get('native_process'), *manifest.get('native_descendants', [])]
    records += [u.get('record') for u in cleanup.get('unresolved_processes') or [] if isinstance(u, dict)]
    unique = {}
    for record in records:
        if isinstance(record, dict):
            unique.setdefault((record.get('pid'), record.get('start')), record)
    return list(unique.values())


def reconcile_release(journal, row):
    """Re-judge a release that teardown left UNCERTAIN; finish it once every captured birth is DEAD.

    Teardown signals each captured birth once, with a short grace, and records an UNCERTAIN closure for
    any that has not exited yet. A descendant that exits later used to keep the worker RELEASING for
    ever: it refused input (CALLER_NOT_READY), resume and cleanup (issue 62). This check is the same
    proof teardown would have accepted, made again: the exact generation's manifest, pipes already at
    EOF, the provider exited, and the controller, the native process, every captured descendant and every
    unresolved birth DEAD. Anything else leaves the worker RELEASING. Returns True when it released it."""
    from .files import atomic_json
    from .recovery import settle_stopped_tasks
    if not row or row['state'] != 'RELEASING':
        return False
    path = journal.root/'workers'/(row['worker_id']+'.json')
    try:
        manifest = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    if any(manifest.get(k) != row[k] for k in ('worker_id', 'generation', 'native_id')) or not manifest.get('owner'):
        return False
    cleanup = manifest.get('cleanup')
    if not isinstance(cleanup, dict) or cleanup.get('state') != 'UNCERTAIN':
        return False
    if cleanup.get('output_eof') is not True or cleanup.get('provider_exited') is not True:
        return False
    births = _births(manifest, cleanup)
    states = [owned_status(r) for r in births]
    if any(state != 'DEAD' for state in states):
        return False
    now = time.time()
    manifest['cleanup'] = dict(state='CLOSED', output_eof=True, provider_exited=True, basis='captured-births-dead-on-recheck',
                               rechecked_at=now, checked_births=len(births), teardown=cleanup)
    with journal.transaction() as db:
        current = db.execute('SELECT state,generation FROM workers WHERE worker_id=?', (row['worker_id'],)).fetchone()
        if not current or current['state'] != 'RELEASING' or current['generation'] != row['generation']:
            return False
        atomic_json(path, manifest)
        settle_stopped_tasks(db, row['worker_id'], row['generation'], 'WORKER_RELEASED')
        db.execute("UPDATE workers SET state=CASE WHEN native_id IS NULL THEN 'FAILED' ELSE 'RELEASED_RESUMABLE' END "
                   "WHERE worker_id=? AND generation=? AND state='RELEASING'", (row['worker_id'], row['generation']))
    journal.event(row['worker_id'], 'release-rechecked', dict(worker_id=row['worker_id'], generation=row['generation'],
                  native_id=row['native_id'], checked_births=len(births), teardown_state=cleanup.get('state'), at=now))
    return True


def recheck_releasing(journal, worker_id=None):
    """Re-judge RELEASING workers (one, or all) and return the worker IDs this released."""
    rows = journal.all("SELECT * FROM workers WHERE state='RELEASING'" + (' AND worker_id=?' if worker_id else ''),
                       (worker_id,) if worker_id else ())
    released = []
    for row in rows:
        try:
            if reconcile_release(journal, dict(row)):
                released.append(row['worker_id'])
        except Exception:
            # A failed re-check proves nothing: the worker stays RELEASING, as before.
            continue
    return released
