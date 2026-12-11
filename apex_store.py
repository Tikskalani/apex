"""APEX local storage: the job pipeline, its timeline, apply kits and score history.

Pure stdlib (sqlite3). One database file beside the server (`apex.db`, or
$APEX_DB). Every public function opens its own short-lived connection (and
closes it), so it is safe to call from ThreadingHTTPServer's request threads.

Rules:
- Every row belongs to an `owner`. Running locally there is one owner, ''. In
  the hosted demo each signed-in visitor gets a random owner id, so visitors
  never see each other's data. Every query filters by owner; a row owned by
  someone else is indistinguishable from a missing row ("not found").
- Applications are mutable records; every status change also appends an event.
- Events and artifacts are append-only.
- Validation lives here, not in the HTTP layer: callers get StoreError with a
  message fit to show the user.
"""
import json
import re
import os
import sqlite3
import uuid
import base64
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

STATUSES = ('saved', 'applied', 'interview', 'offer', 'rejected', 'withdrawn')
ACTIVE = ('saved', 'applied', 'interview')          # still in play
SOURCES = ('manual', 'tailor', 'gmail', 'jobs', 'import', 'agent')
QUEUE_STATUSES = ('proposed', 'approved', 'preparing', 'ready', 'applied', 'skipped', 'failed')
MAX_PROFILES_PER_OWNER = 10
MAX_QUEUE_PER_PROFILE = 3000        # old skipped / applied rows are kept so a job is never proposed twice
ARTIFACT_KINDS = ('tailored_resume', 'cover_letter', 'followup', 'outreach', 'note', 'interview_prep', 'company_brief',
                  'warm_path', 'submission_record')
FOLLOWUP_MODES = ('auto', 'draft', 'off')
FOLLOWUP_AFTER_DAYS = 7
MAX_TEXT = 200_000           # per artifact; a resume is ~5 KB
MAX_APPS_PER_OWNER = 2000    # a hosted visitor can't fill the disk
MAX_ARTIFACTS_PER_APP = 50
MAX_OWNER_BYTES = 20_000_000 # notes + artifacts per owner
MAX_SCORES_PER_OWNER = 200

TABLES = """
CREATE TABLE IF NOT EXISTS applications (
    id             TEXT PRIMARY KEY,
    owner          TEXT NOT NULL DEFAULT '',
    company        TEXT NOT NULL CHECK (length(trim(company)) > 0),
    role           TEXT NOT NULL CHECK (length(trim(role)) > 0),
    url            TEXT NOT NULL DEFAULT '',
    location       TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL CHECK (status IN ('saved','applied','interview','offer','rejected','withdrawn')),
    applied_on     TEXT,                 -- YYYY-MM-DD, set when status first reaches 'applied' or beyond
    next_action_on TEXT,                 -- YYYY-MM-DD, when to follow up
    notes          TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT 'manual',
    contact_email  TEXT NOT NULL DEFAULT '',   -- the recruiter or hiring contact, when known
    contact_name   TEXT NOT NULL DEFAULT '',
    followups_sent INTEGER NOT NULL DEFAULT 0,
    last_reply_on  TEXT,                       -- YYYY-MM-DD of the last reply from the employer
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id TEXT NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    at             TEXT NOT NULL,
    kind           TEXT NOT NULL,
    detail         TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS artifacts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id TEXT NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    kind           TEXT NOT NULL,
    content        TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS score_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    owner        TEXT NOT NULL DEFAULT '',
    job_title    TEXT NOT NULL,
    sector       TEXT NOT NULL DEFAULT 'general',
    score_before INTEGER,
    score_after  INTEGER,
    keywords     TEXT NOT NULL DEFAULT '[]',   -- the run's requirements [{name, pct}]: the drift baseline
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (       -- one per person the job agent searches for
    id           TEXT PRIMARY KEY,
    owner        TEXT NOT NULL DEFAULT '',
    name         TEXT NOT NULL CHECK (length(trim(name)) > 0),
    base_resume  TEXT NOT NULL DEFAULT '',
    targets      TEXT NOT NULL DEFAULT '[]',   -- job titles, e.g. ["AI Engineer", "Backend Engineer"]
    location     TEXT NOT NULL DEFAULT '',
    remote_ok    INTEGER NOT NULL DEFAULT 1,
    daily_limit  INTEGER NOT NULL DEFAULT 30,
    min_fit      INTEGER NOT NULL DEFAULT 35,
    auto_prepare INTEGER NOT NULL DEFAULT 5,   -- the best N new matches of each scan are prepared without asking
    auto_submit  INTEGER NOT NULL DEFAULT 0,   -- the agent submits prepared applications itself
    answers      TEXT NOT NULL DEFAULT '{}',   -- application answers: work authorization, sponsorship, demographics...
    followups    TEXT NOT NULL DEFAULT 'draft',  -- auto (send when a recruiter address is known) | draft | off
    digest_email TEXT NOT NULL DEFAULT '',     -- the morning digest goes here when SMTP is set up
    skip_ghosts  INTEGER NOT NULL DEFAULT 1,   -- likely ghost postings are not proposed
    review_first INTEGER NOT NULL DEFAULT 0,   -- the agent fills and waits for a person to press Submit
    min_fit_submit INTEGER NOT NULL DEFAULT 55, -- the quality bar: fit below this is never sent unasked
    tier         TEXT NOT NULL DEFAULT 'economy', -- economy (base optimized once, cheap per-job alignment) | best
    base_tailored TEXT NOT NULL DEFAULT '',    -- the base resume after the full pipeline (economy tier)
    base_key     TEXT NOT NULL DEFAULT '',     -- hash of what base_tailored was made from; stale when it differs
    base_parts   TEXT NOT NULL DEFAULT '{}',   -- lean tier: {key, struct, letter} made once from base_tailored
    active       INTEGER NOT NULL DEFAULT 1,   -- scanned every morning
    last_scan    TEXT,                         -- YYYY-MM-DD (local) of the last scan
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS queue (          -- jobs the agent proposed, and what happened to each
    id             TEXT PRIMARY KEY,
    owner          TEXT NOT NULL DEFAULT '',
    profile_id     TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    job_key        TEXT NOT NULL,              -- company + title (+ url): the same job is never proposed twice
    title          TEXT NOT NULL,
    company        TEXT NOT NULL DEFAULT '',
    location       TEXT NOT NULL DEFAULT '',
    url            TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT '',
    salary         TEXT NOT NULL DEFAULT '',
    posted         TEXT NOT NULL DEFAULT '',
    posting        TEXT NOT NULL DEFAULT '',   -- the posting text the kit is tailored to
    fit            INTEGER NOT NULL DEFAULT 0,
    reasons        TEXT NOT NULL DEFAULT '{}', -- {matched: [...], missing: [...]}
    status         TEXT NOT NULL CHECK (status IN ('proposed','approved','preparing','ready','applied','skipped','failed')),
    kit            TEXT NOT NULL DEFAULT '{}', -- {resume, cover_letter, changes, gaps, error}
    application_id TEXT,
    scanned_on     TEXT NOT NULL,              -- YYYY-MM-DD the agent found it
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS radar (           -- what a day's scanned postings asked for (the market radar)
    owner      TEXT NOT NULL DEFAULT '',
    profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    day        TEXT NOT NULL,                  -- YYYY-MM-DD
    data       TEXT NOT NULL,                  -- {postings, terms: {term: n}, families: {id: n}}
    PRIMARY KEY (owner, profile_id, day)
);
CREATE TABLE IF NOT EXISTS seen_mail (       -- messages the reply reader has handled (never the message itself)
    owner   TEXT NOT NULL DEFAULT '',
    key     TEXT NOT NULL,                     -- hash of sender, subject and date
    seen_at TEXT NOT NULL,
    PRIMARY KEY (owner, key)
);
CREATE TABLE IF NOT EXISTS clients (         -- workspaces: one per person an agency works for (owner = id)
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL CHECK (length(trim(name)) > 0),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS logins (          -- sign-ins APEX created for the person on employers' career sites
    owner      TEXT NOT NULL DEFAULT '',
    host       TEXT NOT NULL,
    email      TEXT NOT NULL,
    password   TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner, host)
);
CREATE TABLE IF NOT EXISTS sightings (       -- every time a scan saw a job: how long it has been up, how often it reappears
    owner      TEXT NOT NULL DEFAULT '',
    job_key    TEXT NOT NULL,
    first_seen TEXT NOT NULL,                  -- YYYY-MM-DD
    last_seen  TEXT NOT NULL,
    times      INTEGER NOT NULL DEFAULT 1,
    posted     TEXT NOT NULL DEFAULT '',       -- the posting date the source showed first
    reposted   INTEGER NOT NULL DEFAULT 0,     -- how many times the shown posting date moved forward
    PRIMARY KEY (owner, job_key)
);
CREATE TABLE IF NOT EXISTS facts (           -- the evidence vault: things the candidate confirmed are true
    id         TEXT PRIMARY KEY,
    owner      TEXT NOT NULL DEFAULT '',
    topic      TEXT NOT NULL DEFAULT '',      -- the role, project or repo it is about ('' = general)
    text       TEXT NOT NULL CHECK (length(trim(text)) > 0),
    source     TEXT NOT NULL DEFAULT 'manual',  -- manual | answer | github
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS spend (
    day   TEXT PRIMARY KEY,              -- UTC YYYY-MM-DD
    units INTEGER NOT NULL DEFAULT 0     -- AI cost units used that day (hosted demo)
);
"""

INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS applications_dedupe_owner
    ON applications (owner, lower(trim(company)), lower(trim(role)), url);
CREATE INDEX IF NOT EXISTS applications_owner ON applications (owner, updated_at);
CREATE INDEX IF NOT EXISTS events_app ON events (application_id, at);
CREATE INDEX IF NOT EXISTS artifacts_app ON artifacts (application_id, kind, created_at);
CREATE INDEX IF NOT EXISTS score_owner_title ON score_history (owner, lower(job_title), created_at);
CREATE UNIQUE INDEX IF NOT EXISTS queue_job ON queue (owner, profile_id, job_key);
CREATE UNIQUE INDEX IF NOT EXISTS facts_text ON facts (owner, lower(topic), lower(text));
CREATE INDEX IF NOT EXISTS queue_status ON queue (owner, profile_id, status, fit);
"""


class StoreError(ValueError):
    """Bad input. The message is safe and useful to show the user."""


def db_path():
    return os.environ.get('APEX_DB') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'apex.db')


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _today():
    return datetime.now(timezone.utc).date().isoformat()      # UTC, like _now() and the spend table


def _connect():
    conn = sqlite3.connect(db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


@contextmanager
def _db(immediate=False):
    """One transaction on a fresh connection: commit on success, roll back on
    error, always close. immediate=True takes the write lock up front, so a
    read-then-write cannot interleave with another request's write."""
    conn = _connect()
    try:
        if immediate:
            conn.execute('BEGIN IMMEDIATE')
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def init():
    parent = os.path.dirname(db_path())
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _db() as conn:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.executescript(TABLES)
        # Databases created before owners existed: add the column in place.
        # Existing rows become owner '' (the local user), which is what they were.
        def has_owner(table):
            return any(r['name'] == 'owner' for r in conn.execute('SELECT name FROM pragma_table_info(?)', (table,)))
        if not has_owner('applications'):
            conn.execute("ALTER TABLE applications ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
        if not has_owner('score_history'):
            conn.execute("ALTER TABLE score_history ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
        if not any(r['name'] == 'keywords' for r in conn.execute("SELECT name FROM pragma_table_info('score_history')")):
            conn.execute("ALTER TABLE score_history ADD COLUMN keywords TEXT NOT NULL DEFAULT '[]'")
        if not any(r['name'] == 'auto_prepare' for r in conn.execute("SELECT name FROM pragma_table_info('profiles')")):
            conn.execute('ALTER TABLE profiles ADD COLUMN auto_prepare INTEGER NOT NULL DEFAULT 5')
        if not any(r['name'] == 'auto_submit' for r in conn.execute("SELECT name FROM pragma_table_info('profiles')")):
            conn.execute('ALTER TABLE profiles ADD COLUMN auto_submit INTEGER NOT NULL DEFAULT 0')
            conn.execute("ALTER TABLE profiles ADD COLUMN answers TEXT NOT NULL DEFAULT '{}'")
        if not any(r['name'] == 'followups' for r in conn.execute("SELECT name FROM pragma_table_info('profiles')")):
            conn.execute("ALTER TABLE profiles ADD COLUMN followups TEXT NOT NULL DEFAULT 'draft'")
            conn.execute("ALTER TABLE profiles ADD COLUMN digest_email TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE profiles ADD COLUMN skip_ghosts INTEGER NOT NULL DEFAULT 1")
        if not any(r['name'] == 'review_first' for r in conn.execute("SELECT name FROM pragma_table_info('profiles')")):
            conn.execute('ALTER TABLE profiles ADD COLUMN review_first INTEGER NOT NULL DEFAULT 0')
            conn.execute('ALTER TABLE profiles ADD COLUMN min_fit_submit INTEGER NOT NULL DEFAULT 55')
        if not any(r['name'] == 'tier' for r in conn.execute("SELECT name FROM pragma_table_info('profiles')")):
            conn.execute("ALTER TABLE profiles ADD COLUMN tier TEXT NOT NULL DEFAULT 'economy'")
            conn.execute("ALTER TABLE profiles ADD COLUMN base_tailored TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE profiles ADD COLUMN base_key TEXT NOT NULL DEFAULT ''")
        if not any(r['name'] == 'base_parts' for r in conn.execute("SELECT name FROM pragma_table_info('profiles')")):
            conn.execute("ALTER TABLE profiles ADD COLUMN base_parts TEXT NOT NULL DEFAULT '{}'")
        if not any(r['name'] == 'contact_email' for r in conn.execute("SELECT name FROM pragma_table_info('applications')")):
            conn.execute("ALTER TABLE applications ADD COLUMN contact_email TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE applications ADD COLUMN contact_name TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE applications ADD COLUMN followups_sent INTEGER NOT NULL DEFAULT 0")
            conn.execute("ALTER TABLE applications ADD COLUMN last_reply_on TEXT")
        conn.execute('DROP INDEX IF EXISTS applications_dedupe')     # pre-owner index
        conn.execute('DROP INDEX IF EXISTS score_title')
        conn.executescript(INDEXES)


# ── validation ────────────────────────────────────────────────────────────────

def _text(v, field, limit=500, required=False):
    s = '' if v is None else str(v).strip()
    if required and not s:
        raise StoreError(f'{field} is required')
    if len(s) > limit:
        raise StoreError(f'{field} is too long ({len(s)} > {limit} characters)')
    return s


def _status(v):
    s = (v or 'applied').strip().lower()
    if s not in STATUSES:
        raise StoreError(f'status must be one of: {", ".join(STATUSES)}')
    return s


def _day(v, field):
    if v in (None, ''):
        return None
    try:
        return date.fromisoformat(str(v).strip()[:10]).isoformat()
    except ValueError:
        raise StoreError(f'{field} must be a date like 2026-10-08')


def _url(v):
    s = _text(v, 'url', 2000)
    if s and not s.lower().startswith(('http://', 'https://')):
        raise StoreError('url must start with http:// or https://')
    return s


def _row(r):
    d = dict(r)
    d.pop('owner', None)          # internal; never sent to the browser
    d['followup_due'] = _followup_due(d)
    return d


def _followup_due(a):
    if a['status'] not in ('applied', 'interview'):
        return False
    if a.get('next_action_on'):
        return a['next_action_on'] <= _today()
    if a.get('applied_on'):
        return a['applied_on'] <= (date.fromisoformat(_today()) - timedelta(days=FOLLOWUP_AFTER_DAYS)).isoformat()
    return False


def _event(conn, app_id, kind, **detail):
    conn.execute('INSERT INTO events (application_id, at, kind, detail) VALUES (?,?,?,?)',
                 (app_id, _now(), kind, json.dumps(detail, ensure_ascii=False)))


def _find_dupe(conn, owner, company, role, url):
    return conn.execute(
        'SELECT * FROM applications WHERE owner = ? AND lower(trim(company)) = lower(?)'
        ' AND lower(trim(role)) = lower(?) AND url = ?', (owner, company, role, url)).fetchone()


# ── applications ──────────────────────────────────────────────────────────────

def create_application(data, *, owner=''):
    """Create, or return the existing row if company+role+url already exists
    for this owner. Returns (application, created: bool)."""
    company = _text(data.get('company'), 'company', 200, required=True)
    role = _text(data.get('role'), 'role', 200, required=True)
    url = _url(data.get('url'))
    status = _status(data.get('status'))
    source = (data.get('source') or 'manual').strip().lower()
    if source not in SOURCES:
        raise StoreError(f'source must be one of: {", ".join(SOURCES)}')
    applied_on = _day(data.get('applied_on') or data.get('date'), 'applied_on')
    if not applied_on and status != 'saved':
        applied_on = _today()
    now = _now()
    rec = {
        'id': uuid.uuid4().hex, 'company': company, 'role': role, 'url': url,
        'location': _text(data.get('location'), 'location', 200), 'status': status,
        'applied_on': applied_on, 'next_action_on': _day(data.get('next_action_on'), 'next_action_on'),
        'notes': _text(data.get('notes'), 'notes', 20_000), 'source': source,
        'created_at': now, 'updated_at': now,
    }
    with _db(immediate=True) as conn:
        existing = _find_dupe(conn, owner, company, role, url)
        if existing:
            return _row(existing), False
        n = conn.execute('SELECT count(*) FROM applications WHERE owner = ?', (owner,)).fetchone()[0]
        if n >= MAX_APPS_PER_OWNER:
            raise StoreError(f'pipeline is full ({MAX_APPS_PER_OWNER} applications); delete some first')
        if rec['notes']:
            _check_owner_bytes(conn, owner, len(rec['notes']))
        try:
            conn.execute(
                'INSERT INTO applications (id, owner, company, role, url, location, status, applied_on,'
                ' next_action_on, notes, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (rec['id'], owner, rec['company'], rec['role'], rec['url'], rec['location'], rec['status'],
                 rec['applied_on'], rec['next_action_on'], rec['notes'], rec['source'],
                 rec['created_at'], rec['updated_at']))
        except sqlite3.IntegrityError:
            # Lost a race with an identical create on another request thread.
            existing = _find_dupe(conn, owner, company, role, url)
            if existing:
                return _row(existing), False
            raise
        _event(conn, rec['id'], 'created', status=status, source=source)
    return get_application(rec['id'], owner=owner), True


def get_application(app_id, *, owner='', with_history=False):
    with _db() as conn:
        r = conn.execute('SELECT * FROM applications WHERE id = ? AND owner = ?', (app_id, owner)).fetchone()
        if not r:
            raise StoreError('application not found')
        a = _row(r)
        if with_history:
            a['events'] = [dict(e, detail=json.loads(e['detail']))
                           for e in conn.execute('SELECT at, kind, detail FROM events WHERE application_id = ? ORDER BY id',
                                                 (app_id,))]
            a['artifacts'] = [dict(x) for x in conn.execute(
                'SELECT id, kind, content, created_at FROM artifacts WHERE application_id = ? ORDER BY id DESC',
                (app_id,))]
    return a


def list_applications(*, owner=''):
    with _db() as conn:
        rows = [_row(r) for r in conn.execute(
            'SELECT * FROM applications WHERE owner = ? ORDER BY updated_at DESC', (owner,))]
        kits = {r['application_id']: r['n'] for r in conn.execute(
            'SELECT a.application_id, count(*) AS n FROM artifacts a JOIN applications p ON p.id = a.application_id'
            ' WHERE p.owner = ? GROUP BY a.application_id', (owner,))}
    for a in rows:
        a['artifact_count'] = kits.get(a['id'], 0)
    return rows


def update_application(app_id, changes, *, owner=''):
    allowed = {'status', 'notes', 'next_action_on', 'url', 'location', 'company', 'role', 'applied_on', 'contact_email',
               'contact_name'}
    unknown = set(changes) - allowed - {'id'}
    if unknown:
        raise StoreError(f'cannot update: {", ".join(sorted(unknown))}')
    with _db(immediate=True) as conn:
        r = conn.execute('SELECT * FROM applications WHERE id = ? AND owner = ?', (app_id, owner)).fetchone()
        if not r:
            raise StoreError('application not found')
        _apply_update(conn, app_id, _row(r), changes, owner)
    return get_application(app_id, owner=owner)


def _apply_update(conn, app_id, current, changes, owner):
    upd = {}
    if 'status' in changes:
        upd['status'] = _status(changes['status'])
    if 'notes' in changes:
        upd['notes'] = _text(changes['notes'], 'notes', 20_000)
    if 'next_action_on' in changes:
        upd['next_action_on'] = _day(changes['next_action_on'], 'next_action_on')
    if 'applied_on' in changes:
        upd['applied_on'] = _day(changes['applied_on'], 'applied_on')
    if 'url' in changes:
        upd['url'] = _url(changes['url'])
    if 'location' in changes:
        upd['location'] = _text(changes['location'], 'location', 200)
    for f in ('company', 'role'):
        if f in changes:
            upd[f] = _text(changes[f], f, 200, required=True)
    if 'contact_email' in changes:
        v = _text(changes['contact_email'], 'contact email', 200)
        if v and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', v):
            raise StoreError('contact email does not look like an address')
        upd['contact_email'] = v
    if 'contact_name' in changes:
        upd['contact_name'] = _text(changes['contact_name'], 'contact name', 200)
    if not upd:
        return
    if 'notes' in upd and len(upd['notes']) > len(current['notes']):
        _check_owner_bytes(conn, owner, len(upd['notes']) - len(current['notes']))
    # Moving out of 'saved' is the moment of applying.
    if upd.get('status') and upd['status'] != 'saved' and not current['applied_on'] and 'applied_on' not in upd:
        upd['applied_on'] = _today()
    m = {**current, **upd, 'updated_at': _now()}
    if 'status' in upd and upd['status'] in ('interview', 'offer', 'rejected') and upd['status'] != current['status']:
        m['last_reply_on'] = _today()                     # the employer answered
    try:
        conn.execute(
            'UPDATE applications SET company = ?, role = ?, url = ?, location = ?, status = ?, applied_on = ?,'
            ' next_action_on = ?, notes = ?, contact_email = ?, contact_name = ?, last_reply_on = ?, updated_at = ?'
            ' WHERE id = ? AND owner = ?',
            (m['company'], m['role'], m['url'], m['location'], m['status'], m['applied_on'],
             m['next_action_on'], m['notes'], m.get('contact_email') or '', m.get('contact_name') or '',
             m.get('last_reply_on'), m['updated_at'], app_id, owner))
    except sqlite3.IntegrityError:
        raise StoreError('another application already has this company, role and link')
    if 'status' in upd and upd['status'] != current['status']:
        _event(conn, app_id, 'status', frm=current['status'], to=upd['status'])
    if 'notes' in upd and upd['notes'] != current['notes']:
        _event(conn, app_id, 'note')


def delete_application(app_id, *, owner=''):
    with _db() as conn:
        n = conn.execute('DELETE FROM applications WHERE id = ? AND owner = ?', (app_id, owner)).rowcount
    if not n:
        raise StoreError('application not found')


def import_applications(items, source='import', *, owner=''):
    """Bulk create with dedupe (localStorage migration, Gmail scan).
    Returns counts. Invalid rows are skipped and reported, never half-saved."""
    if not isinstance(items, list):
        raise StoreError('items must be a list')
    created, duplicates, skipped = 0, 0, []
    for i, it in enumerate(items[:1000]):
        try:
            it = it if isinstance(it, dict) else {}
            _, was_new = create_application({**it, 'source': it.get('source') or source}, owner=owner)
            created += was_new
            duplicates += not was_new
        except StoreError as e:
            skipped.append({'index': i, 'error': str(e)})
    return {'created': created, 'duplicates': duplicates, 'skipped': skipped}


def summary(*, owner=''):
    apps = list_applications(owner=owner)
    by = {s: sum(1 for a in apps if a['status'] == s) for s in STATUSES}
    sent = sum(by[s] for s in ('applied', 'interview', 'offer', 'rejected'))
    progressed = by['interview'] + by['offer']
    return {
        'total': len(apps), 'by_status': by, 'sent': sent,
        'response_rate': round(progressed / sent * 100) if sent else None,
        'followups_due': sum(1 for a in apps if a['followup_due']),
    }


# ── artifacts (apply kit) ─────────────────────────────────────────────────────

def add_artifact(app_id, kind, content, *, owner=''):
    if kind not in ARTIFACT_KINDS:
        raise StoreError(f'kind must be one of: {", ".join(ARTIFACT_KINDS)}')
    content = '' if content is None else str(content)
    if not content.strip():
        raise StoreError('content is empty')
    if len(content) > MAX_TEXT:
        raise StoreError('content is too large')
    get_application(app_id, owner=owner)   # raises if missing or someone else's
    with _db(immediate=True) as conn:
        n = conn.execute('SELECT count(*) FROM artifacts WHERE application_id = ?', (app_id,)).fetchone()[0]
        if n >= MAX_ARTIFACTS_PER_APP:
            raise StoreError(f'this application already has {MAX_ARTIFACTS_PER_APP} saved documents; delete it or start a new one')
        _check_owner_bytes(conn, owner, len(content))
        cur = conn.execute('INSERT INTO artifacts (application_id, kind, content, created_at) VALUES (?,?,?,?)',
                           (app_id, kind, content, _now()))
        _event(conn, app_id, 'artifact', artifact=kind)
        conn.execute('UPDATE applications SET updated_at = ? WHERE id = ?', (_now(), app_id))
    return cur.lastrowid


def _check_owner_bytes(conn, owner, adding):
    used = conn.execute(
        'SELECT coalesce((SELECT sum(length(notes)) FROM applications WHERE owner = ?), 0)'
        ' + coalesce((SELECT sum(length(a.content)) FROM artifacts a JOIN applications p ON p.id = a.application_id'
        ' WHERE p.owner = ?), 0)', (owner, owner)).fetchone()[0]
    if used + adding > MAX_OWNER_BYTES:
        raise StoreError('your saved documents are using all the space this demo allows; delete some applications first')


def record_followup_sent(app_id, days=FOLLOWUP_AFTER_DAYS, *, owner='', by='you', to=''):
    """Mark that a follow-up went out; schedule the next one."""
    get_application(app_id, owner=owner)
    nxt = (date.fromisoformat(_today()) + timedelta(days=days)).isoformat()
    with _db() as conn:
        conn.execute('UPDATE applications SET next_action_on = ?, followups_sent = followups_sent + 1, updated_at = ?'
                     ' WHERE id = ? AND owner = ?', (nxt, _now(), app_id, owner))
        _event(conn, app_id, 'followup_sent', next_action_on=nxt, by=by, to=to)
    return get_application(app_id, owner=owner)


def mark_ghosted(app_id, *, owner=''):
    """Note that the employer has been silent long enough to stop waiting (the status stays)."""
    with _db() as conn:
        if conn.execute('SELECT 1 FROM events WHERE application_id = ? AND kind = ?', (app_id, 'ghosted')).fetchone():
            return False
        _event(conn, app_id, 'ghosted')
        conn.execute('UPDATE applications SET updated_at = ? WHERE id = ? AND owner = ?', (_now(), app_id, owner))
    return True


def mail_is_new(key, *, owner=''):
    """True the first time `key` is seen (and remembers it); False after."""
    with _db(immediate=True) as conn:
        cur = conn.execute('INSERT OR IGNORE INTO seen_mail (owner, key, seen_at) VALUES (?,?,?)', (owner, str(key)[:80], _now()))
        return cur.rowcount == 1


def record_reply(app_id, note, *, owner='', status=None, replied=True):
    """The employer wrote back about an application: the day is kept (last_reply_on), the note is
    added, and with `status` the application moves there (forward only is the caller's rule)."""
    with _db(immediate=True) as conn:
        r = conn.execute('SELECT notes FROM applications WHERE id = ? AND owner = ?', (app_id, owner)).fetchone()
        if not r:
            raise StoreError('application not found')
        notes = ((r['notes'] or '').rstrip() + '\n' + str(note or '').strip()).strip()[:20_000]
        conn.execute('UPDATE applications SET last_reply_on = COALESCE(?, last_reply_on), notes = ?, updated_at = ?'
                     ' WHERE id = ? AND owner = ?', (_today() if replied else None, notes, _now(), app_id, owner))
        _event(conn, app_id, 'note')
    if status:
        update_application(app_id, {'status': status}, owner=owner)
    return get_application(app_id, owner=owner)


def events_since(since_iso, *, owner=''):
    """Events on this owner's applications at or after `since_iso`: [{application_id, at, kind, detail, company, role}]."""
    with _db() as conn:
        rows = conn.execute('SELECT e.application_id, e.at, e.kind, e.detail, a.company, a.role, a.status FROM events e'
                            ' JOIN applications a ON a.id = e.application_id WHERE a.owner = ? AND e.at >= ? ORDER BY e.at',
                            (owner, since_iso)).fetchall()
    return [dict(r, detail=json.loads(r['detail'] or '{}')) for r in rows]


# ── daily AI budget (hosted demo) ─────────────────────────────────────────────

def try_spend(day, units, cap):
    """Atomically add `units` to `day` unless that would exceed `cap`.
    Persisted so a restarted (auto-stopped) machine can't reset the cap."""
    with _db() as conn:
        conn.execute('INSERT OR IGNORE INTO spend (day, units) VALUES (?, 0)', (day,))
        cur = conn.execute('UPDATE spend SET units = units + ? WHERE day = ? AND units + ? <= ?',
                           (units, day, units, cap))
        return cur.rowcount == 1


def spent(day):
    with _db() as conn:
        r = conn.execute('SELECT units FROM spend WHERE day = ?', (day,)).fetchone()
    return r['units'] if r else 0


# ── score history (drift baseline) ────────────────────────────────────────────

def _score(v):
    try:
        n = round(float(v))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, n))


