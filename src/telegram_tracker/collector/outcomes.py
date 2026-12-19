# -*- coding: utf-8 -*-
'''
Run records: collection parameters, per-target and run-ending errors,
CollectionSummary, and the stop reason recorded for a run that ends early.

Every failed target and every early stop also gets a stable code, written
next to its text in collection-status.json: `reason_code` for a target,
`stop_code` for the run. The texts may change between releases; the codes
change only with the documented interface (docs/library.md).
'''

# import modules
import asyncio

from dataclasses import dataclass, field

# import local submodules
# the run-ending session outcome lives with the request policy, which the
# media downloads use too; it is part of this module's interface
from telegram_tracker.request_policy import DEADLINE, REQUEST_LIMIT, SESSION_ERRORS, AccountStopped, \
	LimitReached, RequestFailed, SessionRejected, session_rejected  # noqa: F401
from telegram_tracker.storage.histories import ReplaceNotConfirmed
from telegram_tracker.storage.provenance import HistoryRefused
from telegram_tracker.storage.records import HistoryUnreadable, StorageError


# reason_code of a failed target
NOT_FOUND = 'not_found'
PAGINATION_STALLED = 'pagination_stalled'
HISTORY_UNREADABLE = 'history_unreadable'
HISTORY_REFUSED = 'history_refused'
REPLACE_NOT_CONFIRMED = 'replace_not_confirmed'
REQUEST_FAILED = 'request_failed'
STORAGE_ERROR = 'storage_error'

REASON_CODES = (
	NOT_FOUND, PAGINATION_STALLED, HISTORY_UNREADABLE, HISTORY_REFUSED, REPLACE_NOT_CONFIRMED,
	REQUEST_FAILED, STORAGE_ERROR
)

# stop_code of a run that ended early (None when it did not); a target the
# stop left unfinished (`cancelled`) carries the same code as its reason_code
CANCELLED = 'cancelled'
FLOOD_WAIT = 'flood_wait'
SESSION_REJECTED = 'session_rejected'
ERROR = 'error'
# REQUEST_LIMIT and DEADLINE come from the request policy, which enforces them

STOP_CODES = (CANCELLED, FLOOD_WAIT, SESSION_REJECTED, REQUEST_LIMIT, DEADLINE, STORAGE_ERROR, ERROR)

# the stops that end a run as planned: the summary is returned, not raised
PLANNED_STOPS = (AccountStopped, SessionRejected, LimitReached)


def _status_fields(writer):
	'''
	The writer's sidecar keys; none for a writer without status_fields.
	'''
	fields = getattr(writer, 'status_fields', None)
	return fields() if fields is not None else {}


def run_parameters(metadata_only, window, update, controls=None):
	'''
	The run's collection parameters for the sidecar (no credentials).
	'''
	if metadata_only:
		mode = 'metadata_only'
	elif update:
		mode = 'update'
	elif window.is_filtered:
		mode = 'window'
	else:
		mode = 'full'

	parameters = {
		'mode': mode,
		'metadata_only': metadata_only,
		'window': window.as_record() if mode == 'window' else None,
		'window_description': window.describe() if mode == 'window' else None
	}
	parameters.update(controls or {})
	return parameters


class PaginationStalled(Exception):
	'''
	History pagination stopped making progress (offset did not decrease).
	'''


class TargetUnavailable(Exception):
	'''
	A requested target does not exist or is not accessible.
	'''


class DuplicateTarget(Exception):
	'''
	A target resolved to the same channel as an earlier target.
	'''
	def __init__(self, alias_of):
		super().__init__(alias_of)
		self.alias_of = alias_of


# a subclass comes before its base: ReplaceNotConfirmed is a HistoryRefused
TARGET_FAILURES = (
	(TargetUnavailable, NOT_FOUND),
	(PaginationStalled, PAGINATION_STALLED),
	(HistoryUnreadable, HISTORY_UNREADABLE),
	(ReplaceNotConfirmed, REPLACE_NOT_CONFIRMED),
	(HistoryRefused, HISTORY_REFUSED),
	(RequestFailed, REQUEST_FAILED),
	(StorageError, STORAGE_ERROR)
)


def reason_code_for(exc):
	'''
	The reason_code of an exception that failed one target. Raises
	TypeError for any other exception.
	'''
	for kind, code in TARGET_FAILURES:
		if isinstance(exc, kind):
			return code
	raise TypeError(f'{type(exc).__name__} does not fail a single target')


@dataclass
class CollectionSummary:
	'''
	Outcome of one run. `failed` holds (target, reason) pairs; `cancelled`
	lists targets not finished when the run stopped; `collected_in_full`
	lists --update targets that had no saved history; `saved_messages`
	holds (target, history message count, messages added by --update or
	None) for each succeeded target with messages. `profile` is the
	run's RunProfile (None when the caller gave none); `takeovers` holds
	(target, previous profile name or None) for histories this run
	replaced although they belonged to another profile. `media` is the
	sidecar's media block of a run with media downloads, else None.
	`state` is the run's final state (complete, partial, or interrupted)
	and `stop_code` the code of `stop_reason` (see run_stop). `partial`
	lists the oldest-first targets a planned stop interrupted, saved with
	what they covered up to their cursor; `capped` the succeeded
	oldest-first targets whose max_messages ended the sweep below top_id.
	'''
	requested: list
	output_folder: str
	succeeded: list = field(default_factory=list)
	failed: list = field(default_factory=list)
	cancelled: list = field(default_factory=list)
	duplicates: list = field(default_factory=list)
	collected_in_full: list = field(default_factory=list)
	saved_messages: list = field(default_factory=list)
	stale_histories: list = field(default_factory=list)
	stop_reason: str | None = None
	concurrency: int = 1
	requests: dict = field(default_factory=dict)
	peak_in_flight: int = 0
	peak_queued_results: int = 0
	profile: object = None
	takeovers: list = field(default_factory=list)
	media: dict | None = None
	state: str | None = None
	stop_code: str | None = None
	partial: list = field(default_factory=list)
	capped: list = field(default_factory=list)


def run_stop(exc):
	'''
	(stop_reason, stop_code) of the exception that ended a run.
	'''
	if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
		return 'cancelled', CANCELLED
	if isinstance(exc, AccountStopped):
		return f'account stopped: {exc}', FLOOD_WAIT
	if isinstance(exc, SessionRejected):
		return f'session rejected: {exc}', SESSION_REJECTED
	if isinstance(exc, LimitReached):
		return f'limit reached: {exc}', exc.code
	if isinstance(exc, StorageError):
		return f'storage error: {exc}', STORAGE_ERROR
	return f'{type(exc).__name__}: {exc}', ERROR


def stop_reason_for(exc):
	return run_stop(exc)[0]
