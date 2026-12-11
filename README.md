# Daily Task Summary Bot (Phase 1)

Sends each employee a private Google Chat summary of their OpenProject tasks every working morning.
Read-only for OpenProject. Google Chat is only written to when posting summaries.

## Setup

```bash
uv sync
cp .env.example .env          # fill in values; never commit .env
cp config/employees.example.json config/employees.json
cp config/leave.example.json config/leave.json        # optional
cp config/holidays.example.json config/holidays.json  # optional
```

## Run

```bash
uv run uvicorn daily_task_bot.main:app --reload
uv run pytest
```

Trigger a run (dry run by default, which returns summary text without posting):

```bash
curl -X POST "http://localhost:8000/internal/run" -H "X-Run-Secret: <DTB_RUN_SECRET>"
```

A live run needs `DTB_DRY_RUN=false` in the environment. Per-call `?dry_run=false` is refused while the environment forces dry run.

## Credentials and access needed

| Credential | Used for | Where it goes |
|---|---|---|
| OpenProject read-only service account API key | Reading statuses and work packages | `DTB_OPENPROJECT_API_KEY` |
| OpenProject base URL | Connecting to the instance | `DTB_OPENPROJECT_BASE_URL` |
| Google Chat service account JSON key | Reading and posting Chat messages | file at `DTB_GCHAT_SERVICE_ACCOUNT_FILE` (in `secrets/`, not committed) |
| Chat space IDs (bot added to each) | Reading updates from approved spaces | `DTB_GCHAT_READ_SPACES` |
| Chat user ID per employee | Delivering DMs, matching own messages | `config/employees.json` |
| OpenProject user ID per employee | Mapping tasks to people | `config/employees.json` |
| Run secret (any long random string) | Protecting `/internal/run` | `DTB_RUN_SECRET` |

Google Workspace admin approval is also needed for the Chat scopes. The read scope is still to be confirmed in the Chat feasibility spike.

## Status

- Implemented: config, OpenProject read client, Chat client (find DM, list, post), matching, leave rules, summary classification and rendering, daily run orchestration, API.
- Stand-ins until access is approved: employee list, leave, and holidays come from local JSON files. Calendar integration is not built yet.
- Not yet built: scheduler, Dockerfile, live Chat spike.

## Database (T1)

Use a dedicated PostgreSQL database and role for this project. Do not point it at an existing database.

1. Create a role and two databases, `dtb_dev` for the app and `dtb_test` for tests (run as a PostgreSQL admin, outside this repo).
2. Set `DTB_DATABASE_URL` (for example `postgresql+psycopg://dtb_app:<password>@127.0.0.1:5436/dtb_dev`) in `.env`.
3. Set `DTB_TEST_DATABASE_URL` to the `dtb_test` URL. Tests refuse any database whose name does not contain "test".
4. Apply migrations: `uv run alembic upgrade head`

Live database tests are skipped when `DTB_TEST_DATABASE_URL` is not set. Offline tests always run.

## Google Chat endpoint (Workspace add-on)

The Chat app is configured with "Build this Chat app as a Google Workspace add-on", so Google sends
add-on events (`commonEventObject` + `chat.*Payload`) signed by the project's add-on service
account. `api/addon.py` converts them to the plain Chat event shape and wraps replies as
`hostAppDataAction.chatDataAction.createMessageAction`. Plain Chat app events still work.

- `DTB_CHAT_ENDPOINT_AUDIENCE`: the exact endpoint URL set in the Chat API configuration.
- `DTB_CHAT_ADDON_SERVICE_ACCOUNT`: `service-<PROJECT_NUMBER>@gcp-sa-gsuiteaddons.iam.gserviceaccount.com`.
  Tokens from any other signer are refused, even with the right audience.
- Employees are matched by Chat user ID. The first time, an employee without a Chat user ID is
  linked by the Google-verified email in the event. An existing link is never replaced.
- Only people on a pilot list can use the commands: their Chat user ID in `DTB_PILOT_CHAT_USER_IDS`,
  or their work email in `DTB_PILOT_EMAILS` (no case difference). An email works from the person's
  first message, because that message links their Chat ID. Reminders go only to people whose Chat ID
  is linked. The server log shows anyone who is refused (`chat user not in pilot list: users/...`).

## Docker

```bash
docker build -t daily-task-bot .
docker run --env-file .env -p 8000:8000 daily-task-bot   # runs migrations, then serves :8000
```

## Decisions recorded

- External writes (Chat posts now; Jibble and OpenProject later) are off by default. A live run needs `DTB_ALLOW_EXTERNAL_WRITES=true` as well as `DTB_DRY_RUN=false`.
- DSR corrections are allowed before the Jibble sync.
- Reminders are sent for missing DSRs. Not yet implemented (later task).
