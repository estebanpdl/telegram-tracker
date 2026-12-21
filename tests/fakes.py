# -*- coding: utf-8 -*-
'''
Test doubles for the Telethon boundary. Nothing here constructs a real
client, opens a socket, or touches credentials or session files.

- `FixtureWorld` loads `fixtures/telegram_world.json` and answers entity,
  full-channel, and history lookups the way Telegram would (history:
  `limit` messages from the offset, then min_id/max_id; select_history).
- `FakeTL` mimics a Telethon TLObject: attribute access plus `to_dict()`.
- `FakeTelegramClient` implements the client methods the project awaits
  (`connect`, `is_user_authorized`, `send_code_request`, `sign_in`,
  `get_me`, `get_entity`, `__call__`, `disconnect`) and records every call. Outcomes
  can be scripted per call (exceptions, delays, gates). An optional
  latency makes data requests take time; requests in flight, their peak,
  and dispatch times (loop clock) are recorded.
- `ScriptedPrompt` stands in for `input`/`getpass` prompts.
'''

# import modules
import asyncio
import contextlib
import copy
import json
import os
import signal

from datetime import datetime

from telethon import errors


FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures')
WORLD_PATH = os.path.join(FIXTURES, 'telegram_world.json')
EXPECTED_DIR = os.path.join(FIXTURES, 'expected')

FIXTURE_PHONE = '+10000000000'
FIXTURE_CODE = '24680'
FIXTURE_ACCOUNT = 777000111


def load_expected(name):
	'''
	Load a JSON expectation file from fixtures/expected.
	'''
	with open(os.path.join(EXPECTED_DIR, name), encoding='utf-8') as fh:
		return json.load(fh)


def _native(value, key=None):
	'''
	Turn fixture JSON into what Telethon's to_dict() yields: aware
	datetimes for `date` fields and bytes for {"__bytes_hex__": ...}.
	'''
	if isinstance(value, dict):
		if set(value) == {'__bytes_hex__'}:
			return bytes.fromhex(value['__bytes_hex__'])
		return {k: _native(v, k) for k, v in value.items()}
	if isinstance(value, list):
		return [_native(v) for v in value]
	if key == 'date' and isinstance(value, str):
		return datetime.fromisoformat(value)
	return value


class FakeTL:
	'''
	Minimal TLObject stand-in. `to_dict()` returns a fresh deep copy, as
	Telethon builds a new dict on every call.
	'''
	def __init__(self, data):
		self._data = data

	def __getattr__(self, name):
		try:
			value = self._data[name]
		except KeyError:
			raise AttributeError(name) from None
		return _wrap(value)

	def to_dict(self):
		return copy.deepcopy(self._data)

	def __repr__(self):
		return f'FakeTL({self._data.get("_")!r})'


def _wrap(value):
	if isinstance(value, dict):
		return FakeTL(value)
	if isinstance(value, list):
		return [_wrap(v) for v in value]
	return value


def select_history(history, *, offset_id, min_id, max_id, offset_date, count, literal=False, ident, date):
	'''
	The messages one GetHistoryRequest returns from `history` (newest
	first). `ident(m)` and `date(m)` read a message's ID and date.

	As Telegram answers: start below `offset_id`, or when it is 0 below
	`offset_date` (offset_id takes priority), or at the newest message;
	take `count` messages; only then drop those outside the exclusive
	`min_id`/`max_id` bounds. So bounds far below the offset select
	nothing, and paging must move the offset.

	`literal=True` answers the bounds literally instead: it filters by
	every bound first and then takes `count`. Telegram does not.
	'''
	in_bounds = lambda m: ident(m) > (min_id or 0) and (not max_id or ident(m) < max_id)
	if literal:
		return [
			m for m in history
			if (not offset_id or ident(m) < offset_id) and in_bounds(m)
			and (not offset_date or date(m) < offset_date)
		][:count]
	if offset_id:
		start = [m for m in history if ident(m) < offset_id]
	elif offset_date:
		start = [m for m in history if date(m) < offset_date]
	else:
		start = history
	return [m for m in start[:count] if in_bounds(m)]


