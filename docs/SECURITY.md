# SPV School Portal: database security

## What is in place now (free)
| Layer | How |
|---|---|
| Database | **Vercel Neon Postgres** (Vercel Storage → Neon, connected to the `spvn` project). No local or temporary storage in production: without the database the app refuses to run (fail closed). |
| Connection | TLS 1.2+ with the server certificate **and** host name verified. Unencrypted (`sslmode=disable`) connections to a remote database are refused. |
| Data at rest | Neon encrypts its disks. On top of that, the app encrypts **every record** with AES-256-GCM before it is sent to the database (`DATA_KEY`). Anyone who sees the database (a leaked connection string, the Neon console, a backup) sees only ciphertext. Each record is bound to its key, so records cannot be swapped or edited without detection. |
| Secrets | `DATABASE_URL` (from the Neon integration), `DATA_KEY`, `JWT_SECRET`, `VAN_KEY`, `CRON_SECRET` live only in Vercel environment variables. Nothing secret or personal is in the GitHub repo. |
| Who can reach data | Only the portal API, after mobile + OTP login. Roles are checked on the server for every request; parents only ever get their own children. The public status page shows only "ok". |
| Audit | Logins and every change are logged (`audit`). |

## Fee data and the admin
| Rule | How |
|---|---|
| Fee amounts and dashboards | Only the principal, correspondent (same access as principal), super admin and admin. Teachers never receive amounts from the server; a teacher sees only "fee reminder" (yes/no) and sends a reminder text without amounts. Parents see only their own children's fees. |
| Admin works only from the office | The admin role needs an **office device approved by the principal** (Roles & data > Admin office devices). A new device shows its code (e.g. `53E4-F6ED`) on the admin's screen and as "pending" in the principal's list; match the code, then Approve. Removing a device also deletes its fingerprint login. |
| Admin fingerprint / Windows Hello (passkey) | After approval the admin sets up a passkey on that device. The key lives in the device's security chip and cannot be copied. Every day the admin unlocks with fingerprint / Windows Hello (valid 12 hours, `ADMIN_UNLOCK_HOURS`). `ADMIN_PASSKEY=false` switches it off. Browsers cannot read MAC addresses; for MAC binding use MAC filtering on the office router together with `OFFICE_IPS`. |
| Optional: office internet only | `OFFICE_IPS` in Vercel (the office's public IP, e.g. `49.204.10.25`, or a range `49.204.10.0/24`). Ask the internet provider for a **static IP**; most home/office connections change IP. |
| Optional: office hours only | `OFFICE_HOURS` in Vercel, e.g. `08:00-18:00` (Monday-Saturday, IST). |

## The one limit of the free setup
A Neon database has a public internet address. It is protected by the password (only in Vercel), TLS and
the app encryption above, but anyone on the internet can still *try* to connect. Stopping that needs paid
networking:

| Option | What it does | Rough cost (check current prices) |
|---|---|---|
| **A. Free (now)** | Password + TLS + app-level encryption. Database address is public. | ₹0 |
| **B. IP allowlist** | Vercel **Static IPs** (Pro) + Neon **IP Allow** (Scale plan): the database accepts connections only from Vercel's fixed IPs. Traffic still crosses the internet, encrypted. | Vercel Pro + $100/month per project, plus a Neon Scale plan |
| **C. Fully private** | Vercel **PrivateLink** (Pro, needs Static IPs) + Neon **Private Networking** (AWS PrivateLink): the database is not reachable from the internet at all. | Option B costs + PrivateLink data transfer |

Recommendation for a school in Kota: **A now** (strong, free), and move to **B or C** if the school's
contract or rules require that the database is never reachable from the internet.

## Keep safe
- **`DATA_KEY` must never be lost.** If it is lost, the stored data cannot be read. Keep a copy offline
  (e.g. a password manager). Do not change it in Vercel: a new key cannot read existing data.
- Turn on two-factor login for the Vercel and GitHub accounts (whoever controls Vercel controls the data).
- Turn `OTP_DEV_MODE` off before real parents use the portal.

## Optional: least-privilege database user
The Neon integration connects as the database owner. To limit damage if the app were ever compromised,
create an app-only user in the Neon SQL editor and put its connection string in `DATABASE_URL`:
```sql
CREATE ROLE spv_app LOGIN PASSWORD '<long random password>';
GRANT CONNECT ON DATABASE neondb TO spv_app;
GRANT USAGE ON SCHEMA public TO spv_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON spv_kv TO spv_app;
```
(The table must already exist: open the portal once before switching.)

## Pen test and hardening (December 2026)

An independent review plus a pen test (every API route called as anonymous, parent, teacher, a parent
claiming to be principal, and with a tampered token; IDOR and chat prompt-injection probes; dependency CVE
audit; live header and file-exposure checks). Access control held everywhere. Fixed:

- **Login codes**: every OTP attempt is counted atomically before the code is checked; 5 tries per code,
  10 per number per hour (resending doesn't reset it), 40 per network per hour; OTP sends limited too.
- **Sessions**: staff (admin, principal, correspondent, super admin) logins last 30 days; parents/teachers
  365. "Log out on all devices" (Logout menu) and "Sign out everywhere" for a lost phone (Team tab) cut off
  every existing login of that number on the server.
- **No lost updates**: fee approvals, student edits, uploads, staff roles, van positions, message lists
  are saved under a database lock; a fee entry is approved only once even if two people press at once.
- **Admin changes that move access** (a parent's mobile, a driver's mobile) alert the principal,
  correspondent and the old number.
- **Fail closed**: on Vercel the app refuses to store data if DATA_KEY is missing.
- **Website hardening**: Content-Security-Policy (scripts can talk only to this site), no framing
  (clickjacking), nosniff, strict referrer, permissions policy; server code, tests and docs are no longer
  downloadable from the website; the API map (/docs, /openapi.json) is off; map library self-hosted.
- **Inputs**: Excel "zip bombs" refused; public enquiry form accepts only real mobiles and has a daily
  ceiling; push sign-ups accepted only for real browser push services (no SSRF); chat history capped.
- **Van GPS**: wrong-key guessing is throttled; impossible jumps (faster than 140 km/h) are ignored.
- **Dependencies pinned**; pypdf upgraded (25 known CVEs in the old version). Expired rows purged daily.

**Still open (owner decision):** OTP_DEV_MODE=true shows the login code on screen. Anyone who knows a
registered mobile number can log in as that person. Set an SMS/WhatsApp OTP sender, then set it to false.
