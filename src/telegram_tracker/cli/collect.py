# -*- coding: utf-8 -*-
'''
`collect`: validation of the history window, --update, and request
controls, then one collection run and its summary. Telethon, the
collector, and credentials are loaded only after the arguments are valid.
A window run that replaces saved histories asks first, before
credentials are read (confirm_replaced_histories). The profile, session,
and app credentials are resolved as for `auth`
(see telegram_tracker.credentials), and the session lease is held from
before the client exists until the run ends. After login, one get_me
request identifies the account; the account lease is then held until the
run ends, allowing one collection per verified account within one
application home.
'''

# import modules
import functools
import os
import sqlite3
import sys
import time
import warnings

# import local submodules
from telegram_tracker.cli.auth import confirm
from telegram_tracker.cli.builders import missing_dependency
from telegram_tracker.cli.profile_checks import account_check
from telegram_tracker.cli.parsers import COLLECT, DEFAULT_OUTPUT, invocation
from telegram_tracker.cli.prompts import interactive
from telegram_tracker.cli.run_setup import app_client, prepare_session, select_run_session
from telegram_tracker.cli.targets import read_targets
from telegram_tracker.credentials import accounts
from telegram_tracker.credentials import home as homes
from telegram_tracker.credentials import sources
from telegram_tracker.credentials.lease import Lease, LeaseError
from telegram_tracker.local_errors import client_failure
from telegram_tracker.utils import data_folder_from


# names listed by the replaced-history warning and the summary before "and N more"
WARN_LIST_LIMIT = 10

# Default channel workers for --batch-file; a single channel runs at 1
BATCH_CONCURRENCY = 3

# how an oldest-first channel is collected further (each run replaces its file)
RESUME_HINT = (
	'continue with --oldest-first --min-id CURSOR, the cursor in collection-status.json, '
	'and a new --output'
)


def window_bounds(args, parser):
	'''
	History window values from parsed arguments, validated. Returns a
	dict of HistoryWindow fields that differ from the default.
	'''
	bounds = {
		'min_id': args.get('min_id') or 0,
		'max_id': args.get('max_id') or 0,
		'since': args.get('since'),
		'until': args.get('until'),
		'max_messages': args.get('max_messages')
	}
	bounds = {k: v for k, v in bounds.items() if v}

	if 'max_id' in bounds and bounds['max_id'] <= bounds.get('min_id', 0) + 1:
		parser.error(
			f'--max-id {bounds["max_id"]} leaves no ids above --min-id '
			f'{bounds.get("min_id", 0)} (both bounds are exclusive)'
		)
	if 'since' in bounds and 'until' in bounds and bounds['since'] >= bounds['until']:
		parser.error('--since must be earlier than --until')

	return bounds


BOUNDED_OPTIONS = (
	('max_requests', '--max-requests'),
	('deadline', '--deadline'),
	('oldest_first', '--oldest-first'),
	('no_enrichment', '--no-enrichment')
)


def bounded_options(args, parser, *, update, metadata_only, include_media):
	'''
	The bounded-collection options given ({dest: value}; empty when none,
	so such a run is unchanged), checked against --update, metadata only
	and media; the storage check follows once the folder's mode is known.
	'''
	given = {dest: args[dest] for dest, _ in BOUNDED_OPTIONS if args.get(dest)}
	flags = {dest: flag for dest, flag in BOUNDED_OPTIONS}
	limits = [flags[d] for d in ('max_requests', 'deadline') if d in given]
	if update and (limits or 'oldest_first' in given):
		parser.error(
			f'--update cannot be combined with {" or ".join(limits + (["--oldest-first"] if "oldest_first" in given else []))}: '
			'it collects from each saved history instead of a bounded window'
		)
	if metadata_only and 'oldest_first' in given:
		parser.error('--oldest-first needs message collection; remove --limit-download-to-channel-metadata')
	if include_media and limits:
		parser.error(f'{" and ".join(limits)} cannot be combined with --include-media')
	return given


def bounded_flags(given):
	return ', '.join(flag for dest, flag in BOUNDED_OPTIONS if dest in given)


