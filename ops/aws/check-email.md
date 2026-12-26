# Verify Groceries email on Amazon SES

## Domain and delivery failures

Deploy [ses.yml](ses.yml) in `us-east-1`. Set `hosted_zone_id` to the ID of the
existing public Route 53 zone for `groceries-app.com`.

```sh
aws cloudformation deploy --region us-east-1 --stack-name groceries-ses \
  --template-file ops/aws/ses.yml --parameter-overrides PublicHostedZoneId="$hosted_zone_id" \
  --no-execute-changeset
```

Review and execute the change set, then compare the zone before and after
deployment. The stack adds the three Easy DKIM CNAME records.

```sh
aws sesv2 get-email-identity --region us-east-1 --email-identity groceries-app.com \
  --query '{Verified:VerifiedForSendingStatus,DKIM:DkimAttributes.Status,Signing:DkimAttributes.SigningEnabled,ConfigurationSet:ConfigurationSetName}'
aws sesv2 get-configuration-set --region us-east-1 --configuration-set-name groceries-transactional \
  --query SuppressionOptions
aws sesv2 get-configuration-set-event-destinations --region us-east-1 \
  --configuration-set-name groceries-transactional
```

Wait for `Verified=true`, `DKIM=SUCCESS` and signing enabled. Check that the
identity uses `groceries-transactional`, which suppresses hard bounces and
complaints for this mail stream and publishes aggregate delivery, bounce and
complaint counts in CloudWatch. Review the `AWS/SES` metrics in `us-east-1`
with dimension `ses:configuration-set=groceries-transactional`. When a
recipient reports a delivery problem, authorized operators can check that
address in the SES suppression list. Investigate the reason and confirm the
address and consent before removing any suppression entry. Keep recipient
details out of Git and shared logs.

## Request production access

In the SES account dashboard in `us-east-1`, request production access for
**Transactional** mail with application URL `https://groceries-app.com`.
Describe invitations initiated by users, password resets requested by account
holders, and notifications for shared grocery lists. Describe the configuration
set's bounce and complaint metrics, address suppression and operator review.
Use an AWS account contact that can respond to follow-up.

```sh
aws sesv2 get-account --region us-east-1 \
  --query '{Approved:ProductionAccessEnabled,Sending:SendingEnabled,Review:Details.ReviewDetails.Status}'
```

Wait for `Approved=true` and `Sending=true` before proceeding with live SMTP
verification. See [SES production access](https://docs.aws.amazon.com/ses/latest/dg/request-production-access.html).

## Prepare SMTP access

Use dedicated regional SMTP credentials backed by an IAM user with no console
access. Grant only `ses:SendRawEmail` on these resources:

- `arn:aws:ses:us-east-1:ACCOUNT_ID:identity/groceries-app.com`
- `arn:aws:ses:us-east-1:ACCOUNT_ID:configuration-set/groceries-transactional`

Use the `StringEquals` condition `ses:FromAddress` to allow
`no-reply@groceries-app.com` and `do-not-reply@groceries-app.com`. For a
disposable verification user, also require `ses:Recipients` to be present
with `Null: {"ses:Recipients": "false"}` and restrict it with
`ForAllValues:StringEquals` to the approved test inboxes and the two SES
simulator destinations listed below. Use separate credentials for deployment.
Store credentials in the operator's secret store and inject them only into the
intended process. Revoke the disposable user's key after verification.

From the sending environment, check STARTTLS including hostname and
certificate verification before SMTP authentication.

```sh
openssl s_client -starttls smtp -connect email-smtp.us-east-1.amazonaws.com:587 \
  -servername email-smtp.us-east-1.amazonaws.com \
  -verify_hostname email-smtp.us-east-1.amazonaws.com -verify_return_error </dev/null
```

For the isolated delivery test, use SMTP address
`email-smtp.us-east-1.amazonaws.com`, port `587`, and the corresponding
regional SMTP username and password. Require STARTTLS for the test client.
See [SES SMTP credentials](https://docs.aws.amazon.com/ses/latest/dg/smtp-credentials.html).

## Verify receipt and links

Render the three real Rails mailers in an isolated process with synthetic
records and production URL settings. Use only approved recipients and send
the rendered messages through authenticated SES SMTP. Keep normal staging
delivery on its local sink. For a test that redeems links, use a disposable
application and database with links pointing to that application.

| Message | Sender | Verify in the received email |
| --- | --- | --- |
| Invitation | `do-not-reply@groceries-app.com` | The HTTPS frontend invitation acceptance path and its invitation token |
| Password reset | `do-not-reply@groceries-app.com` | The HTTPS API password edit path, reset token and expected frontend redirect |
| Shared list notification | `no-reply@groceries-app.com` | The configured HTTPS application root |

Check the received headers for passing DKIM with `d=groceries-app.com` aligned
with the visible From domain for both senders. Record receipt and link
verification for each message. Redact addresses, message bodies and tokens in
shared evidence. Send separate synthetic probes to `bounce@simulator.amazonses.com`
and `complaint@simulator.amazonses.com` and check the corresponding CloudWatch
counts. The simulator does not add addresses to the suppression list, so verify
both suppression reasons from the configuration set.

### Check DMARC before production cutover

- Before relying on production inbox placement, publish a TXT record at
  `_dmarc.groceries-app.com` with `p=none`. Verify inbox receipt and DMARC PASS
  for both SES sender addresses and the Mailgun return path before enforcing
  `quarantine` or `reject`. In the step 12 trial, Gmail reported DKIM PASS for
  both senders and showed DMARC FAIL on messages sent while the domain had no
  DMARC record.
- With the default SES MAIL FROM domain under `amazonses.com`, DMARC alignment
  comes from the passing `groceries-app.com` DKIM signature. If cutover also
  calls for SPF alignment, use a custom MAIL FROM subdomain and verify its SPF
  record authorizes SES. The apex SPF record does not control SPF for that
  subdomain. See [SES DMARC alignment](https://docs.aws.amazon.com/ses/latest/dg/send-email-authentication-dmarc.html).

## Rehearse the Mailgun return path

Keep the existing Mailgun settings available. On an isolated production-mode
boot, set all four provider-neutral variables (`SMTP_ADDRESS`, `SMTP_PORT`,
`SMTP_USERNAME`, `SMTP_PASSWORD`) and confirm Rails selects SES. Remove all
four overrides together and restart that process. Confirm Rails selects the
same `MAILGUN_SMTP_SERVER`, `MAILGUN_SMTP_PORT`, `MAILGUN_SMTP_LOGIN` and
`MAILGUN_SMTP_PASSWORD` without printing values. If rehearsing transport,
send only to an approved inbox. Verify that a staging boot still uses
`127.0.0.1:1025` when its sink is configured and disables delivery if it is
missing. The mail configuration examples in `spec/config/mail_delivery_spec.rb`
cover provider selection, sink isolation and staging links.