def record_score(job_title, sector, before, after, *, owner='', keywords=None):
    """keywords: the run's requirements [{name, pct}], so a later drift check can
    re-count the same list on fresh postings (like with like)."""
    title = _text(job_title, 'job_title', 200, required=True)
    b, a = _score(before), _score(after)
    if a is None:
        raise StoreError('score_after must be a number')
    kws = [{'name': str(k.get('name'))[:80], 'pct': _score(k.get('pct'))}
           for k in (keywords or []) if isinstance(k, dict) and k.get('name')][:40]
    with _db() as conn:
        conn.execute('INSERT INTO score_history (owner, job_title, sector, score_before, score_after, keywords, created_at)'
                     ' VALUES (?,?,?,?,?,?,?)', (owner, title, (sector or 'general').strip(), b, a,
                                                 json.dumps(kws, ensure_ascii=False), _now()))
        conn.execute('DELETE FROM score_history WHERE owner = ? AND id NOT IN (SELECT id FROM score_history'
                     ' WHERE owner = ? ORDER BY id DESC LIMIT ?)', (owner, owner, MAX_SCORES_PER_OWNER))


def latest_score(job_title, *, owner=''):
    with _db() as conn:
        r = conn.execute('SELECT * FROM score_history WHERE owner = ? AND lower(job_title) = lower(?)'
                         ' ORDER BY id DESC LIMIT 1', (owner, (job_title or '').strip())).fetchone()
    if not r:
        return None
    d = dict(r)
    d.pop('owner', None)
    try:
        d['keywords'] = json.loads(d.get('keywords') or '[]')
    except ValueError:
        d['keywords'] = []
    return d


