from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent.checkpointer import CheckpointerManager
from app.agent.graph import FinancialAgentGraph
from app.api import approvals, audit, auth, chat, clients, evals, knowledge, memories, sessions
from app.core.redis_client import CoordinationStore
from app.db.session import AsyncSessionLocal
from app.eval.worker import EvalRunWorker
from app.services.approval_worker import ApprovalResumeWorker
from app.services.chat_stream_manager import ChatStreamManager


@asynccontextmanager
async def lifespan(application: FastAPI):
    manager = CheckpointerManager()
    checkpointer = await manager.startup()
    coordination = CoordinationStore()
    await coordination.startup()
    worker = ApprovalResumeWorker()
    eval_worker = EvalRunWorker()
    chat_stream_manager = ChatStreamManager()

    application.state.checkpointer_manager = manager
    application.state.agent_graph = FinancialAgentGraph(checkpointer=checkpointer)
    application.state.coordination = coordination
    application.state.approval_worker = worker
    application.state.eval_worker = eval_worker
    application.state.chat_stream_manager = chat_stream_manager
    application.state.session_factory = AsyncSessionLocal

    await worker.recover_unfinished(
        graph=application.state.agent_graph,
        coordination=coordination,
        session_factory=AsyncSessionLocal,
    )
    await eval_worker.recover_interrupted(AsyncSessionLocal, coordination)
    try:
        yield
    finally:
        await chat_stream_manager.shutdown()
        await eval_worker.shutdown()
        await worker.shutdown()
        await coordination.shutdown()
        await manager.shutdown()


app = FastAPI(title="Financial Agent V2", lifespan=lifespan)
app.state.agent_graph = FinancialAgentGraph()
app.state.coordination = CoordinationStore(redis_url="")
app.state.approval_worker = ApprovalResumeWorker()
app.state.eval_worker = EvalRunWorker()
app.state.chat_stream_manager = ChatStreamManager()
app.state.session_factory = AsyncSessionLocal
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


@app.get("/api/health/runtime")
async def health_runtime():
    coordination = getattr(app.state, "coordination", None)
    return {
        "status": "ok",
        "coordination_backend": coordination.backend_kind if coordination is not None else "memory",
    }
