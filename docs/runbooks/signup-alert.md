# Sign-up alert wording

The "NBHD sign-up bounce" alert is a log alert rule in Azure Monitor (`rg-nbhd-prod`,
`workspace-rgnbhdprodneyk`). It is not created from this repo, so its wording is kept
here. Changing the rule changes production: ask MJ first, and leave its query, schedule
and threshold alone.

**Name:** `NBHD: someone couldn't sign up`

**Description:**

```
Someone tried to sign up or sign in and was stopped.
Once: ignore it. The same reason twice in a day: fix it.

The "reason" below means:
active_email_match, link_required: used Sign in with Apple, but that email already has an account
duplicate_email: that email already has an account
weak_password: the password was too weak
invite_code: the invite code was missing or wrong
email_unavailable: Apple did not share an email address
native_signin_only: no account yet for that Apple ID
invalid_request: the app sent an incomplete sign-in request
unexpected: something broke on our side, so look into it now
```