# ── maintenance ───────────────────────────────────────────────────────────────

def ping():
    """Raises if the database cannot be read (used by /health)."""
    with _db() as conn:
        conn.execute('SELECT 1 FROM spend LIMIT 1').fetchall()


def purge_inactive_owners(days):
    """Hosted demo: delete every non-local owner's data untouched for `days`
    (sessions last 14 days, so nobody can come back to it). The local user ''
    is never purged. Returns the number of applications removed."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec='seconds')
    with _db(immediate=True) as conn:
        stale = [r['owner'] for r in conn.execute(
            "SELECT owner FROM (SELECT owner, max(updated_at) AS t FROM applications WHERE owner != '' GROUP BY owner"
            " UNION ALL SELECT owner, max(created_at) FROM score_history WHERE owner != '' GROUP BY owner)"
            " GROUP BY owner HAVING max(t) < ?", (cutoff,))]
        n = 0
        for o in stale:
            n += conn.execute('DELETE FROM applications WHERE owner = ?', (o,)).rowcount
            conn.execute('DELETE FROM score_history WHERE owner = ?', (o,))
        conn.execute("DELETE FROM spend WHERE day < ?", ((datetime.now(timezone.utc) - timedelta(days=90)).date().isoformat(),))
    return n


# ── job agent: profiles and the apply queue ──────────────────────────────────

def _profile_row(r):
    d = dict(r)
    d.pop('owner', None)
    d['targets'] = json.loads(d.get('targets') or '[]')
    d['remote_ok'] = bool(d['remote_ok'])
    d['active'] = bool(d['active'])
    d['auto_submit'] = bool(d.get('auto_submit'))
    d['answers'] = json.loads(d.get('answers') or '{}')
    d['skip_ghosts'] = bool(d.get('skip_ghosts', 1))
    d['followups'] = d.get('followups') or 'draft'
    d['digest_email'] = d.get('digest_email') or ''
    d['review_first'] = bool(d.get('review_first'))
    d['min_fit_submit'] = int(d.get('min_fit_submit') if d.get('min_fit_submit') is not None else 55)
    d['tier'] = d.get('tier') if d.get('tier') in TIERS else 'economy'
    d['base_tailored'] = d.get('base_tailored') or ''
    d['base_key'] = d.get('base_key') or ''
    try:
        d['base_parts'] = json.loads(d.get('base_parts') or '{}') or {}
    except ValueError:
        d['base_parts'] = {}
    return d


TIERS = ('economy', 'best', 'lean')


def _int(v, field, lo, hi, default):
    try:
        n = int(v if v not in (None, '') else default)
    except (TypeError, ValueError):
        raise StoreError(f'{field} must be a number')
    return max(lo, min(hi, n))


def save_profile(data, *, owner=''):
    """Create a profile, or update it when data has the id of one of this owner's profiles."""
    targets = data.get('targets')
    if isinstance(targets, str):
        targets = [t for t in (x.strip() for x in targets.replace('\n', ',').split(',')) if t]
    targets = [_text(t, 'target title', 120) for t in (targets or []) if str(t or '').strip()][:6]
    rec = {'name': _text(data.get('name'), 'name', 80, required=True),
           'base_resume': _text(data.get('base_resume'), 'base resume', 40_000),
           'targets': json.dumps(targets, ensure_ascii=False),
           'location': _text(data.get('location'), 'location', 120),
           'remote_ok': 1 if data.get('remote_ok', True) not in (False, 0, '0', 'false') else 0,
           'daily_limit': _int(data.get('daily_limit'), 'daily limit', 1, 200, 30),
           'min_fit': _int(data.get('min_fit'), 'minimum fit', 0, 90, 35),
           'auto_prepare': _int(data.get('auto_prepare'), 'prepared automatically', 0, 200, 5),
           'active': 1 if data.get('active', True) not in (False, 0, '0', 'false') else 0,
           'auto_submit': 1 if data.get('auto_submit') not in (None, False, 0, '0', 'false', '') else 0,
           'answers': None,                               # set below: the saved custom answers are kept
           'followups': data.get('followups') if data.get('followups') in FOLLOWUP_MODES else 'draft',
           'digest_email': _text(data.get('digest_email'), 'digest email', 200),
           'skip_ghosts': 1 if data.get('skip_ghosts', True) not in (False, 0, '0', 'false') else 0,
           'review_first': 1 if data.get('review_first') not in (None, False, 0, '0', 'false', '') else 0,
           'min_fit_submit': _int(data.get('min_fit_submit'), 'minimum fit to submit', 0, 100, 55),
           'tier': data.get('tier') if data.get('tier') in TIERS else 'economy'}
    if rec['digest_email'] and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', rec['digest_email']):
        raise StoreError('digest email does not look like an address')
    now = _now()
    with _db(immediate=True) as conn:
        pid = str(data.get('id') or '')
        row = conn.execute('SELECT id, answers FROM profiles WHERE id = ? AND owner = ?', (pid, owner)).fetchone() if pid else None
        given = data.get('answers') if isinstance(data.get('answers'), dict) else {}
        if row:                                           # what the editor does not send is kept
            try:
                old = json.loads(row['answers'] or '{}') or {}
                given = dict(given, **{k: old[k] for k in ('custom', 'bank') if k not in given and old.get(k)})
            except ValueError:
                pass
        rec['answers'] = json.dumps(_answers(given), ensure_ascii=False)
        vals = (rec['name'], rec['base_resume'], rec['targets'], rec['location'], rec['remote_ok'],
                rec['daily_limit'], rec['min_fit'], rec['auto_prepare'], rec['active'], rec['auto_submit'], rec['answers'],
                rec['followups'], rec['digest_email'], rec['skip_ghosts'], rec['review_first'], rec['min_fit_submit'],
                rec['tier'])
        if row:
            conn.execute('UPDATE profiles SET name = ?, base_resume = ?, targets = ?, location = ?, remote_ok = ?,'
                         ' daily_limit = ?, min_fit = ?, auto_prepare = ?, active = ?, auto_submit = ?, answers = ?,'
                         ' followups = ?, digest_email = ?, skip_ghosts = ?, review_first = ?, min_fit_submit = ?,'
                         ' tier = ?, updated_at = ? WHERE id = ? AND owner = ?', (*vals, now, pid, owner))
        else:
            n = conn.execute('SELECT count(*) FROM profiles WHERE owner = ?', (owner,)).fetchone()[0]
            if n >= MAX_PROFILES_PER_OWNER:
                raise StoreError(f'at most {MAX_PROFILES_PER_OWNER} profiles')
            pid = uuid.uuid4().hex
            conn.execute('INSERT INTO profiles (id, owner, name, base_resume, targets, location, remote_ok, daily_limit,'
                         ' min_fit, auto_prepare, active, auto_submit, answers, followups, digest_email, skip_ghosts,'
                         ' review_first, min_fit_submit, tier, created_at, updated_at)'
                         ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                         (pid, owner, *vals, now, now))
    return get_profile(pid, owner=owner)


