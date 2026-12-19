import { createElement } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeRaw from "rehype-raw";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";

// Parser output is document data, never executable page HTML. Parse HTML tables
// before sanitizing so merged cells survive without allowing styles or scripts.
const previewSchema = {
  ...defaultSchema,
  tagNames: ["a", "b", "blockquote", "br", "caption", "code", "dd", "del", "div", "dl", "dt",
    "em", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "kbd", "li", "ol", "p",
    "pre", "s", "span", "strong", "sub", "sup", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul"],
  attributes: {
    ...defaultSchema.attributes,
    "*": ["id", "title", "lang", "dir"],
    a: ["href", "title"],
    img: ["alt", "title"],
    table: [],
    td: ["align", "colSpan", "rowSpan"],
    th: ["align", "colSpan", "rowSpan", "scope"],
  },
  strip: [...(defaultSchema.strip ?? []), "style", "iframe", "object", "embed", "form", "textarea",
    "select", "button", "svg", "math", "video", "audio", "picture"],
};

export function MarkdownPreview({ content }: { content: string }) {
  return createElement("div", { className: "md-preview" }, createElement(ReactMarkdown, {
    remarkPlugins: [remarkGfm],
    rehypePlugins: [rehypeRaw, [rehypeSanitize, previewSchema]],
    components: {
      table: ({ children }) => createElement("div", {
        className: "md-table-scroll", role: "region", "aria-label": "Rendered table", tabIndex: 0,
      }, createElement("table", null, children)),
      a: ({ href, title, children }) => href ? createElement("a", {
        href, title, target: "_blank", rel: "noopener noreferrer", referrerPolicy: "no-referrer",
      }, children) : createElement("span", null, children),
      // Never fetch URLs found inside a document, including same-origin URLs.
      // The original PDF/image remains available in the adjacent source panel.
      img: ({ alt }) => createElement("span", { className: "md-image-note" }, alt ? `Image: ${alt}` : "Image"),
    },
  }, content));
}
