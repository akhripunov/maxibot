# Primary channel connection recovery

The existing primary MAX worker persists channel IDs from bot_added before
reading MAX metadata or permissions. The bounded Redis hash
`maxibot:primary-channel-recovery:v1` contains only the chat ID, timestamps,
attempt count, safe reason code, and state. It uses the existing persistent
Redis AOF/volume; the PostgreSQL connected-channel registry is unchanged.

One retry per eligible polling tick (at most once every ten seconds), with
backoff and at most ten retries after the first verification. Retries call
the original owner/admin verification and idempotent registration. No separate
poller, provider mutation, or alternate ownership flow is introduced.
bot_removed cancels pending work; confirmed owner rechecks clear it.
A failed notification does not undo registration. If initial storage fails,
the polling cursor is not advanced for that batch.

Terminal records are retained for up to seven days subject to the 2048-record
capacity. Pending records are not evicted to make space. When the capacity is
entirely pending, new event acknowledgment fails closed until space becomes
available. Inspect using HGET/HSCAN on the private Redis service; do not log raw
MAX updates, tokens, links or owners. This cannot reconstruct pre-release
events whose IDs were never saved. A known ID can still be checked through the
existing authenticated owner recheck.


## Passive discovery of historical missing channels

The existing primary polling handler also stores previously unknown direct
channel IDs from channel-typed activity (including posts and metadata events)
or membership events with an unambiguous direct chat ID. Untyped membership
events are candidates only. The retry verifies official chat type, unique owner
and primary bot administrator rights before using the original registration.

Private dialogs, explicit groups, known inbox chats, custom-bot events, forwarded/source IDs and
contradictory identities are excluded. Ordinary activity does not reconnect a
channel whose owner deleted it: current registrations and disconnected registry
entries are checked before enqueue and again in the registration transaction.
Activity cannot restart exhausted/removed/rejected records. Explicit bot_added
and authenticated owner recheck remain separate normal reconnect mechanisms.
Historical recovery does not enqueue advertising onboarding conversions;
existing membership processing and its attribution rules are unchanged.

Records contain an origin ("activity" or "bot_added") in the same bounded Redis
hash; pre-existing records without origin retain the normal bot_added behavior.
No schema migration or second polling stream. An inactive historical channel
whose ID is absent still requires a fresh qualifying event or verified known ID.


## ME-71 persistent onboarding journal

A dedicated PostgreSQL table `channel_connection_journal` stores bounded
structured observations, not raw provider updates or tokens. The sole worker
records explicit onboarding clicks, rechecks, cancellation, bot addition/removal,
new activity candidates, verification start, metadata (including titles even
when admin lookup fails), verified roles and results. An initiator is distinct
from an independently verified channel owner. Unclassified bot events are not
proof of channel membership; 403 is an error code, not proof the bot is absent.
The first observation is committed before verification. Storage failure raises
the existing fail-closed recovery exception; poll cursor is not acknowledged
while evidence cannot be saved. Replays may produce duplicate observations;
normal registration and attribution remain idempotent and unchanged.

The existing owner-only /admin → «Журнал подключений» screen shows the latest
90 days (8 events per page) and exact user/channel history from row buttons.
The private owner-only command `/connection_log <title>` searches known titles;
`/connection_log user <id>` and `/connection_log chat <id>` open exact histories.
No user-level or provider writes. The existing daily-report loop prunes rows
older than 90 days in batches of 1000; no extra poller. No historical backfill:
an absent channel identity cannot be fabricated from old user clicks.


### Migration verifier transport correction (ME-71)

Production run 46369873891 failed before backup or Apply: the host verified
the baseline Git commit, but Git diff inside the isolated candidate image
returned exit 1. The exact host Git diff is now streamed through stdin to
the same contract evaluator; CI still independently computes its diff from
Git. Both network-isolated, read-only candidate Python helpers keep stdin
open, and the existing owner-main-publication check uses candidate Python
rather than assuming host Alembic dependencies. No migration, schema,
backup/restore, authorization, frozen-path, or runtime gate was removed.

The Apply preflight also validates every table/count from the exact restored
backup contract (including the existing offline-conversion count guard),
not only the historical single-table list.


## ME-72: transient permission denial and owner recheck

The existing automatic retry remains authoritative for temporary MAX admins
endpoint 403. On an explicit addition, the observed initiator can receive a
generic pending notice without exposing channel metadata or asserting
ownership. The owner recheck resolves at most one exact, recent (24-hour)
journal association from an addition or independently verified owner role;
removed and explicitly disconnected candidates are excluded. Ambiguous or absent candidates require an
explicit ID or support. Every registration still passes the existing official
owner/admin validation. An unclassified negative direct bot_added ID can enter
the existing conservative activity recovery only after excluding private/group,
conflicting, registered and disconnected identities. It must pass official
channel verification and cannot emit onboarding conversion attribution.
No new schema, poller, service, provider writes, or retry-budget reset.

## ME-73: MAX actorless bot_added / bot_removed

The official MAX Update example for bot_added no longer includes user. The
announced bot_removed change is handled as well. A channel event's chat_id
identifies the bot's membership, never its owner. Registration still requires
official channel type, unique verified owner and bot admin role. A 403 without
actor and without metadata owner hint cannot identify a private recipient:
automatic bounded retry stays in charge; no owner or actor is fabricated.
Removal uses the exact primary stored channel ID, not the removing user's ID.
Unclassified removal can close a known primary binding, not a custom bot
binding. For group inbox addition with no actor, a generic group confirmation
button or direct /connect_inbox command is required. The authenticated actor
must own the pending channel, be an administrator of the exact official group,
and the bot must be an administrator there. An already bound other channel is
not overwritten; no inference from the number of pending requests. Legacy
events with an actor retain their existing onboarding behavior. No database
migration, new worker, or advertising attribution change.