def confirm_replaced_histories(existing, output_folder, *, legacy, assume_yes):
	'''
	Before a filtered run, before credentials: name the channels whose
	saved history the selection replaces (stderr), then ask to continue.
	--yes skips the question; input that is not a terminal is refused
	without it. The legacy form only warns: its arguments cannot take
	--yes. Returns None to go on, or the exit code of a run that stops
	here.
	'''
	if not existing:
		return None

	print(
		f'> Warning: this filtered run replaces the saved messages of '
		f'{len(existing)} channel(s) in {output_folder}: {list_names(existing)}. '
		'Use a fresh --output to keep them.',
		file=sys.stderr
	)
	if legacy or assume_yes:
		return None
	if not interactive():
		print(
			'> Not replaced: input is not a terminal, so the replacement cannot be '
			'confirmed. Pass --yes to replace them, or choose a fresh --output.',
			file=sys.stderr
		)
		return 2
	if not confirm('Continue?'):
		print('> Nothing collected; the saved histories are unchanged.', file=sys.stderr)
		return 1
	return None


def run_collect(args, parser, *, legacy, client_factory=None, authorize=None):
	'''
	Validate, then run one collection. See the cli package docstring for
	exit codes.
	'''
	metadata_only = args['limit_download_to_channel_metadata']
	bounds = window_bounds(args, parser)
	update = args.get('update', False)
	if update and bounds:
		parser.error(
			'--update cannot be combined with the history window options '
			'(--since, --until, --min-id, --max-id, --max-messages): it sets '
			'min_id from each saved history'
		)
	if update and metadata_only:
		parser.error(
			'--update needs message collection; remove '
			'--limit-download-to-channel-metadata'
		)
	if not legacy and metadata_only and bounds:
		parser.error(
			'history window options (--since, --until, --min-id, --max-id, '
			'--max-messages) need message collection; remove '
			'--limit-download-to-channel-metadata'
		)
	include_media = media_options(args, parser, metadata_only)
	bounded = bounded_options(args, parser, update=update, metadata_only=metadata_only, include_media=include_media)

	targets, given = read_targets(args, parser)
	output_folder = data_folder_from(args['output'], DEFAULT_OUTPUT)

	batch = args['batch_file'] is not None
	requested = args.get('concurrency') or (BATCH_CONCURRENCY if batch else 1)
	controls = {
		'concurrency': requested if batch else 1,
		'requested_concurrency': requested,
		'request_interval': args.get('request_interval', 0.25),
		'max_flood_wait': args.get('max_flood_wait', 60),
		'max_retries': args.get('max_retries', 3),
		'targets_given': given
	}

	try:
		from telegram_tracker.api.auth import AuthenticationError, ensure_authorized
		from telegram_tracker.collector import HistoryWindow, run_collection
		from telegram_tracker.collector.history import OLDEST_FIRST
		from telegram_tracker.request_policy import CollectionLimits
		from telegram_tracker.storage import OutputLocked, StorageError
		from telegram_tracker.storage.destination import StorageChoiceRefused, select_destination
		from telegram_tracker.storage.provenance import RunProfile
		from telegram_tracker.media.ledger import check_ledger
		from telegram_tracker.media.limits import MediaLimits
		from telegram_tracker.media.selection import MediaSelection
	except ModuleNotFoundError as exc:
		return missing_dependency(COLLECT, exc)

	media = None
	if include_media:
		media = MediaSelection(
			args.get('media_types') or MediaSelection().types,
			MediaLimits(args.get('max_media_size'), args.get('max_media_total'))
		)

	try:
		destination = select_destination(output_folder, args.get('storage'), legacy=legacy)
	except StorageChoiceRefused as exc:
		if legacy:
			parser.error(f'{exc}. Use `{invocation(parser.prog)} collect`, which keeps the folder\'s mode')
		parser.error(str(exc))
	except StorageError as exc:
		print(f'> {exc}', file=sys.stderr)
		return 1
	if bounded and destination.uses_database:
		parser.error(
			f'the bounded-collection options ({bounded_flags(bounded)}) work with the files '
			'storage only; this run would use '
			f'--storage {destination.storage}. Choose a fresh --output (files)'
		)

	window = HistoryWindow(**bounds, **({'order': OLDEST_FIRST} if 'oldest_first' in bounded else {}))
	if 'max_requests' in bounded or 'deadline' in bounded:
		controls['limits'] = CollectionLimits(bounded.get('max_requests'), bounded.get('deadline'))
	if 'no_enrichment' in bounded:
		controls['enrich'] = False

	try:
		home, profile, session = select_run_session(args, parser, output_folder)
		destination.protected = (session.path,)
		destination.check()
		if media is not None:
			# a ledger of other data is refused before credentials; the run checks again
			note = check_ledger(output_folder)
			if note is not None:
				print(f'> Note: {note}', file=sys.stderr)
		confirmed = None
		# an oldest-first run can save a subset (a planned stop keeps what it covered),
		# so it asks before replacing like any window run
		if (bounds or 'oldest_first' in bounded) and not metadata_only:
			assume_yes = args.get('yes', False)
			existing = destination.saved_histories(targets)
			stop = confirm_replaced_histories(existing, output_folder, legacy=legacy, assume_yes=assume_yes)
			if stop is not None:
				return stop
			if not (legacy or assume_yes):
				# a history found only after resolution was not confirmed
				confirmed = frozenset(existing)
		phone = None
		if client_factory is None:
			client_factory, phone = app_client(args, profile, session)
			if client_factory is None:
				return 2
	except (homes.HomeError, sources.CredentialError) as exc:
		print(f'> {exc}', file=sys.stderr)
		return 2
	except StorageError as exc:
		print(f'> {exc}', file=sys.stderr)
		return 1
	except KeyboardInterrupt:
		print('\n> Interrupted.', file=sys.stderr)
		return 130

	stop = prepare_session(session, profile, home)
	if stop is not None:
		return stop

	if authorize is None:
		authorize = functools.partial(ensure_authorized, phone=phone)

	print(f'\nInit program at {time.ctime()}\n')
	if window.is_filtered and not metadata_only:
		print(f'History window: {window.describe()}\n')
	if update:
		print('Update: new posts are merged into saved histories\n')
	if destination.uses_database:
		print(f'Storage: {destination.describe()}\n')
	if media is not None:
		print(f'Media: {media.describe()}\n')
	if batch:
		duplicates = given - len(targets)
		print(
			f'Targets: {len(targets)}'
			+ (f' ({duplicates} duplicate line(s) skipped)' if duplicates else '')
			+ f'; up to {min(requested, max(1, len(targets)))} at once '
			f'(--concurrency {requested})\n'
		)
	print('')

	try:
		with warnings.catch_warnings(), Lease(session.path, 'The session'):
			warnings.simplefilter('ignore')
			summary = asyncio_run(
				run_collection(
					targets,
					output_folder,
					client_factory=client_factory,
					authorize=authorize,
					metadata_only=metadata_only,
					window=window,
					update=update,
					identify=account_check(profile, session, home, RunProfile),
					writer_factory=destination.open_writer,
					preflight=destination.check_unlocked,
					confirmed=confirmed,
					media=media,
					**controls
				)
			)
	except AuthenticationError as exc:
		print(f'> Login failed: {exc}', file=sys.stderr)
		return 1
	except (OutputLocked, StorageError, LeaseError, accounts.AccountError) as exc:
		print(f'> {exc}', file=sys.stderr)
		return 1
	except (OSError, sqlite3.Error) as exc:
		# from the client or its session file; the run's own files raise StorageError
		print(f'> {client_failure(exc, session.path)}', file=sys.stderr)
		return 1
	except KeyboardInterrupt:
		print('> Interrupted.', file=sys.stderr)
		return 130

	print(f'\nEnd program at {time.ctime()}\n')
	print(
		f'> Collected {len(summary.succeeded)} of {len(summary.requested)} '
		f'targets into {output_folder}\n'
	)
	print_summary(summary, given)

	if summary.collected_in_full:
		print(
			f'> {len(summary.collected_in_full)} channel(s) had no saved history and '
			'were collected in full: ' + ', '.join(summary.collected_in_full) + '\n'
		)
	if summary.takeovers:
		print(
			f'> {len(summary.takeovers)} channel(s) replaced a history of another '
			'profile (recorded as a takeover): ' + ', '.join(
				f'{target} (was {previous or "without a profile record"})'
				for target, previous in summary.takeovers
			) + '\n'
		)
	if summary.stale_histories:
		print(
			f'> Metadata only: the saved messages of {len(summary.stale_histories)} '
			'channel(s) are from an earlier run: '
			+ ', '.join(summary.stale_histories) + '\n'
		)
	print_messages(summary.saved_messages)
	if summary.capped:
		# only oldest-first runs record capped targets
		print(
			f'> {len(summary.capped)} target(s) reached --max-messages before their newest message '
			f'({RESUME_HINT}): ' + list_names(summary.capped) + '\n'
		)
	media_problems = print_media(summary.media, summary.stop_reason)

	if summary.stop_reason:
		print(f'> Stopped: {summary.stop_reason}', file=sys.stderr)
	if summary.partial:
		# only oldest-first runs have partial targets
		print(
			f'> {len(summary.partial)} target(s) saved up to their cursor (partial; {RESUME_HINT}): '
			+ list_names(summary.partial),
			file=sys.stderr
		)
	if summary.cancelled:
		print(
			f'> {len(summary.cancelled)} target(s) not collected: '
			+ list_names(summary.cancelled),
			file=sys.stderr
		)
	if summary.failed:
		print(
			f'> {len(summary.failed)} of {len(summary.requested)} targets failed: '
			+ ', '.join(target for target, _ in summary.failed),
			file=sys.stderr
		)
	if summary.failed or summary.stop_reason or media_problems:
		return 1

	return 0


