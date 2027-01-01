import Link from 'next/link';
import { ArrowRight } from 'lucide-react';
import { Hero } from '@/components/home/hero';
import { StartingPoints } from '@/components/home/starting-points';
import { githubUrl } from '@/lib/shared';
import { TasksmithFeature } from '@/components/pipeline-catalog';
import { absoluteUrl, jsonLd, softwareJsonLd } from '@/lib/seo';
import { version } from '@/lib/version';
import type { Metadata } from 'next';

export const metadata: Metadata = {
  alternates: { canonical: absoluteUrl('/') },
  openGraph: { url: absoluteUrl('/'), images: absoluteUrl('/og/introduction/image.png') },
  twitter: { images: absoluteUrl('/og/introduction/image.png') },
};

const collection =
  'https://huggingface.co/collections/FineEnvs/repo2rlenv-verifiable-rl-environments-6aa82300d7494c050f50508d';

const steps = [
  {
    title: 'Generate',
    body: 'Look at three recent Click pull requests. Each eligible change becomes an environment.',
    cmd: [
      'repo2rlenv generate',
      '  --repo pallets/click',
      '  --pipeline pr_diff',
      '  --pipeline-opt limit=3',
      '  --out ./tasks',
    ].join(' \\\n'),
  },
  {
    title: 'Check the files',
    body: 'Check the structure and reference solution files without running any code.',
    cmd: 'repo2rlenv validate ./tasks --oracle',
  },
  {
    title: 'Inspect the evidence',
    body: 'Read the evaluation labels. Run the baseline and reference in Harbor before training.',
    cmd: 'repo2rlenv tasks list ./tasks',
  },
];

const taskTree = [
  ['task.toml', 'metadata, resources, lineage'],
  ['instruction.md', 'what the agent sees'],
  ['environment/', 'Dockerfile for the starting state'],
  ['tests/', 'private verifier → reward'],
  ['solution/', 'reference solution (the oracle)'],
];

