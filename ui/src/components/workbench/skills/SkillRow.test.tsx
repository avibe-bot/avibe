/* @vitest-environment jsdom */

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { SkillBrief } from '../../../context/ApiContext';
import { SkillRow } from './SkillRow';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const SKILL: SkillBrief = {
  name: 'pdf-tools',
  description: 'Read and split PDF files.',
  scope: 'global',
  installSource: 'gh:avibe/skills',
  version: '1.2.0',
};

afterEach(() => {
  cleanup();
});

describe('SkillRow', () => {
  it('keeps rest and hover styling intact without CSS transitions on the row or hover indicator', () => {
    render(<SkillRow skill={SKILL} />);
    const button = screen.getByRole('button');
    const tokens = button.className.split(/\s+/);

    expect(tokens).toContain('border-edge');
    expect(tokens).toContain('bg-surface');
    expect(tokens).toContain('hover:bg-surface-wash');
    expect(tokens).toContain('shadow-elevation-0');
    expect(tokens).not.toContain('transition');

    const ellipsisWrap = button.querySelector('.group-hover\\:opacity-100');
    expect(ellipsisWrap).toBeTruthy();
    expect(ellipsisWrap!.className.split(/\s+/)).toContain('opacity-0');
    expect(ellipsisWrap!.className.split(/\s+/)).not.toContain('transition');
  });

  it('keeps selected and inherited visual styling without CSS transitions', () => {
    const view = render(<SkillRow skill={SKILL} selected />);
    expect(screen.getByRole('button').className.split(/\s+/)).toContain('bg-mint-soft');
    expect(screen.getByRole('button').className.split(/\s+/)).not.toContain('transition');

    view.rerender(<SkillRow skill={SKILL} inherited />);
    expect(screen.getByRole('button').className.split(/\s+/)).toContain('opacity-[0.66]');
    expect(screen.getByRole('button').className.split(/\s+/)).not.toContain('transition');
  });
});
