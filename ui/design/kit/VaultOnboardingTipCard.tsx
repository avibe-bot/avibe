import { TipOfTheDay } from '@/components/home/TipOfTheDay';
import { useTips } from '@/components/home/homeCopy';

const noop = () => {};

/** Renders the shipped Home Vault onboarding tip card on its own for copy inspection. */
export function VaultOnboardingTipCard() {
  const tips = useTips({ name: '奶酪包', petShortcut: null });
  return (
    <div className="flex min-h-full items-center justify-center bg-canvas p-5">
      <div className="w-full max-w-2xl">
        <TipOfTheDay tips={[tips.vault]} start={0} onTry={noop} onHide={noop} />
      </div>
    </div>
  );
}
