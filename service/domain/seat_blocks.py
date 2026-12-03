"""Persist source revisions and quarantine malformed upstream inputs."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import access_preferences as policy


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS source_revision(
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            revision INTEGER NOT NULL,
            data TEXT NOT NULL,
            checksum TEXT NOT NULL,
            active INTEGER NOT NULL CHECK(active IN (0,1)),
            PRIMARY KEY(channel,key,revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS source_head(
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            revision INTEGER NOT NULL,
            PRIMARY KEY(channel,key),
            FOREIGN KEY(channel,key,revision) REFERENCES source_revision(channel,key,revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS quarantine(
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            revision INTEGER NOT NULL,
            checksum TEXT NOT NULL,
            reason TEXT NOT NULL,
            hits INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(channel,key,revision,checksum)
        )
    """)


def key_of(value):
    return policy.version_of(value)


def revision_of(value):
    if type(value) is not int or not 1 <= value <= 2_147_483_647:
        raise ValueError("revision must be a positive integer")
    return value


def get_head(db, channel, key):
    return db.execute(
        "SELECT r.* FROM source_head h JOIN source_revision r USING(channel,key,revision) "
        "WHERE h.channel=? AND h.key=?", (channel, key),
    ).fetchone()


def hydrate(row):
    return {"key": row["key"], "revision": row["revision"], "active": bool(row["active"]),
            "data": json.loads(row["data"]), "checksum": row["checksum"]}


def ingest(db, data):
    channel = policy.channel_of(data)
    key = key_of(data["key"])
    revision = revision_of(data["revision"])
    contents = data["data"]
    active = data.get("active", True)
    if type(active) is not bool:
        raise ValueError("active must be a boolean")
    digest = payload_hash({"active": active, "data": contents})
    head = get_head(db, channel, key)
    if head is not None and revision <= head["revision"]:
        previous = db.execute(
            "SELECT * FROM source_revision WHERE channel=? AND key=? AND revision=?",
            (channel, key, revision),
        ).fetchone()
        if previous is None or previous["checksum"] != digest:
            raise ServiceError(409, "revision_stale", "Revision is stale or would replace existing source data")
        return {"source": hydrate(previous), "admitted": True, "replayed_revision": True}
    try:
        normalized = normalize_record(contents) if active else {}
        if not active and head is None:
            raise ValueError("an unknown source cannot be withdrawn")
    except (ValueError, KeyError, TypeError) as error:
        message = str(error)
        db.execute(
            "INSERT INTO quarantine(channel,key,revision,checksum,reason) VALUES(?,?,?,?,?) "
            "ON CONFLICT(channel,key,revision,checksum) DO UPDATE SET hits=hits+1",
            (channel, key, revision, digest, message),
        )
        return {"admitted": False, "key": key, "revision": revision, "reason": message}
    db.execute("INSERT INTO source_revision VALUES(?,?,?,?,?,?)",
               (channel, key, revision, encode(normalized), digest, int(active)))
    db.execute(
        "INSERT INTO source_head VALUES(?,?,?) "
        "ON CONFLICT(channel,key) DO UPDATE SET revision=excluded.revision",
        (channel, key, revision),
    )
    return {"source": hydrate(get_head(db, channel, key)), "admitted": True,
            "replayed_revision": False}


def read(db, data):
    channel = policy.channel_of(data)
    key = key_of(data["key"])
    revision = data.get("revision")
    if revision is None:
        row = get_head(db, channel, key)
    else:
        row = db.execute("SELECT * FROM source_revision WHERE channel=? AND key=? AND revision=?",
                         (channel, key, revision_of(revision))).fetchone()
    if row is None:
        raise ServiceError(404, "source_unknown", "Record revision is unknown")
    return {"source": hydrate(row)}


def active_records(db, channel):
    rows = db.execute(
        "SELECT r.* FROM source_head h JOIN source_revision r USING(channel,key,revision) "
        "WHERE h.channel=? AND r.active=1 ORDER BY r.key", (channel,),
    )
    return [hydrate(row) for row in rows]


def exclusions(db, data):
    channel = policy.channel_of(data)
    key = key_of(data["key"])
    rows = db.execute(
        "SELECT revision,checksum,reason,hits FROM quarantine WHERE channel=? AND key=? "
        "ORDER BY revision DESC,checksum LIMIT 50", (channel, key),
    )
    return {"key": key, "quarantine": [dict(row) for row in rows]}


def history(db, data):
    channel = policy.channel_of(data)
    key = key_of(data["key"])
    rows = db.execute(
        "SELECT * FROM source_revision WHERE channel=? AND key=? ORDER BY revision DESC LIMIT 50",
        (channel, key),
    )
    return {"key": key, "revisions": [hydrate(row) for row in rows]}




def valid_metric(raw, name, minimum, maximum):
    value = raw[name]
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be from {minimum} to {maximum}")
    return value


def normalize_record(raw):
    seats = raw["seats"]
    if not isinstance(seats, dict) or not 1 <= len(seats) <= 16:
        raise ValueError("a block must contain 1–16 seats")
    normalized = {}
    for key, properties in seats.items():
        key = key_of(key)
        kind = properties["kind"]
        if kind not in ("wheelchair", "hearing", "standard"):
            raise ValueError("unknown seat category")
        neighbors = properties["neighbors"]
        if not isinstance(neighbors, list) or len(neighbors) > 8:
            raise ValueError("neighbors must contain up to eight seat numbers")
        if key in neighbors or any(seat not in seats for seat in neighbors):
            raise ValueError("invalid adjacent seat")
        normalized[key] = {"kind": kind, "neighbors": sorted(set(neighbors))}
    for key, properties in normalized.items():
        for seat in properties["neighbors"]:
            if key not in normalized[seat]["neighbors"]:
                raise ValueError("adjacency must be bidirectional")
    return {"performance": key_of(raw["performance"]),
            "section": policy.channel_of({"channel": raw["section"]}),
            "stage_rows": valid_metric(raw, "stage_rows", 1, 150),
            "distance": valid_metric(raw, "distance", 0, 300), "seats": normalized}


def ingest_block(db, data):
    channel = policy.channel_of(data)
    response = ingest(db, data)
    if not response["admitted"] or response["replayed_revision"]:
        return response
    entry = response["source"]
    if not entry["active"]:
        return response
    seats = set(entry["data"]["seats"])
    for other in active_records(db, channel):
        if other["key"] == entry["key"] or other["data"]["performance"] != entry["data"]["performance"]:
            continue
        duplicates = seats.intersection(other["data"]["seats"])
        if duplicates:
            raise ServiceError(409, "duplicate_seats", "Seat number already belongs to another block")
    return response
