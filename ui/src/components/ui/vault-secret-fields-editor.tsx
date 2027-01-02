import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useApi, type VaultFieldType, type VaultFieldsBatchPayload, type VaultSecret } from '@/context/ApiContext';
import { sealBlindBox, standardCreateBlindBoxContext } from '@/lib/vaultCrypto';
import { vaultErrorMessage } from '@/lib/vaultErrors';
import { useProtectedVault } from '@/lib/useProtectedVault';
import { vaultEntryIssue } from '@/lib/vaultEntry';
import { openVaultsInBrowser, useVaultPasskeyHandoff } from '@/lib/vaultBrowserHandoff';
import { isVaultTotpField, vaultDefaultField, vaultFieldNameIssue, vaultFieldNames, vaultMaxFields, vaultRecordName } from '@/lib/vaultFields';
import { isTotpFieldName, isTotpUriValue, parseTotpInput } from '@/lib/vaultTotp';
import { isAvaultAuthorizationRequired } from '@/lib/useAvaultAuthorization';
import { AvaultAuthorizationNotice } from './avault-authorization-notice';
import { Button } from './button';
import {
  VaultFieldList,
  VaultFieldNameRule,
  VaultFieldReferences,
  VaultFieldRemoveConfirm,
  VaultFieldRow,
  VaultFieldsHeader,
  VaultTotpQrButton,
} from './vault-field-list';
import { TotpLivePreviewCard } from './vault-totp-reveal-dialog';
import { VaultProtectedUnlock } from './vault-protected-unlock';
import { VaultGenerateControl, VaultGeneratedBadge } from './vault-generate';
import { VaultGeneratedOrigins } from './vault-generated-origin';
import { DEFAULT_PASSWORD_RECIPE, type GenerateRecipe } from '@/lib/vaultGenerate';

/** The generator key of the field being added (saved fields use their own names). */
const NEW_FIELD = Symbol('new-field');

type DraftReconciliation = {
  drafts: Map<string, string>;
  generated: Set<string>;
  recipes: Map<string, GenerateRecipe>;
  removed: string[];
  /** Where a field's draft went: its label under the new truth, or null when its record is gone. */
  rekey: (name: string) => string | null;
};

function reconcileDrafts(
  previous: VaultSecret,
  next: VaultSecret,
  drafts: ReadonlyMap<string, string>,
  generated: ReadonlySet<string>,
  recipes: ReadonlyMap<string, GenerateRecipe>,
): DraftReconciliation {
  // Labels can move between bare-default and dotted-extra records. Preserve drafts only for
  // the same record role, never by reusing a label that now identifies a different record.
  // A draft's generated mark and generator settings go wherever the draft goes.
  const previousDefault = vaultDefaultField(previous);
  const nextDefault = vaultDefaultField(next);
  const nextExtras = new Set(vaultFieldNames(next).filter((field) => field !== nextDefault));
  const rekey = (name: string) => (name === previousDefault ? nextDefault : nextExtras.has(name) ? name : null);
  const reconciled = new Map<string, string>();
  const removed: string[] = [];
  for (const [name, value] of drafts) {
    const key = rekey(name);
    if (key !== null) reconciled.set(key, value);
    else if (value) removed.push(name);
  }
  const marks = new Set<string>();
  for (const name of generated) {
    const key = rekey(name);
    if (key !== null && reconciled.get(key)) marks.add(key);
  }
  const settings = new Map<string, GenerateRecipe>();
  for (const [name, recipe] of recipes) {
    const key = rekey(name);
    if (key !== null) settings.set(key, recipe);
  }
  return { drafts: reconciled, generated: marks, recipes: settings, removed, rekey };
}

/** The same final-layout constraints apply to rendered drafts and every pre-seal attempt.
 * Removed extras free capacity, but not their names: backend changes/removals are disjoint. */
function fieldEditLayout(truth: VaultSecret, finalDefault: string, newField: string | null, removed: readonly string[]) {
  const defaultField = vaultDefaultField(truth);
  const names = vaultFieldNames(truth);
  const extras = names.filter((field) => field !== defaultField);
  const labelIssue = vaultFieldNameIssue(finalDefault, newField === null ? extras : [...extras, newField]);
  const newIssue = newField === null ? null : vaultFieldNameIssue(newField, [...extras, finalDefault]);
  const keptCount = names.filter((field) => !removed.includes(field)).length;
  const count = keptCount + (newField === null ? 0 : 1);
  const maxFields = vaultMaxFields(truth.protection);
  const overLimit = count > maxFields;
  const invalidRemoval = removed.some((field) => !extras.includes(field) || field === finalDefault);
  return { labelIssue, newIssue, keptCount, count, maxFields, overLimit,
    valid: labelIssue === null && newIssue === null && !invalidRemoval && !overLimit };
}

