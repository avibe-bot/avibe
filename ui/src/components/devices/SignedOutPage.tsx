// Where somebody stands who pressed 「退出登录」 in the page (`useAuthAccount`): that this device is signed out. Nothing goes on by itself.
import { useEffect } from 'react';

import { apiFetch } from '@/lib/apiFetch';
import { markSignedOut } from '@/lib/signedOutHere';
import { WaitingPage } from './NewDevice';

export function SignedOutPage({ onAgain }: { onAgain: () => void }) {
  // Opened by address, loaded again or come back to, this may no longer be so.
  useEffect(() => {
    const look = async () => {
      if (document.visibilityState !== 'visible') return;
      const session = await apiFetch('/api/session', { cache: 'no-store' }).then((answer) => answer.json() as Promise<{ authenticated?: boolean }>).catch(() => null);
      if (session?.authenticated === true) window.location.replace('/');
    };
    void look();
    document.addEventListener('visibilitychange', look);
    for (const event of ['pageshow', 'focus']) window.addEventListener(event, look);
    return () => {
      document.removeEventListener('visibilitychange', look);
      for (const event of ['pageshow', 'focus']) window.removeEventListener(event, look);
    };
  }, []);
  return <WaitingPage device={null} state="left" onAgain={() => { markSignedOut(false); onAgain(); }} />;
}
