"""Regression tests for the stable card-title experiment grouping, the
companion/card-sharing contamination graph, and the seat-conserving venue
read-back with its half-retention opening gate and the 24-reader/four-lane
latency contract.
"""
import json
import math
from http.client import HTTPConnection
from pathlib import Path
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import card_trial, workflow
from service.errors import ServiceError
from service.http_api import ApiServer


SCOPE = "willow-card-fair"


class CardTrialSetup:
    def setUp(self):
        self.start()

    def start(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "card-trial.sqlite3"
        self.app = Application(self.database, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def configure_venues(self, venues=(( "main", "original", 24), ("backup", "backup", 8)),
                        gate_bp=5000):
        return self.call("configure-card-trial", {
            "scope": SCOPE, "at": 1, "gate_ratio_bp": gate_bp,
            "venues": [{"venue": vid, "kind": kind, "seats": seats}
                       for vid, kind, seats in venues]})

    def publish_title(self, title="阅览站牌面标题 v1", at=10, revision_check=None):
        return self.call("publish-card-title", {"scope": SCOPE, "title": title, "at": at})

    def register_cohort(self, n=24, prefix="r", families=None, arms=None, width=2):
        reader_ids = []
        payload = []
        for i in range(n):
            reader = f"{prefix}{i:0{width}d}" if width else f"{prefix}{i}"
            reader_ids.append(reader)
            item = {"reader": reader}
            if families is not None:
                item["family"] = families[i]
            if arms is not None:
                item["arm"] = arms[i]
            payload.append(item)
        self.call("register-card-readers", {"scope": SCOPE, "readers": payload})
        return reader_ids

    def arrive(self, readers, at=100, venue="main", route_prefix="lane"):
        arrivals = [{"reader": reader, "at": at + i, "venue": venue,
                     "route": f"{route_prefix}-{i % 4 + 1}"}
                    for i, reader in enumerate(readers)]
        return self.call("record-arrivals", {"scope": SCOPE, "arrivals": arrivals})

    def issue_all(self, readers, at=200, action="issue-reading-card"):
        issued = {}
        for i, reader in enumerate(readers):
            issued[reader] = self.call(action, {
                "scope": SCOPE, "reader": reader, "at": at + i,
                "route": f"lane-{i % 4 + 1}"})
        return issued


class StableGroupingTests(CardTrialSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def test_same_cohort_keeps_original_group_after_title_change(self):
        self.configure_venues()
        self.publish_title("初始牌面标题", at=10)
        readers = self.register_cohort(24)
        self.arrive(readers)
        first = self.issue_all(readers, at=200)
        first_arms = {reader: first[reader]["arm"] for reader in readers}
        self.assertEqual({row["title_revision"] for row in first.values()}, {1})
        # The hash split must actually exercise both arms across the cohort.
        self.assertEqual(set(first_arms.values()), {"text", "qr"})

        self.publish_title("只改了标题的新牌面", at=220)
        for i, reader in enumerate(readers):
            again = self.call("issue-reading-card",
                              {"scope": SCOPE, "reader": reader, "at": 230 + i})
            self.assertEqual(again["title_revision"], 2)
            self.assertTrue(again["issued"])
            self.assertFalse(again["reused"])
            self.assertEqual(again["arm"], first_arms[reader], reader)
            self.assertEqual(again["group"], first_arms[reader])
            self.assertNotEqual(again["card_id"], first[reader]["card_id"])

        # Re-issuing the same revised card is domain-idempotent.
        repeat = self.call("issue-reading-card",
                           {"scope": SCOPE, "reader": readers[0], "at": 240})
        self.assertTrue(repeat["reused"])
        self.assertEqual(repeat["arm"], first_arms[readers[0]])

        # Persistence survives an application restart.
        restarted = Application(self.database, workflow.configure, workflow.ACTIONS,
                                workflow.REPLAY_ACTIONS)
        sample = restarted.dispatch("read-card-sample", {"scope": SCOPE, "at": 300})[0]
        self.assertEqual(sample["count"], 24)
        restarted_arms = {item["reader"]: item["arm"] for item in sample["items"]}
        self.assertEqual(restarted_arms, first_arms)

    def test_explicit_operator_arm_and_chinese_aliases_are_locked(self):
        self.configure_venues(venues=(("main", "original", 10),))
        self.call("register-card-reader",
                  {"scope": SCOPE, "reader": "alpha", "arm": "文字组"})
        self.call("register-card-reader",
                  {"scope": SCOPE, "reader": "beta", "arm": "扫码组"})
        self.publish_title(at=5)
        a = self.call("issue-card", {"scope": SCOPE, "reader": "alpha", "at": 1})
        b = self.call("assign-card", {"scope": SCOPE, "reader": "beta", "at": 2})
        self.assertEqual(a["arm"], "text")
        self.assertEqual(b["arm"], "qr")
        self.publish_title("新标题", at=6)
        a2 = self.call("collect-card", {"scope": SCOPE, "reader": "alpha", "at": 7})
        b2 = self.call("give-card", {"scope": SCOPE, "reader": "beta", "at": 8})
        self.assertEqual(a2["arm"], "text")
        self.assertEqual(b2["arm"], "qr")

    def test_stable_hash_ignores_title_revision(self):
        left = card_trial.stable_arm(SCOPE, "reader-1", 5000)
        for _ in range(5):
            self.assertEqual(card_trial.stable_arm(SCOPE, "reader-1", 5000), left)
        # Different stable identities may land in different arms; the function
        # is deterministic and does not take a title/edition parameter.
        arms = {card_trial.stable_arm(SCOPE, f"r{i}", 5000) for i in range(40)}
        self.assertEqual(arms, {"text", "qr"})


class ExistingServiceGroupingFixTests(CardTrialSetup, unittest.TestCase):
    """The original assign action must also survive a title-only edition swap."""

    def stage_two_arm_edition(self, name, label_suffix):
        return self.call("stage-qr-prompts", {
            "name": name, "baseline": "plain-board", "ttl": 90,
            "budget": 100, "min_sample": 1, "scope_floor": 1, "holdout_bp": 5000,
            "entries": [
                {"key": "plain-board", "label": f"文字牌 {label_suffix}",
                 "zones": ["east"], "capacities": 50, "needs_camera": False},
                {"key": "scan-here", "label": f"扫码牌 {label_suffix}",
                 "zones": ["east"], "capacities": 50, "needs_camera": False},
            ]})

    def decide(self, reader, receipt, at):
        return self.call("assign-stop-qr-prompt", {
            "scope": "qr-station", "at": at, "receipt": receipt,
            "zone": "east", "reader": reader, "family": f"family-{reader}",
            "camera": True, "spaces": 1})

    def feed_qr_sources(self):
        for key, payload, schema in (
                ("plain-board", {"served": 12}, 1),
                ("scan-here", {"served": 30, "held": 5, "rendered": 21,
                               "timeout": 4, "wrong": 0}, 2)):
            self.call("bind-prompt-monitor", {"scope": "qr-station", "key": key,
                                              "expected_generation": 0, "at": 90})
            self.call("import-prompt-counters", {"scope": "qr-station", "key": key,
                                                 "generation": 1, "sequence": 1, "at": 100,
                                                 "schema": schema, "payload": payload})

    def test_bucket_is_stable_across_title_only_republish(self):
        self.stage_two_arm_edition("title-edition-a", "v1")
        self.call("activate-qr-experiment", {"edition": 1, "epoch": 0, "at": 80})
        self.feed_qr_sources()
        readers = [f"reader-{i:02d}" for i in range(24)]
        first = {reader: self.decide(reader, f"r1-{reader}", 110)["selected"]
                 for reader in readers}
        self.assertEqual(set(first.values()), {"plain-board", "scan-here"})

        self.stage_two_arm_edition("title-edition-b", "v2-title-only")
        self.call("activate-qr-experiment", {"edition": 2, "epoch": 1, "at": 120})
        for reader in readers:
            second = self.decide(reader, f"r2-{reader}", 130)
            self.assertEqual(second["selected"], first[reader], reader)


class ContaminationGraphTests(CardTrialSetup, unittest.TestCase):
    def build_household_scenario(self):
        self.configure_venues(venues=(("main", "original", 20), ("backup", "backup", 8)))
        self.publish_title(at=10)
        families = ["h0", "h0", "h1", "h1", "h2", "h2"]
        arms = ["text", "qr", "text", "qr", "text", "qr"]
        readers = self.register_cohort(6, prefix="r", families=families, arms=arms, width=0)
        self.arrive(readers, at=100)
        self.issue_all(readers, at=200)
        return readers

    def test_cross_view_taints_whole_connected_component(self):
        readers = self.build_household_scenario()
        plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 210})
        self.assertEqual(plan["excluded_count"], 0)

        # r1 (qr card) is passed to r0 (text holder) at the same venue:
        # r0 has now seen both card kinds.
        share = self.call("record-card-pass", {
            "scope": SCOPE, "at": 220, "venue": "main", "from": "r1", "to": "r0"})
        self.assertEqual(share["variant"], "qr")

        plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 230})
        tainted = next(c for c in plan["components"] if c["tainted"])
        self.assertEqual(tainted["members"], ["r0", "r1"])
        self.assertEqual(tainted["crossed"], ["r0"])
        self.assertEqual(plan["excluded_count"], 2)
        self.assertEqual({e["reader"] for e in plan["excluded"]}, {"r0", "r1"})

        sample = self.call("read-card-sample", {"scope": SCOPE, "at": 230})
        sampled = {item["reader"] for item in sample["items"]}
        self.assertEqual(sampled, {"r2", "r3", "r4", "r5"})
        self.assertEqual(sample["arms"], {"text": 2, "qr": 2})

    def test_late_companion_record_merges_households_and_excludes_all(self):
        self.build_household_scenario()
        self.call("record-card-pass", {
            "scope": SCOPE, "at": 220, "venue": "main", "from": "r1", "to": "r0"})
        # A late companion record links a member of household h0 to a member
        # of household h2; household edges bring the other members along.
        link = self.call("record-companions", {
            "scope": SCOPE, "at": 240, "venue": "main", "link_id": "late-party-7",
            "members": [{"reader": "r1", "family": "h0"},
                        {"reader": "r4", "family": "h2"}]})
        self.assertEqual(link["households"], ["h0", "h2"])

        graph = self.call("inspect-card-graph", {"scope": SCOPE})
        tainted = [c for c in graph["components"] if c["tainted"]]
        self.assertEqual(len(tainted), 1)
        self.assertEqual(tainted[0]["members"], ["r0", "r1", "r4", "r5"])
        self.assertEqual(set(tainted[0]["households"]), {"h0", "h2"})

        plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 250})
        self.assertEqual({e["reader"] for e in plan["excluded"]},
                         {"r0", "r1", "r4", "r5"})
        sample = self.call("sample-card-readers", {"scope": SCOPE, "at": 250})
        self.assertEqual({item["reader"] for item in sample["items"]}, {"r2", "r3"})

    def test_records_are_idempotent_and_clash_on_reuse(self):
        self.build_household_scenario()
        payload = {"scope": SCOPE, "at": 220, "venue": "main",
                   "from": "r1", "to": "r0", "variant": "qr", "share_id": "share-1"}
        first = self.call("record-card-pass", payload)
        second = self.call("record-card-pass", payload)
        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        with self.assertRaises(ServiceError) as raised:
            self.call("record-card-pass", {**payload, "variant": "text"})
        self.assertEqual(raised.exception.code, "record_clash")

        companion = {"scope": SCOPE, "at": 240, "link_id": "link-1",
                     "members": ["r2", "r3"]}
        self.assertFalse(self.call("record-companions", companion)["reused"])
        self.assertTrue(self.call("record-companions", companion)["reused"])

    def test_uncontaminated_companion_chain_stays_in_sample(self):
        self.build_household_scenario()
        # Companion links alone (no cross-variant card viewing) do not exclude.
        self.call("record-companions", {"scope": SCOPE, "at": 240,
                                        "members": ["r0", "r2", "r4"]})
        plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 250})
        self.assertEqual(plan["excluded_count"], 0)
        self.assertEqual(plan["sample_count"], 6)


