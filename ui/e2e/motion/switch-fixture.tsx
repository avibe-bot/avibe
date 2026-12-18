import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { EyeOff } from 'lucide-react';

import { ToggleSwitch } from '../../src/components/settings/SettingsPrimitives';
import { Switch, SwitchTrack } from '../../src/components/ui/switch';
import '../../src/components/onboarding/onboarding.css';
import '../../src/index.css';

const noop = () => {};

export function SwitchFixture() {
  return (
    <div data-switch-fixture className="min-h-dvh space-y-4 bg-background p-6 text-foreground">
      {/* Menu row reproducing the macOS WKWebView "隐藏细节" SwitchTrack surface */}
      <div className="w-[216px] rounded-xl border border-edge bg-popover p-1 shadow-elevation-2">
        <button
          type="button"
          role="switch"
          aria-checked={false}
          data-switch-case="menu-row-off"
          className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground"
        >
          <EyeOff className="size-3 shrink-0 text-muted" aria-hidden="true" />
          <span className="flex-1 truncate">隐藏细节</span>
          <SwitchTrack size="sm" checked={false} />
        </button>
        <button
          type="button"
          role="switch"
          aria-checked={true}
          data-switch-case="menu-row-on"
          className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground"
        >
          <EyeOff className="size-3 shrink-0 text-muted" aria-hidden="true" />
          <span className="flex-1 truncate">隐藏细节</span>
          <SwitchTrack size="sm" checked={true} />
        </button>
      </div>

      {/* Shared Switch across all three unified sizes */}
      <div className="flex flex-wrap items-center gap-4">
        <span data-switch-probe="switch-default-off" data-shared-switch>
          <Switch size="default" checked={false} onCheckedChange={noop} label="default off" />
        </span>
        <span data-switch-probe="switch-default-on" data-shared-switch>
          <Switch size="default" checked={true} onCheckedChange={noop} label="default on" />
        </span>
        <span data-switch-probe="switch-md-off" data-shared-switch>
          <Switch size="md" checked={false} onCheckedChange={noop} label="md off" />
        </span>
        <span data-switch-probe="switch-md-on" data-shared-switch>
          <Switch size="md" checked={true} onCheckedChange={noop} label="md on" />
        </span>
        <span data-switch-probe="switch-sm-off" data-shared-switch>
          <Switch size="sm" checked={false} onCheckedChange={noop} label="sm off" />
        </span>
        <span data-switch-probe="switch-sm-on" data-shared-switch>
          <Switch size="sm" checked={true} onCheckedChange={noop} label="sm on" />
        </span>
      </div>

      {/* SwitchTrack across all three unified sizes */}
      <div className="flex flex-wrap items-center gap-4">
        <span data-switch-probe="track-default-off" data-shared-switch>
          <SwitchTrack size="default" checked={false} />
        </span>
        <span data-switch-probe="track-default-on" data-shared-switch>
          <SwitchTrack size="default" checked={true} />
        </span>
        <span data-switch-probe="track-md-off" data-shared-switch>
          <SwitchTrack size="md" checked={false} />
        </span>
        <span data-switch-probe="track-md-on" data-shared-switch>
          <SwitchTrack size="md" checked={true} />
        </span>
        <span data-switch-probe="track-sm-off" data-shared-switch>
          <SwitchTrack size="sm" checked={false} />
        </span>
        <span data-switch-probe="track-sm-on" data-shared-switch>
          <SwitchTrack size="sm" checked={true} />
        </span>
      </div>

      {/* Unified ToggleSwitch (settings -> Switch md) + onboarding variant */}
      <div className="flex flex-wrap items-center gap-4">
        <span data-switch-probe="toggle-settings-off" data-shared-switch>
          <ToggleSwitch enabled={false} onClick={noop} label="settings off" />
        </span>
        <span data-switch-probe="toggle-settings-on" data-shared-switch>
          <ToggleSwitch enabled={true} onClick={noop} label="settings on" />
        </span>
        <span data-switch-probe="toggle-onboarding-off">
          <ToggleSwitch variant="onboarding" enabled={false} onClick={noop} label="onboarding off" />
        </span>
        <span data-switch-probe="toggle-onboarding-on">
          <ToggleSwitch variant="onboarding" enabled={true} onClick={noop} label="onboarding on" />
        </span>
      </div>
    </div>
  );
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <SwitchFixture />
  </StrictMode>,
);
