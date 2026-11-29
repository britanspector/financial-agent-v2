import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.security import hash_password
from app.db.models import AppUser, Base
from app.db.session import get_session
from app.main import app


class StubGraph:
    async def run(self, message, *, session_id, user, session, retrieval_mode, thread_id, token_callback=None, event_callback=None):
        if event_callback:
            await event_callback("node_start", "writer", {})
        if token_callback:
            await token_callback("hello ")
            await token_callback("[E1]")
        if event_callback:
            await event_callback("node_end", "writer", {})
        return {
            "answer": "hello [E1]",
            "evidence_map": {"E1": {"kind": "tool_result", "content": {"ok": True}}},
            "trace": [{"node": "writer"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "cached_tokens": 0, "latency_ms": 3},
            "guard_flags": [],
        }


@pytest.fixture
async def chat_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add(AppUser(
            username="advisor1",
            password_hash=hash_password("Advisor123!"),
            role="advisor",
            allowed_client_ids=["syn-user-0001"],
        ))
        await session.commit()

    async def override_session():
        async with factory() as session:
            yield session

    previous = app.state.agent_graph
    app.state.agent_graph = StubGraph()
    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post("/api/auth/login", json={"username": "advisor1", "password": "Advisor123!"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        yield client, headers
    app.state.agent_graph = previous
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_json_chat_and_message_persistence(chat_client):
    client, headers = chat_client
    response = await client.post("/api/chat", json={"message": "hello", "retrieval_mode": "bm25"}, headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == "hello [E1]"
    assert body["evidence"]["E1"]["kind"] == "tool_result"

    messages = await client.get(f"/api/sessions/{body['session_id']}/messages", headers=headers)
    assert [item["role"] for item in messages.json()] == ["user", "assistant"]
    assert messages.json()[1]["metadata_json"]["usage"]["prompt_tokens"] == 1


@pytest.mark.asyncio
async def test_stream_chat_emits_sse_and_persists(chat_client):
    client, headers = chat_client
    response = await client.post("/api/chat/stream", json={"message": "stream this", "retrieval_mode": "bm25"}, headers=headers)
    assert response.status_code == 200
    text = response.text
    for event in ["session_info", "node_start", "node_end", "token", "evidence", "done"]:
        assert f"event: {event}" in text

    sessions = (await client.get("/api/sessions", headers=headers)).json()
    session_id = sessions[0]["id"]
    messages = (await client.get(f"/api/sessions/{session_id}/messages", headers=headers)).json()
    assert messages[-1]["content"] == "hello [E1]"