def set_profile_parts(pid, parts, *, owner=''):
    """Keep what the lean tier makes once from a profile's base: {key, struct, letter}."""
    with _db(immediate=True) as conn:
        conn.execute('UPDATE profiles SET base_parts = ? WHERE id = ? AND owner = ?',
                     (json.dumps(parts or {}, ensure_ascii=False)[:MAX_TEXT], pid, owner))


def set_profile_base(pid, key, text, *, owner=''):
    """Keep the base resume the full pipeline produced for a profile (economy tier), with the
    key of what it was made from. A later call with another key replaces it."""
    with _db(immediate=True) as conn:
        conn.execute('UPDATE profiles SET base_tailored = ?, base_key = ? WHERE id = ? AND owner = ?',
                     (str(text or ''), str(key or ''), pid, owner))


def kit_costs(pid, *, owner='', limit=12):
    """Measured model spend (USD) of the profile's last prepared kits, newest first."""
    with _db() as conn:
        rows = conn.execute("SELECT kit FROM queue WHERE owner = ? AND profile_id = ? AND status IN ('ready','applied')"
                            ' ORDER BY updated_at DESC LIMIT ?', (owner, pid, int(limit))).fetchall()
    out = []
    for r in rows:
        try:
            c = (json.loads(r['kit'] or '{}') or {}).get('cost_usd')
        except Exception:
            c = None
        if isinstance(c, (int, float)) and c >= 0:
            out.append(float(c))
    return out


