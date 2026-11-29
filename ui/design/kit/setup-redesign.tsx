// Proposed Setup wizard redesign kit (for 3.2.10 design review).
// Uses only shipped product tokens, primitives (`Button`, `Badge`, `Card`, `BackendIcon`,
// `VendorGlyph`, `ToggleSwitch`, `SetupHeader`, `KeptTail`), and `onboarding.css` /
// `onboarding-providers.css` / `connection.css` classes. No behavior or API changes.
import type { ReactNode } from 'react';
import {
  ArrowLeft,
  ArrowRight,
  ArrowUpToLine,
  Check,
  ChevronDown,
  ChevronRight,
  CodeXml,
  Download,
  ExternalLink,
  KeyRound,
  Plus,
  ScanEye,
  Settings,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Split,
  X,
} from 'lucide-react';

import { SetupHeader } from '@/components/Wizard';
import { ToggleSwitch } from '@/components/settings/SettingsPrimitives';
import { VendorGlyph } from '@/components/settings/models/vendorGlyph';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { KeptTail } from '@/components/ui/kept-tail';
import { BackendIcon } from '@/components/visual';
import { getBackendUiMeta } from '@/lib/agentBackends';
import '@/components/onboarding/onboarding.css';
import '@/components/onboarding/onboarding-providers.css';
import '@/components/settings/providers/connection.css';

import { useDraft } from './draft';

// ── Shared chrome ───────────────────────────────────────────────────────────

function RedesignShell({
  screen,
  title,
  subtitle,
  maxWidth = '720px',
  compact = false,
  primaryLabel,
  primaryArrow = true,
  backLabel,
  backAsSkip = false,
  children,
}: {
  screen: string;
  title: string;
  subtitle: string;
  maxWidth?: string;
  compact?: boolean;
  primaryLabel: string;
  primaryArrow?: boolean;
  backLabel?: string;
  backAsSkip?: boolean;
  children: ReactNode;
}) {
  return (
    <div className="onboarding-shell">
      <SetupHeader />
      <main className="onboarding-shell-content">
        <div
          className="onboarding-step"
          data-setup-screen={screen}
          style={{ maxWidth }}
        >
          <div className="onboarding-screens">
            <div data-setup-screen-root={screen}>
              <div className="onboarding-setup" style={{ maxWidth, minHeight: 0 }}>
                <header
                  className="onboarding-heading"
                  style={{ minHeight: 'auto', marginBottom: compact ? '20px' : '28px' }}
                >
                  <h1 tabIndex={-1} className="text-balance">{title}</h1>
                  <p className="text-balance">{subtitle}</p>
                </header>
                <div className="w-full" style={{ marginBottom: compact ? '22px' : '32px' }}>
                  {children}
                </div>
              </div>
            </div>
          </div>
          <div className="onboarding-setup-footer">
            <Button type="button" variant="brand" className="group onboarding-action-w onboarding-primary-action md:w-[296px]">
              {primaryLabel}
              {primaryArrow && <ArrowRight size={16} />}
            </Button>
            {backLabel ? (
              <Button type="button" variant="ghost" className="onboarding-action-w onboarding-back-action md:w-[296px]">
                {!backAsSkip && <ArrowLeft size={14} />}
                {backLabel}
              </Button>
            ) : (
              <Button
                type="button"
                variant="ghost"
                className="onboarding-action-w onboarding-back-action md:w-[296px]"
                style={{ visibility: 'hidden' }}
                data-absent=""
                disabled
              >
                <ArrowLeft size={14} />
              </Button>
            )}
          </div>
        </div>
      </main>
    </div>
  );
}

// ── Step 1: Intro (Vibey anchor + stacked primary backends + quiet overflow) ─

function StatusMark({ state }: { state: 'complete' | 'working' | 'waiting' }) {
  if (state === 'waiting') {
    return (
      <span className="inline-flex size-4 shrink-0 items-center justify-center" aria-hidden="true">
        <span className="size-1.5 rounded-full bg-muted/50" />
      </span>
    );
  }
  return (
    <span className="inline-flex size-4 shrink-0 items-center justify-center text-mint-ink" aria-hidden="true">
      <svg className="size-4 overflow-visible stroke-current" viewBox="0 0 20 20" fill="none" strokeLinecap="round" strokeLinejoin="round">
        <circle
          cx="10"
          cy="10"
          r="8"
          strokeWidth="1.5"
          pathLength={1}
          transform="rotate(-90 10 10)"
          strokeDasharray="1"
          strokeDashoffset={state === 'complete' ? 0 : 0.35}
        />
        {state === 'complete' && (
          <g strokeWidth="1.8">
            <path d="M8.5 12.5 5.5 9.5" />
            <path d="M8.5 12.5 14.5 6.5" />
          </g>
        )}
      </svg>
    </span>
  );
}

function MiniCodeBars({ diff = false }: { diff?: boolean }) {
  return (
    <div className="hidden w-[112px] shrink-0 flex-col gap-1.5 sm:flex" aria-hidden="true">
      <div className="flex items-center gap-1.5">
        <span className="h-1.5 w-7 rounded-full bg-cyan/35" />
        <span className="h-1.5 w-11 rounded-full bg-foreground/10" />
      </div>
      <div className={`flex items-center gap-1.5 rounded px-1 py-0.5 ${diff ? 'bg-destructive/10' : ''}`}>
        <span className="h-1.5 w-5 rounded-full bg-violet/35" />
        <span className="h-1.5 w-14 rounded-full bg-foreground/10" />
      </div>
      <div className={`flex items-center gap-1.5 rounded px-1 py-0.5 ${diff ? 'bg-mint/12' : ''}`}>
        <span className="h-1.5 w-9 rounded-full bg-cyan/35" />
        <span className="h-1.5 w-8 rounded-full bg-foreground/10" />
      </div>
    </div>
  );
}

