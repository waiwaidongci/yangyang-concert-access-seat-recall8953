from concurrent.futures import ThreadPoolExecutor

from service.domain import seat_recall
from tests.business_support import RoutedCase


class ReservationWorkflow(RoutedCase):
    def test_connectivity_checked_within_candidate_group(self):
        seats = self.spec["record"]["seats"]
        self.assertFalse(seat_recall.connected(seats, ("A01", "A04")))
        self.assertTrue(seat_recall.connected(seats, ("A01", "A03", "A04")))

    def test_active_reservation_consumes_wheelchair_facility(self):
        self.populate()
        hold = self.issue()
        self.assertEqual(hold["result"]["reservation"]["seats"], ["A01", "A02"])
        self.assertEqual(self.call(13, self.query())["total"], 0)
        status = self.call(17, {"day": self.day, "receipt": hold["receipt"]})
        self.assertEqual(status["status"], "issued")

    def test_expired_hold_releases_capacity(self):
        self.populate()
        hold = self.issue()
        date = hold["result"]["reservation"]["until"]
        self.assertEqual(self.call(13, self.query(day=date))["total"], 1)
        self.assertEqual(self.call(17, {"day": date, "receipt": hold["receipt"]})["status"], "expired")

    def test_last_wheelchair_seat_may_not_be_held_twice(self):
        self.populate()
        [offer] = self.call(13, self.query())["results"]
        def book(ref):
            payload = self.query(key=self.key, client="desk", client_ref=ref, token=offer["token"])
            from service.errors import ServiceError
            try:
                return self.call(16, payload)["status"]
            except ServiceError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(book, ["order-1", "order-2"]))
        self.assertCountEqual(replies, ["issued", "candidate_stale"])

    def test_regular_booking_never_selects_wheelchair_seat(self):
        self.populate()
        fields = self.spec["criteria"] | {"wheelchairs": 0}
        [offer] = self.call(13, self.query(criteria=fields))["results"]
        self.assertNotIn("A01", offer["proof"]["seats"])

    def test_disabled_graph_vertex_is_never_in_reservation(self):
        self.populate()
        self.approve(2, config=self.spec["control"] | {"disabled": ["A02"]}, begins=self.day)
        self.assertEqual(self.issue()["result"]["reservation"]["seats"], ["A01", "A03"])
