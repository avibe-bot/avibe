import { lazy, Suspense, useEffect } from 'react';
import { useTranslation } from 'react-i18next';

import { apiFetch } from '../lib/apiFetch';
import type { RuntimeManager } from '../lib/apiClient/types';
import { onPageReactivated } from '../lib/pageActivity';
import { copyTextToClipboard } from '../lib/utils';
import { readClaimMarker } from './devices/claimFlow';
import { Button } from './ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from './ui/card';

// The one screen a browser sees after it bound this computer from a private-network address
// (ui/design: settings/devices/moved*). Rare, so it stays out of the main entry.
const OpenNewAddress = lazy(() =>
    import('./devices/OpenNewAddress').then((m) => ({ default: m.OpenNewAddress })),
);

const AUTO_REPROBE_INTERVAL_MS = 15_000;
const AUTO_REPROBE_CODES = new Set([
    'remote_access_credentials_locked',
    'remote_access_outside_gui_session',
]);
// The page's own words give these reasons; the code goes to the console only.
const CODES_SAID_IN_WORDS = new Set([...AUTO_REPROBE_CODES, 'remote_access_credentials_corrupt']);

// ui/design: chrome/access-blocked, remote-access/avault-recovery/blocked*.
// Shown when the server is up but refuses to open Avibe at this address: it names
// the ways on instead of stranding the person in the setup wizard. An open page
// reaches it when the address it was loaded from stops opening Avibe, or while
// remote access credentials on the host Mac are locked, outside the desktop
// session, or damaged.
export const AccessBlocked = ({
    code,
    runtimeManager,
    onRecovered,
}: {
    code: string | null;
    runtimeManager?: RuntimeManager;
    onRecovered?: () => void;
}) => {
    const { t } = useTranslation();
    const shouldReprobe = Boolean(code && AUTO_REPROBE_CODES.has(code));

    useEffect(() => {
        if (!shouldReprobe) return undefined;
        let cancelled = false;
        let inFlight = false;
        const probe = () => {
            if (cancelled || inFlight || document.visibilityState !== 'visible') return;
            inFlight = true;
            void apiFetch('/api/session', { cache: 'no-store' })
                .then((res) => {
                    if (cancelled || !res.ok) return;
                    if (onRecovered) onRecovered();
                    else window.location.reload();
                })
                .catch(() => undefined)
                .finally(() => {
                    inFlight = false;
                });
        };
        const timer = window.setInterval(probe, AUTO_REPROBE_INTERVAL_MS);
        const stopReactivation = onPageReactivated(probe);
        return () => {
            cancelled = true;
            window.clearInterval(timer);
            stopReactivation();
        };
    }, [onRecovered, shouldReprobe]);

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

    const copy = code === 'remote_access_credentials_locked'
        ? {
            title: t('accessBlocked.remoteCredentialsLocked.title'),
            body: t('accessBlocked.remoteCredentialsLocked.body'),
            hint: t('accessBlocked.remoteCredentialsLocked.hint'),
        }
        : code === 'remote_access_outside_gui_session'
            ? {
                title: t('accessBlocked.remoteOutsideGuiSession.title'),
                body: t('accessBlocked.remoteOutsideGuiSession.body'),
                hint: t(
                    runtimeManager === 'desktop'
                        ? 'accessBlocked.remoteOutsideGuiSession.hintDesktop'
                        : 'accessBlocked.remoteOutsideGuiSession.hintCli',
                ),
            }
            : code === 'remote_access_credentials_corrupt'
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
                    {code && !CODES_SAID_IN_WORDS.has(code) ? (
                        <p className="text-xs text-muted font-mono">{t('accessBlocked.code', { code })}</p>
                    ) : null}
                    <Button onClick={() => window.location.reload()}>{t('accessBlocked.retry')}</Button>
                </CardContent>
            </Card>
        </main>
    );
};
