# -*- coding: utf-8 -*-
'''
Channel history: the HistoryWindow that selects the messages kept, and
paging through a channel's history within that window: newest first (the
default), or oldest first as an ID-range sweep with a resumable cursor.
'''

# import modules
from dataclasses import dataclass, field
from datetime import datetime, timezone

# import local submodules
from telegram_tracker.collector.outcomes import PaginationStalled


NEWEST_FIRST = 'newest_first'
OLDEST_FIRST = 'oldest_first'

# messages per history request (the server's maximum)
PAGE_LIMIT = 100


@dataclass(frozen=True)
class HistoryWindow:
	'''
	Which messages a history collection keeps. The default keeps all.

	min_id / max_id -> exclusive message-id bounds (0 = none)
	since -> keep messages dated at or after it (aware datetime)
	until -> keep messages dated before it (aware datetime)
	max_messages -> keep at most this many: the newest ones, or with
		OLDEST_FIRST the oldest ones
	order -> NEWEST_FIRST (paging down from the newest message) or
		OLDEST_FIRST (an ID-range sweep up from min_id; see sweep_history)

	The server receives min_id, max_id, and (first page only) until as
	offset_date; every bound is also applied to the returned messages.
	'''
	min_id: int = 0
	max_id: int = 0
	since: datetime | None = None
	until: datetime | None = None
	max_messages: int | None = None
	order: str = NEWEST_FIRST

	def __post_init__(self):
		if self.order not in (NEWEST_FIRST, OLDEST_FIRST):
			raise ValueError(f'order must be {NEWEST_FIRST!r} or {OLDEST_FIRST!r}, not {self.order!r}')

	@property
	def oldest_first(self):
		return self.order == OLDEST_FIRST

	@property
	def is_filtered(self):
		return self != HistoryWindow()

	def keeps(self, message):
		if message['id'] <= self.min_id:
			return False
		if self.max_id and message['id'] >= self.max_id:
			return False
		if self.since is None and self.until is None:
			return True

		date = message_date(message)
		if self.since is not None and date < self.since:
			return False
		return self.until is None or date < self.until

	def passed(self, page_messages):
		'''
		True when a page reached messages older than the window: the next
		page (lower ids) can hold nothing more. For `since` this assumes
		dates follow id order.
		'''
		if self.min_id and any(m['id'] <= self.min_id for m in page_messages):
			return True
		return self.since is not None and any(
			message_date(m) < self.since for m in page_messages
		)

	def page_limit(self, kept):
		if self.max_messages is None:
			return PAGE_LIMIT
		return min(PAGE_LIMIT, self.max_messages - kept)

	def describe(self):
		'''
		The active bounds, for the run header; '' when unfiltered.
		'''
		parts = []
		if self.min_id:
			parts.append(f'id > {self.min_id}')
		if self.max_id:
			parts.append(f'id < {self.max_id}')
		if self.since is not None:
			parts.append(f'date >= {self.since:%Y-%m-%d %H:%M:%S} UTC')
		if self.until is not None:
			parts.append(f'date < {self.until:%Y-%m-%d %H:%M:%S} UTC')
		if self.max_messages is not None:
			parts.append(f'{"oldest" if self.oldest_first else "newest"} {self.max_messages} messages')
		elif self.oldest_first:
			parts.append('oldest first')
		return ', '.join(parts)

	def as_record(self):
		'''
		The bounds as JSON values (dates in ISO 8601), for the sidecar;
		`order` only for an oldest-first window, so other records keep
		their shape.
		'''
		record = {
			'min_id': self.min_id,
			'max_id': self.max_id,
			'since': self.since.isoformat() if self.since else None,
			'until': self.until.isoformat() if self.until else None,
			'max_messages': self.max_messages
		}
		if self.oldest_first:
			record['order'] = OLDEST_FIRST
		return record


def message_date(message):
	'''
	A message's date as an aware datetime (UTC when the value is naive).
	'''
	date = message['date']
	if isinstance(date, str):
		date = datetime.fromisoformat(date)
	return date if date.tzinfo else date.replace(tzinfo=timezone.utc)


async def fetch_history(get_page, *, window, on_page, sweep=None):
	'''
	Page through a channel's history, newest first, 100 messages per
	request, until an empty page. `get_page(**arguments)` performs one
	GetHistoryRequest. Returns the first page's payload with messages,
	chats, and users from later pages appended (deduplicated by id).

	An OLDEST_FIRST window is collected by sweep_history instead, keeping
	its progress in `sweep` (a Sweep; a new one when None).

	`window` selects the messages kept. Pagination stops early once the
	cap is reached (no further request) or a page reaches below `since` /
	`min_id`. Pages are requested and their chats counted whole, so the
	boundary page's chats and users may belong to trimmed messages.

	`on_page(chats)` is awaited for every non-empty page after the first;
	the first page's chats are stored but not counted.
	Raises PaginationStalled if the offset stops decreasing.
	'''
	if window.oldest_first:
		return await sweep_history(
			get_page, window=window, on_page=on_page, sweep=sweep or Sweep(cursor=window.min_id)
		)
	posts = await get_page(
		min_id=window.min_id,
		max_id=window.max_id,
		offset_date=window.until or 0,
		limit=window.page_limit(0)
	)
	data = posts.to_dict()
	page_messages = data['messages']
	if not page_messages:
		return data

	seen = {
		key: {i['id'] for i in data[key]}
		for key in ('messages', 'chats', 'users')
	}
	data['messages'] = [m for m in page_messages if window.keeps(m)]
	if window.max_messages is not None:
		del data['messages'][window.max_messages:]
	offset_id = min(seen['messages'])

	while True:
		if window.passed(page_messages) or (
				window.max_messages is not None
				and len(data['messages']) >= window.max_messages):
			return data

		posts = await get_page(
			min_id=window.min_id,
			offset_id=offset_id,
			max_id=window.max_id,
			limit=window.page_limit(len(data['messages']))
		)
		page = posts.to_dict()
		page_messages = page['messages']
		if not page_messages:
			return data

		await on_page(page['chats'])

		for key in ('chats', 'users'):
			for item in page[key]:
				if item['id'] not in seen[key]:
					seen[key].add(item['id'])
					data[key].append(item)

		for item in page_messages:
			if item['id'] in seen['messages']:
				continue
			seen['messages'].add(item['id'])
			if window.keeps(item) and (
					window.max_messages is None
					or len(data['messages']) < window.max_messages):
				data['messages'].append(item)

		next_offset = min(i['id'] for i in page_messages)
		if next_offset >= offset_id:
			raise PaginationStalled(
				f'history offset did not advance below message {offset_id}'
			)
		offset_id = next_offset


