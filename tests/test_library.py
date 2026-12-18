# -*- coding: utf-8 -*-
'''
The library interface (telegram_tracker.library) and the stable codes in
collection-status.json: one case per way a target fails and per way a
run ends, each asserting the text and the code together, through
run_collection with the fake client on a virtual clock. docs/library.md
is read back: its code tables and its interface list must match these
cases and the module.
'''

# import modules
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest import mock

import offline_guard
import source_path

from telethon import errors

from fakes import FakeTelegramClient
from virtual_time import VirtualTimeLoop

from telegram_tracker import library
from telegram_tracker.collector import outcomes
from telegram_tracker.collector.outcomes import PaginationStalled, run_stop
from telegram_tracker.collector.run import run_collection
from telegram_tracker.credentials.home import session_file
from telegram_tracker.request_policy import CollectionLimits
from telegram_tracker.storage.histories import ReplaceNotConfirmed
from telegram_tracker.storage.manifest import SQLITE, write_manifest
from telegram_tracker.storage.provenance import HistoryRefused
from telegram_tracker.storage.records import STATUS_FILE, HistoryUnreadable, StorageError
from telegram_tracker.storage.sqlite.connection import app_version
from telegram_tracker.storage.writer import OutputWriter


DOC = os.path.join(source_path.ROOT, 'docs', 'library.md')
CODE_ROW = re.compile(r'^\| `([a-z_]+)` \|')
NAME_ROW = re.compile(r'^\| `([A-Za-z_]+)` \|')


async def authorized(client):
	'''
	The non-interactive authorize of docs/library.md: refuse a session
	that is not logged in.
	'''
	if not await client.is_user_authorized():
		raise PermissionError('the session is not logged in')


def failing_channel(exc):
	async def collect_channel(*args, **kwargs):
		raise exc
	return collect_channel


def doc_sections():
	'''
	{heading: [lines]} for the ### and ## sections of docs/library.md.
	'''
	with open(DOC, encoding='utf-8') as fh:
		lines = fh.read().splitlines()
	sections, current = {}, None
	for line in lines:
		if line.startswith('#'):
			current = line.lstrip('#').strip()
			sections[current] = []
		elif current is not None:
			sections[current].append(line)
	return sections


def first_column(lines, pattern):
	return [m.group(1) for m in map(pattern.match, lines) if m]


class CodesCase(offline_guard.OfflineAsyncTestCase):

	loop_factory = VirtualTimeLoop

	def setUp(self):
		super().setUp()
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.tmp = tmp.name
		self.out = os.path.join(tmp.name, 'data')
		self.client = FakeTelegramClient(page_size=2)

	async def collect(self, targets=('alpha_fx',), **kwargs):
		with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
			return await run_collection(
				list(targets), self.out, client_factory=lambda: self.client,
				authorize=authorized, request_interval=0, **kwargs
			)

	def status(self):
		with open(os.path.join(self.out, STATUS_FILE), encoding='utf-8') as fh:
			return json.load(fh)

	def target(self, name):
		return next(t for t in self.status()['targets'] if t['input'] == name)


# reason_code -> how a case makes a target fail that way, checked by
# TargetCodeTests; the doc test checks this table against docs/library.md
TARGET_CASES = {
	outcomes.NOT_FOUND: 'test_not_found',
	outcomes.PAGINATION_STALLED: 'test_pagination_stalled',
	outcomes.HISTORY_UNREADABLE: 'test_history_unreadable',
	outcomes.HISTORY_REFUSED: 'test_history_refused',
	outcomes.REPLACE_NOT_CONFIRMED: 'test_replace_not_confirmed',
	outcomes.REQUEST_FAILED: 'test_request_failed',
	outcomes.STORAGE_ERROR: 'test_storage_error_on_commit',
}

# stop_code -> the cases of StopCodeTests that end a run that way
STOP_CASES = {
	outcomes.CANCELLED: 'test_cancelled',
	outcomes.FLOOD_WAIT: 'test_flood_wait',
	outcomes.SESSION_REJECTED: 'test_session_rejected',
	outcomes.REQUEST_LIMIT: 'test_request_limit',
	outcomes.DEADLINE: 'test_deadline',
	outcomes.STORAGE_ERROR: 'test_storage_error_on_commit',
	outcomes.ERROR: 'test_unexpected_error',
}


