from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import audit, auth, clients, knowledge, sessions

app = FastAPI(title="Financial Agent V2")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
app.include_router(auth.router); app.include_router(clients.router); app.include_router(knowledge.router); app.include_router(sessions.router); app.include_router(audit.router)

@app.get("/api/health")
async def health():
    return {"status": "ok"}
