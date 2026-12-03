import { ClipboardPaste } from 'lucide-react';
import { useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import type { SignInChromeValue } from './chromeContext';
import { CODE_PATTERN } from './errors';

/** ui/design: sign-in/code-paste. Each field owns its normal completion behavior. */
export function PasteCodeButton({ value, disabled, platform, onChange }: {
  value: string;
  disabled: boolean;
  platform: SignInChromeValue['platform'];
  onChange: (code: string) => void;
}) {
  const { t } = useTranslation();
  const [refused, setRefused] = useState(false);
  const read = useRef(0);
  // A system Paste prompt may outlive an edit, a submission, or the whole field.
  useLayoutEffect(() => {
    return () => { read.current++; };
  }, [value, disabled]);

  async function paste() {
    const request = ++read.current;
    let text: string;
    try {
      text = await navigator.clipboard.readText();
    } catch {
      if (read.current === request) setRefused(true);
      return;
    }
    if (read.current !== request) return;
    setRefused(false);
    if (CODE_PATTERN.test(text)) onChange(text);
  }

  return <div className="mt-4 text-center">
    <Button type="button" variant="secondary" size="sm" className="rounded-full px-5" disabled={disabled} onClick={paste}>
      <ClipboardPaste className="size-4" />{t('mobileApp.code.paste')}
    </Button>
    {refused && <p role="status" className="mt-3 text-xs leading-6 text-muted">
      {platform === 'desktop' ? t('mobileApp.code.pasteDesktopHint') : t('mobileApp.code.pastePhoneHint')}
    </p>}
  </div>;
}
