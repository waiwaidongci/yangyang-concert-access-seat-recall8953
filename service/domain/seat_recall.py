"""Run online candidate generation under active source and control versions."""
from collections import Counter
from dataclasses import dataclass
import math

from ..codec import payload_hash
from . import seat_blocks as collection, allocation_rules as constraints, access_preferences as policy


@dataclass
class Evaluation:
    query: dict
    active: dict
    hits: list
    excluded: list
    considered: int


def criteria(data, active):
    fields = data["criteria"]
    if not isinstance(fields, dict):
        raise ValueError("criteria must be an object")
    cleaned = prepare(fields, active["settings"])
    return cleaned | {"day": policy.day_of(data["day"])}


def ticket(active, record, control, query, proof):
    return payload_hash({
        "policy": active["digest"], "activation": active["activation"],
        "source": record["checksum"], "revision": record["revision"],
        "key": record["key"], "channel": active["channel"],
        "control": control["control_digest"], "generation": control["control_version"],
        "query": query, "proof": proof,
    })


def evaluate(db, data, only=None, reservation=None):
    if data.get("renumber") and only is not None:
        # Renumbered-zone evaluation with perfect-plan robustness.
        from . import renumber
        return renumber.evaluate(db, data, only, reservation)
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    active = policy.current(db, channel, day)
    query = criteria(data, active) | {"channel": channel, "reservation": reservation}
    if only is None:
        records = collection.active_records(db, channel)
    else:
        row = collection.get_head(db, channel, only)
        records = [collection.hydrate(row)] if row is not None and row["active"] else []
    hits = []
    excluded = []
    for record in records:
        control = constraints.eligibility(db, channel, record, query)
        if not control["eligible"]:
            excluded.append({"key": record["key"], "reason": control["reason"]})
            continue
        evidence = match_live(db, record, control, query, active["settings"])
        if evidence is None:
            excluded.append({"key": record["key"], "reason": "not_recalled"})
            continue
        score, proof = evidence
        if not math.isfinite(score):
            raise ValueError("Candidate score must be finite")
        hits.append({
            "key": record["key"], "revision": record["revision"],
            "policy_version": active["version"], "activation": active["activation"],
            "control_version": control["control_version"], "score": round(score, 12),
            "proof": proof, "token": ticket(active, record, control, query, proof),
        })
    hits.sort(key=lambda row: (-row["score"], row["key"]))
    return Evaluation(query, active, hits, excluded, len(records))


def search(db, data):
    if data.get("renumber"):
        # A renumber-aware search through the standard action entry point.
        from . import renumber
        return renumber.search(db, data)
    limit = constraints.integer(data.get("limit", 25), "limit", 1, 200)
    evaluation = evaluate(db, data)
    return {"channel": evaluation.active["channel"], "policy_version": evaluation.active["version"],
            "results": evaluation.hits[:limit], "total": len(evaluation.hits),
            "considered": evaluation.considered,
            "excluded_totals": dict(Counter(item["reason"] for item in evaluation.excluded))}


def explain(db, data, reservation=None):
    key = collection.key_of(data["key"])
    report = evaluate(db, data, key, reservation)
    result = report.hits[0] if report.hits else None
    reason = None
    if not result:
        reason = report.excluded[0]["reason"] if report.excluded else "source_inactive"
    return {"key": key, "result": result, "reason": reason,
            "policy_version": report.active["version"]}


def compare(db, data):
    channel = policy.channel_of(data)
    earlier = policy.day_of(data["earlier"])
    later = policy.day_of(data["day"])
    if earlier >= later:
        raise ValueError("earlier must precede day")
    past = evaluate(db, data | {"day": earlier})
    current = evaluate(db, data)
    left = {value["key"]: value for value in past.hits}
    right = {value["key"]: value for value in current.hits}
    retained = sorted(left.keys() & right.keys())
    version_keys = ("revision", "policy_version", "activation", "control_version")
    return {
        "channel": channel,
        "earlier_version": past.active["version"], "current_version": current.active["version"],
        "added": sorted(right.keys() - left.keys()), "removed": sorted(left.keys() - right.keys()),
        "changed_proofs": [key for key in retained if left[key]["proof"] != right[key]["proof"]],
        "changed_versions": [key for key in retained
                             if any(left[key][field] != right[key][field] for field in version_keys)],
    }


def text(value, name, maximum=120):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must contain 1–{maximum} characters")
    return value.strip()





from datetime import date
from itertools import combinations
import json


def prepare(fields, settings):
    party = constraints.integer(fields["party"], "party", 1, 6)
    wheelchair = constraints.integer(fields["wheelchairs"], "wheelchairs", 0, party)
    hearing = constraints.integer(fields["hearing"], "hearing", 0, party - wheelchair)
    return {"performance": policy.version_of(fields["performance"]),
            "group": policy.channel_of({"channel": fields["group"]}), "party": party,
            "wheelchairs": wheelchair, "hearing": hearing}


def occupied(db, record, control, query):
    rows = db.execute(
        "SELECT receipt,result FROM issuance WHERE channel=? AND key=? AND day<=? AND cancelled=0",
        (query["channel"], record["key"], query["day"]),
    )
    active_seats = set()
    own_id = query["reservation"]["receipt"] if query["reservation"] else None
    for receipt, result in rows:
        if receipt == own_id:
            continue
        issued = json.loads(result)
        reservation = issued["reservation"]
        if query["day"] >= reservation["until"]:
            continue
        if reservation["performance"] != query["performance"]:
            continue
        if issued["versions"]["revision"] == record["revision"]:
            active_seats.update(reservation["seats"])
        else:
            # Stable seat numbers protect reservations through new seat map revisions.
            active_seats.update(seat for seat in reservation["seats"] if seat in record["data"]["seats"])
    return active_seats | set(control["config"]["disabled"])


def connected(seats, selection):
    visited = {selection[0]}
    pending = [selection[0]]
    pool = set(selection)
    while pending:
        key = pending.pop()
        newly_reached = pool.intersection(seats[key]["neighbors"]) - visited
        pending.extend(newly_reached)
        visited.update(newly_reached)
    return len(visited) == len(selection)


def match_live(db, record, control, query, settings):
    source = record["data"]
    if source["performance"] != query["performance"] or source["section"] not in settings["sections"]:
        return None
    if source["distance"] > settings["route_distance_limit"]:
        return None
    seats = source["seats"]
    available = sorted(set(seats) - occupied(db, record, control, query))
    if query["reservation"] is None:
        candidates = combinations(available, query["party"])
    else:
        chosen = query["reservation"]["seats"]
        candidates = [chosen] if set(chosen) <= set(available) else []
    for group in candidates:
        kinds = Counter(seats[member]["kind"] for member in group)
        if (kinds["wheelchair"] != query["wheelchairs"] or kinds["hearing"] < query["hearing"]
                or not connected(seats, group)):
            continue
        score = (
            kinds["wheelchair"] * settings["wheelchair_boost"] +
            query["hearing"] * settings["hearing_boost"] +
            (2 if source["section"] in settings["preferred"] else 0) -
            source["stage_rows"] / 100 - source["distance"] / 1000
        )
        return score, {"performance": source["performance"],
                       "section": source["section"], "seats": list(group),
                       "facility_counts": dict(kinds), "route_distance": source["distance"]}
    return None
