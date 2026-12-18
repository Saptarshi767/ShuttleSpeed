# ShuttleSpeed vehicle accounts

A small web app for a shuttle operator's accounts team. It reads the trip exports, works out what every vehicle is owed for each day, records payments to vendors, and emails each vendor a PDF invoice.

- **Pricing, per vehicle per day.** Fixed vehicles get a fixed amount a day (default ₹3,500), split in half: one half for the first trip and one for the last (₹1,750 + ₹1,750). Each half is paid only if that trip is on time: the first must start by the morning cut-off and the last after the evening one (set to 10:35 AM and 4:00 PM; a fresh install starts at 10:00 AM and 3:30 PM). A first or last trip outside its time, and every trip in between, is paid per passenger (default ₹70). A day with one trip gets one half if that trip is on time. The Payment rules page lists the rules in the order they are applied. Capacity vehicles, and every vehicle above 27 seats, are paid per passenger on every trip (default ₹75). All amounts and cut-offs can be changed on the Payment rules page. Times are shown on the 12-hour clock, in IST.
- **Special cases.** In the Trip ledger, **Pay rule** sets one trip to fixed (its start time is not checked), capacity-wise or no payment, with a reason. Each change is in the audit log.
- **Extra amounts.** **Extra amounts** adds an amount, with a reason and a date, to a vehicle. While pending it is in the vehicle's total on every page (Vehicles, report, Excel, statement, Pay) and goes into the vehicle's next payment, whatever its date, the way a waiting fine is deducted from it. Once paid it belongs to that payment's dates. The invoice and billing email list it. Voiding the payment makes it pending again.
- **Correcting a vendor email.** A payment's page has **Correct the vendor email**: it fixes the address on the invoice (and optionally the vehicle and the vendor's other vehicles) and can email the invoice again. On the Vehicles list, tick vehicles and enter an email to set it on all of them.
- **Upload Excel, download Excel.** Upload the vehicle sheet, the trip export and (optionally) the revenue export. Download a payment workbook with a trip-by-trip audit sheet.
- **Paid and pending.** Each vehicle shows its payout, how much is paid and how much is pending. **Pay** records the payment, creates an invoice (`INV-YYYYMM-0001`) and emails the PDF to the vendor.
- **Passengers.** Per-passenger pay counts the actual passengers from the revenue file (Time Wise Data: the admin-revenue bookings, the same numbers as its Sheet1 pivot), not the trip file's Seats Booked. Uploading the Time Wise workbook (or just Sheet1) sets each trip's actual count; trips with no bookings that day count 0. A trip with no revenue upload yet uses its seats booked. The basis can be changed on **Payment rules → Count passengers using**.
- **Saturday slab.** On Saturdays a fixed vehicle's fixed amount (half for the first trip, half for the last) is ₹2,000–₹3,000 only: the vehicle's own Saturday amount, or the Saturday default (₹2,000), always kept inside the slab. Middle trips and capacity vehicles are paid as on other days. The slab and default are on **Payment rules**.
- **Vendor filter.** Vehicles, Payment report (and its Excel), Trip ledger, Payments and Fines can be narrowed to one vendor.
- **Fines.** **Fines imposed** records a fine on a vehicle (date, reason, amount, details) and can email the vendor a fine notice. Waiting fines are deducted from the vehicle's next payment (each can be unticked on the Pay page). Administrators keep the list on **Fine reasons**, each with a usual amount. Voiding a payment puts its fines back to waiting.
- **TDS.** Each vehicle has a vendor type: Individual (1%), Partnership (2%) or Proprietorship (1%); the slab is editable on **Payment rules**. TDS is taken on the gross billing, before fines, rounded to the rupee. Net paid = gross billing - fines - TDS, shown on the Pay page, invoice PDF and billing email.
- **Billing email.** Each payment sends an HTML email with the billing summary, the fines deducted and the TDS, plus the invoice PDF. The **Billing email** on Payment rules is shown in it, copied on it and used for replies. **Preview email** on a payment shows exactly what the vendor gets.
- **No pay.** Any trip can be marked "no pay" in the Trip ledger until its day is paid. Paid days are locked so they always match the invoice; an administrator can void a payment to unlock them.
- **Users.** Sign in with email or phone number and a password, or with a 6-digit code emailed to you. **Forgot password** emails a reset code.
- **Roles and permissions.** Each user has one role. On **Users and access → Roles and permissions** an administrator ticks, per role, which tabs it sees and which actions it may take (21 permissions, e.g. Record payments, Void payments, Delete vehicles). Hidden tabs are also blocked if typed in (`shuttle/rbac.py`). Built in: Administrator (everything, and the only role that manages users and roles) and Accounts staff; add any others (Viewer, Supervisor, ...).
- **Change requests (administrator approval).** Every change a user who is not an administrator makes, on any tab (vehicles, trips, uploads, payments, fines, extra amounts, payment rules, ...), waits for an administrator's approval. It is tried out first without saving: a mistake is shown at once and never sent; otherwise it is stored with what it would change (before → after) and the uploaded file, if any. Administrators see it under the bell and on **Approvals → Change requests**, with **Approve** (applies it exactly as sent, as that user) and **Reject** (optional reason). The user who sent it sees the answer under the bell. Administrators' own changes apply straight away (`shuttle/approvals.py`).
- **Email banner.** Every billing email starts with a "Payment sent!" picture with the ShuttleSpeed logo and that payment's details (vendor, vehicle, invoice, gross billing, amount paid, date, period, payment mode, UTR, TDS); every fine notice with a "Fine imposed" one. Its bottom line shows the YouTube, Facebook and Instagram icons with "Follow us" and the website; the email links each page just under the picture. The addresses are on Payment rules. It is a PNG the vendor's mail program loads from a signed address (`/email/banner/<token>.png`), because mail programs do not show SVG. The **Payment mode** (NEFT, RTGS, IMPS, UPI, cheque, cash) is chosen on the Pay page.
- **Bulk delete.** Tick vehicles on the Vehicles tab and press **Delete selected** (needs the Delete vehicles permission). Their trips, payments and fines are kept.
- **Delete data (administrators only).** Administration → **Delete data** permanently removes chosen data (trips, optionally for some dates only; payments; fines; vehicles; routes; upload history). It needs the administrator's password and the word DELETE typed in, then a final confirmation listing the counts. The server refuses anyone who is not an administrator with a 403, whatever the request, and five wrong passwords lock it for 10 minutes. **Download backup** saves every table to Excel first. Users, roles, rules and fine reasons are never deleted.
- **Audit log (administrators only).** Every data deletion, refused attempt, trip / vehicle / route deletion, payment void and fine cancellation is recorded with who, when (IST), from which address and what.

