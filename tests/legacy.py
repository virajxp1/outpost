"""SQLite fixtures captured from the v1–v7 engines with a fixed clock and IDs.

The releases share the same starting queue. Keep the SQL independent of the
current models and migrations so a change to either cannot change the input.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

SESSION = "123456781234423492341234567890ab"

# 0e3bc17: submit, claim, then submit another request at capacity.
_V1 = """
PRAGMA application_id = 0x4F555450;
PRAGMA user_version = 1;
CREATE TABLE task (
    number INTEGER NOT NULL, request_json VARCHAR NOT NULL, state VARCHAR NOT NULL,
    session_id VARCHAR, claimed_at FLOAT, PRIMARY KEY (number), UNIQUE (session_id)
);
CREATE INDEX queue_order ON task (state, number);
CREATE TABLE event (
    sequence INTEGER NOT NULL, number INTEGER NOT NULL, state VARCHAR NOT NULL,
    at FLOAT NOT NULL, PRIMARY KEY (sequence),
    FOREIGN KEY(number) REFERENCES task (number)
);
CREATE INDEX task_history ON event (number, sequence);
CREATE TABLE settings (capacity INTEGER NOT NULL);
INSERT INTO settings VALUES (1);
"""
_REQUEST = (
    '{"repository":"team/repo","prompt":"test",'
    '"time_limit_seconds":600,"budget_cents":10}'
)

# f461fed
_V2 = """
PRAGMA user_version = 2;
ALTER TABLE task ADD COLUMN last_contact FLOAT;
ALTER TABLE task ADD COLUMN restarted_at FLOAT;
ALTER TABLE task ADD COLUMN draft_url VARCHAR;
"""

# 58cbf7c: one settled reservation and one still open.
_V3 = """
PRAGMA user_version = 3;
CREATE TABLE reservation (
    id INTEGER NOT NULL, number INTEGER NOT NULL, cents INTEGER NOT NULL,
    settled_cents INTEGER, day VARCHAR NOT NULL, PRIMARY KEY (id),
    FOREIGN KEY(number) REFERENCES task (number)
);
CREATE INDEX ix_reservation_number ON reservation (number);
CREATE INDEX ix_reservation_day ON reservation (day);
CREATE TABLE budget (daily_cents INTEGER NOT NULL);
INSERT INTO budget VALUES (100);
INSERT INTO reservation VALUES (1,1,4,2,'1970-01-01'),(2,1,1,NULL,'1970-01-01');
"""

# 1365aae: digest for a synthetic token consisting of 64 "a" characters.
_V4 = """
PRAGMA user_version = 4;
CREATE TABLE credential (
    number INTEGER NOT NULL, digest BLOB NOT NULL, PRIMARY KEY (number),
    FOREIGN KEY(number) REFERENCES task (number)
);
INSERT INTO credential VALUES (
    1,X'FFE054FE7AE0CB6DC65C3AF9B61D5209F439851DB43D0BA5997337DF154668EB'
);
"""


# e50f1c5: assigned session with its own work store.
_V5 = """
PRAGMA user_version = 5;
ALTER TABLE task ADD COLUMN base VARCHAR;
ALTER TABLE task ADD COLUMN probe BOOLEAN DEFAULT 0 NOT NULL;
UPDATE task SET base='aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' WHERE number=1;
CREATE TRIGGER immutable_assignment
    BEFORE UPDATE OF number, request_json, session_id, base, probe ON task
    WHEN OLD.session_id IS NOT NULL
    BEGIN SELECT RAISE(ABORT, 'immutable assignment'); END;