class TargetCodeTests(CodesCase):
	'''
	A target that fails on its own: `failed` with reason and reason_code;
	the run itself finishes `partial` with no stop code.
	'''

	def assert_failed(self, summary, reason, code, name='alpha_fx'):
		entry = self.target(name)
		self.assertEqual((entry['status'], entry['reason'], entry['reason_code']), ('failed', reason, code))
		status = self.status()
		self.assertEqual((status['state'], status['stop_reason'], status['stop_code']), ('partial', None, None))
		self.assertEqual((summary.state, summary.stop_reason, summary.stop_code), ('partial', None, None))
		self.assertEqual(summary.failed, [(name, reason)])
		return entry

	async def test_not_found(self):
		summary = await self.collect(['missing_fx'])
		self.assert_failed(summary, 'not found or not accessible', 'not_found', 'missing_fx')

	async def failed_by(self, exc):
		with mock.patch('telegram_tracker.collector.run.collect_channel', failing_channel(exc)):
			return await self.collect()

	async def test_pagination_stalled(self):
		exc = PaginationStalled('history offset did not advance below message 5')
		summary = await self.failed_by(exc)
		self.assert_failed(summary, str(exc), 'pagination_stalled')

	async def test_history_unreadable(self):
		exc = HistoryUnreadable('alpha_fx_messages.json cannot be read')
		summary = await self.failed_by(exc)
		self.assert_failed(summary, str(exc), 'history_unreadable')

	async def test_history_refused(self):
		exc = HistoryRefused('--update refused: its saved history belongs to profile other')
		summary = await self.failed_by(exc)
		self.assert_failed(summary, str(exc), 'history_refused')

	async def test_replace_not_confirmed(self):
		# found under its resolved channel ID: the ID is kept
		exc = ReplaceNotConfirmed(1001)
		summary = await self.failed_by(exc)
		entry = self.assert_failed(summary, str(exc), 'replace_not_confirmed')
		self.assertEqual(entry['channel_id'], 1001)

	async def test_replace_not_confirmed_for_a_history_that_appeared(self):
		exc = ReplaceNotConfirmed(appeared=True)
		summary = await self.failed_by(exc)
		entry = self.assert_failed(summary, str(exc), 'replace_not_confirmed')
		self.assertNotIn('channel_id', entry)

	async def test_request_failed(self):
		self.client.script('GetHistoryRequest', *[errors.ServerError(None, 'INTERNAL') for _ in range(4)])
		summary = await self.collect()
		entry = self.target('alpha_fx')
		self.assertTrue(entry['reason'].startswith('history request failed after 4 attempt(s)'), entry['reason'])
		self.assert_failed(summary, entry['reason'], 'request_failed')

	async def test_storage_error_on_commit(self):
		# fails its target and ends the run: both carry storage_error, and
		# the target the stop left unfinished carries the stop's code
		with mock.patch.object(OutputWriter, 'commit', side_effect=StorageError('disk full')):
			with self.assertRaises(StorageError):
				await self.collect(['alpha_fx', 'beta_fx'])
		status = self.status()
		first, second = status['targets']
		self.assertEqual(
			(first['status'], first['reason'], first['reason_code']),
			('failed', 'storage error: disk full', 'storage_error')
		)
		self.assertEqual((second['status'], second['reason_code']), ('cancelled', 'storage_error'))
		self.assertNotIn('reason', second)
		self.assertEqual(
			(status['state'], status['stop_reason'], status['stop_code']),
			('interrupted', 'storage error: disk full', 'storage_error')
		)

	def test_every_target_failure_has_one_code(self):
		cases = [
			(outcomes.TargetUnavailable('x'), 'not_found'),
			(PaginationStalled('x'), 'pagination_stalled'),
			(HistoryUnreadable('x'), 'history_unreadable'),
			(HistoryRefused('x'), 'history_refused'),
			(ReplaceNotConfirmed(1), 'replace_not_confirmed'),
			(outcomes.RequestFailed('x'), 'request_failed'),
			(StorageError('x'), 'storage_error'),
		]
		self.assertEqual([outcomes.reason_code_for(exc) for exc, _ in cases], [code for _, code in cases])
		with self.assertRaises(TypeError):
			outcomes.reason_code_for(RuntimeError('x'))


