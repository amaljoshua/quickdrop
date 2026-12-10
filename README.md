# QuickDrop — Instant 6-Digit Cross-Device Transfer

**QuickDrop** is a fast, login-free Progressive Web App (PWA) that lets you send files, links, and text snippets between your phone and desktop in seconds using a temporary **6-digit pairing code**—no accounts, cables, or messaging apps required.

**Live App:** https://quickdropnow.vercel.app/

---

## Why QuickDrop?

Moving a link, note, or PDF from your phone to your computer usually means emailing yourself or messaging a self-chat. QuickDrop solves this with a single-use 6-digit code:

1. **Send:** Paste text/links or drop files (up to **150 MB**) on Device A to get a random 6-digit code (`000000`–`999999`).
2. **Receive:** Type or paste that code on Device B to view the text or download the files immediately.
3. **Self-Destruct (Burn-After-Read):** By default, once a transfer is retrieved, both the database record and stored files are permanently deleted from the server.

---

## Key Features

- **Zero-Login Pairing:** Works purely with temporary 6-digit codes, featuring auto-advancing digit boxes and one-paste auto-submission.
- **Direct-to-Cloud File Uploads (Up to 150 MB):** Uses signed client upload tokens (`@vercel/blob/client`) so your browser sends files straight to private cloud storage—bypassing standard serverless payload limits (~4.5 MB) with a live progress percentage bar.
- **Burn-After-Read & Custom Lifespans (TTL):** Choose between **10 minutes**, **1 hour**, or **24 hours** Time-To-Live (TTL), with **Burn-After-Read** enabled by default for instant post-retrieval deletion.
- **Installable Mobile & Desktop App (PWA):** Includes a `manifest.json` and Service Worker (`sw.js`) so you can add QuickDrop to your phone's home screen or desktop dock like a native app.

---

## How It Works Under the Hood

QuickDrop is built on a serverless, zero-cost cloud architecture designed for speed, privacy, and automatic cleanup:

| Component | Technology | Plain-English Role |
| :--- | :--- | :--- |
| **User Interface** | HTML5, CSS3, Vanilla JS, PWA | Responsive mobile/desktop interface with drag-and-drop and live countdown timers. |
| **Backend API** | Python (Flask) on Vercel Serverless | Generates 6-digit codes, enforces brute-force protection, and streams private file downloads. |
| **Upload Bridge** | Node.js (`@vercel/blob/client`) | Issues short-lived upload tokens with a 150 MB size cap for direct browser-to-storage transfers. |
| **Database** | Neon PostgreSQL | Stores active pairing codes, text drops, file metadata, expiration timestamps, and IP lockouts. |
| **File Storage** | Vercel Blob (Private Store) | Holds uploaded files in an encrypted private bucket with zero public URLs. |

### Privacy & Security Guardrails
- **Lazy Auto-Cleanup (No Cron Jobs Needed):** On every request, the backend automatically purges expired records (`expires_at < NOW()`) from PostgreSQL and deletes their corresponding files from Vercel Blob.
- **Brute-Force Rate Limiting:** Tracks failed code lookups by IP address in PostgreSQL and locks out further guesses for **15 minutes** after **5 consecutive failed attempts**.
- **Authenticated Private Downloads:** Stored files are never exposed via public links; the Python backend verifies the 6-digit code, fetches the file server-side using `BLOB_READ_WRITE_TOKEN`, and streams it directly to the recipient.
- **Search Engine Isolation:** Serves `X-Robots-Tag: noindex, nofollow, noarchive` HTTP headers so search engines do not index the private tool.

---

## Database Schema (PostgreSQL)

QuickDrop automatically initializes two tables on startup:

```sql
CREATE TABLE IF NOT EXISTS drops (
    code CHAR(6) PRIMARY KEY,
    drop_type VARCHAR(10) NOT NULL CHECK (drop_type IN ('text', 'file')),
    text_content TEXT,
    files_json JSONB,
    burn_after_read BOOLEAN NOT NULL DEFAULT TRUE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_drops_expires_at ON drops (expires_at);

CREATE TABLE IF NOT EXISTS rate_limits (
    ip_address VARCHAR(64) PRIMARY KEY,
    failed_attempts INT NOT NULL DEFAULT 0,
    blocked_until TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
