"""Whole-zone seat renumbering surveys and plan-robust recall.

A venue renumbers every seat of a zone. A survey (勘验) reports, for each old
seat number, the new numbers it might correspond to. Every inference here is
restricted to *complete one-to-one plans*: perfect matchings that pair the
whole old and new number sets.

Rules implemented:

* Only completable plans infer occupancy: an old hold is translated through a
  plan, and a new seat is treated as uncertain unless it is free under every
  complete plan.
* Connected-group recommendation reuses the original accessibility hard
  constraints (wheelchair / hearing counts and induced connectivity) and only
  returns new-numbered groups that stay accessible and empty under every plan.
* Late supplementary surveys narrow the relation. A revision whose graph no
  longer admits a complete pairing is persisted but the last feasible version
  stays active (沿用上一版).
* Survey entries and holds append to one serialized ledger inside the same
  ``BEGIN IMMEDIATE`` write transaction, so concurrent 补勘/占位 are ordered by
  entry (入账先后).
* Holds issued after the cutover carry the new numbers in their immutable
  receipt result; credential readback returns the seat numbers as issued.
"""
import json
from collections import Counter
from itertools import combinations
from types import SimpleNamespace

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import access_preferences as policy
from . import allocation_rules as constraints
from . import seat_blocks as collection
from . import seat_recall as recall


# ---------------------------------------------------------------------------
# Pure matching core
# ---------------------------------------------------------------------------

def iter_plans(old_seats, candidates):
    """Yield every perfect matching ``{old: new}`` of the candidate graph.

    The graph must cover every old vertex; when the new and old sets have the
    same size this is a full one-to-one pairing of the whole zone. A static
    minimum-degree ordering keeps the deterministic traversal shallow.
    """
    old = sorted(old_seats)
    order = sorted(old, key=lambda seat: (len(candidates.get(seat, ())), seat))
    assignment = {}
    used_new = set()

    def visit(index):
        if index == len(order):
            yield dict(assignment)
            return
        seat = order[index]
        for new in candidates.get(seat, []):
            if new in used_new:
                continue
            assignment[seat] = new
            used_new.add(new)
            yield from visit(index + 1)
            used_new.remove(new)
            del assignment[seat]

    yield from visit(0)


def enumerate_plans(old_seats, candidates, limit=None):
    """Materialize plans, optionally stopping after ``limit``."""
    plans = []
    for plan in iter_plans(old_seats, candidates):
        plans.append(plan)
        if limit is not None and len(plans) >= limit:
            break
    return plans


# Descriptive aliases used by direct callers and tests.
all_plans = enumerate_plans
perfect_matchings = iter_plans


def new_seat_set(candidates):
    return sorted({new for choices in candidates.values() for new in choices})


def complete_plans(old_seats, candidates):
    """Return all full-zone bijections, or ``[]`` when pairing is impossible."""
    old = sorted(old_seats)
    new = new_seat_set(candidates)
    if len(new) != len(old) or not old:
        return []
    if any(not candidates.get(seat) for seat in old):
        return []
    return enumerate_plans(old, candidates)


def has_complete_plan(old_seats, candidates):
    return bool(complete_plans(old_seats, candidates))


def correspondence_summary(plans, old_seats):
    """Derive viable and forced old->new correspondence from complete plans.

    ``possible[o]`` are the new numbers that ``o`` may take in some complete
    plan (the survey candidates filtered by completability). ``fixed[o]`` is
    present only when every complete plan agrees on the image of ``o``.
    """
    old = sorted(old_seats)
    possible = {seat: sorted({plan[seat] for plan in plans}) for seat in old}
    fixed = {}
    if plans:
        for seat in old:
            image = plans[0][seat]
            if all(plan[seat] == image for plan in plans):
                fixed[seat] = image
    unique = plans[0] if len(plans) == 1 else None
    return possible, fixed, unique


def viable_images(held_old, plans):
    """New seats that some complete plan maps from a held old seat."""
    images = set()
    for plan in plans:
        for old in held_old:
            if old in plan:
                images.add(plan[old])
    return images


