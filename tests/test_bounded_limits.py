# -*- coding: utf-8 -*-
'''
Bounded runs: CollectionLimits in the request policy (a hard request
limit and a deadline, checked at the last re-check before dispatch),
flood-wait evidence, runs without enrichment, and the combinations a
bounded run refuses. Policy cases run on the virtual clock with a
recording fake RPC; run cases go through library.collect with the fake
client. Every absence check is paired with a presence check through the
same helper.
'''

# import modules
import asyncio
import csv
import json
import math
import os
import tempfile
import unittest

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

import offline_guard
import source_path  # noqa: F401  (imports telegram_tracker from src)

from telethon import errors

from fakes import FakeTelegramClient
from virtual_time import VirtualTimeLoop

from telegram_tracker import library
from telegram_tracker.collector.run import run_collection
from telegram_tracker.media.selection import MediaSelection
from telegram_tracker.request_policy import DEADLINE, FLOOD_EVENTS_LIMIT, PAST_DEADLINE, REQUEST_LIMIT, \
	AccountStopped, CollectionLimits, LimitReached, RequestPolicy
from telegram_tracker.storage.destination import Destination
from telegram_tracker.storage.manifest import FILES, SQLITE
from telegram_tracker.storage.records import STATUS_FILE


def flood(seconds):
	return errors.FloodWaitError(request=None, capture=seconds)


def server_error():
	return errors.ServerError(None, 'INTERNAL')


class Rpc:
	'''
	A fake RPC: records dispatch times; each call takes `latency` and then
	raises or returns the next scripted outcome ('ok' when none is left).
	'''
	def __init__(self, *outcomes, latency=0):
		self.outcomes = list(outcomes)
		self.latency = latency
		self.times = []

	async def __call__(self):
		self.times.append(asyncio.get_running_loop().time())
		if self.latency:
			await asyncio.sleep(self.latency)
		if self.outcomes:
			outcome = self.outcomes.pop(0)
			if isinstance(outcome, BaseException):
				raise outcome
			return outcome
		return 'ok'


class Sleeps:
	'''
	The policy's sleep: records each requested duration, then sleeps.
	'''
	def __init__(self):
		self.durations = []

	async def __call__(self, seconds):
		self.durations.append(seconds)
		await asyncio.sleep(seconds)


async def authorized(client):
	if not await client.is_user_authorized():
		raise PermissionError('the session is not logged in')


class PolicyCase(offline_guard.OfflineAsyncTestCase):

	loop_factory = VirtualTimeLoop

	def policy(self, *, max_requests=None, deadline=None, **kwargs):
		kwargs.setdefault('concurrency', 3)
		kwargs.setdefault('interval', 0)
		self.sleeps = Sleeps()
		return RequestPolicy(
			limits=CollectionLimits(max_requests=max_requests, deadline=deadline),
			started=self.now(), sleep=self.sleeps, **kwargs
		)

	def now(self):
		return asyncio.get_running_loop().time()


