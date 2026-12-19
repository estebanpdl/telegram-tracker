# -*- coding: utf-8 -*-
'''
The supported interface for running collections from Python, without a
terminal. Everything listed in `__all__` follows semantic versioning; any
other module of the package is internal and may change in any release.
docs/library.md describes the interface and the output contract (files,
collection-status.json keys, states, and codes).

Importing this module is inert (no event loop, config reads, connections,
or writes) and loads neither the builders nor the plotting libraries.
'''

# import local submodules
from telegram_tracker.api import create_client
from telegram_tracker.collector.history import NEWEST_FIRST, OLDEST_FIRST, HistoryWindow
from telegram_tracker.collector.outcomes import CANCELLED, DEADLINE, ERROR, FLOOD_WAIT, HISTORY_REFUSED, \
	HISTORY_UNREADABLE, NOT_FOUND, PAGINATION_STALLED, REASON_CODES, REPLACE_NOT_CONFIRMED, \
	REQUEST_FAILED, REQUEST_LIMIT, SESSION_ERRORS, SESSION_REJECTED, STOP_CODES, STORAGE_ERROR, \
	CollectionSummary
from telegram_tracker.collector.run import run_collection
from telegram_tracker.request_policy import CollectionLimits
from telegram_tracker.credentials.home import HomeError, session_file
from telegram_tracker.credentials.lease import Lease, LeaseError, LeaseHeld
from telegram_tracker.media.limits import MediaLimits
from telegram_tracker.media.selection import MediaSelection
from telegram_tracker.storage.destination import StorageChoiceRefused, select_destination
from telegram_tracker.storage.manifest import FILES
from telegram_tracker.storage.records import OutputLocked, StorageError
from telegram_tracker.storage.sqlite.connection import app_version
from telegram_tracker.targets import normalize_target


__all__ = [
	'collect',
	'CollectionSummary',
	'HistoryWindow',
	'NEWEST_FIRST',
	'OLDEST_FIRST',
	'CollectionLimits',
	'normalize_target',
	'session_file',
	'HomeError',
	'SessionLease',
	'LeaseError',
	'LeaseHeld',
	'create_client',
	'SESSION_ERRORS',
	'MediaSelection',
	'MediaLimits',
	'OutputLocked',
	'StorageError',
	'REASON_CODES',
	'NOT_FOUND',
	'PAGINATION_STALLED',
	'HISTORY_UNREADABLE',
	'HISTORY_REFUSED',
	'REPLACE_NOT_CONFIRMED',
	'REQUEST_FAILED',
	'STORAGE_ERROR',
	'STOP_CODES',
	'CANCELLED',
	'FLOOD_WAIT',
	'SESSION_REJECTED',
	'REQUEST_LIMIT',
	'DEADLINE',
	'ERROR',
	'version',
]


class SessionLease(Lease):
	'''
	The lease the command line holds on a session file while it uses it:
	`<session>.lock`, created exclusively. `path` is canonicalized with
	session_file, so aliases of one session share one lease (HomeError
	for an unusable path). Entering raises LeaseHeld while another process
	holds it, or a crashed one left it behind (it is never removed
	automatically), and LeaseError when it cannot be created.
	'''
	def __init__(self, path):
		super().__init__(session_file(path), 'The session')


def version():
	'''
	The installed telegram-tracker version, or 'unknown' when the package
	is not installed.
	'''
	return app_version()


def check_targets(targets):
	'''
	Raise ValueError unless every target is in canonical form (see
	normalize_target) and none repeats another, ignoring case.
	'''
	seen = set()
	for target in targets:
		if not isinstance(target, str) or normalize_target(target) != target:
			raise ValueError(f'target {target!r} is not in canonical form (see normalize_target)')
		if target.lower() in seen:
			raise ValueError(f'target {target!r} is given twice')
		seen.add(target.lower())


async def collect(
		targets,
		output_folder,
		*,
		client_factory,
		authorize,
		window=None,
		metadata_only=False,
		media=None,
		limits=None,
		enrich=True,
		concurrency=1,
		request_interval=0.25,
		max_flood_wait=60,
		max_retries=3
	):
	'''
	Collect `targets` into `output_folder` with one client, as the
	command line does with file storage, and return the CollectionSummary.

	targets -> canonical targets (normalize_target), none repeated
	client_factory -> zero-argument callable returning an unconnected
		client (for example around create_client); called inside the
		running loop, after the checks below
	authorize -> coroutine function awaited once with the connected
		client, before any channel request; it must raise to refuse a
		session that is not logged in (the library never logs in)
	window -> HistoryWindow (default: the whole history); with order
		OLDEST_FIRST each target records a resumable cursor, and a
		planned stop saves what it covered as a `partial` target
	metadata_only / media -> as `collect
		--limit-download-to-channel-metadata` and `--include-media`
		(media: a MediaSelection)
	limits -> CollectionLimits: a hard request limit and a deadline,
		checked before every collector attempt (connecting, authorize and
		disconnecting are outside them); reaching either stops the run
		(stop_code request_limit or deadline). Not with media.
	enrich -> False: discovered chats are not enriched (no request for
		them); they are reported as skipped metadata
	concurrency / request_interval / max_flood_wait / max_retries -> the
		request controls of the command line (--concurrency defaults to 1
		here, as for a single channel)

	Each target's history is replaced, as a full or window run of the
	command line does with --yes. The caller holds the session lease
	(SessionLease) around the call. Before the client is created, raises
	ValueError for unusable targets or options, StorageError when the
	folder holds database storage, and OutputLocked while another
	collection holds the folder. An output folder that cannot be created
	raises StorageError after authorization, before any channel request.
	Once collecting, failures and stops are recorded (see
	CollectionSummary.state and stop_code) rather than raised, except
	cancellation, storage errors, and unexpected errors, which are
	raised after the folder is finalized.
	'''
	targets = list(targets)
	check_targets(targets)
	try:
		destination = select_destination(output_folder, FILES)
	except StorageChoiceRefused as exc:
		raise StorageError(
			f'{output_folder} holds {exc.recorded} storage; this interface writes files only'
		) from None
	return await run_collection(
		targets,
		output_folder,
		client_factory=client_factory,
		authorize=authorize,
		metadata_only=metadata_only,
		window=window,
		concurrency=concurrency,
		request_interval=request_interval,
		max_flood_wait=max_flood_wait,
		max_retries=max_retries,
		writer_factory=destination.open_writer,
		media=media,
		limits=limits,
		enrich=enrich
	)
