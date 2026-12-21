# Music collection clock

The existing 00:23, 04:23, 08:23, 12:23, 16:23 and 20:23 UTC windows remain authoritative.
GitHub can delay or drop cron events. Two scheduled plans per day each arm six finite
deadlines using GitHub environment wait timers. No plan recursively dispatches itself.
After alignment, five independent waits plus the first tick cover the next 24 hours.
Only the final fraction of eight minutes may require runner sleep. Queue startup,
platform outages and Telegram rate limits can still delay a collection.

The clock has no private checkout or Telegram credentials. Only the final job gets
actions: write to request the existing main-branch music workflow with collect and
fallback=true. The receiver rechecks pause flags, serializes access to its durable
collection window and reconciles interrupted deliveries. Overlap, late primary
events and the existing fallback are expected. Never force a second publication.

## Deployment

1. Keep MUSIC_CLOCK_ENABLED unset. Prepare empty environments named music-delay-N
   with the wait timer in minutes equal to N for 1, 8, 16, 32, 64, 128, 240, 480,
   720, 960 and 1200. Do not attach secrets or custom rules. Deployment records
   are disabled. Check timer values through the GitHub environments API.
2. After review and CI, dispatch music-clock.yml on main with arm=false.
   Verify the timer waits and the dispatch step is skipped. Validate music.yml
   in verify mode. Stop if either check fails.
3. Set MUSIC_CLOCK_ENABLED=true and dispatch once with arm=true for initial coverage.
   Check outstanding timers and the collection result for each due UTC slot. Verify
   persisted receipts and real delivery separately when new tracks exist.
4. To roll back, set MUSIC_CLOCK_ENABLED=false and cancel outstanding music-clock
   plans only. Variables can be captured when a plan queues. Leave the primary
   schedule, watchdog, real queue, checkpoints and running publications alone.
   If needed, revert the clock PR. Re-arm after long maintenance.
