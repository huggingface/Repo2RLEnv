import { defineConfig } from 'fumadocs-mdx/config';
import { remarkMdxFiles, remarkMdxMermaid } from 'fumadocs-core/mdx-plugins';
import { remarkAlerts } from './lib/remark-alerts';
import rehypeRaw from 'rehype-raw';

// MDX node types rehype-raw must leave alone (they come from remark plugins
// such as the Mermaid transform, even in plain .md files).
const mdxNodes = [
  'mdxjsEsm',
  'mdxFlowExpression',
  'mdxJsxFlowElement',
  'mdxJsxTextElement',
  'mdxTextExpression',
];

export default defineConfig({
  mdxOptions: {
    // Markdown-native syntax so pages also read well on GitHub:
    // `> [!NOTE]` callouts, ```files trees and ```mermaid diagrams.
    remarkPlugins: [remarkAlerts, remarkMdxFiles, remarkMdxMermaid],
    // Legacy pages and the generated prompt reference use raw <details> blocks.
    rehypePlugins: (v) => [[rehypeRaw, { passThrough: mdxNodes }], ...v],
  },
});
