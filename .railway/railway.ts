// Keep this first: it must run before "railway/iac" is evaluated (MIP-2480).
import "./cli-path.mjs";
import { defineRailway, github, preserve, project, service } from "railway/iac";

// The cron services (MIP-857). Railway's Config as Code is deprecated: existing
// config files stop being read on 2027-01-01 and a service created after
// 2026-08-28 cannot opt in. Each cron's schedule, start command and restart
// policy used to live in its own `railway-<name>.toml`; they live here now.
//
// WHY A NAMED PARTIAL. This file declares only the crons. A partial owns only
// what it declares, so applying it can never delete the databases, the web
// services or anything else. An unnamed whole-project file would delete every
// resource it omits. Keep `export const partial` while this file lists only
// part of the project.
//
// VARIABLES (MIP-3450). One that is a reference in Railway is written as that
// reference ("${{service.NAME}}", names only: this repo is public). Every other
// one is `preserve()`: its existing value is kept and no value is written to
// source. Rotating a secret is still done in Railway (RAILWAY_DEPLOY.md, MIP-791)
// and this file does not change. A variable ADDED to a service must also be
// listed here, or the next apply deletes it.
//
// REPORT_AND_BLOCK_ENABLED is declared on every service that runs this repo's Django code (so not on
// file-purge, which only calls backend-django, nor on collab-orphan-sweep), before anything
// sets it (MIP-3634), so that an apply keeps it once it is set. It has one value for all of them, the
// one on backend-django: these jobs send mail, notifications and digests that leave out what a block
// hides, and they can only do that where the switch is on.
//
// To change anything: edit this file, `railway config plan`, review, then
// `railway config apply`. See .railway/README.md in this repo's docs.
export const partial = "crons";

