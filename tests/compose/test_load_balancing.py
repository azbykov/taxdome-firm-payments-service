"""T18 / TC-205, TC-141 through nginx: requests are spread over both instances."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from tests.compose.helpers import L, N, P, assert_both_instances_served, balances, body, now


def test_requests_reach_both_instances(http):
    since = now()
    statuses = [http.post("/bulk_payments", json=body(P, (L, "1"))).status_code for _ in range(10)]
    assert statuses == [201] * 10
    assert_both_instances_served(since, total=10)


# Requests in flight at once. Each instance has 15 pooled connections; nginx's round
# robin may put a few more on one of them, so stay well below 2 x 15: no request
# should wait for a pooled connection long enough to get 503.
IN_FLIGHT = 20


def test_hundred_parallel_requests_through_nginx(http, db):
    """TC-141: 100 x L->N "10" with 50 000 cents on L, 20 at a time: exactly 50 succeed."""
    since = now()
    with ThreadPoolExecutor(max_workers=IN_FLIGHT) as pool:
        statuses = list(pool.map(lambda _: http.post("/bulk_payments", json=body(L, (N, "10"))).status_code, range(100)))

    assert Counter(statuses) == {201: 50, 422: 50}
    assert balances(db) == {1: 5_000_000, 2: 0, 3: 250_000}
    assert db.execute("SELECT count(*) FROM payments").fetchone()[0] == 50
    assert_both_instances_served(since, total=100)
