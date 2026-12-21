# Google Docs, Slides and Sheets: owner setup

Buds can read, create and edit Google Docs, Slides and Sheets once a workspace connects Google. Google features stay hidden until you turn the flag on (steps 6 and 9). Only you can do these steps: they need your Google and Render accounts.

Access is per file. The only Google permission requested is `drive.file` (plus `openid` and `email`). Aedrova can open only files someone picks with Google Picker on aedrova.com, and files a Bud creates in a Bud folder.

## Steps

1. **Create a Google Cloud project.** Open https://console.cloud.google.com, choose New project, and name it for Aedrova. Note the **project number** (Dashboard, Project info). It is the Picker app id.
2. **Enable five APIs.** In APIs & Services, Library, enable Google Drive API, Google Docs API, Google Slides API, Google Sheets API and Google Picker API.
3. **Set up the consent screen.** APIs & Services, OAuth consent screen. Choose External. Keep Publishing status on **Testing**. Add the scopes `openid`, `email` and `.../auth/drive.file`. Add each person who will try it under Test users.
4. **Create the OAuth client.** Credentials, Create credentials, OAuth client ID, type **Web application**. Add these Authorized redirect URIs (the callback is the same path every provider uses):
   - `https://aedrova.com/buds/oauth/google/callback`
   - `https://aedrova-beta-staging.onrender.com/buds/oauth/google/callback`
   Save the client ID and client secret.
5. **Create the Picker API key.** Credentials, Create credentials, API key. Under Application restrictions choose Websites (HTTP referrers) and add `https://aedrova.com/*` and `https://aedrova-beta-staging.onrender.com/*`. Under API restrictions choose Restrict key and select only the Picker API.
6. **Set the values on staging first.** In Render, open `aedrova-beta-staging` (Environment tab). It is the only staging service; there is no staging worker. Paste secrets there only, never in chat or Git:
   - `AEDROVA_GOOGLE_BUD_CLIENT_ID`: the OAuth client ID
   - `AEDROVA_GOOGLE_BUD_CLIENT_SECRET`: the OAuth client secret
   - `AEDROVA_GOOGLE_PICKER_API_KEY`: the Picker API key
   - `AEDROVA_GOOGLE_PICKER_APP_ID`: the project number from step 1
   - `AEDROVA_GOOGLE_DOCS_ENABLED`: `true` (config name `google_docs_enabled`, default off)
7. **Run the live test on staging.** Redeploy, connect Google with a test user, add a file with the Picker, ask a Bud to read it, then approve one edit.
8. **Repeat step 6 on production.** Set the same five values on both `aedrova-website` and `aedrova-bud-worker`, keeping the flag `false` for now.
9. **Turn the flag on in production** by setting `AEDROVA_GOOGLE_DOCS_ENABLED` to `true` on both services. Redeploy.

## While the app is unverified

- At most 100 test users.
- Google expires refresh tokens after 7 days, so people reconnect weekly.
- Google verification lifts both limits. It is a separate step you start later.

## What stays blocked until you finish

Nobody can connect Google, open the Picker or use a Google tool. The official Google icons also wait for your approval to download them (placeholders ship until then).