function MiniCheckBars() {
  return (
    <div className="hidden w-[112px] shrink-0 flex-col gap-1.5 sm:flex" aria-hidden="true">
      {[78, 62, 70].map((w, i) => (
        <div key={i} className="flex items-center gap-2">
          <span className="size-2.5 rounded-[3px] border border-border-strong bg-field" />
          <span className="h-1.5 rounded-full bg-foreground/10" style={{ width: `${w}%` }} />
        </div>
      ))}
    </div>
  );
}

export function SetupIntroRedesign() {
  const d = useDraft();

  const team = [
    {
      id: 'claude' as const,
      role: d('开发', 'Build'),
      status: d('功能代码已就绪', 'Implementation ready'),
      state: 'complete' as const,
      Icon: CodeXml,
      preview: <MiniCodeBars />,
    },
    {
      id: 'codex' as const,
      role: d('评审', 'Review'),
      status: d('评审代码改动', 'Reviewing changes'),
      state: 'working' as const,
      Icon: ScanEye,
      preview: <MiniCodeBars diff />,
    },
    {
      id: 'antigravity' as const,
      role: d('验证', 'Verify'),
      status: d('等待验证结果', 'Ready to verify'),
      state: 'waiting' as const,
      Icon: Sparkles,
      preview: <MiniCheckBars />,
    },
  ];

  return (
    <RedesignShell
      screen="intro"
      maxWidth="920px"
      title={d('各有所长，接力完成', 'Different capabilities. One team.')}
      subtitle={d(
        '由内置的 Vibey 统筹，调度你的 AI 助手接力完成',
        'Vibey coordinates your AI assistants to finish the work together.',
      )}
      primaryLabel={d('立即开始', 'Get started')}
    >
      <div className="flex flex-col gap-3 md:grid md:grid-cols-[minmax(0,1fr)_48px_minmax(0,1.55fr)] md:items-stretch md:gap-0">
        {/* Left: Vibey built-in coordinator anchor */}
        <Card className="flex flex-col rounded-[18px] border border-border-strong/70 bg-card p-5 shadow-none md:p-6">
          <div className="flex items-center justify-between gap-2.5 border-b border-border pb-3.5">
            <div className="flex items-center gap-2.5">
              <BackendIcon backend="vibey" size={28} variant="brand" aria-hidden="true" />
              <div className="flex flex-col">
                <strong className="text-[16px] font-semibold leading-tight text-foreground">Vibey</strong>
                <span className="text-[11px] font-semibold text-muted">{d('统筹', 'Coordinator')}</span>
              </div>
            </div>
            <Badge variant="success" className="font-medium tracking-normal">
              <span className="size-1.5 rounded-full bg-mint" />
              {d('内置', 'Built-in')}
            </Badge>
          </div>

          <div className="mt-3.5 flex items-center gap-2 text-[12px] text-muted">
            <Split size={13} className="shrink-0" />
            <span>{d('已分派 3 项任务', '3 tasks handed off')}</span>
            <span className="ml-auto"><StatusMark state="complete" /></span>
          </div>

          {/* Handoff plan lines — desktop full list, compact on phone */}
          <div className="mt-4 hidden flex-1 flex-col justify-center gap-3 md:flex" aria-hidden="true">
            {([
              ['claude', 76],
              ['codex', 62],
              ['antigravity', 70],
            ] as const).map(([backend, width]) => (
              <div key={backend} className="flex items-center gap-2.5">
                <BackendIcon backend={backend} size={16} variant="brand" aria-hidden="true" />
                <span className="h-2 rounded-full bg-foreground/10" style={{ width: `${width}%` }} />
              </div>
            ))}
          </div>

          <p className="mt-3 hidden border-t border-border pt-3 text-[12px] text-muted md:block">
            {d('规划 · 开发 · 评审 · 验证 · 交付', 'Plan · Build · Review · Verify · Deliver')}
          </p>
        </Card>

        {/* Center relay wires: horizontal branching on desktop, subtle vertical drop on phone */}
        <div className="hidden items-center justify-center md:flex" aria-hidden="true">
          <svg className="h-full w-12 overflow-visible" viewBox="0 0 48 288" fill="none" preserveAspectRatio="none">
            <path d="M 0 118 H 18 Q 24 118 24 106 V 48 Q 24 38 34 38 H 48" className="onboarding-wire" />
            <path d="M 0 118 H 48" className="onboarding-wire" />
            <path d="M 0 118 H 48" stroke="var(--mint)" strokeWidth="2" strokeLinecap="round" strokeDasharray="16 100" strokeDashoffset="-14" />
            <path d="M 0 118 H 18 Q 24 118 24 130 V 188 Q 24 198 34 198 H 48" className="onboarding-wire" />
            <circle cx="0" cy="118" r="3" className="onboarding-port" />
            <circle cx="48" cy="38" r="3" className="onboarding-port" />
            <circle cx="48" cy="118" r="3" className="onboarding-port" />
            <circle cx="48" cy="198" r="3" className="onboarding-port" />
          </svg>
        </div>
        <div className="flex justify-center md:hidden" aria-hidden="true">
          <div className="h-3.5 w-px bg-mint/40" />
        </div>

        {/* Right: Stacked primary backends + quiet overflow strip */}
        <div className="flex flex-col gap-2.5">
          {team.map(({ id, role, status, state, Icon, preview }) => {
            const active = state === 'working';
            return (
              <Card
                key={id}
                className={`flex items-center justify-between gap-3 rounded-[14px] border bg-card px-4 py-3 shadow-none md:py-3.5 ${
                  active ? 'border-mint shadow-glow-onboarding-mint' : 'border-border-strong/70'
                }`}
              >
                <div className="flex min-w-0 flex-1 items-center gap-3">
                  <BackendIcon backend={id} size={26} variant="brand" aria-hidden="true" />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <strong className="text-[15px] font-semibold text-foreground">{getBackendUiMeta(id).label}</strong>
                      <span className="rounded-full bg-field px-2 py-0.5 text-[11px] font-semibold text-muted">{role}</span>
                    </div>
                    <div className="mt-1 flex items-center gap-1.5 text-[12px] text-muted">
                      <Icon size={12} className="shrink-0" />
                      <span className="truncate">{status}</span>
                    </div>
                  </div>
                </div>
                {preview}
                <StatusMark state={state} />
              </Card>
            );
          })}

          {/* Quiet overflow row: OpenCode last, natural horizontal room for future ACP Agents */}
          <div className="flex items-center justify-between gap-3 rounded-[12px] border border-dashed border-border-strong/80 px-4 py-2.5 text-[12px] text-muted">
            <div className="flex min-w-0 items-center gap-2">
              <BackendIcon backend="opencode" size={16} variant="brand" aria-hidden="true" />
              <span className="font-medium text-foreground/85">OpenCode</span>
              <span className="text-muted">·</span>
              <span className="truncate">{d('可在下一步按需开启', 'Enable anytime in the next step')}</span>
            </div>
          </div>
        </div>
      </div>
    </RedesignShell>
  );
}