Deploying for a team: see **[DEPLOYMENT.md](DEPLOYMENT.md)** (Render + Supabase, or an office PC with Cloudflare Tunnel).

---

## Run it on your own computer

You need **Python 3.11 or newer** (3.13 is what it is developed on) and **Git**.

### Windows (PowerShell)

```powershell
git clone https://github.com/Saptarshi767/ShuttleSpeed.git
cd ShuttleSpeed
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -r requirements.txt
python app.py
```

### macOS / Linux

```bash
git clone https://github.com/Saptarshi767/ShuttleSpeed.git
cd ShuttleSpeed
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open **http://127.0.0.1:5000**.

### First run

1. The first visit opens **Create the administrator**. Enter your name, an email and/or phone number, and a password (at least 8 characters, with a letter and a number). This screen only appears while there are no users.
2. Go to **Upload files** and upload these, in order:

   | Step | What | Usual workbook / sheet |
   |---|---|---|
   | 1 | Vehicle configuration | Payment File → *Raw File* or *Sheet2*, or the app's template |
   | 2 | Trip data | Trip Wise Data → *admin-trips* |
   | 3 | Revenue (optional) | Time Wise Data → *admin-revenue* |

   The right sheet and header row are found automatically. Uploading the same file again updates trips instead of duplicating them.
3. Add vendor details (name, email, phone) to each vehicle, either on the vehicle page or with the **vehicle template** columns `Vendor Name`, `Vendor Email`, `Vendor Phone`. The invoice is emailed to that address.
4. Open **This period** for the settlement, then **Vehicles** to see paid and pending amounts and press **Pay**.

### Let other people on your network use it

By default the app only listens on your own computer. To let colleagues on the same office network connect:

```powershell
$env:HOST = "0.0.0.0"; python app.py        # Windows
HOST=0.0.0.0 python app.py                    # macOS / Linux
```

They open `http://<your-computer's-IP>:5000`. Windows Firewall will ask to allow Python; allow it on **private** networks only. This is still the development server: fine for a few people in an office, not for the internet. For that, see [DEPLOYMENT.md](DEPLOYMENT.md).