def media_options(args, parser, metadata_only):
	'''
	Whether the run downloads media. The media options without
	--include-media, or media with metadata only, are argument errors.
	'''
	include = args.get('include_media', False)
	given = [
		option for option, key in (
			('--media-types', 'media_types'), ('--max-media-size', 'max_media_size'),
			('--max-media-total', 'max_media_total')
		) if args.get(key) is not None
	]
	if given and not include:
		parser.error(f'{", ".join(given)} need{"s" if len(given) == 1 else ""} --include-media')
	if include and metadata_only:
		parser.error(
			'--include-media needs message collection; remove --limit-download-to-channel-metadata'
		)
	return include


def list_names(names):
	text = ', '.join(names[:WARN_LIST_LIMIT])
	if len(names) > WARN_LIST_LIMIT:
		text += f', and {len(names) - WARN_LIST_LIMIT} more'
	return text


def print_summary(summary, given):
	'''
	Counts and per-method-class request statistics (stdout).
	'''
	print(
		f'> Targets: {given} given, {len(summary.requested)} after removing '
		f'duplicates; {len(summary.succeeded)} succeeded, {len(summary.failed)} '
		f'failed, {len(summary.duplicates)} same channel as an earlier target, '
		f'{len(summary.cancelled)} cancelled. Concurrency {summary.concurrency}.'
	)
	if summary.profile is not None:
		print(f'> Profile: {summary.profile.describe()}; account checked with 1 request (get_me).')
	for target, alias_of in summary.duplicates:
		print(f'>   {target}: same channel as {alias_of}, skipped')
	if summary.requests:
		print('> Requests by method class (sent / retries / flood waits / flood wait seconds):')
		for name, stats in summary.requests.items():
			print(
				f'>   {name:<11} {stats["requests"]} / {stats["retries"]} / '
				f'{stats["flood_waits"]} / {stats["flood_wait_seconds"]}'
			)
	print('')


