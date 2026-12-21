"""Keep complete snapshots per post date and a history of observations."""
import csv
from collections import Counter
import hashlib
import json
from datetime import datetime, timezone


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS scans(
            posted TEXT PRIMARY KEY, completed TEXT NOT NULL,
            pages INTEGER NOT NULL, rows INTEGER NOT NULL, final INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS awards(
            posted TEXT NOT NULL, fingerprint TEXT NOT NULL, occurrence INTEGER NOT NULL,
            fields TEXT NOT NULL, links TEXT NOT NULL, first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL, current INTEGER NOT NULL,
            PRIMARY KEY(posted, fingerprint, occurrence)
        );
    """)


def plan(db, dates, since=None, recent=3):
    """Remember the initial cutoff, even when the first scan is interrupted."""
    dates = sorted(set(dates), reverse=True)
    if not dates:
        raise ValueError("No post dates found")
    stored = db.execute("SELECT value FROM settings WHERE key='start'").fetchone()
    start = stored[0] if stored else dates[:recent][-1]
    if since:
        start = min(start, since) if stored else since
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('start', ?)", (start,))
    finalized = {r[0] for r in db.execute("SELECT posted FROM scans WHERE final=1")}
    return [(date, i >= recent) for i, date in enumerate(dates)
            if date >= start and (i < recent or date not in finalized)]


def save(db, date, rows, pages, final):
    if not rows:
        raise ValueError("Refusing to replace a day with an empty result")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    counts = Counter()
    added = 0
    with db:
        db.execute("UPDATE awards SET current=0 WHERE posted=?", (date,))
        for fields, links in rows:
            payload = json.dumps(fields, ensure_ascii=False)
            fingerprint = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
            counts[fingerprint] += 1
            key = date, fingerprint, counts[fingerprint]
            urls = json.dumps(links, ensure_ascii=False)
            changed = db.execute("""
                UPDATE awards SET current=1, last_seen=?, links=?
                WHERE posted=? AND fingerprint=? AND occurrence=?
            """, (stamp, urls, *key))
            if not changed.rowcount:
                db.execute("INSERT INTO awards VALUES(?,?,?,?,?,?,?,1)",
                           (*key, payload, urls, stamp, stamp))
                added += 1
        db.execute("INSERT OR REPLACE INTO scans VALUES(?,?,?,?,?)",
                   (date, stamp, pages, len(rows), final))
    return added


def export_csv(db, path):
    columns = {}
    for (payload,) in db.execute("SELECT fields FROM awards WHERE current=1"):
        columns.update(dict.fromkeys(json.loads(payload)))
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["Post date (grid)", "First seen UTC", *columns, "Links JSON"])
        for day, first, payload, links in db.execute("""
            SELECT posted,first_seen,fields,links FROM awards
            WHERE current=1 ORDER BY posted DESC, rowid
        """):
            fields = json.loads(payload)
            values = [fields.get(col, "") for col in columns]
            writer.writerow([day, first, *[("'" + v if v.startswith(("=", "+", "-", "@")) else v)
                                           for v in values], links])
    temp.replace(path)