class SeatingAndGateTests(CardTrialSetup, unittest.TestCase):
    def twenty_four(self, main=24, backup=8):
        self.configure_venues(venues=(("main", "original", main), ("backup", "backup", backup)))
        self.publish_title(at=10)
        readers = self.register_cohort(24)
        self.arrive(readers)
        self.issue_all(readers)
        return readers

    def test_readback_reports_layout_sample_and_backup_seats(self):
        self.twenty_four()
        plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 300})
        self.assertEqual(plan["backup_seats"], 8)
        self.assertEqual(plan["original_seats"], 24)
        self.assertEqual(plan["arrived"], 24)
        self.assertEqual(plan["sample_count"], 24)
        self.assertEqual(plan["retained"], 24)
        self.assertEqual(plan["seats_used"], 24)
        self.assertEqual(plan["layout"]["backup_seats"], 8)
        self.assertTrue(plan["can_open"])
        self.assertEqual(plan["gate"]["required"], 12)

    def test_every_retained_reader_occupies_exactly_one_seat(self):
        self.twenty_four(main=16, backup=8)
        plan = self.call("plan-card-session", {"scope": SCOPE, "at": 300})
        venues = plan["venues"]
        assignments = [(v["venue"], a["seat"], a["reader"]) for v in venues for a in v["assignments"]]
        # No seat double-booked, no over-capacity, one seat per reader.
        seats = [(venue, seat) for venue, seat, _ in assignments]
        self.assertEqual(len(seats), len(set(seats)))
        self.assertEqual(len({reader for _, _, reader in assignments}), plan["retained"])
        for venue in venues:
            self.assertLessEqual(venue["occupied"], venue["seats"])
            self.assertEqual(venue["occupied"], len(venue["assignments"]))
        self.assertEqual(plan["retained"], plan["seats_used"])
        self.assertEqual(plan["retained"], sum(v["occupied"] for v in venues))

    def test_adding_or_saving_one_seat_changes_retained_by_exactly_one(self):
        self.twenty_four(main=16, backup=0)
        observed = []
        for backup_seats in (0, 4, 8):
            self.call("configure-card-trial", {"scope": SCOPE,
                      "venues": [{"venue": "main", "kind": "original", "seats": 16},
                                 {"venue": "backup", "kind": "backup", "seats": backup_seats}]})
            plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 310 + backup_seats})
            observed.append((backup_seats, plan["retained"], plan["layout"]["backup_occupied"]))
        self.assertEqual(observed, [(0, 16, 0), (4, 20, 4), (8, 24, 8)])
        # Reverse direction: saving a seat really does leave one fewer person.
        self.call("configure-card-trial", {"scope": SCOPE,
                  "venues": [{"venue": "main", "kind": "original", "seats": 16},
                             {"venue": "backup", "kind": "backup", "seats": 7}]})
        plan = self.call("venue-readback", {"scope": SCOPE, "at": 330})
        self.assertEqual(plan["retained"], 23)
        self.assertEqual(plan["seats_used"], 23)

    def test_half_retention_gate_opens_only_when_half_can_stay(self):
        self.twenty_four(main=6, backup=0)
        plan = self.call("read-card-layout", {"scope": SCOPE, "at": 300})
        self.assertFalse(plan["can_open"])
        self.assertEqual(plan["gate"]["required"], 12)
        with self.assertRaises(ServiceError) as raised:
            self.call("open-card-session", {"scope": SCOPE, "at": 301})
        self.assertEqual(raised.exception.code, "half_retention_gate")
        # A rejected opening leaves the session unopened.
        self.assertEqual(self.call("read-venue-layout", {"scope": SCOPE, "at": 302})["status"],
                         "planned")

        # More seats -> the half gate passes and the session opens once.
        self.call("configure-card-venues", {"scope": SCOPE,
                  "venues": [{"venue": "main", "kind": "original", "seats": 12},
                             {"venue": "backup", "kind": "backup", "seats": 0}]})
        opened = self.call("start-card-session", {"scope": SCOPE, "at": 310})
        self.assertTrue(opened["opened"])
        self.assertFalse(opened["already_open"])
        self.assertEqual(opened["status"], "open")
        again = self.call("open-reading-session", {"scope": SCOPE, "at": 311})
        self.assertTrue(again["already_open"])

    def test_contamination_can_block_the_half_gate_even_with_seats(self):
        # 24 arrivals; one merged tainted component of 13 people leaves only 11
        # eligible -> below the 12 half threshold regardless of seat count.
        self.configure_venues(venues=(("main", "original", 24), ("backup", "backup", 24)))
        self.publish_title(at=10)
        readers = self.register_cohort(24)
        families = [f"h{i // 2}" for i in range(24)]  # 12 households of two
        # Pin the cross-view trigger pair so the test does not depend on the
        # hash split: r00 holds text, r01 holds qr.
        roster = []
        for i, (reader, family) in enumerate(zip(readers, families)):
            item = {"reader": reader, "family": family}
            if i == 0:
                item["arm"] = "text"
            elif i == 1:
                item["arm"] = "qr"
            roster.append(item)
        self.call("register-card-readers", {"scope": SCOPE, "readers": roster})
        self.arrive(readers)
        self.issue_all(readers)
        # Cross-view between r00 (text by hash?) — force via explicit pass
        # variants so the trigger is independent of hash arms.
        self.call("record-card-pass", {"scope": SCOPE, "at": 220, "venue": "main",
                                       "from": "r00", "to": "r01", "variant": "qr"})
        # Link the first seven households into one late-connected 拨.
        members = [{"reader": f"r{i:02d}", "family": f"h{i // 2}"} for i in range(0, 14)]
        self.call("record-companions", {"scope": SCOPE, "at": 240, "link_id": "big-late-party",
                                        "members": members})
        plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 250})
        self.assertEqual(plan["excluded_count"], 14)
        self.assertEqual(plan["eligible"], 10)
        self.assertEqual(plan["retained"], 10)
        self.assertFalse(plan["can_open"])
        with self.assertRaises(ServiceError) as raised:
            self.call("open-card-session", {"scope": SCOPE, "at": 251})
        self.assertEqual(raised.exception.code, "half_retention_gate")

    def test_sampling_uses_actual_arrival_readback(self):
        self.configure_venues(venues=(("main", "original", 24),))
        self.publish_title(at=10)
        readers = self.register_cohort(24)
        # Only 20 actually arrive; four registered readers are absent.
        self.arrive(readers[:20])
        self.issue_all(readers[:20])
        self.call("record-arrivals", {"scope": SCOPE, "arrivals": [
            {"reader": r, "at": 190, "arrived": False} for r in readers[20:]]})
        plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 300})
        self.assertEqual(plan["arrived"], 20)
        self.assertEqual(sorted(plan["not_arrived"]), readers[20:])
        self.assertEqual(plan["sample_count"], 20)
        self.assertEqual(plan["gate"]["required"], 10)
        self.assertTrue(plan["can_open"])

    def test_contaminated_reader_excluded_after_moving_to_backup(self):
        self.configure_venues(venues=(("main", "original", 2), ("backup", "backup", 20)))
        self.publish_title(at=10)
        self.register_cohort(4, prefix="m", families=["h0", "h0", "h1", "h1"],
                              arms=["text", "qr", "text", "qr"])
        readers = ["m00", "m01", "m02", "m03"]
        self.arrive(readers, venue="main")
        self.issue_all(readers)
        self.call("record-card-pass", {"scope": SCOPE, "at": 220, "venue": "main",
                                       "from": "m01", "to": "m00"})
        # Move the tainted household to the backup venue to preserve the sample
        # capacity argument; exclusion must follow the person.
        self.call("move-card-reader", {"scope": SCOPE, "reader": "m00", "venue": "backup", "at": 230})
        self.call("assign-card-venue", {"scope": SCOPE, "reader": "m01", "venue": "backup", "at": 231})
        plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 240})
        excluded = {e["reader"]: e["venue"] for e in plan["excluded"]}
        self.assertEqual(excluded["m00"], "backup")
        self.assertEqual(excluded["m01"], "backup")
        sample = self.call("read-card-sample", {"scope": SCOPE, "at": 240})
        sampled = {item["reader"]: item["venue"] for item in sample["items"]}
        self.assertNotIn("m00", sampled)
        self.assertNotIn("m01", sampled)
        self.assertEqual(set(sampled), {"m02", "m03"})
        for item in sample["items"]:
            self.assertNotEqual(item["reader"], "m00")


