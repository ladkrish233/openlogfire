"""Organizations, users, projects, tokens, sessions, invites (server mode) over the same SQLite file.

Stdlib only. ``Accounts`` owns its own connection guarded by one lock: every method is one short
critical section, so FastAPI's threadpool and the ingest path can share it safely.

Secrets at rest: passwords are scrypt hashes; API tokens, session ids and invite tokens are stored
only as SHA-256 of the full secret (they are 256-bit random values, so a fast hash is sufficient).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

from .store import DEFAULT_ORG_ID, Store

ROLES = ("owner", "admin", "member", "viewer")
_RANK = {r: i for i, r in enumerate(reversed(ROLES))}  # viewer 0 ... owner 3
SESSION_TTL_S = 14 * 86400
INVITE_TTL_S = 3 * 86400
TOKEN_TOUCH_S = 60  # last_used_at is written at most once a minute per token
MIN_PASSWORD = 10
MAX_LOCAL_PROJECTS = 200

# scrypt: N=2**15 (32 MiB), r=8, p=1 -> ~100 ms; salt 16 random bytes; params are stored in the
# hash string, so raising them later still verifies old hashes. Tests lower SCRYPT_N for speed.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1


def role_at_least(role: str | None, need: str) -> bool:
    return role is not None and _RANK[role] >= _RANK[need]


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def hash_password(password: str, n: int | None = None) -> str:
    n = n or SCRYPT_N
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=n, r=SCRYPT_R, p=SCRYPT_P, maxmem=128 * n * SCRYPT_R * 2 + 2**20)
    return f"scrypt${n}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(h)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, want = stored.split("$")
        n, r, p = int(n), int(r), int(p)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=n, r=r, p=p,
                             maxmem=128 * n * r * 2 + 2**20)
        return hmac.compare_digest(got, base64.b64decode(want))
    except (ValueError, TypeError):
        return False


def sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def new_token(kind: str) -> str:
    """`olf_w_` / `olf_r_` + 40 url-safe random chars (240 bits)."""
    return f"olf_{'w' if kind == 'write' else 'r'}_{secrets.token_urlsafe(30)}"


def token_kind(token: str) -> str | None:
    return {"olf_w_": "write", "olf_r_": "read"}.get(token[:6])


_SLUG_BAD = re.compile(r"[^a-z0-9]+")


def slugify(text: str) -> str:
    return _SLUG_BAD.sub("-", text.lower()).strip("-")[:63]


def valid_email(email: str) -> bool:
    return bool(re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,255}", email)) and "." in email.split("@")[1]


class Conflict(ValueError):
    """Duplicate or rule violation with a message safe to show to the admin who caused it."""


class Accounts:
    def __init__(self, db_path: str | Path):
        self._store = Store(db_path)  # runs migrations
        self._c = self._store.conn
        self._lock = threading.RLock()
        if not any(r[1] == "must_change_password" for r in self._c.execute("PRAGMA table_info(users)")):
            with contextlib.suppress(sqlite3.OperationalError):  # a concurrent opener added it first
                self._c.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
        self._touched: dict[int, float] = {}
        self._local_ids: dict[str, int] = {}

    def close(self) -> None:
        with self._lock:
            self._store.close()

    # -- helpers -----------------------------------------------------------------------------
    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._c.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._c.execute(sql, args).fetchall()

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._c.execute(sql, args)

    def _tx(self, fn):
        with self._lock:
            self._c.execute("BEGIN IMMEDIATE")
            try:
                out = fn()
            except BaseException:
                self._c.execute("ROLLBACK")
                raise
            self._c.execute("COMMIT")
            return out

    # -- users --------------------------------------------------------------------------------
    def has_users(self) -> bool:
        return self._c.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None

    def create_user(self, email: str, password: str, must_change: bool = False) -> int:
        """``must_change``: the password is a temporary one an admin chose; the user must replace it at first sign-in."""
        email = email.strip().lower()
        if not valid_email(email):
            raise Conflict("enter a valid email address")
        if len(password) < MIN_PASSWORD:
            raise Conflict(f"password must be at least {MIN_PASSWORD} characters")
        h = hash_password(password)
        try:
            return self._exec("INSERT INTO users (email, password_hash, created_at, must_change_password) VALUES (?, ?, ?, ?)",
                              (email, h, int(time.time()), int(must_change))).lastrowid
        except sqlite3.IntegrityError:
            raise Conflict("a user with that email already exists") from None

    def user_by_email(self, email: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM users WHERE email = ?", (email.strip().lower(),))

    def user_by_id(self, user_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM users WHERE id = ?", (user_id,))

    _DUMMY = hash_password("dummy-password-for-timing", 2**10)

    def authenticate(self, email: str, password: str) -> sqlite3.Row | None:
        """Row on success. Always spends one scrypt verify so unknown emails look like wrong passwords."""
        user = self.user_by_email(email)
        ok = verify_password(password, user["password_hash"] if user else self._DUMMY)
        return user if user and ok and user["is_active"] else None

    def set_password(self, user_id: int, password: str) -> None:
        if len(password) < MIN_PASSWORD:
            raise Conflict(f"password must be at least {MIN_PASSWORD} characters")
        self._exec("UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?", (hash_password(password), user_id))
        self._exec("DELETE FROM sessions WHERE user_id = ?", (user_id,))  # sign out everywhere

    # -- single sign-on -------------------------------------------------------------------------
    def user_by_identity(self, issuer: str, sub: str) -> sqlite3.Row | None:
        return self._one("SELECT u.* FROM oidc_identities i JOIN users u ON u.id = i.user_id WHERE i.issuer = ? AND i.sub = ?", (issuer, sub))

    def link_identity(self, issuer: str, sub: str, user_id: int) -> None:
        self._exec("INSERT OR IGNORE INTO oidc_identities (issuer, sub, user_id, created_at) VALUES (?, ?, ?, ?)", (issuer, sub, user_id, int(time.time())))

    def create_sso_user(self, email: str, issuer: str, sub: str, org_id: int, role: str) -> int:
        """User + membership + identity in one transaction. The password hash is a value no password can match (SSO only until a password is set)."""
        def go():
            try:
                uid = self._c.execute("INSERT INTO users (email, password_hash, created_at) VALUES (?, '!sso', ?)", (email, int(time.time()))).lastrowid
            except sqlite3.IntegrityError:
                raise Conflict("a user with that email already exists") from None
            self._c.execute("INSERT INTO memberships (user_id, org_id, role) VALUES (?, ?, ?)", (uid, org_id, role))
            self._c.execute("INSERT INTO oidc_identities (issuer, sub, user_id, created_at) VALUES (?, ?, ?, ?)", (issuer, sub, uid, int(time.time())))
            return uid

        return self._tx(go)

    def require_sso(self, org_id: int) -> bool:
        r = self._one("SELECT require_sso FROM org_settings WHERE org_id = ?", (org_id,))
        return bool(r and r["require_sso"])

    def set_require_sso(self, org_id: int, on: bool) -> None:
        self._exec("INSERT INTO org_settings (org_id, require_sso) VALUES (?, ?) ON CONFLICT(org_id) DO UPDATE SET require_sso = excluded.require_sso", (org_id, int(on)))

    def password_login_blocked(self, user_id: int) -> bool:
        """True when the user belongs to an organization that requires SSO and is not an owner there (owners keep the password as break-glass)."""
        return self._one("SELECT 1 FROM memberships m JOIN org_settings s ON s.org_id = m.org_id WHERE m.user_id = ? AND s.require_sso = 1 AND m.role != 'owner'",
                         (user_id,)) is not None

    # -- organizations / memberships -------------------------------------------------------
    def create_org(self, name: str, owner_id: int | None = None) -> sqlite3.Row:
        name = name.strip()
        base = slugify(name)
        if not name or not base:
            raise Conflict("organization name is required")

        def go():
            slug, i = base, 1
            while self._c.execute("SELECT 1 FROM organizations WHERE slug = ?", (slug,)).fetchone():
                i += 1
                slug = f"{base[:58]}-{i}"
            oid = self._c.execute("INSERT INTO organizations (name, slug) VALUES (?, ?)", (name, slug)).lastrowid
            if owner_id is not None:
                self._c.execute("INSERT INTO memberships (user_id, org_id, role) VALUES (?, ?, 'owner')", (owner_id, oid))
            return oid

        return self.org_by_id(self._tx(go))

    def org_by_id(self, org_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM organizations WHERE id = ?", (org_id,))

    def org_by_slug(self, slug: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM organizations WHERE slug = ?", (slug,))

    def orgs_for_user(self, user_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT o.*, m.role FROM organizations o JOIN memberships m ON m.org_id = o.id "
                         "WHERE m.user_id = ? ORDER BY o.name", (user_id,))

    def role_of(self, user_id: int, org_id: int) -> str | None:
        r = self._one("SELECT role FROM memberships WHERE user_id = ? AND org_id = ?", (user_id, org_id))
        return r["role"] if r else None

    def rename_org(self, org_id: int, name: str) -> None:
        if not name.strip():
            raise Conflict("organization name is required")
        self._exec("UPDATE organizations SET name = ? WHERE id = ?", (name.strip(), org_id))  # slug is stable

    def delete_org(self, org_id: int) -> None:
        if org_id == DEFAULT_ORG_ID:
            raise Conflict("the local organization cannot be deleted")

        def go():
            for p in self._c.execute("SELECT id FROM projects WHERE org_id = ?", (org_id,)).fetchall():
                self._drop_project(p["id"])
            for t in ("memberships", "invites", "org_settings"):
                self._c.execute(f"DELETE FROM {t} WHERE org_id = ?", (org_id,))
            self._c.execute("DELETE FROM organizations WHERE id = ?", (org_id,))

        ids = [p["id"] for p in self._all("SELECT id FROM projects WHERE org_id = ?", (org_id,))]
        self._tx(go)
        for i in ids:
            self._store.drop_project_data(i)

    def members(self, org_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT u.id, u.email, u.is_active, m.role FROM memberships m JOIN users u ON u.id = m.user_id "
                         "WHERE m.org_id = ? ORDER BY u.email", (org_id,))

    def add_member(self, org_id: int, user_id: int, role: str) -> None:
        if role not in ROLES:
            raise Conflict("unknown role")
        try:
            self._exec("INSERT INTO memberships (user_id, org_id, role) VALUES (?, ?, ?)", (user_id, org_id, role))
        except sqlite3.IntegrityError:
            raise Conflict("already a member") from None

    def _owners(self, org_id: int) -> int:
        return self._c.execute("SELECT COUNT(*) FROM memberships WHERE org_id = ? AND role = 'owner'", (org_id,)).fetchone()[0]

    def set_role(self, org_id: int, user_id: int, role: str) -> None:
        if role not in ROLES:
            raise Conflict("unknown role")

        def go():
            cur = self._c.execute("SELECT role FROM memberships WHERE user_id = ? AND org_id = ?", (user_id, org_id)).fetchone()
            if cur is None:
                raise Conflict("not a member")
            if cur["role"] == "owner" and role != "owner" and self._owners(org_id) <= 1:
                raise Conflict("an organization needs at least one owner")
            self._c.execute("UPDATE memberships SET role = ? WHERE user_id = ? AND org_id = ?", (role, user_id, org_id))

        self._tx(go)

    def remove_member(self, org_id: int, user_id: int) -> None:
        def go():
            cur = self._c.execute("SELECT role FROM memberships WHERE user_id = ? AND org_id = ?", (user_id, org_id)).fetchone()
            if cur is None:
                raise Conflict("not a member")
            if cur["role"] == "owner" and self._owners(org_id) <= 1:
                raise Conflict("an organization needs at least one owner")
            self._c.execute("DELETE FROM memberships WHERE user_id = ? AND org_id = ?", (user_id, org_id))

        self._tx(go)

    # -- projects --------------------------------------------------------------------------
    def update_project(self, project_id: int, name: str, description: str = "") -> None:
        """Rename a project (its slug, and so its URLs, stay the same) and set its description."""
        name = (name or "").strip()
        if not name:
            raise Conflict("project name is required")
        self._exec("UPDATE projects SET name = ?, description = ? WHERE id = ?", (name[:100], (description or "").strip()[:500], project_id))

    def create_project(self, org_id: int, name: str) -> sqlite3.Row:
        name = name.strip()
        slug = slugify(name)
        if not slug:
            raise Conflict("project name is required (letters or digits)")
        try:
            pid = self._exec("INSERT INTO projects (org_id, name, slug, created_at) VALUES (?, ?, ?, ?)",
                             (org_id, name[:100], slug, int(time.time()))).lastrowid
        except sqlite3.IntegrityError:
            raise Conflict("a project with that name already exists") from None
        return self._one("SELECT * FROM projects WHERE id = ?", (pid,))

    def projects(self, org_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM projects WHERE org_id = ? ORDER BY name", (org_id,))

    def project(self, org_id: int, slug: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM projects WHERE org_id = ? AND slug = ?", (org_id, slug))

    def project_by_id(self, project_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM projects WHERE id = ?", (project_id,))

    def _drop_project(self, project_id: int) -> None:
        for t in ("tokens", "jobs"):
            self._c.execute(f"DELETE FROM {t} WHERE project_id = ?", (project_id,))
        self._c.execute("DELETE FROM projects WHERE id = ?", (project_id,))

    def delete_project(self, project_id: int) -> None:
        self._tx(lambda: self._drop_project(project_id))
        self._store.drop_project_data(project_id)
        self._local_ids = {k: v for k, v in self._local_ids.items() if v != project_id}

    def local_project_id(self, name: str | None) -> int:
        """LOCAL mode: the project for an X-OpenLogfire-Project value; created on first use."""
        slug = slugify(name or "") or "default"
        pid = self._local_ids.get(slug)
        if pid is None:
            row = self.project(DEFAULT_ORG_ID, slug)
            if row is None:  # bound what an unauthenticated local client can create
                if len(self.projects(DEFAULT_ORG_ID)) >= MAX_LOCAL_PROJECTS:
                    raise Conflict("too many projects in local mode")
                row = self.create_project(DEFAULT_ORG_ID, slug)
            pid = self._local_ids[slug] = row["id"]
        return pid

    # -- tokens ----------------------------------------------------------------------------
    def create_token(self, project_id: int, kind: str, name: str = "", expires_at: int | None = None) -> tuple[int, str]:
        """Returns (id, full token). The plaintext exists only in this return value. ``expires_at`` (unix seconds) is capped
        by the organization's key policy (Security & access > Key policy)."""
        if kind not in ("write", "read"):
            raise Conflict("kind must be write or read")
        cap = self._one("SELECT s.max_key_days FROM org_security s JOIN projects p ON p.org_id = s.org_id WHERE p.id = ?", (project_id,))
        if cap and cap[0]:
            limit = int(time.time()) + cap[0] * 86400
            expires_at = min(expires_at or limit, limit)
        token = new_token(kind)
        tid = self._exec(
            "INSERT INTO tokens (project_id, kind, name, token_prefix, token_hash, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (project_id, kind, name.strip()[:100] or f"{kind} token", token[:12], sha256(token), int(time.time()), expires_at)).lastrowid
        return tid, token

    def tokens(self, project_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM tokens WHERE project_id = ? ORDER BY id DESC", (project_id,))

    def revoke_token(self, project_id: int, token_id: int) -> None:
        self._exec("UPDATE tokens SET revoked_at = ? WHERE id = ? AND project_id = ? AND revoked_at IS NULL",
                   (int(time.time()), token_id, project_id))

    def lookup_token(self, token: str, kind: str) -> sqlite3.Row | None:
        """Active token row (with org_id) of this kind, else None. Touches last_used_at at most once a minute."""
        if token_kind(token) != kind or len(token) > 100:
            return None
        row = self._one("SELECT t.id, t.project_id, t.kind, p.org_id FROM tokens t JOIN projects p ON p.id = t.project_id "
                        "WHERE t.token_hash = ? AND t.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at > ?)", (sha256(token), int(time.time())))
        if row:
            now = time.monotonic()
            if now - self._touched.get(row["id"], -1e9) > TOKEN_TOUCH_S:
                self._touched[row["id"]] = now
                self._exec("UPDATE tokens SET last_used_at = ? WHERE id = ?", (int(time.time()), row["id"]))
        return row

    # -- sessions --------------------------------------------------------------------------
    def create_session(self, user_id: int) -> str:
        sid = secrets.token_hex(32)
        now = int(time.time())
        self._exec("DELETE FROM sessions WHERE expires_at < ?", (now,))
        self._exec("INSERT INTO sessions (id, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
                   (sha256(sid), user_id, now + SESSION_TTL_S, now))
        return sid

    def session_user(self, sid: str) -> sqlite3.Row | None:
        if not re.fullmatch(r"[0-9a-f]{64}", sid or ""):
            return None
        return self._one("SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
                         "WHERE s.id = ? AND s.expires_at > ? AND u.is_active = 1", (sha256(sid), int(time.time())))

    def delete_session(self, sid: str) -> None:
        self._exec("DELETE FROM sessions WHERE id = ?", (sha256(sid or ""),))

    # -- invites ---------------------------------------------------------------------------
    def create_invite(self, org_id: int, email: str, role: str) -> str:
        email = email.strip().lower()
        if role not in ROLES or not valid_email(email):
            raise Conflict("enter a valid email and role")
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        self._exec("INSERT INTO invites (org_id, email, role, token_hash, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                   (org_id, email, role, sha256(token), now, now + INVITE_TTL_S))
        return token

    def invite(self, token: str) -> sqlite3.Row | None:
        return self._one("SELECT i.*, o.name AS org_name FROM invites i JOIN organizations o ON o.id = i.org_id "
                         "WHERE i.token_hash = ? AND i.used_at IS NULL AND i.expires_at > ?", (sha256(token), int(time.time())))

    def accept_invite(self, token: str, password: str) -> int:
        """Single use: creates the user and membership, marks the invite used, in one transaction."""
        inv = self.invite(token)
        if inv is None:
            raise Conflict("this invite link is invalid or has expired")
        if len(password) < MIN_PASSWORD:
            raise Conflict(f"password must be at least {MIN_PASSWORD} characters")
        h = hash_password(password)

        def go():
            used = self._c.execute("UPDATE invites SET used_at = ? WHERE id = ? AND used_at IS NULL",
                                   (int(time.time()), inv["id"])).rowcount
            if not used:
                raise Conflict("this invite link is invalid or has expired")
            try:
                uid = self._c.execute("INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
                                      (inv["email"], h, int(time.time()))).lastrowid
            except sqlite3.IntegrityError:
                raise Conflict("this invite link is invalid or has expired") from None
            self._c.execute("INSERT INTO memberships (user_id, org_id, role) VALUES (?, ?, ?)", (uid, inv["org_id"], inv["role"]))
            return uid

        return self._tx(go)