class StopCodeTests(CodesCase):
	'''
	How a run ends: stop_reason and stop_code in the sidecar and the
	summary; unfinished targets are `cancelled` with the stop's code.
	'''

	def assert_stopped(self, reason, code, summary=None):
		status = self.status()
		self.assertEqual(
			(status['state'], status['stop_reason'], status['stop_code']), ('interrupted', reason, code)
		)
		for entry in status['targets']:
			if entry['status'] == 'cancelled':
				self.assertEqual(entry['reason_code'], code)
				self.assertNotIn('reason', entry)
		if summary is not None:
			self.assertEqual((summary.state, summary.stop_reason, summary.stop_code), ('interrupted', reason, code))
		return status

	async def test_complete_run_has_a_null_stop_code(self):
		summary = await self.collect(['alpha_fx', 'beta_fx'])
		status = self.status()
		self.assertEqual((status['state'], status['stop_reason'], status['stop_code']), ('complete', None, None))
		self.assertEqual((summary.state, summary.stop_code), ('complete', None))
		for entry in status['targets']:
			self.assertEqual(entry['status'], 'succeeded')
			self.assertNotIn('reason_code', entry)

	async def test_duplicate_has_no_reason_code(self):
		self.client.world.entities['alpha_alias_fx'] = self.client.world.entities['alpha_fx']
		await self.collect(['alpha_fx', 'alpha_alias_fx'])
		entry = self.target('alpha_alias_fx')
		self.assertEqual(entry['status'], 'duplicate')
		self.assertNotIn('reason_code', entry)

	async def test_flood_wait(self):
		self.client.script('GetHistoryRequest', errors.FloodWaitError(request=None, capture=999))
		summary = await self.collect(['alpha_fx', 'beta_fx'])
		self.assertTrue(summary.stop_reason.startswith('account stopped: '), summary.stop_reason)
		status = self.assert_stopped(summary.stop_reason, 'flood_wait', summary)
		self.assertEqual([t['status'] for t in status['targets']], ['cancelled', 'cancelled'])

	async def test_session_rejected(self):
		self.client.script('GetHistoryRequest', errors.AuthKeyUnregisteredError(request=None))
		summary = await self.collect(['alpha_fx', 'beta_fx'])
		self.assertTrue(summary.stop_reason.startswith('session rejected: '), summary.stop_reason)
		status = self.assert_stopped(summary.stop_reason, 'session_rejected', summary)
		self.assertIn('cancelled', [t['status'] for t in status['targets']])

	async def test_request_limit(self):
		summary = await self.collect(['alpha_fx', 'beta_fx'], limits=CollectionLimits(max_requests=1))
		self.assertEqual(summary.stop_reason, 'limit reached: the request limit of 1 attempt(s) was reached')
		status = self.assert_stopped(summary.stop_reason, 'request_limit', summary)
		self.assertEqual([t['status'] for t in status['targets']], ['cancelled', 'cancelled'])

	async def test_deadline(self):
		self.client = FakeTelegramClient(page_size=2, latency=1)
		summary = await self.collect(['alpha_fx', 'beta_fx'], limits=CollectionLimits(deadline=0.5))
		self.assertEqual(summary.stop_reason, 'limit reached: the deadline of 0.5 s was reached')
		status = self.assert_stopped(summary.stop_reason, 'deadline', summary)
		self.assertEqual([t['status'] for t in status['targets']], ['cancelled', 'cancelled'])

	async def test_cancelled(self):
		with mock.patch('telegram_tracker.collector.run.collect_channel', failing_channel(asyncio.CancelledError())):
			with self.assertRaises(asyncio.CancelledError):
				await self.collect(['alpha_fx', 'beta_fx'])
		status = self.assert_stopped('cancelled', 'cancelled')
		self.assertEqual([t['status'] for t in status['targets']], ['cancelled', 'cancelled'])

	def test_keyboard_interrupt_is_cancelled(self):
		self.assertEqual(run_stop(KeyboardInterrupt()), ('cancelled', 'cancelled'))

	async def test_storage_error_on_commit(self):
		with mock.patch.object(OutputWriter, 'commit', side_effect=StorageError('disk full')):
			with self.assertRaises(StorageError):
				await self.collect(['alpha_fx', 'beta_fx'])
		self.assert_stopped('storage error: disk full', 'storage_error')

	async def test_storage_error_while_finalizing(self):
		with mock.patch.object(OutputWriter, 'finalize', side_effect=StorageError('cannot write counter.csv')):
			with self.assertRaises(StorageError):
				await self.collect(['alpha_fx'])
		self.assert_stopped('storage error: cannot write counter.csv', 'storage_error')
		self.assertEqual(self.target('alpha_fx')['status'], 'succeeded')

	async def test_storage_error_while_finishing(self):
		with mock.patch.object(OutputWriter, 'finish', side_effect=StorageError('cannot record the run')):
			with self.assertRaises(StorageError):
				await self.collect(['alpha_fx'])
		self.assert_stopped('storage error: cannot record the run', 'storage_error')

	async def test_an_earlier_stop_keeps_its_code_when_finalizing_fails(self):
		self.client.script('GetHistoryRequest', errors.FloodWaitError(request=None, capture=999))
		with mock.patch.object(OutputWriter, 'finalize', side_effect=StorageError('cannot write counter.csv')):
			summary = await self.collect(['alpha_fx'])
		self.assertEqual(summary.stop_code, 'flood_wait')
		self.assert_stopped(summary.stop_reason, 'flood_wait', summary)

	async def test_unexpected_error(self):
		self.client.script('GetHistoryRequest', RuntimeError('boom'))
		with self.assertRaises(RuntimeError):
			await self.collect(['alpha_fx', 'beta_fx'])
		self.assert_stopped('RuntimeError: boom', 'error')

	def test_the_sidecar_has_a_null_stop_code_while_running(self):
		from telegram_tracker.storage.status import StatusFile
		data = StatusFile(self.out, ['alpha_fx'], {}).data
		self.assertIn('stop_code', data)
		self.assertIsNone(data['stop_code'])
		self.assertEqual(list(data).index('stop_code'), list(data).index('stop_reason') + 1)


