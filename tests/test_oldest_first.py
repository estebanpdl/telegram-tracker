# -*- coding: utf-8 -*-
'''
Oldest-first collection (HistoryWindow(order=OLDEST_FIRST)): the ID-range
sweep against a fake channel with more than 100 messages, deleted-ID gaps
and service messages; the cursor and its contract (nothing up to it is
left for the window, never above top_id); resuming from it; partial
results for each planned stop; and what keeps 1.0.1's behaviour.
Expected request sequences are traced by hand from the sweep's rules.
The fake answers as the server does: up to 100 messages a page, taken
from the offset before min_id/max_id apply; the sweep relies on a range
read from its own offset returning all its messages.
'''

# import modules
import asyncio
import copy
import json
import os
import tempfile
import unittest

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO

import offline_guard
import source_path  # noqa: F401  (imports telegram_tracker from src)

from telethon import errors

from fakes import FakeTelegramClient, FixtureWorld, load_world_raw
from virtual_time import VirtualTimeLoop

from telegram_tracker import library
from telegram_tracker.collector.history import NEWEST_FIRST, OLDEST_FIRST, HistoryWindow
from telegram_tracker.collector.run import run_collection
from telegram_tracker.request_policy import CollectionLimits
from telegram_tracker.storage.destination import Destination
from telegram_tracker.storage.manifest import SQLITE
from telegram_tracker.storage.records import STATUS_FILE


CHANNEL = 101
TOP = 260
DELETED = set(range(50, 60)) | {100, 150, 233}
BASE = datetime(2026, 3, 1, tzinfo=timezone.utc)


def date_of(message_id):
	return BASE + timedelta(hours=message_id)


def raw_world(ids=None, *, dates=None, date=None):
	'''
	The fixture world with alpha_fx's history replaced: `ids` (default
	1..TOP without DELETED), dated an hour apart in ID order unless
	`dates` gives another date for an ID (or `date` another rule), every
	13th a service message,
	newest first as the server orders it.
	'''
	raw = load_world_raw()
	ids = sorted(ids if ids is not None else (i for i in range(1, TOP + 1) if i not in DELETED), reverse=True)
	dates = dates or {}
	date = date or date_of
	raw['histories'][str(CHANNEL)] = [
		dict(
			{'id': i, 'date': dates.get(i, date(i)).isoformat()},
			**({'_service': True} if i % 13 == 0 else {'message': f'post {i}'})
		)
		for i in ids
	]
	return raw


def present(lower=0, upper=TOP):
	return [i for i in range(lower + 1, upper + 1) if i not in DELETED]


class SweepCase(offline_guard.OfflineAsyncTestCase):

	loop_factory = VirtualTimeLoop

	def setUp(self):
		super().setUp()
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.tmp = tmp.name
		self.runs = 0

	def client(self, raw=None, **kwargs):
		kwargs.setdefault('page_size', 100)
		return FakeTelegramClient(FixtureWorld(raw=raw or raw_world()), **kwargs)

	async def collect(self, client=None, *, targets=('alpha_fx',), raises=None, **window):
		'''
		One oldest-first run into a fresh folder; returns (summary, entry).
		Keyword arguments other than limits/enrich build the window.
		'''
		self.runs += 1
		self.out = os.path.join(self.tmp, f'run{self.runs}')
		self.fake = client or self.client()
		options = {k: window.pop(k) for k in ('limits', 'enrich', 'concurrency') if k in window}
		window.setdefault('order', OLDEST_FIRST)
		with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
			call = library.collect(
				list(targets), self.out, client_factory=lambda: self.fake, authorize=authorized,
				window=HistoryWindow(**window), request_interval=0, **options
			)
			if raises is not None:
				with self.assertRaises(raises):
					await call
				summary = None
			else:
				summary = await call
		return summary, self.entry('alpha_fx')

	def status(self):
		with open(os.path.join(self.out, STATUS_FILE), encoding='utf-8') as fh:
			return json.load(fh)

	def entry(self, target):
		return next(t for t in self.status()['targets'] if t['input'] == target)

	def history_path(self, target='alpha_fx'):
		return os.path.join(self.out, target, f'{target}_messages.json')

	def ids(self, target='alpha_fx'):
		with open(self.history_path(target), encoding='utf-8') as fh:
			return [m['id'] for m in json.load(fh)['messages']]

	def history_requests(self):
		'''
		(min_id, max_id, limit) of each history request, and whether it
		had an offset_date, in order.
		'''
		return [
			(d['min_id'], d['max_id'], d['limit'], bool(d['offset_date']))
			for name, d in self.fake.calls if name == 'GetHistoryRequest'
		]

	def offset_ids(self):
		return [d['offset_id'] for name, d in self.fake.calls if name == 'GetHistoryRequest']


