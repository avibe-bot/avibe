// On-demand native XCUITest surface: real product panel and bridge, synthetic server only.
import { createRoot } from 'react-dom/client';
import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import en from '../../src/i18n/en.json';
import '../../src/index.css';
import { DesignShell } from '../../design/shell/DesignShell';
import { ShowPageShareControl } from '../../src/components/workbench/ShowPageShareControl';

await i18n.use(initReactI18next).init({ lng: 'en', fallbackLng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
createRoot(document.getElementById('root')!).render(
  <DesignShell>
    <main className="p-4 pt-12">
      <h1>Show Home bridge fixture</h1>
      <ShowPageShareControl sessionId="home-fixture" />
    </main>
  </DesignShell>,
);
