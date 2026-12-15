// api-deejaytools as Railway Infrastructure as Code, applied by CI: a pull
// request into main that changes .railway/ is planned
// (.github/workflows/railway-plan.yml), and merging it plans again and
// applies (railway-apply.yml), refusing to remove anything unless the pull
// request is labelled allow-destroy. As mini-app-polis/infra applies
// Terraform. Nothing is applied from a workstation, and Railway itself does
// not read this file when it deploys. Replaces railway.json, which Railway
// never applied to this service and stops reading on 2026-12-01.
//
// Production only. Planned against any other environment it declares
// nothing, and a partial that owns nothing there changes nothing; the
// development service keeps the settings its dashboard holds. Development
// is not managed here because Railway refuses `railway config plan` with a
// development-scoped project token ("Unauthorized", even for a file that
// declares nothing) while the same plan works with a production one
// (Oct 2026). Add it back when Railway fixes that.
//
// A named partial: the ecosystem project holds services from several
// repositories, so this file manages api-deejaytools and nothing else.
// Removing the service from this file would delete it on the next apply.
//
// The service has no source, neither a branch nor an image: the canonical
// pipeline's deploy stage uploads the commit it built and tested, and
// Railway builds it from the Dockerfile. With no source Railway has nothing
// to deploy on its own, so the service changes only when the pipeline
// deploys it. (Pulling the pipeline's own image from GHCR would need
// registry credentials on the service, which Railway offers only on Pro.)
// No `source` is declared, so an apply leaves the service's source as it
// is; it was disconnected once on the dashboard.
//
// The start command is the image's CMD (Dockerfile), and is deliberately not
// declared here as well: two declarations are two to keep in step.
//
// Variables come from the service's own Doppler config (the
// api-deejaytools project's prd), synced to the service itself; no value
// lives in this file. Each is declared with preserve(), so an apply keeps
// what the sync wrote, and the next apply would remove one left out. Only
// the names the service reads are declared — the Settings fields in
// src/api_deejaytools/config.py and what mini_app_polis reads on its
// behalf. The database URLs are not in Doppler: they reference
// Postgres-deejaytools, and are kept as Railway has them. PORT is set on the
// service to 3001, the port the domain below sends traffic to. Without it
// Railway injects a PORT of its own (8080), the app listens there, the
// health check still passes and the domain answers nothing.
//
// The rest of the Settings fields the service reads in production are
// declared with preserve() too and are usually unset, so the code's default
// applies. To set one, add it to the service's own Doppler config, as a
// value of its own or a reference into the vault; its sync puts it on the
// service. Never set one on the service by hand.
// tests/unit/test_railway_variables.py fails when a Settings field is
// neither declared here nor listed there as deliberately left out.

import { defineRailway, preserve, project, service } from "railway/iac";

export const partial = "api-deejaytools";

const REGION = "us-east4-eqdc4a";

const SHARED = [
  "AWS_REGION",
  "BREVO_API_KEY",
  "DEEJAYTOOLS_API_PUBLIC_URL",
  "DEEJAYTOOLS_AUDIO_CHECKS_PER_DAY",
  "DEEJAYTOOLS_AUDIO_RECHECK_WAIT_HOURS",
  "DEEJAYTOOLS_CLERK_ISSUER",
  "DEEJAYTOOLS_CLERK_JWKS_URL",
  "DEEJAYTOOLS_CORS_ORIGINS",
  "DEEJAYTOOLS_STRIPE_EVENT_PRICE_ID",
  "DEEJAYTOOLS_STRIPE_SECRET_KEY",
  "DEEJAYTOOLS_STRIPE_WEBHOOK_SECRET",
  "DEEJAYTOOLS_WAVEFORM_PEAKS",
  "DEEJAYTOOLS_WORKER_COG_API_KEY",
  "DEEJAYTOOLS_WORKER_COG_API_KEY_PREVIOUS",
  "DEEJAYTOOLS_WORKER_QUEUE_URL",
  "DISCORD_WEBHOOK_URL_ACTIVITY",
  "DISCORD_WEBHOOK_URL_ERRORS",
  "ENVIRONMENT",
  "EVALUATION_QUEUE_PRODUCER_KEY_ID",
  "EVALUATION_QUEUE_PRODUCER_SECRET",
  "FEEDBACK_FROM_EMAIL",
  "FEEDBACK_TO_EMAIL",
  "GOOGLE_CREDENTIALS_JSON",
  "GOOGLE_DRIVE_PARENT_FOLDER_ID",
  "LOGGING_LEVEL",
  "SENTRY_DSN_APIS",
  "SHLABS_API_KEY",
  "TICK_SECRET",
  "TICK_SECRET_PREVIOUS",
];

