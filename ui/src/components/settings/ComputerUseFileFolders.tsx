import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { apiFetch } from '@/lib/apiFetch';
import { SettingsPanel, SettingsRow } from './SettingsPrimitives';

const URL = '/api/settings/computer-use/file-folders';

function parseFolders(payload: { supported?: boolean; folders?: unknown }): string[] {
  if (
    payload.supported !== true || !Array.isArray(payload.folders)
    || !payload.folders.every((folder) => typeof folder === 'string')
  ) throw new Error('Invalid file folders response');
  return payload.folders;
}

export function ComputerUseFileFolders() {
  const { t } = useTranslation();
  const [folders, setFolders] = useState<string[] | null>(null);
  const [path, setPath] = useState('');
  const [error, setError] = useState<'loadFailed' | 'saveFailed' | 'folderDenied' | null>(null);
  const [saving, setSaving] = useState(false);
  const writing = useRef(false);

  useEffect(() => {
    const read = new AbortController();
    void (async () => {
      try {
        const response = await apiFetch(URL, { signal: read.signal });
        if (!response.ok) throw new Error('Could not load file folders');
        const value = parseFolders(await response.json());
        if (!read.signal.aborted) setFolders(value);
      } catch {
        if (!read.signal.aborted) setError('loadFailed');
      }
    })();
    return () => read.abort();
  }, []);

  async function save(next: string[]): Promise<boolean> {
    if (writing.current) return false;
    writing.current = true;
    setSaving(true);
    setError(null);
    try {
      const response = await apiFetch(URL, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ folders: next }),
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => null);
        setError(payload?.code === 'file_folder_denied' ? 'folderDenied' : 'saveFailed');
        return false;
      }
      setFolders(parseFolders(await response.json()));
      return true;
    } catch {
      setError('saveFailed');
      return false;
    } finally {
      writing.current = false;
      setSaving(false);
    }
  }

  const pendingFolder = path.replace(/\/+$/, '');
  const canAdd = folders !== null && !saving && pendingFolder.startsWith('/') && !folders.includes(pendingFolder);

  return (
    <SettingsPanel
      title={t('settings.computerUse.fileFolders.title')}
      description={t('settings.computerUse.fileFolders.description')}
    >
      {folders?.map((folder) => {
        const name = folder === 'Downloads' ? t('settings.computerUse.fileFolders.downloads')
          : folder === 'Movies' ? t('settings.computerUse.fileFolders.movies') : folder;
        return (
          <SettingsRow
            key={folder}
            title={<span className="break-all">{name}</span>}
            inlineControl
            control={(
              <Button
                size="sm"
                variant="ghost"
                aria-label={t('settings.computerUse.fileFolders.removeName', { name })}
                disabled={saving}
                onClick={() => { void save(folders.filter((item) => item !== folder)); }}
              >
                {t('settings.computerUse.fileFolders.remove')}
              </Button>
            )}
          />
        );
      })}
      {folders !== null && (
        <form
          className="flex flex-wrap gap-2 px-5 py-3"
          onSubmit={(event) => {
            event.preventDefault();
            if (canAdd) void save([...folders, pendingFolder]).then((saved) => { if (saved) setPath(''); });
          }}
        >
          <Input
            className="min-w-0 flex-1"
            aria-label={t('settings.computerUse.fileFolders.path')}
            placeholder={t('settings.computerUse.fileFolders.path')}
            value={path}
            disabled={saving}
            onChange={(event) => setPath(event.target.value)}
          />
          <Button type="submit" size="sm" variant="outline" disabled={!canAdd}>
            {t('settings.computerUse.fileFolders.add')}
          </Button>
        </form>
      )}
      {error && (
        <p role="alert" className="px-5 pb-3 text-[12px] text-destructive">
          {t(`settings.computerUse.fileFolders.${error}`)}
        </p>
      )}
    </SettingsPanel>
  );
}