@dataclass
class Sweep:
	'''
	The progress of one oldest-first sweep, current after every completed
	range, so a run that stops can commit exactly what it covered.

	cursor -> every message of the window with an ID up to `cursor` is in
		`messages`; the next run's safe min_id. Never above top_id.
	top_id -> the window's newest ID when the sweep read it (None until
		then); messages posted later are left for the next run
	capped -> the window's max_messages ended the sweep below top_id
	pages -> ranges completed
	'''
	cursor: int
	top_id: int | None = None
	capped: bool = False
	pages: int = 0
	payload: dict = field(default_factory=lambda: {'_': 'messages.ChannelMessages'})
	messages: dict = field(default_factory=dict)
	chats: dict = field(default_factory=dict)
	users: dict = field(default_factory=dict)

	def record(self):
		'''
		The sweep's keys for the target's collection-status.json entry.
		'''
		return {'cursor': self.cursor, 'top_id': self.top_id, 'capped': self.capped, 'pages': self.pages}

	def add(self, page, lower, hi, window):
		'''
		Keep the page's messages the window keeps with IDs in (lower, hi]
		(a server that ignores the bounds cannot push one past the range),
		and its chats and users; returns the number of messages kept.
		'''
		added = 0
		for message in page['messages']:
			if lower < message['id'] <= hi and message['id'] not in self.messages and window.keeps(message):
				self.messages[message['id']] = message
				added += 1
		for key, kept in (('chats', self.chats), ('users', self.users)):
			for item in page[key]:
				kept.setdefault(item['id'], item)
		return added

	def history(self):
		'''
		The kept messages, newest first as in a newest-first history, with
		their chats and users, in the shape of a history response.
		'''
		data = dict(self.payload)
		data['messages'] = [self.messages[i] for i in sorted(self.messages, reverse=True)]
		data['chats'] = list(self.chats.values())
		data['users'] = list(self.users.values())
		return data


async def sweep_history(get_page, *, window, on_page, sweep):
	'''
	Collect an OLDEST_FIRST window as an ID-range sweep, with only the
	min_id, max_id, offset_date and limit parameters:

	1. Lower bound: window.min_id; with `since`, one request (offset_date
	   = since, limit 1) finds the newest message before `since`, and the
	   lower bound becomes the larger of the two IDs.
	2. Top: one request (limit 1, with `until` as offset_date and max_id)
	   gives top_id; none means top_id = lower bound.
	3. Ranges, up from the lower bound while it is below top_id and the
	   cap allows: width w = min(100, cap left), hi = min(lower + w,
	   top_id), one request for min_id = lower, max_id = hi + 1, limit w.
	   The range's kept messages are added, and cursor = lower = hi.

	A range holds at most w IDs, so it never keeps more than the cap
	allows, and no request is made once the cap is reached. The lower
	bound grows with every range, so the sweep cannot stall. This relies
	on the server returning every message of a range (up to `limit`).
	`on_page(chats)` is awaited for every range that returned messages,
	before they are added. Returns sweep.history().
	'''
	lower = window.min_id
	if window.since is not None:
		anchor = (await get_page(
			min_id=window.min_id, max_id=window.max_id, offset_date=window.since, limit=1
		)).to_dict()
		before = [
			m['id'] for m in anchor['messages']
			if m['id'] > lower and (not window.max_id or m['id'] < window.max_id)
			and message_date(m) < window.since
		]
		if before:
			lower = sweep.cursor = max(before)

	top = (await get_page(
		min_id=lower, max_id=window.max_id, offset_date=window.until or 0, limit=1
	)).to_dict()
	sweep.payload = {k: v for k, v in top.items() if k not in ('messages', 'chats', 'users')}
	ids = [
		m['id'] for m in top['messages']
		if m['id'] > lower and (not window.max_id or m['id'] < window.max_id)
		and (window.until is None or message_date(m) < window.until)
	]
	sweep.top_id = max(ids) if ids else lower

	kept = 0
	while lower < sweep.top_id:
		width = PAGE_LIMIT if window.max_messages is None else min(PAGE_LIMIT, window.max_messages - kept)
		if width <= 0:
			sweep.capped = True
			break
		hi = min(lower + width, sweep.top_id)
		page = (await get_page(min_id=lower, max_id=hi + 1, limit=width)).to_dict()
		if page['messages']:
			await on_page(page['chats'])
		kept += sweep.add(page, lower, hi, window)
		lower = sweep.cursor = hi
		sweep.pages += 1
	return sweep.history()
