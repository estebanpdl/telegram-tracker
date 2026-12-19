# -*- coding: utf-8 -*-
'''
The opt-in bounded-collection flags of `collect` (--max-requests,
--deadline, --oldest-first, --no-enrichment): each flag maps to its
library option, a run without them calls the collector exactly as
before, bad values and refused combinations are argument errors (exit 2)
before any client exists, and real runs with the fake client report
their stops, partial targets and a deadline counted from the start of the
run (login included).
'''

# import modules
import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest

from unittest import mock

import offline_guard
import source_path  # noqa: F401  (imports telegram_tracker from src)
import virtual_time

from telethon import errors

from fakes import FakeTelegramClient, FixtureWorld, load_world_raw

from telegram_tracker import cli, collector
from telegram_tracker.collector.history import NEWEST_FIRST, OLDEST_FIRST
from telegram_tracker.request_policy import CollectionLimits
from telegram_tracker.storage.manifest import SQLITE, write_manifest
from telegram_tracker.storage.records import STATUS_FILE


def big_world(top=260):
	'''
	The fixture world with alpha_fx's history replaced by ids 1..top,
	dated in id order.
	'''
	raw = load_world_raw()
	raw['histories']['101'] = [
		{'id': i, 'date': f'2026-03-{1 + i // 24:02d}T{i % 24:02d}:00:00+00:00', 'message': f'post {i}'}
		for i in range(top, 0, -1)
	]
	return raw


class BoundedCliCase(offline_guard.OfflineTestCase):

	def setUp(self):
		super().setUp()
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.tmp = tmp.name
		self.out = os.path.join(self.tmp, 'data')
		self.created = 0
		virtual = mock.patch.object(cli.collect, 'asyncio_run', virtual_time.run)
		virtual.start()
		self.addCleanup(virtual.stop)
		self.client = FakeTelegramClient(page_size=100)

	def factory(self):
		self.created += 1
		return self.client

	def run_cli(self, argv, **kwargs):
		stdout, stderr = io.StringIO(), io.StringIO()
		kwargs.setdefault('client_factory', self.factory)
		with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
			try:
				code = cli.main(argv, **kwargs)
			except SystemExit as exc:
				code = exc.code
		return code, stdout.getvalue(), stderr.getvalue()

	def status(self):
		with open(os.path.join(self.out, STATUS_FILE), encoding='utf-8') as fh:
			return json.load(fh)


class FlagMappingTests(BoundedCliCase):
	'''
	run_collection replaced by a recorder: what each flag passes.
	'''

	def setUp(self):
		super().setUp()
		self.calls = []

		async def recorder(targets, output_folder, **kwargs):
			self.calls.append(kwargs)
			return collector.outcomes.CollectionSummary(
				requested=list(targets), output_folder=output_folder, succeeded=list(targets)
			)

		patch = mock.patch.object(collector, 'run_collection', recorder)
		patch.start()
		self.addCleanup(patch.stop)

	def collect(self, *flags):
		code, _, err = self.run_cli(['collect', '--telegram-channel', 'alpha_fx', '-o', self.out, *flags])
		self.assertEqual(code, 0, err)
		return self.calls[-1]

	def test_each_flag_maps_to_its_option(self):
		cases = (
			(('--max-requests', '7'), {'limits': CollectionLimits(7, None)}),
			(('--deadline', '30'), {'limits': CollectionLimits(None, 30.0)}),
			(('--max-requests', '7', '--deadline', '2.5'), {'limits': CollectionLimits(7, 2.5)}),
			(('--no-enrichment',), {'enrich': False}),
		)
		for flags, expected in cases:
			with self.subTest(flags=flags):
				kwargs = self.collect(*flags)
				for key, value in expected.items():
					self.assertEqual(kwargs[key], value)
				self.assertEqual(kwargs['window'].order, NEWEST_FIRST)
		kwargs = self.collect('--oldest-first', '--min-id', '40', '--max-messages', '5', '--yes')
		self.assertEqual(kwargs['window'].order, OLDEST_FIRST)
		self.assertEqual((kwargs['window'].min_id, kwargs['window'].max_messages), (40, 5))
		self.assertNotIn('limits', kwargs)
		self.assertNotIn('enrich', kwargs)

	def test_without_the_flags_the_collector_gets_the_same_arguments(self):
		kwargs = self.collect()
		for key in ('limits', 'enrich'):
			self.assertNotIn(key, kwargs)
		self.assertEqual(kwargs['window'].order, NEWEST_FIRST)
		self.assertFalse(kwargs['window'].is_filtered)
		self.assertNotIn('policy', kwargs)
		# with a flag, the policy is still built by the run, from its start
		self.assertNotIn('policy', self.collect('--deadline', '60'))


