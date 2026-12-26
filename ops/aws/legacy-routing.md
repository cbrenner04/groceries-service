# Legacy API routing

## Client inventory as of December 26, 2026

- Published production web `index-Dw9kKw8V.js` on `groceries-app.com` and `www.groceries-app.com` calls
  `cjb-groceries.herokuapp.com`.
- Local iOS build `1.0 (1)` bundles `index-Dw9kKw8V.js` with client hostname `groceries-app.com` and API hostname
  `cjb-groceries.herokuapp.com`. Installed iOS versions and hostnames remain unverified.
- Archived staging web `9fb27ab1` (`index-DZW3dhIj.js`) on `staging.groceries-app.com` calls
  `cjb-groceries-staging.herokuapp.com`.
- Published staging web `index-D8DyC5sS.js` on `staging.groceries-app.com` calls `api-staging.groceries-app.com`.

## Compatibility gate

The published production web bundle and the local iOS build call the Heroku-owned hostname directly. Changing the
Groceries DNS records or the Caddy upstream cannot move requests sent to that hostname.

The browser is the supported client for this migration. Serve the legacy and stable hostnames from Heroku while the
browser API hostname changes. Retire cached browser builds that still target Heroku before moving production writes.
Rebuild iOS against the stable hostname separately before using it against the migrated service.

Test login, token refresh and a synthetic write through both hostnames while they share a backend. Complete the switch
and reversal rehearsal before enabling the stable production route.

## Staging rehearsal

On the disposable host, we rendered a temporary copy of the production proxy profile with
`api-staging.groceries-app.com` as the site, `cjb-groceries-staging.herokuapp.com` as the upstream, and
`groceries-production` as the import default. After validating and reloading that file, we simulated the AWS switch
by restoring the default staging route to `127.0.0.1:3300`. We reloaded the temporary Heroku staging proxy to reverse
the switch.

On [staging run 52005310553-1](https://github.com/cbrenner04/groceries-service/actions/runs/52005310553), the stable and
legacy hostnames both authenticated, rotated tokens and wrote to Heroku staging. After Heroku staging entered
maintenance and rejected a write with `503`, the stable hostname switched to AWS staging and wrote there. The earlier
Heroku row was absent on AWS. To reverse the trial, the stable hostname switched back while Heroku staging was still
in maintenance and rejected a write, then Heroku resumed service. Both hostname paths resumed writing to Heroku,
where the AWS-only row was absent. The synthetic Heroku records were removed.

## Production activation

Live production uses a copy of [`Caddyfile`](Caddyfile) with its last line rendered as `import groceries-production`.
This selects the production profile without a systemd override. It proxies `api.groceries-app.com` over verified HTTPS
to `cjb-groceries.herokuapp.com`. The repository file defaults to `groceries-staging`.

For the equivalent configuration with the repository file deployed verbatim, set
`Environment=GROCERIES_CADDY_SITE=groceries-production` under `[Service]` in a `caddy.service` drop-in. Validate the
Caddyfile with the same variable set. The live installation uses the literal import above.

The stable hostname redirected HTTP to HTTPS with `308`. Both production API hostnames matched for response status,
body and CORS. A synthetic account logged in, rotated tokens, created a list through the stable hostname and updated
the same list through the legacy hostname. The synthetic account and its generated records were removed. Both
production frontend domains continued to serve `index-Dw9kKw8V.js`.

Before publishing a browser build that uses the stable hostname, the operator can restore
`/etc/caddy/Caddyfile.before-legacy-routing` to `/etc/caddy/Caddyfile` and reload Caddy to return the stable hostname
to maintenance. Verify `503` from the stable hostname and `401` from an unauthenticated legacy API request.

## Step 22 handoff

`prepare-production.sh` installs its embedded maintenance-only Caddyfile with CORS and a `503` response. Re-running
host preparation reinstalls that configuration. To recover the Heroku proxy afterward, render the repository
Caddyfile with the production import, validate it and reload Caddy.

At Step 22 readiness, refresh the published bundle and API hostname inventory. Record the authoritative production
Caddy configuration and the recovery sequence in the cutover runbook. Before switching to local Puma, validate the
production hostname with `127.0.0.1:3300` as its upstream. Heroku currently supplies CORS through the proxy. With
local Puma, verify Rails supplies CORS for both production web origins, including preflight and exposed token headers,
with no duplicate headers added by Caddy. Verify rejection of an untrusted origin. Record when host preparation
should adopt the chosen production configuration, and scope any change to its embedded maintenance template separately.
