# Library interface

`telegram_tracker.library` runs collections from Python, without a terminal: for a program that
embeds the collector and runs it unattended, with a session that was logged in beforehand.

**Stability.** The names listed under [Interface](#interface) follow semantic versioning: they
change incompatibly only in a new major version. Every other module of the package is internal and
may change in any release. The output contract below is part of the interface.

The library never logs in, never asks a question, and never reads `credentials.json` or a config
file: the caller passes the app credentials and a session that is already authorized.

## Running a collection

```python
from telegram_tracker import library as tt


async def authorized(client):
    # refuse a session that is not logged in, instead of logging in
    if not await client.is_user_authorized():
        raise PermissionError('the session is not logged in')


async def collect(api_id, api_hash):
    session = tt.session_file('/srv/worker/worker.session')
    with tt.SessionLease(session):
        summary = await tt.collect(
            ['some_channel'], '/srv/worker/output',
            client_factory=lambda: tt.create_client(session, api_id, api_hash),
            authorize=authorized,
            window=tt.HistoryWindow(min_id=1200),
        )
    return summary.state, summary.stop_code
```

- Log the session in once with the command line (`auth login --session PATH`).
- Hold `SessionLease` around every use of the session. A command-line run on the same session
  takes the same lease, so the two never use one session at once.
- Keep the session file outside the output folder.
- `collect` writes the file outputs only (as `--storage files`). A folder that holds database
  storage is refused.
- Each target's history is replaced, as a full or window run of the command line does with `--yes`.

## Interface

| Name | Kind | What it is |
|---|---|---|
| `collect` | coroutine function | `collect(targets, output_folder, *, client_factory, authorize, window=None, metadata_only=False, media=None, concurrency=1, request_interval=0.25, max_flood_wait=60, max_retries=3)`: runs one collection and returns its `CollectionSummary`. Raises `ValueError` (targets not canonical or repeated, unusable options), `StorageError` (a database folder) and `OutputLocked` before the client is created. A folder that cannot be created raises `StorageError` after authorization. Flood-wait and session stops are recorded, not raised. Cancellation, storage errors and unexpected errors are raised after the folder is finalized. |
| `CollectionSummary` | class | The result: `state`, `stop_reason`, `stop_code`, `succeeded`, `failed` (target, reason), `cancelled`, `duplicates`, `saved_messages`, `requests`, among others. |
| `HistoryWindow` | class | Which messages are kept: `min_id`, `max_id` (exclusive), `since`, `until` (aware datetimes), `max_messages`. |
| `normalize_target` | function | A target in canonical form (a bare username or numeric ID) from `@name` or a public `t.me/name` link. `None` for a blank value, `ValueError` for anything else. |
| `session_file` | function | The canonical session path: absolute, links resolved, with the `.session` suffix. |
| `HomeError` | exception | Raised by `session_file` (and `SessionLease`) for an unusable path. |
| `SessionLease` | class | `SessionLease(path)`: the command line's lease on a session file, a context manager. |
| `LeaseError` | exception | The lease could not be taken. |
| `LeaseHeld` | exception | Another process holds the lease, or a crashed one left it behind; a subclass of `LeaseError`, so catch it first. A stale lease is never removed automatically. |
| `create_client` | function | `create_client(session_file, api_id, api_hash)`: an unconnected client with the command line's settings. Call it inside the running loop (from `client_factory`). |
| `SESSION_ERRORS` | tuple | The Telethon errors that mean the session is no longer authorized. |
| `MediaSelection` | class | The media to download (`types`, `limits`), as `--include-media`. |
| `MediaLimits` | class | Per-file and per-run byte limits of a `MediaSelection`. |
| `OutputLocked` | exception | Another collection holds the output folder, or an interrupted one left its lock. |
| `StorageError` | exception | An output file or folder could not be used. |
| `REASON_CODES` | tuple | Every target reason code below. |
| `NOT_FOUND` | code | `not_found` |
| `PAGINATION_STALLED` | code | `pagination_stalled` |
| `HISTORY_UNREADABLE` | code | `history_unreadable` |
| `HISTORY_REFUSED` | code | `history_refused` |
| `REPLACE_NOT_CONFIRMED` | code | `replace_not_confirmed` |
| `REQUEST_FAILED` | code | `request_failed` |
| `STORAGE_ERROR` | code | `storage_error` |
| `STOP_CODES` | tuple | Every run stop code below. |
| `CANCELLED` | code | `cancelled` |
| `FLOOD_WAIT` | code | `flood_wait` |
| `SESSION_REJECTED` | code | `session_rejected` |
| `ERROR` | code | `error` |
| `version` | function | The installed `telegram-tracker` version, or `'unknown'` when the package is not installed. |

## Output contract

The output folder has the layout of a files collection (see "Output files" in the README): a
`<channel>/` folder per collected target with `<channel>.json` and, unless metadata only,
`<channel>_messages.json`; the aggregate files; and `collection-status.json`.

`collection-status.json` is replaced by each run and describes that run only. It is first written
once the run has locked the folder, after authorization. A call that raises before then (a refused
session, a locked folder, unusable arguments) leaves the previous run's file, if any, in place:
compare `started_at`, or collect into a fresh folder. Its keys:

- `format` (1), `state`, `started_at`, `finished_at`;
- `stop_reason` (text) and `stop_code` (a run stop code below, `null` unless the run stopped early);
- `parameters`, `summary` (counts) and `requests` (per-class request statistics);
- `profile_name`, `profile_id` and `account_checks`;
- `media`, when media are downloaded;
- `targets`: one entry per target, in input order, with `input` and `status`. Depending on the outcome
  it also has `channel_id`, `history`, `messages`, `stale_history` (metadata only), `alias_of`, and
  `reason` with `reason_code`.

A consumer relies on the codes, not the texts: `reason` and `stop_reason` are for people and may
change wording in any release. Codes are never renamed or removed within a major version. New codes
can be added in a minor version, so a reader should treat an unknown code as a failure.

### Run states

| State | Meaning |
|---|---|
| `running` | Collecting, or the process ended without finishing. Never read such a folder's outputs. |
| `complete` | Every target was collected. |
| `partial` | Finished; some targets failed on their own. |
| `interrupted` | Stopped early (`stop_code` says why). Completed channels are saved. |

### Target statuses

| Status | Meaning |
|---|---|
| `succeeded` | Collected and saved. |
| `failed` | Failed on its own; `reason` and `reason_code` say why. |
| `duplicate` | Resolved to the same channel as an earlier target (`alias_of`). |
| `cancelled` | Not finished when the run stopped; its `reason_code` is the run's `stop_code`, and it has no `reason`. |

A reader that takes only `succeeded` targets never reads an unfinished channel.

### Target reason codes

| Code | The target failed because |
|---|---|
| `not_found` | The channel does not exist or is not accessible. |
| `pagination_stalled` | History paging stopped making progress. |
| `history_unreadable` | A saved history could not be read (command line, `--update` only). |
| `history_refused` | A saved history belongs to another profile or does not match its record (command line, `--update` only). |
| `replace_not_confirmed` | A saved history appeared, or was found under another name, after the replacement check (command line, window runs that asked first). |
| `request_failed` | A request kept failing after every allowed retry. |
| `storage_error` | Its files could not be written; this also ends the run. |

The codes marked "command line" cannot occur in a `collect` run; they are listed because the
command line writes the same file.

### Run stop codes

| Code | The run stopped because |
|---|---|
| `cancelled` | The run was cancelled (task cancellation or Ctrl+C). |
| `flood_wait` | Telegram asked for a wait longer than `max_flood_wait`, or flood waits outlasted `max_retries`. |
| `session_rejected` | Telegram refused the session's authorization. |
| `storage_error` | An output file could not be written. |
| `error` | Any other error. |
