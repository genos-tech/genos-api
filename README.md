# genos-api

The Django + DRF backend for Genos: REST API, auth, chat/task/note/project data,
and the **Spotlight** agentic-AI + OpenSearch search engine (the `origin` and
`origin.search_engine` apps). Serves the HTTP API consumed by
[genos-frontend](https://github.com/genos-tech/genos-frontend); real-time
messaging and editor collaboration live in the sibling
[genos-sockets](https://github.com/genos-tech/genos-sockets) and
[genos-collab](https://github.com/genos-tech/genos-collab) services.

- **Runtime:** Python 3.13, Django 5, Django REST Framework
- **Server:** gunicorn (`apis.wsgi:application`), gthread workers
- **Data stores:** Postgres, OpenSearch (vector + BM25 search), Redis (cache)
- **AI:** pluggable LLM/embedding providers — Gemini (AI Studio or Vertex),
  Anthropic Claude, OpenAI; Tavily for web search
- **Deps:** `Pipfile` / `Pipfile.lock` (pipenv)

## Layout

| Path                     | What it is                                              |
| ------------------------ | ------------------------------------------------------ |
| `apis/`                  | Django project — `settings.py`, `urls.py`, `wsgi.py`   |
| `apis/settings_test.py`  | Test settings (used by CI and local test runs)         |
| `origin/`                | Main app — models, views, serializers, services, agent |
| `origin/search_engine/`  | Spotlight OpenSearch search engine app                 |
| `origin/agent/`          | Agentic-AI orchestration                               |
| `manage.py`              | Django management entry point                          |
| `Dockerfile`             | `python:3.13-slim` production image                    |
| `.railway/railway.ts`    | Cron services as code (no `railway*.toml` files remain) |

## Environment variables

`apis/settings.py` reads configuration from the environment. The essentials:

| Variable                | Required | Notes                                                              |
| ----------------------- | -------- | ------------------------------------------------------------------ |
| `DJANGO_DEBUG`          | dev      | Off unless exactly `true`. Local dev sets it; production leaves it unset or `false`. |
| `DATABASE_URL`          | **Yes**  | Postgres URL. With DEBUG off the process refuses to start without it. Outside DEBUG it connects with `sslmode=require` unless the URL names a stricter mode, and refuses `disable` / `allow` / `prefer`; a loopback host is exempt. |
| `DJANGO_SETTINGS_MODULE`| —        | `apis.settings` (prod, default) or `apis.settings_test` (tests; the default of `manage.py test`). |
| `DJANGO_SECRET_KEY`     | prod     | Django secret key.                                                 |
| `DJANGO_SECRET_KEY_FALLBACKS` | no | Older Django keys that still verify (comma-separated), during a rotation (MIP-2687). backend-django only. |
| `JWT_EXTRA_PUBLIC_KEYS` | no       | PEM public keys that only verify session tokens, during an RS256 key rotation (MIP-2687). |
| `JWT_SECRET_KEY`        | prod     | Shared with genos-collab (as `JWT_SECRET`) for token verification. genos-sockets has none: it forwards the token here. |
| `ALLOWED_HOSTS`         | web      | The API's public host. Not `*`, not just `localhost`.              |
| `CORS_ALLOWED_ORIGINS`  | web      | The frontend's exact origin(s). No wildcards.                      |
| `FIELD_ENCRYPTION_KEYS` | web, push/webhook crons | Comma-separated Fernet keys, newest first, for OAuth tokens, webhook secrets and push subscription keys at rest. The first encrypts; all decrypt. To rotate: put a new key first, redeploy, run `manage.py rotate_field_keys`, drop the old key. The old single-key name `OAUTH_TOKEN_ENCRYPTION_KEY` is still read when this is unset. reminder-tick, agent-digest (with VAPID set) and webhook-deliver refuse to run without it. |
| `REDIS_URL`             | —        | Cache backend. Outside DEBUG, plain `redis://` only to a private host (`*.railway.internal`, a private IP, a compose service name); anything else needs `rediss://`. |
| `COLLAB_INTERNAL_URL`   | —        | genos-collab's http(s) base URL for the task/note body push. Plain `http://` only to a private host. Empty = no push. |
| `COLLAB_INTERNAL_SECRET`| with the above | Signs that push. Same value on genos-collab; must differ from `JWT_SECRET_KEY`. |
| `SOCKETS_INTERNAL_URL`   | —        | genos-sockets' http(s) base URL for the task-comment push (MIP-1348): after a comment written outside the sockets `task_comment` handler commits (agent / MCP comment tools, undo, plain REST), sockets announces it to the project room so other people's open tasks update live. Plain `http://` only to a private host. Empty = no push. |
| `SOCKETS_INTERNAL_SECRET`| with the above | Signs that push (HMAC-SHA256). Same value on genos-sockets; must differ from `JWT_SECRET_KEY` and `COLLAB_INTERNAL_SECRET`. |
| `HUDDLES_ENABLED`       | —        | Calls in chats (MIP-3530). Off (the default): every huddle route answers 404 and nothing calls LiveKit. `reminder-tick` needs it and the three below too, with the same values: it checks the open calls against LiveKit about once a minute (MIP-3531). |
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | with the above | The media server, hosted or our own: its `wss://` address, and the key pair that signs join tokens and its webhooks (`POST /api/v3/huddles/webhook/`). Outside DEBUG the address must be encrypted and the secret at least 32 characters. One LiveKit project (key pair) per environment: a `huddle-…` room this database does not know is closed. |
| `HUDDLES_ONLY_TEAMS`    | —        | A pilot (MIP-3703): team ids (UUIDs), comma separated. Set, only those teams have huddles, and only their members and owners: everyone else gets 404 from join, Stay and the live list, and so does a chat of another team. A guest from another team gets 404 too. Empty or unset: every team. Any other value that is not a list of ids refuses the start. backend-django only; the webhook and `reminder-tick` are not limited, so end the calls before turning huddles off. |
| `HUDDLES_TOTAL_MONTHLY_MINUTES` | no | Minutes of all huddles together in a calendar month (UTC), added up per person in them. Reached: nobody new gets in, whatever anybody has left. Default 5000. The minutes of a person are not a variable: `huddle_minutes_month` of each plan in `TIER_QUOTAS` (`apis/settings.py`; Free 0, Core 800, Pro 1500, Max and Enterprise 3000) limits the huddles that person starts, in all their teams (MIP-4074). `HUDDLES_TEAM_MONTHLY_MINUTES` and `HUDDLES_TEAM_MONTHLY_MINUTES_BY_PLAN` are not read any more; delete them. |
| `HUDDLES_WARN_AT_PERCENT` | no | An ops alert goes out, once a month, when this much of that total is used, in percent (1 to 100). Default 80. |
| `HUDDLES_END_CALLS_AT_PERCENT` | no | The running calls a person started end when they have used this much of their minutes, and all calls when the total is, in percent (100 to 1000). Default 110. |
| `HUDDLES_MAX_CALL_HOURS` | no | A call ends after this many hours (1 to 720). Default 12. `reminder-tick` ends the calls and raises the alert, so it needs the same values of these four, and of `TIER_QUOTAS_JSON` if that is set; empty is the default. |
| `OPENSEARCH_HOST` / `OPENSEARCH_PORT` / `OPENSEARCH_INDEX` | — | Search engine. The index defaults to `knowledge_chunks_v1`. |
| `OPENSEARCH_ALIAS`      | —        | The alias the app queries (default `knowledge_chunks_current`). Unset, it follows the index: any `knowledge_chunks_v<N>` keeps the shared alias (a version bump re-points it), any other name gets `<index>_current`. Set it only to choose an alias name yourself. See "Isolated search runs" below. |
| `EMBEDDING_PROVIDER`    | —        | `openai` / `vertex` — selects the embedding backend.               |
| `LLM_PROVIDER`          | —        | `claude` / `gemini` / `openai` for the agent + judge.              |
| `OPENAI_API_KEY`, `GEMINI_*` / `CLAUDE_API_KEY`, `TAVILY_API_KEY` | — | Provider creds (see `docs/` and the compose env in genos-platform). |

With `DJANGO_DEBUG` off, every process (web and crons) refuses to start
without real `DJANGO_SECRET_KEY`, `JWT_SECRET_KEY` and `DATABASE_URL`, or on a
plaintext hop the transport rules above refuse, and the web server
(`apis/wsgi.py`) also refuses to start without the four **web** rows. The
crons share the settings but never load wsgi, so they don't need those,
except the crons that decrypt, which check `FIELD_ENCRYPTION_KEYS` themselves.

For the full local set, see the `backend` service env in
`genos-platform/docker/docker-compose.yml`.

### Isolated search runs (a demo or eval against a shared OpenSearch)

Give the run an index name of its own; the alias follows, so the shared
`knowledge_chunks_current` is never touched:

```bash
OPENSEARCH_INDEX=via_shot_chunks python manage.py opensearch_setup
# -> creates index via_shot_chunks and alias via_shot_chunks_current
```

Every command and the app read the same pair, so keep both env vars on the
reindex/eval/serve processes of that run too. To choose the alias yourself, also
set `OPENSEARCH_ALIAS`. `opensearch_setup` fails (exit 1, nothing written) when an
index already has the alias's name (the dev OpenSearch can hold a plain,
auto-created `knowledge_chunks_current`) or when the alias belongs to another index
family; a `knowledge_chunks_v1` to `v2` bump still re-points the shared alias as
before. The paid eval run needs the same pair (see
`origin/search_engine/agent/evals/group/RUNBOOK.md`).

## Running locally

The easiest path is the docker-compose stack in
[genos-platform](https://github.com/genos-tech/genos-platform) (brings up
Postgres, OpenSearch, Redis, and this API together). To run the API directly:

```bash
pipenv sync                       # install locked deps
pipenv run pip install -r requirements-dev.txt   # test tooling

export DATABASE_URL=postgres://postgres:postgres@localhost:5432/origin
export DJANGO_DEBUG=true DJANGO_SECRET_KEY=dev-only JWT_SECRET_KEY=dev-only

pipenv run python manage.py migrate
pipenv run python manage.py opensearch_setup      # create index + alias
pipenv run python manage.py runserver 0.0.0.0:8890
```

## Tests, lint

```bash
pipenv run coverage run manage.py test origin.tests
pipenv run coverage report
ruff check .                      # import sort + pyflakes/pycodestyle (see ruff.toml)
ruff format .                     # layout; CI runs `ruff format --check .`
```

`.git-blame-ignore-revs` lists formatting-only commits. GitHub's blame view reads it; for local
`git blame`, run `git config blame.ignoreRevsFile .git-blame-ignore-revs` once.

`manage.py test --parallel N` works (it needs `tblib`, in `requirements-dev.txt`). Each worker
gets its own copy of the test database, so a RAM-backed Postgres needs room for N+1 of them
(`dt.sh`'s tmpfs one is 2 GB, shared by every run: a `DiskFull` error there means it is full). CI
splits the suite into 6 shards (`scripts/ci_test_shard.py`), each with `--parallel 4`.

`manage.py test` runs on `apis.settings_test` (what CI uses) unless `DJANGO_SETTINGS_MODULE` is set or
you pass `--settings=...`, and prints one line to stderr saying so. Production settings differ (agent
flags on, the schedule plan gate shut for Free users), so tests run on them fail in ways CI never
sees. Every other command keeps `apis.settings`. A test run with live model/billing keys in the
environment is refused; use `genos-platform/docker/dt.sh` (key-free).

### Notifications: every case is in one list

`origin/tests/fixtures/notification_cases.json` lists every notification of Genos: what happened, who
did it, and what a person sees of it while they work in Genos, look at another window, have Genos
closed, use the Mac app, have another team open, or hold their phone. "Nothing" has a written reason.
What a case says, who gets none and why is decided in one place, `origin/services/notice.py`: push and
email only deliver it. A title the server writes goes in `origin/services/notice_titles.py`, in all
seven languages, so it is said in the reader's.
Its `about` explains the fields. This repo owns it. genos-frontend, genos-desktop and genos-mobile keep
a copy, run their own code against it, and their CI fails when the copy is old.

`origin/tests/test_notification_cases.py` makes each event happen (`notification_events.py`), and
compares what leaves the server with the list. What leaves is written to
`notification_traffic.json`, which is what the web, Mac and phone tests are fed with.

**A change to a notification, an Activity row or an Inbox item starts in the list.** A new category, a
new kind of row, or a new place that sends something fails the tests until its cases are there:

1. Add or change the case in the list: every person it can come from is a case of its own.
2. A new case gets its event in `notification_events.py`.
3. `UPDATE_NOTIFICATION_CASES=1 python manage.py test origin.tests.test_notification_cases` writes the
   words and the traffic, never what should show. Read the diff.
4. In genos-frontend, `npm run notification-cases -- ../genos-api` and
   `UPDATE_NOTIFICATION_CASES=1 npx vitest run src/__tests__/notificationCases`: the page adds its own
   words. Copy the list back here.
5. Merge this repo first. Then `npm run notification-cases` in genos-frontend, genos-desktop and
   genos-mobile, one pull request each.

Fixed something that the list has under `today`? Delete that entry: it says what is still wrong.

### Re-recording the model-visible goldens (one command)

Changing what the in-app agent's model is sent (a tool description or schema, a prompt line, a cap, a
tool result) fails a set of free sha256 tests on purpose. They are two kinds of file, and ONE command
re-records both:

```bash
genos-platform/docker/dt.sh <your-worktree> <your-db-suffix> 'python manage.py record_agent_goldens'
# or, where manage.py test already works:  python manage.py record_agent_goldens
```

It takes about 40 seconds, writes nothing unless every recording class passes, and prints which pin keys and
fingerprint surfaces moved (name them in the PR body: the change is model-visible and owed the grouped
paid run, never a per-PR `agent-evals`). Commit the two files it writes:

| File | Holds | Read by |
| ---- | ----- | ------- |
| `origin/tests/golden/agent_fingerprint.json` | every surface the model is shown (declarations per provider, prompts, ten read tools' results), in the production and flags-off states | `test_agent_fingerprint_golden` |
| `origin/tests/golden/agent_pins.json` | the sha256 pins of the test modules in `PIN_MODULES` ("flag off sends what main sent"): declarations, system prompts, whole request shapes, some tool results | the modules in `PIN_MODULES` |

The command records whatever the tree sends, so it cannot tell an intended change from a leak: its
report is the check. A PR that adds a default-off flag, or any change that must not move what the model
sees with the flag off, has to end with "no pin moved" and "no surface moved"; a key that moves there is
exactly the leak the pins exist to catch, so fix the code instead of re-recording. A PR that means to
change the declarations names every key that moved.

**The list of pin modules is `PIN_MODULES` in `origin/services/agent_pins.py`.** `test_agent_pins_registry`
fails when a test module holds a sha256 literal and is neither on it nor on its short allowlist of hashes
that are not about the model's input, so a new pin cannot be forgotten. To add a pin: in the new module,
`PINS = agent_pins.Pins(__name__)` and `PINS.check(self, key, digest)` instead of an `assertEqual` against
a literal; list the module and its recording class; run the command.

`agent_fingerprint --write-golden` still exists and re-records ONLY the fingerprint golden. Both commands
need a migrated database: under the test settings (dt.sh sets them) they build a throwaway test database
when the configured one has no tables (the `origin` database of the tmpfs Postgres has none), and drop it
afterwards, named by `DJANGO_TEST_DB_NAME` (dt.sh sets `test_origin_<db-suffix>`). Like `manage.py test
--noinput` this replaces a test database of that name that already exists, so use your own suffix, never one
a test run is using. Under any other settings they refuse and say how to migrate.

## Deployment (Railway)

Built from the root `Dockerfile` (the service's Railway settings).
`migrate` and `opensearch_setup` run in the pre-deploy step, before the new
container replaces the old one (`preDeployCommand` in genos-platform
`.railway/railway.ts`; a failed `migrate` stops the deploy, a failed
`opensearch_setup` does not). The web container then boots in this order (see
the Dockerfile `CMD`): decode the optional Vertex service-account key →
`collectstatic` → `gunicorn apis.wsgi`.

Additional cron services share the same image, each defined in
`.railway/railway.ts` with its own `startCommand`:

| Service (in `.railway/railway.ts`)  | Schedule        | Job                                            |
| ----------------------------------- | --------------- | ---------------------------------------------- |
| `reminder-tick`                     | every minute    | Fire due reminders and first-month trial notices; check open huddles against LiveKit |
| `webhook-deliver`                   | every minute    | Drain the outbound webhook outbox              |
| `email-notify`                      | every 5 min     | Drain the email notification outbox            |
| `opensearch-reindexer`              | every 10 min    | Incremental OpenSearch reindex                 |
| `agent-judge-sampler`               | hourly          | Online LLM-judge quality sampling              |
| `demo-user-cleanup`                 | daily 03:00 UTC | Delete expired demo users + their data         |
| `opensearch-maintenance`            | daily 05:00 UTC | Index maintenance                              |
| `ai-cost-dashboard-*`               | daily/weekly/monthly | AI cost rollups                           |

The minutely pair is minutely on purpose: a reminder or a webhook that lands
five minutes late has missed the moment it was for.

⚠️ **Each of these is a service somebody has to create** (Railway reads one
config per service), and a cron that was never created fails silently — the
`reminder-tick` omission shipped that way and reminders simply never
arrived. Every row above has a numbered section in the runbook:
`operations/RAILWAY_DEPLOY.md` in **genos-docs** §4.7–§4.19.

## CI

`.github/workflows/ci.yml` runs on push to `main` and on PRs:

- **backend-django** (required) — the whole suite in 6 shards, each running 4 test processes
  (`--parallel 4`) against its own Postgres 18 service with durability off. One shard also runs the
  system check and the migration checks.
- **backend-django-lint** (report-only) — `ruff check .` and `ruff format --check .` (whole repo).
- **pip-audit** (required) — known-vulnerable dependencies.

`.github/workflows/coverage.yml` (report-only) runs the whole suite with coverage nightly and by hand.

`.github/workflows/scam-links.yml` makes the list of known scam links again every Monday and by hand,
and opens or updates one pull request (`automation/scam-links`) when it changed. It never merges. The
checks of that pull request start when somebody presses **Approve workflows to run** on it.

A test must not depend on running alone or in order: shards run it beside other processes, so give
each test its own files, cache keys and ports.

### agent-evals: the retrieval gate, and when its billed Vertex run starts

`.github/workflows/agent-evals.yml` runs the **retrieval** suite only (`agent_eval --retrieval`: re-index
the seeded fixture, 75 `search()` cases, one query-rewrite call each; about 5 minutes, a few cents). It
cannot see the agent's prompts, tool declarations, tool results or loop, so those do not start it (a
change to them is checked by the free tests and, for behaviour, by the grouped paid run). It starts:

- on a PR that changes a retrieval file (the list is `RETRIEVAL_PATHS` in `scripts/agent_eval_gate.py`,
  mirrored by the workflow's `paths:`: search, the rewriter, reranker, chunkers, embeddings, ingestion,
  the model client the rewriter calls, the retrieval cases / fixture / runner, `demo_seeder`, `Pipfile*`)
  or on the workflow file itself (an edit of the workflow alone skips the Vertex steps);
- weekly on `main` (Tuesday 02:00 JST), which covers what no path rule does (`origin/models/**`,
  `apis/settings.py`, a model behaving differently);
- by hand (`workflow_dispatch`; `dry_run: true` only prints the decision), or on a PR labelled `run-evals`
  (the numbers a run must reach are in `scripts/retrieval_gate.py`, summarised below).

Five retrieval cases that were red in 88-99 of the 99 successful runs of 2026-11-02..14 carry
`documented_red: "<evidence>"` in `retrieval_cases.yaml`: they still run and show as `RED`, but they cannot
fail the command and are left out of the `Gated` pass count and metrics that the gate reads (58 of the
70 other cases, mrr 0.78, recall 0.84; the derivation is in `scripts/retrieval_gate.py`). Mark a case only
with that kind of evidence; `origin.tests.test_retrieval_documented_red` pins the exact set.

A run whose actor is `dependabot[bot]` never starts (both jobs skip). A bump that moves an AI or search
library (google-genai, the Vertex client libraries, openai, anthropic, the OpenSearch client) gets one
manual run when the master session asks for it (`workflow_dispatch` on the branch, or the `run-evals`
label). A person's own push to a Dependabot branch is that person's run: keep its `skip-evals` label.

There is no run on a push to `main` and no behaviour smoke. `skip-evals` forces a skip. A cheap `gate` job
(no secrets, no Vertex, no Python dependencies) lists the PR's changed files and runs
`scripts/agent_eval_gate.py`: a changed retrieval file, the `run-evals` label, a dispatch or the weekly
run start the billed steps; a PR that only edits the workflow does not (that is how the workflow is
tested for free). Any failure in the gate fails open (the evals run). Scheduled and manual runs need the
repo variable `RUN_AGENT_EVALS` (or `DEPLOY_TO_GCP`) to be `true`.

What the model reads (prompts, tool declarations, tool results) is guarded by a free test in the normal
CI run instead: `origin.tests.test_agent_fingerprint_golden` fails when any of it changes (re-record
with `manage.py record_agent_goldens`, which also re-records the other model-visible pins; see
"Re-recording the model-visible goldens" above).

The pass / mrr / recall floors live only in `scripts/retrieval_gate.py`.
Tests: `origin.tests.test_agent_eval_gate`, `origin.tests.test_retrieval_gate`.