async def authorized(client):
	if not await client.is_user_authorized():
		raise PermissionError('the session is not logged in')


class SweepTests(SweepCase):

	async def test_the_request_sequence_and_the_cursor(self):
		summary, entry = await self.collect()
		self.assertEqual(self.history_requests(), [
			(0, 0, 1, False),          # top: 260
			(0, 101, 100, False),      # (0, 100]
			(100, 201, 100, False),    # (100, 200]
			(200, 261, 100, False),    # (200, 260], the last range clamped to top_id
		])
		# each range is read from offset_id = its top + 1
		self.assertEqual(self.offset_ids(), [0, 101, 201, 261])
		self.assertEqual(self.ids(), sorted(present(), reverse=True))
		self.assertEqual(
			{k: entry[k] for k in ('status', 'cursor', 'top_id', 'capped', 'pages', 'messages')},
			{'status': 'succeeded', 'cursor': 260, 'top_id': 260, 'capped': False, 'pages': 3,
			 'messages': len(present())}
		)
		self.assertEqual(self.status()['parameters']['window']['order'], OLDEST_FIRST)
		self.assertEqual(summary.state, 'complete')

	async def test_a_window_from_the_start_keeps_every_message_of_a_long_channel(self):
		# the server takes a request's messages from its offset and only
		# then applies min_id / max_id: a range far below the newest
		# message comes back with all its messages only when read from
		# its own offset
		ids = range(1, 451)
		_, entry = await self.collect(self.client(raw_world(ids=ids)))
		self.assertEqual(self.ids(), sorted(ids, reverse=True))
		self.assertEqual(
			{k: entry[k] for k in ('status', 'cursor', 'top_id', 'capped', 'pages', 'messages')},
			{'status': 'succeeded', 'cursor': 450, 'top_id': 450, 'capped': False, 'pages': 5, 'messages': 450}
		)

	async def test_max_id_alone_reads_the_top_below_it(self):
		_, entry = await self.collect(max_id=200)
		self.assertEqual(self.history_requests()[0], (0, 200, 1, False))
		self.assertEqual(self.offset_ids()[0], 200)
		self.assertEqual((entry['top_id'], entry['cursor']), (199, 199))
		self.assertEqual(sorted(self.ids()), present(0, 199))

	async def test_until_and_max_id_read_the_top_with_one_offset_per_request(self):
		# the newest message before `until` (239) is above max_id: a second
		# request reads the newest below max_id (150 is deleted)
		_, entry = await self.collect(until=date_of(240), max_id=151)
		self.assertEqual(self.history_requests()[:2], [(0, 0, 1, True), (0, 151, 1, False)])
		self.assertEqual(self.offset_ids()[:2], [0, 151])
		self.assertEqual((entry['top_id'], entry['cursor']), (149, 149))
		self.assertEqual(sorted(self.ids()), present(0, 149))
		# below max_id, the message found before `until` is the top
		_, entry = await self.collect(until=date_of(120), max_id=200)
		self.assertEqual(self.history_requests()[0], (0, 0, 1, True))
		self.assertEqual(self.history_requests()[1][2], 100)
		self.assertEqual((entry['top_id'], entry['cursor']), (119, 119))
		self.assertEqual(sorted(self.ids()), present(0, 119))

	async def test_the_kept_count_equals_the_cap_with_no_request_after_it(self):
		# 1..55 minus the deleted 50..55: 49 kept; then (55, 61] keeps 60, 61;
		# then (61, 65] keeps 4: 55 in all, and the cap allows no more ranges
		_, entry = await self.collect(max_messages=55)
		self.assertEqual(self.history_requests(), [
			(0, 0, 1, False), (0, 56, 55, False), (55, 62, 6, False), (61, 66, 4, False)
		])
		self.assertEqual(sorted(self.ids()), present(0, 65))
		self.assertEqual(len(self.ids()), 55)
		self.assertEqual((entry['cursor'], entry['top_id'], entry['capped'], entry['pages']), (65, 260, True, 3))

	async def test_a_range_with_deleted_ids_keeps_fewer_and_the_next_is_sized_to_the_cap(self):
		# (0, 89] keeps 79 (50..59 are deleted); (89, 99] keeps the 10 left
		_, entry = await self.collect(max_messages=89)
		self.assertEqual(self.history_requests(), [(0, 0, 1, False), (0, 90, 89, False), (89, 100, 10, False)])
		self.assertEqual(sorted(self.ids()), present(0, 99))
		self.assertEqual((entry['cursor'], entry['capped'], entry['pages']), (99, True, 2))

	async def test_an_empty_window_requests_no_range(self):
		_, entry = await self.collect(min_id=TOP)
		self.assertEqual(self.history_requests(), [(260, 0, 1, False)])
		self.assertEqual(self.ids(), [])
		self.assertEqual((entry['cursor'], entry['top_id'], entry['capped'], entry['pages']), (260, 260, False, 0))

	async def test_since_starts_above_the_newest_message_before_it(self):
		_, entry = await self.collect(since=date_of(120))
		requests = self.history_requests()
		self.assertEqual(requests[0], (0, 0, 1, True))       # the anchor finds 119
		self.assertEqual(requests[1], (119, 0, 1, False))    # top
		self.assertEqual(requests[2], (119, 220, 100, False))
		self.assertEqual(sorted(self.ids()), present(119))
		self.assertEqual(entry['cursor'], 260)

	async def test_resume_from_the_cursor_equals_one_uncapped_run(self):
		await self.collect()
		whole = set(self.ids())
		for cap in (1, 37, 100, 101, 250):
			with self.subTest(cap=cap):
				_, first = await self.collect(max_messages=cap)
				head = self.ids()
				_, second = await self.collect(min_id=first['cursor'])
				tail = self.ids()
				self.assertEqual(len(head), min(cap, len(whole)))
				self.assertFalse(set(head) & set(tail))
				self.assertEqual(set(head) | set(tail), whole)
				self.assertEqual(first['capped'], cap < len(whole))
				self.assertEqual(second['cursor'], TOP)

	async def test_a_server_ignoring_the_bounds_never_puts_an_id_above_the_cursor(self):
		_, entry = await self.collect(self.client(honor_bounds=False))
		ids = self.ids()
		self.assertTrue(ids)
		self.assertLessEqual(max(ids), entry['cursor'])
		self.assertLessEqual(entry['cursor'], entry['top_id'])
		self.assertEqual(len(ids), len(set(ids)))
		self.assertTrue(set(ids) <= set(present()))

	async def test_a_capped_run_on_a_server_ignoring_the_bounds_keeps_nothing_above_the_cursor(self):
		# the first range, (0, 37], is answered with the newest 37 messages
		_, entry = await self.collect(self.client(honor_bounds=False), max_messages=37)
		ids = self.ids()
		self.assertTrue(ids)
		self.assertLessEqual(max(ids), entry['cursor'])
		self.assertLessEqual(len(ids), 37)

	async def test_a_server_ignoring_max_id_cannot_push_the_cursor_past_it(self):
		_, entry = await self.collect(self.client(honor_bounds=False), max_id=120)
		self.assertLess(entry['top_id'], 120)
		self.assertLess(entry['cursor'], 120)
		self.assertTrue(all(i < 120 for i in self.ids()))

	async def test_a_message_posted_during_the_run_is_left_for_the_next_run(self):
		world = FixtureWorld(raw=raw_world())
		client = self.client()
		client.world = world

		async def post():
			spec = {'id': TOP + 1, 'date': date_of(TOP + 1).isoformat(), 'message': 'late post'}
			world.histories[CHANNEL].insert(0, FixtureWorld._message(world.raw, CHANNEL, spec))

		# after the top request, before the first range
		client.script('GetHistoryRequest', None, post)
		_, entry = await self.collect(client)
		self.assertNotIn(TOP + 1, self.ids())
		self.assertIn(TOP, self.ids())
		self.assertEqual((entry['cursor'], entry['top_id']), (TOP, TOP))
		# the next run, in the same world, collects it from the cursor
		client = self.client()
		client.world = world
		_, after = await self.collect(client, min_id=entry['cursor'])
		self.assertEqual(self.ids(), [TOP + 1])
		self.assertEqual(after['cursor'], TOP + 1)

	async def test_max_id_keeps_the_cursor_below_it_and_a_wider_run_loses_nothing(self):
		_, entry = await self.collect(max_id=120)
		self.assertEqual(entry['top_id'], 119)
		self.assertEqual(entry['cursor'], 119)
		self.assertEqual(sorted(self.ids()), present(0, 119))
		head = set(self.ids())
		_, wider = await self.collect(min_id=entry['cursor'])
		self.assertEqual(head | set(self.ids()), set(present()))
		self.assertEqual(wider['cursor'], TOP)

	async def test_until_keeps_the_cursor_below_it(self):
		_, entry = await self.collect(until=date_of(200))
		self.assertEqual(self.history_requests()[0], (0, 0, 1, True))
		self.assertEqual((entry['top_id'], entry['cursor']), (199, 199))
		self.assertEqual(sorted(self.ids()), present(0, 199))

	async def test_an_out_of_order_date_inside_a_range_is_trimmed_and_the_sweep_goes_on(self):
		# 150 is deleted; 151 is dated after `until` although its ID is below the top
		_, entry = await self.collect(self.client(raw_world(dates={151: date_of(500)})), until=date_of(200))
		self.assertEqual((entry['top_id'], entry['cursor']), (199, 199))
		self.assertNotIn(151, self.ids())
		self.assertEqual(sorted(self.ids()), [i for i in present(0, 199) if i != 151])

	async def test_ids_and_hashes_above_2_53_are_written_exactly(self):
		base = 2 ** 53
		raw = raw_world(ids=[base + i for i in range(1, 151)], date=lambda i: date_of(i - base))
		raw['chats'][str(CHANNEL)]['access_hash'] = 2 ** 62 + 12345
		_, entry = await self.collect(self.client(raw), min_id=base)
		self.assertEqual(entry['top_id'], base + 150)
		self.assertEqual(entry['cursor'], base + 150)
		self.assertEqual(sorted(self.ids()), [base + i for i in range(1, 151)])
		with open(self.history_path(), encoding='utf-8') as fh:
			text = fh.read()
		self.assertIn(str(base + 150), text)
		with open(os.path.join(self.out, 'alpha_fx', 'alpha_fx.json'), encoding='utf-8') as fh:
			self.assertIn(str(2 ** 62 + 12345), fh.read())
		with open(os.path.join(self.out, STATUS_FILE), encoding='utf-8') as fh:
			self.assertIn(f'"cursor": {base + 150}', fh.read())