// ── Step 2: Model Providers (truthful 4-tile Hub destination bar, no orphan) ─

export function SetupProvidersRedesign({ state = 'connected' }: { state?: 'connected' | 'empty' }) {
  const d = useDraft();
  const connected = state === 'connected';
  const hubBackends = ['vibey', 'claude', 'codex', 'opencode'] as const;

  return (
    <RedesignShell
      screen="providers"
      maxWidth="1040px"
      title={d('添加模型供应商', 'Add model providers')}
      subtitle={d('添加订阅或 API Key，由模型网关统一路由', 'Add a subscription or API Key. Model Hub handles routing.')}
      primaryLabel={connected ? d('继续，选择 AI 助手', 'Continue to assistants') : d('添加订阅或 API Key', 'Add subscription or API Key')}
      primaryArrow={connected}
      backLabel={d('返回介绍', 'Back to introduction')}
    >
      <div className="flex flex-col gap-3 md:gap-0">
        {/* Top row: 3 provider cards */}
        <div className="grid grid-cols-1 gap-2.5 md:grid-cols-3 md:gap-7">
          {[
            { vendor: 'openai' as const, name: 'OpenAI', mask: 'sk-proj…7Fq2' },
            { vendor: 'anthropic' as const, name: 'Anthropic', mask: 'sk-ant…9c2E' },
          ].map(({ vendor, name, mask }) => (
            <div
              key={vendor}
              className={`flex items-center gap-3 rounded-[12px] border px-4 py-3.5 text-left ${
                connected
                  ? 'border-mint bg-mint-soft shadow-glow-onboarding-mint'
                  : 'border-border-strong/70 bg-card'
              }`}
            >
              <span className="flex size-7 shrink-0 items-center justify-center text-foreground">
                <VendorGlyph vendor={vendor} />
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate text-[15px] font-semibold text-foreground">{name}</span>
                <span className="block truncate text-[11px] text-muted">
                  {connected
                    ? d(`API Key ${mask} · 已接入模型网关`, `API Key ${mask} · In Model Hub`)
                    : d('待添加', 'Not added yet')}
                </span>
              </span>
              {connected
                ? <Check size={18} strokeWidth={2.2} className="shrink-0 text-mint-ink" />
                : <Plus size={18} strokeWidth={2} className="shrink-0 text-muted" />}
            </div>
          ))}

          <div className="flex items-center gap-3 rounded-[12px] border border-dashed border-border-strong/80 bg-card px-4 py-3.5 text-left">
            <Plus size={22} strokeWidth={1.6} className="shrink-0 text-muted" />
            <span className="min-w-0 flex-1">
              <span className="block truncate text-[15px] font-semibold text-foreground">{d('添加更多', 'Add more')}</span>
              <span className="block truncate text-[11px] text-muted">{d('订阅 / API Key', 'Subscription / API Key')}</span>
            </span>
          </div>
        </div>

        {/* Inbound wires (desktop) */}
        <div className="hidden h-10 w-full md:block" aria-hidden="true">
          <svg className="size-full" viewBox="0 0 1040 40" fill="none" preserveAspectRatio="none">
            <path d="M 164 0 V 8 Q 164 20 176 20 H 508 Q 520 20 520 32 V 40" className="onboarding-wire" />
            <path d="M 520 0 V 40" className="onboarding-wire" />
            <path d="M 876 0 V 8 Q 876 20 864 20 H 532 Q 520 20 520 32 V 40" className="onboarding-wire" />
            <circle cx="164" cy="0" r="2.5" className="onboarding-port" />
            <circle cx="520" cy="0" r="2.5" className="onboarding-port" />
            <circle cx="876" cy="0" r="2.5" className="onboarding-port" />
          </svg>
        </div>

        {/* Middle: Model Hub */}
        <div className="mx-auto flex w-full flex-col items-center justify-center rounded-[14px] border border-border-strong/70 bg-card px-5 py-3.5 text-center md:w-[300px]">
          <span className="text-[16px] font-semibold text-foreground">{d('模型网关', 'Model Hub')}</span>
          <span className="mt-0.5 text-[11.5px] text-muted">
            {d('一次接入，多个助手共用', 'Connect once, share across assistants')}
          </span>
        </div>

        {/* Outbound wires (desktop) — wired truthfully to the 4 Model Hub assistants */}
        <div className="hidden h-10 w-full md:block" aria-hidden="true">
          <svg className="size-full" viewBox="0 0 1040 40" fill="none" preserveAspectRatio="none">
            {[122, 387, 653, 918].map((x) => (
              <g key={x}>
                <path
                  d={`M 520 0 V 8 Q 520 20 ${x < 520 ? 508 : 532} 20 H ${x < 520 ? x + 12 : x - 12} Q ${x} 20 ${x} 32 V 40`}
                  className="onboarding-wire"
                />
                <circle cx={x} cy="40" r="2.5" className="onboarding-port" />
              </g>
            ))}
          </svg>
        </div>

        {/* Bottom: Balanced 4-tile Model Hub destination row (2x2 on phone — zero orphan) */}
        <div className="grid grid-cols-2 gap-2.5 md:grid-cols-4 md:gap-4">
          {hubBackends.map((backend) => {
            const meta = getBackendUiMeta(backend);
            return (
              <div
                key={backend}
                className="flex items-center justify-center gap-2 rounded-[10px] border border-border-strong/70 bg-card px-3 py-3 md:py-4"
              >
                <BackendIcon backend={backend} size={22} variant="brand" aria-hidden="true" />
                <span className="truncate text-[14px] font-medium text-foreground">{meta.label}</span>
                {meta.builtin && (
                  <span className="shrink-0 rounded-full border border-border-strong px-2 py-0.5 text-[10.5px] text-muted">
                    {d('内置', 'Built-in')}
                  </span>
                )}
              </div>
            );
          })}
        </div>

        {/* Summary line — cleanly visible above sticky bottom bar on phone too */}
        <div className="mt-2 flex flex-wrap items-center justify-center gap-x-3 gap-y-1 text-center text-[12px] text-muted md:mt-4">
          {connected ? (
            <span>{d('已添加 2 个供应商：OpenAI、Anthropic', '2 providers added: OpenAI, Anthropic')}</span>
          ) : (
            <>
              <span>{d('未选择供应商', 'No provider selected')}</span>
              <span className="font-medium text-mint-ink">{d('稍后再配', 'Set up later')}</span>
            </>
          )}
        </div>
      </div>
    </RedesignShell>
  );
}