class DocumentationTests(unittest.TestCase):
	'''
	docs/library.md against the module and the cases above.
	'''

	def setUp(self):
		self.sections = doc_sections()

	def test_every_reason_code_is_documented_and_has_a_case(self):
		documented = first_column(self.sections['Target reason codes'], CODE_ROW)
		self.assertEqual(sorted(documented), sorted(set(documented)))
		self.assertEqual(set(documented), set(outcomes.REASON_CODES))
		self.assertEqual(set(documented), set(TARGET_CASES))
		for name in TARGET_CASES.values():
			self.assertTrue(hasattr(TargetCodeTests, name), name)

	def test_every_stop_code_is_documented_and_has_a_case(self):
		documented = first_column(self.sections['Run stop codes'], CODE_ROW)
		self.assertEqual(sorted(documented), sorted(set(documented)))
		self.assertEqual(set(documented), set(outcomes.STOP_CODES))
		self.assertEqual(set(documented), set(STOP_CASES))
		for name in STOP_CASES.values():
			self.assertTrue(hasattr(StopCodeTests, name), name)

	def test_the_interface_list_is_the_module_list(self):
		documented = first_column(self.sections['Interface'], NAME_ROW)
		self.assertEqual(documented, library.__all__)
		self.assertEqual(len(set(library.__all__)), len(library.__all__))
		for name in library.__all__:
			self.assertTrue(hasattr(library, name), name)

	def test_code_constants_are_the_documented_codes(self):
		kinds = dict(
			re.findall(r'^\| `([A-Za-z_]+)` \| ([a-z ]+) \|', '\n'.join(self.sections['Interface']), re.M)
		)
		string_constants = [n for n in library.__all__ if n.isupper() and isinstance(getattr(library, n), str)]
		self.assertTrue(string_constants)
		for name in string_constants:
			value = getattr(library, name)
			if kinds[name] == 'order':
				self.assertIn(value, (library.NEWEST_FIRST, library.OLDEST_FIRST), name)
			else:
				self.assertEqual(kinds[name], 'code', name)
				self.assertIn(value, (*library.REASON_CODES, *library.STOP_CODES), name)
		self.assertEqual(library.REASON_CODES, outcomes.REASON_CODES)
		self.assertEqual(library.STOP_CODES, outcomes.STOP_CODES)


