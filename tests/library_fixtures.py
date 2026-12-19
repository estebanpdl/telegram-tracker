# -*- coding: utf-8 -*-
'''
The recorded output folders in tests/fixtures/library/: what
telegram_tracker.library.collect writes, with the fake client on a
virtual clock, for each outcome a consumer has to handle. They are the
output contract in files; test_library_fixtures re-generates them and
compares them file by file, with run times normalized.

	python tests/library_fixtures.py    re-generate the fixtures

The fake channel holds ids 1-30 except 7, 8 and 20, dated an hour apart
in id order, with service messages at 13 and 26. alpha_alias_fx resolves
to the same channel, and missing_fx does not exist.
'''

# import modules
import asyncio
import json
import os
import re
import shutil
import sys

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import offline_guard  # noqa: E402,F401  (installs the guard)
import source_path  # noqa: E402,F401  (imports telegram_tracker from src)

from telethon import errors  # noqa: E402

from fakes import FakeTelegramClient, FixtureWorld, load_world_raw  # noqa: E402
from virtual_time import VirtualTimeLoop  # noqa: E402

from telegram_tracker import library as tt  # noqa: E402


FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'library')
CHANNEL = 101
DELETED = {7, 8, 20}
BASE = datetime(2026, 3, 1, tzinfo=timezone.utc)
BIG = 2 ** 53

# JSON keys holding the time of the run, not of the data
RUN_TIMES = {'started_at', 'finished_at', 'collected_at', 'written_at', 'updated_at', 'created_at'}
RUN_TIME_TEXT = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\+00:00')


def raw_world(ids, base_id=0):
	raw = load_world_raw()
	raw['histories'][str(CHANNEL)] = [
		dict(
			{'id': i, 'date': (BASE + timedelta(hours=i - base_id)).isoformat()},
			**({'_service': True} if (i - base_id) % 13 == 0 else {'message': f'post {i - base_id}'})
		)
		for i in sorted(ids, reverse=True)
	]
	return raw


def small_world():
	raw = raw_world([i for i in range(1, 31) if i not in DELETED])
	raw['entities']['alpha_alias_fx'] = {'chat': CHANNEL}
	return raw


def big_world():
	raw = raw_world([BIG + i for i in range(1, 13)], base_id=BIG)
	raw['chats'][str(CHANNEL)]['access_hash'] = 2 ** 62 + 12345
	return raw


async def authorized(client):
	if not await client.is_user_authorized():
		raise PermissionError('the session is not logged in')


async def collect(folder, client, targets=('alpha_fx',), **options):
	with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
		return await tt.collect(
			list(targets), folder, client_factory=lambda: client, authorize=authorized,
			request_interval=0, **options
		)


def cursor_of(folder):
	with open(os.path.join(folder, 'collection-status.json'), encoding='utf-8') as fh:
		return json.load(fh)['targets'][0]['cursor']


async def generate(root):
	'''
	Write every scenario's folder under `root`; returns their names.
	'''
	def client(raw=None, **kwargs):
		return FakeTelegramClient(FixtureWorld(raw=raw or small_world()), page_size=100, **kwargs)

	def path(name):
		return os.path.join(root, name)

	oldest = dict(order=tt.OLDEST_FIRST)
	await collect(path('capped'), client(), window=tt.HistoryWindow(max_messages=10, **oldest))
	await collect(path('resumed'), client(), window=tt.HistoryWindow(min_id=cursor_of(path('capped')), **oldest))

	# without enrichment: resolve, channel, top, then ranges of 10 ids
	bounded = dict(window=tt.HistoryWindow(max_messages=25, **oldest), enrich=False)
	await collect(path('request_limit'), client(), limits=tt.CollectionLimits(max_requests=4), **bounded)
	await collect(path('deadline'), client(latency=1), limits=tt.CollectionLimits(deadline=4.5), **bounded)
	flood = client()
	flood.script('GetHistoryRequest', None, None, errors.FloodWaitError(request=None, capture=999))
	await collect(path('flood_wait'), flood, limits=tt.CollectionLimits(deadline=600), **bounded)

	rejected = client()
	rejected.script('get_entity', errors.AuthKeyUnregisteredError(request=None))
	await collect(path('session_rejected'), rejected, **bounded)
	await collect(path('before_channel'), client(), limits=tt.CollectionLimits(max_requests=1), **bounded)

	await collect(path('big_ids'), client(big_world()), window=tt.HistoryWindow(min_id=BIG, **oldest))
	# a target that fails on its own and a duplicate, beside one collected
	await collect(
		path('mixed'), client(), targets=('alpha_fx', 'missing_fx', 'alpha_alias_fx'),
		window=tt.HistoryWindow(max_messages=10, **oldest)
	)
	return sorted(os.listdir(root))


def normalized(value):
	if isinstance(value, dict):
		return {k: ('<run time>' if k in RUN_TIMES and isinstance(v, str) else normalized(v)) for k, v in value.items()}
	if isinstance(value, list):
		return [normalized(v) for v in value]
	return value


def folder_files(folder):
	'''
	{relative path: text} of a fixture folder: JSON with run times
	normalized, other text with run timestamps normalized, LF line ends.
	'''
	files = {}
	for directory, _, names in os.walk(folder):
		for name in names:
			path = os.path.join(directory, name)
			with open(path, encoding='utf-8', newline='') as fh:
				text = fh.read().replace('\r\n', '\n')
			if name.endswith('.json'):
				text = json.dumps(normalized(json.loads(text)), indent=1, ensure_ascii=False) + '\n'
			else:
				text = RUN_TIME_TEXT.sub('<run time>', text)
			files[os.path.relpath(path, folder).replace('\\', '/')] = text
	return dict(sorted(files.items()))


def write_fixtures(target=FIXTURES):
	'''
	Re-generate the fixtures into `target`, normalized.
	'''
	scratch = target + '.new'
	shutil.rmtree(scratch, ignore_errors=True)
	os.makedirs(scratch)
	names = asyncio.run(generate(scratch), loop_factory=VirtualTimeLoop)
	shutil.rmtree(target, ignore_errors=True)
	for name in names:
		for rel, text in folder_files(os.path.join(scratch, name)).items():
			path = os.path.join(target, name, rel)
			os.makedirs(os.path.dirname(path), exist_ok=True)
			with open(path, 'w', encoding='utf-8', newline='\n') as fh:
				fh.write(text)
	shutil.rmtree(scratch)
	return names


if __name__ == '__main__':
	print('\n'.join(write_fixtures()))
