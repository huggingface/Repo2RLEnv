'use client';

import { use, useEffect, useId, useState } from 'react';
import { useTheme } from 'next-themes';

// Mermaid computes derived colors from hex values, so resolve the site's
// color tokens on the client before rendering a diagram for each theme.
function diagramColors() {
  const style = getComputedStyle(document.documentElement);
  const color = (name: string) => style.getPropertyValue(`--color-${name}`).trim();
  const surface = color('fd-card');
  const ink = color('fd-foreground');
  const muted = color('fd-muted');
  const accent = color('brand');
  const line = color('cursor');

  return {
    background: 'transparent',
    mainBkg: surface,
    primaryColor: surface,
    primaryBorderColor: accent,
    primaryTextColor: ink,
    secondaryColor: muted,
    secondaryBorderColor: accent,
    tertiaryColor: muted,
    tertiaryBorderColor: accent,
    clusterBkg: muted,
    clusterBorder: accent,
    lineColor: line,
    textColor: ink,
    edgeLabelBackground: surface,
    noteBkgColor: muted,
    noteBorderColor: accent,
    noteTextColor: ink,
    actorBkg: surface,
    actorBorder: accent,
    actorTextColor: ink,
    actorLineColor: accent,
    signalColor: line,
    signalTextColor: ink,
    labelBoxBkgColor: surface,
    labelBoxBorderColor: accent,
    labelTextColor: ink,
    loopTextColor: ink,
    activationBkgColor: muted,
    activationBorderColor: accent,
  };
}

// Flat, rounded nodes; thin edges. Mermaid's classic look adds drop shadows.
const themeCSS = `
  .node rect, .node polygon, .node circle, .node path, .actor, .note, .labelBox {
    filter: none !important; stroke-width: 1px !important;
  }
  .node rect, .note, .labelBox { rx: 8px; ry: 8px; }
  .cluster rect { rx: 10px; ry: 10px; stroke-dasharray: 3 3; }
  .flowchart-link, .edgePath .path, .messageLine0, .messageLine1 { stroke-width: 1.25px !important; }
  .edgeLabel, .edgeLabel p, .edgeLabel rect { font-size: 12px; }
  .nodeLabel, .label { line-height: 1.35; }
  marker path { stroke-width: 0 !important; }
`;

type Scheme = 'light' | 'dark';

export function Mermaid({ chart }: { chart: string }) {
  const { resolvedTheme } = useTheme();
  const [scheme, setScheme] = useState<Scheme>();

  // Read CSS only after next-themes has applied the root class. Otherwise
  // a toggle can cache a diagram with the previous theme's colors.
  useEffect(() => {
    if (resolvedTheme) setScheme(resolvedTheme === 'dark' ? 'dark' : 'light');
  }, [resolvedTheme]);

  if (!scheme) return <div className="r2r-mermaid min-h-24" aria-hidden />;
  return <MermaidContent chart={chart} scheme={scheme} />;
}

const cache = new Map<string, Promise<unknown>>();

function cachePromise<T>(key: string, create: () => Promise<T>): Promise<T> {
  const cached = cache.get(key);
  if (cached) return cached as Promise<T>;
  const promise = create();
  cache.set(key, promise);
  return promise;
}

function MermaidContent({ chart, scheme }: { chart: string; scheme: Scheme }) {
  const id = useId();
  const [expanded, setExpanded] = useState(false);
  const { default: mermaid } = use(cachePromise('mermaid', () => import('mermaid')));

  const { svg, bindFunctions } = use(
    cachePromise(`${chart}-${scheme}`, () => {
      mermaid.initialize({
        startOnLoad: false,
        securityLevel: 'loose',
        theme: 'base',
        look: 'classic',
        fontFamily: 'Inter, ui-sans-serif, system-ui, sans-serif',
        themeVariables: { ...diagramColors(), fontSize: '13px' },
        themeCSS,
        flowchart: {
          curve: 'basis',
          padding: 12,
          nodeSpacing: 28,
          rankSpacing: 30,
          // Wider labels make nodes wider and chains shorter.
          wrappingWidth: 260,
          diagramPadding: 8,
          useMaxWidth: true,
        },
        sequence: { useMaxWidth: true, boxMargin: 8, messageMargin: 32, mirrorActors: false },
      });
      return mermaid.render(id.replaceAll(':', ''), chart.replaceAll('\\n', '\n'));
    }),
  );

  return (
    <figure className={`r2r-mermaid not-prose${expanded ? ' r2r-mermaid--expanded' : ''}`}>
      <div
        id={`diagram-${id}`}
        className="r2r-mermaid__canvas"
        role="region"
        aria-label="Pipeline diagram. Scroll horizontally if needed."
        tabIndex={0}
        ref={(container) => {
          if (container) {
            bindFunctions?.(container);
            const drawing = container.querySelector('svg');
            const width = drawing?.viewBox.baseVal.width;
            if (width) container.style.setProperty('--diagram-width', `${width}px`);
          }
        }}
        dangerouslySetInnerHTML={{ __html: svg }}
      />
      <figcaption className="r2r-mermaid__hint">
        <span>
          {expanded ? 'Scroll to explore the diagram.' : 'Expand to read diagram labels.'}
        </span>
        <button
          type="button"
          aria-expanded={expanded}
          aria-controls={`diagram-${id}`}
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? 'Fit to screen' : 'Expand diagram'}
        </button>
      </figcaption>
    </figure>
  );
}
