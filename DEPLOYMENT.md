# Deploying ShuttleSpeed

Three ways to run it for a team, from most hands-off to cheapest:

| | App runs on | Database | Cost | You look after |
|---|---|---|---|---|
| **A. Recommended** | Render web service | Supabase Postgres | Render Starter instance + Supabase (Free to try, Pro for real use) | Nothing day to day |
| **B. One provider** | Render web service | Render Postgres | Render instance + Render Postgres | Nothing day to day |
| **C. Office PC** | A Windows PC that stays on | SQLite file | Free | Keeping the PC on, backups, updates |

Check current prices on each provider's pricing page; they change.

> **Why not host the app on Supabase or Cloudflare?** Supabase runs databases and JavaScript functions, not Python web apps. Cloudflare Workers/Pages suit JavaScript and static sites, not a Flask app that reads 40 MB Excel files, builds PDFs and sends SMTP mail. Both are useful *alongside* the app: Supabase as the database, Cloudflare for the domain, Tunnel and Access.

---

## Before you start (all options)

1. **Code on GitHub:** `https://github.com/Saptarshi767/ShuttleSpeed` (keep it private).
2. **A mail account for invoices:**
   - **Gmail / Google Workspace:** turn on 2-Step Verification, then Google Account → Security → **App passwords** → create one. Host `smtp.gmail.com`, port `587`, security `starttls`. Gmail allows a few hundred messages a day, plenty for invoices.
   - **Brevo, Resend, Amazon SES** and similar: use the SMTP host, port and credentials they give you. You will usually need to verify your sending domain.
3. **A secret key:** any long random string. Render generates one for you; for option C run
   `python -c "import secrets; print(secrets.token_hex(32))"`.

The mail settings become this JSON, kept on **one line** when pasted into an environment variable:

```json
{"host":"smtp.gmail.com","port":587,"security":"starttls","username":"accounts@yourcompany.com","password":"abcd efgh ijkl mnop","from":"ShuttleSpeed Accounts <accounts@yourcompany.com>","cc":""}
```

---

## Option A: Render + Supabase

### 1. Create the database on Supabase

1. Sign in at <https://supabase.com> → **New project**.
2. **Name:** `shuttlespeed`. **Database password:** generate a strong one and save it in your password manager. **Region:** the closest to your users, e.g. *Mumbai (ap-south-1)* for India.
3. Wait until the project is ready (a minute or two).
4. Click **Connect** (top of the project page) → **Connection string** → choose **Session pooler**. Copy the URI. It looks like:
   ```
   postgresql://postgres.abcdefghijkl:[YOUR-PASSWORD]@aws-0-ap-south-1.pooler.supabase.com:5432/postgres
   ```
5. Replace `[YOUR-PASSWORD]` with the database password. If the password contains `@ : / ? # %` or spaces, URL-encode them (`@` → `%40`, `#` → `%23`, `/` → `%2F`, `:` → `%3A`), or reset the password to letters and digits only.

Use the **Session pooler**, not "Direct connection". The direct address is IPv6-only, and Render connects over IPv4. (The *Transaction pooler* on port 6543 also works; the app already turns off prepared statements for it.)

You don't need to create any tables: the app creates them on first start.

**Free vs Pro:** a Free project **pauses after a week with no activity**, and the app then fails to load until you press *Restore* in Supabase. Free also has no automatic backups. Move to **Pro** before real payment records go in.

### 2. Create the web service on Render

**Quickest: use the blueprint in this repo**

1. Sign in at <https://render.com> with GitHub.
2. **New → Blueprint** → pick the `ShuttleSpeed` repository → Render reads `render.yaml`.
3. Render asks for the values marked `sync: false`:
   - `DATABASE_URL`: the Supabase Session pooler URI from step 1.
   - `SHUTTLE_ADMIN_PASSWORD_HASH`: hash of the administrator's starting password (see *First sign-in*). Leave empty to set the password with **Forgot password** instead.
   - `SHUTTLE_MAIL_JSON`: the one-line mail JSON. On the **free** instance use an HTTPS provider (below); you can add it later.
   - `SHUTTLE_BASE_DOMAIN`: leave empty until the subdomains are set up (step 4).