// ── Step 3: Assistants — Shared Vibey featured card ─────────────────────────

function VibeyFeaturedCard({ noModel = false }: { noModel?: boolean }) {
  const d = useDraft();
  return (
    <Card className="rounded-[16px] border border-border-strong/70 bg-card p-4 shadow-none sm:p-5">
      <div className="flex flex-col gap-3.5 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex min-w-0 items-center gap-3.5">
          <BackendIcon backend="vibey" size={32} variant="brand" aria-hidden="true" />
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-[16px] font-semibold text-foreground">Vibey</h3>
              <Badge variant="success" className="font-medium tracking-normal">
                <span className="size-1.5 rounded-full bg-mint" />
                {d('内置 · 始终开启', 'Built-in · always on')}
              </Badge>
            </div>
            <p className="mt-1 text-[12.5px] text-muted">
              {noModel
                ? d('还没有默认模型，选一个即可开始', 'No default model yet. Pick one to start.')
                : d('使用模型网关路由，开箱即用', 'Ready out of the box via Model Hub')}
            </p>
          </div>
        </div>

        {!noModel && (
          <button
            type="button"
            className="flex w-full shrink-0 items-center justify-between gap-3 rounded-[10px] border border-border-strong bg-surface px-3.5 py-2 text-left transition-colors hover:border-mint sm:w-auto sm:min-w-[210px]"
          >
            <span className="min-w-0">
              <span className="block text-[11px] leading-tight text-muted">{d('默认模型', 'Default model')}</span>
              <span className="mt-0.5 block truncate text-[13.5px] font-medium text-foreground">gpt-5.6-sol</span>
            </span>
            <ChevronRight size={16} className="shrink-0 text-muted" />
          </button>
        )}
      </div>

      {noModel && (
        <div className="onboarding-model-offer mt-4">
          {[
            { id: 'gpt-5.6-sol', supplier: 'OpenAI', recommended: true },
            { id: 'gpt-5.6-mini', supplier: 'OpenAI', recommended: false },
            { id: 'claude-opus-5', supplier: 'Anthropic', recommended: false },
          ].map((item) => (
            <button key={item.id} type="button" className="onboarding-model-offer-row">
              <span className="flex min-w-0 items-center gap-2">
                <span className="truncate">{item.id}</span>
                {item.recommended && (
                  <span className="shrink-0 rounded-full bg-mint-soft px-2 py-0.5 text-[10.5px] font-medium text-mint-ink">
                    {d('推荐', 'Recommended')}
                  </span>
                )}
              </span>
              <span className="onboarding-model-offer-supplier">{item.supplier}</span>
            </button>
          ))}
          <button type="button" className="onboarding-model-offer-row onboarding-model-offer-all">
            <span>{d('全部模型…', 'All models…')}</span>
            <ChevronRight size={15} aria-hidden="true" />
          </button>
        </div>
      )}
    </Card>
  );
}

