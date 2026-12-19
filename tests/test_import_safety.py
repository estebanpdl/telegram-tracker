# -*- coding: utf-8 -*-
'''
Importing project modules must be inert: no event loop, argv parsing,
config reads, connections, or writes. Each check runs in a fresh
interpreter (-I) with the offline guard installed first, invalid argv, and
an empty working directory that has no config or session files.
'''

# import modules
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

import offline_guard


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = os.path.join(ROOT, 'tests')
SRC = os.path.join(ROOT, 'src')

PACKAGE = 'telegram_tracker'


def qualified(*names):
	return [f'{PACKAGE}.{name}' for name in names]


COLLECTION_MODULES = qualified('utils', 'api', 'api.auth', 'collector', 'targets', 'library', 'cli') + ['main']
BUILDER_MODULES = qualified('utils', 'cli', 'datasets', 'network')
STORAGE_MODULES = qualified(
	'storage', 'storage.records', 'storage.files', 'storage.aggregates',
	'storage.status', 'storage.writer'
)
MEDIA_MODULES = qualified(
	'media', 'media.classify', 'media.layout', 'media.ledger_schema', 'media.ledger', 'media.identity',
	'media.partials', 'media.limits', 'media.staging', 'media.selection', 'media.plan'
)
# the download adapter talks to Telegram, so it may load Telethon
MEDIA_DOWNLOAD_MODULES = qualified(
	'media.location', 'media.stream', 'media.download', 'media.collect', 'media.fetch', 'media.check'
)

PROBE = '''
import asyncio, json, sys
sys.path[:0] = [{tests!r}, {src!r}, {root!r}]
sys.argv = ['main.py', '--not-a-real-flag']
import offline_guard
report = {{'imported': [], 'error': None, 'loops': []}}
try:
	for name in {modules!r}:
		__import__(name)
		report['imported'].append(name)
except BaseException as exc:
	report['error'] = f'{{type(exc).__name__}}: {{exc}}'
for name in report['imported']:
	module = sys.modules[name]
	for attr, value in vars(module).items():
		if isinstance(value, asyncio.AbstractEventLoop):
			report['loops'].append(f'{{name}}.{{attr}}')
try:
	asyncio.get_event_loop()
	report['current_loop'] = 'present'
except RuntimeError:
	report['current_loop'] = 'absent'
report['violations'] = offline_guard.VIOLATIONS
print('REPORT ' + json.dumps(report))
'''


def import_in_fresh_process(modules):
	'''
	Import `modules` in a fresh interpreter from an empty temporary
	directory; return (report, other_stdout_lines, stderr, cwd_listing).
	'''
	with tempfile.TemporaryDirectory() as cwd:
		code = PROBE.format(tests=TESTS, src=SRC, root=ROOT, modules=list(modules))
		completed = subprocess.run(
			[sys.executable, '-I', '-c', textwrap.dedent(code)],
			cwd=cwd,
			capture_output=True,
			text=True,
			encoding='utf-8',
			timeout=120
		)
		listing = sorted(os.listdir(cwd))

	lines = completed.stdout.splitlines()
	report_lines = [l for l in lines if l.startswith('REPORT ')]
	if not report_lines:
		raise AssertionError(f'probe failed: {completed.stderr[-2000:]}')
	other = [l for l in lines if not l.startswith('REPORT ')]
	return json.loads(report_lines[-1][len('REPORT '):]), other, completed.stderr, listing