export default function HomePage() {
  return (
    <div className="flex flex-1 flex-col">
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: jsonLd(softwareJsonLd(version)) }}
      />
      <Hero />
      <StartingPoints />

      {/* ---------- how it works ---------- */}
      <section className="border-b">
        <div className="mx-auto max-w-6xl px-5 py-12 sm:px-8 sm:py-16">
          <p className="eyebrow">Quickstart</p>
          <h2 className="mt-2 text-2xl font-semibold tracking-tight sm:text-3xl">
            Generate your first environment
          </h2>
          <p className="mt-3 text-fd-muted-foreground">
            Use Python 3.12+, Git and the GitHub CLI. Run <code>gh auth login</code> to sign in.
          </p>
          <ol className="mt-7 divide-y overflow-hidden rounded-lg border bg-fd-card">
            {steps.map(({ title, body, cmd }, i) => (
              <li key={title} className="grid items-center md:grid-cols-2">
                <div className="flex gap-4 p-5 sm:p-6">
                  <span className="mt-0.5 font-mono text-sm text-brand" aria-hidden>0{i + 1}</span>
                  <div>
                    <h3 className="font-semibold">{title}</h3>
                    <p className="mt-1.5 text-sm leading-relaxed text-fd-muted-foreground">{body}</p>
                  </div>
                </div>
                <pre className="flex h-full min-w-0 items-center bg-[#101538] px-4 py-5 font-mono text-[.81rem] leading-6 text-[#f2f5ff] sm:px-7">
                  <code className="whitespace-pre-wrap wrap-anywhere"><span className="text-[#67ffd0] select-none" aria-hidden>$ </span>{cmd}</code>
                </pre>
              </li>
            ))}
          </ol>
          <Link href="/quickstart/" className="mt-5 inline-flex items-center gap-2 text-sm font-medium text-brand hover:underline">
            Follow the quickstart <ArrowRight size={16} aria-hidden />
          </Link>
        </div>
      </section>

      <section className="border-b">
        <div className="mx-auto max-w-6xl px-5 py-12 sm:px-8 sm:py-16">
          <TasksmithFeature />
          <Link href="/tutorials/evaluate-your-codebase/" className="mt-5 inline-flex items-center gap-2 text-sm font-medium text-brand hover:underline">
            Build an evaluation suite for your codebase <ArrowRight className="size-4 shrink-0" aria-hidden />
          </Link>
        </div>
      </section>

      {/* ---------- the output ---------- */}
      <section className="border-b">
        <div className="mx-auto grid min-w-0 max-w-6xl grid-cols-1 items-center gap-12 px-5 py-12 sm:px-8 sm:py-16 lg:grid-cols-2">
          <div>
            <p className="eyebrow">Harbor task format</p>
            <h2 className="mt-2 text-2xl font-semibold tracking-tight sm:text-3xl">
              Inside an RL environment
            </h2>
            <p className="mt-4 leading-relaxed text-fd-muted-foreground">
              Every pipeline uses the Harbor task format. The agent gets a workspace and a goal.
              The verifier scores the changes after the agent finishes.
            </p>
            <Link
              href="/reference/SPEC/"
              className="mt-6 inline-flex items-center gap-1 text-sm font-medium text-brand"
            >
              Read the task spec <ArrowRight className="size-3.5" aria-hidden />
            </Link>
          </div>
          <div className="min-w-0 rounded-xl border bg-fd-card p-5 font-mono text-sm">
            <div className="text-fd-muted-foreground">pallets__click-&lt;pr&gt;/</div>
            <ul className="mt-2 space-y-2">
              {taskTree.map(([name, note]) => (
                <li key={name} className="flex min-w-0 flex-col gap-1 pl-2 sm:flex-row sm:items-baseline sm:justify-between sm:gap-4 sm:pl-4">
                  <span>{name}</span>
                  <span className="min-w-0 text-xs text-fd-muted-foreground sm:text-right">{note}</span>
                </li>
              ))}
            </ul>
          </div>
        </div>
      </section>

      {/* ---------- datasets + CTA ---------- */}
      <section>
        <div className="mx-auto flex max-w-6xl flex-col items-center px-5 py-12 sm:px-8 sm:py-16 text-center">
          <h2 className="max-w-2xl text-2xl font-semibold tracking-tight text-balance sm:text-3xl">
            Try a published environment
          </h2>
          <p className="mt-3 max-w-xl text-fd-muted-foreground">
            Check the release inventory for task counts, verification results and known limitations.
          </p>
          <div className="mt-8 flex flex-wrap justify-center gap-3">
            <Link
              href="/pipelines/releases/"
              className="inline-flex items-center gap-2 rounded-lg bg-fd-foreground px-5 py-2.5 text-sm font-medium text-fd-background transition-opacity hover:opacity-90"
            >
              Release inventory <ArrowRight className="size-4" aria-hidden />
            </Link>
            <a
              href={collection}
              className="inline-flex items-center gap-2 rounded-lg border px-5 py-2.5 text-sm font-medium transition-colors hover:bg-fd-accent"
            >
              Browse the datasets
            </a>
          </div>
          <Link
            href="/tutorials/reflection-beam/"
            className="mt-6 inline-flex items-center gap-2 text-sm font-medium text-brand hover:underline"
          >
            How Reflection trained Beam on Mirror CLI tasks
            <ArrowRight className="size-4 shrink-0" aria-hidden />
          </Link>
        </div>
      </section>

      <footer className="border-t">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-4 px-6 py-8 text-xs text-fd-muted-foreground">
          <span>© 2026 Hugging Face · Apache-2.0 AND MIT</span>
          <div className="flex flex-wrap gap-5">
            <a href={githubUrl} className="hover:text-fd-foreground">GitHub</a>
            <a href={`${githubUrl}/tree/main/assets`} className="hover:text-fd-foreground">Artwork</a>
            <a href="https://pypi.org/project/repo2rlenv/" className="hover:text-fd-foreground">PyPI</a>
            <a href={collection} className="hover:text-fd-foreground">Datasets</a>
          </div>
        </div>
      </footer>
    </div>
  );
}
