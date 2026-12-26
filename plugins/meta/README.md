# Meta Ads

Dapier uses the Meta Marketing API directly through Graph API v26.0. The `meta`
connection is backed by Dapier's shared, write-only credential store, like
Typefully. The CLI and the console's **Credentials → Meta Ads → Meta Ads tools**
use the same operator-gated API. The provider reports the system user and the
business and currency of each accessible ad account, when Meta returns them.

## Connect the ASL ad account

1. **Alexey or another admin of the ASL Meta business portfolio** opens
   [Meta for Developers → My Apps](https://developers.facebook.com/apps/).
   Create or use an app owned by that portfolio with the Marketing API use
   case and Ads Management Standard Access. In
   [Business Settings](https://business.facebook.com/settings/), select
   the portfolio that owns the Buildcamp ad account and confirm the app
   is listed under **Accounts → Apps**. Complete any access approval Meta
   requires for that app.
2. In **Users → System Users**, add a regular (employee) system user named
   **Dapier**. Under **Add assets**, assign the app with permission to
   generate a token, the target ad account with **Manage campaigns**
   (and reporting access), the Facebook Page with **Ads** access, and
   the dataset/pixel with access to view and use it. If the ad creative
   uses an Instagram identity, grant access to that asset too. In
   **Data Sources → Datasets**, check that the dataset is connected to that
   ad account. [Meta's system user asset permissions](https://developers.facebook.com/docs/business-management-apis/system-users/guides/permissions/)
3. In **Users → System Users → Dapier → Generate new token**, select the
   app and grant `ads_management`. Choose **Never** if Meta offers a
   non-expiring token for the app. A business admin should also open the
   owned ad account's [Custom Audience Terms](https://www.facebook.com/ads/manage/customaudiences/tos/)
   in Ads Manager and accept them as a human user before the first upload.
   [Meta's system user token guide](https://developers.facebook.com/docs/business-management-apis/system-users/install-apps-and-generate-tokens/)
   · [Custom Audience requirements](https://developers.facebook.com/docs/business-management-apis/system-users/)
4. **A Dapier operator** opens [Dapier](https://dapier.dtcdev.click) and goes to
   **Credentials → Meta Ads → Add**, then puts the generated value in
   **System-user access token**. If the app requires app-secret proof, the
   Meta app admin retrieves **App secret** from **App settings → Basic** and
   the Dapier operator stores it in the adjacent **App secret (optional)**
   field. If routing via DataOps secrets, transfer the token and optional
   secret through the approved secret handoff and pass them to
   `dapier credentials set meta --file -` through stdin. The input is the
   raw token, or a JSON object with `token` and optional `app_secret` when
   both values are needed. Dapier computes the proof server-side.
   [Meta's app-secret proof guide](https://developers.facebook.com/docs/graph-api/guides/secure-requests/)
5. Run `dapier meta whoami`, `dapier meta accounts`, and
   `dapier meta datasets --ad-account-id AD_ACCOUNT_ID`. Check the expected
   business, account name, currency and dataset. Capture just the account
   and dataset IDs for the ad setup.

A system-user token is the default because it represents Dapier and can be
restricted to the assigned business assets. A non-expiring token needs no
scheduled refresh and Meta can still revoke it. If Meta only offers a 60-day
system-user token, generate a replacement before expiry, save it using
**Replace** or the same CLI command, verify it with `whoami`, and revoke
the previous token in Meta. The same bearer-token field accepts a long-lived
user token as a fallback if it has the required scope and asset permissions.
That token follows the individual's Meta access and expiry and needs manual
replacement. Dapier performs no Meta OAuth exchange or automated refresh.

## Commands

```text
dapier credentials set meta --file TOKEN_FILE_OR_-
dapier connections test meta
dapier meta whoami
dapier meta accounts [--limit N] [--after CURSOR]
dapier meta datasets --ad-account-id ID [--limit N] [--after CURSOR]
dapier meta campaigns --ad-account-id ID [--limit N] [--after CURSOR]
dapier meta adsets --ad-account-id ID [--limit N] [--after CURSOR]
dapier meta ads --ad-account-id ID [--limit N] [--after CURSOR]
dapier meta audiences --ad-account-id ID [--limit N] [--after CURSOR]
dapier meta create-audience --ad-account-id ID --name NAME --customer-file-source SOURCE [--description TEXT]
dapier meta upload-audience --audience-id ID --file HASH_FILE_OR_-
dapier meta create-campaign --ad-account-id ID --file CAMPAIGN_JSON_OR_-
dapier meta create-adset --ad-account-id ID --file AD_SET_JSON_OR_-
dapier meta create-ad --ad-account-id ID --file AD_JSON_OR_-
```

All Meta commands return JSON. Account IDs may include the `act_` prefix.
Listing cursors come from the response's `after` field. The datasets command
uses Meta's ad-account pixels edge, which exposes pixels and pixel-backed
datasets, including Meta's consolidated dataset flag.
[Meta's dataset documentation](https://developers.facebook.com/docs/facebook-business-extension/fbe/guides/mbe-conversions-api/)

Use `USER_PROVIDED_ONLY` for customer data collected directly by the
advertiser. Meta also supports `PARTNER_PROVIDED_ONLY` and
`BOTH_USER_AND_PARTNER_PROVIDED`. The hash file must have one 64-character
hex SHA-256 email hash per line, with no header. Dapier accepts 1–10,000
entries per upload to an existing audience. For the 165-entry Buildcamp
seed, use the existing hashed file as one upload. Raw emails are rejected.
`num_received` is an ingestion receipt. Meta processes audience matches
separately. [Meta's Customer File Custom Audience guide](https://developers.facebook.com/docs/marketing-api/audiences/guides/custom-audiences/)

### Create paused objects

Run the three create commands in order and use each returned `id` in the
next file. Dapier forces `status: PAUSED` on all three creates. If a response
is lost, check the listing for the created object before retrying.

- **Campaign JSON** requires `name`, `objective` and `special_ad_categories`.
  Use an empty array only when no special ad category applies. An example
  objective is `OUTCOME_TRAFFIC`. Optional fields include `daily_budget`,
  `lifetime_budget`, `bid_strategy`, `buying_type`,
  `special_ad_category_country` and `is_adset_budget_sharing_enabled`.
- **Ad set JSON** requires `name`, `campaign_id`, `billing_event`,
  `optimization_goal` and `targeting`. Include the appropriate budget and
  schedule for the campaign. For a €500 lifetime budget on a EUR account
  at ad-set level, use `"lifetime_budget": 50000` and the intended
  `end_time`. Targeting can include both `geo_locations` and
  `custom_audiences: [{"id": "AUDIENCE_ID"}]`. Use `promoted_object` for
  objectives that require a dataset or other promoted asset.
- **Ad JSON** requires `name`, `adset_id` and `creative`. Supply
  `"creative": {"creative_id": "CREATIVE_ID"}` for an existing creative or
  an inline Meta creative object using assigned assets.

## Verification

The provider-load, credential API, CLI, account and pixel listings, audience
upload, and paused writes are covered by the Meta plugin lane with a mocked
Graph endpoint. Live Graph verification requires the ASL credential above.
The implementation and verification do not activate ads or use the Buildcamp seed.