4. **Apply.** The first build takes a few minutes.

The blueprint uses the **free** instance, one gunicorn worker with 4 threads (fits in 512 MB) and creates `admin@shuttlespeed.com` (`SHUTTLE_ADMIN_EMAIL`) as the administrator on first start. With the admin created, the first-run setup page stays closed.

**Free instance limits.** It sleeps after 15 minutes without visits; the next visit waits about a minute. It also **blocks outgoing SMTP** (ports 25/465/587), so Gmail SMTP will not work there. Use an email API over HTTPS instead, for example [Brevo](https://www.brevo.com) (free daily allowance, verify a single sender address) or [Resend](https://resend.com) (verify your domain):

```json
{"provider":"brevo","api_key":"xkeysib-...","from":"ShuttleSpeed Accounts <admin@shuttlespeed.com>","cc":""}
```

The same settings send invoices and the sign-in / password reset codes. Move to the Starter instance to keep it awake (SMTP then works too).

**Or set it up by hand:** **New → Web Service** → connect the repo, then:

| Setting | Value |
|---|---|
| Language | Python 3 |
| Branch | `main` |
| Build command | `pip install -r requirements.txt` |
| Start command | `gunicorn app:app --preload --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:$PORT` |
| Instance type | **Free** to start; **Starter** stays awake and allows SMTP. |
| Health check path | `/healthz` |

Then add these under **Environment**:

| Key | Value |
|---|---|
| `PYTHON_VERSION` | `3.13.1` |
| `SHUTTLE_SECRET_KEY` | a long random string (**Generate** button) |
| `SHUTTLE_SECURE_COOKIES` | `1` |
| `SHUTTLE_BEHIND_PROXY` | `1` |
| `DATABASE_URL` | Supabase Session pooler URI |
| `SHUTTLE_ADMIN_EMAIL` | `admin@shuttlespeed.com` |
| `SHUTTLE_ADMIN_PASSWORD_HASH` | hash of the starting password (optional) |
| `SHUTTLE_MAIL_JSON` | one-line mail JSON |
| `SHUTTLE_BASE_DOMAIN` | empty until step 4 |

Render's **Hobby** workspace ($0) is enough.

### 3. First sign-in

1. Make the starting-password hash on your PC (the password itself never goes to Render):
   ```powershell
   .venv\Scripts\python.exe -c "from werkzeug.security import generate_password_hash as h; import getpass; print(h(getpass.getpass()))"
   ```
   Paste the printed `scrypt:...` line into `SHUTTLE_ADMIN_PASSWORD_HASH`.
2. Open the `https://shuttlespeed-xxxx.onrender.com` address Render shows and sign in as `admin@shuttlespeed.com` with that password. You are asked to choose your own password straight away.
3. Check **Forgot password?** and **Email me a sign-in code** both deliver a code (needs `SHUTTLE_MAIL_JSON`).
4. **Payment rules:** check the rates and cut-offs. **Email** should say "… are sent from …".
5. Upload the vehicle file, trips and revenue, then add vendor emails, and add the team under **Users and access**.
6. Test with one payment to yourself: give one vehicle your own email as vendor email, press **Pay**, and check the invoice arrives. Void that payment afterwards if it wasn't real.

To make one email the **only** account (removing every other user, keeping their payments and uploads), run against the database:
```powershell
$env:DATABASE_URL = "<Supabase session pooler URI>"
.venv\Scripts\flask.exe --app app sole-admin admin@shuttlespeed.com
```

### 4. Subdomains on your own domain

The app runs on `shuttlespeed.in` (registered at GoDaddy, DNS on GoDaddy's `ns07/ns08.domaincontrol.com`). `shuttlespeed.com` is a separate site; leave its DNS alone. The admin mailbox `admin@shuttlespeed.com` is unaffected.

With `SHUTTLE_BASE_DOMAIN=shuttlespeed.in` the app splits itself over three hosts and keeps one sign-in across them (the cookie is set on `shuttlespeed.in`):

| Host | Pages |
|---|---|
| `auth.shuttlespeed.in` | sign in, email code, forgot / reset password, change password, sign out |
| `app.shuttlespeed.in` | dashboard, reports, trip ledger, payments, uploads, vehicles, routes, your account |
| `admin.shuttlespeed.in` | payment rules, users and access |

Visits to the wrong host, the bare domain or the `onrender.com` address are redirected to the right one (`/healthz` answers everywhere for Render's health check). In this mode the sign-in cookies are named `shuttle_accounts` and `shuttle_accounts_remember`, so cookies set by other sites on the same parent domain can't replace them.

1. In Render: service → **Settings → Custom Domains** → add `app.shuttlespeed.in`, `auth.shuttlespeed.in` and `admin.shuttlespeed.in`.
2. In GoDaddy: **Domain Portfolio → shuttlespeed.in → DNS → Add New Record**, one **CNAME** each for `app`, `auth` and `admin`, value `shuttlespeed-42pr.onrender.com` (the service's own address). Leave the existing records (`@`, `www`, `MX`, `TXT`, `NS`) as they are.
   - Records only count at the DNS provider the domain's **nameservers** point to (`Resolve-DnsName shuttlespeed.in -Type NS`).
   - On Cloudflare, keep the CNAMEs **DNS only** (grey cloud) until Render shows the certificates as issued.
3. When Render shows all three as verified, set `SHUTTLE_BASE_DOMAIN=shuttlespeed.in` in **Environment** and save (Render redeploys).

Optional: to make the bare `shuttlespeed.in` open the app too, use GoDaddy's free **Forwarding** (DNS → Forwarding → Domain) to `https://app.shuttlespeed.in`. It doesn't use a Render custom-domain slot.

Render's Hobby workspace includes 2 custom domains; each extra one is $0.25 a month. To stay at 2, keep the admin pages on `app.`: set `SHUTTLE_SUBDOMAINS=auth=auth,*=app` and add only `app.` and `auth.`.

### 5. Updating

Push to `main` and Render redeploys automatically. Database changes that later versions need are applied on start-up. Sign-ins survive deploys because `SHUTTLE_SECRET_KEY` stays the same.

### 6. Backups

- **Supabase Pro** takes daily backups (Database → Backups).
- **Your own copy at any time:** download the payment workbook from the app, or run `pg_dump` with the same connection URL:
  ```bash
  pg_dump "postgresql://postgres.abcdefghijkl:PASSWORD@aws-0-ap-south-1.pooler.supabase.com:5432/postgres" -Fc -f shuttlespeed.dump
  ```

---

## Option B: Render + Render Postgres

As option A, but in Render create **New → Postgres** in the same region as the web service. Copy its **Internal Database URL** into the web service's `DATABASE_URL`, and add `?sslmode=prefer` to the end. The app otherwise insists on SSL, which the internal connection may not offer. Render's Postgres plans include backups. Its free database expires after a limited time, so pick a paid plan for real use.

---

## Option C: an office PC + Cloudflare Tunnel

The app stays on SQLite on a Windows PC that is always on. Cloudflare Tunnel gives it a public HTTPS address without opening ports on the office router, and Cloudflare Access adds a login wall in front of it.

### 1. Install the app on the PC

Follow *Run it on your own computer* in [README.md](README.md), using a folder such as `C:\ShuttleSpeed`. Put the mail settings in `%USERPROFILE%\.shuttle\mail.json`.

### 2. Run it with the production server

Create `C:\ShuttleSpeed\start.ps1`:

```powershell
$env:SHUTTLE_SECRET_KEY    = "paste-a-long-random-string"
$env:SHUTTLE_SECURE_COOKIES = "1"
$env:SHUTTLE_BEHIND_PROXY   = "1"
Set-Location C:\ShuttleSpeed
.\.venv\Scripts\waitress-serve.exe --listen=127.0.0.1:8000 --threads=8 app:app
```

Make it start with Windows. In **Task Scheduler**, create a task:
- **Run whether user is logged on or not**.
- **Trigger:** *At startup*.
- **Action:** program `powershell.exe`, arguments `-NoProfile -ExecutionPolicy Bypass -File C:\ShuttleSpeed\start.ps1`.
- **Settings:** untick *Stop the task if it runs longer than…*.

It listens on `127.0.0.1` only, so nothing on the network can reach it except through the tunnel.

### 3. Cloudflare Tunnel

You need a domain whose DNS is on Cloudflare (free plan).

1. Cloudflare dashboard → **Zero Trust** → **Networks → Tunnels** → **Create a tunnel** → *Cloudflared* → name it `shuttlespeed`.
2. Choose **Windows**, and run the install command it shows in an **administrator** PowerShell on the PC. This installs `cloudflared` as a Windows service.
3. **Public hostname:** subdomain `accounts`, your domain, service **HTTP** → `localhost:8000`. Save.
4. `https://accounts.yourdomain.com` now reaches the app.

### 4. Cloudflare Access (strongly recommended)

1. **Zero Trust → Access → Applications → Add an application → Self-hosted**.
2. Domain: `accounts.yourdomain.com`.
3. Policy: **Allow**, rule *Emails*: list the accounts team's addresses (or *Emails ending in* `@yourcompany.com`).
4. People now get a one-time code by email before they even see the sign-in page.

### 5. Backups and updates

- **Backups:** each night, copy `C:\ShuttleSpeed\instance\shuttle.db` to OneDrive or another drive. Copy it while the app is stopped, or use `sqlite3 shuttle.db ".backup backup.db"`, which is safe while running.
- **Updates:**
  ```powershell
  cd C:\ShuttleSpeed
  git pull
  .\.venv\Scripts\pip install -r requirements.txt
  ```
  Then restart the scheduled task, or the PC.

---

## Moving existing data to a new deployment

A new deployment starts empty and asks you to create the administrator. Upload the vehicle, trip and revenue files again, and re-enter any changed payment rules. Payments recorded on another copy of the app are not carried over, so record new payments on one deployment only.

---

## Go-live checklist

- [ ] Signed in as `admin@shuttlespeed.com` and replaced the starting password; forgot-password and email-code sign-in deliver codes
- [ ] `SHUTTLE_SECRET_KEY` set and kept stable; `SHUTTLE_SECURE_COOKIES=1`; `SHUTTLE_BEHIND_PROXY=1`
- [ ] Database on a plan that does not pause and has backups (Supabase Pro / Render paid / nightly SQLite copy)
- [ ] Payment rules checked: fixed amounts, per-passenger rates, 10:00 / 15:30 cut-offs, billable statuses
- [ ] Invoice email shows as set up; a test invoice arrived and looked right
- [ ] Every vehicle has a vendor name and email (the Vehicles list shows "No vendor email" where missing)
- [ ] Other users added under **Users and access** with the right role
- [ ] Optional: custom domain and Cloudflare Access

---

## Troubleshooting a deploy

| Symptom | Likely cause and fix |
|---|---|
| Build fails on `psycopg` | Check `PYTHON_VERSION` is `3.13.x` (or 3.11+). The binary wheel needs no system packages. |
| `could not translate host name` / `Network is unreachable` | You used Supabase's *Direct connection*. Switch to the **Session pooler** URI. |
| `password authentication failed` | Wrong password in `DATABASE_URL`, or special characters not URL-encoded. |
| App fails to load days after setup | Supabase Free project paused. Restore it in Supabase, and upgrade to Pro. |
| Everyone is signed out after each deploy | `SHUTTLE_SECRET_KEY` is not set, so a new key is generated each time. |
| Sign-in works but you're immediately signed out | `SHUTTLE_SECURE_COOKIES=1` on a plain `http://` address. Use the `https://` URL, or unset it for local tests. |
| Upload of a big file times out | Keep `--timeout 120` in the start command; split very large workbooks. |
| Invoice email "failed: SMTPAuthenticationError" | For Gmail, use an **App password**, not the account password. |
| Invoice email "Not emailed: mail not set up" | `SHUTTLE_MAIL_JSON` is missing or not valid JSON (it must be one line, with `host` and `from`). |
| Invoice shows "Rs." instead of ₹ | The `shuttle/fonts` folder is missing from the deploy. Make sure it is committed. |
