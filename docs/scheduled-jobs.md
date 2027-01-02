# Scheduled jobs

Open a conversation and select **Schedules** (the clock in the header). Save the instructions, the first run time, and how often to repeat. Use **Start a goal** to start a fresh goal on each occurrence, or open a lead chat to schedule a lead message. Goals and lead chats must be enabled on the server.

- **Once** runs one time. **Daily** uses the selected time zone and keeps the same local time across daylight-saving changes (a missing clock time moves forward by the gap that day). **Every few hours** uses a fixed elapsed interval of 1–23 hours.
- Horizon has to be running to start work. After downtime, it catches up once and returns to the regular cadence, rather than replaying every missed occurrence.
- **Pause** and **Delete** prevent future runs, not work already started. **Resume** re-enables the schedule. **Run now** works on paused jobs, uses a one-time or already due occurrence, and leaves a future recurring time in place.
- Jobs use the conversation's current settings and normal permissions. A scheduled goal starts without extra web or command access. Lead jobs count toward unattended turn limits; they do not reset those limits. A busy chat, open goal, or usage hold can delay dispatch. If a target no longer accepts the job, Horizon pauses it and shows why.
- If the model is down or out of allowance when a scheduled message starts, Horizon tries that message again by itself, up to three times in a row (about 5 minutes, 20 minutes and an hour later, or when the allowance resets). Recurring jobs wait for it. If the allowance resets more than 24 hours later, only a one-time chat job waits for that; a recurring job goes on with its next run. Writing in the chat first, or `HORIZON_AUTO_RESUME=0`, means no retry.
- The run or goal and the schedule's last/next timestamps are committed together in SQLite. The scheduler cannot dispatch the same occurrence twice. Interrupted work is handled by Horizon's ordinary run recovery, not by scheduling a duplicate.

## Server interface for Arc

In trusted server code, call `await app.state.schedules.create(conversation_id, payload, owner_authorized=True)` after confirming that the owner explicitly asked for the automation. Do not take `owner_authorized` from model-generated arguments. The function returns the saved schedule, including its ID, revision, and next run. It does not run the job immediately.

The web page uses the same function through `POST /api/conversations/{conversation_id}/schedules`. Example payload:

```json
{
  "kind": "chat",
  "content": "Summarize the sample project notes",
  "cadence": "daily",
  "start_at": "2030-01-08T09:00:00-05:00",
  "timezone": "America/New_York"
}
```

Use `chat`, `goal`, or `lead` for `kind`, and `once`, `daily`, or `interval` for `cadence`. An `interval` also requires integer `hours`. `start_at` needs a UTC offset; `timezone` defaults to UTC.

`GET /api/conversations/{conversation_id}/schedules` returns saved jobs and the eligible kinds. `POST /api/schedules/{id}/{action}` takes `{"revision": n}` for `pause`, `resume`, `run-now`, or `delete`. On a `409`, refresh the schedule before offering to try again. Last-run status is the underlying run or goal status, not an assumption that dispatch completed the work.