// ── Step 3: Proposal A (Recommended) — Stacked list (Primary 3 + OpenCode fold) ─

type RowSpec = {
  backend: 'claude' | 'codex' | 'antigravity' | 'opencode';
  enabled: boolean;
  status: 'enabled' | 'off' | 'missing' | 'update';
  note: string;
  model?: string;
  connectAction?: boolean;
  permissionNeeded?: boolean;
};

function StackedAssistantRow({ spec, compact = false }: { spec: RowSpec; compact?: boolean }) {
  const d = useDraft();
  const label = getBackendUiMeta(spec.backend).label;

  const badge = spec.status === 'update' ? (
    <Badge variant="warning" className="font-medium tracking-normal">
      <span className="size-1.5 rounded-full bg-current" />
      {d('可升级', 'Update available')}
    </Badge>
  ) : spec.status === 'missing' ? (
    <Badge variant="secondary" className="font-medium tracking-normal">
      <span className="size-1.5 rounded-full bg-current" />
      {d('未安装', 'Not installed')}
    </Badge>
  ) : spec.status === 'enabled' ? (
    <Badge variant="success" className="font-medium tracking-normal">
      <span className="size-1.5 rounded-full bg-mint" />
      {d('已启用', 'Enabled')}
    </Badge>
  ) : (
    <Badge variant="secondary" className="font-medium tracking-normal">
      <span className="size-1.5 rounded-full bg-current" />
      {d('未启用', 'Off')}
    </Badge>
  );

  return (
    <div className={`flex flex-col gap-3 px-4 sm:px-5 ${compact ? 'py-2.5 sm:py-3' : 'py-3.5 sm:py-4'}`}>
      <div className="flex items-center justify-between gap-3">
        <div className="flex min-w-0 flex-1 items-center gap-3">
          <BackendIcon backend={spec.backend} size={26} variant="brand" aria-hidden="true" />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <strong className="whitespace-nowrap text-[14.5px] font-semibold text-foreground">{label}</strong>
              {badge}
            </div>
            <p className="mt-0.5 truncate text-[12px] text-muted">{spec.note}</p>
          </div>
        </div>

        {/* Desktop inline contextual action + switch */}
        <div className="flex shrink-0 items-center gap-2.5">
          {spec.status === 'update' && (
            <Button type="button" variant="secondary" size="xs" className="hidden h-8 gap-1.5 px-2.5 text-[12px] sm:inline-flex">
              <ArrowUpToLine size={13} />
              {d('立即升级', 'Upgrade')}
            </Button>
          )}
          {spec.status === 'missing' && (
            <Button type="button" variant="secondary" size="xs" className="hidden h-8 gap-1.5 px-2.5 text-[12px] sm:inline-flex">
              <Download size={13} />
              {d('安装并启用', 'Install')}
            </Button>
          )}
          {spec.enabled && spec.model && spec.status !== 'missing' && (
            <button
              type="button"
              className="hidden h-8 items-center gap-1.5 rounded-[8px] border border-border-strong bg-surface px-2.5 text-[12px] font-medium text-foreground hover:border-mint sm:inline-flex"
            >
              <span className="max-w-[140px] truncate">{spec.model}</span>
              <ChevronRight size={13} className="text-muted" />
            </button>
          )}
          {spec.enabled && spec.connectAction && (
            <Button type="button" variant="secondary" size="xs" className="hidden h-8 gap-1.5 px-2.5 text-[12px] sm:inline-flex">
              <SlidersHorizontal size={13} />
              {d('连接账号', 'Connect')}
            </Button>
          )}
          <ToggleSwitch
            variant="onboarding"
            enabled={spec.enabled}
            label={label}
            onClick={() => {}}
          />
        </div>
      </div>

      {/* Mobile action bar (only when an actionable control exists) */}
      {(spec.status === 'update' || spec.status === 'missing' || (spec.enabled && (spec.model || spec.connectAction)) || spec.permissionNeeded) && (
        <div className="flex flex-wrap items-center gap-2 pl-[38px] sm:hidden">
          {spec.status === 'update' && (
            <Button type="button" variant="secondary" size="xs" className="h-8 gap-1.5 px-2.5 text-[12px]">
              <ArrowUpToLine size={13} />
              {d('立即升级', 'Upgrade')}
            </Button>
          )}
          {spec.status === 'missing' && (
            <Button type="button" variant="secondary" size="xs" className="h-8 gap-1.5 px-2.5 text-[12px]">
              <Download size={13} />
              {d('安装并启用', 'Install and enable')}
            </Button>
          )}
          {spec.enabled && spec.model && spec.status !== 'missing' && (
            <button
              type="button"
              className="inline-flex h-8 items-center gap-1.5 rounded-[8px] border border-border-strong bg-surface px-2.5 text-[12px] font-medium text-foreground"
            >
              <span>{d('默认模型', 'Model')}: {spec.model}</span>
              <ChevronRight size={13} className="text-muted" />
            </button>
          )}
          {spec.enabled && spec.connectAction && (
            <Button type="button" variant="secondary" size="xs" className="h-8 gap-1.5 px-2.5 text-[12px]">
              <SlidersHorizontal size={13} />
              {d('连接账号', 'Connect')}
            </Button>
          )}
          {spec.permissionNeeded && (
            <Button type="button" variant="secondary" size="xs" className="h-8 gap-1.5 border-gold/50 px-2.5 text-[12px]">
              <Settings size={13} />
              {d('允许工具调用', 'Allow tool calls')}
            </Button>
          )}
        </div>
      )}

      {/* Desktop OpenCode permission bar when needed */}
      {spec.permissionNeeded && (
        <div className="hidden items-center justify-between gap-3 rounded-[10px] border border-gold/40 bg-gold/5 px-3.5 py-2 sm:flex">
          <span className="text-[12px] text-muted">
            {d('OpenCode 每次调用工具都会停下等待审批', 'OpenCode stops to approve every tool call')}
          </span>
          <Button type="button" variant="secondary" size="xs" className="h-7 gap-1.5 px-2.5 text-[12px]">
            <Settings size={13} />
            {d('允许工具调用', 'Allow tool calls')}
          </Button>
        </div>
      )}
    </div>
  );
}

