import { describe, expect, it } from "vitest";
import { parseSseLines } from "@/api/sse";

async function* chunks(values: string[]) {
  for (const value of values) yield value;
}

async function collect(values: string[]) {
  const events = [];
  for await (const event of parseSseLines(chunks(values))) events.push(event);
  return events;
}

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
    const events = await collect([
      "event: node_start\ndata: {\"node\":\"planner\"}\n\n",
      "event: token\ndata: first\ndata: second\n\nevent: done\ndata: {}\n\n",
    ]);
    expect(events.map((event) => event.event)).toEqual(["node_start", "token", "done"]);
    expect(events[1].data).toBe("first\nsecond");
  });

  it("preserves an error event", async () => {
    const events = await collect(["event: error\ndata: {\"message\":\"boom\"}\n\n"]);
    expect(events).toEqual([{ event: "error", data: '{"message":"boom"}' }]);
  });
});
