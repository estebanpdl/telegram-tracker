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

## Bounded runs

```python
summary = await tt.collect(
    ['some_channel'], '/srv/worker/output',
    client_factory=lambda: tt.create_client(session, api_id, api_hash),
    authorize=authorized,
    window=tt.HistoryWindow(min_id=1200),
    limits=tt.CollectionLimits(max_requests=10, deadline=360),
    enrich=False,
)
```

**`max_requests`** limits the attempts the collector sends: resolving a target, the channel request, each history page,
each enrichment request, and every retry of any of them. Each attempt is checked just before it is sent. Once `max_requests`
have been sent, the next one is refused and the run stops with `stop_code` `request_limit`. These are not counted:

- connecting;
- the caller's `authorize`;
- what Telethon sends on its own while carrying out one attempt, such as a switch to another data center.

**`deadline`** is in seconds from the call to `collect`:

- Nothing is sent at or after it.
- A spacing wait, flood wait or retry backoff that would end at or after it stops the run at once, instead of sleeping.
- Each request's timeout is cut to the time left.

The run stops with `stop_code` `deadline`, or `flood_wait` when a flood wait ran past the deadline. Connecting and `authorize`
count toward the time but are not cut short, so a run ends by the deadline plus the time it takes to write its files, unless
connecting or `authorize` alone take longer.

A limit stop is planned, like a flood-wait stop. Channels completed before it are written and the aggregate files are
finalized from them. Unfinished targets are `cancelled` with the stop's code, the state is `interrupted`, and `collect` returns.

**`enrich=False`** skips enrichment. Normally each public chat seen in a channel response or a history page costs one
full-channel request, plus one for each chat that request lists. A run without enrichment sends none of them:

- `counter.csv` and `chats.txt` are written as usual;
- `collected_chats.csv` gets no rows for these chats;
- each chat is reported as skipped metadata, with a `> Skipped metadata for chat ID: not_enriched` line on stderr;
- `parameters.enrichment` is `false`. The key is absent in runs that enrich.

**Combinations.** `limits` and `enrich=False` work with the files storage only, which is what `collect` writes. `limits`
cannot be combined with `media`. Both refusals are a `ValueError` before the client is created.

**Evidence.** When `limits` are given, `collection-status.json` also has:

- `limits`: `max_requests`, `requests_used` (attempts sent, the sum of the per-class `requests`), `deadline_seconds`, and
  `elapsed_seconds` from the call to the end of the run;
- `stop`: `null` unless the run stopped early. Otherwise it is `{"code": ...}`, and for `flood_wait` it also has `cause`
  (`over_max_flood_wait`, `retries_exhausted` or `past_deadline`), `method_class` and `seconds`;
- `flood_events`: the run's first 50 flood waits, each with `method_class`, `seconds`, `at_seconds` (from the call) and
  `action` (`waited` or `stopped`). `flood_events_dropped` counts the later ones.

## Interface

| Name | Kind | What it is |
|---|---|---|
| `collect` | coroutine function | `collect(targets, output_folder, *, client_factory, authorize, window=None, metadata_only=False, media=None, limits=None, enrich=True, concurrency=1, request_interval=0.25, max_flood_wait=60, max_retries=3)`: runs one collection and returns its `CollectionSummary`. See [Bounded runs](#bounded-runs) for `limits` and `enrich`. Raises `ValueError` (targets not canonical or repeated, unusable options), `StorageError` (a database folder) and `OutputLocked` before the client is created. A folder that cannot be created raises `StorageError` after authorization. Flood-wait, session, request-limit and deadline stops are recorded, not raised. Cancellation, storage errors and unexpected errors are raised after the folder is finalized. |
| `CollectionSummary` | class | The result: `state`, `stop_reason`, `stop_code`, `succeeded`, `failed` (target, reason), `cancelled`, `duplicates`, `saved_messages`, `requests`, among others. |
| `HistoryWindow` | class | Which messages are kept: `min_id`, `max_id` (exclusive), `since`, `until` (aware datetimes), `max_messages`. |
| `CollectionLimits` | class | `CollectionLimits(max_requests=None, deadline=None)`: a hard request limit (a positive integer) and a deadline in seconds; `ValueError` for anything else. |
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
| `REQUEST_LIMIT` | code | `request_limit` |
| `DEADLINE` | code | `deadline` |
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
- `limits`, `stop`, `flood_events` and `flood_events_dropped`, when `limits` are given (see [Bounded runs](#bounded-runs));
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
| `flood_wait` | Telegram asked for a wait longer than `max_flood_wait`, flood waits outlasted `max_retries`, or (with a deadline) the wait would end at or after the deadline. |
| `session_rejected` | Telegram refused the session's authorization. |
| `request_limit` | `limits.max_requests` attempts were admitted and another was needed. |
| `deadline` | `limits.deadline` seconds passed, or a wait or retry would have ended after it. |
| `storage_error` | An output file could not be written. |
| `error` | Any other error. |