class LibraryTests(offline_guard.OfflineAsyncTestCase):

	loop_factory = VirtualTimeLoop

	def setUp(self):
		super().setUp()
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.tmp = tmp.name
		self.out = os.path.join(tmp.name, 'data')
		self.client = FakeTelegramClient(page_size=2)
		self.created = 0

	def factory(self):
		self.created += 1
		return self.client

	async def collect(self, targets, **kwargs):
		with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
			return await library.collect(
				targets, self.out, client_factory=self.factory, authorize=authorized,
				request_interval=0, **kwargs
			)

	async def test_collects_into_files_and_reports_state_and_code(self):
		summary = await self.collect(['alpha_fx', 'beta_fx'])
		self.assertEqual((summary.state, summary.stop_code), ('complete', None))
		self.assertEqual(summary.succeeded, ['alpha_fx', 'beta_fx'])
		self.assertTrue(os.path.isfile(os.path.join(self.out, 'alpha_fx', 'alpha_fx_messages.json')))
		self.assertEqual(self.created, 1)

	async def test_a_session_that_is_not_logged_in_is_refused(self):
		self.client.authorized = False
		with self.assertRaises(PermissionError):
			await self.collect(['alpha_fx'])
		self.assertNotIn('get_entity', self.client.call_names())
		self.assertEqual(self.client.disconnect_count, 1)

	async def test_targets_must_be_canonical_and_distinct(self):
		for targets in (['@alpha_fx'], ['t.me/alpha_fx'], [' alpha_fx'], [''], ['alpha_fx', 'Alpha_fx'], [7]):
			with self.subTest(targets=targets):
				with self.assertRaises(ValueError):
					await self.collect(targets)
		self.assertEqual(self.created, 0)
		self.assertFalse(os.path.exists(self.out))

	async def test_a_database_folder_is_refused_before_the_client(self):
		os.makedirs(self.out)
		write_manifest(self.out, SQLITE, '00000000-0000-4000-8000-000000000000', '2026-01-01T00:00:00+00:00')
		with self.assertRaises(StorageError) as caught:
			await self.collect(['alpha_fx'])
		self.assertIn('files only', str(caught.exception))
		self.assertEqual(self.created, 0)

	async def test_a_locked_folder_is_refused_before_the_client(self):
		os.makedirs(self.out)
		with open(os.path.join(self.out, '.collection.lock'), 'w', encoding='utf-8') as fh:
			fh.write('{}')
		with self.assertRaises(library.OutputLocked):
			await self.collect(['alpha_fx'])
		self.assertEqual(self.created, 0)

	def test_session_lease_is_the_canonical_session_lease(self):
		path = os.path.join(self.tmp, 'worker')
		lease = library.SessionLease(path)
		self.assertEqual(lease.guarded, session_file(path))
		self.assertEqual(lease.path, session_file(path) + '.lock')
		with lease:
			self.assertTrue(os.path.isfile(lease.path))
			with self.assertRaises(library.LeaseHeld) as caught:
				with library.SessionLease(path + '.session'):
					pass
			self.assertIsInstance(caught.exception, library.LeaseError)
		self.assertFalse(os.path.exists(lease.path))

	def test_session_lease_in_a_missing_folder_is_a_lease_error(self):
		with self.assertRaises(library.LeaseError) as caught:
			with library.SessionLease(os.path.join(self.tmp, 'absent', 'worker')):
				pass
		self.assertNotIsInstance(caught.exception, library.LeaseHeld)

	def test_version_is_the_installed_version(self):
		self.assertEqual(library.version(), app_version())


class ImportTests(unittest.TestCase):

	def test_import_loads_no_builders_cli_or_plotting(self):
		code = textwrap.dedent(f'''
			import sys
			sys.path[:0] = [{os.path.join(source_path.ROOT, 'tests')!r}, {source_path.SRC!r}]
			import telegram_tracker.library
			watched = ['matplotlib', 'networkx', 'pandas', 'community', 'telegram_tracker.cli',
				'telegram_tracker.datasets', 'telegram_tracker.network']
			print(sorted(m for m in watched if m in sys.modules))
		''')
		completed = subprocess.run(
			[sys.executable, '-I', '-c', code], capture_output=True, text=True, timeout=120
		)
		self.assertEqual(completed.stdout.strip(), '[]', completed.stderr)
		self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == '__main__':
	unittest.main()