def load_world_raw(path=WORLD_PATH):
	'''
	The fixture world as plain JSON (for building variants).
	'''
	with open(path, encoding='utf-8') as fh:
		return json.load(fh)


class FixtureWorld:
	'''
	Synthetic Telegram state with server-like lookups.
	'''
	def __init__(self, path=WORLD_PATH, *, raw=None):
		if raw is None:
			raw = load_world_raw(path)

		self.raw = raw
		self.chats = {
			int(k): self._chat(raw['channel_defaults'], v)
			for k, v in raw['chats'].items()
		}
		self.users = {int(k): _native(v) for k, v in raw['users'].items()}
		self.entities = raw['entities']
		self.full_channels = {int(k): v for k, v in raw['full_channels'].items()}
		self.histories = {
			int(cid): [self._message(raw, int(cid), m) for m in msgs]
			for cid, msgs in raw['histories'].items()
		}

	@staticmethod
	def _chat(defaults, spec):
		if spec.get('_', 'Channel') != 'Channel':
			return _native(dict(spec))
		chat = dict(defaults)
		chat.update(spec)
		return _native(chat)

	@staticmethod
	def _message(raw, channel_id, spec):
		spec = dict(spec)
		service = spec.pop('_service', False)
		message = dict(raw['service_defaults' if service else 'message_defaults'])
		unknown = set(spec) - set(message)
		if unknown:
			raise ValueError(f'unknown message fields {sorted(unknown)}')
		message.update(spec)
		message['peer_id'] = {'_': 'PeerChannel', 'channel_id': channel_id}
		return _native(message)

	def chat(self, chat_id):
		return copy.deepcopy(self.chats[chat_id])

	def entity(self, target):
		'''
		Resolve an input string the way `client.get_entity` would.
		'''
		spec = self.entities.get(target)
		if spec is None or spec.get('error') == 'ValueError':
			raise ValueError(f'No user has "{target}" as username')
		if 'error' in spec:
			raise getattr(errors, spec['error'])(request=None)
		return FakeTL(self.chat(spec['chat']))

	def full_channel(self, channel_id):
		'''
		Build a messages.ChatFull payload for GetFullChannelRequest.
		'''
		spec = self.full_channels.get(channel_id)
		if spec is None or spec.get('error') == 'ValueError':
			raise ValueError(
				f'Could not find the input entity for PeerChannel(channel_id={channel_id})'
			)
		if 'error' in spec:
			raise getattr(errors, spec['error'])(request=None)
		return FakeTL({
			'_': 'messages.ChatFull',
			'full_chat': {
				'_': 'ChannelFull',
				'id': channel_id,
				'about': spec['about'],
				'participants_count': spec['participants_count'],
				'linked_chat_id': spec['linked_chat_id'],
			},
			'chats': [self.chat(c) for c in spec['chats']],
			'users': [],
		})

	def page(
			self,
			channel_id,
			*,
			offset_id=0,
			min_id=0,
			max_id=0,
			offset_date=None,
			limit=0,
			page_size=2,
			literal=False
		):
		'''
		Return one messages.ChannelMessages page, newest first: at most
		min(`page_size`, `limit`) messages taken from the offset, then
		bounded by `min_id`/`max_id` (see select_history; `literal`
		filters before taking). `chats` holds the channel plus
		forwarded-from chats in message order; `users` holds message authors.
		'''
		history = self.histories.get(channel_id, [])
		selected = select_history(
			history, offset_id=offset_id, min_id=min_id, max_id=max_id, offset_date=offset_date,
			count=min(page_size, limit) if limit else page_size, literal=literal,
			ident=lambda m: m['id'], date=lambda m: m['date']
		)

		chat_ids, user_ids = [], []
		if selected:
			chat_ids.append(channel_id)
		for m in selected:
			fwd = m.get('fwd_from')
			if fwd and fwd.get('from_id'):
				peer = fwd['from_id']
				cid = peer.get('channel_id', peer.get('chat_id'))
				if cid is not None and cid not in chat_ids:
					chat_ids.append(cid)
			author = m.get('from_id')
			if author and author['_'] == 'PeerUser' and author['user_id'] not in user_ids:
				user_ids.append(author['user_id'])

		return FakeTL({
			'_': 'messages.ChannelMessages',
			'pts': 1,
			'count': len(history),
			'messages': copy.deepcopy(selected),
			'topics': [],
			'chats': [self.chat(c) for c in chat_ids],
			'users': [copy.deepcopy(self.users[u]) for u in user_ids],
			'inexact': False,
			'offset_id_offset': None,
		})


