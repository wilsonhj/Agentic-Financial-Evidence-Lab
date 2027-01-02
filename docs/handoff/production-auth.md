# Production authentication deployment notes

Issue #292 implements accepted ADR-0025's offline verifier. It does not provision
identities, enable hosted access, or certify the web application's login flow.

## Server configuration

- Set `FEL_AUTH_MODE=supabase` explicitly for production identity verification.
- Set `FEL_AUTH_ISSUER` to the exact HTTPS issuer in issued access tokens, without
  credentials, a query, fragment, or trailing slash. Hosted and self-hosted issuer
  paths can differ; copy the approved issuer configuration rather than guessing.
- `FEL_AUTH_AUDIENCE` defaults to `authenticated`; an override must match the
  intended access-token audience exactly. Audience arrays are rejected.

The single public-key endpoint is the configured issuer followed by
`/.well-known/jwks.json`. The API needs no Supabase signing secret or service-role
key to verify asymmetric ES256/RS256 tokens. Legacy HS256 tokens are unsupported;
there is no fallback to mock verification or another identity server. Missing or
invalid configuration fails closed. Mock mode remains available for the explicitly
accepted #108 evidence smoke and local fixtures; leaving the historical default
unset does not enable production identity verification.

Trusted identity administration must populate `app_metadata.org_id`. The verifier
requires UUID values for that organization and the token's `sub`, then normalizes
their spelling. It never reads `user_metadata` or falls back to top-level `org_id`.
The `memberships` table is authoritative: a verified candidate starts with the FEL
role `viewer`, and each request resolves its actual database role. A token's
`role` cannot grant application permissions. Tokens alone do not provision a user
or membership, and users may have multiple organization memberships.

## Runtime limits and failure behavior

Access tokens are limited to 16 KiB; key IDs to 128 UTF-8 bytes; a JWKS document
to 64 KiB and 32 public keys. Retrieval requests identity encoding and rejects
compressed responses, redirects, malformed documents, duplicate IDs and private
or symmetric key material. Claim validation requires `iss`, `aud`, `sub`, `exp`
and `iat`, checks optional `nbf`, and allows 30 seconds of clock skew. Numeric
dates must be finite integers, not strings or booleans.

One verifier is retained for the configured issuer/audience. A successful public
key set lives for at most 300 seconds. Every refresh attempt starts a 30-second
cooldown, including failures and initially empty or expired caches. Unknown key
IDs cannot create unbounded cache entries. Known, unexpired keys remain usable
during refresh or outage; expired keys are never used. Failed refreshes neither
extend the previous TTL nor publish a partial key set.

Key-service operations use one-second connect/read/write/pool timeouts and a
two-second elapsed budget checked around streamed chunks. These are not a hard
wall-clock deadline: a blocking transport operation, particularly OS DNS lookup,
can overshoot. Refresh-lock waiting is limited to one second, and key retrieval
does not hold a database connection.

Invalid tokens receive a safe `401 UNAUTHENTICATED`. A successful unexpired key
set with an unknown ID receives 401 during its refresh cooldown. An unavailable
key service with no usable key receives `503 AUTH_UNAVAILABLE`; failed refreshes
are not retried by each waiting request. Configuration failures also return safe
503 errors. Error responses contain no token, key material, or configured URL.

Restart the API processes to purge their key caches during rotation/revocation.
Supabase's upstream JWKS cache can add ten minutes of delay; a process restart
does not purge that upstream cache. Follow the issuer's documented rotation
procedure. This implementation does not promise immediate session/key revocation.
Already-open streams retain their original identity, while their existing batch
checks re-resolve database membership; reconnects verify the access token again.

## Hosted acceptance runbook

The remaining #292 acceptance is an operator-run proof against one reachable API
deployment. It proves request-time verification of a real Supabase user access
token; it does not prove browser signup/login, organization switching, public
session custody, immediate revocation, or the #324 BYOK flow.

### Supabase project preparation

1. Use the separately approved Supabase project; do not create or reuse one
   without integration-lead approval. Record only its project reference and
   publishable key names in the evidence, never secret values.
2. Open the project's JWT Keys page in the Supabase Dashboard (Project
   Settings → JWT Keys → JWT Signing Keys; the direct dashboard path is
   `/project/<project-ref>/settings/jwt`). The in-use signing key must be
   asymmetric `RS256` or `ES256`. `HS256` shared-secret keys and `EdDSA` keys
   are outside ADR-0025's accepted verifier policy. If the project is not
   already using a supported key, create a standby RSA or elliptic-curve key
   and rotate to it using Supabase's documented flow. Because Supabase caches
   the JWKS document at its edge for ten minutes and recommends waiting twenty
   minutes after standby-key creation or revocation, leave that settling time
   before acceptance.
3. Confirm, without copying private material, that
   `https://<project-ref>.supabase.co/auth/v1/.well-known/jwks.json` returns a
   JSON key set containing the trusted public signing keys. The API derives
   exactly this URL from `FEL_AUTH_ISSUER`.
4. Create or invite the acceptance user under Authentication → Users and
   confirm the user's email. Choose a dedicated FEL organization UUID. In the
   FEL application database (the hosted application database, not Supabase's
   `auth` schema), insert that UUID into `organizations` and insert a
   `(org_id, user_id)` row into `memberships` with the intended FEL role.
