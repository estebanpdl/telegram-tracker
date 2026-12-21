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


async def collect(session_path, output, api_id, api_hash):
    session = tt.session_file(session_path)
    with tt.SessionLease(session):
        summary = await tt.collect(
            ['some_channel'], output,
            client_factory=lambda: tt.create_client(session, api_id, api_hash),
            authorize=authorized,
            window=tt.HistoryWindow(min_id=1200),
        )
    return summary.state, summary.stop_code
```

The examples in this document run as written in the project's tests (with a fake client), with the caller's
`session_path`, `output` folder and app credentials.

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
    ['some_channel'], output,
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

- The collector sends no attempt at or after it.
- A spacing wait, flood wait or retry backoff that would end at or after it stops the run at once, instead of sleeping.
- Each attempt's timeout is cut to the time left.

The run stops with `stop_code` `deadline`, or `flood_wait` when a flood wait ran past the deadline. The deadline bounds the
collector's attempts, not the whole call. Connecting, `authorize` and disconnecting run outside the request policy: they count
toward the time but are never cut short. `collect` returns after the run has written its files and disconnected, which can be
later than the deadline.

A limit stop is planned, like a flood-wait stop. Channels completed before it are written and the aggregate files are
finalized from them. Unfinished targets are `cancelled` with the stop's code, except an oldest-first target interrupted after
its channel response, which is saved as `partial` (see [Oldest-first collection](#oldest-first-collection)). The state is
`interrupted`, and `collect` returns.

**`enrich=False`** skips enrichment. Normally each public chat seen in a channel response or a history page costs one
full-channel request, plus one for each chat that request lists. A run without enrichment sends none of them:

- `counter.csv` and `chats.txt` are written as usual;
- `collected_chats.csv` gets no rows for these chats;
- each chat is reported as skipped metadata, with a `> Skipped metadata for chat ID: not_enriched` line on stderr;
- `parameters.enrichment` is `false`. The key is absent in runs that enrich.

**Combinations.** `limits`, `enrich=False` and an `OLDEST_FIRST` window work with the files storage only, which is what
`collect` writes: an output folder recorded for database storage is refused with `StorageError`, as for every `collect` call.
`limits` cannot be combined with `media`: that is a `ValueError`. Both are raised before the client is created.

**On the command line**, the same options are the opt-in `collect` flags `--max-requests`, `--deadline`, `--oldest-first`
and `--no-enrichment` (see the README). They write the same `collection-status.json` keys.

**Wire requests.** A limit counts the collector's attempts. Telethon can send more on its own within one attempt, for
example to switch data centers, so a caller stating an allowance in wire requests should leave room above `max_requests`.

**Evidence.** When `limits` are given, `collection-status.json` also has:

- `limits`: `max_requests`, `requests_used` (attempts sent, the sum of the per-class `requests`), `deadline_seconds`, and
  `elapsed_seconds` from the start of the run until the status file was written (before disconnecting);
- `stop`: `null` unless the run stopped early. Otherwise it has `code` (the `stop_code`), and for `flood_wait` also `cause`
  (`over_max_flood_wait`, `retries_exhausted` or `past_deadline`), `method_class` and `seconds`;
- `flood_events`: the run's first 50 flood waits, each with `method_class`, `seconds`, `at_seconds` (from the call) and
  `action` (`waited` or `stopped`). `flood_events_dropped` counts the later ones.

## Oldest-first collection

```python
import json
import os

summary = await tt.collect(
    ['some_channel'], output,
    client_factory=lambda: tt.create_client(session, api_id, api_hash),
    authorize=authorized,
    window=tt.HistoryWindow(min_id=cursor, max_messages=70, order=tt.OLDEST_FIRST),
)
with open(os.path.join(output, 'collection-status.json'), encoding='utf-8') as fh:
    entry = json.load(fh)['targets'][0]
if entry['status'] in ('succeeded', 'partial'):
    cursor = entry['cursor']    # the next run's min_id; keep this run's file
