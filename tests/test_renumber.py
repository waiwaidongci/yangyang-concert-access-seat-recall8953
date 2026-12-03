"""Tests for whole-zone seat renumbering, plan robustness, fallback and ledger."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import unittest

from service.domain import renumber, seat_renumber
from service.errors import ServiceError
from service.scenario import load_steps, play
from tests.business_support import RoutedCase

DAY = "2026-10-09"
ZONE = "ZONE-1"

ZONE_RECORD = {
    "performance": "REN-19",
    "section": "main",
    "stage_rows": 8,
    "distance": 12,
    "seats": {
        "A01": {"kind": "wheelchair", "neighbors": ["A02"]},
        "A02": {"kind": "standard", "neighbors": ["A01", "A03"]},
        "A03": {"kind": "wheelchair", "neighbors": ["A02", "A04"]},
        "A04": {"kind": "standard", "neighbors": ["A03", "A05"]},
        "A05": {"kind": "hearing", "neighbors": ["A04", "A06"]},
        "A06": {"kind": "standard", "neighbors": ["A05"]},
    },
}

CYCLE_RECORD = {
    "performance": "REN-CYCLE",
    "section": "main",
    "stage_rows": 8,
    "distance": 12,
    "seats": {
        "A01": {"kind": "wheelchair", "neighbors": ["A02", "A03"]},
        "A02": {"kind": "standard", "neighbors": ["A01", "A04"]},
        "A03": {"kind": "hearing", "neighbors": ["A01", "A04"]},
        "A04": {"kind": "standard", "neighbors": ["A02", "A03"]},
    },
}

IDENTITY = {f"A{i:02d}": [f"N{i:02d}"] for i in range(1, 7)}

# A 4-cycle candidate graph with exactly two complete plans and no forced edge.
CYCLE_CANDIDATES = {
    "A01": ["X1", "X2"],
    "A02": ["X2", "X3"],
    "A03": ["X3", "X4"],
    "A04": ["X1", "X4"],
}
CYCLE_PLAN_1 = {"A01": "X1", "A02": "X2", "A03": "X3", "A04": "X4"}
CYCLE_PLAN_2 = {"A01": "X2", "A02": "X3", "A03": "X4", "A04": "X1"}

OPEN_CONTROL = {"open": True, "disabled": [], "groups": ["members", "public"],
                "show_date": "2026-10-25"}


class MatchingCore(unittest.TestCase):
    def test_cycle_graph_has_exactly_two_complete_plans(self):
        plans = renumber.complete_plans(list(CYCLE_CANDIDATES), CYCLE_CANDIDATES)
        self.assertEqual(len(plans), 2)
        self.assertCountEqual(plans, [CYCLE_PLAN_1, CYCLE_PLAN_2])

    def test_single_edge_graph_is_one_fixed_mapping(self):
        plans = renumber.complete_plans(["A01", "A02"],
                                      {"A01": ["N1"], "A02": ["N2"]})
        self.assertEqual(plans, [{"A01": "N1", "A02": "N2"}])
        possible, fixed, unique = renumber.correspondence_summary(plans, ["A01", "A02"])
        self.assertEqual(fixed, {"A01": "N1", "A02": "N2"})
        self.assertEqual(unique, {"A01": "N1", "A02": "N2"})

    def test_collision_and_cardinality_graphs_have_no_plan(self):
        collision = {"A01": ["X1"], "A02": ["X1"], "A03": ["X1", "X2"],
                     "A04": ["X3", "X4"]}
        self.assertEqual(renumber.complete_plans(list(collision), collision), [])
        cardinality = {"A01": ["N1"], "A02": ["N2"], "A03": ["N3"], "A04": ["N1"]}
        self.assertEqual(renumber.complete_plans(list(cardinality), cardinality), [])

    def test_cycle_summary_has_no_forced_pair(self):
        plans = renumber.complete_plans(list(CYCLE_CANDIDATES), CYCLE_CANDIDATES)
        possible, fixed, unique = renumber.correspondence_summary(plans, list(CYCLE_CANDIDATES))
        self.assertEqual(possible, CYCLE_CANDIDATES)
        self.assertEqual(fixed, {})
        self.assertIsNone(unique)

    def test_universal_free_excludes_viable_images_of_held_old_seats(self):
        plans = renumber.complete_plans(list(CYCLE_CANDIDATES), CYCLE_CANDIDATES)
        free = renumber.universally_free_new(
            renumber.new_seat_set(CYCLE_CANDIDATES), {"A01"}, set(), plans)
        # A01 can land on X1 (plan 1) or X2 (plan 2): neither is universally free.
        self.assertEqual(free, ["X3", "X4"])

    def test_alias_module_exposes_same_core(self):
        self.assertIs(seat_renumber.enumerate_plans, renumber.enumerate_plans)
        self.assertTrue(seat_renumber.has_complete_plan(["A01"], {"A01": ["N1"]}))


class RenumberWorkflow(RoutedCase):
    def act(self, name, data=None, request_id=None):
        return self.app.dispatch(name, data or {}, request_id)[0]

    def setup_zone(self, record=None, control=None, begins="2026-10-02"):
        self.set_policy(settings=self.spec["settings"], version="v1", begins="2026-10-01")
        self.submit(key=ZONE, record=record or ZONE_RECORD)
        self.approve(key=ZONE, config=control or OPEN_CONTROL, begins=begins)

    def survey(self, revision=1, candidates=None, **extra):
        return self.act("ingest-renumber-survey", {
            "key": ZONE, "revision": revision,
            "candidates": IDENTITY if candidates is None else candidates, **extra})

    def criteria(self, party=2, wheelchairs=1, hearing=0, performance="REN-19",
                 group="public"):
        return {"performance": performance, "party": party, "wheelchairs": wheelchairs,
                "hearing": hearing, "group": group}

    def find(self, party=2, wheelchairs=1, hearing=0, performance="REN-19",
             group="public", day=DAY, **extra):
        data = {"day": day, "key": ZONE,
                "criteria": self.criteria(party=party, wheelchairs=wheelchairs,
                                          hearing=hearing, performance=performance,
                                          group=group)}
        data.update(extra)
        return self.act("find-renumber-seats", data)

    def hold(self, ref="ref-1", party=2, wheelchairs=1, performance="REN-19",
             token=None, renumber=True, client="dispatch", day=DAY):
        data = {"day": day, "key": ZONE,
                "criteria": self.criteria(party=party, wheelchairs=wheelchairs,
                                          performance=performance),
                "client": client, "client_ref": ref, "hold_days": 2}
        if renumber is not None:
            data["renumber"] = renumber
        if token is not None:
            data["token"] = token
        return self.act("hold-access-seats", data)

    def test_survey_admission_reports_plan_derived_ranges(self):
        self.setup_zone(record=CYCLE_RECORD)
        result = self.survey(1, CYCLE_CANDIDATES)
        self.assertTrue(result["admitted"])
        self.assertTrue(result["feasible"])
        self.assertEqual(result["plan_count"], 2)
        self.assertTrue(result["applied"])
        self.assertEqual(result["active_revision"], 1)
        self.assertEqual(result["possible"], CYCLE_CANDIDATES)
        self.assertEqual(result["fixed"], {})
        self.assertIsNone(result["mapping"])
        viewed = self.act("renumber-mapping", {"key": ZONE, "include_plans": True})
        self.assertEqual(viewed["active_revision"], 1)
        self.assertCountEqual(viewed["plans"], [CYCLE_PLAN_1, CYCLE_PLAN_2])

    def test_every_old_number_must_be_reported(self):
        self.setup_zone()
        with self.assertRaises(ServiceError) as caught:
            self.survey(1, {"A01": ["N01"], "A02": ["N02"]})
        self.assertEqual(caught.exception.status, 422)

    def test_old_hold_inferred_through_plans_filters_recommendation(self):
        self.setup_zone()
        # A hold issued before/without renumbering keeps the old numbers.
        old_hold = self.hold(ref="old-ref", renumber=False)
        self.assertEqual(old_hold["result"]["reservation"]["seats"], ["A01", "A02"])
        self.assertNotIn("renumber", old_hold["result"])

        self.survey(1, IDENTITY)
        found = self.find()
        self.assertEqual(found["mapping_revision"], 1)
        # Held old A01/A02 project to N01/N02 under the unique plan; the only
        # accessible party-2 wheelchair group entirely among the rest is N03/N04.
        self.assertEqual(found["robust_free_seats"], ["N03", "N04", "N05", "N06"])
        self.assertEqual(found["group_count"], 1)
        self.assertEqual(found["results"][0]["proof"]["seats"], ["N03", "N04"])
        self.assertTrue(found["results"][0]["proof"]["robust_under_all_plans"])

    def test_recommendation_is_empty_when_ambiguity_covers_accessible_group(self):
        self.setup_zone(record=CYCLE_RECORD)
        self.survey(1, CYCLE_CANDIDATES)
        # No holds, but no party-2/wheelchair-1 new group is accessible under
        # BOTH cycle plans (the wheelchair physical seat relabels differently).
        found = self.find(performance="REN-CYCLE")
        self.assertEqual(found["total"], 0)
        self.assertEqual(found["group_count"], 0)

    def test_post_renumber_hold_uses_new_numbers_and_credential_readback(self):
        self.setup_zone()
        self.survey(1, IDENTITY)
        offer = self.find()["results"][0]
        self.assertEqual(offer["proof"]["seats"], ["N01", "N02"])

        issued = self.hold(ref="new-ref-1", token=offer["token"])
        self.assertEqual(issued["status"], "issued")
        reservation = issued["result"]["reservation"]
        self.assertEqual(reservation["seats"], ["N01", "N02"])
        self.assertEqual(issued["result"]["renumber"]["numbering"], "new")
        self.assertEqual(issued["result"]["renumber"]["mapping_revision"], 1)
        receipt = issued["receipt"]

        credential = self.act("read-hold-credential",
                              {"receipt": receipt, "day": DAY})
        self.assertEqual(credential["status"], "issued")
        self.assertEqual(credential["seat_numbers_at_issue"], ["N01", "N02"])
        self.assertEqual(credential["seat_numbers"], ["N01", "N02"])
        self.assertEqual(credential["numbering"], "new")
        self.assertEqual(credential["mapping_revision"], 1)
        self.assertIsNotNone(credential["entry_sequence"])

        status = self.act("access-hold-status", {"receipt": receipt, "day": DAY})
        self.assertEqual(status["status"], "issued")
        self.assertEqual(status["result"]["reservation"]["seats"], ["N01", "N02"])

        history = self.act("access-hold-history", {"client": "dispatch", "day": DAY})
        history_by_receipt = {item["receipt"]: item for item in history["receipts"]}
        self.assertIn(receipt, history_by_receipt)
        self.assertEqual(history_by_receipt[receipt]["status"], "issued")
        self.assertEqual(history_by_receipt[receipt]["result"]["reservation"]["seats"],
                         ["N01", "N02"])

        # The next robust group is N03/N04 and can be issued against a fresh token.
        second_offer = self.find()["results"][0]
        self.assertEqual(second_offer["proof"]["seats"], ["N03", "N04"])
        second = self.hold(ref="new-ref-2", token=second_offer["token"])
        self.assertEqual(second["result"]["reservation"]["seats"], ["N03", "N04"])

        # Credential readback stays fixed at each issuance-time seat list.
        first_credential = self.act("access-hold-credential", {"receipt": receipt})
        self.assertEqual(first_credential["seat_numbers_at_issue"], ["N01", "N02"])

        # No wheelchair group remains: another hold is rejected as stale.
        with self.assertRaises(ServiceError) as caught:
            self.hold(ref="new-ref-3")
        self.assertEqual(caught.exception.code, "candidate_stale")

    def test_late_narrowing_advances_the_active_version(self):
        self.setup_zone(record=CYCLE_RECORD)
        first = self.survey(1, CYCLE_CANDIDATES)
        self.assertEqual(first["plan_count"], 2)
        narrowed = {k: [CYCLE_PLAN_1[k]] for k in CYCLE_CANDIDATES}
        second = self.survey(2, narrowed)
        self.assertTrue(second["applied"])
        self.assertEqual(second["feasible"], True)
        self.assertEqual(second["plan_count"], 1)
        self.assertEqual(second["active_revision"], 2)
        current = self.act("renumber-mapping", {"key": ZONE})
        self.assertEqual(current["revision"], 2)
        self.assertEqual(current["mapping"], CYCLE_PLAN_1)
        found = self.find(performance="REN-CYCLE")
        self.assertEqual(found["mapping_revision"], 2)
        self.assertEqual(found["results"][0]["proof"]["seats"], ["X1", "X2"])

    def test_infeasible_late_survey_keeps_previous_version(self):
        self.setup_zone(record=CYCLE_RECORD)
        self.survey(1, CYCLE_CANDIDATES)
        broken = {
            "A01": ["X1"],
            "A02": ["X1"],  # collides with A01: no complete pairing
            "A03": ["X1", "X2"],
            "A04": ["X3", "X4"],
        }
        late = self.survey(2, broken)
        self.assertFalse(late["feasible"])
        self.assertFalse(late["applied"])
        self.assertTrue(late["fallback"])
        self.assertEqual(late["active_revision"], 1)
        self.assertEqual(late["kept_revision"], 1)
        self.assertEqual(late["reason"], "no_perfect_matching")

        current = self.act("renumber-mapping", {"key": ZONE})
        self.assertEqual(current["active_revision"], 1)
        self.assertEqual(current["candidates"], CYCLE_CANDIDATES)

        history = self.act("renumber-survey-history", {"key": ZONE})
        self.assertEqual(history["head_revision"], 1)
        self.assertEqual([(row["revision"], row["feasible"]) for row in history["surveys"]],
                         [(2, 0), (1, 1)])

        ledger = self.act("renumber-ledger", {"key": ZONE})
        survey_entries = [e for e in ledger["entries"] if e["kind"] == "survey"]
        by_revision = {e["revision"]: e for e in survey_entries}
        self.assertEqual(by_revision[2]["mapping_revision"], 1)

    def test_cardinality_mismatch_late_survey_falls_back(self):
        self.setup_zone()
        self.survey(1, IDENTITY)
        shrunk = {k: [v[0]] for k, v in IDENTITY.items()}
        del shrunk["A06"]  # one old number no longer reported is a shape error -> 422
        with self.assertRaises(ServiceError) as caught:
            self.survey(2, shrunk)
        self.assertEqual(caught.exception.status, 422)

        wrong_size = dict(IDENTITY)
        wrong_size["A06"] = ["N06", "N07"]  # new universe now has 7 labels vs 6 old
        late = self.survey(2, wrong_size)
        self.assertFalse(late["feasible"])
        self.assertEqual(late["reason"], "cardinality_mismatch")
        self.assertEqual(late["active_revision"], 1)

    def test_survey_revision_replay_is_idempotent_and_immutable(self):
        self.setup_zone()
        first = self.survey(1, IDENTITY)
        replay = self.survey(1, IDENTITY)
        self.assertTrue(replay["replayed_revision"])
        self.assertEqual(replay["active_revision"], first["active_revision"])
        with self.assertRaises(ServiceError) as caught:
            self.survey(1, dict(IDENTITY) | {"A01": ["N9"]})
        self.assertEqual(caught.exception.code, "survey_immutable")
        with self.assertRaises(ServiceError) as caught2:
            self.survey(0, IDENTITY)
        self.assertEqual(caught2.exception.status, 422)

    def test_recommendation_without_active_mapping_conflicts(self):
        self.setup_zone()
        with self.assertRaises(ServiceError) as caught:
            self.find()
        self.assertEqual(caught.exception.code, "renumber_mapping_inactive")
        view = self.act("renumber-mapping", {"key": ZONE})
        self.assertIsNone(view["active"])

    def test_sequential_survey_and_hold_follow_entry_order(self):
        self.setup_zone()
        self.survey(1, IDENTITY)
        first_hold = self.hold(ref="order-h1", party=1, wheelchairs=1)
        self.assertEqual(first_hold["result"]["reservation"]["seats"], ["N01"])
        self.assertEqual(first_hold["result"]["renumber"]["mapping_revision"], 1)
        h1_seq = first_hold["result"]["renumber"]["entry_sequence"]

        self.survey(2, IDENTITY)
        second_hold = self.hold(ref="order-h2", party=1, wheelchairs=1)
        self.assertEqual(second_hold["result"]["reservation"]["seats"], ["N03"])
        self.assertEqual(second_hold["result"]["renumber"]["mapping_revision"], 2)
        h2_seq = second_hold["result"]["renumber"]["entry_sequence"]

        ledger = self.act("renumber-ledger", {"key": ZONE, "limit": 50})
        kinds = [(e["kind"], e["revision"], e["mapping_revision"]) for e in ledger["entries"]]
        self.assertEqual(kinds, [
            ("survey", 1, 1),
            ("hold", None, 1),
            ("survey", 2, 2),
            ("hold", None, 2),
        ])
        self.assertLess(h1_seq, h2_seq)

        cred1 = self.act("read-hold-credential", {"receipt": first_hold["receipt"]})
        self.assertEqual((cred1["seat_numbers_at_issue"], cred1["mapping_revision"]),
                         (["N01"], 1))
        cred2 = self.act("read-hold-credential", {"receipt": second_hold["receipt"]})
        self.assertEqual((cred2["seat_numbers_at_issue"], cred2["mapping_revision"]),
                         (["N03"], 2))

    def test_concurrent_supplementary_surveys_and_holds_are_ordered_by_ledger(self):
        self.setup_zone()
        self.survey(1, IDENTITY)

        errors = []
        issued = []

        def survey_worker(revision):
            try:
                result = self.act("ingest-renumber-survey", {
                    "key": ZONE, "revision": revision, "candidates": IDENTITY})
                return ("survey", revision, result["active_revision"])
            except ServiceError as exc:
                errors.append(("survey", revision, exc.code))
                return ("survey-error", revision, exc.code)

        def hold_worker(index):
            try:
                result = self.hold(ref=f"concurrent-{index}", party=1, wheelchairs=0)
                issued.append(result)
                return ("hold", index, result["receipt"])
            except ServiceError as exc:
                errors.append(("hold", index, exc.code))
                return ("hold-error", index, exc.code)

        with ThreadPoolExecutor(max_workers=8) as pool:
            hold_futures = [pool.submit(hold_worker, i) for i in range(6)]
            # Supplementary surveys enter one after another (revision order) while
            # hold transactions race them; the ledger decides the linearization.
            survey_outcomes = [survey_worker(revision) for revision in range(2, 9)]
            hold_outcomes = [f.result() for f in hold_futures]

        self.assertEqual([o[0] for o in survey_outcomes].count("survey"), 7, survey_outcomes)
        # Standard-only party-1 seats are N2/N4/N5/N6: at most four holds issue.
        self.assertLessEqual(len(issued), 4)
        self.assertTrue(any(code == "candidate_stale" for _, _, code in errors))
        self.assertFalse(any(code in {"database_busy", "internal_error"}
                             for _, _, code in errors), errors)

        ledger = self.act("renumber-ledger", {"key": ZONE, "limit": 200})["entries"]
        sequences = [entry["sequence"] for entry in ledger]
        self.assertEqual(sequences, sorted(sequences))
        self.assertEqual(len(sequences), len(set(sequences)))

        # Replay the committed ledger: every hold is stamped with the mapping
        # version that was active at its 入账 position.
        active_revision = 1
        hold_rows = {}
        for entry in ledger:
            if entry["kind"] == "survey":
                active_revision = entry["revision"]
            else:
                self.assertEqual(entry["mapping_revision"], active_revision, entry)
                hold_rows[entry["receipt"]] = entry

        for receipt in {item["receipt"] for item in issued}:
            credential = self.act("read-hold-credential", {"receipt": receipt})
            row = hold_rows[receipt]
            self.assertEqual(credential["entry_sequence"], row["sequence"])
            self.assertEqual(credential["mapping_revision"], row["mapping_revision"])
            self.assertEqual(credential["seat_numbers_at_issue"],
                             credential["seat_numbers"])

    def test_alias_actions_and_flat_criteria_share_contract(self):
        self.setup_zone()
        submitted = self.act("submit-renumber-survey", {
            "zone": ZONE, "revision": 1,
            "old_to_new": IDENTITY,
        })
        self.assertTrue(submitted["feasible"])
        plans = self.act("renumber-plan", {"key": ZONE})
        self.assertIn("plans", plans)
        self.assertEqual(len(plans["plans"]), 1)
        # Flat criteria and the recommendation alias accept the same query.
        found = self.act("recommend-renumber-seats", {
            "key": ZONE, "day": DAY,
            "performance": "REN-19", "party": 2, "wheelchairs": 1,
            "hearing": 0, "group": "public",
        })
        self.assertEqual(found["seats"], ["N01", "N02"])
        self.assertEqual(found["recommendations"][0]["seats"], ["N01", "N02"])
        issued = self.hold(ref="alias-ref")
        credential = self.act("hold-credential", {"receipt": issued["receipt"]})
        self.assertEqual(credential["seat_numbers_at_issue"], ["N01", "N02"])
        self.assertEqual(
            self.act("access-hold-receipt", {"receipt": issued["receipt"]})["receipt"],
            issued["receipt"])

    def test_standard_search_action_routes_renumber_option(self):
        self.setup_zone()
        self.survey(1, IDENTITY)
        result = self.act("find-accessible-seats", {
            "day": DAY,
            "criteria": self.criteria(),
            "renumber": {"key": ZONE},
        })
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["mapping_revision"], 1)
        self.assertEqual(result["results"][0]["proof"]["seats"], ["N01", "N02"])


class RenumberScenarioFixture(RoutedCase):
    def test_renumber_demo_scenario_passes_and_credential_readback_works(self):
        app = self.app
        steps = load_steps(Path("fixtures/renumber-demo.json"))
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        entries = result["steps"]
        hold_entry = next(entry for entry in entries if entry["action"] == "hold-access-seats")
        receipt = hold_entry["result"]["receipt"]
        credential = app.dispatch("read-hold-credential", {"receipt": receipt})[0]
        self.assertEqual(credential["seat_numbers_at_issue"], ["N01", "N02"])
        final_search = entries[-1]["result"]
        self.assertEqual(final_search["results"][0]["proof"]["seats"], ["N03", "N04"])
        from service.domain.workflow import ACTIONS
        self.assertIn("find-renumber-seats", ACTIONS)
        self.assertIn("ingest-renumber-survey", ACTIONS)


if __name__ == "__main__":
    unittest.main()
