# Website email sign-in activation

The new routes are disabled unless `AEDROVA_EMAIL_AUTH_ENABLED=true`. Use the
staging Supabase and Render services first. Leave production disabled until a
staging user has confirmed their email, signed in, and reset their password.

## Supabase project settings

1. Open **Authentication → Sign In / Providers → Email**. Enable Email, allow
   new users to sign up, and keep **Confirm email** enabled.
2. In **Authentication → URL Configuration → Redirect URLs**, add the website's
   `/auth/confirmed` and `/auth/reset` URLs. For the confirmation endpoint
   also allow each exact `?plan=` variant named below. Use
   `https://aedrova-beta-staging.onrender.com` for staging and
   `https://aedrova.com` for production, matching the Render service's
   configured origin.
   - `free`
   - `pro_monthly`
   - `pro_annual`
   - `power_monthly`
   - `power_annual`
3. Open **Authentication → Emails → Templates**. Keep the desktop one-time
   code and the existing branding. Select a website-specific button link
   when Supabase supplied the website redirect.

For **Confirm sign up**, set the button's `href` using this example, with the
correct origin for the project:

```gotemplate
{{ $web := "https://aedrova.com/auth/confirmed?plan=" }}{{ if and (ge (len .RedirectTo) (len $web)) (eq (slice .RedirectTo 0 (len $web)) $web) }}{{ .RedirectTo }}&amp;token_hash={{ .TokenHash }}{{ else }}{{ .ConfirmationURL }}{{ end }}
```

For **Reset password**, use this conditional on the existing reset button
and retain the current reset template and `{{ .Token }}` desktop code:

```gotemplate
{{ if eq .RedirectTo "https://aedrova.com/auth/reset" }}{{ .RedirectTo }}?token_hash={{ .TokenHash }}{{ else }}{{ .ConfirmationURL }}{{ end }}
```

4. For delivery to beta testers, verify the sending domain with the chosen
   transactional email provider. In **Authentication → Emails → SMTP
   Settings**, enter its SMTP credentials and set the sender to
   `no-reply@aedrova.com`. Turn off link tracking for auth email.
5. In **Render → Environment** for staging, set
   `AEDROVA_EMAIL_AUTH_ENABLED=true` once the staging code is deployed and the
   settings above are active. Open **Sign up**, select a plan, and open the
   confirmation link in a different browser. Check that the plan appears on
   the account page. Then test **Forgot password**, sign in with the new
   password, and check a desktop reset still shows its code. Repeat the
   configuration for production after staging passes.

Checkout remains subject to the existing price and AI allowance approval.