export function SetupAssistantsStacked({
  variant = 'default',
}: {
  variant?: 'default' | 'more-open' | 'mixed' | 'vibey-no-model';
}) {
  const d = useDraft();
  const moreOpen = variant === 'more-open' || variant === 'mixed';
  const compact = variant === 'vibey-no-model';

  const primaryRows: RowSpec[] = variant === 'mixed' ? [
    {
      backend: 'claude',
      enabled: true,
      status: 'update',
      note: d('使用模型网关路由 · 可升级到 2.1.32', 'Uses Model Hub · update 2.1.32 available'),
      model: 'claude-opus-5',
    },
    {
      backend: 'codex',
      enabled: false,
      status: 'off',
      note: d('启用后即可使用已添加的模型', 'Enable to use your models'),
    },
    {
      backend: 'antigravity',
      enabled: true,
      status: 'enabled',
      note: d('Google 登录或 Gemini API Key', 'Google sign-in or Gemini API key'),
      connectAction: true,
    },
  ] : [
    {
      backend: 'claude',
      enabled: false,
      status: 'off',
      note: d('启用后即可使用已添加的模型', 'Enable to use your models'),
    },
    {
      backend: 'codex',
      enabled: false,
      status: 'off',
      note: d('启用后即可使用已添加的模型', 'Enable to use your models'),
    },
    {
      backend: 'antigravity',
      enabled: false,
      status: 'off',
      note: d('Google 登录或 Gemini API Key', 'Google sign-in or Gemini API key'),
    },
  ];

  const opencodeRow: RowSpec = variant === 'mixed'
    ? {
        backend: 'opencode',
        enabled: true,
        status: 'missing',
        note: d('安装 OpenCode，使用已添加的模型', 'Install OpenCode to use your models'),
      }
    : {
        backend: 'opencode',
        enabled: false,
        status: 'off',
        note: d('启用后即可使用已添加的模型', 'Enable to use your models'),
      };

  return (
    <RedesignShell
      screen="assistants"
      maxWidth="720px"
      compact={compact}
      title={d('选择你的 AI 助手', 'Choose your AI assistants')}
      subtitle={d('确认默认模型，按需开启其他助手', 'Confirm your default model and enable any assistants you want')}
      primaryLabel={d('进入工作台', 'Enter workspace')}
      backLabel={d('返回供应商', 'Back to providers')}
    >
      <div className={`flex flex-col ${compact ? 'gap-3.5' : 'gap-5'}`}>
        <VibeyFeaturedCard noModel={variant === 'vibey-no-model'} />

        <div>
          <div className="mb-2 flex items-center justify-between px-1">
            <span className="text-[12px] font-medium text-muted">
              {d('其他助手（可随时在设置中调整）', 'Other assistants (change anytime in Settings)')}
            </span>
          </div>

          <div className="divide-y divide-border overflow-hidden rounded-[16px] border border-border-strong/70 bg-card">
            {primaryRows.map((spec) => (
              <StackedAssistantRow key={spec.backend} spec={spec} compact={compact} />
            ))}

            {moreOpen ? (
              <StackedAssistantRow spec={opencodeRow} compact={compact} />
            ) : (
              <button
                type="button"
                className={`flex w-full items-center justify-between gap-3 bg-field/40 px-4 text-left text-[12.5px] text-muted transition-colors hover:bg-field/70 hover:text-foreground sm:px-5 ${compact ? 'py-2.5' : 'py-3'}`}
              >
                <span className="flex min-w-0 items-center gap-2.5">
                  <ChevronDown size={15} className="shrink-0 text-muted" />
                  <span className="font-medium text-foreground/85">{d('更多助手', 'More assistants')}</span>
                  <span className="inline-flex items-center gap-1.5 rounded-full bg-surface px-2.5 py-0.5 text-[11.5px] text-muted border border-border">
                    <BackendIcon backend="opencode" size={13} variant="brand" aria-hidden="true" />
                    <span>OpenCode</span>
                  </span>
                </span>
                <span className="shrink-0 text-[12px] text-muted">{d('展开', 'Show')}</span>
              </button>
            )}
          </div>
        </div>
      </div>
    </RedesignShell>
  );
}

