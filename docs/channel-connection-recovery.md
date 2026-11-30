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
