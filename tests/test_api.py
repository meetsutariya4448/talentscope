from app.models import Company, Posting, Skill, PostingSkill
from datetime import datetime

from app.api.postings import _row_to_dict
from decimal import Decimal
from unittest.mock import MagicMock
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql


def test_posting_response_preserves_zero_salary_bounds():
    posting = Posting(
        title="Volunteer Developer",
        source="greenhouse",
        source_id="zero-salary-test",
        currency="USD",
        salary_min=0,
        salary_max=0,
    )

    result = _row_to_dict((posting, "Community Org"))

    assert result["salary_min"] == 0.0
    assert result["salary_max"] == 0.0


def test_salary_trends_preserves_zero_averages():
    from app.api.analytics import salary_trends

    db = MagicMock()
    db.execute.return_value.all.return_value = [
        (datetime(2026, 1, 1), Decimal("0"), Decimal("0"), 1),
    ]

    result = salary_trends(role="", location="", db=db)

    assert result["trends"][0]["avg_salary_min"] == 0.0
    assert result["trends"][0]["avg_salary_max"] == 0.0


def test_salary_trends_rejects_unbounded_filters_before_querying_database():
    from app.api import analytics

    app = FastAPI()
    app.include_router(analytics.router, prefix="/analytics")
    with TestClient(app) as client:
        assert client.get(
            "/analytics/salary-trends", params={"role": "r" * 501}
        ).status_code == 422
        assert client.get(
            "/analytics/salary-trends", params={"location": "l" * 256}
        ).status_code == 422


def test_cluster_summary_preserves_zero_silhouette():
    from app.api.analytics import get_clusters

    run_at = datetime(2026, 1, 1)
    cluster = MagicMock(
        run_at=run_at,
        cluster_id=0,
        label="Uncategorized",
        size=4,
        top_skills="[]",
        silhouette=Decimal("0"),
    )
    clusters_result = MagicMock()
    clusters_result.scalars.return_value.all.return_value = [cluster]
    db = MagicMock()
    db.execute.return_value = clusters_result

    result = get_clusters(db=db)

    assert result["silhouette"] == 0.0


def test_cluster_summary_degrades_corrupt_top_skills_to_empty_list():
    from app.api.analytics import get_clusters

    run_at = datetime(2026, 1, 1)
    cluster = MagicMock(
        run_at=run_at,
        cluster_id=1,
        label="Backend",
        size=2,
        top_skills="{not-json",
        silhouette=Decimal("0.5"),
    )
    clusters_result = MagicMock()
    clusters_result.scalars.return_value.all.return_value = [cluster]
    db = MagicMock()
    db.execute.return_value = clusters_result

    result = get_clusters(db=db)

    assert result["clusters"][0]["top_skills"] == []


def test_cluster_summary_returns_latest_run_in_stable_order(db):
    from app.api.analytics import get_clusters
    from app.models import SkillCluster

    older = datetime(2026, 1, 1)
    latest = datetime(2026, 1, 2)
    db.add_all([
        SkillCluster(cluster_id=0, size=50, run_at=older),
        SkillCluster(cluster_id=2, size=10, run_at=latest),
        SkillCluster(cluster_id=1, size=10, run_at=latest),
        SkillCluster(cluster_id=0, size=5, run_at=latest),
    ])
    db.flush()

    result = get_clusters(db=db)

    assert result["run_at"] == latest.isoformat()
    assert [cluster["cluster_id"] for cluster in result["clusters"]] == [1, 2, 0]


def test_cluster_summary_rejects_non_string_skill_payloads():
    from app.api.analytics import _decode_top_skills

    assert _decode_top_skills('{"python": 3}') == []
    assert _decode_top_skills('["python", 3]') == []


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_postings_empty(client):
    resp = client.get("/postings/")
    assert resp.status_code == 200
    data = resp.json()
    assert "results" in data
    assert "total" in data


def test_postings_search(client, db):
    company = Company(name="SearchCo", slug="searchco-api")
    db.add(company)
    db.flush()

    posting = Posting(
        company_id=company.id,
        title="Python Developer",
        location="Remote",
        source="greenhouse",
        source_id="api-test-001",
        currency="USD",
        posted_at=datetime.utcnow(),
    )
    db.add(posting)
    db.commit()

    resp = client.get("/postings/?location=Remote")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] >= 1


def test_postings_location_filter_treats_wildcards_literally(client, db):
    company = Company(name="WildcardCo", slug="wildcardco-api")
    db.add(company)
    db.flush()
    db.add_all([
        Posting(
            company_id=company.id,
            title="Percent Remote Role",
            location="100% Remote",
            source="greenhouse",
            source_id="literal-percent-location",
        ),
        Posting(
            company_id=company.id,
            title="Ordinary Remote Role",
            location="Remote",
            source="greenhouse",
            source_id="ordinary-location",
        ),
    ])
    db.commit()

    resp = client.get("/postings/", params={"location": "%"})

    assert resp.status_code == 200
    assert [item["location"] for item in resp.json()["results"]] == ["100% Remote"]


def test_skill_demand_endpoint(client):
    resp = client.get("/analytics/skill-demand?window=30d")
    assert resp.status_code == 200
    data = resp.json()
    assert "skills" in data
    assert "window" in data


def test_skill_demand_rejects_unknown_window(client):
    resp = client.get("/analytics/skill-demand?window=fortnight")

    assert resp.status_code == 422


def test_salary_trends_endpoint(client):
    resp = client.get("/analytics/salary-trends")
    assert resp.status_code == 200
    data = resp.json()
    assert "trends" in data


def test_top_companies_endpoint(client):
    resp = client.get("/analytics/top-companies")
    assert resp.status_code == 200
    data = resp.json()
    assert "companies" in data


def test_analytics_rankings_use_stable_name_tiebreakers():
    from app.api.analytics import skill_demand, top_companies

    db = MagicMock()
    db.execute.return_value.all.return_value = []

    skill_demand(window="all", limit=20, db=db)
    top_companies(limit=10, db=db)

    skill_query = str(db.execute.call_args_list[0].args[0].compile(
        dialect=postgresql.dialect()
    ))
    company_query = str(db.execute.call_args_list[1].args[0].compile(
        dialect=postgresql.dialect()
    ))
    assert "count(posting_skills.posting_id) DESC, skills.name ASC" in skill_query
    assert "count(postings.id) DESC, companies.name ASC" in company_query


def test_posting_stats_derives_total_from_one_query():
    from app.api.postings import posting_stats

    db = MagicMock()
    db.execute.return_value.all.return_value = [("lever", 3), ("ashby", 2)]

    assert posting_stats(db) == {
        "total_postings": 5,
        "by_source": {"lever": 3, "ashby": 2},
    }
    assert db.execute.call_count == 1


def test_posting_stats(client):
    resp = client.get("/postings/stats")
    assert resp.status_code == 200
    data = resp.json()
    assert "total_postings" in data