class PartialTests(SweepCase):
	'''
	A planned stop during the sweep saves what it covered. Runs without
	enrichment, so the request sequence is: resolve, channel, top, then
	the ranges.
	'''

	def assert_partial(self, summary, entry, code, cursor):
		self.assertEqual(entry['status'], 'partial')
		self.assertEqual(entry['reason_code'], code)
		self.assertNotIn('reason', entry)
		self.assertEqual(entry['cursor'], cursor)
		self.assertLessEqual(entry['cursor'], entry['top_id'])
		self.assertEqual(sorted(self.ids()), present(0, cursor))
		self.assertEqual(entry['messages'], len(present(0, cursor)))
		status = self.status()
		self.assertEqual((status['state'], status['stop_code']), ('interrupted', code))
		self.assertEqual(status['summary']['partial'], 1)
		if summary is not None:
			self.assertEqual(summary.partial, ['alpha_fx'])
			self.assertEqual(summary.stop_code, code)

	async def test_request_limit(self):
		# resolve, channel, top, (0, 100]; the second range is refused
		summary, entry = await self.collect(limits=CollectionLimits(max_requests=4), enrich=False)
		self.assert_partial(summary, entry, 'request_limit', 100)
		self.assertEqual(len(self.history_requests()), 2)
		# the range top is the deleted ID 100: the cursor is the range's top,
		# not the highest kept ID
		self.assertEqual(max(self.ids()), 99)

	async def test_deadline(self):
		# one second per request: the second range is admitted at 4 s and cut at 4.5 s
		client = self.client(latency=1)
		summary, entry = await self.collect(client, limits=CollectionLimits(deadline=4.5), enrich=False)
		self.assert_partial(summary, entry, 'deadline', 100)
		self.assertLessEqual(self.status()['limits']['elapsed_seconds'], 4.5)

	async def test_flood_wait(self):
		client = self.client()
		client.script('GetHistoryRequest', None, None, errors.FloodWaitError(request=None, capture=999))
		summary, entry = await self.collect(client, enrich=False)
		self.assert_partial(summary, entry, 'flood_wait', 100)

	async def test_session_rejected(self):
		client = self.client()
		client.script('GetHistoryRequest', None, None, None, errors.AuthKeyUnregisteredError(request=None))
		summary, entry = await self.collect(client, enrich=False)
		self.assert_partial(summary, entry, 'session_rejected', 200)

	async def test_a_stop_during_a_pages_enrichment_keeps_that_page_out(self):
		# message 160 is forwarded from beta_fx, a chat first seen on the
		# (100, 200] page: its enrichment request is the one refused
		raw = raw_world()
		forwarded = next(m for m in raw['histories'][str(CHANNEL)] if m['id'] == 160)
		forwarded['fwd_from'] = {
			'_': 'MessageFwdHeader', 'from_id': {'_': 'PeerChannel', 'channel_id': 102},
			'date': date_of(1).isoformat()
		}
		await self.collect(self.client(copy.deepcopy(raw)))
		attempts = [
			(name, d) for name, d in self.fake.calls
			if name in ('get_entity', 'GetFullChannelRequest', 'GetHistoryRequest')
		]
		ranges_before = 0
		refused = None
		for position, (name, details) in enumerate(attempts):
			if name == 'GetHistoryRequest':
				ranges_before += 1
			elif name == 'GetFullChannelRequest' and ranges_before == 3:
				refused = position
				break
		self.assertIsNotNone(refused, 'no enrichment request during the second range')

		summary, entry = await self.collect(self.client(copy.deepcopy(raw)), limits=CollectionLimits(max_requests=refused))
		self.assert_partial(summary, entry, 'request_limit', 100)
		self.assertNotIn(160, self.ids())

	async def test_a_stop_after_the_channel_response_before_the_top_keeps_the_channel(self):
		summary, entry = await self.collect(limits=CollectionLimits(max_requests=2), enrich=False)
		self.assertEqual((entry['status'], entry['cursor'], entry['top_id'], entry['pages']), ('partial', 0, None, 0))
		self.assertEqual(self.ids(), [])
		self.assertTrue(os.path.isfile(os.path.join(self.out, 'alpha_fx', 'alpha_fx.json')))

	async def test_a_stop_before_the_channel_response_leaves_it_cancelled(self):
		summary, entry = await self.collect(limits=CollectionLimits(max_requests=1), enrich=False)
		self.assertEqual((entry['status'], entry['reason_code']), ('cancelled', 'request_limit'))
		self.assertNotIn('cursor', entry)
		self.assertFalse(os.path.exists(os.path.join(self.out, 'alpha_fx')))
		self.assertEqual(summary.partial, [])
		self.assertNotIn('partial', self.status()['summary'])

	async def test_a_sweep_cancelled_by_another_workers_stop_is_saved_too(self):
		# two channels with the same 260 ids, collected at once, one second
		# per request: the ninth attempt is the last; the worker refused the
		# tenth stops the run, and the other one, still waiting for its
		# request, is cancelled. Both keep what their sweeps covered.
		raw = raw_world()
		raw['histories']['102'] = copy.deepcopy(raw['histories'][str(CHANNEL)])
		summary, _ = await self.collect(
			self.client(raw, latency=1), targets=('alpha_fx', 'beta_fx'), concurrency=2,
			limits=CollectionLimits(max_requests=9), enrich=False
		)
		self.assertEqual(sorted(summary.partial), ['alpha_fx', 'beta_fx'])
		for target in ('alpha_fx', 'beta_fx'):
			entry = self.entry(target)
			self.assertEqual((entry['status'], entry['reason_code']), ('partial', 'request_limit'))
			self.assertLessEqual(entry['cursor'], entry['top_id'])
			self.assertEqual(sorted(self.ids(target)), present(0, entry['cursor']))
		self.assertEqual(self.status()['summary']['partial'], 2)

	async def test_the_next_target_after_a_partial_one_is_cancelled(self):
		summary, _ = await self.collect(
			targets=('alpha_fx', 'beta_fx'), limits=CollectionLimits(max_requests=4), enrich=False
		)
		self.assertEqual(self.entry('alpha_fx')['status'], 'partial')
		self.assertEqual(self.entry('beta_fx')['status'], 'cancelled')
		self.assertEqual(summary.cancelled, ['beta_fx'])

	async def test_cancellation_saves_nothing_partial(self):
		client = self.client()

		async def cancel():
			raise asyncio.CancelledError()

		client.script('GetHistoryRequest', None, None, cancel)
		_, entry = await self.collect(client, enrich=False, raises=asyncio.CancelledError)
		self.assertEqual(entry['status'], 'cancelled')
		self.assertNotIn('cursor', entry)
		self.assertFalse(os.path.exists(self.history_path()))

	async def test_an_unexpected_error_saves_nothing_partial(self):
		client = self.client()
		client.script('GetHistoryRequest', None, None, RuntimeError('boom'))
		_, entry = await self.collect(client, enrich=False, raises=RuntimeError)
		self.assertEqual(entry['status'], 'cancelled')
		self.assertFalse(os.path.exists(self.history_path()))

	async def test_newest_first_runs_keep_nothing_partial(self):
		summary, entry = await self.collect(
			limits=CollectionLimits(max_requests=4), enrich=False, order=NEWEST_FIRST
		)
		self.assertEqual(entry['status'], 'cancelled')
		self.assertNotIn('cursor', entry)
		self.assertFalse(os.path.exists(self.history_path()))
		self.assertEqual(summary.partial, [])


