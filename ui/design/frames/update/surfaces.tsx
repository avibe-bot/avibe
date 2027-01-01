// The three places one computer's update is read, drawn side by side for update/panel.
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import type { UpgradeResult, VersionInfo } from '@/context/ApiContext';
import type { ProgramLayerStatus } from '@/components/update/types';
import type { DesktopUpdateState } from '@/lib/desktopShell';
import { UpdatePanel, UpdateSubjectsPanel, type UpdatePanelActions } from '@/components/update/UpdatePanel';
import {
  modelFromDesktopRelay,
  modelFromDesktopState,
  modelFromRuntime,
  withProgramLayer,
  type UpdatePanelModel,
} from '@/components/update/updatePanelModel';
import { pythonRequirementFromUpgradeResult } from '@/components/update/versions';
import { instanceSection } from '@/desktop/instanceUpdateModel';

import { useDraft } from '../../kit/draft';

export type SurfaceState = {
  /** The desktop app's own updater, or none where only an older app or no app reports. */
  desktop?: DesktopUpdateState;
  /** The desktop app's own version, when it has already moved on. */
  desktopVersion?: string;
  web: VersionInfo;
};

const CURRENT = '3.2.6';
const quiet = { requesting: false, error: null, timedOut: false, disconnected: false };

// Every surface offers the same actions; only the host's own updater decides what it can take.
// A desktop app too old to take them gets no check and no setting changes; it still installs.
const actionsFor = (model: UpdatePanelModel): UpdatePanelActions => ({
  ...(model.legacyHost ? {} : { check: { run: () => {} }, setPrereleases: () => {}, setAutoUpdate: () => {} }),
  ...(model.status?.kind === 'available'
    || model.status?.kind === 'auto-update-paused'
    || (model.status?.kind === 'update-failed' && model.status.retry)
    ? { update: { run: () => {} } } : {}),
  close: () => {},
});

function Popover({ children }: { children: ReactNode }) {
  return (
    <div className="w-80 overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">{children}</div>
  );
}

function Column({ label, where, children }: { label: string; where: string; children: ReactNode }) {
  return (
    <div className="flex w-80 flex-col gap-3">
      <div>
        <p className="text-sm font-semibold text-foreground">{label}</p>
        <p className="text-xs text-muted">{where}</p>
      </div>
      {children}
    </div>
  );
}

export function Surfaces({ state }: { state: SurfaceState }) {
  const d = useDraft();
  const web = modelFromDesktopRelay(state.web, quiet);
  return (
    <div className="flex h-full items-start justify-center gap-8 bg-background p-8 text-foreground">
      <Column label={d('桌面应用', 'Desktop app')} where={d('侧栏底部版本号', 'Version in the sidebar footer')}>
        {state.desktop ? (
          <Popover>
            {(() => {
              const model = modelFromDesktopState(state.desktop, { current: state.desktopVersion ?? CURRENT, checkedAt: state.desktop.checkedAt });
              return <UpdatePanel model={model} actions={actionsFor(model)} />;
            })()}
          </Popover>
        ) : (
          <p className="rounded-xl border border-dashed border-border-strong p-4 text-xs leading-5 text-muted">
            {d('这台电脑上的桌面应用是旧版本，显示的是它自带的旧版本弹层。把桌面应用更新到最新版本后，这里就是同一块面板。', 'An older desktop app shows its own older version popover here. Once the desktop app is updated, this is the same panel.')}
          </p>
        )}
      </Column>
      <Column label={d('本机 Web', 'Local Web')} where={d('浏览器打开本机 Avibe，侧栏版本号', 'Avibe in a browser on the same computer')}>
        <Popover><UpdatePanel model={web} actions={actionsFor(web)} /></Popover>
      </Column>
      <Column label={d('远程 Web', 'Remote Web')} where={d('通过 avibe.bot 打开那台电脑', 'The same computer through avibe.bot')}>
        <Popover><UpdatePanel model={web} actions={actionsFor(web)} /></Popover>
      </Column>
    </div>
  );
}

