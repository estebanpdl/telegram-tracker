# -*- coding: utf-8 -*-
'''
The library's output contract: the recorded folders in
tests/fixtures/library are re-generated and compared file by file (run
times normalized; see library_fixtures), each one shows the outcome it
stands for, every collection-status.json key they hold is documented in
docs/library.md (and every documented key appears), and the document's
Python examples run as written against the fake client.
'''

# import modules
import ast
import json
import os
import re
import tempfile
import unittest

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest import mock

import offline_guard
import source_path

import library_fixtures as lf

from fakes import FakeTelegramClient, FixtureWorld
from virtual_time import VirtualTimeLoop

from telegram_tracker import library


DOC = os.path.join(source_path.ROOT, 'docs', 'library.md')
SCENARIOS = [
	'before_channel', 'big_ids', 'capped', 'deadline', 'flood_wait', 'mixed', 'request_limit', 'resumed',
	'session_rejected'
]
# documented keys a fixture cannot show: media needs downloads, and
# stale_history a metadata-only run over a saved history
UNRECORDED = {'media', 'stale_history'}
# status and value words that the key list names in backticks
NOT_KEYS = {'null', 'partial', 'succeeded'}


def read_doc():
	with open(DOC, encoding='utf-8') as fh:
		return fh.read()


def status_of(name):
	with open(os.path.join(lf.FIXTURES, name, 'collection-status.json'), encoding='utf-8') as fh:
		return json.load(fh)


def ids_of(name):
	with open(os.path.join(lf.FIXTURES, name, 'alpha_fx', 'alpha_fx_messages.json'), encoding='utf-8') as fh:
		return [m['id'] for m in json.load(fh)['messages']]


class RegenerationTests(offline_guard.OfflineTestCase):

	def test_the_fixtures_are_what_collect_writes(self):
		self.assertEqual(sorted(os.listdir(lf.FIXTURES)), SCENARIOS)
		with tempfile.TemporaryDirectory() as tmp:
			target = os.path.join(tmp, 'library')
			self.assertEqual(lf.write_fixtures(target), SCENARIOS)
			for name in SCENARIOS:
				with self.subTest(name=name):
					self.assertEqual(lf.folder_files(os.path.join(target, name)), lf.folder_files(os.path.join(lf.FIXTURES, name)))


class ContractTests(unittest.TestCase):
	'''
	What each recorded folder tells a consumer.
	'''

	present = [i for i in range(1, 31) if i not in lf.DELETED]

	def entry(self, name):
		return status_of(name)['targets'][0]

	def test_a_capped_run_and_its_resume_cover_the_channel(self):
		capped, resumed = self.entry('capped'), self.entry('resumed')
		self.assertEqual((capped['status'], capped['capped'], capped['cursor'], capped['top_id']), ('succeeded', True, 12, 30))
		self.assertEqual((resumed['status'], resumed['capped'], resumed['cursor']), ('succeeded', False, 30))
		self.assertEqual(status_of('resumed')['parameters']['window']['min_id'], capped['cursor'])
		self.assertFalse(set(ids_of('capped')) & set(ids_of('resumed')))
		self.assertEqual(sorted(ids_of('capped') + ids_of('resumed')), self.present)

	def test_partial_runs_hold_everything_up_to_their_cursor(self):
		for name in ('request_limit', 'deadline', 'flood_wait'):
			with self.subTest(name=name):
				status, entry = status_of(name), self.entry(name)
				self.assertEqual((status['state'], status['stop_code']), ('interrupted', name))
				self.assertEqual((entry['status'], entry['reason_code']), ('partial', name))
				self.assertEqual(sorted(ids_of(name)), [i for i in self.present if i <= entry['cursor']])
				self.assertLessEqual(entry['cursor'], entry['top_id'])
				self.assertEqual(status['stop']['code'], name)
		self.assertEqual(status_of('flood_wait')['stop']['cause'], 'over_max_flood_wait')

	def test_stops_before_the_channel_response_leave_no_files(self):
		for name, code in (('session_rejected', 'session_rejected'), ('before_channel', 'request_limit')):
			with self.subTest(name=name):
				entry = self.entry(name)
				self.assertEqual((entry['status'], entry['reason_code']), ('cancelled', code))
				self.assertEqual(status_of(name)['stop_code'], code)
				self.assertFalse(os.path.exists(os.path.join(lf.FIXTURES, name, 'alpha_fx')))

	def test_a_failed_target_and_a_duplicate(self):
		targets = {t['input']: t for t in status_of('mixed')['targets']}
		self.assertEqual(targets['alpha_fx']['status'], 'succeeded')
		self.assertEqual(
			(targets['missing_fx']['status'], targets['missing_fx']['reason'], targets['missing_fx']['reason_code']),
			('failed', 'not found or not accessible', 'not_found')
		)
		self.assertEqual((targets['alpha_alias_fx']['status'], targets['alpha_alias_fx']['alias_of']), ('duplicate', 'alpha_fx'))
		self.assertEqual((status_of('mixed')['state'], status_of('mixed')['stop_code']), ('partial', None))

	def test_ids_above_2_53_are_exact(self):
		entry = self.entry('big_ids')
		self.assertEqual((entry['cursor'], entry['top_id']), (lf.BIG + 12, lf.BIG + 12))
		self.assertEqual(sorted(ids_of('big_ids')), [lf.BIG + i for i in range(1, 13)])
		with open(os.path.join(lf.FIXTURES, 'big_ids', 'alpha_fx', 'alpha_fx.json'), encoding='utf-8') as fh:
			self.assertIn(str(2 ** 62 + 12345), fh.read())