class RequestLimitTests(PolicyCase):

	async def test_exactly_the_limit_is_admitted_then_the_run_stops(self):
		policy, rpc = self.policy(max_requests=3), Rpc()
		for _ in range(3):
			self.assertEqual(await policy.call('history', rpc), 'ok')
		with self.assertRaises(LimitReached) as caught:
			await policy.call('history', rpc)
		self.assertEqual(caught.exception.code, REQUEST_LIMIT)
		self.assertEqual(str(caught.exception), 'the request limit of 3 attempt(s) was reached')
		self.assertEqual(len(rpc.times), 3)
		self.assertEqual(policy.requests_used, 3)
		# a stopped policy refuses every later call, even of another class
		other = Rpc()
		with self.assertRaises(LimitReached):
			await policy.call('resolve', other)
		self.assertEqual(len(other.times), 0)

	async def test_retries_count_as_attempts(self):
		policy, rpc = self.policy(max_requests=2, max_retries=5), Rpc(server_error(), server_error())
		with self.assertRaises(LimitReached):
			await policy.call('history', rpc)
		self.assertEqual(len(rpc.times), 2)
		self.assertEqual((policy.requests_used, policy.stats['history'].requests), (2, 2))

	async def test_a_reserved_slot_is_refused_at_the_recheck(self):
		# B reserves its slot while A is in flight (concurrency 1); by the
		# time B holds the permit, A used the only attempt
		policy, rpc = self.policy(max_requests=1, concurrency=1, interval=0.25), Rpc(latency=1)
		a = asyncio.ensure_future(policy.call('history', rpc))
		b = asyncio.ensure_future(policy.call('history', rpc))
		self.assertEqual(await a, 'ok')
		with self.assertRaises(LimitReached):
			await b
		self.assertEqual(len(rpc.times), 1)
		self.assertEqual(policy.requests_used, len(rpc.times))

	async def test_concurrent_callers_get_exactly_the_limit(self):
		policy, rpc = self.policy(max_requests=2, concurrency=3, interval=1), Rpc()
		calls = [asyncio.ensure_future(policy.call('history', rpc)) for _ in range(4)]
		results = await asyncio.gather(*calls, return_exceptions=True)
		self.assertEqual(results[:2], ['ok', 'ok'])
		self.assertTrue(all(isinstance(r, LimitReached) for r in results[2:]), results)
		self.assertEqual(rpc.times, [0, 1])
		self.assertEqual(policy.requests_used, len(rpc.times))