5. Set the same organization UUID in the Supabase user's trusted
   `app_metadata.org_id`. Use the Auth Admin API from a trusted server with
   the project's secret key, for example
   `supabase.auth.admin.updateUserById(userId, { app_metadata: { org_id } })`,
   or an equivalently approved dashboard/admin path. Never use `user_metadata`
   for this assignment. This provisioning secret is not an API runtime
   requirement and must not be deployed to the FEL API.
6. Sign in as the acceptance user or refresh their session so a newly issued
   access token contains the updated metadata. Inspect a local copy of the
   token claims without posting the token anywhere. Required shape for this
   acceptance: JOSE `alg` is `ES256` or `RS256` with nonempty `kid`; payload
   has exact string `iss`, exact string `aud` (`authenticated` unless the lead
   approves a different exact audience), UUID `sub`, finite integer `exp` and
   `iat`, and `app_metadata.org_id` matching the database organization UUID.
   Copy the token's exact `iss` string into the API configuration rather than
   guessing; hosted Supabase normally uses
   `https://<project-ref>.supabase.co/auth/v1`, but issuer paths can differ.

### API deployment configuration

Set these API environment variables through the approved deployment-secret
process:

- `FEL_DEPLOYMENT_MODE=public`
- `FEL_AUTH_MODE=supabase`
- `FEL_AUTH_ISSUER=<exact iss claim from the acceptance token>`
- `FEL_AUTH_AUDIENCE=authenticated` unless the approved token uses another
  exact audience
- the existing database, storage and port settings required by the hosting
  package

Do not set a Supabase signing secret, legacy JWT secret, or service/secret API
key on the FEL API for verification. If the target deployment is also the
#108 reader-smoke target, use a separate acceptance environment or coordinate
a cutover window: changing `FEL_DEPLOYMENT_MODE` and `FEL_AUTH_MODE` away from
`reader-smoke`/`mock` deliberately makes that exception smoke unavailable. The
acceptance URL must reach the API without a platform SSO/interstitial response;
use an approved protection-bypass mechanism or custom domain rather than
weakening deployment protection broadly.

### Opt-in acceptance harness

`apps/api/tests/test_supabase_auth.py` contains an explicitly opt-in harness.
It reads only existing configuration names plus the non-secret opt-in flag
`FEL_RUN_HOSTED_AUTH_ACCEPTANCE=1`. Supply the short-lived user access token
through the approved secret-input path; do not paste it into an issue, PR,
shell history, log, screenshot, or committed file. One safe interactive pattern
is `read -sr FEL_API_BEARER_TOKEN && export FEL_API_BEARER_TOKEN`, followed by:

```sh
export FEL_RUN_HOSTED_AUTH_ACCEPTANCE=1
export FEL_API_BASE_URL=https://<reachable-api-host>
export FEL_AUTH_ISSUER=<exact iss claim>
export FEL_AUTH_AUDIENCE=authenticated
.venv/bin/pytest apps/api/tests/test_supabase_auth.py -k hosted_supabase_acceptance
```

The harness preflights the token shape without trusting it, then checks:
`/health` returns 200; `/v1/workspaces` without a token returns 401; the real
token returns 200 (which also proves the database membership row for the
verified `sub`/`org_id` pair); a token with a mutated signature returns 401;
and no response echoes the access token. It does not print the token. Record
only the pytest result, deployment SHA, project reference, key algorithm, and
redacted status-code evidence.

Wrong issuer/audience, expired/early tokens, missing claims, algorithm/header
confusion, unknown and rotated keys, JWKS outage/bounds, database role lookup,
membership removal, and tenant anti-oracle behavior stay covered by the offline
generated-key and PostgreSQL tests. A passing hosted run is evidence for the
single configured issuer/project and deployment only; repeat it after changing
project, issuer, audience, signing-key algorithm, API deployment, or database.

Supabase references for the operator steps:
[JWT signing keys](https://supabase.com/docs/guides/auth/signing-keys),
[JWT use and JWKS](https://supabase.com/docs/guides/auth/jwts),
[JWT claims](https://supabase.com/docs/guides/auth/jwt-fields),
[user management and metadata](https://supabase.com/docs/guides/auth/managing-user-data),
[`updateUserById`](https://supabase.com/docs/reference/javascript/auth-admin-updateuserbyid), and
[password sign-in](https://supabase.com/docs/reference/javascript/auth-signinwithpassword).

## Acceptance and remaining rollout work

Offline tests generate disposable EC/RSA signing keys and inject HTTP transports.
PostgreSQL tests verify database roles, membership removal and tenant isolation.
Runtime and development locks include the cryptography extra; deployments use
the existing hash-verified `scripts/runtime/install.sh` workflow. The opt-in
harness above was validated end to end against a local API using a disposable
HTTPS JWKS service, generated ES256 key pair, and a synthetic token with the
documented Supabase claim shape; this local validation used no Supabase project
or credential and does not count as hosted acceptance.

Hosted issuer configuration, organization assignment and identity acceptance
require the separately approved environment and secret-delivery process. Preserve
#108's scoped mock-auth exception, #177's live acceptance conditions and the
canonical task ledger; this package does not clear those gates.