class FakeTelegramClient:
	'''
	Records every call and serves FixtureWorld data.

	- `authorized`: initial authorization state.
	- `password`: when set, the account has two-step verification and a
	  correct code raises SessionPasswordNeededError.
	- History requests are answered as Telegram answers them: `limit`
	  messages from the offset, then bounded (FixtureWorld.page).
	- `literal_history`: when True, history requests select within
	  min_id/max_id/offset_date before taking `limit` (a literal range
	  answer, which Telegram does not give).
	- `honor_bounds`: when False, history requests ignore min_id, max_id,
	  and offset_date (a server that disregards a bound).
	- `account_id` / `account_phone`: the logged-in account `get_me`
	  returns (synthetic values).
	- `script(kind, *outcomes)`: per-call outcomes for `kind` (a method
	  name or a request type name such as 'GetHistoryRequest'). An outcome
	  is None (normal), an exception (raised), or an async callable
	  (awaited; its non-None result replaces the response).
	- `latency`: seconds each data request (`get_entity`, `__call__`) takes,
	  or a callable(kind, key) returning them. `dispatches` lists
	  (loop time, kind, key) per request; `active` / `peak_active` count
	  requests in flight.
	'''
	def __init__(
			self,
			world=None,
			*,
			authorized=True,
			password=None,
			code=FIXTURE_CODE,
			page_size=2,
			honor_bounds=True,
			literal_history=False,
			latency=0,
			account_id=FIXTURE_ACCOUNT,
			account_phone=None
		):
		self.world = world or FixtureWorld()
		self.authorized = authorized
		self.page_size = page_size
		self.honor_bounds = honor_bounds
		self.literal_history = literal_history
		self.latency = latency
		self.account_id = account_id
		self.account_phone = account_phone
		self.dispatches = []
		self.active = 0
		self.peak_active = 0
		self.flood_sleep_threshold = 60
		self._password = password
		self._code = code
		self._scripts = {}
		self.calls = []
		self.requests = []
		self.loop_ids = []
		self.connected = False
		self.connect_count = 0
		self.disconnect_count = 0

	def script(self, kind, *outcomes):
		self._scripts.setdefault(kind, []).extend(outcomes)
		return self

	async def _apply_script(self, kind):
		outcomes = self._scripts.get(kind)
		if not outcomes:
			return None
		outcome = outcomes.pop(0)
		if outcome is None:
			return None
		if isinstance(outcome, BaseException):
			raise outcome
		return await outcome()

	def _record(self, name, **details):
		self.calls.append((name, details))

	def call_names(self):
		return [name for name, _ in self.calls]

	@contextlib.asynccontextmanager
	async def _in_flight(self, kind, key):
		self.dispatches.append((asyncio.get_running_loop().time(), kind, key))
		self.active += 1
		self.peak_active = max(self.peak_active, self.active)
		try:
			delay = self.latency(kind, key) if callable(self.latency) else self.latency
			if delay:
				await asyncio.sleep(delay)
			yield
		finally:
			self.active -= 1

	# lifecycle
	async def connect(self):
		self.loop_ids.append(id(asyncio.get_running_loop()))
		self._record('connect')
		self.connect_count += 1
		await self._apply_script('connect')
		self.connected = True

	async def disconnect(self):
		self.loop_ids.append(id(asyncio.get_running_loop()))
		self._record('disconnect')
		self.disconnect_count += 1
		self.active_at_disconnect = self.active
		self.connected = False

	# auth
	async def is_user_authorized(self):
		self._record('is_user_authorized')
		await self._apply_script('is_user_authorized')
		return self.authorized

	async def log_out(self):
		'''
		Like Telethon: revoke the authorization, disconnect, and return
		True; a script result of False (via an async callable) reports
		an unconfirmed logout and leaves the client connected.
		'''
		self._record('log_out')
		result = await self._apply_script('log_out')
		if result is False:
			return False
		self.authorized = False
		await self.disconnect()
		return True

	async def get_me(self):
		'''
		The logged-in account as a User, or None when not authorized (as
		Telethon does).
		'''
		self._record('get_me')
		await self._apply_script('get_me')
		if not self.authorized:
			return None
		return FakeTL({
			'_': 'User', 'id': self.account_id, 'is_self': True, 'phone': self.account_phone
		})

	async def send_code_request(self, phone, *, force_sms=False):
		self._record(
			'send_code_request',
			phone=phone,
			flood_sleep_threshold=self.flood_sleep_threshold
		)
		await self._apply_script('send_code_request')
		return FakeTL({'_': 'auth.SentCode', 'phone_code_hash': 'fake-hash'})

	async def sign_in(
			self,
			phone=None,
			code=None,
			*,
			password=None,
			bot_token=None,
			phone_code_hash=None
		):
		if password is not None:
			matched = password == self._password
			self._record(
				'sign_in_password',
				password_matched=matched,
				flood_sleep_threshold=self.flood_sleep_threshold
			)
			await self._apply_script('sign_in_password')
			if not matched:
				raise errors.PasswordHashInvalidError(request=None)
			self.authorized = True
			return FakeTL({'_': 'User', 'id': 1, 'is_self': True})

		self._record(
			'sign_in_code',
			phone=phone,
			code=code,
			flood_sleep_threshold=self.flood_sleep_threshold
		)
		await self._apply_script('sign_in_code')
		if code != self._code:
			raise errors.PhoneCodeInvalidError(request=None)
		if self._password is not None:
			raise errors.SessionPasswordNeededError(request=None)
		self.authorized = True
		return FakeTL({'_': 'User', 'id': 1, 'is_self': True})

	# data
	async def get_entity(self, target):
		self._record('get_entity', target=target)
		async with self._in_flight('get_entity', target):
			replaced = await self._apply_script('get_entity')
			if replaced is not None:
				return replaced
			return self.world.entity(target)

	async def __call__(self, request, ordered=False):
		kind = type(request).__name__
		if kind == 'GetFullChannelRequest':
			details = {'channel': request.channel}
		elif kind == 'GetHistoryRequest':
			details = {
				'peer': request.peer,
				'offset_id': request.offset_id,
				'offset_date': request.offset_date,
				'add_offset': request.add_offset,
				'limit': request.limit,
				'max_id': request.max_id,
				'min_id': request.min_id,
				'hash': request.hash,
			}
		else:
			raise AssertionError(f'unexpected request type {kind}')

		self.requests.append({'type': kind, **details})
		self._record(kind, **details)
		key = request.channel if kind == 'GetFullChannelRequest' else request.peer
		async with self._in_flight(kind, key):
			replaced = await self._apply_script(kind)
			if replaced is not None:
				return replaced

			if kind == 'GetFullChannelRequest':
				return self.world.full_channel(request.channel)
			if not self.honor_bounds:
				return self.world.page(
					request.peer,
					offset_id=request.offset_id,
					limit=request.limit,
					page_size=self.page_size
				)
			return self.world.page(
				request.peer,
				offset_id=request.offset_id,
				min_id=request.min_id,
				max_id=request.max_id,
				offset_date=request.offset_date or None,
				limit=request.limit,
				page_size=self.page_size,
				literal=self.literal_history
			)


class ScriptedPrompt:
	'''
	Callable prompt that returns scripted answers in order. An answer that
	is an exception (instance or class) is raised instead. Records each
	prompt text and the SIGINT handler active during the call.
	'''
	def __init__(self, *answers):
		self.answers = list(answers)
		self.prompts = []
		self.sigint_handlers = []

	def __call__(self, prompt=''):
		self.prompts.append(prompt)
		self.sigint_handlers.append(signal.getsignal(signal.SIGINT))
		if not self.answers:
			raise AssertionError(f'unscripted prompt: {prompt!r}')
		answer = self.answers.pop(0)
		if isinstance(answer, BaseException) or (
			isinstance(answer, type) and issubclass(answer, BaseException)
		):
			raise answer
		return answer

	@property
	def count(self):
		return len(self.prompts)