CREATE TABLE artifact_store (id VARCHAR NOT NULL PRIMARY KEY);
INSERT INTO artifact_store VALUES ('346bc8e519c24090a93ce654f6b9964c');
CREATE TABLE artifact (
    number INTEGER NOT NULL, final BOOLEAN NOT NULL, "key" VARCHAR NOT NULL,
    digest VARCHAR NOT NULL, size INTEGER NOT NULL, tip VARCHAR NOT NULL,
    PRIMARY KEY (number, final), FOREIGN KEY(number) REFERENCES task (number),
    UNIQUE ("key")
);
"""


_V6 = """
PRAGMA user_version = 6;
ALTER TABLE task ADD COLUMN managed BOOLEAN DEFAULT 0 NOT NULL;
ALTER TABLE task ADD COLUMN cleaned BOOLEAN DEFAULT 0 NOT NULL;
ALTER TABLE task ADD COLUMN recovered BOOLEAN DEFAULT 0 NOT NULL;
UPDATE task SET managed=1 WHERE number=1;
"""


_V7 = """
PRAGMA user_version = 7;
ALTER TABLE task ADD COLUMN recovery_digest VARCHAR;
"""


_V8 = """
PRAGMA user_version = 8;
ALTER TABLE task ADD COLUMN startup_grace FLOAT DEFAULT '0' NOT NULL;
CREATE TABLE launchintent (
    session_id VARCHAR NOT NULL PRIMARY KEY, number INTEGER NOT NULL UNIQUE,
    installation_id VARCHAR NOT NULL, machine_name VARCHAR,
    acknowledged BOOLEAN DEFAULT 0 NOT NULL, FOREIGN KEY(number) REFERENCES task(number)
);
CREATE TABLE coreliveness (
    id INTEGER NOT NULL PRIMARY KEY, alive_at FLOAT NOT NULL,
    serving BOOLEAN DEFAULT 0 NOT NULL, boot_started_at FLOAT
);
"""


_V9 = """
PRAGMA user_version = 9;
ALTER TABLE task ADD COLUMN origin VARCHAR;
ALTER TABLE task ADD COLUMN delivery_id VARCHAR;
ALTER TABLE task ADD COLUMN delivered BOOLEAN DEFAULT 0 NOT NULL;
ALTER TABLE event ADD COLUMN log VARCHAR;
INSERT INTO event(number,state,at,log) VALUES(1,'STARTING',0,'testing');
"""


_V10 = """
PRAGMA user_version = 10;
ALTER TABLE task ADD COLUMN deadline_seconds INTEGER;
ALTER TABLE task ADD COLUMN extra_seconds INTEGER DEFAULT 0 NOT NULL;
ALTER TABLE event ADD COLUMN added_seconds INTEGER;
UPDATE task SET deadline_seconds=800,extra_seconds=20 WHERE number=1;
"""


_V11 = """
PRAGMA user_version = 11;
CREATE TABLE transfer (
    id INTEGER PRIMARY KEY, number INTEGER NOT NULL REFERENCES task(number),
    outbox BOOLEAN NOT NULL, name TEXT NOT NULL, data BLOB NOT NULL,
    UNIQUE(number, outbox, name)
);
INSERT INTO transfer VALUES (1,1,0,'note.txt',X'6B657074');
"""


_V12 = """
PRAGMA user_version = 12;
ALTER TABLE task ADD COLUMN parent_number INTEGER;
ALTER TABLE task ADD COLUMN root_number INTEGER;
ALTER TABLE task ADD COLUMN expected_draft VARCHAR;
CREATE TRIGGER immutable_continuation
BEFORE UPDATE OF parent_number, root_number, expected_draft ON task
BEGIN SELECT RAISE(ABORT, 'immutable continuation'); END;
"""


_V13 = """
PRAGMA user_version = 13;
ALTER TABLE task ADD COLUMN activity_limited BOOLEAN DEFAULT 0 NOT NULL;
CREATE TABLE activity (
    id INTEGER PRIMARY KEY, number INTEGER NOT NULL REFERENCES task(number),
    kind TEXT NOT NULL, data BLOB NOT NULL, UNIQUE(number,kind)
);
"""


_V14 = """
PRAGMA user_version = 14;
ALTER TABLE task ADD COLUMN checks_json VARCHAR;
CREATE TRIGGER immutable_checks BEFORE UPDATE OF checks_json ON task
WHEN OLD.session_id IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'immutable checks'); END;
"""


def legacy_database(path: Path, version: int, *, shipping: bool = False) -> None:
    assert 1 <= version <= 14 and (not shipping or version >= 2)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(_V1)
        db.execute(
            "INSERT INTO task VALUES (1,?,'STARTING',?,0.0),(2,?,'QUEUED',NULL,NULL)",
            (_REQUEST, SESSION, _REQUEST.replace("test", "next")),
        )
        db.execute(
            "INSERT INTO event VALUES "
            "(1,1,'QUEUED',0.0),(2,1,'STARTING',0.0),(3,2,'QUEUED',0.0)"
        )
        later = (_V2, _V3, _V4, _V5, _V6, _V7, _V8, _V9, _V10, _V11, _V12, _V13, _V14)
        for additions in later[: version - 1]:
            db.executescript(additions)
        if shipping:
            db.executescript("""
                UPDATE task SET state='SHIPPING', last_contact=1.0 WHERE number=1;
                INSERT INTO event VALUES (4,1,'RUNNING',1.0),(5,1,'SHIPPING',2.0);
            """)
            if version >= 4:
                db.execute("DELETE FROM credential")