def universally_free_new(new_seats, blocked_old, direct_occupied_new, plans):
    """New seats empty under every complete plan.

    A new seat is unsafe when it is directly occupied by a post-renumber hold or
    disabled, or when some plan maps a blocked (held/disabled) old seat onto
    it.
    """
    unsafe = set(direct_occupied_new)
    unsafe.update(viable_images(blocked_old, plans))
    return sorted(set(new_seats) - unsafe)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS renumber_survey(
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            revision INTEGER NOT NULL,
            source_revision INTEGER NOT NULL,
            payload TEXT NOT NULL,
            digest TEXT NOT NULL,
            feasible INTEGER NOT NULL CHECK(feasible IN (0,1)),
            reason TEXT,
            plan_count INTEGER NOT NULL DEFAULT 0,
            sequence INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(channel,key,revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS renumber_head(
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            revision INTEGER NOT NULL,
            sequence INTEGER NOT NULL,
            PRIMARY KEY(channel,key),
            FOREIGN KEY(channel,key,revision)
                REFERENCES renumber_survey(channel,key,revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS renumber_ledger(
            sequence INTEGER PRIMARY KEY,
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('survey','hold')),
            revision INTEGER,
            mapping_revision INTEGER,
            receipt TEXT,
            note TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS renumber_ledger_zone "
        "ON renumber_ledger(channel,key,sequence)"
    )


def _survey_row(db, channel, key, revision):
    return db.execute(
        "SELECT * FROM renumber_survey WHERE channel=? AND key=? AND revision=?",
        (channel, key, revision),
    ).fetchone()


def _head_row(db, channel, key):
    return db.execute(
        "SELECT h.*, s.feasible FROM renumber_head h "
        "JOIN renumber_survey s USING(channel,key,revision) "
        "WHERE h.channel=? AND h.key=?",
        (channel, key),
    ).fetchone()


def _source_for_survey(db, row):
    """Hydrate the immutable seat-map revision the survey was勘验 against."""
    try:
        return collection.read(db, {
            "channel": row["channel"], "key": row["key"],
            "revision": row["source_revision"],
        })["source"]
    except ServiceError:
        head = collection.get_head(db, row["channel"], row["key"])
        return collection.hydrate(head) if head is not None else None


def normalize_candidates(raw, old_seats):
    """Validate and canonicalize the old->possible-new relation."""
    if not isinstance(raw, dict) or not raw:
        raise ValueError("candidates must be a nonempty object keyed by old seat")
    normalized = {}
    for old, choices in raw.items():
        old_label = policy.version_of(old)
        if isinstance(choices, str):
            choices = [choices]
        if not isinstance(choices, list) or not choices:
            raise ValueError(f"candidates for {old_label} must be a nonempty list")
        images = []
        for new in choices:
            label = policy.version_of(new)
            if len(images) >= 64:
                raise ValueError("each old seat may list at most 64 new numbers")
            if label not in images:
                images.append(label)
        normalized[old_label] = sorted(images)
    old_set = set(old_seats)
    missing = sorted(old_set - set(normalized))
    unknown = sorted(set(normalized) - old_set)
    if missing:
        raise ValueError(f"survey must report every old seat; missing {missing}")
    if unknown:
        raise ValueError(f"survey references old seats outside the seat block: {unknown}")
    return {seat: normalized[seat] for seat in sorted(old_seats)}


def _candidate_input(data):
    for field in ("candidates", "mapping", "correspondence", "correspondence_map",
                  "old_to_new", "edges", "survey"):
        if field in data and data[field] is not None:
            value = data[field]
            if isinstance(value, dict) and "candidates" in value and \
                    isinstance(value["candidates"], dict):
                return value["candidates"]
            if isinstance(value, dict) and "mapping" in value and \
                    isinstance(value["mapping"], dict):
                return value["mapping"]
            return value
    raise ValueError("candidates is required: {old_seat: [possible_new_seat, ...]}")


def resolve_key(db, data, required=True):
    """Resolve the zone/block key from the common request field aliases."""
    for field in ("key", "source", "block_key", "zone_key", "zone"):
        value = data.get(field)
        if value:
            return collection.key_of(value)
    section = data.get("section")
    performance = data.get("performance")
    if section and performance:
        channel = policy.channel_of(data)
        wanted_section = policy.channel_of({"channel": section})
        wanted_performance = policy.version_of(performance)
        for record in collection.active_records(db, channel):
            if record["data"].get("section") == wanted_section and \
                    record["data"].get("performance") == wanted_performance:
                return record["key"]
    if required:
        raise ValueError("key is required (the seat block/zone identifier)")
    return None


def survey_view(db, channel, key, row, include_plans=False, plan_limit=100):
    candidates = json.loads(row["payload"])["candidates"]
    source = _source_for_survey(db, row)
    old_seats = sorted(source["data"].get("seats", {})) if source and source["active"] \
        else sorted(candidates)
    plans = complete_plans(old_seats, candidates)
    possible, fixed, unique = correspondence_summary(plans, old_seats)
    head = _head_row(db, channel, key)
    view = {
        "channel": channel,
        "key": key,
        "revision": row["revision"],
        "source_revision": row["source_revision"],
        "sequence": row["sequence"],
        "feasible": bool(row["feasible"]),
        "reason": row["reason"],
        "plan_count": row["plan_count"],
        "candidates": candidates,
        "possible": possible,
        "fixed": fixed,
        "mapping": unique,
        "active_revision": head["revision"] if head else None,
        "active": bool(head and head["revision"] == row["revision"]),
    }
    if include_plans:
        view["plans"] = plans[:plan_limit]
        view["plans_truncated"] = len(plans) > plan_limit
    return view


def ingest_survey(db, data):
    """Admit a 勘验/补勘 record and advance the active feasible version.

    An infeasible narrowed graph is still recorded; the previous feasible
    version remains the active mapping.
    """
    channel = policy.channel_of(data)
    key = resolve_key(db, data)
    raw_revision = data.get("revision", data.get("version"))
    revision = collection.revision_of(raw_revision)
    source = collection.read(db, {"channel": channel, "key": key})["source"]
    if not source["active"] or not source["data"].get("seats"):
        raise ServiceError(409, "source_inactive",
                           "A renumber survey needs an active seat block with seats")
    old_seats = sorted(source["data"]["seats"])
    candidates = normalize_candidates(_candidate_input(data), old_seats)
    digest = payload_hash({"candidates": candidates})

    existing = _survey_row(db, channel, key, revision)
    if existing is not None:
        if existing["digest"] != digest:
            raise ServiceError(409, "survey_immutable",
                               "Survey revision already exists with different content")
        view = survey_view(db, channel, key, existing,
                           include_plans=bool(data.get("include_plans")))
        view["admitted"] = True
        view["replayed_revision"] = True
        return view

    latest = db.execute(
        "SELECT max(revision) AS m FROM renumber_survey WHERE channel=? AND key=?",
        (channel, key),
    ).fetchone()["m"]
    if latest is not None and revision <= latest:
        raise ServiceError(409, "survey_revision_stale",
                           "Survey revisions must advance beyond the latest record")

    plans = complete_plans(old_seats, candidates)
    feasible = bool(plans)
    new = new_seat_set(candidates)
    if feasible:
        reason = None
    elif len(new) != len(old_seats):
        reason = "cardinality_mismatch"
    else:
        reason = "no_perfect_matching"

    head = _head_row(db, channel, key)
    previous_revision = head["revision"] if head else None
    resulting_revision = revision if feasible else previous_revision

    ledger = db.execute(
        "INSERT INTO renumber_ledger(channel,key,kind,revision,mapping_revision,note) "
        "VALUES(?,?, 'survey', ?, ?, ?)",
        (channel, key, revision, resulting_revision, reason or "complete"),
    )
    sequence = ledger.lastrowid
    db.execute(
        "INSERT INTO renumber_survey(channel,key,revision,source_revision,payload,"
        "digest,feasible,reason,plan_count,sequence) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (channel, key, revision, source["revision"],
         encode({"candidates": candidates}), digest, int(feasible), reason,
         len(plans), sequence),
    )
    if feasible:
        db.execute(
            "INSERT INTO renumber_head(channel,key,revision,sequence) VALUES(?,?,?,?) "
            "ON CONFLICT(channel,key) DO UPDATE SET revision=excluded.revision, "
            "sequence=excluded.sequence",
            (channel, key, revision, sequence),
        )

    row = _survey_row(db, channel, key, revision)
    view = survey_view(db, channel, key, row,
                       include_plans=bool(data.get("include_plans")))
    view.update({
        "admitted": True,
        "replayed_revision": False,
        "applied": feasible,
        "fallback": not feasible and previous_revision is not None,
        "kept_revision": previous_revision if not feasible else None,
        "sequence": sequence,
    })
    return view


def mapping_read(db, data):
    """Read the active mapping (or a named revision) with plan-derived ranges."""
    channel = policy.channel_of(data)
    key = resolve_key(db, data)
    requested = data.get("revision", data.get("version"))
    if requested is not None:
        row = _survey_row(db, channel, key, collection.revision_of(requested))
        if row is None:
            raise ServiceError(404, "survey_unknown", "Survey revision is unknown")
        return survey_view(db, channel, key, row,
                           include_plans=bool(data.get("include_plans")))
    head = _head_row(db, channel, key)
    if head is None:
        return {"channel": channel, "key": key, "active": None,
                "active_revision": None, "surveys": _survey_summary(db, channel, key)}
    row = _survey_row(db, channel, key, head["revision"])
    view = survey_view(db, channel, key, row,
                       include_plans=bool(data.get("include_plans")))
    view["surveys"] = _survey_summary(db, channel, key)
    return view


def _survey_summary(db, channel, key):
    rows = db.execute(
        "SELECT revision,source_revision,feasible,reason,plan_count,sequence,"
        "created_at FROM renumber_survey WHERE channel=? AND key=? "
        "ORDER BY revision DESC LIMIT 50",
        (channel, key),
    ).fetchall()
    return [dict(row) for row in rows]


def plan_read(db, data):
    """Mapping read that always includes the enumerated complete plans."""
    payload = dict(data)
    payload["include_plans"] = data.get("include_plans", True)
    return mapping_read(db, payload)


def survey_history(db, data):
    channel = policy.channel_of(data)
    key = resolve_key(db, data)
    head = _head_row(db, channel, key)
    return {"channel": channel, "key": key,
            "head_revision": head["revision"] if head else None,
            "surveys": _survey_summary(db, channel, key)}


def ledger_read(db, data):
    """Return the serialized entry order (入账先后) for a zone/channel."""
    channel = policy.channel_of(data)
    limit = constraints.integer(data.get("limit", 100), "limit", 1, 200)
    sql = ("SELECT sequence,channel,key,kind,revision,mapping_revision,receipt,"
           "note,created_at FROM renumber_ledger WHERE channel=?")
    params = [channel]
    key = resolve_key(db, data, required=False)
    if key is not None:
        sql += " AND key=?"
        params.append(key)
    sql += " ORDER BY sequence ASC LIMIT ?"
    params.append(limit)
    return {"channel": channel, "key": key,
            "entries": [dict(row) for row in db.execute(sql, params).fetchall()]}


# ---------------------------------------------------------------------------
# Renumber-aware recall
# ---------------------------------------------------------------------------

def _renumber_option(data):
    option = data.get("renumber")
    if isinstance(option, dict):
        return option
    if option:
        return {}
    return None


def _issuance_sets(db, channel, key, query, old_seats, new_seats):
    """Split live holds into old-numbered (to translate) and new-numbered."""
    rows = db.execute(
        "SELECT receipt,result FROM issuance WHERE channel=? AND key=? "
        "AND day<=? AND cancelled=0",
        (channel, key, query["day"]),
    ).fetchall()
    own_id = query["reservation"]["receipt"] if query.get("reservation") else None
    held_old = set()
    held_new = set()
    for row in rows:
        if row["receipt"] == own_id:
            continue
        issued = json.loads(row["result"])
        reservation = issued["reservation"]
        if query["day"] >= reservation["until"]:
            continue
        if reservation["performance"] != query["performance"]:
            continue
        issued_new_numbering = (issued.get("renumber") or {}).get("numbering") == "new"
        for seat in reservation["seats"]:
            if issued_new_numbering or (seat in new_seats and seat not in old_seats):
                held_new.add(seat)
            elif seat in old_seats:
                held_old.add(seat)
            elif seat in new_seats:
                held_new.add(seat)
    return held_old, held_new


def _group_evaluation(group, plans, seats, query, settings, source):
    """Return (min_score, facility_counts_at_worst_plan) if accessible in every plan."""
    need_wheelchair = query["wheelchairs"]
    need_hearing = query["hearing"]
    best = None
    for plan in plans:
        preimage = [old for old, new in plan.items() if new in group]
        kinds = Counter(seats[old]["kind"] for old in preimage)
        if kinds["wheelchair"] != need_wheelchair or kinds["hearing"] < need_hearing:
            return None
        if not recall.connected(seats, preimage):
            return None
        score = (
            kinds["wheelchair"] * settings["wheelchair_boost"]
            + query["hearing"] * settings["hearing_boost"]
            + (2 if source["section"] in settings["preferred"] else 0)
            - source["stage_rows"] / 100
            - source["distance"] / 1000
        )
        if best is None or score < best[0]:
            best = (score, dict(kinds))
    return round(best[0], 12), best[1]


def evaluate(db, data, key, reservation=None, revision=None):
    """Renumber-aware evaluation with the same hit shape as seat_recall."""
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    active = policy.current(db, channel, day)
    query = recall.criteria(data, active) | {"channel": channel, "reservation": reservation}

    head = _head_row(db, channel, key)
    if revision is None and _renumber_option(data) is not None:
        option = _renumber_option(data)
        revision = option.get("revision") if option else None
    if revision is not None:
        survey_row = _survey_row(db, channel, key, collection.revision_of(revision))
        if survey_row is None or not survey_row["feasible"]:
            raise ServiceError(409, "renumber_mapping_inactive",
                               "Requested survey version is not a feasible mapping")
    else:
        if head is None:
            raise ServiceError(409, "renumber_mapping_inactive",
                               f"No feasible renumber mapping is active for {key}")
        survey_row = _survey_row(db, channel, key, head["revision"])
    mapping_revision = survey_row["revision"]

    candidates = json.loads(survey_row["payload"])["candidates"]
    source_entry = _source_for_survey(db, survey_row)
    record = {"key": key, "revision": source_entry["revision"],
              "data": source_entry["data"], "checksum": source_entry["checksum"],
              "active": True}
    control = constraints.eligibility(db, channel, record, query)
    excluded = []
    if not control["eligible"]:
        excluded.append({"key": key, "reason": control["reason"]})
        return SimpleNamespace(query=query, active=active, hits=[],
                               excluded=excluded, considered=1,
                               mapping_revision=mapping_revision, groups=[])

    source = record["data"]
    seats = source["seats"]
    settings = active["settings"]
    if (source["performance"] != query["performance"]
            or source["section"] not in settings["sections"]
            or source["distance"] > settings["route_distance_limit"]):
        excluded.append({"key": key, "reason": "not_recalled"})
        return SimpleNamespace(query=query, active=active, hits=[],
                               excluded=excluded, considered=1,
                               mapping_revision=mapping_revision, groups=[])

    old_seats = sorted(seats)
    new = new_seat_set(candidates)
    plans = complete_plans(old_seats, candidates)
    if not plans:
        raise ServiceError(409, "renumber_mapping_inactive",
                           "Active survey no longer yields a complete pairing")

    held_old, held_new = _issuance_sets(db, channel, key, query, set(old_seats), set(new))
    disabled = control["config"]["disabled"] if control["config"] else []
    blocked_old = set(held_old) | {seat for seat in disabled if seat in set(old_seats)}
    direct_new = set(held_new) | {seat for seat in disabled if seat in set(new)}
    robust_free = universally_free_new(new, blocked_old, direct_new, plans)

    groups = []
    if reservation is not None:
        chosen = tuple(reservation["seats"])
        if len(chosen) == query["party"] and set(chosen) <= set(robust_free):
            verdict = _group_evaluation(set(chosen), plans, seats, query, settings, source)
            if verdict is not None:
                groups.append({"seats": list(chosen), "score": verdict[0],
                               "facility_counts": verdict[1]})
    else:
        for group in combinations(robust_free, query["party"]):
            verdict = _group_evaluation(set(group), plans, seats, query, settings, source)
            if verdict is not None:
                groups.append({"seats": list(group), "score": verdict[0],
                               "facility_counts": verdict[1]})
    groups.sort(key=lambda item: (-item["score"], item["seats"]))

    hits = []
    if groups:
        best = groups[0]
        proof = {
            "performance": source["performance"],
            "section": source["section"],
            "seats": best["seats"],
            "facility_counts": best["facility_counts"],
            "route_distance": source["distance"],
            "numbering": "new",
            "mapping_revision": mapping_revision,
            "plan_count": len(plans),
            "robust_under_all_plans": True,
        }
        token = recall.ticket(active, record, control, query, proof)
        hits.append({
            "key": key,
            "revision": record["revision"],
            "policy_version": active["version"],
            "activation": active["activation"],
            "control_version": control["control_version"],
            "score": best["score"],
            "proof": proof,
            "token": token,
            "renumber": {
                "mapping_revision": mapping_revision,
                "plan_count": len(plans),
                "robust_free_seats": robust_free,
            },
        })

    return SimpleNamespace(query=query, active=active, hits=hits, excluded=excluded,
                           considered=1, mapping_revision=mapping_revision,
                           groups=groups, robust_free=robust_free, plans=len(plans))


def search(db, data):
    """Plan-robust connected-group recommendation for a renumbered zone."""
    limit = constraints.integer(data.get("limit", 25), "limit", 1, 200)
    channel = policy.channel_of(data)
    option = data.get("renumber")
    if not data.get("key") and isinstance(option, dict) and option.get("key"):
        data = dict(data)
        data["key"] = option["key"]
    key = resolve_key(db, data)
    eval_data = dict(data)
    if not isinstance(eval_data.get("criteria"), dict) and "party" in eval_data:
        eval_data["criteria"] = {
            field: eval_data[field] for field in
            ("performance", "party", "wheelchairs", "hearing", "group")
            if field in eval_data
        }
    eval_data.setdefault("renumber", {"key": key})
    report = evaluate(db, eval_data, key)
    hits = report.hits[:limit]
    groups = report.groups[:limit]
    best_seats = hits[0]["proof"]["seats"] if hits else []
    return {
        "channel": channel,
        "key": key,
        "numbering": "new",
        "mapping_revision": report.mapping_revision,
        "policy_version": report.active["version"],
        "total": len(hits),
        "group_count": len(report.groups),
        "seats": best_seats,
        "results": hits,
        "groups": groups,
        "recommendations": groups,
        "robust_free_seats": getattr(report, "robust_free", []),
        "plan_count": getattr(report, "plans", 0),
        "considered": report.considered,
        "excluded_totals": dict(Counter(item["reason"] for item in report.excluded)),
    }


def record_hold_entry(db, query, candidate, receipt):
    """Append the hold's 入账 entry and return its immutable renumber meta."""
    meta = candidate.get("renumber") or {}
    cursor = db.execute(
        "INSERT INTO renumber_ledger(channel,key,kind,revision,mapping_revision,"
        "receipt,note) VALUES(?,?, 'hold', NULL, ?, ?, 'issued')",
        (query["channel"], query["key"], meta.get("mapping_revision"), receipt),
    )
    return {"numbering": "new",
            "mapping_revision": meta.get("mapping_revision"),
            "entry_sequence": cursor.lastrowid}


def credential_read(db, data):
    """Read a receipt/credential and return the seat numbers fixed at issue."""
    from . import seat_holds

    channel = policy.channel_of(data)
    receipt = policy.version_of(data["receipt"])
    row = seat_holds.lookup(db, channel, receipt)
    issued = json.loads(row["result"])
    reservation = issued["reservation"]
    meta = issued.get("renumber") or {}
    status = "cancelled" if row["cancelled"] else "issued"
    day = data.get("day")
    if day is not None:
        status = seat_holds.recheck(db, row, policy.day_of(day))
    return {
        "channel": channel,
        "receipt": receipt,
        "client": row["client"],
        "client_ref": row["client_ref"],
        "issued_on": row["day"],
        "status": status,
        "section": reservation.get("section"),
        "performance": reservation.get("performance"),
        "until": reservation["until"],
        "seat_numbers": list(reservation["seats"]),
        "seat_numbers_at_issue": list(reservation["seats"]),
        "numbering": meta.get("numbering", "old"),
        "mapping_revision": meta.get("mapping_revision"),
        "entry_sequence": meta.get("entry_sequence"),
        "cancelled": bool(row["cancelled"]),
    }
