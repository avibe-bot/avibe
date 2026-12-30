import { lazy, Suspense } from 'react';
import { useTranslation } from 'react-i18next';

import { copyTextToClipboard } from '../lib/utils';
import { readClaimMarker } from './devices/claimFlow';
import { Button } from './ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from './ui/card';

// The one screen a browser sees after it bound this computer from a private-network address
// (ui/design: settings/devices/moved*). Rare, so it stays out of the main entry.
const OpenNewAddress = lazy(() =>
    import('./devices/OpenNewAddress').then((m) => ({ default: m.OpenNewAddress })),
);

// ui/design: chrome/access-blocked, remote-access/avault-recovery/blocked*.
// Shown when the server is up but refuses to open Avibe at this address: it names
// the ways on instead of stranding the person in the setup wizard. An open page
// reaches it when the address it was loaded from stops opening Avibe, or when
// the saved binding on the host computer is damaged or missing.
export const AccessBlocked = ({ code }: { code: string | null }) => {
    const { t } = useTranslation();

    // This browser turned remote access on from a private-network address a moment ago: binding
    // succeeded, and that is why this address stopped opening Avibe. Say so, with the way on. The
    // claim is recognised by what this tab kept from the local API, never by the address bar.
    const moved = code === 'remote_access_host_mismatch' ? readClaimMarker() : null;
    if (moved) {
        return (
            <main className="min-h-screen flex items-center justify-center bg-bg text-text p-4">
                <div className="w-full max-w-md">
                    <Suspense fallback={null}>
                        <OpenNewAddress host={moved.host} onCopy={(url) => { void copyTextToClipboard(url); }} />
                    </Suspense>
                </div>
            </main>
        );
    }

    const corrupt = code === 'remote_access_credentials_corrupt';
    const copy = corrupt
        ? {
            title: t('accessBlocked.remoteCredentialsCorrupt.title'),
            body: t('accessBlocked.remoteCredentialsCorrupt.body'),
            hint: t('accessBlocked.remoteCredentialsCorrupt.hint'),
        }
        : {
            title: t('accessBlocked.title'),
            body: t('accessBlocked.body'),
            hint: t('accessBlocked.hint'),
        };

    return (
        <main className="min-h-screen flex items-center justify-center bg-bg text-text p-4">
            <Card className="max-w-md w-full">
                <CardHeader>
                    <CardTitle>{copy.title}</CardTitle>
                    <CardDescription>{copy.body}</CardDescription>
                </CardHeader>
                <CardContent className="space-y-4">
                    <p className="text-sm text-muted">{copy.hint}</p>
                    {code && !corrupt ? (
                        <p className="text-xs text-muted font-mono">{t('accessBlocked.code', { code })}</p>
                    ) : null}
                    <Button onClick={() => window.location.reload()}>{t('accessBlocked.retry')}</Button>
                </CardContent>
            </Card>
        </main>
    );
};