export function Phone({ state }: { state: SurfaceState }) {
  const web = modelFromDesktopRelay(state.web, quiet);
  return (
    <div className="relative h-full bg-background">
      <div className="absolute inset-0 bg-foreground/10" aria-hidden="true" />
      <div className="absolute inset-x-3 top-[calc(4.5rem+env(safe-area-inset-top))] overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">
        <UpdatePanel model={web} actions={actionsFor(web)} />
      </div>
    </div>
  );
}

/** The desktop app connected to another computer's Avibe: its own update opens in a trusted native view,
 *  where the same panel acts on this computer's desktop app. */
export function TrustedView({ desktop }: { desktop: DesktopUpdateState }) {
  const d = useDraft();
  const { t } = useTranslation();
  const model = modelFromDesktopState(desktop, { current: CURRENT, checkedAt: desktop.checkedAt });
  return (
    <div className="flex h-full flex-col bg-background text-foreground">
      <div className="flex items-center justify-between border-b border-border px-6 py-3 text-sm">
        <span className="text-muted">{d('← 返回工作台', '← Back to Workbench')}</span>
        <span className="text-xs text-muted">{d('当前连接：Studio（另一台电脑）', 'Connected to: Studio (another computer)')}</span>
      </div>
      <div className="mx-auto w-full max-w-md pt-12">
        <h1 className="text-2xl font-semibold tracking-tight">{t('update.trustedView.title')}</h1>
        <p className="mt-3 mb-7 text-sm leading-6 text-muted">{t('update.trustedView.body')}</p>
        <div className="overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">
          <UpdatePanel model={model} actions={actionsFor(model)} />
        </div>
      </div>
    </div>
  );
}

/** Standalone Runtime whose update installed, but automatic restart was blocked: desktop popover or phone width, with or without Restart. */
export function RestartBlockedFrame({
  info,
  checkedAt,
  manager,
  phone = false,
}: {
  info: VersionInfo;
  checkedAt: string;
  manager: boolean;
  phone?: boolean;
}) {
  const model = modelFromRuntime(info, {
    checking: false,
    installing: false,
    restarting: false,
    result: null,
    prereleases: manager ? true : null,
    autoUpdate: manager ? false : null,
    checkedAt,
  });
  const actions: UpdatePanelActions = {
    check: { run: () => {} },
    ...(manager ? { restart: { run: () => {} }, setPrereleases: () => {}, setAutoUpdate: () => {} } : {}),
    close: () => {},
  };
  if (phone) {
    return (
      <div className="relative h-full bg-background">
        <div className="absolute inset-0 bg-foreground/10" aria-hidden="true" />
        <div className="absolute inset-x-3 top-[calc(4.5rem+env(safe-area-inset-top))] overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">
          <UpdatePanel model={model} actions={actions} />
        </div>
      </div>
    );
  }
  return (
    <div className="flex h-full items-start justify-center bg-background p-6 text-foreground">
      <Popover>
        <UpdatePanel model={model} actions={actions} />
      </Popover>
    </div>
  );
}

/** Locale key populated via frame `fixtures.copy` for the backend-supplied Windows pip block message. */
export const SELF_UPDATE_BLOCK_COPY_KEY = 'design.update.windowsPipSelfUpdateMessage';

/** Standalone Runtime blocked from self-updating (for example, Windows pip install): tappable download link, no Update button, auto-update hidden. */
export function SelfUpdateBlockedFrame({
  info,
  checkedAt,
  phone = false,
}: {
  info: VersionInfo;
  checkedAt: string;
  phone?: boolean;
}) {
  const { t } = useTranslation();
  const block = info.self_update_block;
  const localizedInfo: VersionInfo = block
    ? { ...info, self_update_block: { ...block, message: t(SELF_UPDATE_BLOCK_COPY_KEY, block.message) } }
    : info;
  const model = modelFromRuntime(localizedInfo, {
    checking: false,
    installing: false,
    restarting: false,
    result: null,
    prereleases: localizedInfo.prereleases ?? false,
    autoUpdate: localizedInfo.auto_update ?? true,
    checkedAt,
  });
  const actions: UpdatePanelActions = {
    check: { run: () => {} },
    setPrereleases: () => {},
    close: () => {},
  };
  if (phone) {
    return (
      <div className="relative h-full bg-background">
        <div className="absolute inset-0 bg-foreground/10" aria-hidden="true" />
        <div className="absolute inset-x-3 top-[calc(4.5rem+env(safe-area-inset-top))] overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">
          <UpdatePanel model={model} actions={actions} />
        </div>
      </div>
    );
  }
  return (
    <div className="flex h-full items-start justify-center bg-background p-6 text-foreground">
      <Popover>
        <UpdatePanel model={model} actions={actions} />
      </Popover>
    </div>
  );
}