// ── Step 3: Alternative B — Vibey-only default, all third-party folded → 2x2 grid ─

export function SetupAssistantsFoldedAlt({ expanded = false }: { expanded?: boolean }) {
  const d = useDraft();
  const order = ['claude', 'codex', 'antigravity', 'opencode'] as const;

  const cards = [
    {
      backend: 'claude' as const,
      note: d('启用后即可使用已添加的模型', 'Enable to use your models'),
      footer: { kind: 'model' as const, value: 'claude-opus-5' },
    },
    {
      backend: 'codex' as const,
      note: d('启用后即可使用已添加的模型', 'Enable to use your models'),
      footer: { kind: 'model' as const, value: 'gpt-5.6-sol' },
    },
    {
      backend: 'antigravity' as const,
      note: d('Google 登录或 Gemini API Key', 'Google sign-in or Gemini API key'),
      footer: { kind: 'connect' as const },
    },
    {
      backend: 'opencode' as const,
      note: d('启用后即可使用已添加的模型', 'Enable to use your models'),
      footer: { kind: 'model' as const, value: 'gpt-5.6-sol' },
    },
  ];

  return (
    <RedesignShell
      screen="assistants"
      maxWidth="720px"
      title={d('选择你的 AI 助手', 'Choose your AI assistants')}
      subtitle={d('确认默认模型即可开始，其他助手可随时开启', 'Confirm your default model to start; enable others anytime')}
      primaryLabel={d('进入工作台', 'Enter workspace')}
      backLabel={d('返回供应商', 'Back to providers')}
    >
      <div className="flex flex-col gap-4">
        <VibeyFeaturedCard />

        {!expanded ? (
          <div className="flex flex-col gap-3 rounded-[16px] border border-dashed border-border-strong/80 px-4 py-4 sm:flex-row sm:items-center sm:justify-between sm:px-5">
            <div className="min-w-0">
              <div className="text-[13.5px] font-medium text-foreground">
                {d('还可以连接其他助手', 'Connect other assistants')}
              </div>
              <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[12px] text-muted">
                {order.map((backend) => (
                  <span key={backend} className="inline-flex items-center gap-1.5">
                    <BackendIcon backend={backend} size={15} variant="brand" aria-hidden="true" />
                    <span className="font-medium text-foreground/85">{getBackendUiMeta(backend).label}</span>
                  </span>
                ))}
              </div>
            </div>
            <Button type="button" variant="secondary" size="sm" className="shrink-0 self-start sm:self-center">
              <ChevronDown size={15} />
              {d('展开更多助手', 'Show assistants')}
            </Button>
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2">
            {cards.map(({ backend, note, footer }) => {
              const label = getBackendUiMeta(backend).label;
              return (
                <Card key={backend} className="flex flex-col gap-3 rounded-[16px] border border-border-strong/70 bg-card p-4 shadow-none sm:p-5">
                  <div className="flex items-center justify-between gap-2.5 border-b border-border pb-3">
                    <div className="flex min-w-0 items-center gap-2.5">
                      <BackendIcon backend={backend} size={24} variant="brand" aria-hidden="true" />
                      <h3 className="whitespace-nowrap text-[15px] font-semibold text-foreground">{label}</h3>
                    </div>
                    <ToggleSwitch variant="onboarding" enabled={false} label={label} onClick={() => {}} />
                  </div>
                  <div className="flex items-center gap-2">
                    <Badge variant="secondary" className="font-medium tracking-normal">
                      <span className="size-1.5 rounded-full bg-current" />
                      {d('未启用', 'Off')}
                    </Badge>
                  </div>
                  <p className="text-[12px] leading-relaxed text-muted">{note}</p>
                  <div className="mt-auto pt-1">
                    {footer.kind === 'model' ? (
                      <div className="flex items-center justify-between rounded-[8px] border border-border px-3 py-2 text-[12px] text-muted">
                        <span>{d('默认模型', 'Default model')}</span>
                        <span className="font-medium text-foreground/70">{footer.value}</span>
                      </div>
                    ) : (
                      <Button type="button" variant="secondary" size="sm" disabled className="w-full justify-start gap-2 text-[12.5px]">
                        <KeyRound size={14} />
                        {d('启用后连接账号', 'Enable to connect')}
                      </Button>
                    )}
                  </div>
                </Card>
              );
            })}
          </div>
        )}
      </div>
    </RedesignShell>
  );
}

// ── Step 4: Remote Access (keep clean structure; fix phone orphan wrap + skip tone) ─

export function SetupRemoteAccessRedesign() {
  const d = useDraft();
  return (
    <RedesignShell
      screen="remote-access"
      maxWidth="720px"
      title={d('在手机和其他电脑上打开它', 'Open it from your phone and other computers')}
      subtitle={d(
        '可选。领一个专属域名就能远程访问；数据和 Agent 仍然留在这台电脑上。',
        'Optional. A domain of your own gives you remote access; your data and Agents stay on this computer.',
      )}
      primaryLabel={d('开启远程访问', 'Turn on remote access')}
      backLabel={d('以后再说，进入工作台', 'Later, go to the workbench')}
      backAsSkip
    >
      <div className="mx-auto w-full max-w-[560px] overflow-hidden rounded-xl border border-edge bg-surface text-left shadow-elevation-0">
        <p className="px-5 py-4 text-[13px] leading-relaxed text-muted">
          <KeptTail
            text={d(
              '只有这一次：去 avibe.bot 起个名字、领取域名，然后自动回到「设备」页，在那里添加手机。',
              'Only this once: name it and get its domain on avibe.bot, then come back by itself to Devices, where you add your phone.',
            )}
          />
        </p>
      </div>
    </RedesignShell>
  );
}

