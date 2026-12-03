"""Register concert access seat recall business actions."""
from . import access_preferences, seat_blocks, allocation_rules, seat_recall, seat_holds


def configure(db):
    access_preferences.configure(db)
    seat_blocks.configure(db)
    allocation_rules.configure(db)
    seat_holds.configure(db)


ACTIONS = {
    "stage-access-preferences": access_preferences.stage,
    "activate-access-preferences": access_preferences.activate,
    "access-preferences": access_preferences.read,
    "access-preference-timeline": access_preferences.timeline,
    "access-preference-diff": access_preferences.differing_keys,
    "ingest-seat-block": seat_blocks.ingest_block,
    "get-seat-block": seat_blocks.read,
    "seat-block-revisions": seat_blocks.history,
    "seat-block-quarantine": seat_blocks.exclusions,
    "publish-seat-rules": allocation_rules.publish,
    "seat-rules": allocation_rules.read,
    "seat-rules-history": allocation_rules.history,
    "seat-rule-coverage": allocation_rules.inspect,
    "find-accessible-seats": seat_recall.search,
    "explain-seat-block": seat_recall.explain,
    "compare-seat-days": seat_recall.compare,
    "hold-access-seats": seat_holds.issue,
    "access-hold-status": seat_holds.status,
    "release-access-hold": seat_holds.cancel,
    "access-hold-history": seat_holds.history,
    "audit-accessibility": allocation_rules.accessibility_audit,
}
REPLAY_ACTIONS = ('stage-access-preferences', 'activate-access-preferences', 'ingest-seat-block', 'publish-seat-rules')
