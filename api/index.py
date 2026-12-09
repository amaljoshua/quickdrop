import os
import json
import secrets
from urllib.parse import parse_qs
from datetime import datetime, timedelta, timezone
import psycopg2
from psycopg2.extras import RealDictCursor
import requests
from flask import Flask, request, jsonify, send_from_directory, Response
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")

app = Flask(__name__, static_folder=PUBLIC_DIR, static_url_path="")


class VercelPathMiddleware:
    """Restores the /api/<route> path when Vercel rewrites requests to /api/index.py."""
    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        qs = parse_qs(environ.get("QUERY_STRING", ""))
        if "route" in qs and qs["route"]:
            environ["PATH_INFO"] = "/api/" + qs["route"][0].lstrip("/")
        return self.wsgi_app(environ, start_response)


app.wsgi_app = VercelPathMiddleware(app.wsgi_app)

DATABASE_URL = os.environ.get("DATABASE_URL")
BLOB_TOKEN = os.environ.get("BLOB_READ_WRITE_TOKEN")
_db_initialized = False


def get_db():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)


def init_db(conn):
    """Automatically creates the database tables individually for Neon pooler compatibility."""
    global _db_initialized
    if _db_initialized:
        return
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS drops (
                code CHAR(6) PRIMARY KEY,
                drop_type VARCHAR(10) NOT NULL CHECK (drop_type IN ('text', 'file')),
                text_content TEXT,
                files_json JSONB,
                burn_after_read BOOLEAN NOT NULL DEFAULT TRUE,
                expires_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_drops_expires_at ON drops (expires_at);
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS rate_limits (
                ip_address VARCHAR(64) PRIMARY KEY,
                failed_attempts INT NOT NULL DEFAULT 0,
                blocked_until TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
    conn.commit()
    _db_initialized = True


def get_client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return (request.remote_addr or "unknown")[:64]


def delete_blobs(urls):
    """Deletes private files from Vercel Blob storage."""
    if not urls or not BLOB_TOKEN:
        return
    try:
        requests.post(
            "https://blob.vercel-storage.com/delete",
            headers={
                "Authorization": f"Bearer {BLOB_TOKEN}",
                "Content-Type": "application/json",
            },
            json={"urls": urls},
            timeout=10,
        )
    except Exception:
        pass


def lazy_cleanup(conn):
    """Deletes expired rows from Neon and removes their files from Vercel Blob."""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM drops WHERE expires_at < NOW() RETURNING drop_type, files_json;"
        )
        expired_rows = cur.fetchall()
    conn.commit()

    urls_to_delete = []
    for row in expired_rows:
        if row["drop_type"] == "file" and row["files_json"]:
            for f in row["files_json"]:
                if f.get("url"):
                    urls_to_delete.append(f["url"])

    if urls_to_delete:
        delete_blobs(urls_to_delete)


def generate_unique_code(conn):
    """Generates an unused 6-digit code from 000000 to 999999."""
    with conn.cursor() as cur:
        for _ in range(25):
            code = f"{secrets.randbelow(1_000_000):06d}"
            cur.execute("SELECT 1 FROM drops WHERE code = %s;", (code,))
            if not cur.fetchone():
                return code
    raise RuntimeError("Could not allocate a unique 6-digit code.")


@app.after_request
def add_security_headers(response):
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return response


@app.errorhandler(Exception)
def handle_exception(e):
    return jsonify({"error": str(e)}), 500


@app.route("/")
def serve_index():
    return send_from_directory(PUBLIC_DIR, "index.html")


@app.route("/api/drops", methods=["POST"])
def create_drop():
    data = request.get_json(silent=True) or {}
    drop_type = data.get("type")
    ttl_minutes = int(data.get("ttl_minutes", 10))
    if ttl_minutes not in (10, 60, 1440):
        ttl_minutes = 10
    burn_after_read = bool(data.get("burn_after_read", True))

    if drop_type not in ("text", "file"):
        return jsonify({"error": "Invalid drop type."}), 400

    text_content = None
    files_json = None

    if drop_type == "text":
        text_content = (data.get("text") or "").strip()
        if not text_content:
            return jsonify({"error": "Text or URL cannot be empty."}), 400
    else:
        files = data.get("files") or []
        if not isinstance(files, list) or len(files) == 0:
            return jsonify({"error": "No files attached."}), 400
        files_json = json.dumps([
            {
                "url": f["url"],
                "name": f["name"],
                "size": int(f.get("size", 0)),
            }
            for f in files
        ])

    expires_at = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)

    conn = get_db()
    try:
        init_db(conn)
        lazy_cleanup(conn)
        code = generate_unique_code(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO drops (code, drop_type, text_content, files_json, burn_after_read, expires_at)
                VALUES (%s, %s, %s, %s::jsonb, %s, %s);
                """,
                (code, drop_type, text_content, files_json, burn_after_read, expires_at),
            )
        conn.commit()
        return jsonify({
            "code": code,
            "expires_at": expires_at.isoformat(),
            "burn_after_read": burn_after_read,
        })
    finally:
        conn.close()


@app.route("/api/drops/<code>", methods=["GET"])
def retrieve_drop(code):
    if not code.isdigit() or len(code) != 6:
        return jsonify({"error": "Enter a valid 6-digit code."}), 400

    ip = get_client_ip()
    conn = get_db()
    try:
        init_db(conn)
        lazy_cleanup(conn)

        with conn.cursor() as cur:
            # 1. Check IP brute-force lockout
            cur.execute(
                "SELECT failed_attempts, blocked_until FROM rate_limits WHERE ip_address = %s;",
                (ip,),
            )
            rl = cur.fetchone()
            now = datetime.now(timezone.utc)

            if rl and rl["blocked_until"] and rl["blocked_until"] > now:
                wait_mins = max(1, int((rl["blocked_until"] - now).total_seconds() // 60) + 1)
                return jsonify({
                    "error": f"Too many failed attempts. Try again in {wait_mins} minute(s)."
                }), 429

            # 2. Look up the 6-digit code
            cur.execute(
                "SELECT * FROM drops WHERE code = %s AND expires_at > NOW();",
                (code,),
            )
            drop = cur.fetchone()

            if not drop:
                attempts = (rl["failed_attempts"] if rl else 0) + 1
                blocked_until = now + timedelta(minutes=15) if attempts >= 5 else None
                cur.execute(
                    """
                    INSERT INTO rate_limits (ip_address, failed_attempts, blocked_until, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (ip_address)
                    DO UPDATE SET
                        failed_attempts = EXCLUDED.failed_attempts,
                        blocked_until = EXCLUDED.blocked_until,
                        updated_at = NOW();
                    """,
                    (ip, attempts, blocked_until),
                )
                conn.commit()
                if blocked_until:
                    return jsonify({
                        "error": "5 failed attempts. Locked for 15 minutes."
                    }), 429
                remaining = 5 - attempts
                return jsonify({
                    "error": f"Code not found or expired ({remaining} attempts left)."
                }), 404

            # 3. Reset failed attempts on valid match
            cur.execute("DELETE FROM rate_limits WHERE ip_address = %s;", (ip,))

            # 4. Handle text/link drops immediately
            if drop["drop_type"] == "text":
                if drop["burn_after_read"]:
                    cur.execute("DELETE FROM drops WHERE code = %s;", (code,))
                conn.commit()
                return jsonify({
                    "type": "text",
                    "text": drop["text_content"],
                    "burn_after_read": drop["burn_after_read"],
                    "expires_at": drop["expires_at"].isoformat(),
                })

            # 5. Return file metadata (files burn when downloaded via /download)
            conn.commit()
            return jsonify({
                "type": "file",
                "files": drop["files_json"],
                "burn_after_read": drop["burn_after_read"],
                "expires_at": drop["expires_at"].isoformat(),
            })
    finally:
        conn.close()


@app.route("/api/drops/<code>/download/<int:file_index>", methods=["GET"])
def download_file(code, file_index):
    """Proxies the private Vercel Blob file securely and burns it if enabled."""
    if not code.isdigit() or len(code) != 6:
        return jsonify({"error": "Invalid code."}), 400

    conn = get_db()
    try:
        init_db(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM drops WHERE code = %s AND expires_at > NOW();",
                (code,),
            )
            drop = cur.fetchone()
            if not drop or drop["drop_type"] != "file":
                return jsonify({"error": "File expired or already burned."}), 404

            files = drop["files_json"] or []
            if file_index < 0 or file_index >= len(files):
                return jsonify({"error": "File not found."}), 404

            target = files[file_index]
            blob_resp = requests.get(
                target["url"],
                headers={"Authorization": f"Bearer {BLOB_TOKEN}"},
                stream=True,
                timeout=30,
            )
            if blob_resp.status_code != 200:
                return jsonify({"error": "Could not fetch private file."}), 502

            # Burn file after download if burn_after_read is enabled
            if drop["burn_after_read"]:
                delete_blobs([target["url"]])
                remaining_files = [f for i, f in enumerate(files) if i != file_index]
                if not remaining_files:
                    cur.execute("DELETE FROM drops WHERE code = %s;", (code,))
                else:
                    cur.execute(
                        "UPDATE drops SET files_json = %s::jsonb WHERE code = %s;",
                        (json.dumps(remaining_files), code),
                    )
            conn.commit()

            def generate():
                for chunk in blob_resp.iter_content(chunk_size=65536):
                    if chunk:
                        yield chunk

            headers = {
                "Content-Disposition": f'attachment; filename="{target["name"]}"',
                "Content-Type": blob_resp.headers.get("Content-Type", "application/octet-stream"),
            }
            return Response(generate(), headers=headers)
    finally:
        conn.close()


if __name__ == "__main__":
    app.run(debug=True, port=5000)