def get_profile(pid, *, owner=''):
    with _db() as conn:
        r = conn.execute('SELECT * FROM profiles WHERE id = ? AND owner = ?', (pid, owner)).fetchone()
    if not r:
        raise StoreError('profile not found')
    return _profile_row(r)


def list_profiles(*, owner='', active_only=False):
    with _db() as conn:
        rows = [_profile_row(r) for r in conn.execute('SELECT * FROM profiles WHERE owner = ? ORDER BY created_at',
                                                        (owner,))]
    return [r for r in rows if r['active']] if active_only else rows


def delete_profile(pid, *, owner=''):
    with _db() as conn:
        n = conn.execute('DELETE FROM profiles WHERE id = ? AND owner = ?', (pid, owner)).rowcount
    if not n:
        raise StoreError('profile not found')
    return True


def mark_scanned(pid, day, *, owner=''):
    with _db() as conn:
        conn.execute('UPDATE profiles SET last_scan = ? WHERE id = ? AND owner = ?', (day, pid, owner))


def _queue_row(r, full=False):
    d = dict(r)
    d.pop('owner', None)
    d['reasons'] = json.loads(d.get('reasons') or '{}')
    d['kit'] = json.loads(d.get('kit') or '{}')
    if not full:
        d['posting'] = d['posting'][:400]
    return d


def job_key(company, title, url=''):
    """Company + title identify a job across boards; the url only when there is no company."""
    norm = lambda x: ' '.join(str(x or '').lower().split())
    return f'{norm(company)}|{norm(title)}' if norm(company) else f'|{norm(title)}|{norm(url)}'


def _clip(v, limit):
    """Text a job board wrote, shortened to fit (with an ellipsis), never refused."""
    s = '' if v is None else ' '.join(str(v).split())
    return s if len(s) <= limit else s[:limit - 1].rstrip(' ;,') + '…'


def add_queue_items(pid, items, *, owner='', day=None):
    """Propose jobs for a profile. A job already in the queue (any status) is not added again.
    items: dicts with title, company, location, url, source, salary, posted, posting, fit, reasons.
    Returns the number added."""
    get_profile(pid, owner=owner)
    now, day = _now(), day or _today()
    added = 0
    with _db(immediate=True) as conn:
        n = conn.execute('SELECT count(*) FROM queue WHERE owner = ? AND profile_id = ?', (owner, pid)).fetchone()[0]
        for it in items:
            if n + added >= MAX_QUEUE_PER_PROFILE:
                break
            title = _clip(it.get('title'), 300)            # what job boards wrote: shortened, not refused
            if not title:
                continue
            company = _clip(it.get('company'), 200)
            url = str(it.get('url') or '')[:2000]
            url = url if url.lower().startswith(('http://', 'https://')) else ''
            try:
                conn.execute(
                    'INSERT INTO queue (id, owner, profile_id, job_key, title, company, location, url, source, salary,'
                    ' posted, posting, fit, reasons, status, scanned_on, created_at, updated_at)'
                    ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (uuid.uuid4().hex, owner, pid, job_key(company, title, url), title, company,
                     _clip(it.get('location'), 200), url, _clip(it.get('source'), 60),
                     _clip(it.get('salary'), 120), _clip(it.get('posted'), 40),
                     str(it.get('posting') or '')[:20_000], _int(it.get('fit'), 'fit', 0, 100, 0),
                     json.dumps(it.get('reasons') or {}, ensure_ascii=False)[:4000], 'proposed', day, now, now))
                added += 1
            except sqlite3.IntegrityError:
                continue                     # proposed before (or skipped, or applied): never again
    return added


_QUEUE_ORDER = {'ready': 0, 'preparing': 1, 'approved': 2, 'proposed': 3, 'failed': 4, 'applied': 5, 'skipped': 6}


def list_queue(pid, *, owner='', statuses=None, limit=500):
    """A profile's queue: ready first, then preparing, approved, proposed (best fit first), failed, applied, skipped."""
    with _db() as conn:
        rows = conn.execute('SELECT * FROM queue WHERE owner = ? AND profile_id = ? ORDER BY fit DESC, created_at DESC',
                            (owner, pid)).fetchall()
    rows = [r for r in rows if not statuses or r['status'] in statuses]
    rows.sort(key=lambda r: _QUEUE_ORDER.get(r['status'], 9))         # stable: fit order kept within a status
    return [_queue_row(r) for r in rows[:int(limit)]]


def get_queue_item(qid, *, owner='', full=True):
    with _db() as conn:
        r = conn.execute('SELECT * FROM queue WHERE id = ? AND owner = ?', (qid, owner)).fetchone()
    if not r:
        raise StoreError('queue item not found')
    return _queue_row(r, full=full)


