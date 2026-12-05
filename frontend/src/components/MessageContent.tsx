import { memo, useMemo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { citationsToMarkdown } from "@/lib/citations";
import { splitMarkdownBlocks } from "@/lib/markdownBlocks";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/stores/useChatStore";

const MarkdownBlock = memo(function MarkdownBlock({ block, messageId }: { block: string; messageId?: number }) {
  const inspectMessage = useChatStore((state) => state.inspectMessage);
  const prepared = useMemo(() => citationsToMarkdown(block), [block]);
  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      components={{
        a: ({ href, children, ...props }) => {
          const match = href?.match(/^#evidence-(E\d+)$/);
          if (match && messageId !== undefined) {
            return (
              <button
                type="button"
                onClick={() => inspectMessage(messageId, "evidence", match[1])}
                className="mx-0.5 inline-flex items-center rounded-full border border-teal-200 bg-teal-50 px-1.5 py-0.5 align-baseline text-xs font-semibold leading-none text-teal-700 transition hover:bg-teal-100"
              >
                {children}
              </button>
            );
          }
          return (
            <a href={href} target="_blank" rel="noreferrer" className="text-teal-700 underline decoration-teal-300 underline-offset-2" {...props}>
              {children}
            </a>
          );
        },
        table: ({ children, ...props }) => (
          <div className="overflow-x-auto">
            <table {...props}>{children}</table>
          </div>
        ),
      }}
    >
      {prepared}
    </ReactMarkdown>
  );
});

export const MessageContent = memo(function MessageContent({
  content,
  messageId,
  className,
  streaming = false,
}: {
  content: string;
  messageId?: number;
  className?: string;
  streaming?: boolean;
}) {
  const blocks = useMemo(() => streaming ? splitMarkdownBlocks(content) : [content], [content, streaming]);
  return (
    <div className={cn("financial-markdown", className)}>
      {blocks.map((block, index) => (
        <MarkdownBlock key={`${index}-${block.slice(0, 24)}`} block={block} messageId={messageId} />
      ))}
    </div>
  );
});
