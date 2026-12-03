import { ClipboardPaste } from 'lucide-react';
import { useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { desktopPasteCodeReader } from '@/desktop/bridge';
import type { SignInChromeValue } from './chromeContext';
import { CODE_PATTERN } from './errors';

type PasteHint = 'empty' | 'refused' | null;

/** ui/design: sign-in/code-paste. Each field owns its normal completion behavior. */
export function PasteCodeButton({ value, disabled, platform, onChange }: {
  value: string;
  disabled: boolean;
  platform: SignInChromeValue['platform'];
  onChange: (code: string) => void;
}) {
  const [feedback, setFeedback] = useState<{ hint: 'empty' | 'refused'; value: string } | null>(null);
  if (feedback && (feedback.value !== value || disabled)) setFeedback(null);
  const read = useRef(0);
  // A system Paste prompt may outlive an edit, a submission, or the whole field.
  useLayoutEffect(() => {
    return () => { read.current++; };
  }, [value, disabled]);

  async function paste() {
    const request = ++read.current;
    setFeedback(null);
    const native = platform === 'desktop' ? desktopPasteCodeReader() : null;
    let text: string | null;
    try {
      text = native ? await native() : await navigator.clipboard.readText();
    } catch {
      if (read.current === request) setFeedback({ hint: 'refused', value });
      return;
    }
    if (read.current !== request) return;
    if (text === null) setFeedback({ hint: 'empty', value });
    else if (CODE_PATTERN.test(text)) onChange(text);
  }

  return <PasteCodeAction disabled={disabled} platform={platform} hint={feedback?.hint ?? null} onPaste={paste} />;
}

/** The button and its live feedback, also drawn by the shipped design frames. */
export function PasteCodeAction({ disabled, platform, hint, onPaste }: {
  disabled: boolean;
  platform: SignInChromeValue['platform'];
  hint: PasteHint;
  onPaste: () => void;
}) {
  const { t } = useTranslation();
  return <div className="mt-4 text-center">
    <Button type="button" variant="secondary" size="sm" className="rounded-full px-5" disabled={disabled} onClick={onPaste}>
      <ClipboardPaste className="size-4" />{t('mobileApp.code.paste')}
    </Button>
    {hint && <p role="status" className="mt-3 text-xs leading-6 text-muted">
      {hint === 'empty' ? t('mobileApp.code.pasteEmpty')
        : platform === 'desktop' ? t('mobileApp.code.pasteDesktopHint') : t('mobileApp.code.pastePhoneHint')}
    </p>}
  </div>;
}
