from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent.checkpointer import CheckpointerManager
from app.agent.graph import FinancialAgentGraph
from app.api import approvals, audit, auth, chat, clients, evals, knowledge, memories, sessions


@asynccontextmanager
async def lifespan(application: FastAPI):
    manager = CheckpointerManager()
    checkpointer = await manager.startup()
    application.state.checkpointer_manager = manager
    application.state.agent_graph = FinancialAgentGraph(checkpointer=checkpointer)
    try:
        yield
    finally:
        await manager.shutdown()

app = FastAPI(title="Financial Agent V2", lifespan=lifespan)
app.state.agent_graph = FinancialAgentGraph()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(auth.router)
app.include_router(clients.router)
app.include_router(knowledge.router)
app.include_router(sessions.router)
app.include_router(audit.router)
app.include_router(approvals.router)
app.include_router(memories.router)
app.include_router(evals.router)
app.include_router(chat.router)


@app.get("/api/health")
async def health():
    return {"status": "ok"}