def set_queue_status(ids, status, *, owner='', only_from=None):
    """Move items to `status` (only those currently in `only_from`, when given). Returns how many moved."""
    if status not in QUEUE_STATUSES:
        raise StoreError(f'status must be one of: {", ".join(QUEUE_STATUSES)}')
    moved, now = 0, _now()
    with _db(immediate=True) as conn:
        for qid in [str(i) for i in (ids or [])][:500]:
            r = conn.execute('SELECT status FROM queue WHERE id = ? AND owner = ?', (qid, owner)).fetchone()
            if not r or (only_from and r['status'] not in only_from):
                continue
            moved += conn.execute('UPDATE queue SET status = ?, updated_at = ? WHERE id = ? AND owner = ?',
                                  (status, now, qid, owner)).rowcount
    return moved


def update_queue_item(qid, *, owner='', status=None, kit=None, application_id=None, posting=None):
    """Set any of status, kit, application_id and posting; the others keep their value."""
    if status is not None and status not in QUEUE_STATUSES:
        raise StoreError('bad queue status')
    kit_json = None if kit is None else json.dumps(kit, ensure_ascii=False)[:MAX_TEXT]
    posting = None if posting is None else str(posting)[:MAX_TEXT]
    with _db() as conn:
        conn.execute('UPDATE queue SET status = COALESCE(?, status), kit = COALESCE(?, kit),'
                     ' application_id = COALESCE(?, application_id), posting = COALESCE(?, posting), updated_at = ?'
                     ' WHERE id = ? AND owner = ?',
                     (status, kit_json, application_id, posting, _now(), qid, owner))


def claim_approved(*, owner=''):
    """The best approved item, moved to 'preparing' in the same transaction (one worker per item)."""
    with _db(immediate=True) as conn:
        r = conn.execute("SELECT id FROM queue WHERE owner = ? AND status = 'approved' ORDER BY fit DESC, created_at"
                         ' LIMIT 1', (owner,)).fetchone()
        if not r:
            return None
        conn.execute("UPDATE queue SET status = 'preparing', updated_at = ? WHERE id = ?", (_now(), r['id']))
    return get_queue_item(r['id'], owner=owner)


def reset_stuck_preparing(*, owner=''):
    """After a restart nothing is preparing any more: put those items back to approved."""
    with _db() as conn:
        return conn.execute("UPDATE queue SET status = 'approved' WHERE owner = ? AND status = 'preparing'",
                            (owner,)).rowcount


# ── evidence vault: facts the candidate confirmed ────────────────────────────

FACT_SOURCES = ('manual', 'answer', 'github')
MAX_FACTS_PER_OWNER = 500


def add_fact(text, topic='', source='manual', *, owner=''):
    """Save a fact (the same text about the same topic is kept once). Returns the fact, or None
    when it was already there."""
    text = _text(text, 'fact', 2000, required=True)
    topic = _text(topic, 'topic', 200)
    if source not in FACT_SOURCES:
        raise StoreError(f'source must be one of: {", ".join(FACT_SOURCES)}')
    rec = {'id': uuid.uuid4().hex, 'topic': topic, 'text': text, 'source': source, 'created_at': _now()}
    with _db(immediate=True) as conn:
        n = conn.execute('SELECT count(*) FROM facts WHERE owner = ?', (owner,)).fetchone()[0]
        if n >= MAX_FACTS_PER_OWNER:
            raise StoreError(f'the vault is full ({MAX_FACTS_PER_OWNER} facts); delete some first')
        try:
            conn.execute('INSERT INTO facts (id, owner, topic, text, source, created_at) VALUES (?,?,?,?,?,?)',
                         (rec['id'], owner, topic, text, source, rec['created_at']))
        except sqlite3.IntegrityError:
            return None
    return rec


def list_facts(*, owner=''):
    with _db() as conn:
        rows = conn.execute('SELECT id, topic, text, source, created_at FROM facts WHERE owner = ? ORDER BY created_at DESC',
                            (owner,)).fetchall()
    return [dict(r) for r in rows]


def delete_fact(fid, *, owner=''):
    with _db() as conn:
        n = conn.execute('DELETE FROM facts WHERE id = ? AND owner = ?', (fid, owner)).rowcount
    if not n:
        raise StoreError('fact not found')
    return True


def engine_facts(*, owner=''):
    """The vault as the engine reads it: [{topic, text}]."""
    return [{'topic': f['topic'], 'text': f['text']} for f in list_facts(owner=owner)]


# ── market radar: what the postings a profile scanned asked for, per day ─────

def save_radar(pid, day, data, *, owner=''):
    with _db() as conn:
        conn.execute('INSERT OR REPLACE INTO radar (owner, profile_id, day, data) VALUES (?,?,?,?)',
                     (owner, pid, day, json.dumps(data)))


def list_radar(pid, *, owner='', limit=60):
    """A profile's radar snapshots, newest first: [{day, data}]."""
    with _db() as conn:
        rows = conn.execute('SELECT day, data FROM radar WHERE owner = ? AND profile_id = ? ORDER BY day DESC LIMIT ?',
                            (owner, pid, int(limit))).fetchall()
    return [{'day': r['day'], 'data': json.loads(r['data'])} for r in rows]


def queue_posting_for_application(app_id, *, owner=''):
    """The posting text the job agent tailored this application to ('' when it did not come from the agent)."""
    with _db() as conn:
        r = conn.execute('SELECT posting FROM queue WHERE application_id = ? AND owner = ?', (app_id, owner)).fetchone()
    return r['posting'] if r else ''


ANSWER_KEYS = ('authorized', 'sponsorship', 'relocate', 'salary', 'start', 'hear', 'former', 'restrictions', 'adult',
               'country', 'city', 'state', 'zip', 'address', 'preferred_name', 'pronouns', 'gender', 'race', 'hispanic',
               'veteran', 'disability', 'orientation', 'transgender', 'us_person', 'clearance', 'gov_employee',
               'current_title', 'years_experience', 'education', 'school', 'major')


MAX_CUSTOM_ANSWERS = 300


def _answers(v):
    """The profile's application answers: known keys only, short strings; plus `custom`, the
    person's own answers to questions forms asked ({normalised question: answer})."""
    v = v if isinstance(v, dict) else {}
    out = {k: _text(v.get(k), k, 200) for k in ANSWER_KEYS if str(v.get(k) or '').strip()}
    custom = v.get('custom') if isinstance(v.get('custom'), dict) else {}
    custom = {str(q)[:300]: str(a).strip()[:1000] for q, a in list(custom.items())[:MAX_CUSTOM_ANSWERS]
              if str(q).strip() and str(a or '').strip()}
    if custom:
        out['custom'] = custom
    bank = v.get('bank') if isinstance(v.get('bank'), dict) else {}      # fact-checked answers APEX wrote, reused
    bank = {str(q)[:300]: str(a).strip()[:1500] for q, a in list(bank.items())[-MAX_CUSTOM_ANSWERS:] if str(q).strip() and str(a or '').strip()}
    if bank:
        out['bank'] = bank
    return out


def set_profile_answers(pid, answers, *, owner=''):
    """Replace a profile's application answers (the profile's other settings stay as they are)."""
    with _db(immediate=True) as conn:
        cur = conn.execute('UPDATE profiles SET answers = ?, updated_at = ? WHERE id = ? AND owner = ?',
                           (json.dumps(_answers(answers), ensure_ascii=False), _now(), pid, owner))
        if not cur.rowcount:
            raise StoreError('profile not found')
    return get_profile(pid, owner=owner)


