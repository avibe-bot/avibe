import { PasteCodeAction } from '@/sign-in/PasteCodeButton';
import { AccountSecondFactorView } from '@/desktop/AccountSecondFactorView';
import { CodeEntryScreen } from '@/mobile/MobileOnboarding';
import { frames } from '../../frame';
import desktopSignIn from '../desktop/sign-in.design';
import { account, bilingual, longEmail, noop } from '../mobile-app/fixtures';
import twoFactor from '../mobile-app/two-factor.design';

const phone = (code = '', email = account.email) => <CodeEntryScreen email={email} code={code}
  busy={null} locked={false} errorKey={null} cooldown={0} providerCooldownActive={false} resent={false}
  onBack={noop} onCodeChange={noop} onVerify={noop} onResend={noop} />;

const material = { type: 'totp_enrollment' as const, secret: 'JBSWY3DPEHPK3PXP', qrSvg: '',
  uri: 'otpauth://totp/avibe.bot:max@example.com?secret=JBSWY3DPEHPK3PXP&issuer=avibe.bot' };

const designFrames = frames([
  ...bilingual('A-button-phone', 'Paste an email code', () => phone()),
  ...bilingual('A-button-phone-ready', 'Complete email code', () => phone('012345')),
  ...bilingual('A-button-phone-small', 'Small phone with a long email address', () => phone('', longEmail), [375, 667]),
  ...twoFactor.filter(({ name }) => /^totp-(en|zh)$/.test(name)).map(frame => ({ ...frame, name: frame.name.replace('totp-', 'A-button-2fa-phone-') })),
  ...desktopSignIn.filter(({ name }) => /^code-(en|zh)$/.test(name)).map(frame => ({
    ...frame, name: frame.name.replace('code-', 'A-button-desktop-'),
    fixtures: { ...frame.fixtures, bots: [], api: { '/api/session': { authenticated: true, remote: true, email: account.email } } },
  })),
  ...bilingual('A-button-enroll-desktop', 'Confirm authenticator setup', () => (
    <div className="flex h-full flex-col overflow-y-auto bg-background px-10 py-5 text-foreground">
      <AccountSecondFactorView code="012345" busy={false} material={material} errorMessage={null}
        onCodeChange={noop} onVerify={noop} onEnroll={noop} onLocal={noop} />
    </div>
  ), [1200, 800]),
]);
const emptyClipboard = bilingual('empty-clipboard-desktop', 'Desktop paste button with no code', () => (
  <div className="bg-background p-4 text-foreground">
    <PasteCodeAction disabled={false} platform="desktop" hint="empty" onPaste={noop} />
  </div>
), [400, 160]);
export default frames([...designFrames, ...emptyClipboard]);