class WindowTests(unittest.TestCase):

	def test_order_is_validated(self):
		with self.assertRaises(ValueError):
			HistoryWindow(order='sideways')

	def test_newest_first_records_keep_their_shape(self):
		self.assertNotIn('order', HistoryWindow(min_id=5).as_record())
		self.assertEqual(HistoryWindow(min_id=5, order=OLDEST_FIRST).as_record()['order'], OLDEST_FIRST)
		self.assertFalse(HistoryWindow().is_filtered)
		self.assertTrue(HistoryWindow(order=OLDEST_FIRST).is_filtered)
		self.assertEqual(HistoryWindow(max_messages=3).describe(), 'newest 3 messages')
		self.assertEqual(HistoryWindow(max_messages=3, order=OLDEST_FIRST).describe(), 'oldest 3 messages')
		self.assertEqual(HistoryWindow(order=OLDEST_FIRST).describe(), 'oldest first')


class GuardTests(SweepCase):

	async def test_oldest_first_is_refused_with_update_and_with_database_storage(self):
		created = []
		sqlite = Destination(os.path.join(self.tmp, 'db'), SQLITE, None)
		for options in (dict(update=True), dict(writer_factory=sqlite.open_writer)):
			with self.subTest(options=sorted(options)):
				with self.assertRaises(ValueError):
					await run_collection(
						['alpha_fx'], os.path.join(self.tmp, 'guarded'), client_factory=lambda: created.append(1),
						authorize=authorized, window=HistoryWindow(order=OLDEST_FIRST), **options
					)
		self.assertEqual(created, [])


if __name__ == '__main__':
	unittest.main()