export default defineRailway((ctx) => {
  const name = ctx.projectName ?? "mini-app-polis ecosystem";
  if (ctx.environment !== "production") {
    return project(name, { resources: [] });
  }

  const api = service("api-deejaytools", {
    // Railway builds what the deploy stage uploads, from the root
    // Dockerfile, whose CMD is the start command.
    build: { builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    replicas: { [REGION]: 1 },
    domains: [{ domain: "api.deejaytools.com", port: 3001 }],
    deploy: {
      healthcheckPath: "/health",
      healthcheckTimeout: 300,
      restartPolicyType: "ON_FAILURE" as const,
      restartPolicyMaxRetries: 10,
      limitOverride: { containers: { cpu: 4, memoryBytes: 4294967296 } },
    },
    env: {
      ...Object.fromEntries(SHARED.map((n) => [n, preserve()])),
      // Doppler's own names, which its sync writes beside the rest.
      DOPPLER_CONFIG: preserve(),
      DOPPLER_ENVIRONMENT: preserve(),
      DOPPLER_PROJECT: preserve(),
      // The names whose values the startup settings log may show; Doppler
      // writes it from mini-app-polis/infra, and mini_app_polis reads it.
      SETTINGS_ALLOWLIST: preserve(),
      // The commit the service runs, which GET /version reports. The
      // pipeline's deploy stage sets it at each deploy; it is not in Doppler.
      SOURCE_COMMIT: preserve(),
      DEEJAYTOOLS_DATABASE_URL: preserve(),
      // OPS-002: the schema-owning role's connection, read by
      // scripts/apply_migrations.py. Like the one above, a database URL.
      DEEJAYTOOLS_DATABASE_URL_MIGRATIONS: preserve(),
      PORT: preserve(),
      // uvicorn's worker count; the image defaults it to 2 (Dockerfile,
      // docs/OPERATIONS.md, "Workers and database connections").
      WEB_CONCURRENCY: preserve(),
      // The fallback for every Discord channel without its own webhook.
      DISCORD_WEBHOOK_URL: preserve(),
      // This service's own activity channel; unset, activity posts to the
      // shared DISCORD_WEBHOOK_URL_ACTIVITY.
      DEEJAYTOOLS_DISCORD_WEBHOOK_URL_ACTIVITY: preserve(),
      // Mutes the change feed without a deploy (docs/OPERATIONS.md).
      NOTIFY_DATA_CHANGES: preserve(),
      // Which events each environment posts (docs/OPERATIONS.md).
      DISCORD_NOTIFY_EVENTS: preserve(),
      // The scheduler's pace, and its off switch.
      TICK_INTERVAL_MS: preserve(),
      DISABLE_SCHEDULER: preserve(),
      // Which job types deejaytools-worker-cog runs; off unless set
      // (docs/OPERATIONS.md, "deejaytools-worker-cog").
      WORKER_DRIVE_JOBS: preserve(),
      WORKER_FOLDER_SWEEP: preserve(),
      WORKER_SONG_LENGTHS: preserve(),
      WORKER_AUDIO_CHECKS: preserve(),
      WORKER_WAVEFORMS: preserve(),
      WORKER_SONG_BUILDS: preserve(),
      // Unset in production, where the service never sleeps (idle.py).
      SLEEP_WHEN_IDLE: preserve(),
    },
  });

  return project(name, { resources: [api] });
});
