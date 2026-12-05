import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { MessageContent } from "@/components/MessageContent";

it("resolves references across blocks and preserves Setext headings in finalized messages", () => {
  const content = `Research Notes
==============

Read the [report][source].

[source]: https://example.org/report`;
  const html = renderToStaticMarkup(<MessageContent content={content} />);
  expect(html).toContain("<h1>Research Notes</h1>");
  expect(html).toContain('href="https://example.org/report"');
  expect(html).toContain(">report</a>");
});