class DeadlineTests(PolicyCase):

	async def test_nothing_is_admitted_at_the_deadline(self):
		policy, rpc = self.policy(deadline=2), Rpc()
		self.assertEqual(await policy.call('history', rpc), 'ok')
		await asyncio.sleep(2)
		with self.assertRaises(LimitReached) as caught:
			await policy.call('history', rpc)
		self.assertEqual(caught.exception.code, DEADLINE)
		self.assertEqual(str(caught.exception), 'the deadline of 2 s was reached')
		self.assertEqual(rpc.times, [0])

	async def test_a_spacing_slot_past_the_deadline_is_refused_without_sleeping(self):
		policy, rpc = self.policy(deadline=3, interval=5), Rpc()
		self.assertEqual(await policy.call('history', rpc), 'ok')
		with self.assertRaises(LimitReached):
			await policy.call('history', rpc)
		self.assertEqual(self.sleeps.durations, [])
		self.assertEqual(self.now(), 0)
		self.assertEqual(rpc.times, [0])

	async def test_a_spacing_slot_before_the_deadline_is_slept_to(self):
		policy, rpc = self.policy(deadline=3, interval=2), Rpc()
		await policy.call('history', rpc)
		self.assertEqual(await policy.call('history', rpc), 'ok')
		self.assertEqual(self.sleeps.durations, [2])
		self.assertEqual(rpc.times, [0, 2])

	async def test_a_caller_waiting_for_a_permit_is_refused_at_the_recheck(self):
		policy, rpc = self.policy(deadline=1.5, concurrency=1), Rpc(latency=2)
		a = asyncio.ensure_future(policy.call('history', rpc))
		b = asyncio.ensure_future(policy.call('history', rpc))
		# A's attempt is cut at the deadline by its clamped timeout
		results = await asyncio.gather(a, b, return_exceptions=True)
		self.assertTrue(all(isinstance(r, LimitReached) and r.code == DEADLINE for r in results), results)
		self.assertEqual(rpc.times, [0])
		self.assertEqual(policy.requests_used, len(rpc.times))
		self.assertEqual(self.now(), 1.5)

	async def test_the_attempt_timeout_is_clamped_to_the_time_left(self):
		policy, rpc = self.policy(deadline=3, timeout=60), Rpc(latency=10)
		with self.assertRaises(LimitReached) as caught:
			await policy.call('history', rpc)
		self.assertEqual(caught.exception.code, DEADLINE)
		self.assertEqual(self.now(), 3)

	async def test_without_a_deadline_the_timeout_is_unchanged(self):
		policy, rpc = self.policy(timeout=5, max_retries=0), Rpc(latency=10)
		with self.assertRaises(Exception) as caught:
			await policy.call('history', rpc)
		self.assertNotIsInstance(caught.exception, LimitReached)
		self.assertEqual(self.now(), 5)

	async def test_a_backoff_past_the_deadline_stops_without_sleeping(self):
		policy, rpc = self.policy(deadline=2.5, max_retries=5), Rpc(server_error(), server_error())
		with self.assertRaises(LimitReached) as caught:
			await policy.call('history', rpc)
		self.assertEqual(caught.exception.code, DEADLINE)
		# backoff 1 s (ends at 1, before the deadline), then 2 s (would end at 3)
		self.assertEqual(rpc.times, [0, 1])
		self.assertEqual(self.sleeps.durations, [1])
		self.assertEqual(self.now(), 1)

	async def test_a_flood_wait_past_the_deadline_stops_without_sleeping(self):
		policy, rpc = self.policy(deadline=10, max_flood_wait=60), Rpc(flood(20))
		with self.assertRaises(AccountStopped) as caught:
			await policy.call('history', rpc)
		self.assertEqual(caught.exception.cause, PAST_DEADLINE)
		self.assertIn('past the run deadline', str(caught.exception))
		self.assertEqual(self.sleeps.durations, [])
		self.assertEqual(self.now(), 0)
		self.assertEqual(policy.flood_events, [
			{'method_class': 'history', 'seconds': 20, 'at_seconds': 0, 'action': 'stopped'}
		])

	async def test_a_flood_wait_before_the_deadline_is_waited(self):
		policy, rpc = self.policy(deadline=30, max_flood_wait=60), Rpc(flood(20))
		self.assertEqual(await policy.call('history', rpc), 'ok')
		self.assertEqual(rpc.times, [0, 20])
		self.assertEqual(policy.flood_events, [
			{'method_class': 'history', 'seconds': 20, 'at_seconds': 0, 'action': 'waited'}
		])

	async def test_flood_stops_keep_their_causes(self):
		cases = (
			(dict(max_flood_wait=5), [flood(20)], 'over_max_flood_wait'),
			(dict(max_retries=1), [flood(1), flood(1)], 'retries_exhausted'),
		)
		for options, outcomes, cause in cases:
			with self.subTest(cause=cause):
				policy = self.policy(deadline=1000, **options)
				with self.assertRaises(AccountStopped) as caught:
					await policy.call('history', Rpc(*outcomes))
				self.assertEqual(caught.exception.cause, cause)
				self.assertEqual(policy.flood_events[-1]['action'], 'stopped')

	async def test_flood_events_are_capped(self):
		policy = self.policy(max_retries=FLOOD_EVENTS_LIMIT + 10)
		rpc = Rpc(*[flood(1) for _ in range(FLOOD_EVENTS_LIMIT + 5)])
		self.assertEqual(await policy.call('history', rpc), 'ok')
		self.assertEqual(len(policy.flood_events), FLOOD_EVENTS_LIMIT)
		self.assertEqual(policy.flood_events_dropped, 5)
		self.assertEqual([e['at_seconds'] for e in policy.flood_events[:3]], [0, 1, 2])

	def test_limits_reject_unusable_values(self):
		for options in (
				{'max_requests': 0}, {'max_requests': -1}, {'max_requests': 1.5}, {'max_requests': True},
				{'max_requests': '3'}, {'deadline': 0}, {'deadline': -1}, {'deadline': math.nan},
				{'deadline': math.inf}, {'deadline': True}, {'deadline': '60'}):
			with self.subTest(options=options):
				with self.assertRaises(ValueError):
					CollectionLimits(**options)
		self.assertEqual(CollectionLimits(max_requests=1, deadline=0.5).deadline, 0.5)


