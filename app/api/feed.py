"""Private endpoints for downstream tools on the same host.

`/feed/jobs` is a feed of newly seen jobs. Unlike /jobs it includes the description
snippet, so it must stay private: the API binds to localhost, and the web app's /api
proxy does not forward /feed/* (see web/app/api/[...path]/route.ts). Consumers page
forward with the returned `next_cursor` until `has_more` is false.

`/feed/jobs/{id}/open` asks Adzuna whether an advert is still listed. It spends one
Adzuna request from the shared quota ledger, which is another reason it stays private.
"""
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
import httpx
from sqlalchemy import and_, or_, select

from app.api.routes import attach_skills
from app.config import get_settings
from app.db.session import connection, get_engine
from app.models.job import jobs
from app.services.quota import DatabaseQuota, QuotaExceeded
from app.sources.adzuna import AdzunaClient, AdzunaError

router = APIRouter(prefix="/feed", tags=["feed"])

FEED_COLUMNS = [jobs.c.id, jobs.c.title, jobs.c.company_name, jobs.c.location, jobs.c.description,
                jobs.c.salary_min, jobs.c.salary_max, jobs.c.employment_type, jobs.c.category,
                jobs.c.source, jobs.c.source_url, jobs.c.posted_at, jobs.c.first_seen_at]
SEARCH_PAGE = 50  # Adzuna results per page; a full page means the answer may be on a later one


@router.get("/jobs")
def new_jobs(since: datetime | None = Query(None, description="first_seen_at strictly after this"),
             after_id: UUID | None = Query(None, description="tie-breaker for jobs first seen at `since`"),
             limit: int = Query(100, ge=1, le=500), conn=Depends(connection)):
    query = select(*FEED_COLUMNS).where(jobs.c.source != "demo")
    if since is not None:
        if after_id is not None:
            query = query.where(or_(jobs.c.first_seen_at > since,
                                    and_(jobs.c.first_seen_at == since, jobs.c.id > after_id)))
        else:
            query = query.where(jobs.c.first_seen_at > since)
    rows = conn.execute(query.order_by(jobs.c.first_seen_at, jobs.c.id).limit(limit + 1)).mappings().all()
    items = attach_skills(conn, [dict(row) for row in rows[:limit]])
    last = items[-1] if items else None
    return {
        "items": items,
        "has_more": len(rows) > limit,
        "next_cursor": {"since": last["first_seen_at"], "after_id": last["id"]} if last else None,
    }


def adzuna_client():
    settings = get_settings()
    with httpx.Client(timeout=30) as http:
        try:
            client = AdzunaClient(settings.adzuna_app_id.get_secret_value(),
                                  settings.adzuna_app_key.get_secret_value(), DatabaseQuota(get_engine()), http)
        except AdzunaError:
            client = None
        yield client


@router.get("/jobs/{job_id}/open")
def job_open(job_id: UUID, location: str = Query("Melbourne", min_length=1, max_length=80),
             conn=Depends(connection), adzuna=Depends(adzuna_client)):
    """`open` is true if Adzuna still lists the advert, false if it doesn't, and null if we can't tell."""
    row = conn.execute(select(jobs.c.source, jobs.c.source_job_id, jobs.c.title)
                       .where(jobs.c.id == job_id)).mappings().first()
    if row is None:
        raise HTTPException(404, "job not found")

    def answer(is_open, reason=None):
        return {"job_id": job_id, "open": is_open, "reason": reason}

    if row["source"] != "adzuna":
        return answer(None, "not an Adzuna advert")
    if adzuna is None:
        return answer(None, "Adzuna is not configured")
    try:
        results = adzuna.title_search(row["title"], location)
    except (AdzunaError, QuotaExceeded):
        return answer(None, "Adzuna check unavailable")
    if any(str(result.get("id")) == row["source_job_id"] for result in results):
        return answer(True)
    if len(results) < SEARCH_PAGE:
        return answer(False, "no longer listed on Adzuna")
    return answer(None, "too many adverts share this title to tell")
