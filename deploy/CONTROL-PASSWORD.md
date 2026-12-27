# Control password (lock on the server's buttons)

Without a password, anyone who finds the server address can press the control buttons:
stop/resume trading, change capital, reset the session, purge logs, flatten positions.
The control password locks all of them. Reading the dashboard, charts, status and the
live stream stays open.

The lock is **off until you set a password**. Deploying this code changes nothing by itself.

## Turn it on

1. Pick a password: 8–64 characters, only letters, digits, `-` and `_`
   (for example `Blue_Tiger_2027-nq`). Write it down somewhere safe.
2. GitHub → `jashuvawork/New-idea` → **Settings** → **Secrets and variables** → **Actions**
   → **New repository secret**. Name: `ADMIN_API_KEY`. Value: your password.
3. Run a deploy while the server is on (weekdays 03:30–16:00 IST, not during 09:15–15:30):
   GitHub → **Actions** → **Deploy to EC2** → **Run workflow**.
   The log shows `control password set`. The password itself is never printed.
4. Check: `https://api.jashuvatrade.xyz/api/deployment/status` →
   `flags.controlPasswordLock.enabled` is `true` (the password is never shown there).

## Using the website

The first time you press a control button (Stop, Resume, Reset, a refresh button), the
website asks for the password once and remembers it in that browser. If the password
changes, it asks again. Pressing Cancel does nothing; the server stays locked.

## Server scripts

`deploy/set-daily-capital.sh`, `deploy/set-execution-mode.sh` and the deploy / arm-live
workflows read the password from `/opt/nexusquant/env` and send it automatically.
Nothing changes in the morning capital routine.

## Change or remove it

- Change: update the `ADMIN_API_KEY` secret in GitHub, then run **Deploy to EC2**.
- Remove: delete the GitHub secret **and** remove the `ADMIN_API_KEY=` line from
  `/opt/nexusquant/env` on the server, then restart the backend. Deleting only the GitHub
  secret keeps the current password on the server (a deploy never wipes it).

## Also recommended (AWS console, Security Group)

- Do **not** close port **8000** yet: the website (Vercel, `vercel.json`) still reaches
  the server at `13.206.214.135:8000`. First point those rewrites at
  `https://api.jashuvatrade.xyz`, then close 8000.
- Limit port **22** (SSH) to your own IP, or close it and use SSM.
