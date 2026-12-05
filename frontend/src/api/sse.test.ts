import { describe, expect, it } from "vitest";
import { decodeEvent, parseSseLines } from "@/api/sse";

async function* chunks(values: string[]) { for (const value of values) yield value; }
async function collect(values: string[]) { const events = []; for await (const event of parseSseLines(chunks(values))) events.push(event); return events; }

describe("parseSseLines", () => {
  it("handles arbitrary chunk splitting", async () => {
    const events = await collect(["event: tok", "en\ndata: {\"del", "ta\":\"你\"}\n", "\n"]);
    expect(events).toEqual([{ event: "token", data: '{"delta":"你"}' }]);
  });

  it("handles CRLF boundaries split between chunks", async () => {
    const events = await collect(["event: session_info\r\ndata: {\"session_id\":7}\r", "\n\r", "\n"]);
    expect(events[0]).toEqual({ event: "session_info", data: '{"session_id":7}' });
  });

  it("parses multiple events and joins multiple data lines", async () => {
    const events = await collect(["event: node_start\ndata: {\"node\":\"planner\"}\n\n", "event: token\ndata: first\ndata: second\n\nevent: done\ndata: {}\n\n"]);
    expect(events.map((event) => event.event)).toEqual(["node_start", "token", "done"]);
    expect(events[1].data).toBe("first\nsecond");
  });

  it("preserves an error event", async () => {
    expect(await collect(["event: error\ndata: {\"message\":\"boom\"}\n\n"])).toEqual([{ event: "error", data: '{"message":"boom"}' }]);
  });

  it("extracts SSE id field for Last-Event-ID resumable streams", async () => {
    expect(await collect(["id: 42\nevent: token\ndata: {\"delta\":\"增量\"}\n\n"])).toEqual([
      { id: "42", event: "token", data: '{"delta":"增量"}' },
    ]);
  });

  it("decodes approval_required with message id and strict approval payload", () => {
    const event = decodeEvent({ event: "approval_required", data: JSON.stringify({
      approval_id: 12, approval_type: "privilege_escalation", summary: "跨户查询申请", client_id: "syn-user-0050",
      scope: "read:customer_context", tasks: [{ task_id: "context", tool_name: "get_customer_context", arguments: { client_id: "syn-user-0050" } }], message_id: 88,
    }) });
    expect(event).toMatchObject({ type: "approval_required", approval_id: 12, message_id: 88, client_id: "syn-user-0050" });
  });
});
