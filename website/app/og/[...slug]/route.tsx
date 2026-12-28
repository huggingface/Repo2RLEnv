import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { ImageResponse } from 'next/og';
import { notFound } from 'next/navigation';
import { source } from '@/lib/source';
import { getPageImageUrl } from '@/lib/shared';
import { describe, pipelineFor } from '@/lib/seo';
import { groups } from '@/lib/catalog';

export const revalidate = false;

// Embed the same transparent mark offline for every static share image.
const mark = readFileSync(resolve(process.cwd(), '../assets/marks/wordmark.png'));
const wordmark = `data:image/png;base64,${mark.toString('base64')}`;

export async function GET(_req: Request, { params }: { params: Promise<{ slug: string[] }> }) {
  const { slug } = await params;
  const page = source.getPage(slug.slice(0, -1));
  if (!page) notFound();

  const pipeline = pipelineFor(page);
  const section = pipeline
    ? groups.find((g) => g.id === pipeline.group)!.title
    : page.slugs.length > 1 ? page.slugs[0].replace(/[_-]/g, ' ') : 'Documentation';
  // The homepage and introduction share a card.
  const overview = page.slugs.join('/') === 'introduction';
  const title = overview ? 'Build RL environments for coding agents' : page.data.title;
  const description = overview
    ? 'Start with code, a session, a skill or a recording. Export the workspace, instruction, verifier and reference solution in the Harbor task format.'
    : describe(page);

  return new ImageResponse(
    (
      <div
        style={{
          width: '100%',
          height: '100%',
          display: 'flex',
          flexDirection: 'column',
          justifyContent: 'space-between',
          padding: '56px 72px',
          backgroundColor: '#070b34',
          backgroundImage:
            'linear-gradient(#16194b 1px, transparent 1px), linear-gradient(90deg, #16194b 1px, transparent 1px)',
          backgroundSize: '36px 36px',
          color: '#f2f5ff',
          fontFamily: 'sans-serif',
        }}
      >
        <div style={{ display: 'flex', flexDirection: 'column' }}>
          <div style={{ display: 'flex', alignItems: 'center', fontSize: 26, color: '#67ffd0' }}>
            <div style={{ width: 15, height: 15, backgroundColor: '#ffe558', marginRight: 16 }} />
            {section}
          </div>
          <div
            style={{
              marginTop: 20,
              fontSize: title.length > 70 ? 44 : title.length > 40 ? 56 : 76,
              fontWeight: 700,
              letterSpacing: -2,
              lineHeight: 1.05,
            }}
          >
            {title}
          </div>
          <div style={{ marginTop: 24, fontSize: 30, lineHeight: 1.32, color: '#c9ccf4', maxWidth: 980 }}>
            {description.length > 150 ? `${description.slice(0, 147)}…` : description}
          </div>
        </div>
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            borderTop: '1px solid #4c5284',
            paddingTop: 28,
            fontSize: 26,
          }}
        >
          <img src={wordmark} alt="Repo2RLEnv" width={316} height={61} />
          <div style={{ color: '#c9ccf4' }}>huggingface.github.io/Repo2RLEnv</div>
        </div>
      </div>
    ),
    { width: 1200, height: 630 },
  );
}

export function generateStaticParams() {
  return source.getPages().map((page) => ({
    slug: getPageImageUrl(page).segments,
  }));
}
