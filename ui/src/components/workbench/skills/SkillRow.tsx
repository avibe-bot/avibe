import { GlobalScopeChip } from './GlobalScopeChip';
import { ArrowUp, Ellipsis, WandSparkles } from 'lucide-react';
import { GithubIcon } from '@/components/visual/GithubIcon';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import type { SkillBrief } from '../../../context/ApiContext';

export interface SkillRowProps {
  skill: SkillBrief;
  selected?: boolean;
  /** Dim + tag rows that are inherited from global into a project view. */
  inherited?: boolean;
  /** Gold "UPDATE" badge when `askill check` flags a newer version. */
  updateAvailable?: boolean;
  onSelect?: () => void;
}

/** One installed-skill row: lead icon · name + description + source/version. */
export function SkillRow({ skill, selected, inherited, updateAvailable, onSelect }: SkillRowProps) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      onClick={onSelect}
      className={clsx(
        // Instant hover (no CSS transition): trackpad scrolling sweeps rows
        // beneath a stationary pointer, and animating background/shadow/opacity
        // across every crossing stalls WKWebView in Light mode.
        'group flex w-full items-center gap-3 rounded-lg border px-[14px] py-3 text-left',
        selected
          ? 'border-mint/40 bg-mint-soft'
          : 'border-edge bg-surface hover:bg-surface-wash shadow-elevation-0',
        inherited && 'opacity-[0.66]',
      )}
    >
      <span className="flex size-9 shrink-0 items-center justify-center rounded-[9px] border border-edge bg-surface-3 shadow-elevation-0">
        <WandSparkles className={clsx('size-4', selected ? 'text-mint-ink' : 'text-muted')} />
      </span>
      <span className="flex min-w-0 flex-1 flex-col gap-1">
        <span className="flex items-center gap-2">
          <span className="truncate text-[14px] font-semibold text-foreground">{skill.name}</span>
          {updateAvailable ? (
            <span className="inline-flex shrink-0 items-center gap-1 rounded-full border border-gold/40 bg-gold/[0.12] px-1.5 font-mono text-[9px] font-bold uppercase text-gold-ink">
              <ArrowUp className="size-2.5" />
              {t('skills.updateBadge')}
            </span>
          ) : null}
          {inherited ? (
            <GlobalScopeChip />
          ) : null}
        </span>
        {skill.description ? <span className="truncate text-[11.5px] text-muted">{skill.description}</span> : null}
        {skill.installSource || skill.version ? (
          <span className="flex items-center gap-1.5 font-mono text-[10px] text-muted">
            {skill.installSource ? (
              <>
                <GithubIcon className="size-2.5 shrink-0" />
                <span className="truncate">{skill.installSource}</span>
              </>
            ) : null}
            {skill.installSource && skill.version ? <span>·</span> : null}
            {skill.version ? <span>v{skill.version}</span> : null}
          </span>
        ) : null}
      </span>
      <span className="flex size-7 shrink-0 items-center justify-center rounded-md text-muted opacity-0 group-hover:opacity-100">
        <Ellipsis className="size-3.5" />
      </span>
    </button>
  );
}
