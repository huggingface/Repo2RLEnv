import { defineDocs } from 'fumadocs-mdx/macro';
import { metaSchema, pageSchema } from 'fumadocs-core/source/schema';
import { z } from 'zod';

// Content lives in the repository's top-level docs/ so GitHub paths such as
// docs/pipelines/pr_runtime.md stay stable (published dataset cards link there).
export const docs = defineDocs({
  dir: '../docs',
  docs: {
    async: false,
    files: ['**/*.{md,mdx}', '!_tools/**'],
    schema: pageSchema.extend({
      // A live explainer film from hf-motion, rendered above the page body.
      film: z.string().optional(),
      // A shorter label for the sidebar when the title is a full sentence.
      navTitle: z.string().optional(),
      resultsVisual: z.enum(['economics', 'native']).optional(),
      tutorial: z
        .object({
          author: z.object({ name: z.string().min(1), url: z.string().url() }),
          published: z.string().date(),
          updated: z.string().date().optional(),
          thumbnail: z
            .object({
              src: z.string().regex(/^\/images\/tutorials\/[a-z0-9-]+\.png$/),
              alt: z.string().min(1),
              width: z.number().int().positive(),
              height: z.number().int().positive(),
            })
            .optional(),
        })
        .and(
          z.union([
            z.object({ kind: z.literal('tutorial').optional(), testedVersion: z.string().min(1) }),
            z.object({ kind: z.literal('case-study') }),
          ]),
        )
        .optional(),
    }),
    postprocess: {
      includeProcessedMarkdown: true,
    },
  },
  meta: {
    schema: metaSchema,
  },
});
