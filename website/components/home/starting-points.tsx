import Link from 'next/link';
import { ArrowRight } from 'lucide-react';
import { pipelines } from '@/lib/catalog';

// Each link is a concrete example. The catalogue covers every route.
const startingPoints = [
  {
    label: 'Repository',
    id: 'swe_smith',
    description: 'Introduce a bug into working code and ask the agent to repair it.',
    icon: (
      <>
        <path fill="#ffd451" d="M1 3h6v2h10v11H1z" />
        <path fill="#fff0ae" d="M3 6h12v3H3z" />
        <path fill="#ffb536" d="M1 8h16v8H1z" />
      </>
    ),
  },
  {
    label: 'Agent trajectory',
    id: 'trajectory_to_env',
    description: 'Replay a Claude Code, Codex or Pi session to recover a task.',
    icon: (
      <>
        <path fill="#ada5ff" d="M1 2h5v2h7v2h2v5h-2V6H6v1H1zm2 8h7v2H5v2h7v-2h5v5h-5v-1H3z" />
        <path fill="#7354ca" d="M1 2h5v5H1zm11 10h5v5h-5zM8 8h3v3H8z" />
      </>
    ),
  },
  {
    label: 'Agent skill',
    id: 'skill2env',
    description: 'Turn a SKILL.md folder into an offline exercise with hidden tests.',
    icon: (
      <>
        <path fill="#20b994" d="M3 1h9v3h3v13H3z" />
        <path fill="#a3ffe0" d="M11 1h1v3h3v2h-4zM5 9h2v2h2V9h2V7h2v4h-2v2H9v2H7v-2H5z" />
      </>
    ),
  },
  {
    label: 'Merged PR',
    id: 'tasksmith',
    description: 'Design a new verifier for a change in a Python repository.',
    icon: (
      <path fill="#a88bfc" fillRule="evenodd" d="M1 1h6v6H5v4h2v6H1v-6h2V7H1zm2 2v2h2V3zm0 10v2h2v-2zM11 1h2v2h3v2h1v12h-6v-6h4V5h-2v2h-2V5H9V3h2zm2 12v2h2v-2z" />
    ),
  },
  {
    label: 'Terminal recording',
    id: 'terminalworld',
    description: 'Recreate a shell workflow and check the state it leaves behind.',
    icon: (
      <>
        <path fill="#343773" d="M1 2h16v14H1z" />
        <path fill="#67ffd0" d="M1 2h16v3H1zm3 5h2v1h2v3H6v2H4v-2h2V9H4zm5 4h5v2H9z" />
      </>
    ),
  },
  {
    label: 'Seed problem',
    id: 'frontiersmith',
    description: 'Turn a problem with one answer into an optimization challenge.',
    icon: (
      <>
        <path fill="#ffab30" d="M8 1h2v3h2v2h5v3h-2v2h-2v2h1v4h-3v-2H7v2H4v-4h1v-2H3V9H1V6h5V4h2z" />
        <path fill="#fff299" d="M8 5h2v3h3v2h-3v2H8v-2H5V8h3z" />
      </>
    ),
  },
];

export function StartingPoints() {
  return (
    <section className="mx-auto max-w-6xl px-5 py-12 sm:px-8 sm:py-16">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <p className="eyebrow">Pipelines</p>
          <h2 className="mt-2 text-2xl font-semibold tracking-tight sm:text-3xl">What are you starting with?</h2>
        </div>
        <Link href="/pipelines/" className="inline-flex items-center gap-2 text-sm font-medium text-brand hover:underline">
          All {pipelines.length} pipelines <ArrowRight size={16} aria-hidden />
        </Link>
      </div>
      <p className="mt-3 text-fd-muted-foreground">
        Pick an input to see how it becomes an RL environment in the Harbor task format.
      </p>
      <div className="mt-7 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {startingPoints.map(({ label, id, description, icon }) => {
          const pipeline = pipelines.find((item) => item.id === id)!;
          return (
            <Link
              key={id}
              href={`/pipelines/${pipeline.page}/`}
              className="group flex min-w-0 flex-col rounded-lg border bg-fd-card p-5 shadow-[0_3px_0_var(--color-fd-border)] transition-colors hover:border-brand focus-visible:outline-2 focus-visible:outline-fd-ring"
            >
              <h3 className="flex items-center gap-3 font-semibold tracking-tight">
                <svg width="26" height="26" viewBox="0 0 18 18" shapeRendering="crispEdges" aria-hidden>{icon}</svg>
                {label}
              </h3>
              <p className="mt-3 text-sm leading-relaxed text-fd-muted-foreground">{description}</p>
              <span className="mt-auto flex items-center justify-between gap-2 pt-5 font-mono text-xs text-brand">
                {pipeline.method ?? pipeline.id}
                <ArrowRight size={16} aria-hidden />
              </span>
            </Link>
          );
        })}
      </div>
    </section>
  );
}