class RunCase(offline_guard.OfflineAsyncTestCase):

	loop_factory = VirtualTimeLoop

	def setUp(self):
		super().setUp()
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.tmp = tmp.name
		self.runs = 0
		self.created = 0

	async def collect(self, targets, client=None, **kwargs):
		self.runs += 1
		self.out = os.path.join(self.tmp, f'run{self.runs}')
		self.client = client or FakeTelegramClient(page_size=2)

		def factory():
			self.created += 1
			return self.client

		with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as err:
			summary = await library.collect(
				targets, self.out, client_factory=factory, authorize=authorized,
				request_interval=0, **kwargs
			)
		self.stderr = err.getvalue()
		return summary

	def status(self):
		with open(os.path.join(self.out, STATUS_FILE), encoding='utf-8') as fh:
			return json.load(fh)

	def received(self, kinds=('get_entity', 'GetFullChannelRequest', 'GetHistoryRequest')):
		'''
		The attempts the fake received, of the given call kinds.
		'''
		return [name for name, _ in self.client.calls if name in kinds]


class BoundedRunTests(RunCase):

	async def test_request_limit_ends_the_run_with_evidence(self):
		await self.collect(['alpha_fx'])
		alone = sum(c['requests'] for c in self.status()['requests'].values())
		self.assertGreater(alone, 1)

		summary = await self.collect(['alpha_fx', 'beta_fx'], limits=CollectionLimits(max_requests=alone + 1))
		status = self.status()
		self.assertEqual((summary.state, summary.stop_code), ('interrupted', 'request_limit'))
		self.assertEqual([t['status'] for t in status['targets']], ['succeeded', 'cancelled'])
		self.assertEqual(status['targets'][1]['reason_code'], 'request_limit')
		self.assertEqual(status['limits']['max_requests'], alone + 1)
		self.assertEqual(status['limits']['requests_used'], alone + 1)
		self.assertEqual(len(self.received()), alone + 1)
		self.assertEqual(sum(c['requests'] for c in status['requests'].values()), alone + 1)
		self.assertEqual(status['stop'], {'code': 'request_limit'})
		self.assertEqual((status['flood_events'], status['flood_events_dropped']), ([], 0))
		self.assertTrue(os.path.isfile(os.path.join(self.out, 'alpha_fx', 'alpha_fx_messages.json')))
		self.assertFalse(os.path.exists(os.path.join(self.out, 'beta_fx')))

	async def test_deadline_ends_the_run_within_the_deadline(self):
		await self.collect(['alpha_fx'], client=FakeTelegramClient(page_size=2, latency=1))
		alone = self.status()
		taken = sum(c['requests'] for c in alone['requests'].values())

		limits = CollectionLimits(deadline=taken + 1.5)
		summary = await self.collect(['alpha_fx', 'beta_fx'], client=FakeTelegramClient(page_size=2, latency=1), limits=limits)
		status = self.status()
		self.assertEqual((summary.state, summary.stop_code), ('interrupted', 'deadline'))
		self.assertEqual(status['targets'][0]['status'], 'succeeded')
		self.assertEqual(status['targets'][1]['status'], 'cancelled')
		self.assertLessEqual(status['limits']['elapsed_seconds'], limits.deadline)
		self.assertEqual(status['limits']['deadline_seconds'], limits.deadline)
		self.assertEqual(status['limits']['requests_used'], len(self.received()))
		self.assertEqual(status['stop'], {'code': 'deadline'})

	async def test_a_flood_wait_past_the_deadline_is_recorded(self):
		client = FakeTelegramClient(page_size=2)
		client.script('GetHistoryRequest', flood(30))
		summary = await self.collect(['alpha_fx'], client=client, limits=CollectionLimits(deadline=10))
		status = self.status()
		self.assertEqual(summary.stop_code, 'flood_wait')
		self.assertEqual(status['stop'], {
			'code': 'flood_wait', 'cause': 'past_deadline', 'method_class': 'history', 'seconds': 30
		})
		self.assertEqual(len(status['flood_events']), 1)
		self.assertEqual(status['flood_events'][0]['action'], 'stopped')
		self.assertEqual(status['flood_events'][0]['seconds'], 30)

	async def test_a_complete_bounded_run_has_a_null_stop(self):
		summary = await self.collect(['alpha_fx'], limits=CollectionLimits(max_requests=1000, deadline=1000))
		status = self.status()
		self.assertEqual(summary.state, 'complete')
		self.assertIsNone(status['stop'])
		self.assertEqual(status['limits']['requests_used'], len(self.received()))
		self.assertGreater(status['limits']['requests_used'], 0)

	async def test_unbounded_runs_keep_the_sidecar_shape(self):
		await self.collect(['alpha_fx'])
		status = self.status()
		for key in ('limits', 'stop', 'flood_events', 'flood_events_dropped'):
			self.assertNotIn(key, status)
		self.assertNotIn('enrichment', status['parameters'])
		await self.collect(['alpha_fx'], limits=CollectionLimits(max_requests=1000))
		status = self.status()
		for key in ('limits', 'stop', 'flood_events', 'flood_events_dropped'):
			self.assertIn(key, status)