// ── Step 5: Connection Dialog (remove duplicate subtitle + soften amber notice) ─

export function SetupConnectionDialogRedesign() {
  const d = useDraft();
  return (
    <div className="relative h-full w-full overflow-hidden">
      <div className="pointer-events-none h-full w-full blur-[6px] opacity-60">
        <SetupAssistantsStacked variant="default" />
      </div>
      <div className="fixed inset-0 z-40 flex items-center justify-center bg-background/40 p-4">
        <div
          role="dialog"
          aria-modal="true"
          className="relative flex w-full max-w-[540px] flex-col gap-5 rounded-[16px] border border-edge bg-popover p-6 text-popover-foreground shadow-elevation-3"
        >
          <button
            type="button"
            aria-label={d('关闭', 'Close')}
            className="absolute right-4 top-4 rounded-md p-1.5 text-muted hover:text-foreground"
          >
            <X size={16} />
          </button>

          {/* Cleaned header: no redundant "For Claude Code" line under "Connect Claude Code" */}
          <div className="flex items-center gap-3 pr-8">
            <div className="connection-logo">
              <BackendIcon backend="claude" variant="brand" brandFit="mark" size={26} aria-hidden="true" />
            </div>
            <h2 className="text-[19px] font-semibold leading-tight text-foreground">
              {d('连接 Claude Code', 'Connect Claude Code')}
            </h2>
          </div>

          <p className="text-[13px] leading-relaxed text-muted">
            {d(
              '使用 Anthropic 订阅或 API Key 连接，在下方选择一种。',
              'Use your Anthropic subscription or an API Key. Choose one below.',
            )}
          </p>

          {/* Segmented method toggle */}
          <div
            role="radiogroup"
            className="grid h-10 grid-cols-2 gap-1 rounded-[9px] border border-border bg-background p-[3px]"
          >
            <button
              type="button"
              role="radio"
              aria-checked="true"
              className="rounded-[6px] border border-mint/40 bg-mint-soft text-[12.5px] font-semibold text-mint-ink"
            >
              {d('Claude 账号登录', 'Claude account')}
            </button>
            <button
              type="button"
              role="radio"
              aria-checked="false"
              className="rounded-[6px] text-[12.5px] font-medium text-muted"
            >
              {d('API 凭据', 'API credentials')}
            </button>
          </div>

          {/* Primary action card */}
          <div className="connection-account">
            <h3>{d('使用 Anthropic 账号登录', 'Sign in with Anthropic')}</h3>
            <p>{d('打开授权页面并批准访问，再将返回的授权码粘贴到这里。', 'Approve access in your browser, then paste the authorization code here.')}</p>
            <div>
              <Button type="button" variant="brand" size="sm" className="h-[38px] gap-2 rounded-[8px] px-4 text-[13px]">
                <ExternalLink size={14} />
                {d('使用 Claude 登录', 'Sign in with Claude')}
              </Button>
            </div>
          </div>

          {/* Calm muted footnote instead of two alarming amber warnings */}
          <p className="text-[12px] leading-relaxed text-muted">
            {d(
              '认证由 Claude Code 在运行时管理；也可以稍后在设置中更换。',
              'Claude Code manages authentication when it runs; you can change it anytime in Settings.',
            )}
          </p>

          <div className="connection-actions">
            <Button type="button" variant="secondary" className="h-[38px] rounded-[8px] px-4 text-[13px]">
              {d('取消', 'Cancel')}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}

// ── Step 6: Completion (kept clean, verified alongside the rest) ────────────

export function SetupCompleteReference() {
  const d = useDraft();
  return (
    <div className="flex h-full flex-col overflow-y-auto bg-background px-10 py-5 text-foreground">
      <div className="mx-auto w-full max-w-xl pt-12">
        <ShieldCheck className="mb-6 size-10 text-mint-ink" />
        <div className="mb-7">
          <h1 className="text-2xl font-semibold tracking-tight">
            {d('本机已准备好', 'This Mac is ready')}
          </h1>
          <p className="mt-3 max-w-xl text-sm leading-6 text-muted">
            {d(
              '现在就可以和伙伴开始工作。想从手机或其他电脑打开它，就登录并绑定这台电脑。',
              'You can start working with your Bot now. To open it from your phone or another computer, sign in and bind this computer.',
            )}
          </p>
        </div>
        <div className="flex flex-wrap gap-3">
          <Button variant="brand">{d('开始使用本机', 'Start using this Mac')}</Button>
          <Button variant="outline">
            {d('登录', 'Sign in')}
            <ArrowRight className="size-4" />
          </Button>
        </div>
        <p className="mt-5 text-sm text-muted">
          {d('也可以稍后从侧栏最底部登录。', 'You can also sign in later from the bottom of the sidebar.')}
        </p>
      </div>
    </div>
  );
}
