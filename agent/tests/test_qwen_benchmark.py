import unittest

from benchmark_qwen import queue_delta, summarize


class PerformanceReportTests(unittest.TestCase):
    def test_latency_is_nearest_rank_with_failures_reported_separately(self):
        rows = [{"ready": True, "elapsed_s": i, "attempts": [{"request_sha256": "same"}]} for i in range(1, 21)]
        rows.append({"ready": False, "elapsed_s": 100, "attempts": []})
        summary = summarize(rows)
        self.assertEqual((summary["submitted"], summary["failed"], summary["p50_s"], summary["p95_s"]),
                         (21, 1, 10, 19))
        self.assertEqual(summary["distinct_initial_requests"], 1)
        self.assertIsNone(summarize(rows[-1:])["p95_s"])

    def test_scheduler_wait_requires_comparable_counters_and_matching_request_count(self):
        self.assertEqual(queue_delta((10, 2), (12, 2.005), 2)["scheduler_wait_s"], 0.005)
        for start, end in [(None, (12, 2.005)), ((10, 2), (13, 2.005)), ((10, 2), (12, 1))]:
            self.assertIsNone(queue_delta(start, end, 2)["scheduler_wait_s"])
