# Microsoft sign-in — one-time setup (15–20 min, no code)

After this, everyone with a **@gothamcapitalfunding.com** Microsoft account (the
same one they use for Outlook) can sign in to Deal Matcher with one click — no
per-rep list to maintain. Your account, Paul@gothamcapitalfunding.com, is the
only admin.

The team access code keeps working the whole time (and after) — nothing breaks
while you set this up. If sign-in isn't configured yet, the Microsoft button
simply doesn't appear.

---

## Part 1 — Register the app in Microsoft (10 min)

Your Microsoft accounts are managed through GoDaddy, which sometimes limits
which Microsoft admin screens you can reach. Try the direct route first; if it
works, you never need to talk to GoDaddy.

1. In a browser, go to **https://entra.microsoft.com** and sign in as
   **Paul@gothamcapitalfunding.com**.
   - If that page won't let you in, try **https://portal.azure.com** with the
     same account and search "App registrations" in the top bar.
   - If BOTH refuse ("you don't have permission" or endless redirects), skip
     to **Part 4 — the GoDaddy route** below, then come back here.
2. In the left menu: **Identity → Applications → App registrations** →
   **＋ New registration**.
3. Fill in:
   - **Name**: `Deal Matcher`
   - **Supported account types**: **"Accounts in this organizational directory
     only"** (single tenant — this is the setting that limits sign-in to your
     company; leave it alone).
   - **Redirect URI**: pick platform **Web**, and paste exactly:
     `https://dealmatcher-h1a1.onrender.com/auth/ms/callback`
4. Click **Register**.
5. You land on the app's Overview page. **Copy two values** (each has a copy
   icon):
   - **Application (client) ID** → this becomes `MS_CLIENT_ID`
   - **Directory (tenant) ID** → this becomes `MS_TENANT`
6. Left menu → **Certificates & secrets** → **＋ New client secret**:
   - Description: `dealmatcher`, Expires: **24 months** → **Add**.
   - **Copy the VALUE column immediately** (not "Secret ID") — it's shown only
     once. This becomes `MS_CLIENT_SECRET`.
   - Put a note in your calendar ~23 months out: make a new secret, update
     Render, done in 2 minutes.
7. Left menu → **API permissions**: **User.Read** (Microsoft Graph, delegated)
   should already be listed — that's all the app needs (it reads the signed-in
   person's name and email, nothing else). If you see a **"Grant admin consent
   for …"** button, click it once.

## Part 2 — Tell the server (5 min)

1. Render dashboard → **dealmatcher** service → **Environment** tab → add:

   | Key | Value |
   |---|---|
   | `MS_CLIENT_ID` | the Application (client) ID from step 5 |
   | `MS_CLIENT_SECRET` | the secret VALUE from step 6 |
   | `MS_TENANT` | the Directory (tenant) ID from step 5 |
   | `ADMIN_EMAILS` | `paul@gothamcapitalfunding.com` |

2. **Save changes** — Render restarts the service (~a minute).

`ADMIN_EMAILS` is who gets the master dashboard and deal-assignment powers.
It's a comma-separated list, so you can add a second admin later without a
code change: `paul@gothamcapitalfunding.com,other@gothamcapitalfunding.com`.

## Part 3 — Test it (2 min)

1. Open the app in a **private/incognito window** (so your existing session
   doesn't skip the lock screen).
2. You should now see **"Sign in with Microsoft"** above the access-code box.
3. Sign in as yourself → you should land on the **Master Admin Dashboard**
   with your name (and an Admin tag) in the top-right corner.
4. Have one rep try it → they land on their **own** dashboard, see only their
   own deals, and their name shows in the corner.

If a personal Microsoft account (or anyone outside the company) tries, the
sign-in bounces back with "that account couldn't sign in" — that's the tenant
restriction doing its job.

## Part 4 — the GoDaddy route (only if Part 1 blocked you)

GoDaddy resells Microsoft 365 and by default keeps the top-level Microsoft
admin role for itself, which can block the App registrations screen.

1. First try: **GoDaddy dashboard → Email & Office → Admin** — some GoDaddy
   plans expose a "Microsoft 365 admin center" link that opens
   admin.microsoft.com with enough rights. From there, search "App
   registrations" and continue at Part 1 step 2.
2. If not: contact **GoDaddy support** (chat or phone from your GoDaddy
   account) and say:

   > "I need Global Administrator access to my own Microsoft 365 / Entra ID
   > tenant so I can create an App Registration for an internal company
   > application. Please elevate my admin account or provide delegated
   > admin credentials."

   This is a routine request — they either grant your account the role or
   walk you through their process. It can take a day.
3. Until then, nothing is lost: the app runs exactly as before on the access
   code, and the Microsoft button stays hidden.

## Everyday management (after setup)

- **Add a rep**: nothing to do — any @gothamcapitalfunding.com account works.
- **Remove a rep**: disable their Microsoft account in GoDaddy/Microsoft 365
  (when they leave the company you'd do this anyway) — their sign-in stops
  working everywhere at once.
- **Sign everyone out of Deal Matcher at once**: change `API_TOKEN` in Render —
  code sessions AND Microsoft sessions all reset.
- **Their deals**: right-click any deal in the Vault → **Assign to rep…** to
  hand a leaving rep's deals to someone else (or to "Team").
