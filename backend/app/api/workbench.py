import asyncio
from time import perf_counter

from fastapi import APIRouter, Depends, Request
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import current_user
from app.db.models import FIN_MODELS, AppUser, ApprovalRequest, ChatSession, EvalRun, RiskAlertTicket
from app.db.session import get_session, session_factory_from
from app.schemas import SessionOut
from app.services.policy_service import policy_values

router = APIRouter(prefix="/api/workbench", tags=["workbench"])


@router.get("/bootstrap")
async def bootstrap(
    request: Request, user: AppUser = Depends(current_user), session: AsyncSession = Depends(get_session),
):
    started = perf_counter()
    user_id, role, allowed_clients = user.id, user.role, list(user.allowed_client_ids or [])
    global_access = role in {"compliance", "admin"}
    factory = session_factory_from(session)
    await session.close()
    policy_service = request.app.state.policy_service
    timings: dict[str, float] = {}

    async def sessions(db: AsyncSession):
        query = select(ChatSession).where(ChatSession.user_id == user_id).order_by(
            ChatSession.updated_at.desc(), ChatSession.id.desc(),
        )
        return [SessionOut.model_validate(row) for row in (await db.scalars(query)).all()]

    async def approvals(db: AsyncSession):
        filters = [ApprovalRequest.status == "pending"]
        if not global_access:
            filters.append(ApprovalRequest.requester_id == user_id)
        count = await db.scalar(select(func.count()).select_from(ApprovalRequest).where(*filters))
        query = select(
            ApprovalRequest.id, ApprovalRequest.requester_id, ApprovalRequest.client_id,
            ApprovalRequest.status, ApprovalRequest.scope, ApprovalRequest.summary, ApprovalRequest.created_at,
        ).where(*filters).order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc()).limit(5)
        return count, [dict(row) for row in (await db.execute(query)).mappings()]

    async def policies(db: AsyncSession):
        items = await policy_service.get_all(db)
        return {"items": items, "values": policy_values(items)}

    async def risk_summary(db: AsyncSession):
        values = await policy_service.get_map(db)
        threshold = values["margin_warning_ratio"]
        conc_threshold = values["concentration_warning_weight"]
        tickets = select(func.count()).select_from(RiskAlertTicket).where(RiskAlertTicket.status == "open")
        if not global_access:
            tickets = tickets.where(RiskAlertTicket.client_id.in_(allowed_clients))
        open_count = await db.scalar(tickets)

        async def _compute_portfolio_alerts() -> dict[str, int]:
            margin = FIN_MODELS["margin_daily"]
            client_query = select(margin.user_id).where(margin.user_id.is_not(None)).distinct()
            if not global_access:
                client_query = client_query.where(margin.user_id.in_(allowed_clients))
            candidates = client_query.subquery()
            latest_ratio = (
                select(margin.maintenance_margin_ratio)
                .where(margin.user_id == candidates.c.user_id, margin.trade_date.is_not(None))
                .order_by(margin.trade_date.desc(), margin.id.desc())
                .limit(1).correlate(candidates).scalar_subquery()
            )
            below = int(await db.scalar(select(func.count()).select_from(candidates).where(latest_ratio < threshold)) or 0)
            position = FIN_MODELS["stock_position"]
            latest_positions = (
                select(position.user_id, func.max(position.snapshot_date).label("snapshot_date"))
                .where(position.user_id.is_not(None), position.snapshot_date.is_not(None))
                .group_by(position.user_id)
            )
            if not global_access:
                latest_positions = latest_positions.where(position.user_id.in_(allowed_clients))
            latest = latest_positions.subquery()
            high_conc = int(
                await db.scalar(
                    select(func.count(position.user_id.distinct()))
                    .join(latest, and_(position.user_id == latest.c.user_id, position.snapshot_date == latest.c.snapshot_date))
                    .where(position.weight >= conc_threshold)
                )
                or 0
            )
            return {"below_warning": below, "high_concentration": high_conc}

        client_cache = getattr(request.app.state, "client_cache", None)
        if client_cache is not None and not isinstance(db.get_bind(), type(None)) and db.get_bind().dialect.name == "postgresql":
            scope_key = "global" if global_access else f"user:{user_id}:{len(allowed_clients)}"
            cache_key = f"workbench:risk_agg:{scope_key}:{threshold:g}:{conc_threshold:g}"
            agg, _ = await client_cache.get_or_load(
                cache_key,
                _compute_portfolio_alerts,
                ttl_seconds=int(values.get("client_cache_ttl_seconds", 60)),
                null_ttl_seconds=15,
            )
        else:
            agg = await _compute_portfolio_alerts()
        return {
            "open_risk_alert_tickets_count": open_count,
            "clients_below_margin_warning_count": agg["below_warning"],
            "margin_warning_ratio": threshold,
            "high_concentration_clients": agg["high_concentration"],
        }

    async def eval_summary(db: AsyncSession):
        if role != "admin":
            return []
        query = select(
            EvalRun.id, EvalRun.name, EvalRun.status, EvalRun.total_cases,
            EvalRun.completed_cases, EvalRun.overall_pass_rate, EvalRun.created_at,
        ).order_by(EvalRun.created_at.desc(), EvalRun.id.desc()).limit(3)
        return [dict(row) for row in (await db.execute(query)).mappings()]

    async def timed(loader):
        stage_started = perf_counter()
        async with factory() as db:
            result = await loader(db)
        timings[f"{loader.__name__}_ms"] = (perf_counter() - stage_started) * 1000
        return result

    recent, (pending_count, pending), config, risk, evaluations = await asyncio.gather(
        *(timed(loader) for loader in (sessions, approvals, policies, risk_summary, eval_summary)),
    )
    return {
        "sessions": recent,
        "pending_approvals_count": pending_count,
        "pending_approvals": pending,
        "policies": config,
        "risk_summary": risk,
        "eval_summary": evaluations,
        "runtime_stats": {
            "coordination_backend": request.app.state.coordination.backend_kind,
            "cache": request.app.state.client_cache.stats(),
        },
        "stage_timings_ms": {
            **timings, "total_ms": (perf_counter() - started) * 1000,
            "sum_of_stages_ms": sum(timings.values()),
        },
    }
