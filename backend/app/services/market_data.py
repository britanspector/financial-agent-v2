import json
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from app.core.config import settings

_SNAPSHOT_MAX_ROWS = 50
_SNAPSHOT_MAX_BYTES = 16 * 1024


def _compact_date(value: str) -> str:
    if len(value) == 8 and value.isascii() and value.isdigit():
        return datetime.strptime(value, "%Y%m%d").strftime("%Y%m%d")
    return date.fromisoformat(value).strftime("%Y%m%d")


def _eligible_rows(
    body: dict[str, Any], date_field: str, through: str,
) -> tuple[list[str], list[tuple[str, list[Any]]]]:
    data = body.get("data") or {}
    fields = data.get("fields") or []
    rows = []
    if date_field in fields:
        index = fields.index(date_field)
        for row in data.get("items") or []:
            if not isinstance(row, list) or len(row) != len(fields) or not isinstance(row[index], str):
                continue
            try:
                session = _compact_date(row[index])
            except ValueError:
                continue
            if session <= through:
                rows.append((session, row))
    return fields, rows


def _daily_result(fields: list[str], items: list[list[Any]]) -> dict[str, Any]:
    return {"code": 0, "data": {"fields": fields, "items": items}}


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

    async def get_market_snapshot(
        self, ts_code: str | None = None, as_of_date: str | None = None,
    ) -> dict[str, Any]:
        through = _compact_date(as_of_date or date.today().isoformat())
        if ts_code:
            body = await self._call("daily", {"ts_code": ts_code, "end_date": through})
            fields, rows = _eligible_rows(body, "trade_date", through)
        else:
            body = await self._call("daily", {"trade_date": through})
            fields, rows = _eligible_rows(body, "trade_date", through)
            if not rows:
                anchor = date.fromisoformat(through)
                calendar = await self._call("trade_cal", {
                    "exchange": "SSE", "is_open": "1",
                    "start_date": (anchor - timedelta(days=366)).strftime("%Y%m%d"),
                    "end_date": (anchor - timedelta(days=1)).strftime("%Y%m%d"),
                })
                calendar_fields, sessions = _eligible_rows(calendar, "cal_date", through)
                open_index = calendar_fields.index("is_open") if "is_open" in calendar_fields else None
                previous = max(
                    (day for day, row in sessions if day < through and
                     (open_index is None or row[open_index] in (1, "1"))),
                    default=None,
                )
                if previous:
                    body = await self._call("daily", {"trade_date": previous})
                    fields, rows = _eligible_rows(body, "trade_date", previous)

        latest = max((day for day, _ in rows), default=None)
        items = [row for day, row in rows if day == latest]
        if ts_code:
            return _daily_result(fields, items)

        code_index = fields.index("ts_code") if "ts_code" in fields else None
        items.sort(key=lambda row: (
            str(row[code_index]) if code_index is not None else "", json.dumps(row, sort_keys=True),
        ))
        result = _daily_result(fields, items[:_SNAPSHOT_MAX_ROWS])
        result.update(trade_date=latest, total_available=len(items), returned_count=0, truncated=False)
        returned = result["data"]["items"]
        while True:
            result.update(returned_count=len(returned), truncated=len(returned) < len(items))
            if len(json.dumps(result).encode("utf-8")) <= _SNAPSHOT_MAX_BYTES:
                return result
            if returned:
                returned.pop()
            else:
                result["data"]["fields"] = []

    async def get_market_history(
        self, ts_code: str, start_date: str | None = None, end_date: str | None = None,
        as_of_date: str | None = None,
    ) -> dict[str, Any]:
        through = _compact_date(as_of_date or date.today().isoformat())
        end = min(_compact_date(end_date), through) if end_date else through
        start = _compact_date(start_date) if start_date else None
        if start and start > end:
            return _daily_result([], [])
        params = {"ts_code": ts_code, "end_date": end}
        if start:
            params["start_date"] = start
        fields, rows = _eligible_rows(await self._call("daily", params), "trade_date", end)
        return _daily_result(fields, [row for day, row in rows if not start or day >= start])