class ArgumentErrorTests(BoundedCliCase):

	def refused(self, *argv, out=None):
		code, _, err = self.run_cli(['collect', '--telegram-channel', 'alpha_fx', '-o', out or self.out, *argv])
		self.assertEqual(code, 2, err)
		self.assertEqual(self.created, 0)
		self.assertEqual(self.client.calls, [])
		return err

	def test_bad_values(self):
		for argv in (
				('--max-requests', '0'), ('--max-requests', 'x'), ('--max-requests', '100001'),
				('--deadline', '0.5'), ('--deadline', 'inf'), ('--deadline', '86401')):
			with self.subTest(argv=argv):
				self.refused(*argv)

	def test_refused_combinations(self):
		cases = {
			('--update', '--max-requests', '5'): '--update cannot be combined with --max-requests',
			('--update', '--oldest-first'): '--update cannot be combined with --oldest-first',
			('--update', '--deadline', '9'): '--update cannot be combined with --deadline',
			('--oldest-first', '--limit-download-to-channel-metadata'): '--oldest-first needs message collection',
			('--max-requests', '5', '--include-media'): '--max-requests cannot be combined with --include-media',
			('--deadline', '9', '--include-media'): '--deadline cannot be combined with --include-media',
		}
		for argv, message in cases.items():
			with self.subTest(argv=argv):
				self.assertIn(message, self.refused(*argv))
		# --no-enrichment is allowed with --update (files storage)
		code, _, err = self.run_cli(['collect', '--telegram-channel', 'alpha_fx', '-o', self.out, '--update', '--no-enrichment'])
		self.assertEqual(code, 0, err)

	def test_database_storage_is_refused_for_each_flag(self):
		flags = (('--max-requests', '5'), ('--deadline', '9'), ('--oldest-first',), ('--no-enrichment',))
		for number, flag in enumerate(flags):
			with self.subTest(flag=flag):
				err = self.refused('--storage', 'sqlite', *flag, out=os.path.join(self.tmp, f'new{number}'))
				self.assertIn('work with the files storage only', err)
				folder = os.path.join(self.tmp, f'db{number}')
				os.makedirs(folder)
				write_manifest(folder, SQLITE, '00000000-0000-4000-8000-000000000001', '2026-01-01T00:00:00+00:00')
				self.assertIn('--storage sqlite', self.refused(*flag, out=folder))


class BoundedRunTests(BoundedCliCase):
	'''
	Real runs through cli.main with the fake client on a virtual clock.
	'''

	def test_a_request_limit_stops_the_run(self):
		code, out, err = self.run_cli([
			'collect', '--batch-file', self.batch('alpha_fx', 'beta_fx'), '--concurrency', '1', '-o', self.out,
			'--max-requests', '3', '--no-enrichment'
		])
		self.assertEqual(code, 1)
		self.assertIn('> Stopped: limit reached: the request limit of 3 attempt(s) was reached', err)
		status = self.status()
		self.assertEqual((status['state'], status['stop_code']), ('interrupted', 'request_limit'))
		self.assertEqual(status['limits']['requests_used'], 3)
		self.assertIs(status['parameters']['enrichment'], False)
		self.assertIn('Collected 0 of 2 targets', out)

	def test_an_oldest_first_run_records_the_cursor_and_a_stop_saves_a_partial_target(self):
		self.client = FakeTelegramClient(FixtureWorld(raw=big_world()), page_size=100)
		code, out, err = self.run_cli([
			'collect', '--telegram-channel', 'alpha_fx', '-o', self.out, '--oldest-first', '--max-messages', '150'
		])
		self.assertEqual(code, 0, err)
		self.assertIn('History window: oldest 150 messages', out)
		entry = self.status()['targets'][0]
		self.assertEqual((entry['status'], entry['cursor'], entry['top_id'], entry['capped']), ('succeeded', 150, 260, True))

		self.client = FakeTelegramClient(FixtureWorld(raw=big_world()), page_size=100)
		self.out = os.path.join(self.tmp, 'next')
		# resolve, channel, top, then (150, 250]; the next range is refused
		code, out, err = self.run_cli([
			'collect', '--telegram-channel', 'alpha_fx', '-o', self.out, '--oldest-first', '--min-id', '150',
			'--no-enrichment', '--max-requests', '4'
		])
		self.assertEqual(code, 1)
		entry = self.status()['targets'][0]
		self.assertEqual((entry['status'], entry['reason_code'], entry['cursor']), ('partial', 'request_limit', 250))
		self.assertIn('1 target(s) saved up to their cursor (partial; continue with --oldest-first --min-id CURSOR', err)
		self.assertIn('Collected 0 of 1 targets', out)

	def test_the_deadline_counts_from_the_start_of_the_run(self):
		# login takes 3 s and every request 1 s: with --deadline 4.5 only the
		# request admitted at 3 s and the one at 4 s (cut at 4.5 s) are sent.
		# A deadline counted from the first request would allow more.
		self.client = FakeTelegramClient(latency=1)

		async def slow_login(client):
			await asyncio.sleep(3)

		code, _, err = self.run_cli(
			['collect', '--telegram-channel', 'alpha_fx', '-o', self.out, '--deadline', '4.5', '--no-enrichment'],
			authorize=slow_login
		)
		self.assertEqual(code, 1, err)
		status = self.status()
		self.assertEqual(status['stop_code'], 'deadline')
		self.assertEqual(status['limits']['requests_used'], 2)
		self.assertLessEqual(status['limits']['elapsed_seconds'], 4.5)

	def batch(self, *targets):
		path = os.path.join(self.tmp, 'batch.txt')
		with open(path, 'w', encoding='utf-8') as fh:
			fh.write('\n'.join(targets) + '\n')
		return path