/** Standalone Runtime whose unattended automatic update paused after repeated failures: quiet neutral note with Update button. */
export function AutoUpdatePausedFrame({
  info,
  checkedAt,
  phone = false,
}: {
  info: VersionInfo;
  checkedAt: string;
  phone?: boolean;
}) {
  const model = modelFromRuntime(info, {
    checking: false,
    installing: false,
    restarting: false,
    result: null,
    prereleases: info.prereleases ?? false,
    autoUpdate: info.auto_update ?? true,
    checkedAt,
  });
  const actions: UpdatePanelActions = {
    check: { run: () => {} },
    update: { run: () => {} },
    setPrereleases: () => {},
    setAutoUpdate: () => {},
    close: () => {},
  };
  if (phone) {
    return (
      <div className="relative h-full bg-background">
        <div className="absolute inset-0 bg-foreground/10" aria-hidden="true" />
        <div className="absolute inset-x-3 top-[calc(4.5rem+env(safe-area-inset-top))] overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">
          <UpdatePanel model={model} actions={actions} />
        </div>
      </div>
    );
  }
  return (
    <div className="flex h-full items-start justify-center bg-background p-6 text-foreground">
      <Popover>
        <UpdatePanel model={model} actions={actions} />
      </Popover>
    </div>
  );
}

/** Standalone or host Runtime currently updating its database during startup: neutral starting state with the shared sentence. */
export function DatabaseMigratingFrame({
  info,
  checkedAt,
  phone = false,
}: {
  info: VersionInfo;
  checkedAt: string;
  phone?: boolean;
}) {
  const model = modelFromRuntime(info, {
    checking: false,
    installing: false,
    restarting: false,
    migrating: true,
    result: null,
    prereleases: info.prereleases ?? false,
    autoUpdate: info.auto_update ?? true,
    checkedAt,
  });
  const actions: UpdatePanelActions = {
    check: { run: () => {}, disabled: true },
    setPrereleases: () => {},
    setAutoUpdate: () => {},
    settingsBusy: true,
    close: () => {},
  };
  if (phone) {
    return (
      <div className="relative h-full bg-background">
        <div className="absolute inset-0 bg-foreground/10" aria-hidden="true" />
        <div className="absolute inset-x-3 top-[calc(4.5rem+env(safe-area-inset-top))] overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">
          <UpdatePanel model={model} actions={actions} />
        </div>
      </div>
    );
  }
  return (
    <div className="flex h-full items-start justify-center bg-background p-6 text-foreground">
      <Popover>
        <UpdatePanel model={model} actions={actions} />
      </Popover>
    </div>
  );
}

/** Standalone pip Runtime whose target release needs a newer Python: why it was not updated and, for a stable release,
 *  the one command to copy. The answer to the Update click goes through the shipped parser, as in `VersionBadge`. */
export function PythonVersionRequiredFrame({
  info,
  result,
  checkedAt,
  phone = false,
}: {
  info: VersionInfo;
  result: UpgradeResult;
  checkedAt: string;
  phone?: boolean;
}) {
  const model = modelFromRuntime(info, {
    checking: false,
    installing: false,
    restarting: false,
    result: {
      ok: result.ok,
      target: info.latest,
      outcome: 'upgrade_result' in result ? result.upgrade_result ?? null : null,
      pythonRequirement: pythonRequirementFromUpgradeResult(result),
    },
    prereleases: info.prereleases ?? false,
    autoUpdate: info.auto_update ?? true,
    checkedAt,
  });
  // The container still offers Update here; the panel is what draws no button for this state.
  const actions: UpdatePanelActions = {
    check: { run: () => {} },
    update: { run: () => {} },
    setPrereleases: () => {},
    setAutoUpdate: () => {},
    close: () => {},
  };
  if (phone) {
    return (
      <div className="relative h-full bg-background">
        <div className="absolute inset-0 bg-foreground/10" aria-hidden="true" />
        <div className="absolute inset-x-3 top-[calc(4.5rem+env(safe-area-inset-top))] overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">
          <UpdatePanel model={model} actions={actions} />
        </div>
      </div>
    );
  }
  return (
    <div className="flex h-full items-start justify-center bg-background p-6 text-foreground">
      <Popover>
        <UpdatePanel model={model} actions={actions} />
      </Popover>
    </div>
  );
}