class ConcurrencyPerformanceTests(CardTrialSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.configure_venues(venues=(("main", "original", 24), ("backup", "backup", 8)))
        self.publish_title("并发前的标题", at=1)

    @staticmethod
    def p95_ms(latencies_ms):
        ordered = sorted(latencies_ms)
        index = math.ceil(0.95 * len(ordered)) - 1
        return ordered[index]

    def test_24_readers_four_lanes_p95_under_120ms_direct(self):
        readers = [f"p{i:02d}" for i in range(24)]
        self.register_cohort(24, prefix="p")
        self.arrive(readers, at=100)
        latencies = []
        lock = threading.Lock()
        title_error = []

        def issue(i):
            started = time.perf_counter()
            out = self.app.dispatch("issue-reading-card", {
                "scope": SCOPE, "reader": readers[i], "at": 200 + i,
                "route": f"lane-{i % 4 + 1}"})[0]
            elapsed = (time.perf_counter() - started) * 1000
            with lock:
                latencies.append(elapsed)
            return out

        def change_title():
            time.sleep(0.002)  # land inside the concurrent issue window
            try:
                self.call("publish-card-title",
                          {"scope": SCOPE, "title": "换标题期间照常接待", "at": 210})
            except Exception as exc:  # pragma: no cover - surfaced below
                title_error.append(exc)

        changer = threading.Thread(target=change_title)
        changer.start()
        with ThreadPoolExecutor(max_workers=4) as pool:
            issued = list(pool.map(issue, range(24)))
        changer.join()
        self.assertEqual(title_error, [])
        self.assertEqual(len(issued), 24)
        p95 = self.p95_ms(latencies)
        self.assertLessEqual(p95, 120, f"direct p95 {p95:.1f}ms exceeded 120ms")

        # The title swap happened during issuance and every reader kept its arm.
        arms = {row["reader"]: row["arm"] for row in issued}
        for i, reader in enumerate(readers):
            again = self.call("issue-reading-card",
                              {"scope": SCOPE, "reader": reader, "at": 300 + i})
            self.assertEqual(again["arm"], arms[reader])
            self.assertEqual(again["title_revision"], 2)

    def test_24_http_readers_four_lanes_p95_under_120ms(self):
        api = ApiServer(("127.0.0.1", 0), self.app)
        server_thread = threading.Thread(target=api.serve_forever,
                                         kwargs={"poll_interval": 0.01}, daemon=True)
        server_thread.start()
        port = api.server_address[1]

        readers = [f"h{i:02d}" for i in range(24)]
        self.call("register-card-readers",
                  {"scope": SCOPE, "readers": [{"reader": r} for r in readers]})
        self.call("record-arrivals", {"scope": SCOPE, "arrivals": [
            {"reader": r, "at": 400 + i} for i, r in enumerate(readers)]})

        latencies = []

        def http_issue(i):
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                body = json.dumps({"scope": SCOPE, "reader": readers[i], "at": 500 + i,
                                   "route": f"lane-{i % 4 + 1}"})
                started = time.perf_counter()
                conn.request("POST", "/v1/actions/issue-reading-card", body,
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                payload = json.loads(response.read())
                elapsed = (time.perf_counter() - started) * 1000
                self.assertEqual(response.status, 200, payload)
                self.assertFalse(payload["replayed"])
                latencies.append(elapsed)
            finally:
                conn.close()

        def change_title():
            time.sleep(0.002)
            self.call("publish-card-title",
                      {"scope": SCOPE, "title": "HTTP 并发换标题", "at": 510})

        changer = threading.Thread(target=change_title)
        changer.start()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(http_issue, range(24)))
        changer.join()
        self.assertEqual(len(latencies), 24)
        p95 = self.p95_ms(latencies)
        self.assertLessEqual(p95, 120, f"HTTP p95 {p95:.1f}ms exceeded 120ms")
        plan = self.call("read-venue-layout", {"scope": SCOPE, "at": 600})
        self.assertEqual(plan["arrived"], 24)
        self.assertEqual(plan["sample_count"], 24)
        api.shutdown()
        server_thread.join(timeout=2)
        api.server_close()


class CliAndDiscoveryTests(CardTrialSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def test_actions_are_discoverable_and_cli_invokes_them(self):
        self.assertIn("issue-reading-card", workflow.ACTIONS)
        self.assertIn("read-venue-layout", workflow.ACTIONS)
        self.assertIn("open-card-session", workflow.ACTIONS)
        completed = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.database), "actions"],
            check=True, capture_output=True, text=True,
            env={**__import__("os").environ, "PYTHONPATH": str(Path(__file__).parents[1])})
        listed = json.loads(completed.stdout)["actions"]
        for name in ("configure-card-trial", "publish-card-title", "record-companions",
                     "record-card-pass", "issue-reading-card", "read-venue-layout",
                     "open-card-session", "read-card-sample"):
            self.assertIn(name, listed)

    def test_cli_end_to_end_readback(self):
        self.call("configure-card-trial", {"scope": SCOPE, "venues": [
            {"venue": "main", "kind": "original", "seats": 24},
            {"venue": "backup", "kind": "backup", "seats": 4}]})
        completed = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.database),
             "read-venue-layout", "--json", json.dumps({"scope": SCOPE, "at": 1})],
            check=True, capture_output=True, text=True,
            env={**__import__("os").environ, "PYTHONPATH": str(Path(__file__).parents[1])})
        payload = json.loads(completed.stdout)["result"]
        self.assertEqual(payload["backup_seats"], 4)
        self.assertEqual(payload["arrived"], 0)
        self.assertEqual(payload["gate"]["required"], 0)