/** What the edit dialog's Save calls: commit every field change at once, or nothing. */
export type VaultFieldsCommit = {
  /** Whether anything is waiting to be saved. */
  dirty: () => boolean;
  /** Writes all changes in one atomic request; resolves true when there was nothing to do or
   *  the server accepted them, false when they were not written (the error is shown here). */
  commit: () => Promise<boolean>;
};

/**
 * The fields of an existing static secret (ui/design: vault/generate-secret). Every change —
 * a new value, the default field's new name, an added field, a removed field — is a draft until
 * the dialog's Save, which commits them all in one atomic request (POST …/fields); Cancel drops
 * them. There is no Save per row.
 *
 * Each value, the new field's included, has the generator beside it (the same control as the add
 * dialog's): it puts a fresh value in that field's draft and marks it generated until it is typed
 * over or saved. The mark is a flag, never a copy of the value, so it follows the draft through a
 * refetch and is cleared with it, including when sealing a Protected value clears the drafts.
 */
export function VaultSecretFieldsEditor({
  secret, disabled, totpSupported = false, onBusyChange, commitRef, onChange,
}: {
  secret: VaultSecret;
  disabled: boolean;
  /** Whether TOTP 2FA fields are supported for this secret's protection tier on this instance. */
  totpSupported?: boolean;
  onBusyChange: (busy: boolean) => void;
  /** Filled with this editor's commit, for the dialog's Save. */
  commitRef: { current: VaultFieldsCommit | null };
  /** Reports whether there are changes and whether they can be saved as they stand. */
  onChange?: (state: { dirty: boolean; valid: boolean }) => void;
}) {
  const { t } = useTranslation();
  const api = useApi();
  const vault = useProtectedVault();
  const { refresh } = vault;
  const [current, setCurrent] = useState(secret);
  const currentRef = useRef(secret);
  const truthRevisionRef = useRef(0);
  const initialSecretRef = useRef(secret);
  const [drafts, setDraftsState] = useState<Map<string, string>>(() => new Map());
  const draftsRef = useRef<Map<string, string>>(new Map());
  const [defaultLabel, setDefaultLabel] = useState(vaultDefaultField(secret));
  const defaultLabelDirtyRef = useRef(false);
  const [newField, setNewField] = useState<string | null>(null);
  const [newValue, setNewValue] = useState('');
  const [newFieldType, setNewFieldType] = useState<VaultFieldType>('secret');
  // A type chosen by hand is never changed by what is typed after; until then a 2FA name or a
  // pasted otpauth://totp/ URI marks the new field, and editing that away unmarks it.
  const [newFieldTypeManual, setNewFieldTypeManual] = useState(false);
  // Saved fields whose type was tapped by hand in this dialog, and so no longer follow what is typed.
  const [manualTypeFields, setManualTypeFields] = useState<Set<string>>(() => new Set());
  const [fieldTypeOverrides, setFieldTypeOverrides] = useState<Map<string, VaultFieldType>>(() => new Map());
  const [pendingUnmarkField, setPendingUnmarkField] = useState<string | null>(null);
  // Saved extra fields the user removed in this dialog; they go with the Save.
  const [removed, setRemoved] = useState<string[]>([]);
  const [focusedName, setFocusedName] = useState<'default' | 'new' | null>(null);
  // Fields whose draft the generator made, the generator's settings per field, and which popup is open.
  const [generated, setGeneratedState] = useState<Set<string>>(() => new Set());
  const generatedRef = useRef<Set<string>>(new Set());
  const [recipes, setRecipesState] = useState<Map<string, GenerateRecipe>>(() => new Map());
  const recipesRef = useRef<Map<string, GenerateRecipe>>(new Map());
  const [newGenerated, setNewGenerated] = useState(false);
  const [newRecipe, setNewRecipe] = useState<GenerateRecipe>(DEFAULT_PASSWORD_RECIPE);
  const [generatorOpen, setGeneratorOpen] = useState<string | typeof NEW_FIELD | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The last write failed because avault needs its one-time Keychain authorization.
  const [needsAvaultAuthorization, setNeedsAvaultAuthorization] = useState(false);
  const [saved, setSaved] = useState(false);
  const [draftNotice, setDraftNotice] = useState<string | null>(null);
  const fields = vaultFieldNames(current);
  const defaultField = vaultDefaultField(current);
  const isProtected = current.protection === 'protected';
  // Re-render when a failed in-app passkey step moves the desktop app to the browser hand-off.
  useVaultPasskeyHandoff();
  const entryIssue = vaultEntryIssue();
  const locked = disabled || busy;
  const fieldsCorrupt = current.fields_state === 'corrupt';
  const fieldMutationLocked = locked || fieldsCorrupt;
  const canWriteValue = !isProtected || (!entryIssue && vault.status === 'unlocked');

  useEffect(() => {
    if (isProtected && !entryIssue) void refresh();
  }, [isProtected, entryIssue, refresh]);

  const hasErrorCode = (result: unknown, code: string): boolean =>
    typeof result === 'object' && result !== null && 'code' in result && result.code === code;
  const conflict = () => new Error(t('vaults.fields.recordConflict'));
  const updateDrafts = useCallback((next: Map<string, string>) => {
    draftsRef.current = next;
    setDraftsState(next);
  }, []);
  const updateGenerated = useCallback((next: Set<string>) => {
    generatedRef.current = next;
    setGeneratedState(next);
  }, []);
  const updateRecipes = useCallback((next: Map<string, GenerateRecipe>) => {
    recipesRef.current = next;
    setRecipesState(next);
  }, []);
  const applyTruth = useCallback((next: VaultSecret, ownRename = false) => {
    const previous = currentRef.current;
    currentRef.current = next;
    truthRevisionRef.current += 1;
    setCurrent(next);
    const nextDefault = vaultDefaultField(next);
    if (ownRename || !defaultLabelDirtyRef.current) {
      setDefaultLabel(nextDefault);
    }
    if (ownRename) defaultLabelDirtyRef.current = false;
    // A staged removal another write already did (or that became the default) is no longer ours to send.
    const nextNames = vaultFieldNames(next);
    setRemoved((staged) => {
      const kept = staged.filter((field) => nextNames.includes(field) && field !== nextDefault);
      return kept.length === staged.length ? staged : kept;
    });
    const reconciled = reconcileDrafts(previous, next, draftsRef.current, generatedRef.current, recipesRef.current);
    updateDrafts(reconciled.drafts);
    updateGenerated(reconciled.generated);
    updateRecipes(reconciled.recipes);
    // An open popup stays with its record, as the draft does (a renamed default moves it; a label
    // that now names a different record must not inherit it), and closes when the record is gone.
    setGeneratorOpen((open) => (open === null || open === NEW_FIELD ? open : reconciled.rekey(open)));
    // Reconcile staged field_type overrides and pending unmark confirmations across remote renames/removals.
    setFieldTypeOverrides((prev) => {
      if (prev.size === 0) return prev;
      const nextOverrides = new Map<string, VaultFieldType>();
      for (const [name, override] of prev) {
        const key = reconciled.rekey(name);
        if (key === null) continue;
        const baseType: VaultFieldType = isVaultTotpField(next, key) ? 'totp' : 'secret';
        if (override !== baseType) nextOverrides.set(key, override);
      }
      return nextOverrides;
    });
    setManualTypeFields((prev) => {
      if (prev.size === 0) return prev;
      const kept = new Set<string>();
      for (const name of prev) {
        const key = reconciled.rekey(name);
        if (key !== null) kept.add(key);
      }
      return kept;
    });
    setPendingUnmarkField((pending) => {
      if (pending === null) return null;
      const key = reconciled.rekey(pending);
      return key !== null && isVaultTotpField(next, key) ? key : null;
    });
    if (reconciled.removed.length > 0) {
      setDraftNotice(t('vaults.fields.draftsDropped', { fields: reconciled.removed.join(', ') }));
    } else {
      setDraftNotice(null);
    }
  }, [t, updateDrafts, updateGenerated, updateRecipes]);

  const refetchSequenceRef = useRef(0);
  const invalidatePendingRefetches = useCallback(() => {
    refetchSequenceRef.current += 1;
  }, []);
  type RefetchResult = {
    status: 'applied' | 'superseded' | 'missing';
    entry: VaultSecret | null;
  };
  /** `pressed`: a save is held until this is answered, so it does not wait for a lost line. */
  const refetch = useCallback(async (pressed = false): Promise<RefetchResult> => {
    const sequence = ++refetchSequenceRef.current;
    try {
      const result = await api.listVaultSecrets({ cache: false, ...(pressed ? { unanswered: 'fail' as const } : {}) });
      const next = result.secrets.find((entry) => entry.name === currentRef.current.name) ?? null;
      if (sequence !== refetchSequenceRef.current) return { status: 'superseded', entry: next };
      if (!next) return { status: 'missing', entry: null };
      applyTruth(next);
      return { status: 'applied', entry: next };
    } catch (refetchError) {
      if (sequence !== refetchSequenceRef.current) return { status: 'superseded', entry: null };
      throw refetchError;
    }
  }, [api, applyTruth]);

  const handleRefetchResult = useCallback((result: RefetchResult) => {
    if (result.status === 'missing') setError(t('errors.secret_not_found'));
  }, [t]);

  const surfaceRefetchError = useCallback((refetchError: unknown) => {
    setError(vaultErrorMessage(t, refetchError, t('vaults.dialog.errors.updateFailed')));
  }, [t]);

  useEffect(() => {
    const refreshFromEvent = () => {
      void refetch().then(handleRefetchResult).catch(surfaceRefetchError);
    };
    const disconnect = api.connectWorkbenchEvents({
      onConnected: refreshFromEvent,
      onVaultsUpdated: (data) => {
        if (!data.secret_name || data.secret_name === currentRef.current.name) refreshFromEvent();
      },
    });
    return () => disconnect?.();
  }, [api, refetch, handleRefetchResult, surfaceRefetchError]);

  useEffect(() => {
    if (secret === initialSecretRef.current) return;
    initialSecretRef.current = secret;
    // Parent updates are only a signal to read server truth; the mounted editor
    // never adopts the prop directly.
    if (secret.name !== currentRef.current.name) return;
    void refetch().then(handleRefetchResult).catch(surfaceRefetchError);
  }, [secret, refetch, handleRefetchResult, surfaceRefetchError]);

  useEffect(() => () => {
    refetchSequenceRef.current += 1;
  }, []);

  /** Resolves true once the server accepted the write and its result became the editor's truth. */
  const mutate = async (
    operation: () => Promise<{ ok: boolean; secret?: VaultSecret; message?: string; code?: string }>,
    renamed = false,
    operationRefetched: () => boolean = () => false,
  ): Promise<boolean> => {
    if (locked) return false;
    const writeStartTruthRevision = truthRevisionRef.current;
    const writeStartSequence = refetchSequenceRef.current;
    let accepted = false;
    setBusy(true);
    onBusyChange(true);
    setError(null);
    setNeedsAvaultAuthorization(false);
    setSaved(false);
    setDraftNotice(null);
    try {
      const result = await operation();
      if (!result.ok || !result.secret) {
        throw Object.assign(new Error(vaultErrorMessage(t, result, t('vaults.dialog.errors.updateFailed'))), { code: result.code });
      }
      const next = result.secret;
      const needsCatchup = (
        refetchSequenceRef.current !== writeStartSequence
        || truthRevisionRef.current !== writeStartTruthRevision
      ) && !operationRefetched();
      invalidatePendingRefetches();
      applyTruth(next, renamed);
      setSaved(true);
      accepted = true;
      if (needsCatchup) {
        try {
          const refreshed = await refetch(true);
          if (refreshed.status === 'missing') {
            setError(t('errors.secret_not_found'));
          }
        } catch (catchupError) {
          surfaceRefetchError(catchupError);
        }
      }
    } catch (err) {
      if (hasErrorCode(err, 'secret_conflict')) {
        try {
          const refreshed = await refetch(true);
          if (refreshed.status === 'missing') {
            setError(t('errors.secret_not_found'));
          } else {
            setError(t('vaults.fields.secretConflict'));
          }
        } catch (refreshError) {
          setError(vaultErrorMessage(t, refreshError, t('vaults.dialog.errors.updateFailed')));
        }
      } else if (isAvaultAuthorizationRequired(err)) {
        setNeedsAvaultAuthorization(true);
      } else {
        setError(vaultErrorMessage(t, err, t('vaults.dialog.errors.updateFailed')));
      }
    } finally {
      setBusy(false);
      onBusyChange(false);
    }
    return accepted;
  };

  /** Seal one value for `record`: in the sandbox for Protected (it clears the page's copy through
   *  `clear`), as a blind box to avault for Standard. */
  const sealFor = async (record: string, value: string, clear: () => void) => {
    if (isProtected) {
      const sealed = await vault.sealValue(record, 'static', { valueRef: { current: value }, clear });
      return { sealed: sealed.envelope };
    }
    return { blind_box: await sealBlindBox(value, await api.getVaultPubkey(), standardCreateBlindBoxContext(record)) };
  };

  // One commit for the whole dialog: rename the default field, write every new value (under the
  // final labels), add the new field, remove the removed ones — all or nothing. The values are
  // captured once and kept only until the request settles, which allows exactly one re-seal if the
  // server reports that a record's name changed meanwhile.
  const commitAll = async (): Promise<boolean> => {
    if (fieldsCorrupt || locked || !valid) return false;
    const captured = new Map<string, string>();
    for (const [field, value] of draftsRef.current) if (value && !removed.includes(field)) captured.set(field, value);
    const adding = newField !== null && newValue ? { field: newField, value: newValue, fieldType: newFieldType } : null;
    // The default field as the user saw it: its draft follows the default, any other draft must
    // stay an extra field (if another write made it the default meanwhile, that is a conflict).
    const capturedDefault = vaultDefaultField(currentRef.current);
    const renameTo = defaultLabel !== capturedDefault ? defaultLabel : null;
    const removing = [...removed];
    const typeChanges = new Map(fieldTypeOverrides);
    for (const removedField of removing) typeChanges.delete(removedField);
    if (!captured.size && !adding && !renameTo && !removing.length && !typeChanges.size) return true;
    const clearAll = () => {
      updateDrafts(new Map());
      setNewValue('');
      updateGenerated(new Set());
      setNewGenerated(false);
    };
    let refetchedForRetry = false;
    const write = async (truth: VaultSecret) => {
      const oldDefault = vaultDefaultField(truth);
      const finalDefault = renameTo ?? oldDefault;
      const names = vaultFieldNames(truth);
      const layout = fieldEditLayout(truth, finalDefault, adding?.field ?? null, removing);
      if (layout.overLimit) throw new Error(t('errors.too_many_fields'));
      if (!layout.valid) throw conflict();
      const values: NonNullable<VaultFieldsBatchPayload['values']> = [];
      const entries: Array<readonly [string, string]> = [];
      for (const [field, value] of captured) {
        if (field === capturedDefault) {
          entries.push([finalDefault, value]);
        } else {
          if (field === oldDefault || !names.includes(field)) throw conflict();
          entries.push([field, value]);
        }
      }
      if (adding) entries.push([adding.field, adding.value]);
      for (const [field, value] of entries) {
        const record = vaultRecordName(truth.name, field, finalDefault);
        values.push({ field, record, ...(await sealFor(record, value, clearAll)) });
      }
      const fieldTypesPayload: Record<string, VaultFieldType> = {};
      if (totpSupported) {
        for (const [field, nextType] of typeChanges) {
          const targetField = field === capturedDefault ? finalDefault : field;
          fieldTypesPayload[targetField] = nextType;
        }
        if (adding && adding.fieldType === 'totp') {
          fieldTypesPayload[adding.field] = 'totp';
        }
      }
      try {
        return await api.updateVaultSecretFields(truth.name, {
          expected_updated_at: truth.updated_at,
          ...(renameTo ? { default_field: renameTo } : {}),
          values,
          remove: removing,
          ...(Object.keys(fieldTypesPayload).length > 0 ? { field_types: fieldTypesPayload } : {}),
        }, { handleError: false });
      } catch (writeError) {
        if (hasErrorCode(writeError, 'record_mismatch')) return { ok: false, code: 'record_mismatch' };
        if (isProtected && hasErrorCode(writeError, 'vault_already_initialized')) {
          return { ok: false, code: 'vault_already_initialized' };
        }
        throw writeError;
      }
    };
    try {
      return await mutate(async () => {
        let result = await write(currentRef.current);
        if (hasErrorCode(result, 'record_mismatch')) {
          refetchedForRetry = true;
          const refreshed = await refetch(true);
          if (!refreshed.entry) {
            setError(t('errors.secret_not_found'));
            return { ok: false, code: 'secret_not_found' };
          }
          result = await write(refreshed.entry);
          if (hasErrorCode(result, 'record_mismatch')) throw conflict();
        }
        if (isProtected && hasErrorCode(result, 'vault_already_initialized')) {
          await vault.discardAndRefresh?.();
          setError(t('vaults.protectedUnlock.errors.alreadyInitialized'));
          return result;
        }
        if (result.ok && result.secret) {
          clearAll();
          setNewField(null);
          setNewFieldType('secret');
          setNewFieldTypeManual(false);
          setFieldTypeOverrides(new Map());
          setManualTypeFields(new Set());
          setRemoved([]);
        }
        return result;
      }, Boolean(renameTo), () => refetchedForRetry);
    } finally {
      captured.clear();
    }
  };

  const removeSavedField = (field: string) => {
    if (fieldsCorrupt) return;
    // The field's draft is kept, so Undo brings it back as it was; Save skips it while staged.
    setRemoved((current) => (current.includes(field) ? current : [...current, field]));
  };
  const discardNewField = () => {
    setNewField(null);
    setNewValue('');
    setNewFieldType('secret');
    setNewFieldTypeManual(false);
    setNewGenerated(false);
    setGeneratorOpen((open) => (open === NEW_FIELD ? null : open));
  };
  /** A saved field's new draft: typed (clears the generated mark) or generated (sets it). */
  const setDraft = (field: string, value: string, fromGenerator: boolean) => {
    updateDrafts(new Map(draftsRef.current).set(field, value));
    const marks = new Set(generatedRef.current);
    if (fromGenerator) marks.add(field);
    else marks.delete(field);
    updateGenerated(marks);
  };

  // Names are checked against the names the secret will have after Save: the default's new label,
  // the other fields, and the field being added.
  const layout = fieldEditLayout(current, defaultLabel, newField, removed);
  const { labelIssue, newIssue, keptCount } = layout;
  const focusedIssue = focusedName === 'default' ? labelIssue : focusedName === 'new' ? newIssue : null;
  const showNameRule = focusedName !== null && focusedIssue !== 'nameInvalid' && focusedIssue !== 'nameTaken';
  const effectiveFieldType = (field: string): VaultFieldType =>
    fieldTypeOverrides.get(field) ?? (isVaultTotpField(current, field) ? 'totp' : 'secret');
  const applySavedFieldType = (field: string, nextType: VaultFieldType) => {
    const baseType: VaultFieldType = isVaultTotpField(current, field) ? 'totp' : 'secret';
    setFieldTypeOverrides((prev) => {
      const next = new Map(prev);
      if (nextType === baseType) next.delete(field);
      else next.set(field, nextType);
      return next;
    });
  };
  const toggleSavedFieldType = (field: string) => {
    setManualTypeFields((prev) => new Set(prev).add(field));
    const baseType: VaultFieldType = isVaultTotpField(current, field) ? 'totp' : 'secret';
    const currentEffective = effectiveFieldType(field);
    if (baseType === 'totp' && currentEffective === 'totp') {
      // Un-marking a saved TOTP field exposes its raw seed to vault run/inject and expires grants:
      // ask for explicit inline confirmation first.
      setPendingUnmarkField((prev) => (prev === field ? null : field));
      return;
    }
    setPendingUnmarkField((prev) => (prev === field ? null : prev));
    applySavedFieldType(field, currentEffective === 'totp' ? 'secret' : 'totp');
  };
  /** The new field's type once its name or value changed: followed unless it was chosen by hand. */
  const autoNewFieldType = (name: string, value: string) => {
    if (!totpSupported || newFieldTypeManual) return;
    setNewFieldType(isTotpFieldName(name) || isTotpUriValue(value) ? 'totp' : 'secret');
  };
  /** A saved plain field turns 2FA when its renamed default name or its pasted draft says so, and
   *  back when neither does. A saved 2FA field is never unmarked by typing, nor one tapped by hand. */
  const autoSavedFieldType = (field: string, label: string, draft: string) => {
    if (!totpSupported || manualTypeFields.has(field) || isVaultTotpField(current, field)) return;
    applySavedFieldType(field, isTotpFieldName(label) || isTotpUriValue(draft) ? 'totp' : 'secret');
  };
  const totpDraftValid = (raw: string): boolean => {
    if (!raw.trim()) return true;
    try {
      const parsed = parseTotpInput(raw);
      parsed.secret.fill(0);
      return true;
    } catch {
      return false;
    }
  };
  const hasTypeChanges = totpSupported && [...fieldTypeOverrides.keys()].some((field) => !removed.includes(field));
  // Any field converted from regular -> TOTP MUST provide a valid non-empty TOTP seed draft so we
  // never mark an unverified regular password as TOTP. Existing TOTP fields only validate non-empty drafts.
  const totpDraftsOk = !totpSupported || (
    fields.every((field) => {
      if (removed.includes(field)) return true;
      if (effectiveFieldType(field) !== 'totp') return true;
      const draftVal = drafts.get(field) ?? '';
      if (!isVaultTotpField(current, field)) {
        return Boolean(draftVal.trim()) && totpDraftValid(draftVal);
      }
      return totpDraftValid(draftVal);
    }) &&
    (newField === null || newFieldType !== 'totp' || (Boolean(newValue.trim()) && totpDraftValid(newValue)))
  );
  const renaming = defaultLabel !== defaultField;
  const hasValues = [...drafts].some(([field, value]) => Boolean(value) && !removed.includes(field));
  const dirty = hasValues || renaming || removed.length > 0 || hasTypeChanges || (newField !== null && (Boolean(newValue) || Boolean(newField)));
  // Corrupt field metadata blocks field changes, not the dialog: with nothing drafted here its
  // Save still saves description, tags and policy.
  const valid = !dirty || (!fieldsCorrupt
    && layout.valid
    && totpDraftsOk
    && (newField === null || Boolean(newValue))
    && (!(hasValues || (newField !== null && newValue)) || canWriteValue));
  // The latest commit for the dialog's Save, refreshed after every render.
  useLayoutEffect(() => {
    commitRef.current = { dirty: () => dirty, commit: commitAll };
  });
  useEffect(() => {
    onChange?.({ dirty, valid });
  }, [onChange, dirty, valid]);

  return (
    <div className="flex flex-col gap-2" onKeyDown={(event) => {
      // Enter in a field input doesn't submit the dialog; its Save button does.
      if (event.key === 'Enter' && event.target instanceof HTMLInputElement) event.preventDefault();
    }}>
      <VaultGeneratedOrigins secret={current} hidden={removed} />
      <VaultFieldsHeader count={layout.count} note={t('vaults.fields.editHelp')} />
      {layout.overLimit && <p role="alert" className="text-xs text-destructive-ink">{t('errors.too_many_fields')}</p>}
      {draftNotice && (
        <p role="status" className="text-xs text-muted">{draftNotice}</p>
      )}
      {fieldsCorrupt && (
        <p role="alert" className="text-xs text-destructive-ink">{t('errors.fields_corrupt')}</p>
      )}
      <VaultFieldList
        onAdd={() => {
          setNewField('');
          setNewFieldTypeManual(false);
        }}
        addDisabled={fieldMutationLocked || newField !== null || keptCount >= layout.maxFields}
      >
        {fields.filter((field) => !removed.includes(field)).map((field) => {
          const isDefault = field === defaultField;
          const isTotp = totpSupported && effectiveFieldType(field) === 'totp';
          const draft = drafts.get(field) ?? '';
          const renamingRow = isDefault && renaming;
          return (
            <VaultFieldRow
              key={field}
              field={field}
              isDefault={isDefault}
              isTotp={isTotp}
              onToggleTotp={totpSupported ? () => toggleSavedFieldType(field) : undefined}
              name={isDefault ? {
                editable: true,
                value: defaultLabel,
                label: t('vaults.fields.defaultName'),
                onChange: (next) => {
                  defaultLabelDirtyRef.current = true;
                  setDefaultLabel(next);
                  // Only a renamed label says anything: the saved name was never typed here.
                  autoSavedFieldType(field, next === defaultField ? '' : next, draft);
                },
                onFocus: () => setFocusedName('default'),
                onBlur: () => setFocusedName(null),
              } : { editable: false, title: t('vaults.fields.extraNotRenamable') }}
              value={{
                value: draft,
                label: t('vaults.fields.value', { field }),
                placeholder: isTotp ? t('vaults.totp.inputPlaceholder') : t('vaults.fields.replacePlaceholder'),
                onChange: (next) => {
                  setDraft(field, next, false);
                  autoSavedFieldType(field, renamingRow && defaultLabel !== defaultField ? defaultLabel : '', next);
                },
                forceReveal: !isTotp && generatorOpen === field,
                generated: !isTotp && Boolean(draft) && generated.has(field),
              }}
              action={
                isTotp ? (
                  <VaultTotpQrButton
                    disabled={fieldMutationLocked}
                    onDecoded={(decoded) => {
                      setError(null);
                      setDraft(field, decoded, false);
                    }}
                    onError={(message) => setError(message)}
                  />
                ) : undefined
              }
              note={
                pendingUnmarkField === field ? (
                  <div
                    role="alert"
                    className="flex flex-col gap-2 rounded-lg border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-foreground"
                  >
                    <span className="font-semibold text-destructive-ink">
                      {t('vaults.totp.unmarkConfirmTitle', { field })}
                    </span>
                    <span className="text-muted">{t('vaults.totp.unmarkConfirmBody')}</span>
                    <div className="flex flex-wrap items-center gap-2">
                      <Button
                        type="button"
                        variant="destructive"
                        size="xs"
                        disabled={fieldMutationLocked}
                        onClick={() => {
                          setPendingUnmarkField(null);
                          applySavedFieldType(field, 'secret');
                        }}
                      >
                        {t('vaults.totp.unmarkConfirmAction')}
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        disabled={fieldMutationLocked}
                        onClick={() => setPendingUnmarkField(null)}
                      >
                        {t('vaults.totp.unmarkCancelAction')}
                      </Button>
                    </div>
                  </div>
                ) : isTotp && draft ? (
                  <TotpLivePreviewCard rawValue={draft} />
                ) : isTotp && !isVaultTotpField(current, field) ? (
                  <p role="alert" className="rounded-lg border border-gold/40 bg-gold/10 px-3 py-2 text-xs text-gold-ink">
                    {t('vaults.totp.requireSeedHint')}
                  </p>
                ) : draft && generated.has(field) && generatorOpen !== field ? (
                  <VaultGeneratedBadge />
                ) : undefined
              }
              wrapValue={(input) => (
                <VaultGenerateControl
                  hidden={isTotp}
                  recipe={recipes.get(field) ?? DEFAULT_PASSWORD_RECIPE}
                  onRecipeChange={(next) => updateRecipes(new Map(recipesRef.current).set(field, next))}
                  onValue={(next) => setDraft(field, next, true)}
                  open={generatorOpen === field}
                  onOpenChange={(open) => setGeneratorOpen(open ? field : null)}
                  triggerOutside
                  disabled={fieldMutationLocked}
                >
                  {input}
                </VaultGenerateControl>
              )}
              remove={isDefault ? undefined : {
                label: t('vaults.fields.remove', { field }),
                confirm: <VaultFieldRemoveConfirm field={field} revokesGrants />,
                // Staged: the field goes with the dialog's Save, not now.
                onRemove: () => removeSavedField(field),
              }}
              issue={renamingRow ? labelIssue : null}
              disabled={fieldMutationLocked}
            />
          );
        })}
        {newField !== null && (
          <VaultFieldRow
            field={newField || t('vaults.fields.newName')}
            isDefault={false}
            isTotp={totpSupported && newFieldType === 'totp'}
            onToggleTotp={totpSupported ? () => {
              setNewFieldType((prev) => (prev === 'totp' ? 'secret' : 'totp'));
              setNewFieldTypeManual(true);
              setNewGenerated(false);
            } : undefined}
            name={{
              editable: true,
              value: newField,
              label: t('vaults.fields.newName'),
              onChange: (next) => {
                setNewField(next);
                autoNewFieldType(next, newValue);
              },
              onFocus: () => setFocusedName('new'),
              onBlur: () => setFocusedName(null),
              autoFocus: true,
            }}
            value={{
              value: newValue,
              label: t('vaults.fields.newValue'),
              placeholder: totpSupported && newFieldType === 'totp' ? t('vaults.totp.inputPlaceholder') : t('vaults.dialog.valuePlaceholder'),
              onChange: (next) => {
                setNewValue(next);
                setNewGenerated(false);
                autoNewFieldType(newField ?? '', next);
              },
              forceReveal: !(totpSupported && newFieldType === 'totp') && generatorOpen === NEW_FIELD,
              generated: !(totpSupported && newFieldType === 'totp') && Boolean(newValue) && newGenerated,
            }}
            action={
              totpSupported && newFieldType === 'totp' ? (
                <VaultTotpQrButton
                  disabled={fieldMutationLocked}
                  onDecoded={(decoded) => {
                    setError(null);
                    setNewValue(decoded);
                    setNewGenerated(false);
                  }}
                  onError={(message) => setError(message)}
                />
              ) : undefined
            }
            note={
              totpSupported && newFieldType === 'totp' ? (
                <TotpLivePreviewCard rawValue={newValue} />
              ) : newValue && newGenerated && generatorOpen !== NEW_FIELD ? (
                <VaultGeneratedBadge />
              ) : undefined
            }
            wrapValue={(input) => (
              <VaultGenerateControl
                hidden={totpSupported && newFieldType === 'totp'}
                recipe={newRecipe}
                onRecipeChange={setNewRecipe}
                onValue={(next) => {
                  setNewValue(next);
                  setNewGenerated(true);
                }}
                open={generatorOpen === NEW_FIELD}
                onOpenChange={(open) => setGeneratorOpen(open ? NEW_FIELD : null)}
                triggerOutside
                disabled={fieldMutationLocked}
              >
                {input}
              </VaultGenerateControl>
            )}
            remove={{ label: t('vaults.fields.discardNew'), onRemove: discardNewField }}
            // An empty new row is skipped by Save only while nothing else changed; then its blank
            // name is no error, and leaving it says nothing (and moves nothing). Once it blocks Save
            // (it has a value, or other changes make it count), the error shows at once, not on blur.
            issue={newIssue === 'nameRequired' && !newValue && !dirty ? null : newIssue}
            disabled={fieldMutationLocked}
          />
        )}
      </VaultFieldList>
      {removed.length > 0 ? (
        <p role="status" className="flex flex-wrap items-center gap-x-2 text-xs text-muted">
          {t('vaults.fields.removeOnSave', { fields: removed.join(', ') })}
          <Button type="button" variant="ghost" size="xs" className="h-6 px-1.5" disabled={fieldMutationLocked} onClick={() => setRemoved([])}>
            {t('vaults.fields.undoRemove')}
          </Button>
        </p>
      ) : null}
      <VaultFieldNameRule shown={showNameRule} />
      <VaultFieldReferences secretName={current.name} fields={fields} defaultField={defaultField} />
      {isProtected && <VaultProtectedUnlock warnDraftDiscard vault={vault} secretName={current.name}
        onContinueInBrowser={() => openVaultsInBrowser({ kind: 'edit', secretName: current.name })} />}
      {busy && <Loader2 className="size-4 animate-spin text-muted" />}
      {saved && <p role="status" className="text-xs text-mint-ink">{t('vaults.fields.saved')}</p>}
      {needsAvaultAuthorization && <AvaultAuthorizationNotice forceVisible />}
      {error && !(layout.overLimit && error === t('errors.too_many_fields')) && <p role="alert" className="text-xs text-destructive-ink">{error}</p>}
    </div>
  );
}
