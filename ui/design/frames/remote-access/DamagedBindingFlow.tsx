// Interactive walkthrough of the damaged remote-access binding recovery flow
// using the shipped DevicesPageView and ConnectionPageView components.
import { useEffect, useRef, useState } from 'react';

import { ConnectionPageView, type ConnectionPageViewProps } from '@/components/devices/ConnectionPageView';
import { DevicesPageView } from '@/components/devices/DevicesPageView';
import type { Device, Reach } from '@/components/devices/types';
import { Button } from '@/components/ui/button';

type FlowStep = 'damaged' | 'connection' | 'confirm' | 'cleared' | 'unbound' | 'bound';

export interface DamagedBindingFlowProps {
  organization?: boolean;
  host: string;
  account: string;
  connection: ConnectionPageViewProps;
  cutOffDevices: Device[];
  hostOnlyDevices: Device[];
  restoredDevices: Device[];
}

export function DamagedBindingFlow({
  organization = false,
  host,
  account,
  connection,
  cutOffDevices,
  hostOnlyDevices,
  restoredDevices,
}: DamagedBindingFlowProps) {
  const [step, setStep] = useState<FlowStep>('damaged');
  const scroller = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const root = scroller.current;
    if (!root) return;
    if (step === 'connection') {
      const target = root.querySelector('#rebind');
      if (target instanceof HTMLElement) {
        const rootRect = root.getBoundingClientRect();
        const targetRect = target.getBoundingClientRect();
        root.scrollTop += targetRect.top - rootRect.top - (root.clientHeight - targetRect.height) / 2;
      }
      return;
    }
    if (step === 'damaged' || step === 'unbound' || step === 'bound') {
      root.scrollTop = 0;
    }
  }, [step]);

  const damagedRebind = organization
    ? { state: 'damaged' as const, organization: true }
    : { state: 'damaged' as const };
  const damagedCard: Reach = organization
    ? { state: 'paused', host, damaged: true, organization: true }
    : { state: 'paused', host, damaged: true };

  return (
    <div ref={scroller} className="h-full overflow-y-auto bg-background px-5 py-6 md:px-8">
      {step === 'damaged' && (
        <DevicesPageView
          reach={damagedCard}
          devices={cutOffDevices}
          onOpenRebind={() => setStep('connection')}
          onOpenConnection={() => setStep('connection')}
        />
      )}
      {step === 'connection' && (
        <ConnectionPageView
          {...connection}
          rebind={damagedRebind}
          onBack={() => setStep('damaged')}
          onRebindAsNew={() => setStep('confirm')}
        />
      )}
      {step === 'confirm' && (
        <ConnectionPageView
          {...connection}
          rebind={damagedRebind}
          rebindDialog={{
            kind: 'asNewLocal',
            healthConnected: true,
            hasOpenMailbox: true,
            damaged: true,
            ...(organization ? { organization: true } : {}),
          }}
          onBack={() => setStep('damaged')}
          onRebindClose={() => setStep('connection')}
          onRebindAsNewConfirm={() => setStep('cleared')}
        />
      )}
      {step === 'cleared' && (
        <ConnectionPageView
          {...connection}
          rebind={{ state: 'unpaired' }}
          rebindDialog={{ kind: 'resetDone', oldHost: host }}
          onRebindClose={() => setStep('unbound')}
          onRebindTurnOn={() => setStep('unbound')}
        />
      )}
      {step === 'unbound' && (
        <>
          <DevicesPageView
            reach={organization
              ? { state: 'off', surface: 'browser', problem: { code: 'organization' } }
              : { state: 'off', surface: 'browser' }}
            devices={hostOnlyDevices}
            onTurnOn={organization ? undefined : () => setStep('bound')}
          />
          {organization && (
            <div className="mx-auto mt-4 flex max-w-4xl flex-wrap items-center justify-between gap-3 rounded-xl border border-border bg-surface px-5 py-3 text-[12px] text-muted">
              <span>清除后由组织管理员重新绑定这台电脑，绑定完成即回到平常的设备页。</span>
              <Button type="button" variant="secondary" size="sm" onClick={() => setStep('bound')}>
                查看重新绑定后
              </Button>
            </div>
          )}
        </>
      )}
      {step === 'bound' && (
        <>
          <DevicesPageView
            reach={{ state: 'on', host, account, tunnel: 'up', ms: 120, direct: true }}
            devices={restoredDevices}
          />
          <p className="mx-auto mt-4 max-w-4xl px-1 text-[12px] text-muted">
            {organization ? '组织管理员重新绑定后，回到平常的设备页。' : '重新绑定后，回到平常的设备页。'}
          </p>
        </>
      )}
    </div>
  );
}
