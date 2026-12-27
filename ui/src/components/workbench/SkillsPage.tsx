import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Compass, Download, Info, Loader2, Lock, Plus, RefreshCw, Terminal, WandSparkles } from 'lucide-react';
import clsx from 'clsx';
import { useSearchParams } from 'react-router-dom';

import { ApiError, useApi } from '../../context/ApiContext';
import type { SkillBrief, SkillCheckItem, SkillScope, WorkbenchProject } from '../../context/ApiContext';
import { isAuthorizationRefusal } from '../../lib/apiClient/authRefusal';
import { useToast } from '../../context/ToastContext';
import { Button } from '../ui/button';
import { SearchBox } from '../ui/search-box';
import { SegmentedRadio } from '../ui/segmented';
import { WorkbenchPageHeader } from './WorkbenchPageHeader';
import { CapabilityTabs } from './CapabilityTabs';
import { SkillRow } from './skills/SkillRow';
import { SkillDetailPanel } from './skills/SkillDetailPanel';
import { ProjectPicker } from './skills/ProjectPicker';
import { AddSkillDialog } from './skills/AddSkillDialog';
import { BrowseRegistryDialog } from './skills/BrowseRegistryDialog';
import { McpHubSection, type McpHubHandle } from './skills/McpHubSection';
import { SectionLabel } from './skills/sectionLabel';
import { skillsLinkFromParams, type SkillsLink, type SkillsTab } from './skills/skillsLink';
import { errorMessage } from '@/lib/errorMessage';
import { Badge } from '../ui/badge';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';

const skillKey = (s: SkillBrief) => `${s.scope}:${s.name}`;