def print_messages(saved_messages):
	'''
	Messages per saved history (stdout), after the other summary lines:
	the history's count, and for --update the messages this run added.
	Nothing when no history was saved.
	'''
	if not saved_messages:
		return
	total = sum(count for _, count, _ in saved_messages)
	channels = len(saved_messages)
	if all(new is not None for _, _, new in saved_messages):
		added = sum(new for _, _, new in saved_messages)
		print(
			f'> Messages saved: {added} new; the saved histories of {channels} '
			f'channel(s) now hold {total}'
		)
		for target, count, new in saved_messages:
			print(f'>   {target}: {new} new, {count} in total')
	else:
		print(f'> Messages saved: {total} in {channels} channel(s)')
		for target, count, _ in saved_messages:
			print(f'>   {target}: {count}')
	print('')


def print_media(record, run_stop_reason=None):
	'''
	The media downloads of the run (the sidecar's media block): counts on
	stdout; on stderr, a stop of the downloads alone (a stop of the run is
	reported with the run) and failed files. Returns True when the
	downloads stopped on their own or a file failed.
	'''
	if record is None:
		return False
	stopped = record['stop_reason'] if record['stop_reason'] != run_stop_reason else None
	items = record['items']
	if items is not None:
		print(
			f'> Media: {items["complete"]} of {items["selected"]} selected file(s) stored '
			f'({items["downloaded"]} downloaded in this run), {items["skipped"]} skipped by the size '
			f'limits, {items["failed"]} failed, {items["not_attempted"]} not attempted; '
			f'{record["bytes_received"]} bytes received. Recorded in {record["ledger"]}.'
		)
	if record['requests']:
		print('> Media requests by method class (sent / retries / flood waits / flood wait seconds):')
		for name, stats in record['requests'].items():
			print(
				f'>   {name:<12} {stats["requests"]} / {stats["retries"]} / '
				f'{stats["flood_waits"]} / {stats["flood_wait_seconds"]}'
			)
	if items is not None or record['requests']:
		print('')
	if stopped:
		print(f'> {stopped[:1].upper()}{stopped[1:]}', file=sys.stderr)
	if items is not None and items['failed']:
		print(f'> {items["failed"]} media file(s) failed; their reasons are in {record["ledger"]}.', file=sys.stderr)
	return bool(stopped or items is None or items['failed'])


def asyncio_run(coroutine):
	import asyncio

	return asyncio.run(coroutine)