/** Program layer state inside the existing UpdatePanel (ui/design: update/layer). */
export function ProgramLayerFrame({
  info,
  programLayer,
  layerOffered = Boolean(programLayer.ready),
  phone = false,
}: {
  info: VersionInfo;
  programLayer: ProgramLayerStatus;
  layerOffered?: boolean;
  phone?: boolean;
}) {
  const model = withProgramLayer(
    modelFromDesktopRelay(info, quiet, 'this-desktop'),
    programLayer,
    info.current,
    {
      layerOffered,
      requesting: false,
      error: null,
      waiting: false,
    },
  );
  const changing = model.status?.kind === 'restarting';
  const actions: UpdatePanelActions = {
    check: { run: () => {}, disabled: changing },
    ...(model.status?.kind === 'available' ? { update: { run: () => {} } } : {}),
    setPrereleases: () => {},
    setAutoUpdate: () => {},
    settingsBusy: changing,
    close: () => {},
  };
  if (phone) {
    return (
      <div className="relative h-full bg-background">
        <div className="absolute inset-0 bg-foreground/10" aria-hidden="true" />
        <div className="absolute inset-x-3 top-[calc(4.5rem+env(safe-area-inset-top))] overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">
          <UpdatePanel model={model} actions={actions} />
        </div>
      </div>
    );
  }
  return (
    <div className="flex h-full items-start justify-center bg-background p-6 text-foreground">
      <Popover>
        <UpdatePanel model={model} actions={actions} />
      </Popover>
    </div>
  );
}

/** Desktop two-subject panel showing a remote standalone Windows pip instance beside this computer's desktop app. */
export function RemoteSelfUpdateBlockedSubjectsFrame({
  lang,
  instanceName,
  info,
  appModel,
  checkedAt,
}: {
  lang: 'zh' | 'en';
  instanceName: string;
  info: VersionInfo;
  appModel: UpdatePanelModel;
  checkedAt: string;
}) {
  const { t } = useTranslation();
  const block = info.self_update_block;
  const snapshot: VersionInfo = block
    ? { ...info, self_update_block: { ...block, message: t(SELF_UPDATE_BLOCK_COPY_KEY, block.message) } }
    : info;
  const remote = instanceSection({
    instance_id: instanceName,
    status: 'ready',
    can_manage: true,
    request: null,
    fetched_at: checkedAt,
    snapshot,
  }, Date.parse('2026-11-01T08:00:00Z'));
  return (
    <div lang={lang} className="flex h-full items-start justify-center bg-background p-8 text-foreground">
      <div className="w-80 overflow-hidden rounded-xl border border-edge bg-popover shadow-elevation-2">
        <UpdateSubjectsPanel
          instanceName={instanceName}
          instance={{
            model: remote.model,
            actions: {
              check: remote.canCheck ? { run: () => {} } : undefined,
              update: remote.canUpdate ? { run: () => {} } : undefined,
              setPrereleases: remote.canSet.prereleases ? () => {} : undefined,
              setAutoUpdate: remote.canSet.autoUpdate ? () => {} : undefined,
            },
          }}
          app={{
            model: appModel,
            actions: {
              check: { run: () => {} },
              update: { run: () => {} },
              setPrereleases: () => {},
              setAutoUpdate: () => {},
            },
          }}
          check={{ run: () => {} }}
          close={() => {}}
        />
      </div>
    </div>
  );
}
