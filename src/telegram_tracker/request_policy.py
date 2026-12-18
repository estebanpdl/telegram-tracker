# -*- coding: utf-8 -*-
'''
One request policy per collection run: channel collection RPCs (entity
resolution, channel and enrichment full-channel requests, history pages)
are admitted through `RequestPolicy.call`. Login and the account check
precede this policy.

- At most `concurrency` RPCs are in flight (semaphore). No permit is held
  while a call sleeps for spacing, a flood cooldown, or a retry backoff.
- Admissions are at least `interval` seconds apart across the account.
- A flood wait from the server pauses every admission until
  max(current deadline, now + seconds). The call is retried after it when
  the wait is within `max_flood_wait` and retries remain; otherwise the
  account stops: every later admission raises AccountStopped.
- Transient failures (server errors, timeouts, dropped connections) are
  retried with exponential backoff (1, 2, 4 ... s, capped at 30). Retries
  are shared by flood and transient failures: `max_retries` additional
  attempts per logical RPC. Any other error is raised at once.
- Each attempt has a `timeout` (60 s), counted as a transient failure.
- Statistics per method class: requests (attempts sent), retries, flood
  waits, and flood-wait seconds.
- Optional CollectionLimits: at most `max_requests` attempts are admitted,
  and none at or after `deadline` seconds from the run's start. Both are
  checked in the final re-check below, holding the permit just before
  dispatch, where admitted attempts are counted, so a slot reserved
  earlier cannot slip past either. Nothing sleeps past the deadline: a
  reserved slot, a flood cooldown or a retry backoff that would end at or
  after it stops the run at once, and each attempt's timeout is clamped
  to the time left. Reaching a limit raises LimitReached; like an account
  stop, every later admission raises it too.

The clock and sleep are injectable (defaults: the running loop's
monotonic time and asyncio.sleep). A call reserves the next admission
slot without awaiting between reading and advancing it, which on one
event loop is the reservation lock, so slots go out in call order. After
sleeping to its slot and acquiring a permit, the call re-checks the
cooldown and the spacing from the last dispatch just before sending, so
a slot reserved earlier cannot bypass a later flood wait; a failed
re-check reserves a new slot.
'''

# import modules
import asyncio
import math

from dataclasses import asdict, dataclass

from telethon import errors


DEFAULT_TIMEOUT = 60
BACKOFF_CAP = 30

TRANSIENT_ERRORS = (
	errors.ServerError,
	errors.TimedOutError,
	ConnectionError,
	TimeoutError
)


# LimitReached codes
REQUEST_LIMIT = 'request_limit'
DEADLINE = 'deadline'

# AccountStopped causes
OVER_MAX_FLOOD_WAIT = 'over_max_flood_wait'
RETRIES_EXHAUSTED = 'retries_exhausted'
PAST_DEADLINE = 'past_deadline'

# flood waits recorded in detail per run; later ones are only counted
FLOOD_EVENTS_LIMIT = 50


@dataclass(frozen=True)
class CollectionLimits:
	'''
	Hard bounds of one run, checked before every policy attempt.

	max_requests -> policy attempts admitted at most (None: no limit)
	deadline -> seconds from the start of the run after which nothing is
		admitted (None: no deadline)
	'''
	max_requests: int | None = None
	deadline: float | None = None

	def __post_init__(self):
		value = self.max_requests
		if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
			raise ValueError(f'max_requests must be a positive integer or None, not {value!r}')
		value = self.deadline
		if value is not None and (
				isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < math.inf):
			raise ValueError(f'deadline must be a positive number of seconds or None, not {value!r}')


class AccountStopped(Exception):
	'''
	The server asked for a longer wait than allowed, flood retries ran
	out, or the wait would end past the run's deadline. Ends the run;
	`seconds` is the server's last requested wait and `cause` one of
	OVER_MAX_FLOOD_WAIT, RETRIES_EXHAUSTED, PAST_DEADLINE.
	'''
	def __init__(self, message, *, seconds, method_class, cause=None):
		super().__init__(message)
		self.seconds = seconds
		self.method_class = method_class
		self.cause = cause


