import pytest

aiosqlite = pytest.importorskip("aiosqlite")

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.models import AppUser, Base, FIN_MODELS
from app.db.session import get_session
from app.main import app


@pytest.fixture
async def api_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    async with session_factory() as session:
        session.add_all([
            AppUser(username="advisor1", password_hash="$argon2id$v=19$m=65536,t=3,p=4$placeholder$placeholder", role="advisor", allowed_client_ids=["syn-user-0001"]),
            AppUser(username="compliance1", password_hash="$argon2id$v=19$m=65536,t=3,p=4$placeholder$placeholder", role="compliance", allowed_client_ids=[]),
            AppUser(username="admin1", password_hash="$argon2id$v=19$m=65536,t=3,p=4$placeholder$placeholder", role="admin", allowed_client_ids=[]),
        ])
        await session.flush()
        from app.core.security import hash_password
        for user in (await session.execute(__import__("sqlalchemy").select(AppUser))).scalars():
            user.password_hash = hash_password({"advisor1": "Advisor123!", "compliance1": "Compliance123!", "admin1": "Admin123!"}[user.username])
        session.add_all([
            FIN_MODELS["users"](user_id="syn-user-0001", name_alias="Demo", risk_level="medium"),
            FIN_MODELS["users"](user_id="syn-user-0050", name_alias="Unassigned", risk_level="medium"),
            FIN_MODELS["margin_daily"](user_id="syn-user-0001", trade_date="2026-01-01", daily_return=0.01),
            FIN_MODELS["margin_daily"](user_id="syn-user-0001", trade_date="2026-01-02", daily_return=0.02),
            FIN_MODELS["margin_daily"](user_id="syn-user-0001", trade_date="2026-01-03", daily_return=0.03),
            FIN_MODELS["stock_position"](user_id="syn-user-0001", snapshot_date="2026-01-03", stock_code="000001", weight=0.5),
            FIN_MODELS["report_metrics"](user_id="syn-user-0001", report_date="2026-01-03", portfolio_return=0.03),
        ])
        await session.commit()

    async def override_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()
    await engine.dispose()


async def token(client, username):
    response = await client.post("/api/auth/login", data={"username": username, "password": username.replace("1", "123!").replace("advisor123!", "Advisor123!").replace("compliance123!", "Compliance123!").replace("admin123!", "Admin123!")})
    return response.json()["access_token"]


@pytest.mark.asyncio
async def test_health_auth_and_demo_accounts(api_client):
    assert (await api_client.get("/api/health")).json() == {"status": "ok"}
    login = await api_client.post("/api/auth/login", json={"username": "advisor1", "password": "Advisor123!"})
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert (await api_client.get("/api/auth/me", headers=headers)).json()["username"] == "advisor1"
    assert len((await api_client.get("/api/auth/demo-accounts")).json()) == 3


@pytest.mark.asyncio
async def test_rbac_client_matrix_and_audit(api_client):
    advisor = {"Authorization": f"Bearer {await token(api_client, 'advisor1')}"}
    compliance = {"Authorization": f"Bearer {await token(api_client, 'compliance1')}"}
    admin = {"Authorization": f"Bearer {await token(api_client, 'admin1')}"}
    assert (await api_client.get("/api/clients/syn-user-0001/context", headers=advisor)).status_code == 200
    denied = await api_client.get("/api/clients/syn-user-0050/context", headers=advisor)
    assert denied.status_code == 403 and denied.json()["detail"]["policy_decision"] == "REQUIRE_APPROVAL"
    assert (await api_client.get("/api/clients/syn-user-0050/context", headers=compliance)).status_code == 200
    assert (await api_client.get("/api/clients/syn-user-0050/context", headers=admin)).status_code == 200
    assert (await api_client.get("/api/audit-logs", headers=advisor)).status_code == 403
    audit = await api_client.get("/api/audit-logs", headers=compliance)
    assert audit.status_code == 200
    assert any(row["policy_decision"] == "REQUIRE_APPROVAL" for row in audit.json())


@pytest.mark.asyncio
async def test_client_data_filters_and_pagination(api_client):
    headers = {"Authorization": f"Bearer {await token(api_client, 'advisor1')}"}
    assert (await api_client.get("/api/clients/syn-user-0001/context", headers=headers)).json()["total"] == 1
    margin = await api_client.get("/api/clients/syn-user-0001/margin?start_date=2026-01-02&end_date=2026-01-03&limit=1&offset=0", headers=headers)
    assert margin.status_code == 200 and len(margin.json()["records"]) == 1
    assert len((await api_client.get("/api/clients/syn-user-0001/positions", headers=headers)).json()["records"]) == 1
    assert len((await api_client.get("/api/clients/syn-user-0001/analytics", headers=headers)).json()["records"]) == 1


@pytest.mark.asyncio
async def test_session_crud_isolation(api_client):
    advisor = {"Authorization": f"Bearer {await token(api_client, 'advisor1')}"}
    compliance = {"Authorization": f"Bearer {await token(api_client, 'compliance1')}"}
    created = await api_client.post("/api/sessions", json={"title": "Private"}, headers=advisor)
    session_id = created.json()["id"]
    assert len((await api_client.get("/api/sessions", headers=advisor)).json()) == 1
    assert (await api_client.get(f"/api/sessions/{session_id}", headers=compliance)).status_code == 404
    assert (await api_client.delete(f"/api/sessions/{session_id}", headers=advisor)).json() == {"deleted": True}


@pytest.mark.asyncio
async def test_knowledge_search_filter(api_client):
    headers = {"Authorization": f"Bearer {await token(api_client, 'advisor1')}"}
    response = await api_client.post("/api/knowledge/search", json={"query": "融资保证金比例", "source_type": "regulatory_knowledge"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["mode"] == "bm25"
    assert all(item["metadata"]["source_type"] == "announcement_policy" for item in response.json()["results"])