export default defineRailway(() => {
  const agentJudgeSampler = service("agent-judge-sampler", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false, rootDirectory: "/" }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      AI_COST_METER: preserve(),
      AI_CREDITS_AUTHORITATIVE: preserve(),
      AI_CREDITS_SHADOW: preserve(),
      ALLOWED_HOSTS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      GEMINI_API_KEY: preserve(),
      GEMINI_LOCATION: preserve(),
      GEMINI_MODEL: "${{backend-django.GEMINI_MODEL}}",
      GEMINI_PROJECT: preserve(),
      GEMINI_SA_BASE64: preserve(),
      GEMINI_SERVICE_ACCOUNT_FILE: preserve(),
      GEMINI_USE_VERTEX: preserve(),
      JWT_SECRET_KEY: preserve(),
      LLM_PROVIDER: preserve(),
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "0 * * * *",
      startCommand: "sh /app/railway-judge-sampler-entrypoint.sh --heartbeat agent-judge-sampler",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const aiCostDashboardDaily = service("ai-cost-dashboard-daily", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      AI_COST_ARCHIVE_URI: preserve(),
      AI_COST_METER: preserve(),
      ALLOWED_HOSTS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      GEMINI_SA_BASE64: preserve(),
      GEMINI_SERVICE_ACCOUNT_FILE: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "15 6 * * *",
      startCommand: "sh /app/railway-ai-cost-dashboard-entrypoint.sh --days 1 --heartbeat ai-cost-dashboard-daily",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const aiCostDashboardMonthly = service("ai-cost-dashboard-monthly", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      AI_COST_ARCHIVE_URI: preserve(),
      AI_COST_METER: preserve(),
      ALLOWED_HOSTS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      GEMINI_SA_BASE64: preserve(),
      GEMINI_SERVICE_ACCOUNT_FILE: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "45 6 1 * *",
      startCommand: "sh /app/railway-ai-cost-dashboard-entrypoint.sh --last-month --heartbeat ai-cost-dashboard-monthly",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const aiCostDashboardWeekly = service("ai-cost-dashboard-weekly", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      AI_COST_ARCHIVE_URI: preserve(),
      AI_COST_METER: preserve(),
      ALLOWED_HOSTS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      GEMINI_SA_BASE64: preserve(),
      GEMINI_SERVICE_ACCOUNT_FILE: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "30 6 * * 1",
      startCommand: "sh /app/railway-ai-cost-dashboard-entrypoint.sh --days 7 --heartbeat ai-cost-dashboard-weekly",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const demoUserCleanup = service("demo-user-cleanup", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      OPENSEARCH_CA_CERT: "${{opensearch.OPENSEARCH_TLS_CA}}",
      OPENSEARCH_HOST: "${{opensearch.RAILWAY_PRIVATE_DOMAIN}}",
      OPENSEARCH_INDEX: preserve(),
      OPENSEARCH_PASSWORD: "${{opensearch.OPENSEARCH_APP_PASSWORD}}",
      OPENSEARCH_PORT: preserve(),
      OPENSEARCH_USERNAME: preserve(),
      OPENSEARCH_USE_SSL: preserve(),
      REDIS_URL: "${{Redis.REDIS_URL}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "0 3 * * *",
      startCommand: "python /app/manage.py cleanup_demo_users --heartbeat demo-user-cleanup",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const emailNotify = service("email-notify", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: preserve(),
      API_PUBLIC_BASE_URL: preserve(),
      BLIND_INDEX_KEYS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DEFAULT_FROM_EMAIL: preserve(),
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      EMAIL_BACKEND: preserve(),
      EMAIL_NOTIFICATIONS_ENABLED: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      FRONTEND_BASE_URL: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      REDIS_URL: "${{Redis.REDIS_URL}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
      RESEND_API_KEY: preserve(),
    },
    deploy: {
      cronSchedule: "*/5 * * * *",
      startCommand: "sh /app/railway-email-notify-entrypoint.sh --heartbeat email-notify",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const opensearchMaintenance = service("opensearch-maintenance", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      OPENSEARCH_CA_CERT: "${{opensearch.OPENSEARCH_TLS_CA}}",
      OPENSEARCH_HOST: "${{opensearch.RAILWAY_PRIVATE_DOMAIN}}",
      OPENSEARCH_PASSWORD: "${{opensearch.OPENSEARCH_APP_PASSWORD}}",
      OPENSEARCH_PORT: preserve(),
      OPENSEARCH_USERNAME: preserve(),
      OPENSEARCH_USE_SSL: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "0 5 * * *",
      startCommand: "sh /app/railway-opensearch-maintenance-entrypoint.sh --heartbeat opensearch-maintenance",
      restartPolicyType: "NEVER",
    },
  });
  const opensearchReindexer = service("opensearch-reindexer", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      AI_COST_METER: preserve(),
      ALLOWED_HOSTS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      EMBEDDING_PROVIDER: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      GEMINI_LOCATION: preserve(),
      GEMINI_PROJECT: preserve(),
      GEMINI_SA_BASE64: preserve(),
      GEMINI_SERVICE_ACCOUNT_FILE: preserve(),
      GEMINI_USE_VERTEX: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      OPENSEARCH_CA_CERT: "${{opensearch.OPENSEARCH_TLS_CA}}",
      OPENSEARCH_HOST: "${{opensearch.RAILWAY_PRIVATE_DOMAIN}}",
      OPENSEARCH_INDEX: preserve(),
      OPENSEARCH_PASSWORD: "${{opensearch.OPENSEARCH_APP_PASSWORD}}",
      OPENSEARCH_PORT: preserve(),
      OPENSEARCH_USERNAME: preserve(),
      OPENSEARCH_USE_SSL: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
      SEARCH_EMBEDDING_BATCH_SIZE: preserve(),
      VERTEX_EMBEDDING_DIMENSIONS: preserve(),
      VERTEX_EMBEDDING_MODEL: preserve(),
    },
    deploy: {
      cronSchedule: "*/10 * * * *",
      startCommand: "sh /app/railway-reindexer-entrypoint.sh --since-minutes 11 --catch-up --heartbeat opensearch-reindexer",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const opsAlertTick = service("ops-alert-tick", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: preserve(),
      BLIND_INDEX_KEYS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DEFAULT_FROM_EMAIL: preserve(),
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      EMAIL_BACKEND: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      OPENSEARCH_CA_CERT: "${{opensearch.OPENSEARCH_TLS_CA}}",
      OPENSEARCH_HOST: "${{opensearch.RAILWAY_PRIVATE_DOMAIN}}",
      // The capacity alert (MIP-2385) reads node stats and counts the alias: it logs in, and
      // needs the index name the other services use.
      OPENSEARCH_INDEX: preserve(),
      OPENSEARCH_PASSWORD: preserve(),
      OPENSEARCH_PORT: preserve(),
      OPENSEARCH_USERNAME: preserve(),
      OPENSEARCH_USE_SSL: preserve(),
      OPS_ALERT_EMAIL: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
      RESEND_API_KEY: preserve(),
    },
    deploy: {
      cronSchedule: "*/5 * * * *",
      startCommand: "sh /app/railway-ops-alert-tick-entrypoint.sh --heartbeat ops-alert-tick",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const reapStaleAgentRuns = service("reap-stale-agent-runs", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: preserve(),
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "0 * * * *",
      startCommand: "python /app/manage.py reap_stale_agent_runs --heartbeat reap-stale-agent-runs",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const reconcilePrDeliveries = service("reconcile-pr-deliveries", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: preserve(),
      BLIND_INDEX_KEYS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      // The GitHub App (MIP-2088): the cron redelivers the App webhook's failures. All off, and
      // all empty, until the switch is turned on for this service too.
      GITHUB_APP_CLIENT_ID: "${{backend-django.GITHUB_APP_CLIENT_ID}}",
      GITHUB_APP_CLIENT_SECRET: "${{backend-django.GITHUB_APP_CLIENT_SECRET}}",
      GITHUB_APP_ENABLED: "${{backend-django.GITHUB_APP_ENABLED}}",
      GITHUB_APP_ID: "${{backend-django.GITHUB_APP_ID}}",
      GITHUB_APP_PRIVATE_KEY: "${{backend-django.GITHUB_APP_PRIVATE_KEY}}",
      GITHUB_APP_SLUG: "${{backend-django.GITHUB_APP_SLUG}}",
      GITHUB_APP_WEBHOOK_SECRET: "${{backend-django.GITHUB_APP_WEBHOOK_SECRET}}",
      GITHUB_OAUTH_CLIENT_ID: preserve(),
      GITHUB_OAUTH_CLIENT_SECRET: preserve(),
      GOOGLE_OAUTH_CLIENT_ID: preserve(),
      GOOGLE_OAUTH_CLIENT_SECRET: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      REDIS_URL: "${{Redis.REDIS_URL}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "*/15 * * * *",
      startCommand: "python /app/manage.py reconcile_pr_deliveries --heartbeat reconcile-pr-deliveries",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const reminderTick = service("reminder-tick", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "api.genosai.dev,${{RAILWAY_PUBLIC_DOMAIN}}",
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      // The cache of the web service: the check of open huddles marks there which connections were
      // counted (MIP-4079). Without it a connection's minutes can count twice.
      REDIS_URL: "${{Redis.REDIS_URL}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
      WEBPUSH_MEDIA_BASE_URL: preserve(),
      WEBPUSH_VAPID_ADMIN_EMAIL: preserve(),
      WEBPUSH_VAPID_PRIVATE_KEY: preserve(),
      WEBPUSH_VAPID_PUBLIC_KEY: preserve(),
      // Push to the phone app (MIP-3487): a reminder that fires here reaches the phone too. Empty until
      // the Apple key is set on backend-django; all three or none.
      APNS_KEY_ID: "${{backend-django.APNS_KEY_ID}}",
      APNS_PRIVATE_KEY: "${{backend-django.APNS_PRIVATE_KEY}}",
      APNS_TEAM_ID: "${{backend-django.APNS_TEAM_ID}}",
      // The check of open huddles against LiveKit (MIP-3531). Off, and all empty, until huddles are
      // switched on; without these a call whose end was not told stays live. HUDDLES_ENABLED and the
      // three LIVEKIT_* all or none: with the switch on and one of them missing, no Django process
      // starts.
      HUDDLES_ENABLED: "${{backend-django.HUDDLES_ENABLED}}",
      // When a running call ends (MIP-3552). Empty is the default, here and on the web service.
      HUDDLES_END_CALLS_AT_PERCENT: "${{backend-django.HUDDLES_END_CALLS_AT_PERCENT}}",
      HUDDLES_MAX_CALL_HOURS: "${{backend-django.HUDDLES_MAX_CALL_HOURS}}",
      // The minutes of each plan are in TIER_QUOTAS (MIP-4074), which this replaces when it is set.
      TIER_QUOTAS_JSON: "${{backend-django.TIER_QUOTAS_JSON}}",
      // For all huddles together, and when the operator is alerted before it (MIP-3553).
      HUDDLES_TOTAL_MONTHLY_MINUTES: "${{backend-django.HUDDLES_TOTAL_MONTHLY_MINUTES}}",
      HUDDLES_WARN_AT_PERCENT: "${{backend-django.HUDDLES_WARN_AT_PERCENT}}",
      LIVEKIT_API_KEY: "${{backend-django.LIVEKIT_API_KEY}}",
      LIVEKIT_API_SECRET: "${{backend-django.LIVEKIT_API_SECRET}}",
      LIVEKIT_URL: "${{backend-django.LIVEKIT_URL}}",
      // The live update of the Inbox when a reminder is filed here (MIP-3439): without these the
      // open app showed it late. Set both or neither, as references to backend-django's.
      SOCKETS_INTERNAL_SECRET: "${{backend-django.SOCKETS_INTERNAL_SECRET}}",
      SOCKETS_INTERNAL_URL: "${{backend-django.SOCKETS_INTERNAL_URL}}",
    },
    deploy: {
      cronSchedule: "*/5 * * * *",
      startCommand: "sh /app/railway-reminder-tick-entrypoint.sh --drain-seconds 240 --heartbeat reminder-tick",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const scheduleTick = service("schedule-tick", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    // MIP-2460: this service runs the members' jobs, a skill run and a skill dashboard included, which
    // use the same agent loop and search as the web service. So it declares every variable a job reads;
    // each value is set on Railway as a reference to backend-django's (`${{backend-django.NAME}}`).
    // `origin/tests/test_railway_schedule_tick_env.py` fails when the code reads one that is not here.
    env: {
      // Every Django cron.
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: "${{backend-django.LOG_FORMAT}}",
      // The model: AI sentences (MIP-1293), AI dashboards and skill runs. The Vertex key file is written from
      // GEMINI_SA_BASE64 by railway-schedule-tick-entrypoint.sh. The CLAUDE_* values matter
      // only when LLM_PROVIDER says so.
      LLM_PROVIDER: "${{backend-django.LLM_PROVIDER}}",
      GEMINI_LOCATION: preserve(),
      GEMINI_MODEL: preserve(),
      GEMINI_PROJECT: preserve(),
      GEMINI_SA_BASE64: preserve(),
      GEMINI_SERVICE_ACCOUNT_FILE: preserve(),
      GEMINI_USE_VERTEX: preserve(),
      GEMINI_EXPLICIT_CACHE: "${{backend-django.GEMINI_EXPLICIT_CACHE}}",
      CLAUDE_API_KEY: "${{backend-django.CLAUDE_API_KEY}}",
      CLAUDE_MAX_TOKENS: "${{backend-django.CLAUDE_MAX_TOKENS}}",
      CLAUDE_MODEL: preserve(),
      // The cost meter and the credit rule: the same as the web service, or a scheduled run is not charged
      // and not stopped at zero credits.
      AI_COST_METER: preserve(),
      AI_CREDITS_AUTHORITATIVE: "${{backend-django.AI_CREDITS_AUTHORITATIVE}}",
      AI_CREDITS_SHADOW: "${{backend-django.AI_CREDITS_SHADOW}}",
      // The operator switches. Skills: off ("not set") fails every skill schedule (MIP-2045). AI sentences
      // (MIP-1210) and the AI summary of a dashboard page (MIP-2355) are off unless "true".
      GENOS_SKILLS: "${{backend-django.GENOS_SKILLS}}",
      GENOS_SKILLS_PUBLIC: "${{backend-django.GENOS_SKILLS_PUBLIC}}",
      HTML_NOTES: "${{backend-django.HTML_NOTES}}",
      REPORT_AI_DASHBOARDS: preserve(),
      REPORT_AI_SENTENCES: preserve(),
      // The spend controls a run checks before it calls a model: the emergency stop and the monthly limits
      // (RAILWAY_DEPLOY.md: set the same values here as on backend-django). Unset today means no limit.
      AI_AGENT_KILL_SWITCH: preserve(),
      AI_MONTHLY_BUDGET_JPY: preserve(),
      AI_TEAM_MONTHLY_CEILING_USD: preserve(),
      // The agent loop of a skill run: the same step budget, models and result sizes as in Spotlight.
      AGENT_EFFORT_LEVELS: "${{backend-django.AGENT_EFFORT_LEVELS}}",
      AGENT_TWO_TIER_LOOP: "${{backend-django.AGENT_TWO_TIER_LOOP}}",
      LLM_LOG_USAGE_METADATA: "${{backend-django.LLM_LOG_USAGE_METADATA}}",
      MCP_RESULT_LIMITS: "${{backend-django.MCP_RESULT_LIMITS}}",
      // Tools a skill run is offered: unset is off. The comments-waiting-on-me skill needs the first (MIP-2485);
      // the second lets list_uncompleted_todos look past today (MIP-2514).
      AGENT_INAPP_WAITING_COMMENTS_TOOL: "${{backend-django.AGENT_INAPP_WAITING_COMMENTS_TOOL}}",
      AGENT_TODO_DAYS_AHEAD: "${{backend-django.AGENT_TODO_DAYS_AHEAD}}",
      // What a scheduled skill reads and says in the app, and how long its searches wait (MIP-3709):
      // each was set on backend-django alone, so a job ran with the code's default.
      AGENT_CHAT_WRITE_TOOLS: "${{backend-django.AGENT_CHAT_WRITE_TOOLS}}",
      AGENT_CUSTOM_STATUS: "${{backend-django.AGENT_CUSTOM_STATUS}}",
      AGENT_HISTORY_RULES: "${{backend-django.AGENT_HISTORY_RULES}}",
      AGENT_LOCAL_TIMES: "${{backend-django.AGENT_LOCAL_TIMES}}",
      OPENSEARCH_QUERY_DEADLINE_S: "${{backend-django.OPENSEARCH_QUERY_DEADLINE_S}}",
      // A skill run's search: the index, and the embedder that turns the query into a vector.
      EMBEDDING_PROVIDER: "${{backend-django.EMBEDDING_PROVIDER}}",
      OPENAI_EMBEDDING_DIMENSIONS: "${{backend-django.OPENAI_EMBEDDING_DIMENSIONS}}",
      OPENAI_EMBEDDING_MODEL: "${{backend-django.OPENAI_EMBEDDING_MODEL}}",
      OPENSEARCH_CA_CERT: "${{backend-django.OPENSEARCH_CA_CERT}}",
      OPENSEARCH_HOST: "${{backend-django.OPENSEARCH_HOST}}",
      OPENSEARCH_INDEX: "${{backend-django.OPENSEARCH_INDEX}}",
      OPENSEARCH_PASSWORD: "${{backend-django.OPENSEARCH_PASSWORD}}",
      OPENSEARCH_PORT: "${{backend-django.OPENSEARCH_PORT}}",
      OPENSEARCH_USERNAME: "${{backend-django.OPENSEARCH_USERNAME}}",
      OPENSEARCH_USE_SSL: "${{backend-django.OPENSEARCH_USE_SSL}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
      // MIP-4105: repeating project tasks are made by this service. The same value as on backend-django.
      TASK_REPEATS_ENABLED: preserve(),
      // MIP-4133: a report filed here sends its notice to the open pages. The same value as on backend-django.
      NOTICE_ON_ROWS_ENABLED: preserve(),
      // MIP-4097: the weekly tidy report is written by this service. The same values as on backend-django.
      TIDY_MEANING_MIN_SCORE: preserve(),
      TIDY_REPORT_ENABLED: preserve(),
      VERTEX_EMBEDDING_DIMENSIONS: "${{backend-django.VERTEX_EMBEDDING_DIMENSIONS}}",
      VERTEX_EMBEDDING_MODEL: "${{backend-django.VERTEX_EMBEDDING_MODEL}}",
      // The shared cache (presence for web push, demo AI limits, spend limits).
      REDIS_URL: "${{backend-django.REDIS_URL}}",
      // The live update of a chat report and of the Inbox. Set both or neither: with the URL and no secret
      // the service does not boot (`_validate_transport`).
      SOCKETS_INTERNAL_SECRET: "${{backend-django.SOCKETS_INTERNAL_SECRET}}",
      SOCKETS_INTERNAL_URL: "${{backend-django.SOCKETS_INTERNAL_URL}}",
      // MIP-2355: a dashboard schedule saves its note from this service (`html_notes.save_page` pushes the page to
      // genos-collab). Without these two the note is saved to the database but an open note does not refresh.
      // The secret is the same value as on genos-collab and backend-django, and differs from JWT_SECRET_KEY.
      COLLAB_INTERNAL_SECRET: preserve(),
      COLLAB_INTERNAL_URL: preserve(),
      // The links a report posts into a chat.
      FRONTEND_BASE_URL: "${{backend-django.FRONTEND_BASE_URL}}",
      // No GITHUB_APP_* here (MIP-2460, 2026-11-27): the App stays off on this service, so its private key is
      // not copied to it. A scheduled skill's pull request tools use the owner's GitHub OAuth connection.
      // Sign in with Apple grants of deleted accounts that Apple has not taken yet are tried again by the
      // tick (`apple_signin.retry_revocations`). Without these two and APNS_TEAM_ID (below) they wait, and
      // the run turns red.
      APPLE_SIGNIN_KEY: "${{backend-django.APPLE_SIGNIN_KEY}}",
      APPLE_SIGNIN_KEY_ID: "${{backend-django.APPLE_SIGNIN_KEY_ID}}",
      // MIP-1333: "On your calendar" in a scheduled report refreshes the member's Google token with the OAuth client.
      GOOGLE_OAUTH_CLIENT_ID: "${{backend-django.GOOGLE_OAUTH_CLIENT_ID}}",
      GOOGLE_OAUTH_CLIENT_SECRET: "${{backend-django.GOOGLE_OAUTH_CLIENT_SECRET}}",
      // MIP-1374: a scheduled report's web push is sent from this service, and it is silently skipped without the VAPID keys
      // (`vapid_configured()` is false): the 17:00 recap of 2026-11-14 ran "ok" and no push arrived.
      WEBPUSH_MEDIA_BASE_URL: "${{backend-django.WEBPUSH_MEDIA_BASE_URL}}",
      WEBPUSH_VAPID_ADMIN_EMAIL: "${{backend-django.WEBPUSH_VAPID_ADMIN_EMAIL}}",
      WEBPUSH_VAPID_PRIVATE_KEY: "${{backend-django.WEBPUSH_VAPID_PRIVATE_KEY}}",
      WEBPUSH_VAPID_PUBLIC_KEY: "${{backend-django.WEBPUSH_VAPID_PUBLIC_KEY}}",
      // The same for the phone app (MIP-3487). Empty until the Apple key is set.
      APNS_KEY_ID: "${{backend-django.APNS_KEY_ID}}",
      APNS_PRIVATE_KEY: "${{backend-django.APNS_PRIVATE_KEY}}",
      APNS_TEAM_ID: "${{backend-django.APNS_TEAM_ID}}",
    },
    deploy: {
      cronSchedule: "*/5 * * * *",
      startCommand: "sh /app/railway-schedule-tick-entrypoint.sh --heartbeat schedule-tick",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const securityEventPrune = service("security-event-prune", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: preserve(),
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "30 3 * * *",
      startCommand: "python /app/manage.py prune_security_events --heartbeat security-event-prune",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const oauthClientPrune = service("oauth-client-prune", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: "${{backend-django.LOG_FORMAT}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "45 3 * * *",
      startCommand: "python /app/manage.py prune_oauth_clients --heartbeat oauth-client-prune",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const closedTeamPurge = service("closed-team-purge", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: "${{backend-django.LOG_FORMAT}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "30 4 * * *",
      startCommand: "python /app/manage.py purge_closed_teams --apply --yes --heartbeat closed-team-purge",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const scheduleReportPrune = service("schedule-report-prune", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: "${{backend-django.LOG_FORMAT}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "15 4 * * *",
      startCommand: "python /app/manage.py prune_schedule_reports --heartbeat schedule-report-prune",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const aiAppNoticePrune = service("ai-app-notice-prune", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      // MIP-1541: 04:30 UTC, between schedule-report-prune (04:15) and opensearch-maintenance (05:00).
      cronSchedule: "30 4 * * *",
      startCommand: "python /app/manage.py prune_ai_app_notices --apply --heartbeat ai-app-notice-prune",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const agentCallPrune = service("agent-call-prune", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      // MIP-2006: 04:40 UTC, after ai-app-notice-prune (04:30) and before opensearch-maintenance (05:00).
      cronSchedule: "40 4 * * *",
      startCommand: "python /app/manage.py prune_agent_calls --apply --heartbeat agent-call-prune",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });
  const webhookDeliver = service("webhook-deliver", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: preserve(),
      DATABASE_URL: "${{Postgres.DATABASE_URL}}",
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      cronSchedule: "*/5 * * * *",
      startCommand: "sh /app/railway-webhook-deliver-entrypoint.sh --drain-seconds 240 --heartbeat webhook-deliver",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });

  const retentionPurge = service("retention-purge", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: "${{backend-django.LOG_FORMAT}}",
      // The approved periods (MIP-728, MIP-1786): agent runs 180, email outbox 90, high-volume security rows 90.
      // Ken sets the values in Railway; a period left unset keeps the rows for ever.
      RETENTION_AGENT_RUNS_DAYS: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
      RETENTION_EMAIL_NOTIFICATION_EVENTS_DAYS: preserve(),
      RETENTION_SECURITY_EVENTS_HIGH_VOLUME_DAYS: preserve(),
      // MIP-2252, approved by Ken 2026-11-24 (same rule: unset = keep for ever):
      // agent step output 30, agent sessions 180, webhook deliveries 30, note versions 90,
      // task history bodies 30, task history 365, security event address and browser 90.
      RETENTION_AGENT_STEP_RESULTS_DAYS: preserve(),
      RETENTION_AGENT_SESSIONS_DAYS: preserve(),
      RETENTION_WEBHOOK_DELIVERIES_DAYS: preserve(),
      RETENTION_NOTE_VERSIONS_DAYS: preserve(),
      RETENTION_TASK_ACTIVITY_BODIES_DAYS: preserve(),
      RETENTION_TASK_ACTIVITIES_DAYS: preserve(),
      RETENTION_SECURITY_EVENT_NETWORK_DAYS: preserve(),
      // MIP-3705: who changed a project, a sprint, a label or a tag, 365.
      RETENTION_WORKSPACE_CHANGES_DAYS: preserve(),
      // MIP-3534: huddle records, 90 days after the call ended. Set it when huddles are switched on:
      // the privacy page states this period.
      RETENTION_HUDDLES_DAYS: preserve(),
    },
    deploy: {
      // MIP-2251: 04:00 UTC. Moved here from railway-retention-purge.toml (a service created after 2026-08-28 cannot use a toml).
      cronSchedule: "0 4 * * *",
      startCommand: "python /app/manage.py retention_purge --apply --heartbeat retention-purge",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });

  const housekeepingPrune = service("housekeeping-prune", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: "${{backend-django.LOG_FORMAT}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      // MIP-2251 (MIP-1787): 03:10 UTC. Dead tokens, revoked keys and connections, done invites, idle push subscriptions, resolved alerts.
      cronSchedule: "10 3 * * *",
      startCommand: "python /app/manage.py prune_housekeeping --apply --heartbeat housekeeping-prune",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });

  const apiKeyExpiryNotice = service("api-key-expiry-notice", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: preserve(),
      API_PUBLIC_BASE_URL: preserve(),
      BLIND_INDEX_KEYS: preserve(),
      DATABASE_URL: preserve(),
      DEFAULT_FROM_EMAIL: preserve(),
      DJANGO_DEBUG: preserve(),
      DJANGO_SECRET_KEY: preserve(),
      EMAIL_BACKEND: preserve(),
      FIELD_ENCRYPTION_KEYS: preserve(),
      FRONTEND_BASE_URL: preserve(),
      JWT_SECRET_KEY: preserve(),
      LOG_FORMAT: preserve(),
      REPORT_AND_BLOCK_ENABLED: preserve(),
      RESEND_API_KEY: preserve(),
    },
    deploy: {
      // MIP-795: 08:30 UTC daily. One email per API key, 14 days before it expires.
      cronSchedule: "30 8 * * *",
      startCommand: "python /app/manage.py notify_expiring_api_keys --apply --heartbeat api-key-expiry-notice",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });

  const tombstonePrune = service("tombstone-prune", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: "${{backend-django.LOG_FORMAT}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      // MIP-2251: 03:20 UTC. Empty tombstone rows of deleted messages.
      cronSchedule: "20 3 * * *",
      startCommand: "python /app/manage.py prune_old_tombstones --apply --heartbeat tombstone-prune",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });

  const memberMemorySweep = service("member-memory-sweep", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      ALLOWED_HOSTS: "${{backend-django.ALLOWED_HOSTS}}",
      BLIND_INDEX_KEYS: "${{backend-django.BLIND_INDEX_KEYS}}",
      DATABASE_URL: "${{backend-django.DATABASE_URL}}",
      DJANGO_DEBUG: "${{backend-django.DJANGO_DEBUG}}",
      DJANGO_SECRET_KEY: "${{backend-django.DJANGO_SECRET_KEY}}",
      FIELD_ENCRYPTION_KEYS: "${{backend-django.FIELD_ENCRYPTION_KEYS}}",
      JWT_SECRET_KEY: "${{backend-django.JWT_SECRET_KEY}}",
      LOG_FORMAT: "${{backend-django.LOG_FORMAT}}",
      REPORT_AND_BLOCK_ENABLED: preserve(),
    },
    deploy: {
      // MIP-2251: 03:25 UTC. MemberEvent (180 d) and MemberItemDay (365 d) of every member.
      cronSchedule: "25 3 * * *",
      startCommand: "python /app/manage.py prune_member_memory --apply --heartbeat member-memory-sweep",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });

  // genos-collab's orphan sweep (MIP-1823), a cron like the others here. Built from genos-collab,
  // not genos-api. DRY RUN unless the service variable COLLAB_SWEEP_DELETE is 1 or true (set by
  // hand in Railway, never in this file). Its PG_* reference backend-collab's own PG_* variables
  // (one database: Postgres), so no secret is written here. Runbook: genos-docs operations/COLLAB_ORPHAN_SWEEP.md.
  const collabOrphanSweep = service("collab-orphan-sweep", {
    source: github("genos-tech/genos-collab", { branch: "main", checkSuites: false, rootDirectory: "/" }),
    build: { buildEnvironment: "V3", builder: "NIXPACKS", buildCommand: "npm ci --omit=dev" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      COLLAB_SWEEP_DELETE: preserve(),
      DJANGO_BASE_URL: "${{backend-collab.DJANGO_BASE_URL}}",
      EXTERNAL_CRON_HEARTBEAT_TOKEN: "${{backend-django.EXTERNAL_CRON_HEARTBEAT_TOKEN}}",
      LOG_FORMAT: "${{backend-collab.LOG_FORMAT}}",
      PG_DATABASE: "${{backend-collab.PG_DATABASE}}",
      PG_HOST: "${{backend-collab.PG_HOST}}",
      PG_PASSWORD: "${{backend-collab.PG_PASSWORD}}",
      PG_PORT: "${{backend-collab.PG_PORT}}",
      PG_USER: "${{backend-collab.PG_USER}}",
    },
    deploy: {
      cronSchedule: "20 4 * * *",
      startCommand: "node cron-sweep-orphans.js",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });

  // MIP-2281: the three file-deleting purges. This container has no media volume, so it deletes
  // nothing: it asks backend-django, which runs them in a child process. The start command is a plain
  // script, not manage.py, so this service holds none of backend-django's keys: only the address and
  // FILE_PURGE_TRIGGER_TOKEN, the same value as on backend-django (declared in genos-platform).
  // FILE_PURGE_MODE on backend-django is the switch (unset = off).
  // No `--heartbeat`: backend-django records the run (ops_alerts.SERVER_BEAT_CRONS).
  // Runbook: genos-docs operations/FILE_PURGE.md.
  const filePurge = service("file-purge", {
    source: github("genos-tech/genos-api", { branch: "main", checkSuites: false }),
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { "asia-southeast1-eqsg3a": 1 },
    env: {
      DJANGO_BASE_URL: preserve(),
      FILE_PURGE_TRIGGER_TOKEN: "${{backend-django.FILE_PURGE_TRIGGER_TOKEN}}",
    },
    deploy: {
      // 04:50 UTC, after agent-call-prune (04:40) and before opensearch-maintenance (05:00).
      cronSchedule: "50 4 * * *",
      startCommand: "python /app/scripts/trigger_file_purge.py",
      restartPolicyType: "NEVER",
      limitOverride: { containers: { cpu: 0.5, memoryBytes: 500000000 } },
    },
  });

  return project("genos", { resources: [agentCallPrune, apiKeyExpiryNotice, agentJudgeSampler, aiAppNoticePrune, aiCostDashboardDaily, aiCostDashboardMonthly, aiCostDashboardWeekly, closedTeamPurge, collabOrphanSweep, demoUserCleanup, emailNotify, filePurge, housekeepingPrune, memberMemorySweep, oauthClientPrune, opensearchMaintenance, opensearchReindexer, opsAlertTick, reapStaleAgentRuns, reconcilePrDeliveries, reminderTick, retentionPurge, scheduleReportPrune, scheduleTick, securityEventPrune, tombstonePrune, webhookDeliver] });
});