### A production server on your own machine

```powershell
waitress-serve --listen=127.0.0.1:8000 app:app                                 # Windows
```
```bash
gunicorn app:app --preload --workers 2 --timeout 120 --bind 127.0.0.1:8000    # macOS / Linux
```

---

## Sending invoice emails

Until email is set up, **Pay** still records the payment and creates the invoice. The email is saved as a file in `instance/outbox/<invoice>.eml` instead of being sent, and the payment shows "Not emailed: mail not set up". Use **Email invoice** on the payment page after setting up email.

**On your own computer**, create this file (the folder sits outside the project, so the password is never committed):

- Windows: `%USERPROFILE%\.shuttle\mail.json`
- macOS / Linux: `~/.shuttle/mail.json`

```json
{
  "host": "smtp.gmail.com",
  "port": 587,
  "security": "starttls",
  "username": "accounts@yourcompany.com",
  "password": "your app password",
  "from": "ShuttleSpeed Accounts <accounts@yourcompany.com>",
  "cc": ""
}
```

- `security` is `starttls` (port 587), `ssl` (port 465) or `none`.
- `cc` is optional, for example your own accounts inbox so you keep a copy.
- **Gmail / Google Workspace:** turn on 2-Step Verification, then create an **App password** (Google Account → Security → App passwords) and use it as `password`. Your normal password will not work.
- The file is read on every send, so you don't need to restart. **Payment rules → Invoice email** shows whether it is picked up.

**On a host** (Render etc.), put the same JSON on one line in the `SHUTTLE_MAIL_JSON` environment variable. It takes priority over the file.

---

## Configuration

Everything is optional for local use. See [`.env.example`](.env.example). The app does not load `.env` files itself, so set these in your terminal or your host's settings.

| Variable | Default | What it does |
|---|---|---|
| `SHUTTLE_SECRET_KEY` | generated into `instance/secret_key` | Signs sign-in cookies. Set it on any host, and keep it stable or everyone is signed out. |
| `DATABASE_URL` | SQLite at `instance/shuttle.db` | Postgres URL, e.g. from Supabase. `postgres://` and `postgresql://` are both accepted; SSL is turned on unless the URL says otherwise. |
| `SHUTTLE_SECURE_COOKIES` | off | `1` when served over HTTPS. |
| `SHUTTLE_BEHIND_PROXY` | off | `1` behind Render, Cloudflare Tunnel or another reverse proxy, so client IPs and HTTPS are seen correctly. |
| `SHUTTLE_MAIL_JSON` | none | Mail settings as JSON (see above). SMTP, or `{"provider": "brevo" \| "resend", "api_key": "...", "from": "..."}` to send over HTTPS. Also used for sign-in and password reset codes. |
| `SHUTTLE_MAIL_CONFIG` | `~/.shuttle/mail.json` | A different path for the mail file. |
| `SHUTTLE_ADMIN_EMAIL` | none | Creates this administrator on start-up if it doesn't exist, and closes the first-run setup page. |
| `SHUTTLE_ADMIN_PASSWORD_HASH` | none | Werkzeug hash of the admin's starting password; it must be changed at first sign-in. Without it, use **Forgot password**. |
| `SHUTTLE_BASE_DOMAIN` | none | e.g. `shuttlespeed.in`: serves sign-in on `auth.`, admin pages on `admin.` and the rest on `app.` (see DEPLOYMENT.md). |
| `SHUTTLE_SUBDOMAINS` | `auth=auth,admin=admin,*=app` | Which blueprint goes on which subdomain. |
| `HOST`, `PORT` | `127.0.0.1`, `5000` | Address for `python app.py`. |
| `FLASK_DEBUG` | off | `1` for auto-reload and debug pages. Local only, never on a host. |

