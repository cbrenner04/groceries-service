# groceries-service

## Disposable AWS staging

Run these commands from the service root with the Ruby bundle installed. Sign in with `gh auth login` on
GitHub.com using an account with Actions read and write access to `cbrenner04/groceries-service`.
Set your AWS CLI profile to the disposable staging account with `lightsail:GetInstances` in `us-east-1`.
The tasks use read-only AWS discovery. GitHub Actions performs provisioning, firewall changes and cleanup.

```bash
bundle exec rails staging:up
bundle exec rails staging:status
bundle exec rails staging:authorize
bundle exec rails staging:down
```

- **up** starts an interactive `micro_3_0` host, watches the workflow, then prints the run ID, expiry and
  [staging URL](https://staging.groceries-app.com). It uses `curl` and `https://checkip.amazonaws.com`
  to allow SSH from your current public IPv4. A retained host lasts up to 24 hours and incurs AWS charges.
  If a host already exists, the task leaves its release and SSH access unchanged.
- **status** shows any pending staging workflow and the discovered host state, run ID and expiry.
- **authorize** replaces the host's SSH allowlist with your current public IPv4. Use it after changing networks.
- **down** stops the identified run and watches cleanup. It does nothing if no staging host is found.

The host name and ownership tags supply the run ID and attempt. The tasks refuse ambiguous hosts or a competing
staging workflow, including a disposable rehearsal. If you interrupt a watch, the GitHub workflow continues.
Check its printed link and `staging:status` before retrying.

### Optional inputs

| Variable | Effect |
| --- | --- |
| `STAGING_REF` | Service branch, tag or commit to build. Defaults to the workflow revision. Automation always runs on the repository default branch. |
| `STAGING_BUNDLE` | Choose `micro_3_0` or `nano_3_0`. |
| `STAGING_SSH=false` | Start a browser-only host without looking up your IP. |
| `STAGING_IPV4` | Use one public IPv4 instead of automatic discovery for provisioning or authorization. |
| `STAGING_INTERACTIVE=false` | Run a smoke test with automatic teardown and no local SSH access. |
| `STAGING_RUN_ID` | Require the live host to match this exact `run-attempt` before proceeding. |

```bash
STAGING_REF=my-branch STAGING_SSH=false bundle exec rails staging:up
STAGING_RUN_ID=123456789-2 bundle exec rails staging:down
```

See the [AWS automation runbook](ops/aws/README.md) for workflow details and recovery steps.

## Deploy a tested release to AWS production

After the full local E2E suite passes against staging, run this from the service root.

```bash
bundle exec rails production:deploy
```

The task discovers the live staging run using the same Lightsail access as `staging:status`.
If staging has already been stopped, supply the exact tested run and attempt from your E2E output.
This skips AWS discovery and requires the retained GitHub artifacts to still be available.

```bash
STAGING_RUN_ID=123456789-2 bundle exec rails production:deploy
```

If another production run is queued, running or waiting for approval, the command prints its link and stops.
Otherwise compare the printed run ID, commit, artifact ID and SHA-256 with your test record. Type the exact
confirmation shown, for example `deploy 123456789-2`, to confirm the suite passed and start deployment.
Press Enter to cancel. This promotes the selected artifact without rebuilding from your checkout.

The task watches [Deploy AWS release](.github/workflows/deploy-aws-release.yml) on the default branch.
Follow the printed GitHub link for any required production approval. Before approving, compare the
workflow's selected release summary with the same test record. If the watch stops, check that run before retrying.