def backup(dest_dir, keep=7):
    """A consistent copy of the database in dest_dir (apex-YYYY-MM-DD.db), keeping the newest
    `keep`. Returns the copy's path. Safe while the server is writing (SQLite's backup API)."""
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, f'apex-{_today()}.db')
    src = sqlite3.connect(db_path())
    try:
        dst = sqlite3.connect(path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    old = sorted(f for f in os.listdir(dest_dir) if re.fullmatch(r'apex-\d{4}-\d{2}-\d{2}\.db', f))
    for f in old[:-keep]:
        try:
            os.remove(os.path.join(dest_dir, f))
        except OSError:
            pass
    return path


def submitted_today(pid, day, *, owner=''):
    """How many of a profile's applications the agent submitted on `day` (YYYY-MM-DD)."""
    with _db() as conn:
        rows = conn.execute("SELECT kit FROM queue WHERE owner = ? AND profile_id = ? AND status = 'applied'",
                            (owner, pid)).fetchall()
    return sum(1 for r in rows if (json.loads(r['kit'] or '{}').get('submission') or {}).get('day') == day)


# ── sign-ins APEX made for the person (Workday and other career sites) ───────

def save_login(host, email, password, *, owner=''):
    host = _text(host, 'host', 200, required=True).lower()
    with _db() as conn:
        conn.execute('INSERT OR REPLACE INTO logins (owner, host, email, password, created_at) VALUES (?,?,?,?,?)',
                     (owner, host, _text(email, 'email', 200, required=True), protect(str(password or '')[:200]), _now()))


# ── secrets at rest ──────────────────────────────────────────────────────────
# Site passwords APEX made and the mailbox app password are kept encrypted with the Windows
# account's own key (DPAPI): the database or config.json copied to another account or machine
# does not give them up. Elsewhere (Linux, macOS: the hosted demo and CI, which keep none) the
# text is stored as it is. A value without the prefix is plain text from before this existed.
_DPAPI = 'dpapi:'


def _dpapi(data, encrypt):
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = Blob(len(data), buf), Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if encrypt else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError('DPAPI call failed')
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect(text):
    """`text` encrypted for this Windows account ('dpapi:…'); unchanged where DPAPI is not available."""
    text = str(text or '')
    if not text or text.startswith(_DPAPI) or sys.platform != 'win32':
        return text
    try:
        return _DPAPI + base64.b64encode(_dpapi(text.encode('utf-8'), True)).decode('ascii')
    except Exception:
        return text


def unprotect(text):
    """The plain text of a protected value; a plain value as it is; '' when it cannot be read
    (the file came from another account)."""
    text = str(text or '')
    if not text.startswith(_DPAPI):
        return text
    try:
        return _dpapi(base64.b64decode(text[len(_DPAPI):]), False).decode('utf-8')
    except Exception:
        return ''


def logins(*, owner=''):
    """{host: {email, password}} for the browser flow. Never sent to the page in full."""
    with _db() as conn:
        rows = conn.execute('SELECT host, email, password FROM logins WHERE owner = ?', (owner,)).fetchall()
    return {r['host']: {'email': r['email'], 'password': unprotect(r['password'])} for r in rows}


def list_logins(*, owner=''):
    """For the page: host, email and when; the password only on request (reveal_login)."""
    with _db() as conn:
        rows = conn.execute('SELECT host, email, created_at FROM logins WHERE owner = ? ORDER BY created_at DESC', (owner,)).fetchall()
    return [dict(r) for r in rows]


def reveal_login(host, *, owner=''):
    with _db() as conn:
        r = conn.execute('SELECT email, password FROM logins WHERE owner = ? AND host = ?', (owner, str(host or '').lower())).fetchone()
    if not r:
        raise StoreError('sign-in not found for that site')
    return {'email': r['email'], 'password': unprotect(r['password'])}


def delete_login(host, *, owner=''):
    with _db() as conn:
        n = conn.execute('DELETE FROM logins WHERE owner = ? AND host = ?', (owner, str(host or '').lower())).rowcount
    if not n:
        raise StoreError('sign-in not found for that site')
    return True


# ── sightings: how long a job has been up and how often it comes back ────────

def note_sightings(jobs, day, *, owner=''):
    """Record that today's scan saw these jobs ({job_key, posted}). Returns {job_key: sighting}."""
    out = {}
    with _db(immediate=True) as conn:
        for j in jobs:
            k = j.get('job_key')
            if not k:
                continue
            posted = str(j.get('posted') or '')[:10]
            r = conn.execute('SELECT * FROM sightings WHERE owner = ? AND job_key = ?', (owner, k)).fetchone()
            if r is None:
                conn.execute('INSERT INTO sightings (owner, job_key, first_seen, last_seen, times, posted, reposted)'
                             ' VALUES (?,?,?,?,1,?,0)', (owner, k, day, day, posted))
                out[k] = {'first_seen': day, 'last_seen': day, 'times': 1, 'posted': posted, 'reposted': 0}
            else:
                reposted = r['reposted'] + (1 if posted and r['posted'] and posted > r['posted'] else 0)
                times = r['times'] + (1 if r['last_seen'] != day else 0)
                conn.execute('UPDATE sightings SET last_seen = ?, times = ?, posted = ?, reposted = ? WHERE owner = ? AND job_key = ?',
                             (day, times, posted or r['posted'], reposted, owner, k))
                out[k] = {'first_seen': r['first_seen'], 'last_seen': day, 'times': times, 'posted': posted or r['posted'],
                          'reposted': reposted}
    return out


# ── client workspaces ────────────────────────────────────────────────────────
OWNER_TABLES = ('profiles', 'applications', 'facts', 'logins', 'sightings', 'score_history')
_DELETE_BY_OWNER = {
    'profiles': 'DELETE FROM profiles WHERE owner = ?',
    'applications': 'DELETE FROM applications WHERE owner = ?',
    'facts': 'DELETE FROM facts WHERE owner = ?',
    'logins': 'DELETE FROM logins WHERE owner = ?',
    'sightings': 'DELETE FROM sightings WHERE owner = ?',
    'score_history': 'DELETE FROM score_history WHERE owner = ?',
}


def list_clients():
    with _db() as conn:
        return [dict(r) for r in conn.execute('SELECT id, name, created_at FROM clients ORDER BY created_at')]


def client_exists(cid):
    with _db() as conn:
        return conn.execute('SELECT 1 FROM clients WHERE id = ?', (cid,)).fetchone() is not None


def create_client(name):
    """A new workspace. Its id is a slug of the name (made unique), which the page sends as X-Apex-Client."""
    name = _text(name, 'client name', 80, required=True)
    base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:32] or 'client'
    with _db(immediate=True) as conn:
        cid, n = base, 1
        while conn.execute('SELECT 1 FROM clients WHERE id = ?', (cid,)).fetchone():
            n += 1
            cid = f'{base}-{n}'
        conn.execute('INSERT INTO clients (id, name, created_at) VALUES (?,?,?)', (cid, name, _now()))
    return {'id': cid, 'name': name}


def delete_client(cid):
    """Remove a workspace and everything in it (profiles with their queue and radar, applications with
    their events and artifacts, facts, sign-ins, sightings, scores). Returns what was removed."""
    with _db(immediate=True) as conn:
        if not conn.execute('SELECT 1 FROM clients WHERE id = ?', (cid,)).fetchone():
            raise StoreError('client not found')
        removed = {}
        for t, sql in _DELETE_BY_OWNER.items():        # fixed statements, one per table
            removed[t] = conn.execute(sql, (cid,)).rowcount
        conn.execute('DELETE FROM clients WHERE id = ?', (cid,))
    return removed


def list_owners():
    """Every owner with a profile: '' (the default workspace) and every client id."""
    with _db() as conn:
        rows = conn.execute('SELECT DISTINCT owner FROM profiles').fetchall()
    return sorted({r['owner'] for r in rows} | {''})
