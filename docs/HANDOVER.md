# SPV School Portal: handover

## Problem brief
Parents in Kota hear about absence, fees and homework late (paper diary, phone calls). The principal has no
same-day view of attendance or fee collection, and parents cannot see where the school van is.

**Success metric:** share of absent students whose parent is told the same morning.
Baseline: unknown (record it in the pilot's first week). Target: 100% within 30 minutes of the roll call, by the end of the pilot.
Secondary: fee collection % at the end of term against last term.

## MVP (this release)
1. Login for parents, class teachers, principal, correspondent and admin, with mobile number + OTP
2. Class teacher marks P/A → parent of each absent child gets WhatsApp
3. Parent dashboard: attendance, marks, fees + reminder, homework, updates, van
4. Principal dashboards: attendance by class, fees by class, list of students above 30% pending, search
5. Fee reminder every 3 weeks when more than 30% is unpaid (daily job at 09:00 IST)
6. Homework → parents · circulars → staff · admin updates → parents
7. Bus routes with live van location from the Traccar Client phone app
8. Ask SPV agent with role-limited, read-only skills

**Out of scope (for now):** online fee payment, marks entry screen (marks come from Excel), timetable,
report cards/PDFs, push notifications, student logins, SMS OTP (WhatsApp/testing only), Telugu UI translation.

## Release 2 (25 Nov 2026)
- Super admin role (assigns roles from the portal), write-only admin, principal approval of fee entries
- Daily fee collection (approved payments only) on the dashboard and Fees tab
- Teacher "Fee reminder" button per student (once a day per child); absent message:
  "Dear parent, your kid: Name: <name> (Class N) is absent today. Kindly check and do the needful."
- Lesson scan: photos / PDF / text -> summary with key words (Telugu), memory tips and quiz; share to parents
  (AI: Vercel AI Gateway, google/gemini-2.5-flash; text-only fallback without AI)
- Practical sessions: 40-week plan per class band inspired by Japan and Europe, linked to Kota; mark done
- Real OTP and automatic WhatsApp: see `docs/SETUP_OTP_WHATSAPP.md`

## Rules
| Rule | Where |
|---|---|
| Fee reminder: balance > 30% of annual fee, at most once in 21 days | `school.fee_flag`, `school.reminder_due` |
| Absent alert: once per child per day, even if attendance is saved again | `school.save_attendance` |
| Class teacher can only see and mark their own class | `portal_api._class_for`, `skills.py` |
| Admin fee entry is pending until a principal/super admin approves; only approved money counts | `school.submit_fee_entry`, `decide_fee_entry` |
| Admin is write-only: no role changes, deletes, route edits, imports or attendance edits | `portal_api` permissions |
| Student database: admin, principal, correspondent, super admin can add/edit students (name, class, parent, phone, area, bus route + stop); only principal/correspondent/super admin can change the yearly fee or remove a student; every change is in `student_log` | `school.update_student/add_student/delete_student`, `portal_api.EDITORS` |
| Bus stops: same editors set stop names, order and map location; parents see "Van is N km from your stop · about M min" | `school.save_stops`, `van.eta_to_stop` |
| Only a super admin assigns or removes roles | `portal_api.add_member/remove_member` |
| Fee amounts + dashboards only for principal/correspondent/super admin/admin; teachers get none (correspondent = principal) | `portal_api.FEE_ROLES`, `school.card(fees=False)` |
| Admin works only on principal-approved office devices (+ optional OFFICE_IPS, OFFICE_HOURS) | `auth.office_check` |
| Parent sees only children whose record has their mobile number | `school.children`, `portal_api` |
| Test numbers starting with 5 are never messaged | `notify._valid` |

## Settings (Vercel → spvn → Settings → Environment Variables)
| Name | Purpose |
|---|---|
| `DATABASE_URL` | Vercel Neon Postgres (added by the Neon integration). **Required: the app will not run without it** |
| `DATA_KEY` | encrypts every stored record (AES-256-GCM). **Never lose or change it** (see SECURITY.md) |
| `JWT_SECRET` | signs login sessions (random, never share) |
| `OTP_DEV_MODE` | `true` shows the OTP on screen for testing. **Set to `false` before parents use it** |
| `SUPERADMIN_PHONES`, `PRINCIPAL_PHONES`, `CORRESPONDENT_PHONES`, `ADMIN_PHONES` | comma-separated numbers (a super admin can assign more in Roles & data) |
| `ADMIN_DEVICE_APPROVAL` | `true` (default): admin only on approved office devices |
| `ADMIN_PASSKEY`, `ADMIN_UNLOCK_HOURS` | `true`/12 (default): admin unlocks with fingerprint / Windows Hello on the approved device |
| `WA_LOGIN_NUMBER`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` | free "Verify on WhatsApp" login (see SETUP_OTP_WHATSAPP.md) |
| `OFFICE_IPS`, `OFFICE_HOURS` | optional: admin only from the office IP / in office hours |
| `WA_TPL_OTP`, `OTP_CHANNEL` | login OTP on WhatsApp (default `whatsapp`; `sms`/`both` with `FAST2SMS_API_KEY`, `FAST2SMS_OTP_ID`) |
| `WA_TPL_DEFAULT` | WhatsApp utility template used for all school messages |
| `AI_GATEWAY_API_KEY` (optional), `LESSON_MODEL` | lesson scan AI; without a key the Vercel OIDC token is used |
| `VAN_KEY` | secret in the van phones' server URL |
| `CRON_SECRET` | protects the daily fee-reminder job |
| `SEED_DATA` | test data (gzip + base64 of the seed JSON); remove once real data is imported |
| `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_ID` | WhatsApp Business Cloud API for automatic sending |
| `WA_TPL_ABSENT`, `WA_TPL_FEE`, `WA_TPL_HOMEWORK`, `WA_TPL_UPDATE`, `WA_TPL_CIRCULAR`, `WA_TPL_OTP` | approved template names (one `{{1}}` variable; OTP = authentication template) |

## Security checklist
- [x] Roles are checked on the server for every request, never trusted from the app
- [x] Agent skills are read-only; identity is bound on the server (prompt injection cannot reach other families)
- [x] OTP: hashed, 5 minutes, 5 tries, 30 s resend gap
- [x] No personal data in the public GitHub repo
- [x] Audit log of logins and every change (`audit` key)
- [ ] Turn off `OTP_DEV_MODE` and connect WhatsApp OTP before real parents log in
- [x] Vercel Neon Postgres only, TLS verified, every record encrypted in the app (`docs/SECURITY.md`)

## Runbook
| Problem | Check | Fix |
|---|---|---|
| "Database not connected" | Team & data → System status | Check the Neon integration on the project and `DATA_KEY`; redeploy |
| Parent says "number not registered" | Search the child; check the parent mobile | Fix the number in Excel and re-import |
| WhatsApp not arriving | WhatsApp tab: status `failed`/`queued` | Check token/templates; meanwhile use one-tap send |
| A van phone shows as "Unassigned phone" | Bus routes (principal) | Choose its route and tap "Link this phone" |
| Parent sees no distance to stop | Students tab: child has route + stop? Bus routes: stop has a location? | Edit bus stops → tap stop → tap map or 📍 |
| Van not moving on map | Bus routes: "No GPS yet"/"Offline" | Phone: Traccar service on, location "Allow all the time", battery saver off |
| Fee reminders did not go | Fees tab → "Last run" | Vercel → Cron Jobs; press "Send due reminders now" |
| Need to roll back | Vercel → Deployments | Promote the previous deployment |

## Test
`SPV_SEED=<seed.json> python -m pytest tests -q` (portal + security tests; add `DATABASE_URL` and `SECURITY_PG` to run them on Postgres).

## Van street names (exact place where the van is)
- Without a key the portal uses free OpenStreetMap names (few street names in Kota villages).
- Recommended: **Ola Maps** (Indian street data, 100,000 free lookups a month, prepaid - no card auto-debit):
  1. maps.olakrutrim.com → Sign up / Log in (mobile OTP) → create a project → copy the **API key**.
  2. Vercel → spvn → Settings → Environment Variables → `OLA_MAPS_API_KEY` (Sensitive, Production) → Redeploy.
  3. Daily safety cap: `GEO_DAILY_MAX` (default 2,500 for Ola = ~75,000 a month, inside the free allowance).
- Order used: Google key (if set) → Ola key (if set) → OpenStreetMap.
- For Google-quality street names ("NCR Nagar Rd, Kota") add `GOOGLE_MAPS_API_KEY` in Vercel:
  1. console.cloud.google.com → create project "SPV School" → enable **Geocoding API**.
  2. Billing must be linked (Google asks for a card) – usage stays inside the free monthly allowance.
  3. APIs & Services → Credentials → Create API key → Restrict key → API restrictions: Geocoding API only.
  4. Vercel → spvn → Settings → Environment Variables → `GOOGLE_MAPS_API_KEY` (Sensitive) → Redeploy.
- Safety limits: one lookup per ~11 m square (cached 30 days), no new lookup while a van moved < 60 m,
  and at most `GEO_DAILY_MAX` (default 300) Google lookups per day (~9,000/month).

## SPV-Van driver app (https://spvn.vercel.app/van/)
- Separate installable app for drivers: own name "SPV-Van", icon with a VAN badge, own login. Opens straight to the
  trip screen; only numbers saved as a route's driver (and principal / correspondent / super admin, for testing) can
  log in. Install: open the link in Chrome on the driver's phone → ⋮ → Add to Home screen / Install app.
- It is built from the portal: after changing app/, run `python3 scripts/make_van_app.py` (a test fails otherwise).

## Driver trip mode (recommended way to track the vans with phones)
- Principal → Bus routes → "Set GPS phone & driver": enter the driver's name and **mobile**. That mobile can now log in
  to the portal (OTP) and gets only one tab: **Trip**.
- Driver: phone on the dashboard holder, on charge → portal → **START TRIP**. The page keeps the screen on and sends
  the GPS every 5–10 s. **END TRIP** at school. If the page is reopened, the trip resumes by itself; a trip ends
  automatically after 4 hours.
- Office: Bus routes / Dashboard show "🟢 Trip ON". If a trip is on but no GPS arrives for 2 minutes, a red alert
  shows with the driver's number to call.
- Traccar Client still works (same server address) and is the fallback; a hardwired 4G tracker + Traccar server
  forwarding to /api/van/loc/<VAN_KEY> is the long-term, interruption-free option.

## December 2026 additions
- **Vans & drivers** (admin, principal, correspondent, super admin): van number, model, seats, driver + mobile (SPV-Van
  login), licence no., attender + mobile, expiry dates for licence / insurance / fitness / permit / PUC, GPS phone id,
  notes. Dashboard warns 30 days before any document expires. Only principal-level roles can delete a van (and only
  when no students use it).
- **Front desk** (same roles): admission enquiries, school-visit requests and safety & care feedback from the website,
  and teacher / principal meetings booked by parents in the portal. Confirm / decline sends the parent a phone alert
  (and a WhatsApp message when the WhatsApp API is set up).
- **Free phone alerts** (Web Push): parents tap "Turn on alerts" on their home screen in the portal. Homework, absent
  alerts, parent updates, fee reminders and appointment confirmations then arrive as notifications. No setup: the
  server creates its own signing keys. iPhone needs the portal added to the Home Screen first.
- **Fast tabs**: the portal keeps each screen's data for 2 minutes, shows it instantly and refreshes in the background.
- **Website**: How we teach, Character (Japan-inspired), Beyond the classroom, Safety & care, Parents as partners,
  progress & fee system, entrance assessment; the enquiry form now really saves to the Front desk.
- **Website editor** (portal → 🌐 Website; admin and super admin only): change any website text, the notice banner,
  school details (registration no., recognition, UDISE, phone, WhatsApp, email, timings, address) and which sections
  are shown. Plain text only (no code can be added), every save is kept so an earlier version can be restored.
  New text added to index.html later: run `python3 scripts/tag_site_text.py` so it becomes editable too.
  Registration number shows 123456 until the school enters the real one.
- **Upload data** (portal → ⬆️ Upload data; admin, super admin, principal, correspondent): students one class at a time,
  parents (name / mobile / area by Admission No) and class teachers (name, mobile, class, subject). Download the class
  list as Excel, edit it, upload: the portal shows new / changed / problem rows first and saves only after "Save".
  Fee column and "replace class" (removes students not in the file) are principal-level only. Uploads never create
  management roles. Accepts .xlsx and .csv; common column names (Adm No, Father Name, Mobile, Village…) are understood.
- **Install & updates**: the login screen shows "Install the app" (button on Android / computers, step-by-step on iPhone,
  "open in Chrome" inside WhatsApp). Each release bumps `APP_VERSION` in agent/version.py **and** app/index.html (a test
  checks they match); open apps then show "Update available". Set `MIN_VERSION` to the new version to force everyone to
  update (blocking screen) — use for security or data-format changes.
- **Speed**: van street names are looked up when the van's phone reports, never while a screen loads. Every API answer
  carries a `Server-Timing` header (database queries and time); requests over 1.5 s are logged as `[slow]`.

## Backups, activity log, delete approvals (December 2026)

**Backups** (super admin → 💾 Backups)
- Every night at 2:00 AM IST (Vercel Cron `/api/cron/backup`) into the private Vercel Blob store
  `spvn-backups` (Singapore). A full copy once a week; on other days only the records that changed,
  plus the list of all record names (so deletions are restored correctly). Kept 30 days
  (`BACKUP_KEEP_DAYS`); a full copy that kept daily changes depend on is never removed.
- Backup files are encrypted with the school's data key. Without DATA_KEY / DATA_KEY_2 they can't be read.
- "Back up now", "Download full backup" (keep one weekly on a laptop / Google Drive), "Restore to this"
  for any restore point, and "Restore from a downloaded file" (if Vercel/Neon were lost).
- Every restore first saves the current data as a "Before a restore" point, so it can be undone.
  Restores need typing RESTORE, are logged, and alert the super admins.

**Activity log** (super admin → 📜 Activity log): who did what and when, from which device / IP.
Append-only table `spv_audit` (encrypted details), kept ~13 months, filters and CSV download.

**Delete approvals**: the admin can't delete anything. "Request removal" (student), "Request delete"
(van) and removing bus stops in the editor create a request; the super admin approves or rejects it on
the Dashboard (Approvals card). The deletion runs only on approval; both sides get a message.