def csv_rows(path):
	with open(path, encoding='utf-8', newline='') as fh:
		return list(csv.DictReader(fh))


class EnrichmentTests(RunCase):

	def enrichment_requests(self):
		return [d for name, d in self.client.calls if name == 'GetFullChannelRequest']

	async def test_no_enrichment_request_and_the_aggregates_are_written(self):
		await self.collect(['alpha_fx'])
		enriched = self.status()
		full_requests = len(self.enrichment_requests())
		chats = csv_rows(os.path.join(self.out, 'collected_chats.csv'))
		self.assertGreater(enriched['requests']['enrichment']['requests'], 0)
		self.assertGreater(len(chats), 0)
		self.assertNotIn('enrichment', enriched['parameters'])

		summary = await self.collect(['alpha_fx'], enrich=False)
		status = self.status()
		self.assertEqual(summary.state, 'complete')
		self.assertNotIn('enrichment', status['requests'])
		# only the target's own channel request remains
		self.assertEqual(len(self.enrichment_requests()), 1)
		self.assertLess(len(self.enrichment_requests()), full_requests)
		self.assertIs(status['parameters']['enrichment'], False)
		for name in ('counter.csv', 'chats.txt', 'collected_chats.csv'):
			self.assertTrue(os.path.isfile(os.path.join(self.out, name)), name)
		self.assertEqual(csv_rows(os.path.join(self.out, 'collected_chats.csv')), [])
		self.assertIn(': not_enriched', self.stderr)


class GuardTests(RunCase):

	def factory(self):
		self.created += 1
		return FakeTelegramClient()

	async def run_with(self, out_name='guarded', **kwargs):
		out = os.path.join(self.tmp, out_name)
		with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
			await run_collection(['alpha_fx'], out, client_factory=self.factory, authorize=authorized, **kwargs)

	async def test_each_refused_combination_fails_before_the_client(self):
		sqlite = Destination(os.path.join(self.tmp, 'db'), SQLITE, None)
		limits = CollectionLimits(max_requests=5)
		cases = {
			'limits with database storage': dict(limits=limits, writer_factory=sqlite.open_writer),
			'no enrichment with database storage': dict(enrich=False, writer_factory=sqlite.open_writer),
			'limits with an unknown writer': dict(limits=limits, writer_factory=lambda **kw: None),
			'limits with media': dict(limits=limits, media=MediaSelection()),
			'limits with update': dict(limits=limits, update=True),
			'limits with a given policy': dict(limits=limits, policy=RequestPolicy()),
		}
		for label, options in cases.items():
			with self.subTest(label):
				with self.assertRaises(ValueError):
					await self.run_with(**options)
		self.assertEqual(self.created, 0)

	async def test_the_files_destinations_are_accepted(self):
		files = Destination(os.path.join(self.tmp, 'limited'), FILES, None)
		await self.run_with('limited', limits=CollectionLimits(max_requests=100), writer_factory=files.open_writer)
		await self.run_with('unenriched', enrich=False)
		self.assertEqual(self.created, 2)

	async def test_the_library_refuses_limits_with_media(self):
		with self.assertRaises(ValueError):
			await self.collect(['alpha_fx'], limits=CollectionLimits(max_requests=5), media=MediaSelection())
		self.assertEqual(self.created, 0)


if __name__ == '__main__':
	unittest.main()
