// Real product surfaces, synthetic instance responses, no production network.
// Supply avibeNative (or the compatibility bridge) before loading this document.
import { createRoot } from 'react-dom/client';
import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import en from '../../src/i18n/en.json';
import zh from '../../src/i18n/zh.json';
import '../../src/index.css';
import { DesignShell } from '../../design/shell/DesignShell';
import { designNetwork, installDesignNetwork } from '../../design/shell/network';
import { AndroidNotificationControl } from '../../src/components/workbench/AndroidNotificationControl';
import { WebPushReconciler } from '../../src/components/workbench/WebPushReconciler';
import { HomeGuide } from '../../src/components/home/HomeGuide';

installDesignNetwork();
designNetwork.setResponses({
  '/api/csrf-token': { csrf_token: 'fixture-only' },
  '/api/home/preferences': { ok: true, preferences: { setup_not_needed: [], tips_enabled: false } },
  '/api/web-push/vapid-public-key': { ok: true, public_key: 'AQIDBA' },
  '/api/web-push/subscriptions': { ok: true, accepted: true },
  '/api/web-push/status': { ok: true, configured: true, current_subscription_enabled: true },
});
const params = new URLSearchParams(location.search);
const theme = params.get('theme') === 'dark' ? 'dark' : 'light';
document.documentElement.dataset.theme = theme;
await i18n.use(initReactI18next).init({
  lng: params.get('lang') === 'zh' ? 'zh' : 'en', fallbackLng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});
createRoot(document.getElementById('root')!).render(
  <DesignShell theme={theme}>
    <main className="flex flex-col gap-6 p-4">
      <HomeGuide owner={false} noModel={false} name="Vibey" onAsk={() => {}} />
      <AndroidNotificationControl />
      <WebPushReconciler />
    </main>
  </DesignShell>,
);
