from typing import Any

import httpx

from app.core.config import settings


class MarketDataService:
    async def _call(self, api_name: str, params: dict[str, Any]) -> dict[str, Any]:
        payload = {"api_name": api_name, "token": settings.tushare_token.get_secret_value() if settings.tushare_token else "", "params": params, "fields": ""}
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(settings.tushare_base_url, json=payload)
            response.raise_for_status()
            body = response.json()
            if isinstance(body, dict) and body.get("code") not in (None, 0):
                raise RuntimeError(f"Tushare API business error (code={body.get('code')}): {body.get('msg') or 'unknown error'}")
            return body

    async def get_market_snapshot(self, ts_code: str | None = None) -> dict[str, Any]:
        return await self._call("daily", {"ts_code": ts_code} if ts_code else {})

    async def get_market_history(self, ts_code: str, start_date: str | None = None, end_date: str | None = None) -> dict[str, Any]:
        return await self._call("daily", {"ts_code": ts_code, "start_date": start_date, "end_date": end_date})
