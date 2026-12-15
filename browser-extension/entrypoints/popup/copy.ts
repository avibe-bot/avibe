import { createInstance } from 'i18next';
import { browserExtensionPopup as en } from '@/i18n/en.json';
import { I18N_OPTIONS, appLanguageFor } from '@/i18n/options';
import { browserExtensionPopup as zh } from '@/i18n/zh.json';

export const popupLanguage = appLanguageFor(navigator.language);
const i18n = createInstance();
void i18n.init({
  ...I18N_OPTIONS,
  lng: popupLanguage,
  initAsync: false,
  resources: { en: { translation: en }, zh: { translation: zh } },
});
export const t = i18n.getFixedT(popupLanguage);
