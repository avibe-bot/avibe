// Avibe's approval card for a Protected key that signs any content (approved with vault-sandbox
// design/sign-any.html, 2027-01-01; ui/design: vault/sign-any/*). It is the shipped sign card: who asks,
// what for, which key, which address. Only the row that says what is signed changes:
//
//   content  the row an `ed25519` message has today, its length and not its hash, and one line that says
//            that this press does not sign yet. This card never names a kind ("a sign-in", "a file"): the secure
//            window alone reads the content, so two readers can never disagree.
//   digest   the row and the warning a Standard digest has today. Typed data without its fields is one too.
//
// The line on how long a Solana transaction stays valid belongs to `solana-transaction-v1` only, not to
// a text that a Solana key signs.
import { Copy, PenTool, ShieldCheck, Wallet } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { SigningAddressList } from '@/components/ui/signing-address-list';
import { DetailRow } from '@/components/ui/vault-approval-card';
import type { VaultRequestSessionDisplay } from '@/components/ui/vault-request-session';
import { VaultRequestSessionLink } from '@/components/ui/vault-request-session-link';
import type { SigningAddresses } from '@/context/ApiContext';

import { useDraft } from './draft';

export function VaultSignContentCard({ name, session, reason, scheme, addresses, signs }: {
  name: string;
  session: VaultRequestSessionDisplay;
  reason: string;
  scheme: string;
  addresses: SigningAddresses;
  signs: { kind: 'content'; bytes: number } | { kind: 'digest'; digest: string };
}) {
  const { t } = useTranslation();
  const draft = useDraft();
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <div className="flex items-start gap-3">
        <div className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-violet/15 text-violet-ink"><PenTool className="size-5" /></div>
        <div className="flex flex-col gap-0.5">
          <span className="text-[15px] font-semibold">{t('vaults.approval.signTitle')}</span>
          <span className="text-xs text-muted-foreground">{t('vaults.approval.signSubtitle')}</span>
        </div>
      </div>
      <div className="h-px bg-border" />
      <div className="flex flex-col gap-3.5">
        <DetailRow label={t('vaults.approval.session')}><VaultRequestSessionLink session={session} textClassName="text-[13px]" /></DetailRow>
        <DetailRow label={t('vaults.approval.reason')}><span className="min-w-0 [overflow-wrap:anywhere] text-[13px] text-foreground">{reason}</span></DetailRow>
        <DetailRow label={t('vaults.approval.key')}>
          <span className="min-w-0 [overflow-wrap:anywhere] font-mono text-[13px] font-semibold">{name}</span>
          <Badge variant="warning">{t('vaults.protected')}</Badge>
          <Badge variant="outline" className="border-violet/40 bg-violet-soft text-violet-ink"><Wallet className="size-3" />{t('vaults.signing')}</Badge>
        </DetailRow>
        {Object.values(addresses).some(Boolean) ? <DetailRow label={t('vaults.approval.signingAs')}><SigningAddressList addresses={addresses} /></DetailRow> : null}
        {signs.kind === 'content' ? (
          <DetailRow label={t('vaults.approval.message')}>
            <span className="text-[13px] text-foreground">{t('vaults.approval.messageBytes', { count: signs.bytes })}</span>
            <Copy className="size-3.5 shrink-0 text-muted" />
            <Badge variant="secondary">{scheme}</Badge>
            <span className="w-full text-[12px] leading-snug text-muted">{draft('点「签名」以后，先在安全窗口里看内容，再决定签不签。', 'After "Sign" you see the content in the secure window first, and decide there.')}</span>
          </DetailRow>
        ) : (
          <DetailRow label={t('vaults.approval.digest')}>
            <div className="flex min-w-0 flex-1 flex-col gap-1.5">
              <div className="flex min-w-0 items-start gap-2">
                <code className="min-w-0 break-all rounded-md bg-surface-2 px-2 py-1.5 font-mono text-[11.5px] leading-relaxed text-foreground">{signs.digest}</code>
                <Copy className="mt-1 size-3.5 shrink-0 text-muted" />
              </div>
              <Badge variant="secondary" className="self-start">{scheme}</Badge>
              <span role="note" className="text-[12px] leading-snug text-gold-ink">{t('vaults.approval.rawDigestNote')}</span>
            </div>
          </DetailRow>
        )}
      </div>
      <div className="h-px bg-border" />
      <span className="flex items-start gap-2 rounded-lg bg-mint-soft px-3 py-2.5 text-[11.5px] text-foreground">
        <ShieldCheck className="mt-0.5 size-[15px] shrink-0 text-mint-ink" />
        {t('vaults.approval.signNote')}
      </span>
      <div className="flex flex-wrap items-center gap-3">
        <div className="ml-auto flex items-center gap-2">
          <Button type="button" variant="outline">{t('vaults.approval.deny')}</Button>
          <Button type="button"><PenTool className="size-4" />{t('vaults.approval.sign')}</Button>
        </div>
      </div>
    </div>
  );
}
