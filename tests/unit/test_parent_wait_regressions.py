"""Regressions for a parent left waiting on a worker (issues 62 and 66).

Issue 62: a worker whose teardown judged its closure UNCERTAIN stayed RELEASING for ever, and a controller
that failed before a queued task started wrote no activity, so a mirror waiting on that task never ended.
Issue 66: a resume in wait mode never pushes, while status reported push_ready true without saying so.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from nativepeers.activity import Reader
from nativepeers.bridge_backend import result_error
from nativepeers.caller import Caller
from nativepeers.files import atomic_json, canonical
from nativepeers.journal import Journal
from nativepeers.models import new_id
from nativepeers.ownership import reconcile_release, recheck_releasing, release_status
from nativepeers.process import identity
from nativepeers.recovery import completion_notice, resume_worker
from nativepeers.delegation import latest_phase
from nativepeers.worker_process import Worker


def birth(command):
    """Start a child and return it with its captured birth record."""
    child = subprocess.Popen([sys.executable, '-c', command])
    deadline = time.monotonic() + 5
    while True:
        try:
            return child, identity(child.pid).json()
        except (ProcessLookupError, FileNotFoundError):
            if time.monotonic() > deadline:
                raise
            time.sleep(.01)


def dead_birth():
    child, record = birth('pass')
    child.wait(5)
    return record


class ReleaseRecheckTests(unittest.TestCase):
    """Issue 62, part 4: a release that teardown left UNCERTAIN is finished once every birth is DEAD."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal = Journal(Path(directory.name) / 'state')
        self.addCleanup(self.journal.close)
        self.children = []
        self.addCleanup(self.reap)

    def reap(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(5)

    def worker(self, *, native=None, descendants=(), cleanup=None, owner=None, task_state='RUNNING'):
        group, worker, task, native_id = new_id(), new_id(), new_id(), new_id()
        self.journal.db.execute('INSERT INTO groups VALUES(?,?,?,?,?)', (group, 'parent', canonical({'initial_tasks': [task]}).decode(), 'RUNNING', '{}'))
        self.journal.db.execute('INSERT INTO workers VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                (worker, group, None, 'claude', native_id, 'worker', 'sonnet', None, None,
                                 str(self.journal.root), None, 'RELEASING', 1, canonical({'spec': {}}).decode()))
        self.journal.db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?)', (task, worker, None, 'turn', task_state, None, None, 1, '{}'))
        native = native or dead_birth()
        manifest = dict(worker_id=worker, generation=1, native_id=native_id, owner=owner or dead_birth(),
                        native_process=native, native_descendants=list(descendants),
                        cleanup=cleanup or dict(state='UNCERTAIN', output_eof=True, provider_exited=True,
                                                unresolved_processes=[dict(record=d, state='LIVE') for d in descendants]))
        (self.journal.root / 'workers').mkdir(parents=True, exist_ok=True)
        atomic_json(self.journal.root / 'workers' / (worker + '.json'), manifest)
        return worker, task

    def row(self, worker):
        return dict(self.journal.one('SELECT * FROM workers WHERE worker_id=?', (worker,)))

    def test_a_descendant_that_outlives_teardown_releases_the_worker_once_it_exits(self):
        # The repro: a descendant briefly ignores SIGTERM, so teardown records UNCERTAIN and leaves it running.
        child, record = birth('import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(1.5)')
        self.children.append(child)
        worker, task = self.worker(descendants=[record])
        time.sleep(.2)
        os.kill(child.pid, signal.SIGTERM)
        self.assertEqual(recheck_releasing(self.journal), [], 'a live descendant must keep the worker RELEASING')
        self.assertEqual(self.row(worker)['state'], 'RELEASING')
        child.wait(10)
        self.assertEqual(recheck_releasing(self.journal), [worker])
        self.assertEqual(self.row(worker)['state'], 'RELEASED_RESUMABLE')
        manifest = json.loads((self.journal.root / 'workers' / (worker + '.json')).read_text())
        self.assertEqual(manifest['cleanup']['state'], 'CLOSED')
        self.assertEqual(manifest['cleanup']['teardown']['state'], 'UNCERTAIN')
        self.assertTrue(release_status(self.journal, self.row(worker))['released'])
        task_row = self.journal.one('SELECT state,terminal_reason FROM tasks WHERE task_id=?', (task,))
        self.assertEqual((task_row['state'], task_row['terminal_reason']), ('INTERRUPTED', 'DELIVERY_UNKNOWN_AFTER_OWNER_LOSS'))
        event = self.journal.one("SELECT payload_json FROM events WHERE subject_id=? AND kind='release-rechecked'", (worker,))
        self.assertEqual(json.loads(event['payload_json'])['checked_births'], 3)
        # A second check changes nothing.
        self.assertEqual(recheck_releasing(self.journal, worker), [])

    def test_a_queued_task_that_never_started_is_canceled_by_the_release(self):
        worker, task = self.worker()
        self.journal.db.execute("UPDATE tasks SET state='QUEUED',native_turn_id=NULL WHERE task_id=?", (task,))
        self.assertTrue(reconcile_release(self.journal, self.row(worker)))
        self.assertEqual(self.journal.one('SELECT state FROM tasks WHERE task_id=?', (task,))['state'], 'CANCELED')

    def test_the_worker_stays_releasing_without_the_full_proof(self):
        live = identity(os.getpid()).json()
        cases = {
            'controller still live': dict(owner=live),
            'native process still live': dict(native=live),
            'pipes not at EOF': dict(cleanup=dict(state='UNCERTAIN', output_eof=False, provider_exited=True)),
            'provider exit unknown': dict(cleanup=dict(state='UNCERTAIN', output_eof=True, provider_exited=None)),
            'teardown failed outright': dict(cleanup=dict(state='FAILED', output_eof=True, provider_exited=True)),
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                worker, _ = self.worker(**overrides)
                self.assertFalse(reconcile_release(self.journal, self.row(worker)))
                self.assertEqual(self.row(worker)['state'], 'RELEASING')

    def test_a_manifest_from_another_generation_proves_nothing(self):
        worker, _ = self.worker()
        self.journal.db.execute('UPDATE workers SET generation=2 WHERE worker_id=?', (worker,))
        self.assertFalse(reconcile_release(self.journal, self.row(worker)))
        self.assertEqual(self.row(worker)['state'], 'RELEASING')

    def test_an_unresolved_birth_outside_the_descendant_list_still_blocks_release(self):
        live = identity(os.getpid()).json()
        worker, _ = self.worker(cleanup=dict(state='UNCERTAIN', output_eof=True, provider_exited=True,
                                             unresolved_processes=[dict(record=live, state='LIVE')]))
        self.assertFalse(reconcile_release(self.journal, self.row(worker)))


class UnstartedTaskActivityTests(unittest.IsolatedAsyncioTestCase):
    """Issue 62, agent A: a controller that fails before a queued task starts still closes its activity."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal = Journal(Path(directory.name))
        self.addCleanup(self.journal.close)

    def fixture(self, generation=2):
        group, worker, earlier, task = new_id(), new_id(), new_id(), new_id()
        lease = {'provider_home': str(self.journal.root.resolve()), 'spec': {'provider': 'codex', 'model': 'gpt', 'max_task_turns': 8, 'wall_time_seconds': 5},
                 'binding': str(self.journal.root / 'bindings/test'), 'parent_key': 'parent'}
        policy = {'initial_tasks': [earlier], 'phases': {'1': [earlier], '2': [task]}}
        self.journal.db.execute('INSERT INTO groups VALUES(?,?,?,?,?)', (group, 'parent', canonical(policy).decode(), 'RESERVED', '{}'))
        self.journal.db.execute('INSERT INTO workers VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                (worker, group, 'peer', 'codex', new_id(), 'worker', 'gpt', None, None, str(self.journal.root), None, 'RESERVED', generation, canonical(lease).decode()))
        self.journal.db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?)', (earlier, worker, None, 'turn', 'COMPLETED', None, None, generation - 1, '{}'))
        self.journal.db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?)', (task, worker, None, None, 'QUEUED', None, None, generation,
                                                                             canonical({'text': 'follow up', 'initial': False}).decode()))
        w = Worker(self.journal, worker)
        w.emit = Mock()
        return w, task

    def events(self, worker):
        return Reader(self.journal.root, worker.row['worker_id']).read(0, limit=512)['events']

    async def test_a_resume_that_fails_in_prepare_writes_the_tasks_start_and_failure(self):
        worker, task = self.fixture()
        failure = {'code': 'PERMISSION_CAPABILITY_UNKNOWN', 'message': 'codex resume profile is unknown'}
        worker.fail_unstarted(failure)
        await worker.activity.close()
        found = [e for e in self.events(worker) if e.get('task_id') == task]
        self.assertEqual([e['kind'] for e in found][0], 'task.started')
        terminal = [e for e in found if e['kind'] == 'task.terminal']
        self.assertEqual(len(terminal), 1, found)
        self.assertEqual(terminal[0]['data']['status'], 'failed')
        self.assertEqual(terminal[0]['data']['error']['code'], 'PERMISSION_CAPABILITY_UNKNOWN')

    async def test_a_task_that_already_started_is_left_alone(self):
        worker, task = self.fixture()
        self.journal.db.execute("UPDATE tasks SET native_turn_id='turn' WHERE task_id=?", (task,))
        worker.fail_unstarted({'code': 'WORKER_CRASHED', 'message': 'boom'})
        await worker.activity.close()
        self.assertEqual([e for e in self.events(worker) if e.get('task_id') == task], [])

    async def test_a_failed_teardown_still_closes_the_open_task_generation(self):
        worker, task = self.fixture()
        from nativepeers.activity.context import begin_task
        begin_task(worker.activity, self.journal, worker.row, task, {'text': 'follow up'}, 'follow up')
        worker.close_provider = AsyncMock(side_effect=RuntimeError('teardown failed'))
        with self.assertRaises(RuntimeError):
            await worker.close()
        terminal = [e for e in self.events(worker) if e['kind'] == 'task.terminal' and e.get('task_id') == task]
        self.assertEqual([e['data']['status'] for e in terminal], ['interrupted'])

    def test_a_failed_task_result_carries_its_error_for_the_mirror(self):
        self.assertEqual(result_error({'code': 'PERMISSION_CAPABILITY_UNKNOWN', 'message': 'no profile'}),
                         {'code': 'PERMISSION_CAPABILITY_UNKNOWN', 'message': 'no profile'})
        self.assertEqual(result_error({'code': 'X'}), {'code': 'X', 'message': 'X'})
        self.assertIsNone(result_error(None))
        self.assertIsNone(result_error({}))


class ResumeCompletionModeTests(unittest.IsolatedAsyncioTestCase):
    """Issue 66: a wait-mode resume says that it will not push, and how to collect it."""

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.journal = Journal(self.root / 'state')
        self.addCleanup(self.journal.close)
        self.caller = Caller('peer', 'fixture-parent', new_id())
        parent = {'owner': identity(os.getpid()).json(), 'incarnation_id': self.caller.incarnation, 'policy': {'profiles': ['analysis']}}
        self.enterContext(patch('nativepeers.recovery.assert_released'))
        self.enterContext(patch('nativepeers.recovery.Registry.verify', return_value=parent))
        self.enterContext(patch('nativepeers.recovery.Delegation.ensure_supervisor', new_callable=AsyncMock))
        self.enterContext(patch('nativepeers.recovery.group_call', new_callable=AsyncMock))
        self.enterContext(patch('asyncio.create_subprocess_exec', side_effect=AssertionError('Native launch forbidden')))

    def add_worker(self, group_mode):
        group, worker = new_id(), new_id()
        lease = {'provider_home': str(self.root), 'expires_at': time.time() + 60,
                 'spec': {'model': 'claude-fixture', 'permission_profile': 'analysis', 'wall_time_seconds': 60, 'max_task_turns': 2},
                 'grants': {'depth': 1}}
        self.journal.db.execute('INSERT INTO groups VALUES(?,?,?,?,?)',
                                (group, self.caller.key, canonical({'initial_tasks': [], 'completion_mode': group_mode}).decode(), 'COMPLETED', '{}'))
        self.journal.db.execute('INSERT INTO workers VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                (worker, group, None, 'claude', new_id(), 'offline fixture', 'claude-fixture', 'claude-fixture', None,
                                 str(self.root), None, 'RELEASED_RESUMABLE', 1, canonical(lease).decode()))
        return worker

    async def test_a_wait_resume_names_that_no_push_will_arrive(self):
        worker = self.add_worker('push')
        response = await resume_worker(self.journal, self.caller, worker, 'follow up', 'wait', 'resume-wait')
        self.assertEqual(response['completion_mode'], 'wait')
        self.assertFalse(response['push_configured'])
        self.assertIn('no completion will be pushed', response['completion_notice'])
        self.assertEqual(response['wait_command'], f"npeer wait {response['task_id']} --timeout-ms 30000 --on-timeout push --json")
        # An exact retry returns the same notice from the durable response.
        again = await resume_worker(self.journal, self.caller, worker, 'follow up', 'wait', 'resume-wait')
        self.assertEqual(again, response)

    async def test_a_resume_without_a_mode_reports_the_groups_mode(self):
        worker = self.add_worker('wait')
        response = await resume_worker(self.journal, self.caller, worker, 'follow up', None, 'resume-default')
        self.assertEqual(response['completion_mode'], 'wait')
        self.assertIn('completion_notice', response)

    async def test_a_push_resume_has_no_notice(self):
        worker = self.add_worker('wait')
        response = await resume_worker(self.journal, self.caller, worker, 'follow up', 'push', 'resume-push')
        self.assertTrue(response['push_configured'])
        self.assertNotIn('completion_notice', response)

    def test_status_says_the_latest_wait_phase_will_not_push_while_push_ready(self):
        task = new_id()
        result = {'push_ready': True, 'notifications': [
            {'completion_generation': 1, 'mode': 'push', 'state': 'DELIVERED'},
            {'completion_generation': 2, 'mode': 'wait', 'state': 'UNCLAIMED'}]}
        latest_phase(result, {'1': ['first'], '2': [task]})
        self.assertEqual(result['latest_completion']['mode'], 'wait')
        self.assertFalse(result['latest_completion']['will_push'])
        self.assertEqual(result['latest_completion']['wait_command'], f'npeer wait {task} --timeout-ms 30000 --on-timeout push --json')
        self.assertEqual(len(result['warnings']), 1)
        self.assertIn('will not push even though push_ready is true', result['warnings'][0])

    def test_status_gives_no_warning_for_a_push_phase(self):
        result = {'push_ready': True, 'notifications': [{'completion_generation': 1, 'mode': 'push', 'state': 'UNCLAIMED'}]}
        latest_phase(result, {'1': ['first']})
        self.assertTrue(result['latest_completion']['will_push'])
        self.assertNotIn('warnings', result)

    def test_a_push_phase_that_will_not_push_again_is_not_reported_as_pushing(self):
        for state in ('RETAINED', 'NOTIFICATION_UNKNOWN', 'WAIT_LEASED', 'MIRROR_DELIVERED'):
            with self.subTest(state):
                result = {'push_ready': True, 'notifications': [{'completion_generation': 1, 'mode': 'push', 'state': state}]}
                latest_phase(result, {'1': ['first']})
                self.assertFalse(result['latest_completion']['will_push'])
        result = {'push_ready': False, 'notifications': [{'completion_generation': 1, 'mode': 'push', 'state': 'UNCLAIMED'}]}
        latest_phase(result, {'1': ['first']})
        self.assertFalse(result['latest_completion']['will_push'])

    def test_completion_notice_is_plain_for_both_modes(self):
        self.assertNotIn('completion_notice', completion_notice('t', 'push'))
        self.assertIn('wait mode', completion_notice('t', 'wait')['completion_notice'])


class DocumentedResumeExampleTests(unittest.TestCase):
    """Issue 66: the documented resume examples push their completion."""

    def test_documented_resume_commands_use_push(self):
        root = Path(__file__).resolve().parents[2]
        for name in ('docs/USAGE.md', 'docs/WORKER_VISIBILITY.md', 'docs/CLAUDE_CONVENTIONS.md'):
            text = (root / name).read_text()
            with self.subTest(name):
                self.assertNotIn('--completion-mode wait --client-request-id', text)
        self.assertIn('"completion_mode":"push","client_request_id"', (root / 'docs/USAGE.md').read_text())


if __name__ == '__main__':
    unittest.main()