class PurePlannerTests(unittest.TestCase):
    def test_union_find_transitive_merge(self):
        uf = card_trial.UnionFind(["a", "b", "c", "d"])
        uf.union("a", "b")
        uf.union("c", "d")
        uf.union("b", "c")  # late record merges the two parties
        groups = uf.groups()
        merged = next(members for members in groups.values() if "a" in members)
        self.assertEqual(set(merged), {"a", "b", "c", "d"})

    def test_allocate_seats_is_conservative_and_deterministic(self):
        candidates = [{"reader": f"r{i}", "at": i, "venue": "main"} for i in range(10)]
        venues = [{"venue": "main", "kind": "original", "seats": 6},
                  {"venue": "backup", "kind": "backup", "seats": 3}]
        first = card_trial.allocate_seats(candidates, venues)
        second = card_trial.allocate_seats(candidates, venues)
        self.assertEqual(first, second)
        assignments, occupied, unassigned = first
        self.assertEqual(sum(occupied.values()), 9)
        self.assertEqual(occupied, {"main": 6, "backup": 3})
        self.assertEqual(unassigned, ["r9"])
        # Priority order fills the original hall first.
        backup_readers = {reader for reader, placement in assignments.items()
                          if placement["venue"] == "backup"}
        self.assertEqual(backup_readers, {"r6", "r7", "r8"})

    def test_gate_uses_ceiling_half(self):
        self.assertFalse(card_trial.retention_gate(24, 11, 5000)["can_open"])
        self.assertTrue(card_trial.retention_gate(24, 12, 5000)["can_open"])
        self.assertEqual(card_trial.retention_gate(21, 10, 5000)["required"], 11)


class CardTrialScenarioTests(unittest.TestCase):
    def test_documented_card_trial_scenario_passes(self):
        from service.scenario import load_steps, play
        from tests import FIXTURE_DIRECTORY

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "scenario.sqlite3",
                          workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        steps = load_steps(FIXTURE_DIRECTORY / "card-trial.json")
        result = play(app, steps)
        self.assertEqual(result["passed"], len(steps))
        self.assertEqual(len(steps), 26)


if __name__ == "__main__":
    unittest.main()