```

With `order=OLDEST_FIRST`, a target's history is collected upward from `min_id` in ID ranges:

1. With `since`, one request looks for the newest message before `since`. When it finds one inside the ID bounds, the sweep
   starts above it (or above `min_id`, whichever is higher); otherwise it starts above `min_id`.
2. One request reads `top_id`, the sweep's upper bound: the newest message below `until` and `max_id`. With both
   `until` and `max_id`, a second request is made when the newest message before `until` is not below `max_id`. Messages
   posted after `top_id` are left for the next run.
3. Each range then asks for at most 100 IDs above the last one, and never more than the messages `max_messages` still allows.
   It is read from just above its highest ID (`offset_id`), because the server takes a request's messages from its offset
   and only then applies `min_id` and `max_id`. The sweep ends at `top_id`, or when `max_messages` messages are kept, with
   no request after that.

So a target's history costs 1 to 3 requests plus one per range (besides resolving it, its channel request and any
enrichment), and a capped run keeps the *oldest* messages of its window. For a
recent sample, start close to the end: a `min_id` or `since` near the newest message. Dates are trimmed as in any window,
and the `since`/`until` bounds assume that dates follow ID order, as the newest-first `since` does.

**The cursor.** The cursor applies to history collection. An oldest-first target that is `succeeded` or `partial` records the
keys below. A `cancelled` target has none (see [Partial results](#oldest-first-collection) for when an unfinished target is
`partial` and when it is `cancelled`). A metadata-only call ignores the window
(`parameters.window` is `null`) and records no cursor.

- `cursor`: the end of the ID range the sweep covered so far; every message of the window with an ID up to `cursor` is in
  this run's file. A capped or stopped sweep can end below `top_id` (on a channel with IDs 1–20, `max_messages=2` stops at
  `cursor` 2 with `top_id` 20). The next run's safe `min_id` is
  `cursor`. It is never above `top_id`, so a message posted during the run is not skipped, and never at or above `max_id`, so
  a later run with a wider window loses nothing.
- `top_id`: the sweep's upper bound, read when the sweep started (`null` if the stop came before that). It is the
  newest message below `until` and `max_id`, which is not necessarily kept: the file can be empty with `top_id` above the
  start bound, for example when every message up to it is older than `since`. When no message lies above the sweep's start
  bound (`min_id`, or the `since` anchor when one was found), `top_id` is that bound, and so is `cursor`.
- `capped`: `true` when `max_messages` ended the sweep below `top_id`. A `succeeded` target with `capped: true` has not caught
  up: run again from `cursor`.
- `pages`: the ranges completed.

Resume with `HistoryWindow(min_id=cursor, ..., order=OLDEST_FIRST)`, never from the highest ID in the file, and never with
an update. Each run replaces `<channel>_messages.json`, so keep each run's file (or collect each run into its own folder): the
union of the files is the collection. The cursor is only written to a finished `collection-status.json`, after the history
file is replaced; a run that was killed leaves `running`.

**Partial results.** When a planned stop (`request_limit`, `deadline`, `flood_wait`, `session_rejected`) interrupts an
oldest-first target after its channel response, what the sweep covered is saved:

- the history holds the window's messages up to `cursor`, and none above it;
- the target is `partial`, with the stop's code.

A stop before the channel response leaves the target `cancelled`, with no files. Cancelling the run, and any other error,
saves nothing partial, as for every other run.

**Assumptions.** The sweep relies on the server returning up to `limit` messages below a request's `offset_id`, newest
first. A range holds at most `limit` IDs, so that is every message of the range. Messages above a range are dropped on the
client side, so a server that ignores the bounds can make the sweep miss messages, but never puts a message above `cursor`
into the file.

## Interface

| Name | Kind | What it is |
|---|---|---|
| `collect` | coroutine function | `collect(targets, output_folder, *, client_factory, authorize, window=None, metadata_only=False, media=None, limits=None, enrich=True, concurrency=1, request_interval=0.25, max_flood_wait=60, max_retries=3)`: runs one collection and returns its `CollectionSummary`. See [Bounded runs](#bounded-runs) for `limits` and `enrich`. Raises `ValueError` (targets not canonical or repeated, unusable options), `StorageError` (a database folder) and `OutputLocked` before the client is created. A folder that cannot be created raises `StorageError` after authorization. Flood-wait, session, request-limit and deadline stops are recorded, not raised. Cancellation, storage errors and unexpected errors are raised after the folder is finalized. |
| `CollectionSummary` | class | The result: `state`, `stop_reason`, `stop_code`, `succeeded`, `failed` (target, reason), `cancelled`, `duplicates`, `saved_messages`, `requests`, among others. |
| `HistoryWindow` | class | Which messages are kept: `min_id`, `max_id` (exclusive), `since`, `until` (aware datetimes), `max_messages`, and `order` (`NEWEST_FIRST` by default, or `OLDEST_FIRST`; see [Oldest-first collection](#oldest-first-collection)). |
| `NEWEST_FIRST` | order | `newest_first`: page down from the newest message, as the command line does. |
| `OLDEST_FIRST` | order | `oldest_first`: sweep up from `min_id`, with a resumable cursor. |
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
- `parameters`, `summary` (counts, with `partial` only when a target is partial) and `requests` (per-class request
  statistics);
- `profile_name`, `profile_id` and `account_checks`;
- `media`, when media are downloaded;
- `limits`, `stop`, `flood_events` and `flood_events_dropped`, when `limits` are given (see [Bounded runs](#bounded-runs));
- `targets`: one entry per target, in input order, with `input` and `status`. Depending on the outcome
  it also has `channel_id`, `history`, `messages`, `stale_history` (metadata only), `alias_of`, and
  `reason` with `reason_code`. An oldest-first target that is `succeeded` or `partial` also has `cursor`,
  `top_id`, `capped` and `pages` (see [Oldest-first collection](#oldest-first-collection)).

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
| `partial` | Oldest-first only: a planned stop interrupted it after its channel response. Its history holds what the sweep covered up to `cursor`; its `reason_code` is the run's `stop_code`, and it has no `reason`. |
| `cancelled` | Not finished when the run stopped; its `reason_code` is the run's `stop_code`, and it has no `reason`. |

A reader that takes only `succeeded` targets never reads an unfinished channel. A reader of `partial` targets
takes their messages up to `cursor` and resumes from it.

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