def collect_keys(value, prefix=''):
	'''
	Dotted key paths of a sidecar: top-level keys, target entry keys
	(targets[].k), and the keys of the evidence blocks.
	'''
	keys = set()
	for key, item in value.items():
		keys.add(prefix + key)
		if key == 'targets':
			for entry in item:
				keys |= {f'targets[].{k}' for k in entry}
		elif key in ('limits', 'stop') and isinstance(item, dict):
			keys |= {f'{key}.{k}' for k in item}
		elif key == 'flood_events':
			for event in item:
				keys |= {f'flood_events[].{k}' for k in event}
	return keys


class DocumentedKeyTests(unittest.TestCase):

	def setUp(self):
		self.doc = read_doc()
		self.recorded = set()
		for name in SCENARIOS:
			self.recorded |= collect_keys(status_of(name))

	def test_every_recorded_key_is_documented(self):
		named = set(re.findall(r'`([a-z_]+)`', self.doc))
		missing = sorted(k for k in self.recorded if k.rsplit('.', 1)[-1] not in named)
		self.assertEqual(missing, [])

	def test_every_documented_sidecar_key_is_recorded(self):
		section = self.doc.split('## Output contract', 1)[1].split('\n### ', 1)[0]
		listed = section.split('Its keys:', 1)[1].split('\n\n', 2)[1]
		documented = set(re.findall(r'`([a-z_]+)`', listed))
		top_level = {k for k in self.recorded if '.' not in k}
		target_keys = {k.split('.', 1)[1] for k in self.recorded if k.startswith('targets[].')}
		self.assertEqual(sorted(documented - top_level - target_keys - UNRECORDED - NOT_KEYS), [])
		self.assertTrue({'stop_code', 'cursor', 'limits', 'flood_events'} <= documented)


def doc_examples():
	return re.findall(r'```python\n(.*?)```', read_doc(), re.S)


class ExampleTests(offline_guard.OfflineAsyncTestCase):
	'''
	The document's examples, in order, in one namespace, with
	create_client returning the fake.
	'''

	loop_factory = VirtualTimeLoop

	async def test_the_examples_run(self):
		examples = doc_examples()
		self.assertEqual(len(examples), 3)
		raw = lf.small_world()
		raw['entities']['some_channel'] = {'chat': lf.CHANNEL}
		fake = []

		def create_client(session, api_id, api_hash):
			fake.append(FakeTelegramClient(FixtureWorld(raw=raw), page_size=100))
			return fake[-1]

		with tempfile.TemporaryDirectory() as tmp, mock.patch.object(library, 'create_client', create_client), \
				redirect_stdout(StringIO()), redirect_stderr(StringIO()):
			namespace = {}
			exec(compile(examples[0], DOC, 'exec'), namespace)
			session_path = os.path.join(tmp, 'worker.session')
			result = await namespace['collect'](session_path, os.path.join(tmp, 'first'), 1, 'hash')
			self.assertEqual(result, ('complete', None))

			namespace.update(
				session=library.session_file(session_path), output=os.path.join(tmp, 'bounded'),
				api_id=1, api_hash='hash', cursor=0
			)
			for number, example in enumerate(examples[1:], start=1):
				namespace['output'] = os.path.join(tmp, f'example{number}')
				code = compile(example, DOC, 'exec', flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
				outcome = eval(code, namespace)
				if outcome is not None:
					await outcome
				self.assertIn(namespace['summary'].state, ('complete', 'interrupted'))
			self.assertEqual(namespace['cursor'], 30)
		self.assertEqual(len(fake), 3)


if __name__ == '__main__':
	unittest.main()
