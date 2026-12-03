"""Issue, revoke and reconcile online search results within a transaction."""
import json
import secrets

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import seat_blocks as collection, access_preferences as policy, seat_recall as recall


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS issuance(
            receipt TEXT PRIMARY KEY,
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            client TEXT NOT NULL,
            client_ref TEXT NOT NULL,
            day TEXT NOT NULL,
            query TEXT NOT NULL,
            input_digest TEXT NOT NULL,
            result TEXT NOT NULL,
            token TEXT NOT NULL,
            cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1)),
            UNIQUE(channel,client,client_ref)
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS issuance_by_source ON issuance(channel,key,cancelled)"
    )


def lookup(db, channel, receipt):
    row = db.execute("SELECT * FROM issuance WHERE receipt=? AND channel=?",
                     (receipt, channel)).fetchone()
    if row is None:
        raise ServiceError(404, "receipt_unknown", "No receipt for this channel")
    return row


def render(row, status=None):
    return {"receipt": row["receipt"], "key": row["key"], "client": row["client"],
            "client_ref": row["client_ref"], "issued_on": row["day"],
            "status": status or ("cancelled" if row["cancelled"] else "issued"),
            "result": json.loads(row["result"])}


def recheck(db, row, day):
    if row["cancelled"]:
        return "cancelled"
    if day < row["day"]:
        raise ValueError("day cannot precede issue date")
    if not downstream_current(row, day):
        return "expired"
    query = json.loads(row["query"]) | {"day": day}
    reservation = json.loads(row["result"])["reservation"] | {"receipt": row["receipt"]}
    try:
        current = recall.explain(db, query, reservation)["result"]
    except ServiceError as error:
        if error.code != "policy_inactive":
            raise
        current = None
    except ValueError:
        # A retired facet or synonym can make a previously valid query inadmissible.
        current = None
    previous = json.loads(row["result"])["versions"]
    if current is None or any(current[key] != previous[key] for key in previous):
        return "stale"
    return "issued" if downstream_current(row, day) else "expired"


def issue(db, data):
    channel = policy.channel_of(data)
    key = collection.key_of(data["key"])
    client = policy.version_of(data["client"])
    client_ref = policy.version_of(data["client_ref"])
    query = {"channel": channel, "day": policy.day_of(data["day"]), "key": key,
             "criteria": data["criteria"]}
    if data.get("renumber") is not None:
        # Renumbered-zone hold: candidates carry new numbers and the entry is
        # ordered against supplementary surveys in the shared ledger.
        query["renumber"] = data["renumber"]
    token = data.get("token")
    if token is not None and (not isinstance(token, str) or len(token) != 64):
        raise ValueError("token must be the search evidence digest")
    options = issue_options(data)
    digest = payload_hash({"query": query, "token": token, "options": options})
    row = db.execute("SELECT * FROM issuance WHERE channel=? AND client=? AND client_ref=?",
                     (channel, client, client_ref)).fetchone()
    if row is not None:
        if row["input_digest"] != digest:
            raise ServiceError(409, "reference_conflict", "Client reference already describes another request")
        status = recheck(db, row, query["day"])
        if status != "issued":
            raise ServiceError(409, "receipt_" + status, "Start a new downstream request")
        return render(row, status)
    candidate = recall.explain(db, query)["result"]
    if candidate is None or (token is not None and candidate["token"] != token):
        raise ServiceError(409, "candidate_stale", "Candidate no longer matches active versions and controls")
    result = deliver(db, query, candidate, options)
    version_keys = ("revision", "policy_version", "activation", "control_version")
    result["versions"] = {key: candidate[key] for key in version_keys}
    receipt = secrets.token_hex(16)
    if query.get("renumber"):
        from . import renumber
        # The ledger row is committed in this same write transaction, so its
        # sequence is the 入账 order relative to concurrent survey entries.
        result["renumber"] = renumber.record_hold_entry(db, query, candidate, receipt)
    db.execute(
        "INSERT INTO issuance(receipt,channel,key,client,client_ref,day,query,input_digest,result,token) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (receipt, channel, key, client, client_ref, query["day"], encode(query),
         digest, encode(result), candidate["token"]),
    )
    return render(lookup(db, channel, receipt))


def status(db, data):
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    row = lookup(db, channel, policy.version_of(data["receipt"]))
    return render(row, recheck(db, row, day))


def cancel(db, data):
    channel = policy.channel_of(data)
    receipt = policy.version_of(data["receipt"])
    row = lookup(db, channel, receipt)
    if not row["cancelled"]:
        db.execute("UPDATE issuance SET cancelled=1 WHERE receipt=?", (receipt,))
    return render(lookup(db, channel, receipt))


def history(db, data):
    channel = policy.channel_of(data)
    client = policy.version_of(data["client"])
    day = policy.day_of(data["day"])
    rows = db.execute(
        "SELECT * FROM issuance WHERE channel=? AND client=? AND day<=? ORDER BY rowid DESC LIMIT 100",
        (channel, client, day),
    ).fetchall()
    receipts = [render(row, recheck(db, row, day)) for row in rows]
    return {"channel": channel, "client": client, "receipts": receipts}





from datetime import date, timedelta

from . import allocation_rules as constraints


def issue_options(data):
    return {"hold_days": constraints.integer(data.get("hold_days", 2), "hold_days", 1, 5)}


def deliver(db, query, candidate, options):
    proof = candidate["proof"]
    rule = constraints.snapshot(db, query["channel"], query["key"], query["day"])
    day = date.fromisoformat(query["day"])
    show = date.fromisoformat(rule["config"]["show_date"])
    days = min(options["hold_days"], (show - day).days + 1,
               (date.max - day).days)
    if days < 1:
        raise ValueError("No hold time remains this calendar day")
    until = (day + timedelta(days=days)).isoformat()
    return {"reservation": {"seats": proof["seats"], "until": until,
                            "section": proof["section"], "performance": proof["performance"]}}


def downstream_current(row, day):
    return day < json.loads(row["result"])["reservation"]["until"]