export const SkillsPage: React.FC = () => {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const { capabilities } = useInstanceAuthorization();
  const canManage = capabilities.can_use_skills;

  const [searchParams] = useSearchParams();
  const link = skillsLinkFromParams(searchParams);
  const [pageTab, setPageTab] = useState<SkillsTab>(link.tab);
  const [scope, setScope] = useState<SkillScope>(link.scope);
  const showMcp = pageTab === 'mcp';
  const [projects, setProjects] = useState<WorkbenchProject[]>([]);
  const [projectsState, setProjectsState] = useState<'loading' | 'loaded' | 'failed'>('loading');
  const [projectId, setProjectId] = useState<string | null>(link.project);
  const [skills, setSkills] = useState<SkillBrief[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [silentFolderError, setSilentFolderError] = useState<string | null>(null);
  const [notInstalled, setNotInstalled] = useState(false);
  const [installingAskill, setInstallingAskill] = useState(false);
  const [projectNoFolder, setProjectNoFolder] = useState(false);
  const [search, setSearch] = useState('');
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  // A `?skill=` link opens its skill once the list holds it; a click or a close replaces it.
  const [linkedSkill, setLinkedSkill] = useState<string | null>(link.skill);
  const [showAdd, setShowAdd] = useState(false);
  const [showBrowse, setShowBrowse] = useState(false);
  const [checkMap, setCheckMap] = useState<Record<string, SkillCheckItem>>({});
  const [updating, setUpdating] = useState(false);
  const mcpHub = useRef<McpHubHandle>(null);
  const [mcpRefreshing, setMcpRefreshing] = useState(false);

  // A link that changes while the page is open (arriving, or going away again on a bare
  // navigation) moves the view, one param at a time, so what the user clicked since stays.
  const [arrived, setArrived] = useState<SkillsLink>(link);
  if (link.tab !== arrived.tab || link.scope !== arrived.scope || link.project !== arrived.project || link.skill !== arrived.skill) {
    if (link.tab !== arrived.tab) setPageTab(link.tab);
    if (link.scope !== arrived.scope) setScope(link.scope);
    if (link.project && link.project !== arrived.project) setProjectId(link.project);
    if (link.skill !== arrived.skill) {
      setSelectedKey(null);
      setLinkedSkill(link.skill);
    }
    setArrived(link);
  }

  const activeProject = projects.find((p) => p.id === projectId) ?? null;
  // A folderless project can't hold project-scoped skills (askill needs a real
  // cwd), so the add/browse flows treat it as global-only: the add dialog drops
  // the project-scope option, and browse installs land in global.
  const projectHasFolder = Boolean(activeProject?.capabilities?.has_folder ?? activeProject?.folder_path);
  const projectCanManage = canManage && (scope !== 'project' || Boolean(activeProject?.capabilities?.can_chat));
  const addDialogProjectId = scope === 'project' && projectCanManage && projectHasFolder ? activeProject?.id : undefined;
  const browseScope: SkillScope = scope === 'project' && projectHasFolder ? 'project' : 'global';
  const browseProjectId = browseScope === 'project' ? activeProject?.id : undefined;

  const projectsReqRef = useRef(0);
  const refreshProjects = useCallback(async () => {
    const seq = (projectsReqRef.current += 1);
    setProjectsState((prev) => (prev === 'loaded' ? prev : 'loading'));
    try {
      const res = await api.listProjects(false, { quiet: true });
      if (seq !== projectsReqRef.current) return;
      if (!Array.isArray(res?.projects)) {
        throw new Error('Invalid projects list response');
      }
      setProjects(res.projects);
      setProjectId((prev) => prev ?? res.projects[0]?.id ?? null);
      setProjectsState('loaded');
    } catch (err) {
      if (seq !== projectsReqRef.current) return;
      if (isAuthorizationRefusal(err)) {
        setProjects([]);
        setProjectId(null);
      }
      setProjectsState('failed');
    }
  }, [api]);

  useEffect(() => {
    const seq = (projectsReqRef.current += 1);
    api
      .listProjects(false, { quiet: true })
      .then((res) => {
        if (seq !== projectsReqRef.current) return;
        if (!Array.isArray(res?.projects)) {
          throw new Error('Invalid projects list response');
        }
        setProjects(res.projects);
        setProjectId((prev) => prev ?? res.projects[0]?.id ?? null);
        setProjectsState('loaded');
      })
      .catch((err) => {
        if (seq !== projectsReqRef.current) return;
        if (isAuthorizationRefusal(err)) {
          setProjects([]);
          setProjectId(null);
        }
        setProjectsState('failed');
      });
  }, [api]);

  const listReq = useRef(0);
  const loadedTargetRef = useRef<string | null>(null);
  const [loadedTarget, setLoadedTarget] = useState<string | null>(null);
  const activeProjectId = scope === 'project' ? projectId : null;
  const target = scope === 'global' ? 'global' : `project:${activeProjectId ?? ''}`;
  const setTargetLoaded = useCallback((value: string | null) => { loadedTargetRef.current = value; setLoadedTarget(value); }, []);
  const refresh = useCallback(async () => {
    // Global tab → just global skills. Project tab → list everything for the
    // project (cwd) so we can split project-local vs inherited-from-global.
    if (scope === 'project' && !activeProjectId) {
      setSkills([]);
      setTargetLoaded(null);
      setLoading(false);
      setLoadFailed(false);
      setSilentFolderError(null);
      return;
    }
    // Token guard: a slower list for a previous project/scope must not land
    // after a faster one for the current selection and replace its rows.
    const reqId = (listReq.current += 1);
    if (loadedTargetRef.current !== target) { setSkills([]); setSelectedKey(null); setTargetLoaded(null); }
    setLoading(true);
    setLoadFailed(false);
    setSilentFolderError(null);
    setNotInstalled(false);
    setProjectNoFolder(false);
    try {
      const res = await api.listSkills(
        scope === 'global'
          ? { scope: 'global', quiet: true }
          : { scope: 'all', projectId: activeProjectId ?? undefined, quiet: true },
      );
      if (reqId !== listReq.current) return; // superseded by a newer refresh
      if (res?.ok && Array.isArray(res.skills)) {
        setSkills(res.skills);
        setProjectNoFolder(Boolean(res.project_no_folder));
        setTargetLoaded(target);
        setLoadFailed(false);
        setSilentFolderError(null);
      } else if (res?.error?.code === 'askill_not_found') {
        setNotInstalled(true);
        setSkills([]);
        setTargetLoaded(null);
        setLoadFailed(false);
        setSilentFolderError(null);
      } else {
        setLoadFailed(true);
        setSilentFolderError(null);
      }
    } catch (err) {
      if (reqId !== listReq.current) return;
      if (isAuthorizationRefusal(err)) {
        setSkills([]);
        setSelectedKey(null);
        setTargetLoaded(null);
        setSilentFolderError(null);
      } else if (err instanceof ApiError && err.status === 423) {
        setSilentFolderError(errorMessage(err) ?? null);
      } else {
        setSilentFolderError(null);
      }
      setLoadFailed(true);
    } finally {
      if (reqId === listReq.current) setLoading(false);
    }
  }, [api, scope, activeProjectId, target, setTargetLoaded]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  useEffect(
    () =>
      api.connectWorkbenchEvents({
        onAuthorizationChanged: () => {
          setSkills([]);
          setSelectedKey(null);
          setTargetLoaded(null);
          void refreshProjects();
          void refresh();
        },
      }),
    [api, refresh, refreshProjects, setTargetLoaded],
  );

  // Fetch update status (askill check) once the list loads so rows can show an
  // "update available" badge. Best-effort; failures just clear it.
  useEffect(() => {
    if (!canManage || notInstalled || loading || loadFailed || loadedTarget !== target || skills.length === 0 || (scope === 'project' && !projectId)) {
      setCheckMap({});
      return;
    }
    let cancelled = false;
    // Project view lists project-local AND inherited-global rows, so check both
    // scopes and merge — otherwise inherited globals never get an update badge.
    const scopes = scope === 'global' ? (['global'] as const) : (['global', 'project'] as const);
    Promise.all(
      scopes.map((s) =>
        api
          .checkSkills({ scope: s, projectId: s === 'project' ? projectId ?? undefined : undefined })
          .catch(() => null),
      ),
    )
      .then((resList) => {
        if (cancelled) return;
        const map: Record<string, SkillCheckItem> = {};
        for (const res of resList) for (const item of res?.skills ?? []) map[`${item.scope}:${item.name}`] = item;
        setCheckMap(map);
      })
      .catch(() => {
        if (!cancelled) setCheckMap({});
      });
    return () => {
      cancelled = true;
    };
  }, [api, scope, projectId, target, loadedTarget, skills, loading, loadFailed, notInstalled, canManage]);

  const matches = useCallback(
    (skill: SkillBrief) => {
      const q = search.trim().toLowerCase();
      if (!q) return true;
      return skill.name.toLowerCase().includes(q) || (skill.description ?? '').toLowerCase().includes(q);
    },
    [search],
  );

  const filtered = useMemo(() => skills.filter(matches), [skills, matches]);
  const projectLocal = useMemo(() => filtered.filter((s) => s.scope === 'project'), [filtered]);
  const inheritedGlobal = useMemo(() => filtered.filter((s) => s.scope === 'global'), [filtered]);
  const selected = useMemo(() => {
    if (selectedKey) return skills.find((s) => skillKey(s) === selectedKey) ?? null;
    if (!linkedSkill) return null;
    // The project's own copy before an inherited global one.
    return skills.find((s) => s.name === linkedSkill && s.scope === scope) ?? skills.find((s) => s.name === linkedSkill) ?? null;
  }, [skills, selectedKey, linkedSkill, scope]);
  const select = (key: string | null) => {
    setSelectedKey(key);
    setLinkedSkill(null);
  };
  // In Project scope `skills` also carries inherited-global rows; only
  // project-local installs should mark a registry result as already installed,
  // so users can still add a project-local copy of a globally installed skill.
  const installedNames = useMemo(
    () => new Set(skills.filter((s) => scope !== 'project' || s.scope === 'project').map((s) => s.name)),
    [skills, scope],
  );

  const onRemove = async () => {
    if (!selected) return;
    if (!window.confirm(t('skills.removeConfirm', { name: selected.name }))) return;
    try {
      const projectArg = selected.scope === 'project' ? projectId ?? undefined : undefined;
      const res = await api.removeSkill(selected.name, { scope: selected.scope, projectId: projectArg });
      if (res.ok) {
        showToast(t('skills.removeSuccess', { name: selected.name }), 'success');
        setSkills((prev) => prev.filter((s) => skillKey(s) !== skillKey(selected)));
        select(null);
        await refresh();
      } else {
        showToast(res.error?.message ?? selected.name, 'error');
      }
    } catch (err) {
      if (!(err instanceof ApiError)) showToast(errorMessage(err) ?? String(err), 'error');
    }
  };

  const onUpdate = async () => {
    if (!selected) return;
    setUpdating(true);
    try {
      const projectArg = selected.scope === 'project' ? projectId ?? undefined : undefined;
      const res = await api.updateSkill(selected.name, { scope: selected.scope, projectId: projectArg });
      if (res.ok) {
        showToast(t('skills.updateSuccess', { name: selected.name }), 'success');
        await refresh();
      } else {
        showToast(res.error?.message ?? selected.name, 'error');
      }
    } catch (err) {
      if (!(err instanceof ApiError)) showToast(errorMessage(err) ?? String(err), 'error');
    } finally {
      setUpdating(false);
    }
  };

  // On the MCP tab the header refresh is the hub's: an Owner rediscovers, anyone else reloads.
  const onRefresh = async () => {
    if (!showMcp) return refresh();
    setMcpRefreshing(true);
    try {
      await mcpHub.current?.refresh();
    } finally {
      setMcpRefreshing(false);
    }
  };
  const mcpHubShown = scope === 'global' || Boolean(activeProject);

  const afterDialog = () => {
    setShowAdd(false);
    setShowBrowse(false);
    refresh();
  };

  const renderRows = (list: SkillBrief[], inherited?: boolean) =>
    list.map((skill) => (
      <SkillRow
        key={skillKey(skill)}
        skill={skill}
        inherited={inherited}
        updateAvailable={checkMap[skillKey(skill)]?.status === 'update_available'}
        selected={selected !== null && skillKey(selected) === skillKey(skill)}
        onSelect={() => select(skillKey(skill))}
      />
    ));

  return (
    <div className="mx-auto flex w-full max-w-[1200px] flex-col gap-5 py-2">
      <CapabilityTabs />
      <WorkbenchPageHeader
        icon={<WandSparkles className="size-5" />}
        title={t('skills.pageTitle')}
        subtitle={t('skills.subtitle')}
        actions={
          <Button type="button" variant="outline" size="xs" onClick={() => void onRefresh()} disabled={showMcp ? mcpRefreshing : loading}>
            <RefreshCw className={clsx('size-3.5', (showMcp ? mcpRefreshing : loading) && 'animate-spin')} />
            {t('common.refresh')}
          </Button>
        }
      />

      <div className="flex flex-wrap items-center gap-2.5">
        <SegmentedRadio<SkillsTab>
          value={pageTab}
          onChange={setPageTab}
          ariaLabel={t('skills.pageTitle')}
          options={[
            { id: 'skills', label: t('skills.tabSkills') },
            { id: 'mcp', label: t('skills.tabMcp') },
          ]}
        />
        <SegmentedRadio<SkillScope>
          value={scope}
          onChange={setScope}
          ariaLabel={t('skills.scopeGlobal')}
          options={[
            { id: 'global', label: t('skills.scopeGlobal') },
            { id: 'project', label: t('skills.scopeProject') },
          ]}
        />
        {scope === 'project' && projects.length > 0 ? (
          <ProjectPicker projects={projects} value={projectId} onChange={setProjectId} />
        ) : null}
        <SearchBox
          value={search}
          onValueChange={setSearch}
          placeholder={t(showMcp ? (scope === 'project' ? 'mcpHub.searchProjectPlaceholder' : 'mcpHub.searchPlaceholder') : (scope === 'project' ? 'skills.searchProjectPlaceholder' : 'skills.searchPlaceholder'))}
          className="min-w-[220px] flex-1"
        />

        {showMcp ? (
          capabilities.can_manage_instance && mcpHubShown ? (
            <Button type="button" variant="brand" size="xs" onClick={() => mcpHub.current?.openAdd()}>
              <Plus />
              {t('mcpHub.add')}
            </Button>
          ) : null
        ) : (
        <>
        {projectCanManage ? (
          <>
            <Button type="button" variant="outline" size="xs" onClick={() => setShowBrowse(true)}>
              <Compass className="size-3.5 text-cyan-ink" />
              {t('skills.browseRegistry')}
            </Button>
            <Button type="button" variant="brand" size="xs" onClick={() => setShowAdd(true)}>
              <Plus />
              {t('skills.addSkill')}
            </Button>
          </>
        ) : !capabilities.can_use_skills ? (
          <Badge variant="secondary" title={t('skills.remoteReadOnlyHint')}>
            <Lock className="size-3" />
            {t('skills.remoteReadOnly')}
          </Badge>
        ) : null}
        </>
        )}
      </div>

      {scope === 'project' && activeProject?.folder_path ? (
        <div className="flex items-center gap-2 rounded-[10px] border border-edge bg-surface-2 px-3.5 py-2.5 shadow-elevation-0">
          <span className="truncate font-mono text-[10.5px] text-muted">
            {showMcp ? <>{activeProject.folder_path}/.mcp.json</> : <>{activeProject.folder_path}/.agents/skills</>}
          </span>
          <div className="flex-1" />
          <Info className="size-3 text-muted" />
          <span className="text-[11px] text-muted">{t(showMcp ? 'mcpHub.globalAlsoAvailable' : 'skills.globalAlsoAvailable')}</span>
        </div>
      ) : null}

      {/* Each MCP view is its own hub: switching project or scope starts it fresh, so no state crosses. */}
      {showMcp && scope === 'project' && activeProject && !projectHasFolder ? (
        <div className="rounded-xl border border-gold/30 bg-gold/[0.06] px-4 py-3 text-[12px] text-muted">
          {t('mcpHub.projectNoFolder')}
        </div>
      ) : null}
      {showMcp ? (scope === 'global' || (activeProject && !projectHasFolder) ? <McpHubSection key="global" ref={mcpHub} searchQuery={search} /> : activeProject ? (
        <McpHubSection key={activeProject.id} ref={mcpHub} searchQuery={search} project={{ id: activeProject.id, name: activeProject.display_name }} />
      ) : projectsState === 'loading' ? (
        <div className="flex items-center justify-center gap-2 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-[12px] text-muted">
          <Loader2 className="size-4 animate-spin" />
          <span>{t('common.loading')}</span>
        </div>
      ) : projectsState === 'failed' ? (
        <div role="alert" className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-center">
          <div className="text-[13px] text-muted">{t('waits.loadErrorInitial')}</div>
          <Button type="button" variant="outline" size="xs" onClick={() => void refreshProjects()}>
            {t('common.retry')}
          </Button>
        </div>
      ) : null) : (
      <>
      {loadedTarget === target && loadFailed ? (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
        >
          <span>{silentFolderError ?? t('waits.loadError')}</span>
          <Button type="button" variant="outline" size="xs" onClick={() => void refresh()} disabled={loading}>
            {t('common.retry')}
          </Button>
        </div>
      ) : null}

      {notInstalled ? (
        <div className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-center">
          <Terminal className="size-7 text-muted" />
          <div className="text-[14px] font-semibold text-foreground">{t('skills.notInstalled')}</div>
          <div className="max-w-md font-mono text-[11.5px] text-muted">{t('skills.notInstalledHint')}</div>
          {projectCanManage ? <Button
            variant="brand"
            size="sm"
            className="mt-1"
            disabled={installingAskill}
            onClick={async () => {
              setInstallingAskill(true);
              try {
                const res = await api.installDependency('askill');
                if (res.ok) {
                  setNotInstalled(false);
                  await refresh();
                } else {
                  showToast(res.message || t('skills.installFailed'), 'error');
                }
              } catch (err) {
                showToast(errorMessage(err) || t('skills.installFailed'), 'error');
              } finally {
                setInstallingAskill(false);
              }
            }}
          >
            {installingAskill ? <Loader2 className="size-3.5 animate-spin" /> : <Download className="size-3.5" />}
            {installingAskill ? t('skills.installing') : t('skills.installAskill')}
          </Button> : null}
        </div>
      ) : scope === 'project' && !projectId && projectsState === 'loading' ? (
        <div className="flex items-center justify-center gap-2 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-[12px] text-muted">
          <Loader2 className="size-4 animate-spin" />
          <span>{t('common.loading')}</span>
        </div>
      ) : scope === 'project' && !projectId && projectsState === 'failed' ? (
        <div role="alert" className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-center">
          <div className="text-[13px] text-muted">{t('waits.loadErrorInitial')}</div>
          <Button type="button" variant="outline" size="xs" onClick={() => void refreshProjects()}>
            {t('common.retry')}
          </Button>
        </div>
      ) : loadedTarget !== target && loading ? (
        <div className="flex items-center justify-center gap-2 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-[12px] text-muted">
          <Loader2 className="size-4 animate-spin" />
          <span>{t('common.loading')}</span>
        </div>
      ) : loadedTarget !== target && loadFailed ? (
        <div role="alert" className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-center">
          <div className="text-[13px] text-muted">{silentFolderError ?? t('waits.loadErrorInitial')}</div>
          <Button type="button" variant="outline" size="xs" onClick={() => void refresh()}>
            {t('common.retry')}
          </Button>
        </div>
      ) : (
        // `minmax(0,1fr)` (not bare `1fr`) lets the list column shrink below its
        // content's intrinsic width; otherwise a long row keeps the column from
        // shrinking and pushes the fixed detail card past the viewport edge. The
        // list column itself also needs `min-w-0` for the same reason.
        <div className={clsx('grid gap-5', selected ? 'lg:grid-cols-[minmax(0,1fr)_400px]' : 'grid-cols-1')}>
          <div className={clsx('flex min-w-0 flex-col gap-4', selected && 'max-lg:hidden')}>
            {scope === 'global' ? (
              <div className="flex flex-col gap-2">{renderRows(filtered)}</div>
            ) : (
              <>
                {projectNoFolder ? (
                  <div className="rounded-xl border border-gold/30 bg-gold/[0.06] px-4 py-3 text-[12px] text-muted">
                    {t('skills.projectNoFolder')}
                  </div>
                ) : null}
                <div className="flex flex-col gap-2">
                  <SectionLabel
                    icon={<WandSparkles className="size-3.5 text-mint-ink" />}
                    label={t('skills.projectSectionLocal')}
                    hint={t('skills.projectSectionLocalHint')}
                  />
                  {projectLocal.length > 0 ? (
                    <div className="flex flex-col gap-2">{renderRows(projectLocal)}</div>
                  ) : (
                    <div className="rounded-xl border border-dashed border-border bg-surface px-4 py-6 text-center text-[12px] text-muted">
                      {t('skills.empty')}
                    </div>
                  )}
                </div>
                {inheritedGlobal.length > 0 ? (
                  <div className="flex flex-col gap-2">
                    <SectionLabel
                      icon={<Info className="size-3.5 text-muted" />}
                      label={t('skills.projectSectionGlobal')}
                      hint={t('skills.projectSectionGlobalHint')}
                    />
                    <div className="flex flex-col gap-2">{renderRows(inheritedGlobal, true)}</div>
                  </div>
                ) : null}
              </>
            )}

            {!loading && filtered.length === 0 && scope === 'global' ? (
              <div className="rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-center text-[12px] text-muted">
                {skills.length === 0 ? t('skills.empty') : t('skills.noSearchMatch')}
              </div>
            ) : null}
          </div>

          {selected ? (
            <SkillDetailPanel
              skill={selected}
              projectName={activeProject?.display_name}
              check={checkMap[skillKey(selected)]}
              updating={updating}
              onClose={() => select(null)}
              onUpdate={onUpdate}
              onRemove={onRemove}
              canManage={canManage && (selected.scope !== 'project' || Boolean(activeProject?.capabilities?.can_chat))}
            />
          ) : null}
        </div>
      )}
      </>
      )}

      {projectCanManage && showAdd ? (
        <AddSkillDialog
          defaultScope={scope}
          projectId={addDialogProjectId}
          projectName={addDialogProjectId ? activeProject?.display_name : undefined}
          onClose={() => setShowAdd(false)}
          onInstalled={afterDialog}
          onPartialInstall={refresh}
        />
      ) : null}
      {projectCanManage && showBrowse ? (
        <BrowseRegistryDialog
          scope={browseScope}
          projectId={browseProjectId}
          installedNames={installedNames}
          onClose={() => setShowBrowse(false)}
          onInstalled={afterDialog}
        />
      ) : null}
    </div>
  );
};
