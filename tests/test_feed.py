import pytest
from fastapi.testclient import TestClient

from app.db.session import connection
from app.main import app
from app.services.ingestion import upsert_jobs
from app.sources.normalise import normalise


@pytest.fixture
def client(conn, raw):
    records = [normalise(raw | {"id": str(n), "title": f"Python Developer {n}", "description": f"Django role {n}"})
               for n in range(5)]
    records.append(normalise(raw | {"id": "demo-1", "title": "Demo"}) | {"source": "demo"})
    upsert_jobs(conn, records)
    app.dependency_overrides[connection] = lambda: conn
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


def test_feed_includes_descriptions_and_skills_but_not_demo(client):
    body = client.get("/feed/jobs").json()
    assert len(body["items"]) == 5
    assert body["has_more"] is False
    item = body["items"][0]
    assert item["description"].startswith("Django role")
    assert item["skills"] == ["Django", "Python"]
    assert "raw_payload" not in item
    assert all(i["title"] != "Demo" for i in body["items"])


def test_feed_pages_with_cursor_without_gaps_or_repeats(client):
    seen, params = [], {"limit": 2}
    while True:
        body = client.get("/feed/jobs", params=params).json()
        seen += [item["id"] for item in body["items"]]
        if not body["has_more"]:
            break
        params = {"limit": 2, "since": body["next_cursor"]["since"], "after_id": body["next_cursor"]["after_id"]}
    assert len(seen) == len(set(seen)) == 5


def test_feed_after_latest_cursor_is_empty(client):
    body = client.get("/feed/jobs?limit=500").json()
    cursor = body["next_cursor"]
    after = client.get("/feed/jobs", params={"since": cursor["since"], "after_id": cursor["after_id"]}).json()
    assert after == {"items": [], "has_more": False, "next_cursor": None}


class FakeAdzuna:
    def __init__(self, results=None, error=None):
        self.results, self.error, self.calls = results or [], error, []

    def title_search(self, title, location):
        self.calls.append((title, location))
        if self.error:
            raise self.error
        return self.results


def job_id(client, title="Python Developer 1"):
    return next(i["id"] for i in client.get("/feed/jobs").json()["items"] if i["title"] == title)


def check(client, adzuna, job):
    from app.api.feed import adzuna_client
    app.dependency_overrides[adzuna_client] = lambda: adzuna
    return client.get(f"/feed/jobs/{job}/open").json()


def test_open_when_adzuna_still_lists_the_advert(client):
    adzuna = FakeAdzuna([{"id": "9"}, {"id": 1}])            # Adzuna ids may arrive as numbers
    body = check(client, adzuna, job_id(client))
    assert body["open"] is True and adzuna.calls == [("Python Developer 1", "Melbourne")]


def test_closed_when_a_short_result_list_lacks_the_advert(client):
    assert check(client, FakeAdzuna([{"id": "9"}]), job_id(client))["open"] is False


def test_unknown_when_a_full_page_lacks_the_advert(client):
    body = check(client, FakeAdzuna([{"id": str(n)} for n in range(100, 150)]), job_id(client))
    assert body["open"] is None and "too many" in body["reason"]


def test_unknown_when_adzuna_fails_or_is_not_configured(client):
    from app.services.quota import QuotaExceeded
    from app.sources.adzuna import AdzunaError
    for adzuna in (FakeAdzuna(error=AdzunaError("rate_limited", 429)), FakeAdzuna(error=QuotaExceeded("day")), None):
        assert check(client, adzuna, job_id(client))["open"] is None


def test_open_check_404s_for_unknown_jobs(client):
    from app.api.feed import adzuna_client
    app.dependency_overrides[adzuna_client] = lambda: FakeAdzuna()
    assert client.get("/feed/jobs/00000000-0000-0000-0000-000000000000/open").status_code == 404
