'use client';

import { Check, Copy } from 'lucide-react';
import { useState } from 'react';

export function InstallCommand({ command }: { command: string }) {
  const [status, setStatus] = useState<'idle' | 'copied' | 'manual'>('idle');

  async function copy() {
    try {
      await navigator.clipboard.writeText(command);
      setStatus('copied');
      setTimeout(() => setStatus('idle'), 1600);
    } catch {
      setStatus('manual');
    }
  }

  return (
    <button
      type="button"
      onClick={copy}
      className="relative inline-flex max-w-full items-center gap-3 rounded-lg border px-4 py-2.5 font-mono text-sm transition-colors"
      aria-label={`Copy "${command}"`}
    >
      <span className="select-none">$</span>
      <span className="min-w-0 text-left wrap-anywhere select-all">{command}</span>
      {status === 'copied' ? <Check className="size-4" aria-hidden /> : <Copy className="size-4" aria-hidden />}
      <span role="status" className={status === 'manual' ? 'absolute top-full left-0 mt-1 text-xs' : 'sr-only'}>
        {status === 'manual' ? 'Select the command to copy it manually.' : status === 'copied' ? 'Copied' : ''}
      </span>
    </button>
  );
}
