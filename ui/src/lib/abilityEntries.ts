import { BookUser, Bot, KeyRound, WandSparkles, type LucideIcon } from 'lucide-react';

import type { TranslationKey } from '@/i18n/types';
import type { InstanceCapabilities } from './sessionInfo';

export type AbilityEntryId = 'intelligence' | 'contacts' | 'skills' | 'vaults';

export interface AbilityEntry {
  id: AbilityEntryId;
  to: string;
  labelKey: TranslationKey;
  icon: LucideIcon;
  canOpen: (capabilities: Partial<InstanceCapabilities>) => boolean;
  /** True on this entry's own page and every page reached beneath it. */
  matchesPath: (pathname: string) => boolean;
}

function matchesPrefix(pathname: string, prefix: string): boolean {
  return pathname === prefix || pathname.startsWith(`${prefix}/`);
}

/**
 * The four Abilities entries, in their approved order for both the desktop
 * sidebar and the mobile capability strip. All four names live in one i18n
 * object (`nav.abilities.*`, kept in the first-screen bundle so neither the
 * desktop sidebar nor the mobile strip ever flashes raw keys).
 */
export const ABILITY_ENTRIES: readonly AbilityEntry[] = [
  {
    id: 'intelligence',
    to: '/agents',
    labelKey: 'nav.abilities.intelligence',
    icon: Bot,
    canOpen: (capabilities) =>
      capabilities.can_use_agents === true || capabilities.can_read_instance === true,
    matchesPath: (pathname) =>
      matchesPrefix(pathname, '/agents') || matchesPrefix(pathname, '/balance'),
  },
  {
    id: 'contacts',
    to: '/contacts',
    labelKey: 'nav.abilities.contacts',
    icon: BookUser,
    canOpen: (capabilities) =>
      capabilities.can_read_instance === true || capabilities.is_instance_owner === true,
    // 定时和等待 (`/harness`) is reached from 通讯录 and partner cards; it lights 通讯录.
    matchesPath: (pathname) =>
      matchesPrefix(pathname, '/contacts') || matchesPrefix(pathname, '/harness'),
  },
  {
    id: 'skills',
    to: '/skills',
    labelKey: 'nav.abilities.skills',
    icon: WandSparkles,
    canOpen: (capabilities) => capabilities.can_use_skills === true,
    matchesPath: (pathname) => matchesPrefix(pathname, '/skills'),
  },
  {
    id: 'vaults',
    to: '/vaults',
    labelKey: 'nav.abilities.vaults',
    icon: KeyRound,
    canOpen: (capabilities) => capabilities.can_use_vault_secrets === true,
    matchesPath: (pathname) => matchesPrefix(pathname, '/vaults'),
  },
] as const;

export function visibleAbilityEntries(
  capabilities: Partial<InstanceCapabilities>,
): AbilityEntry[] {
  return ABILITY_ENTRIES.filter((entry) => entry.canOpen(capabilities));
}

export function activeAbilityEntry(pathname: string): AbilityEntry | null {
  return ABILITY_ENTRIES.find((entry) => entry.matchesPath(pathname)) ?? null;
}

export function isAbilityPath(pathname: string): boolean {
  return activeAbilityEntry(pathname) !== null;
}

export function firstAbilityPath(
  capabilities: Partial<InstanceCapabilities>,
): string | null {
  return visibleAbilityEntries(capabilities)[0]?.to ?? null;
}

/**
 * Route-level capability gate for the Abilities paths enforced by AppShell.
 * Viewers (`can_read_instance: true`) may open bare `/agents` (Intelligence in
 * viewer mode) and `/contacts` / `/contacts/:handle`, while `/harness`,
 * `/skills`, and `/vaults` keep their stricter resource/chat gates.
 */
export function isAbilityRouteDenied(
  pathname: string,
  capabilities: Partial<InstanceCapabilities>,
): boolean {
  if (matchesPrefix(pathname, '/agents')) {
    return capabilities.can_use_agents !== true && capabilities.can_read_instance !== true;
  }
  if (matchesPrefix(pathname, '/contacts')) {
    return capabilities.can_read_instance !== true && capabilities.is_instance_owner !== true;
  }
  if (matchesPrefix(pathname, '/harness')) {
    return capabilities.can_chat !== true || capabilities.can_use_agents !== true;
  }
  if (matchesPrefix(pathname, '/skills')) {
    return capabilities.can_use_skills !== true;
  }
  if (matchesPrefix(pathname, '/vaults')) {
    return capabilities.can_use_vault_secrets !== true;
  }
  return false;
}
