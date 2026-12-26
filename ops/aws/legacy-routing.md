# Legacy API routing

| Client | Version | Client hostname | API hostname |
| --- | --- | --- | --- |
| Published production web | `index-Dw9kKw8V.js` | `groceries-app.com`, `www.groceries-app.com` | `cjb-groceries.herokuapp.com` |
| Local iOS build | `1.0 (1)`, `index-Dw9kKw8V.js` | `groceries-app.com` | `cjb-groceries.herokuapp.com` |
| Installed iOS builds | Unverified | Unverified | Unverified |
| Archived staging web release | `9fb27ab1`, `index-DZW3dhIj.js` | `staging.groceries-app.com` | `cjb-groceries-staging.herokuapp.com` |
| Published staging web | `index-D8DyC5sS.js` | `staging.groceries-app.com` | `api-staging.groceries-app.com` |

## Compatibility gate

The published production web bundle and the local iOS build call the Heroku-owned hostname directly. Changing the
Groceries DNS records or the Caddy upstream cannot move requests sent to that hostname.

Before cutover, confirm that old clients have retired or approve a separate spec for a legacy path and verify it in
staging. Test login, token refresh and a synthetic write through both hostnames. Check the installed iOS builds as
part of that verification. Complete the switch and reversal rehearsal before enabling the stable production route.