---

## Your data

Everything lives in the `instance/` folder, which is **not** in Git:

| File | What it is |
|---|---|
| `instance/shuttle.db` | The SQLite database: users, vehicles, trips, payments, settings |
| `instance/secret_key` | Cookie signing key (when `SHUTTLE_SECRET_KEY` is not set) |
| `instance/outbox/` | Invoice emails saved while mail is not set up |

- **Back up** by copying `shuttle.db` while the app is stopped.
- **Start from scratch** by stopping the app and deleting `shuttle.db`. The next visit asks you to create the administrator again.
- **Sign everyone out** by deleting `instance/secret_key` (or changing `SHUTTLE_SECRET_KEY`) and restarting.
- New columns added in later versions are added to an existing database automatically on start-up.

---

## How the code is laid out

```
app.py                      entry point (python app.py, or app:app for gunicorn / waitress)
render.yaml                 Render blueprint
shuttle/
  __init__.py               app factory, config, database URL handling
  billing.py                pricing rules for one vehicle-day (no Flask, easy to test)
  reports.py                period totals (vehicle x day) and the Excel export
  payments.py               paid / pending, recording payments, invoice PDF, email
  mailer.py                 sending mail: SMTP, or the Brevo / Resend HTTPS APIs
  otp.py                    emailed 6-digit codes for sign-in and password reset
  emails.py                 billing email and fine notice (templates/emails/)
  hosts.py                  optional split over auth. / app. / admin. subdomains
  cli.py                    flask sole-admin / set-password commands
  importers.py              Excel / CSV upload parsing and templates
  models.py                 database tables
  security.py               CSRF, login throttling, roles
  approvals.py              change requests: non-administrators' changes wait for approval
  banner.py                 the picture at the top of billing emails and fine notices, per vendor
  views/                    pages: auth, main (dashboard, reports), fleet, trips, payments, admin
  templates/                Jinja templates
  static/                   app.css (design tokens at the top), app.js
  fonts/                    DejaVu Sans, used for the ₹ sign in invoices on Linux hosts
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `Activate.ps1 cannot be loaded` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then activate again. |
| Port 5000 is in use | `$env:PORT=5050; python app.py` (or `PORT=5050 python app.py`). On macOS, AirPlay Receiver uses 5000. |
| Changes don't show up | Restart `python app.py`, then press Ctrl+F5 in the browser. |
| Sign out sends you straight back in | An older server may still be running. Close every terminal running the app, or end the stray `python.exe`, and start it once. |
| "Your session expired or the form was tampered with" | The page was open across a restart or sign-out. Reload it and try again. |
| "Could not find a header row" on upload | The file is for a different step. Check the table under *First run*, or download the blank template. |
| Old `.xls` file | Open it in Excel and save as `.xlsx`. |
| Too many sign-in attempts | Five wrong passwords lock that identifier for 10 minutes. Wait, or restart the app. |
| Invoice email "failed" | The error is shown on the payment page. Check host, port, `security` and the app password, then press **Email invoice**. |
| Forgotten password | **Forgot password?** on the sign-in page emails a reset code (needs email set up). Otherwise another administrator can reset it in **Users and access**, or run `flask --app app set-password you@example.com` on the server. |

---

## Security notes

- Passwords are stored as salted hashes. Every form has CSRF protection. Five failed sign-ins in 10 minutes block that identifier.
- Changing a password signs out that user's other sessions.
- Do not commit `instance/`, `.env` or `mail.json`; `.gitignore` already excludes them.
- For anything reachable from the internet, use HTTPS, set `SHUTTLE_SECRET_KEY` and `SHUTTLE_SECURE_COOKIES=1`, and preferably put Cloudflare Access in front (see [DEPLOYMENT.md](DEPLOYMENT.md)).

Fonts: DejaVu Sans is bundled under its own free licence (`shuttle/fonts/DejaVu-LICENSE.txt`).