class ImportSafetyTests(offline_guard.OfflineTestCase):

	def test_collection_modules_import_inertly(self):
		report, output, stderr, listing = import_in_fresh_process(COLLECTION_MODULES)
		self.assertIsNone(report['error'])
		self.assertEqual(report['imported'], COLLECTION_MODULES)
		self.assertEqual(report['loops'], [])
		self.assertEqual(report['current_loop'], 'absent')
		self.assertEqual(report['violations'], [])
		self.assertEqual(output, [])
		self.assertEqual(stderr, '')
		self.assertEqual(listing, [])

	def test_builder_modules_import_inertly(self):
		report, output, stderr, listing = import_in_fresh_process(BUILDER_MODULES)
		self.assertIsNone(report['error'])
		self.assertEqual(report['imported'], BUILDER_MODULES)
		self.assertEqual(report['loops'], [])
		self.assertEqual(report['violations'], [])
		self.assertEqual((output, stderr, listing), ([], '', []))

	def test_builders_load_no_telethon_or_heavy_libraries_at_import(self):
		code = textwrap.dedent(f'''
			import sys
			sys.path[:0] = [{TESTS!r}, {SRC!r}]
			from telegram_tracker import datasets, network
			watched = {['telethon', *qualified('api', 'collector'), 'matplotlib', 'community', 'pandas', 'networkx']!r}
			print(sorted(m for m in watched if m in sys.modules))
		''')
		completed = subprocess.run(
			[sys.executable, '-I', '-c', code],
			capture_output=True, text=True, timeout=120
		)
		self.assertEqual(completed.stdout.strip(), '[]', completed.stderr)

	def test_storage_modules_import_inertly_and_load_no_services(self):
		# the builders import storage: no module of it may reach Telethon,
		# the collector, or an event loop
		report, output, stderr, listing = import_in_fresh_process(STORAGE_MODULES)
		self.assertIsNone(report['error'])
		self.assertEqual(report['imported'], STORAGE_MODULES)
		self.assertEqual(report['loops'], [])
		self.assertEqual(report['violations'], [])
		self.assertEqual((output, stderr, listing), ([], '', []))

		modules = ', '.join(STORAGE_MODULES)
		code = textwrap.dedent(f'''
			import sys
			sys.path[:0] = [{TESTS!r}, {SRC!r}]
			import {modules}
			watched = {['telethon', *qualified('api', 'collector', 'request_policy'), 'asyncio', 'pandas']!r}
			print(sorted(m for m in watched if m in sys.modules))
		''')
		completed = subprocess.run(
			[sys.executable, '-I', '-c', code],
			capture_output=True, text=True, timeout=120
		)
		self.assertEqual(completed.stdout.strip(), '[]', completed.stderr)

	def test_media_modules_import_inertly_and_load_no_services(self):
		# the offline media modules (layout, ledger, limits) must not reach
		# Telethon, the collector or an event loop
		report, output, stderr, listing = import_in_fresh_process(MEDIA_MODULES)
		self.assertIsNone(report['error'])
		self.assertEqual(report['imported'], MEDIA_MODULES)
		self.assertEqual(report['loops'], [])
		self.assertEqual(report['violations'], [])
		self.assertEqual((output, stderr, listing), ([], '', []))

		code = textwrap.dedent(f'''
			import sys
			sys.path[:0] = [{TESTS!r}, {SRC!r}]
			import {', '.join(MEDIA_MODULES)}
			watched = {['telethon', *qualified('api', 'collector', 'request_policy'), 'asyncio', 'pandas']!r}
			print(sorted(m for m in watched if m in sys.modules))
		''')
		completed = subprocess.run(
			[sys.executable, '-I', '-c', code],
			capture_output=True, text=True, timeout=120
		)
		self.assertEqual(completed.stdout.strip(), '[]', completed.stderr)

	def test_media_download_modules_import_inertly(self):
		report, output, stderr, listing = import_in_fresh_process(MEDIA_DOWNLOAD_MODULES)
		self.assertIsNone(report['error'])
		self.assertEqual(report['imported'], MEDIA_DOWNLOAD_MODULES)
		self.assertEqual(report['loops'], [])
		self.assertEqual(report['current_loop'], 'absent')
		self.assertEqual(report['violations'], [])
		self.assertEqual((output, stderr, listing), ([], '', []))

	def test_cli_modules_load_no_services_at_import(self):
		code = textwrap.dedent(f'''
			import sys
			sys.path[:0] = [{TESTS!r}, {SRC!r}, {ROOT!r}]
			import {', '.join(qualified('cli', 'cli.builders', 'cli.collect', 'cli.dispatch', 'cli.media', 'cli.media_parsers', 'cli.parsers', 'cli.run_setup', 'cli.targets'))}, main
			watched = {['telethon', *qualified('api', 'collector', 'storage', 'request_policy', 'datasets', 'network'), 'pandas']!r}
			print(sorted(m for m in watched if m in sys.modules))
		''')
		completed = subprocess.run(
			[sys.executable, '-I', '-c', code],
			capture_output=True, text=True, timeout=120
		)
		self.assertEqual(completed.stdout.strip(), '[]', completed.stderr)

	def test_utils_no_longer_loads_telethon(self):
		code = textwrap.dedent(f'''
			import sys
			sys.path[:0] = [{TESTS!r}, {SRC!r}]
			from telegram_tracker import utils
			print('telethon' in sys.modules, hasattr(utils, 'loop'))
		''')
		completed = subprocess.run(
			[sys.executable, '-I', '-c', code],
			capture_output=True, text=True, timeout=120
		)
		self.assertEqual(completed.stdout.strip(), 'False False', completed.stderr)


if __name__ == '__main__':
	unittest.main()