class LimitReached(Exception):
	'''
	The run's request limit or deadline was reached: a planned stop that
	ends the run. `code` is REQUEST_LIMIT or DEADLINE.
	'''
	def __init__(self, code, message):
		super().__init__(message)
		self.code = code


class RequestFailed(Exception):
	'''
	A transient failure persisted after every allowed retry. Fails the
	channel that made the request.
	'''


class SessionRejected(Exception):
	'''
	Telegram refused the session's authorization (one of SESSION_ERRORS,
	which the policy raises at once). Ends the run.
	'''


# authorization/session errors that end the run
SESSION_ERRORS = (errors.UnauthorizedError, errors.AuthKeyError)


def session_rejected(exc):
	'''
	The SessionRejected that ends the run for one of SESSION_ERRORS.
	'''
	return SessionRejected(f'Telegram rejected the session ({type(exc).__name__}); log in again')


def flood_seconds(exc):
	'''
	The server's requested wait for a flood error, else None.
	'''
	if isinstance(exc, errors.FloodError) and hasattr(exc, 'seconds'):
		return int(exc.seconds)
	return None


@dataclass
class MethodStats:
	requests: int = 0
	retries: int = 0
	flood_waits: int = 0
	flood_wait_seconds: int = 0


class RequestPolicy:
	def __init__(
			self,
			*,
			concurrency=1,
			interval=0.25,
			max_flood_wait=60,
			max_retries=3,
			timeout=DEFAULT_TIMEOUT,
			clock=None,
			sleep=None,
			limits=None,
			started=None
		):
		'''
		limits -> CollectionLimits, or None for an unbounded run
		started -> the run's start on the policy clock, from which the
			deadline and the evidence times count (default: the first
			admission)
		'''
		self.concurrency = concurrency
		self.interval = interval
		self.max_flood_wait = max_flood_wait
		self.max_retries = max_retries
		self.timeout = timeout
		self.limits = limits
		self._clock = clock
		self._sleep = sleep or asyncio.sleep
		self._started = started
		self._semaphore = asyncio.Semaphore(concurrency)
		self._next_slot = -math.inf
		self._last_dispatch = -math.inf
		self._cooldown_until = -math.inf
		self.stopped = None
		self.stats = {}
		self.active = 0
		self.peak_active = 0
		self.requests_used = 0
		self.flood_events = []
		self.flood_events_dropped = 0

	def now(self):
		if self._clock is None:
			return asyncio.get_running_loop().time()
		return self._clock()

	def _origin(self):
		if self._started is None:
			self._started = self.now()
		return self._started

	def deadline_at(self):
		'''
		The deadline on the policy clock; infinity when there is none.
		'''
		if self.limits is None or self.limits.deadline is None:
			return math.inf
		return self._origin() + self.limits.deadline

	def elapsed(self):
		return round(self.now() - self._origin(), 3)

	def limits_record(self):
		'''
		The limits and their use, for collection-status.json.
		'''
		limits = self.limits or CollectionLimits()
		return {
			'max_requests': limits.max_requests,
			'requests_used': self.requests_used,
			'deadline_seconds': limits.deadline,
			'elapsed_seconds': self.elapsed()
		}

	@property
	def cooldown_until(self):
		return self._cooldown_until

	def stats_record(self):
		'''
		Per-class statistics as plain dicts, classes in first-use order.
		'''
		return {name: asdict(stats) for name, stats in self.stats.items()}

	def stop(self, exc):
		if self.stopped is None:
			self.stopped = exc

	def _raise_if_stopped(self):
		if self.stopped is not None:
			raise self.stopped

	def _limit_reached(self, code):
		'''
		Stop the run for a limit (later admissions raise the same stop)
		and raise the stop.
		'''
		if code == REQUEST_LIMIT:
			message = f'the request limit of {self.limits.max_requests} attempt(s) was reached'
		else:
			message = f'the deadline of {self.limits.deadline:g} s was reached'
		self.stop(LimitReached(code, message))
		raise self.stopped

	def _check_limits(self, now):
		if self.limits is None:
			return
		if self.limits.max_requests is not None and self.requests_used >= self.limits.max_requests:
			self._limit_reached(REQUEST_LIMIT)
		if now >= self.deadline_at():
			self._limit_reached(DEADLINE)

	def _flood_event(self, method_class, seconds, now, action):
		if len(self.flood_events) < FLOOD_EVENTS_LIMIT:
			self.flood_events.append({
				'method_class': method_class,
				'seconds': seconds,
				'at_seconds': round(now - self._origin(), 3),
				'action': action
			})
		else:
			self.flood_events_dropped += 1

	async def _admit(self):
		'''
		Reserve the next admission slot (first come, first served), sleep
		until it without a permit, then take a permit and re-check the
		cooldown and the spacing from the last dispatch, and then the
		limits. A failed cooldown or spacing re-check reserves a new slot.
		Returns holding the permit, with the attempt counted.
		'''
		while True:
			self._raise_if_stopped()
			now = self.now()
			slot = max(now, self._next_slot, self._cooldown_until)
			if slot >= self.deadline_at():
				# never sleep to a slot nothing may be admitted at
				self._limit_reached(DEADLINE)
			self._next_slot = slot + self.interval
			if slot > now:
				await self._sleep(slot - now)

			await self._semaphore.acquire()
			try:
				self._raise_if_stopped()
				now = self.now()
				ready = now >= self._cooldown_until and now >= self._last_dispatch + self.interval
				if ready:
					self._check_limits(now)
			except BaseException:
				self._semaphore.release()
				raise

			if ready:
				self._last_dispatch = now
				self.requests_used += 1
				return
			self._semaphore.release()

	async def call(self, method_class, request):
		'''
		Run `request()` (a coroutine function performing one RPC) under the
		policy and return its result.
		'''
		stats = self.stats.setdefault(method_class, MethodStats())
		attempt = 0
		while True:
			await self._admit()
			stats.requests += 1
			self.active += 1
			self.peak_active = max(self.peak_active, self.active)
			# admitted before the deadline, so the time left is positive
			timeout = min(self.timeout, self.deadline_at() - self.now())
			try:
				return await asyncio.wait_for(request(), timeout)
			except Exception as exc:
				error = exc
			finally:
				self.active -= 1
				self._semaphore.release()

			seconds = flood_seconds(error)
			if seconds is not None:
				stats.flood_waits += 1
				stats.flood_wait_seconds += seconds
				now = self.now()
				if seconds > self.max_flood_wait:
					cause, reason = OVER_MAX_FLOOD_WAIT, f'exceeds --max-flood-wait {self.max_flood_wait}'
				elif attempt >= self.max_retries:
					cause, reason = RETRIES_EXHAUSTED, f'after {attempt} retries (--max-retries {self.max_retries})'
				elif now + seconds >= self.deadline_at():
					cause, reason = PAST_DEADLINE, 'which ends past the run deadline'
				else:
					cause = None
				self._flood_event(method_class, seconds, now, 'waited' if cause is None else 'stopped')
				if cause is not None:
					self.stop(AccountStopped(
						f'Telegram asked to wait {seconds} s before more {method_class} '
						f'requests, {reason}; collection stopped for this account',
						seconds=seconds,
						method_class=method_class,
						cause=cause
					))
					raise self.stopped from None

				self._cooldown_until = max(self._cooldown_until, now + seconds)
				attempt += 1
				stats.retries += 1
				continue

			if isinstance(error, TRANSIENT_ERRORS):
				if self.now() >= self.deadline_at():
					# the clamped timeout, or a failure at the deadline: no
					# retry could be admitted
					self._limit_reached(DEADLINE)
				if attempt >= self.max_retries:
					raise RequestFailed(
						f'{method_class} request failed after {attempt + 1} attempt(s): '
						f'{type(error).__name__}'
					) from error
				delay = min(BACKOFF_CAP, 2 ** attempt)
				if self.now() + delay >= self.deadline_at():
					self._limit_reached(DEADLINE)
				attempt += 1
				stats.retries += 1
				await self._sleep(delay)
				continue

			raise error