class ReplaceConfirmationTests(BoundedCliCase):
	'''
	An oldest-first run can save a subset of a channel (a planned stop keeps what it
	covered), so it asks before replacing a saved history, as a window run
	does: without a terminal and without --yes it stops with exit 2.
	'''

	def setUp(self):
		super().setUp()
		self.client = FakeTelegramClient(FixtureWorld(raw=big_world()), page_size=100)
		code, _, err = self.run_cli(['collect', '--telegram-channel', 'alpha_fx', '-o', self.out])
		self.assertEqual(code, 0, err)
		self.assertEqual(self.saved(), 260)
		self.created = 0

	def saved(self):
		with open(os.path.join(self.out, 'alpha_fx', 'alpha_fx_messages.json'), encoding='utf-8') as fh:
			return len(json.load(fh)['messages'])

	def runs(self):
		'''
		(label, flags, client) of the oldest-first runs that stop after one
		range, with and without a limit.
		'''
		flood = FakeTelegramClient(FixtureWorld(raw=big_world()), page_size=100)
		flood.script('GetHistoryRequest', None, None, errors.FloodWaitError(request=None, capture=999))
		return (
			('request limit', ['--max-requests', '4'], FakeTelegramClient(FixtureWorld(raw=big_world()), page_size=100)),
			('flood wait, no limits', [], flood),
		)

	def collect(self, client, *flags, stdin=''):
		self.client = client
		with mock.patch('sys.stdin', io.StringIO(stdin)):
			return self.run_cli(['collect', '--telegram-channel', 'alpha_fx', '-o', self.out, '--oldest-first', '--no-enrichment', *flags])

	def test_without_yes_the_saved_history_is_not_replaced(self):
		for label, flags, client in self.runs():
			with self.subTest(label):
				code, _, err = self.collect(client, *flags)
				self.assertEqual(code, 2, err)
				self.assertIn('> Not replaced: input is not a terminal', err)
				self.assertIn('this filtered run replaces the saved messages of 1 channel(s)', err)
				self.assertEqual(self.saved(), 260)
				self.assertEqual(self.created, 0)

	def test_with_yes_the_partial_run_replaces_it(self):
		for label, flags, client in self.runs():
			with self.subTest(label):
				code, _, err = self.collect(client, *flags, '--yes')
				self.assertEqual(code, 1, err)
				self.assertEqual(self.status()['targets'][0]['status'], 'partial')
				self.assertEqual(self.saved(), 100)
				self.assertIn('continue with --oldest-first --min-id CURSOR', err)
				self.assertIn('and a new --output', err)

	def test_a_capped_run_is_listed_with_how_to_continue(self):
		self.client = FakeTelegramClient(FixtureWorld(raw=big_world()), page_size=100)
		code, out, err = self.run_cli([
			'collect', '--telegram-channel', 'alpha_fx', '-o', os.path.join(self.tmp, 'fresh'), '--oldest-first',
			'--max-messages', '30'
		])
		self.assertEqual(code, 0, err)
		self.assertIn('1 target(s) reached --max-messages before their newest message', out)
		self.assertIn('continue with --oldest-first --min-id CURSOR', out)
		code, out, _ = self.run_cli([
			'collect', '--telegram-channel', 'alpha_fx', '-o', os.path.join(self.tmp, 'whole'), '--oldest-first'
		])
		self.assertEqual(code, 0)
		self.assertNotIn('reached --max-messages', out)


class HelpTests(BoundedCliCase):

	def test_collect_help_lists_the_flags_and_the_legacy_form_does_not(self):
		_, out, _ = self.run_cli(['collect', '--help'], client_factory=None)
		for flag in ('--max-requests', '--deadline', '--oldest-first', '--no-enrichment', 'bounded collection'):
			self.assertIn(flag, out)
		self.assertIn('use a new --output for each resumed run', ' '.join(out.split()))
		_, out, _ = self.run_cli(['--help'], client_factory=None)
		self.assertNotIn('--max-requests', out)


if __name__ == '__main__':
	unittest.main()
