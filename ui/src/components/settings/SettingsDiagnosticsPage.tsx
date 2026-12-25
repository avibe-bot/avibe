import React from 'react';
import { NavLink } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { FileText, Stethoscope } from 'lucide-react';
import clsx from 'clsx';

import { DoctorPanel } from '@/components/steps/DoctorPanel';
import { Card, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { segmentedItemClass, segmentedTrackClass } from '@/components/ui/segmented-classes';
import { useSystemCredentialsHealth } from '@/lib/useSystemCredentialsHealth';
import { LocalStoreDiagnostics } from './LocalStoreDiagnostics';
import { SettingsPageShell } from './SettingsPageShell';
import { StorageSlimmingCard } from './StorageSlimmingCard';

export const RemoteAccessStorageDiagnostics: React.FC = () => {
  const { t } = useTranslation();
  const { health } = useSystemCredentialsHealth();
  if (health?.remote_access_storage !== 'plain_headless') return null;

  return (
    <Card className="mt-6">
      <CardHeader>
        <CardTitle>{t('settings.remoteAccessStorage.title')}</CardTitle>
        <CardDescription>{t('settings.remoteAccessStorage.description')}</CardDescription>
      </CardHeader>
    </Card>
  );
};

export const DiagnosticsSectionTabs: React.FC = () => {
  const { t } = useTranslation();
  const tabs = [
    { to: '/settings/diagnostics', label: t('settings.diagnosticsTab'), icon: Stethoscope, end: true },
    { to: '/settings/diagnostics/logs', label: t('settings.logsTab'), icon: FileText, end: false },
  ];

  return (
    // Links, not a radio, but the one segmented look (other fix #5).
    <nav aria-label={t('settings.diagnosticsNavigationLabel')} className={clsx(segmentedTrackClass, 'w-fit')}>
      {tabs.map((tab) => {
        const Icon = tab.icon;
        return (
          <NavLink
            key={tab.to}
            to={tab.to}
            end={tab.end}
            className={({ isActive }) => segmentedItemClass(isActive)}
          >
            <Icon className="size-3.5" />
            {tab.label}
          </NavLink>
        );
      })}
    </nav>
  );
};

export const SettingsDiagnosticsPage: React.FC = () => {
  const { t } = useTranslation();

  return (
    <SettingsPageShell
      activeTab="diagnostics"
      title={t('settings.diagnosticsTitle')}
      subtitle={t('settings.diagnosticsSubtitle')}
    >
      <DiagnosticsSectionTabs />
      <DoctorPanel isPage logsPath="/settings/diagnostics/logs" titleKey="settings.diagnosticsDoctorTitle" />
      <StorageSlimmingCard />
      <LocalStoreDiagnostics />
      <RemoteAccessStorageDiagnostics />
    </SettingsPageShell>
  );
};
