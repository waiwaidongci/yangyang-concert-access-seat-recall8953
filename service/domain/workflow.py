"""Register concert access seat recall business actions."""
from . import access_preferences, seat_blocks, allocation_rules, seat_recall, seat_holds, renumber


def configure(db):
    access_preferences.configure(db)
    seat_blocks.configure(db)
    allocation_rules.configure(db)
    seat_holds.configure(db)
    renumber.configure(db)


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
    # Whole-zone renumbering surveys, plan-robust recall and credentials.
    "ingest-renumber-survey": renumber.ingest_survey,
    "submit-renumber-survey": renumber.ingest_survey,
    "record-renumber-survey": renumber.ingest_survey,
    "ingest-renumber-record": renumber.ingest_survey,
    "ingest-seat-renumber": renumber.ingest_survey,
    "ingest-renumber": renumber.ingest_survey,
    "ingest-survey": renumber.ingest_survey,
    "seat-renumber-survey": renumber.ingest_survey,
    "renumber-survey": renumber.ingest_survey,
    "renumber-mapping": renumber.mapping_read,
    "get-renumber-mapping": renumber.mapping_read,
    "renumber-correspondence": renumber.mapping_read,
    "renumber-status": renumber.mapping_read,
    "renumber-plan": renumber.plan_read,
    "renumber-plans": renumber.plan_read,
    "get-renumber-plan": renumber.plan_read,
    "renumber-survey-history": renumber.survey_history,
    "renumber-surveys": renumber.survey_history,
    "find-renumber-seats": renumber.search,
    "find-renumber-accessible-seats": renumber.search,
    "recommend-renumber-seats": renumber.search,
    "renumber-recommend": renumber.search,
    "renumber-seats": renumber.search,
    "renumber-ledger": renumber.ledger_read,
    "renumber-entries": renumber.ledger_read,
    "read-hold-credential": renumber.credential_read,
    "access-hold-credential": renumber.credential_read,
    "hold-credential": renumber.credential_read,
    "renumber-credential": renumber.credential_read,
    "access-hold-receipt": renumber.credential_read,
    "hold-receipt": renumber.credential_read,
}
REPLAY_ACTIONS = (
    'stage-access-preferences', 'activate-access-preferences', 'ingest-seat-block',
    'publish-seat-rules', 'ingest-renumber-survey',
)
