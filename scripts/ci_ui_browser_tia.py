#!/usr/bin/env python3
"""Deterministic, fail-closed Web Component -> Existing Playwright PR selector and runner.

Selects targeted existing Playwright specs for a PR's changed UI files so regressions
that previously escaped to nightly/master browser suites are caught before merge,
while keeping PR wall time well under 10 minutes and using at most 1 Linux runner.

Selection uses three strict priority layers:
1. Direct E2E edits (Priority 1): modified `ui/e2e/<suite>/<file>.spec.ts`, suite
   fixture files, or `ui/playwright.<suite>.config.ts`.
2. Explicit component-prefix -> spec map (Priority 2): owns full-app
   `workbench-general` specs (`sidebar-floating`, `geometry`, `bots`,
   `composer-route-trigger`, `skills-dialog`), `session-dot`, and high-signal
   guarantees (`chat-interactions`, `model-catalog`, `chat-scroll`).
3. Hub-pruned runtime static import graph (Priority 3): walks forward from 18
   sub-fixture / sub-surface entrypoints, excluding `import type` / `export type`
   edges, stopping at shared app hubs (`src/context/`, `src/apps/`, `src/i18n/`,
   `design/shell/`, `ChatPage.tsx`, `WorkbenchSidebar.tsx`, etc.), and pruning
   residual files with fan-out > 3 fixture groups.

Stdlib-only: executed inside the `changes` job (selection) and inside the
`ui-browser-targeted` Playwright container job (`run` subcommand, zero sibling
script imports required at runtime).
"""
from __future__ import annotations

import argparse
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from scripts.ci_docs_only import Scope

MAX_SELECTED_SPECS = 6
MAX_EST_SPEC_BUDGET_SEC = 420
MAX_P1_EST_SPEC_BUDGET_SEC = 540
MAX_FIXTURE_GROUP_FANOUT = 3

SAFE_SPEC_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.spec\.ts$")
CSS_IMPORT_RE = re.compile(r"""@import\s+(?:url\(\s*)?['"]([^'"]+)['"]\s*\)?""")
VITEST_FILE_RE = re.compile(r"\.test\.[jt]sx?$")


@dataclass(frozen=True)
class SuiteConfig:
    """Allowlisted Playwright suite configuration."""

    config: str
    spec_dir: str
    npm_script: str
    projects: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectedBrowserSpec:
    """One selected Playwright spec target."""

    suite: str
    spec: str
    est_sec: int
    priority: int
    reason: str

    def to_payload(self) -> dict[str, str]:
        return {"suite": self.suite, "spec": self.spec}


@dataclass(frozen=True)
class UiBrowserTiaPlan:
    """Result of Web browser test impact analysis."""

    mode: str  # "run" or "skip"
    reason: str
    selected: tuple[SelectedBrowserSpec, ...] = ()

    @property
    def payload(self) -> list[dict[str, str]]:
        return [item.to_payload() for item in self.selected]


# Allowlisted Playwright suites and their exact config files (verified against ui/package.json).
SUITE_CONFIGS: dict[str, SuiteConfig] = {
    "model-catalog": SuiteConfig(
        config="playwright.model-catalog.config.ts",
        spec_dir="model-catalog",
        npm_script="test:model-catalog",
    ),
    "chat-interactions": SuiteConfig(
        config="playwright.chat-interactions.config.ts",
        spec_dir="chat-interactions",
        npm_script="test:chat-interactions",
    ),
    "chat-scroll": SuiteConfig(
        config="playwright.chat-scroll.config.ts",
        spec_dir="chat-scroll",
        npm_script="test:chat-scroll",
    ),
    "chat-paging": SuiteConfig(
        config="playwright.chat-paging.config.ts",
        spec_dir="chat-paging",
        npm_script="test:chat-paging",
    ),
    "chat-selection": SuiteConfig(
        config="playwright.chat-selection.config.ts",
        spec_dir="chat-selection",
        npm_script="test:chat-selection",
    ),
    "motion": SuiteConfig(
        config="playwright.motion.config.ts",
        spec_dir="motion",
        npm_script="test:motion",
    ),
    "citations": SuiteConfig(
        config="playwright.citations.config.ts",
        spec_dir="citations",
        npm_script="test:citations",
    ),
    "badge-triggers": SuiteConfig(
        config="playwright.badge-triggers.config.ts",
        spec_dir="badge-triggers",
        npm_script="test:badge-triggers",
    ),
    "session-dot": SuiteConfig(
        config="playwright.session-dot.config.ts",
        spec_dir="session-dot",
        npm_script="test:session-dot",
    ),
    "onboarding-fidelity": SuiteConfig(
        config="playwright.onboarding-fidelity.config.ts",
        spec_dir="onboarding-fidelity",
        npm_script="test:onboarding-fidelity",
    ),
    "voice-shortcut": SuiteConfig(
        config="playwright.voice-shortcut.config.ts",
        spec_dir="voice-shortcut",
        npm_script="test:voice-shortcut",
    ),
    "pdf-preview": SuiteConfig(
        config="playwright.pdf-preview.config.ts",
        spec_dir="pdf-preview",
        npm_script="test:pdf-preview",
    ),
    "home-media": SuiteConfig(
        config="playwright.home-media.config.ts",
        spec_dir="home-media",
        npm_script="test:home-media",
    ),
    "inbox-return": SuiteConfig(
        config="playwright.inbox-return.config.ts",
        spec_dir="inbox-return",
        npm_script="test:inbox-return",
    ),
    "model-provider": SuiteConfig(
        config="playwright.model-provider.config.ts",
        spec_dir="model-provider",
        npm_script="test:model-provider",
    ),
    "project-order": SuiteConfig(
        config="playwright.project-order.config.ts",
        spec_dir="project-order",
        npm_script="test:project-order",
    ),
    "queue-attachments": SuiteConfig(
        config="playwright.queue-attachments.config.ts",
        spec_dir="queue-attachments",
        npm_script="test:queue-attachments",
    ),
    "web-fetch": SuiteConfig(
        config="playwright.web-fetch.config.ts",
        spec_dir="web-fetch",
        npm_script="test:web-fetch",
    ),
    "workbench-general": SuiteConfig(
        config="playwright.workbench-general.config.ts",
        spec_dir="workbench-general",
        npm_script="test:workbench-general",
    ),
    "workbench-general-build": SuiteConfig(
        config="playwright.workbench-general-build.config.ts",
        spec_dir="workbench-general",
        npm_script="test:workbench-general-build",
    ),
    "vault-integrity": SuiteConfig(
        config="playwright.vault-integrity.config.ts",
        spec_dir="vault-integrity",
        npm_script="test:vault-integrity",
        projects=("chromium",),
    ),
    "address-retired": SuiteConfig(
        config="playwright.address-retired.config.ts",
        spec_dir="address-retired",
        npm_script="test:address-retired",
    ),
    "pet-mini": SuiteConfig(
        config="playwright.pet-mini.config.ts",
        spec_dir="pet-mini",
        npm_script="test:pet-mini",
    ),
}

# Workbench-general specs that must run against the built app config.
WORKBENCH_BUILD_SPECS = frozenset({
    "composer-mention-picker.spec.ts",
    "pending-voice-offline.spec.ts",
    "inbox-skeleton-loading.spec.ts",
    "show-share-loading.spec.ts",
    "page-file-failure.spec.ts",
})

# Workbench-general specs excluded from automated dev-server PR targeting
# (`dependency-recovery.spec.ts` uses playwright.dependencies.config.ts;
# `capture.spec.ts` is a manual visual comparison batch).
WORKBENCH_IGNORED_DIRECT_SPECS = frozenset({
    "dependency-recovery.spec.ts",
    "capture.spec.ts",
})

# Specs already unconditionally executed on UI PRs by `ui-browser-main-flow-smoke.yml`.
ALWAYS_COVERED_PR_SPECS = frozenset({
    ("workbench-general", "version-update-check.spec.ts"),
    ("main-flow-smoke", "main-flow.spec.ts"),
    ("main-flow-smoke", "cross-instance.spec.ts"),
})

# Specs executed by `ui-browser-checks` when that job is dispatched on the same PR.
UI_BROWSER_CHECKS_SPECS = frozenset({
    ("workbench-general", "version-update-check.spec.ts"),
    ("workbench-general", "unacknowledged-send.spec.ts"),
    ("citations", "citations-egress.spec.ts"),
    ("badge-triggers", "update-popover.spec.ts"),
    ("vault-integrity", "integrity.spec.ts"),
    ("vault-integrity", "entry.spec.ts"),
    ("onboarding-fidelity", "hub-ownership.spec.ts"),
    ("onboarding-fidelity", "provider-gate.spec.ts"),
    ("onboarding-fidelity", "mobile-otp.spec.ts"),
    ("home-media", "media.spec.ts"),
    ("home-media", "sheet-suspension.spec.ts"),
    ("address-retired", "retired.spec.ts"),
    ("address-retired", "retired.chromium-headers.spec.ts"),
    ("address-retired", "first-visit-clear.chromium.spec.ts"),
    ("address-retired", "first-visit-clear.worker.spec.ts"),
})

# Calibrated Linux CI per-spec durations (seconds, inside prebaked playwright container).
SPEC_EST_SEC: dict[tuple[str, str], int] = {
    ("model-catalog", "gateway-layout.spec.ts"): 22,
    ("model-catalog", "gateway-status.spec.ts"): 20,
    ("model-catalog", "catalog.spec.ts"): 70,
    ("model-catalog", "reasoning-off.spec.ts"): 22,
    ("model-catalog", "quota-layout.spec.ts"): 28,
    ("model-catalog", "route-direct-edit.spec.ts"): 45,
    ("model-catalog", "usage.spec.ts"): 35,
    ("model-catalog", "shell-layout.spec.ts"): 25,
    ("model-catalog", "reset-cards.spec.ts"): 25,
    ("model-catalog", "token-scope.spec.ts"): 22,
    ("chat-interactions", "layout-interactions.spec.ts"): 50,
    ("chat-interactions", "interactions.spec.ts"): 35,
    ("chat-interactions", "attachment-download.spec.ts"): 65,
    ("chat-interactions", "composerKeyboard.spec.ts"): 40,
    ("chat-interactions", "reactions.spec.ts"): 45,
    ("chat-scroll", "motion.spec.ts"): 310,
    ("chat-scroll", "unread.spec.ts"): 75,
    ("chat-scroll", "open.spec.ts"): 55,
    ("chat-scroll", "activity-close.spec.ts"): 50,
    ("chat-scroll", "scroll.spec.ts"): 95,
    ("chat-selection", "chat-selection.spec.ts"): 32,
    ("motion", "sheets.spec.ts"): 35,
    ("motion", "toasts.spec.ts"): 16,
    ("citations", "citations.spec.ts"): 38,
    ("badge-triggers", "badges.spec.ts"): 30,
    ("badge-triggers", "badges-zh-webkit.spec.ts"): 18,
    ("session-dot", "dot.spec.ts"): 43,
    ("onboarding-fidelity", "lineup.spec.ts"): 18,
    ("onboarding-fidelity", "pm-main-flow.spec.ts"): 35,
    ("onboarding-fidelity", "geometry.spec.ts"): 25,
    ("voice-shortcut", "hold.spec.ts"): 30,
    ("voice-shortcut", "glass.spec.ts"): 25,
    ("voice-shortcut", "card-header.spec.ts"): 20,
    ("voice-shortcut", "caret.spec.ts"): 25,
    ("voice-shortcut", "strip.spec.ts"): 20,
    ("voice-shortcut", "touch.spec.ts"): 20,
    ("pdf-preview", "preview.spec.ts"): 157,
    ("workbench-general", "sidebar-floating.spec.ts"): 30,
    ("workbench-general", "geometry.spec.ts"): 90,
    ("workbench-general", "bots.spec.ts"): 115,
    ("workbench-general", "composer-route-trigger.spec.ts"): 40,
    ("workbench-general", "skills-dialog.spec.ts"): 38,
    ("workbench-general", "desktop-window-chrome.spec.ts"): 38,
    ("workbench-general", "show-controls-cleanup.spec.ts"): 38,
    ("workbench-general", "project-expansion-return.spec.ts"): 38,
    ("workbench-general", "cocoon-script-editor.spec.ts"): 38,
    ("workbench-general", "native-keyboard.spec.ts"): 38,
    ("workbench-general-build", "composer-mention-picker.spec.ts"): 45,
    ("workbench-general-build", "inbox-skeleton-loading.spec.ts"): 45,
    ("workbench-general-build", "pending-voice-offline.spec.ts"): 45,
    ("workbench-general-build", "show-share-loading.spec.ts"): 50,
    ("workbench-general-build", "page-file-failure.spec.ts"): 60,
    ("vault-integrity", "entry.spec.ts"): 45,
    ("vault-integrity", "integrity.spec.ts"): 45,
    ("vault-integrity", "entry-save-layout.spec.ts"): 35,
    ("address-retired", "retired.spec.ts"): 20,
    ("address-retired", "retired.chromium-headers.spec.ts"): 20,
    ("address-retired", "first-visit-clear.chromium.spec.ts"): 25,
    ("address-retired", "first-visit-clear.worker.spec.ts"): 15,
    ("pet-mini", "layout.spec.ts"): 45,
    ("pet-mini", "revision-successor.spec.ts"): 30,
}
DEFAULT_SPEC_SEC = 40

# Shared app hubs and generic UI primitives where static import graph traversal
# must stop (preventing collapse into the entire app via ApiContext -> dockDoc -> apps/registry).
GRAPH_STOP_PREFIXES = (
    "src/context/",
    "src/i18n/",
    "src/apps/",
    "design/shell/",
    "design/frames/",
)
GRAPH_STOP_FILES = frozenset({
    "src/index.css",
    "src/lib/utils.ts",
    "src/lib/sessionInfo.ts",
    "src/lib/apiFetch.ts",
    "src/lib/native.ts",
    "src/lib/desktopShell.ts",
    "src/lib/useIsMobile.ts",
    "src/lib/useLatestRef.ts",
    "src/lib/routeSurfaceActivity.ts",
    "src/lib/agentBackends.ts",
    "src/lib/agentBackendCatalog.generated.ts",
    "src/lib/bots.ts",
    "src/lib/mentions.ts",
    "src/lib/localSnapshots.ts",
    "src/lib/inFlightGets.ts",
    "src/lib/lazyPage.ts",
    "src/lib/pageActivity.ts",
    "src/lib/platform.ts",
    "src/lib/relativeTime.ts",
    "src/components/deferredParts.ts",
    "src/components/ui/button.tsx",
    "src/components/ui/button-variants.ts",
    "src/components/ui/input.tsx",
    "src/components/ui/field.ts",
    "src/components/ui/checkbox.tsx",
    "src/components/ui/search-box.tsx",
    "src/components/ui/badge.tsx",
    "src/components/ui/badge-variants.ts",
    "src/components/ui/dialog.tsx",
    "src/components/ui/popover.tsx",
    "src/components/ui/responsive-menu.tsx",
    "src/components/ui/markdown.tsx",
    "src/components/ui/confirm-dialog.tsx",
    "src/components/ui/segmented.tsx",
    "src/components/ui/segmented-classes.ts",
    "src/components/ui/bot-avatar.tsx",
    "src/components/ui/image-viewer-context.ts",
    "src/components/visual/BrandMarkIcon.tsx",
    "src/components/visual/backendBrandMarks.ts",
    "src/components/workbench/ChatPage.tsx",
    "src/components/workbench/WorkbenchSidebar.tsx",
    "src/components/workbench/ProjectsPage.tsx",
    "src/components/settings/models/SettingsModelsPage.tsx",
})


@dataclass(frozen=True)
class FixtureGroup:
    """One sub-fixture / sub-surface graph root mapped to specific Playwright specs."""

    name: str
    suite: str
    roots: tuple[str, ...]
    specs: tuple[tuple[str, str], ...]
    local_stops: frozenset[str] = frozenset()
    local_stop_prefixes: tuple[str, ...] = ()
    fixture_files: tuple[str, ...] = ()


# 18 sub-fixture / sub-surface entrypoints for Layer 3 runtime static import graph.
FIXTURE_GROUPS: tuple[FixtureGroup, ...] = (
    FixtureGroup(
        name="model-catalog:gateway",
        suite="model-catalog",
        roots=("e2e/model-catalog/gatewayFixture.tsx",),
        specs=(("model-catalog", "gateway-layout.spec.ts"),),
        fixture_files=("ui/e2e/model-catalog/gatewayFixture.tsx",),
    ),
    FixtureGroup(
        name="model-catalog:catalog",
        suite="model-catalog",
        roots=("src/components/settings/models/BackendModelCatalogDialog.tsx",),
        specs=(("model-catalog", "catalog.spec.ts"),),
        fixture_files=("ui/e2e/model-catalog/fixture.tsx", "ui/e2e/model-catalog/fixture.html"),
    ),
    FixtureGroup(
        name="model-catalog:quota",
        suite="model-catalog",
        roots=("e2e/model-catalog/quotaFixture.tsx",),
        specs=(("model-catalog", "quota-layout.spec.ts"),),
        fixture_files=("ui/e2e/model-catalog/quotaFixture.tsx",),
    ),
    FixtureGroup(
        name="model-catalog:route",
        suite="model-catalog",
        roots=("e2e/model-catalog/routeFixture.tsx",),
        specs=(("model-catalog", "route-direct-edit.spec.ts"),),
        fixture_files=("ui/e2e/model-catalog/routeFixture.tsx",),
    ),
    FixtureGroup(
        name="model-catalog:usage",
        suite="model-catalog",
        roots=("e2e/model-catalog/usageFixture.tsx",),
        specs=(("model-catalog", "usage.spec.ts"),),
        fixture_files=("ui/e2e/model-catalog/usageFixture.tsx",),
    ),
    FixtureGroup(
        name="model-catalog:token-scope",
        suite="model-catalog",
        roots=("e2e/model-catalog/tokenScopeFixture.tsx",),
        specs=(("model-catalog", "token-scope.spec.ts"),),
        fixture_files=("ui/e2e/model-catalog/tokenScopeFixture.tsx",),
    ),
    FixtureGroup(
        name="model-catalog:shell",
        suite="model-catalog",
        roots=("e2e/model-catalog/shellFixture.tsx", "e2e/model-catalog/resetCardsFixture.tsx"),
        specs=(("model-catalog", "shell-layout.spec.ts"), ("model-catalog", "reset-cards.spec.ts")),
        local_stops=frozenset({
            "src/components/settings/models/AgentCard.tsx",
            "src/components/settings/models/BackendModelCatalogDialog.tsx",
            "src/components/settings/models/QuotaTab.tsx",
            "src/components/settings/models/UsageTab.tsx",
            "src/components/settings/models/SourceCard.tsx",
            "src/components/settings/models/AddSourceDialog.tsx",
        }),
        fixture_files=(
            "ui/e2e/model-catalog/shellFixture.tsx",
            "ui/e2e/model-catalog/resetCardsFixture.tsx",
            "ui/e2e/model-catalog/shellApi.ts",
        ),
    ),
    FixtureGroup(
        name="chat-interactions:harness+mentions",
        suite="chat-interactions",
        roots=(
            "src/components/workbench/HarnessGroup.tsx",
            "src/components/ui/session-mention-chip.tsx",
            "src/components/ui/bot-mention-chip.tsx",
        ),
        specs=(("chat-interactions", "layout-interactions.spec.ts"),),
        fixture_files=("ui/e2e/chat-interactions/fixture.tsx", "ui/e2e/chat-interactions/fixture.html"),
    ),
    FixtureGroup(
        name="chat-interactions:reactions",
        suite="chat-interactions",
        roots=(
            "src/components/workbench/MessageMarks.tsx",
            "src/lib/emojiMotion.ts",
        ),
        specs=(("chat-interactions", "reactions.spec.ts"),),
        fixture_files=(
            "ui/e2e/chat-interactions/reactions-fixture.tsx",
            "ui/e2e/chat-interactions/reactions-fixture.html",
        ),
    ),
    FixtureGroup(
        name="chat-interactions:attachments",
        suite="chat-interactions",
        roots=(
            "src/components/ui/attachment-downloads.tsx",
            "src/components/ui/file-card.tsx",
            "src/components/ui/chat-image.tsx",
        ),
        specs=(("chat-interactions", "attachment-download.spec.ts"),),
    ),
    FixtureGroup(
        name="chat-interactions:composer",
        suite="chat-interactions",
        roots=(
            "src/components/workbench/Composer.tsx",
            "src/components/workbench/MentionEditor.tsx",
        ),
        specs=(("chat-interactions", "composerKeyboard.spec.ts"),),
        local_stop_prefixes=("src/components/voice/", "src/lib/voice"),
    ),
    FixtureGroup(
        name="chat-scroll:motion",
        suite="chat-scroll",
        roots=(
            "src/lib/transcriptMotion.ts",
            "src/components/workbench/AgentActivityGroup.tsx",
        ),
        specs=(("chat-scroll", "motion.spec.ts"),),
        fixture_files=("ui/e2e/chat-scroll/fixture.tsx", "ui/e2e/chat-scroll/fixture.html"),
    ),
    FixtureGroup(
        name="chat-selection",
        suite="chat-selection",
        roots=("e2e/chat-selection/fixture.tsx",),
        specs=(("chat-selection", "chat-selection.spec.ts"),),
        fixture_files=("ui/e2e/chat-selection/fixture.tsx", "ui/e2e/chat-selection/fixture.html"),
    ),
    FixtureGroup(
        name="motion",
        suite="motion",
        roots=(
            "src/components/ui/dialog.tsx",
            "src/components/ui/popover.tsx",
            "src/components/ui/responsive-menu.tsx",
            "src/lib/motion.ts",
            "src/lib/sheetDrag.ts",
            "src/context/ToastProvider.tsx",
        ),
        specs=(("motion", "sheets.spec.ts"), ("motion", "toasts.spec.ts")),
        fixture_files=("ui/e2e/motion/fixture.tsx", "ui/e2e/motion/fixture.html"),
    ),
    FixtureGroup(
        name="citations",
        suite="citations",
        roots=("src/lib/citations.ts",),
        specs=(("citations", "citations.spec.ts"),),
        fixture_files=("ui/e2e/citations/fixture.tsx", "ui/e2e/citations/fixture.html"),
    ),
    FixtureGroup(
        name="badge-triggers",
        suite="badge-triggers",
        roots=("e2e/badge-triggers/fixture.tsx",),
        specs=(("badge-triggers", "badges.spec.ts"), ("badge-triggers", "badges-zh-webkit.spec.ts")),
        fixture_files=("ui/e2e/badge-triggers/fixture.tsx", "ui/e2e/badge-triggers/fixture.html"),
    ),
    FixtureGroup(
        name="onboarding-fidelity",
        suite="onboarding-fidelity",
        roots=("src/components/Wizard.tsx",),
        specs=(("onboarding-fidelity", "lineup.spec.ts"),),
        local_stop_prefixes=("src/components/settings/",),
        fixture_files=(
            "ui/e2e/onboarding-fidelity/fixture.tsx",
            "ui/e2e/onboarding-fidelity/fixture.html",
            "ui/e2e/onboarding-fidelity/providers-fixture.tsx",
            "ui/e2e/onboarding-fidelity/providers-fixture.html",
        ),
    ),
    FixtureGroup(
        name="voice-shortcut",
        suite="voice-shortcut",
        roots=(
            "src/components/voice/ComposerHold.tsx",
            "src/components/voice/MainBotVoice.tsx",
            "src/components/voice/VoiceArcOverlay.tsx",
            "src/components/voice/VoiceCard.tsx",
            "src/components/voice/useHoldToTalk.ts",
            "src/components/voice/voiceArc.ts",
        ),
        # Auto-select only currently-green Chromium specs for Layer 3 / config / fixture
        # edits. `hold.spec.ts` is stale after PR #5024 replaced desktop `MouseHint`
        # (`voice.composer.releaseToSend` / `mouseArmed`) with `VoiceArcOverlay`, and
        # `glass.spec.ts` hangs Linux WPE WebKit (`WPEWebProcess didn't exit`). Direct
        # edits to `ui/e2e/voice-shortcut/*.spec.ts` still run via Layer 1a.
        specs=(("voice-shortcut", "card-header.spec.ts"),),
        local_stop_prefixes=(
            "src/components/workbench/",
            "src/lib/localSnapshots",
            "src/lib/localStore",
            "src/lib/motion",
        ),
        fixture_files=("ui/e2e/voice-shortcut/fixture.tsx", "ui/e2e/voice-shortcut/fixture.html"),
    ),
    FixtureGroup(
        name="pdf-preview",
        suite="pdf-preview",
        roots=("e2e/pdf-preview/fixture.tsx",),
        specs=(("pdf-preview", "preview.spec.ts"),),
        fixture_files=("ui/e2e/pdf-preview/fixture.tsx", "ui/e2e/pdf-preview/fixture.html"),
    ),
)

# Layer 2: Explicit minimal component-prefix -> spec rules (owns full-app workbench-general
# and high-signal component guarantees without transitive over-triggering).
EXPLICIT_COMPONENT_RULES: tuple[tuple[tuple[tuple[str, str], ...], tuple[str, ...]], ...] = (
    # workbench-general: sidebar-floating.spec.ts (#4310)
    (
        (("workbench-general", "sidebar-floating.spec.ts"),),
        (
            "ui/src/components/VersionBadge.tsx",
            "ui/src/components/update/",
            "ui/src/components/apps/Dock.tsx",
            "ui/src/components/workbench/WorkbenchSidebar.tsx",
        ),
    ),
    # session-dot: dot.spec.ts (explicit leaf ownership, avoids 240-file sidebar walk)
    (
        (("session-dot", "dot.spec.ts"),),
        (
            "ui/src/components/workbench/WorkbenchSidebar.tsx",
            "ui/src/components/workbench/ProjectsPage.tsx",
        ),
    ),
    # workbench-general: geometry.spec.ts (#4507)
    (
        (("workbench-general", "geometry.spec.ts"),),
        (
            "ui/src/components/onboarding/",
            "ui/src/components/steps/",
            "ui/src/components/Wizard.tsx",
            "ui/src/components/settings/SettingsLayout.tsx",
            "ui/src/components/settings/SettingsPageShell.tsx",
        ),
    ),
    # workbench-general: phone-full-screen.spec.ts (a full-screen phone route keeps the status bar clear)
    (
        (("workbench-general", "phone-full-screen.spec.ts"),),
        (
            "ui/src/App.tsx",
            "ui/src/apps/",
            "ui/src/components/AppShell.tsx",
            "ui/src/components/apps/",
            "ui/src/lib/applicationRoutes.ts",
        ),
    ),
    # workbench-general: bots.spec.ts (#4511, #4723)
    (
        (("workbench-general", "bots.spec.ts"),),
        (
            "ui/src/components/workbench/sessionActions.tsx",
            "ui/src/components/workbench/chatSessionActions.ts",
            "ui/src/components/workbench/ChatFindBar.tsx",
            "ui/src/components/workbench/ResetConversationDialog.tsx",
            "ui/src/components/workbench/FailureResetConversation.tsx",
            "ui/src/components/workbench/bots/",
            "ui/src/lib/bots.ts",
            "ui/src/lib/botReset.ts",
        ),
    ),
    # workbench-general: composer-route-trigger.spec.ts
    (
        (("workbench-general", "composer-route-trigger.spec.ts"),),
        (
            "ui/src/components/workbench/AgentRoutePicker.tsx",
        ),
    ),
    # workbench-general: skills-dialog.spec.ts
    (
        (("workbench-general", "skills-dialog.spec.ts"),),
        (
            "ui/src/components/workbench/skills/",
            "ui/src/components/workbench/SkillsPage.tsx",
        ),
    ),
    # chat-interactions: layout-interactions.spec.ts (#4481 + mentions)
    (
        (("chat-interactions", "layout-interactions.spec.ts"),),
        (
            "ui/src/components/workbench/ChatPage.tsx",
            "ui/src/components/workbench/ChatHeaderAndCompose.tsx",
            "ui/src/components/workbench/ChatMessageRow.tsx",
            "ui/src/components/workbench/ChatQueueAndActivity.tsx",
            "ui/src/components/workbench/ChatTranscript.tsx",
            "ui/src/components/workbench/HarnessGroup.tsx",
            "ui/src/components/ui/session-mention-chip.tsx",
            "ui/src/components/ui/bot-mention-chip.tsx",
            "ui/src/lib/mentions.ts",
        ),
    ),
    # model-catalog guarantees (#3583, #3634, #4422)
    (
        (("model-catalog", "gateway-layout.spec.ts"),),
        (
            "ui/src/components/settings/models/AgentCard.tsx",
            "ui/src/components/settings/models/BackendSupplyModeCard.tsx",
            "ui/src/components/settings/models/useDirectModelMenu.ts",
            "ui/src/components/settings/models/modelHubSurface.css",
        ),
    ),
    (
        (("model-catalog", "catalog.spec.ts"),),
        (
            "ui/src/components/settings/models/BackendModelCatalogDialog.tsx",
            "ui/src/components/settings/models/BackendModelPickerDialog.tsx",
            "ui/src/components/settings/models/BackendModelEditorDialog.tsx",
            "ui/src/components/ui/dialogOutsideClick.ts",
        ),
    ),
    # chat-scroll: motion.spec.ts (#4553)
    (
        (("chat-scroll", "motion.spec.ts"),),
        (
            "ui/src/lib/transcriptMotion.ts",
            "ui/src/components/workbench/AgentActivityGroup.tsx",
        ),
    ),
    # chat-scroll: unread.spec.ts
    (
        (("chat-scroll", "unread.spec.ts"),),
        (
            "ui/src/components/workbench/ChatUnreadIndicator.tsx",
            "ui/src/lib/transcriptScrollAnchor.ts",
        ),
    ),
    # vault-integrity: entry.spec.ts (#6805: Vault UI components under ui/src/components/ui/vault-*.tsx)
    (
        (("vault-integrity", "entry.spec.ts"),),
        (
            "ui/src/components/ui/vault-",
        ),
    ),
)


def is_safe_spec_filename(spec: str) -> bool:
    """Return True iff `spec` is a safe single-segment Playwright spec filename."""
    if not isinstance(spec, str) or not spec:
        return False
    if spec.startswith(("-", ".")) or "/" in spec or "\\" in spec or ".." in spec:
        return False
    return SAFE_SPEC_NAME_RE.fullmatch(spec) is not None


def validate_selection_entries(
    raw: object,
    *,
    require_non_empty: bool = True,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Validate serialized `(suite, spec)` selection payload fail-closed."""
    problems: list[str] = []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return [], ["ui_browser_targeted_specs is not valid JSON"]
    else:
        parsed = raw

    if not isinstance(parsed, list):
        return [], ["ui_browser_targeted_specs must be a JSON array"]
    if require_non_empty and not parsed:
        return [], ["ui_browser_targeted_specs must be non-empty when mode is run"]
    if len(parsed) > MAX_SELECTED_SPECS:
        return [], [f"ui_browser_targeted_specs exceeds cap ({len(parsed)} > {MAX_SELECTED_SPECS})"]

    validated: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(parsed):
        if not isinstance(item, dict) or set(item) != {"suite", "spec"}:
            problems.append(f"entry {index} must be an object with exact keys suite and spec")
            continue
        suite = item.get("suite")
        spec = item.get("spec")
        if not isinstance(suite, str) or suite not in SUITE_CONFIGS:
            problems.append(f"entry {index} references disallowed suite: {suite!r}")
            continue
        if not isinstance(spec, str) or not is_safe_spec_filename(spec):
            problems.append(f"entry {index} references unsafe spec filename: {spec!r}")
            continue
        pair = (suite, spec)
        if pair in seen:
            problems.append(f"duplicate selection entry: {suite}:{spec}")
            continue
        seen.add(pair)
        validated.append(pair)
    return (validated if not problems else []), problems


def validate_ui_browser_targeted_outputs(
    outputs: dict,
    *,
    mode: str,
    docs_only: bool = False,
) -> list[str]:
    """Validate `changes` outputs for `ui-browser-targeted` inside `fast-gate`."""
    problems: list[str] = []
    raw_mode = outputs.get("ui_browser_targeted_mode", "")
    raw_specs = outputs.get("ui_browser_targeted_specs", "")
    if raw_mode not in ("run", "skip"):
        return [f"ui_browser_targeted_mode is missing or invalid: {raw_mode!r}"]

    if mode != "PR" or docs_only:
        if raw_mode != "skip":
            reason = "docs-only PR" if docs_only else mode
            problems.append(f"ui_browser_targeted_mode='run' is not valid for {reason}")
        if raw_specs not in ("", "[]", None):
            problems.append("ui_browser_targeted_specs must be empty when ui-browser-targeted is disallowed")
        return problems

    if raw_mode == "skip":
        if raw_specs not in ("", "[]", None):
            try:
                parsed = json.loads(raw_specs)
            except (TypeError, ValueError):
                problems.append("ui_browser_targeted_specs is invalid JSON when mode is skip")
            else:
                if parsed != []:
                    problems.append("ui_browser_targeted_specs must be [] when mode is skip")
        return problems

    _, entry_problems = validate_selection_entries(raw_specs, require_non_empty=True)
    problems.extend(entry_problems)
    return problems


_MAX_RUNTIME_SPECIFIER_CACHE_ENTRIES = 4096
_RUNTIME_SPECIFIER_CACHE: OrderedDict[bytes, frozenset[str]] = OrderedDict()


def _extract_runtime_specifiers(source: str) -> set[str]:
    """Extract runtime static module specifiers, excluding `import type` and `export type`."""
    from scripts.ci_ui_vitest_tia import _tokenize_js

    cache_key = hashlib.blake2b(source.encode("utf-8"), digest_size=16).digest()
    cached = _RUNTIME_SPECIFIER_CACHE.get(cache_key)
    if cached is not None:
        _RUNTIME_SPECIFIER_CACHE.move_to_end(cache_key)
        return set(cached)

    tokens = _tokenize_js(source)
    specifiers: set[str] = set()
    n = len(tokens)
    i = 0
    while i < n:
        kind, val = tokens[i]
        prev = tokens[i - 1] if i > 0 else None
        if kind == "ident" and val == "import" and prev != ("punct", "."):
            if i + 1 < n:
                nk, nv = tokens[i + 1]
                # Exclude `import type ...` (zero runtime rendering dependency).
                if (
                    (nk, nv) == ("ident", "type")
                    and i + 2 < n
                    and tokens[i + 2] not in (("ident", "from"), ("punct", ","))
                ):
                    i += 2
                    continue
                if (nk, nv) == ("punct", "("):
                    if (
                        i + 3 < n
                        and tokens[i + 2][0] == "str"
                        and tokens[i + 3] in (("punct", ")"), ("punct", ","))
                    ):
                        specifiers.add(tokens[i + 2][1])
                    i += 2
                    continue
                if nk == "str":
                    specifiers.add(nv)
                    i += 2
                    continue
                if nk == "ident" or (nk == "punct" and nv in ("*", "{")):
                    j = i + 1
                    brace_depth = 0
                    while j < n:
                        jk, jv = tokens[j]
                        if (jk, jv) == ("punct", "{"):
                            brace_depth += 1
                        elif (jk, jv) == ("punct", "}"):
                            brace_depth = max(0, brace_depth - 1)
                        elif brace_depth == 0:
                            if (jk, jv) == ("punct", ";"):
                                break
                            if (jk, jv) == ("ident", "from") and j + 1 < n and tokens[j + 1][0] == "str":
                                specifiers.add(tokens[j + 1][1])
                                i = j + 1
                                break
                            if (jk, jv) in (("ident", "import"), ("ident", "export")):
                                break
                        j += 1
            i += 1
            continue

        if kind == "ident" and val == "export" and prev != ("punct", "."):
            j = i + 1
            if j < n and tokens[j] == ("ident", "type"):
                i += 2
                continue
            if j < n and tokens[j] == ("punct", "*"):
                j += 1
                if j + 1 < n and tokens[j] == ("ident", "as") and tokens[j + 1][0] == "ident":
                    j += 2
                if j + 1 < n and tokens[j] == ("ident", "from") and tokens[j + 1][0] == "str":
                    specifiers.add(tokens[j + 1][1])
                    i = j + 2
                    continue
            elif j < n and tokens[j] == ("punct", "{"):
                brace_depth = 1
                j += 1
                while j < n and brace_depth > 0:
                    if tokens[j] == ("punct", "{"):
                        brace_depth += 1
                    elif tokens[j] == ("punct", "}"):
                        brace_depth -= 1
                    j += 1
                if j + 1 < n and tokens[j] == ("ident", "from") and tokens[j + 1][0] == "str":
                    specifiers.add(tokens[j + 1][1])
                    i = j + 2
                    continue
            i += 1
            continue
        i += 1
    _RUNTIME_SPECIFIER_CACHE[cache_key] = frozenset(specifiers)
    _RUNTIME_SPECIFIER_CACHE.move_to_end(cache_key)
    while len(_RUNTIME_SPECIFIER_CACHE) > _MAX_RUNTIME_SPECIFIER_CACHE_ENTRIES:
        _RUNTIME_SPECIFIER_CACHE.popitem(last=False)
    return specifiers


def _collect_ui_files(ui_root: Path) -> set[str]:
    files: set[str] = set()
    for sub in ("src", "e2e", "design"):
        base = ui_root / sub
        if not base.is_dir():
            continue
        for root, dirs, names in os.walk(base):
            dirs[:] = [
                d for d in dirs
                if d not in ("node_modules", "dist", ".artifacts", ".build")
            ]
            for name in names:
                p = Path(root) / name
                if p.is_symlink():
                    continue
                files.add(p.relative_to(ui_root).as_posix())
    return files


def _build_runtime_forward_graph(ui_root: Path, all_files: set[str]) -> dict[str, set[str]]:
    from scripts.ci_ui_vitest_tia import (
        JS_TS_EXTS,
        UiGraphError,
        _resolve_specifier,
        load_tsconfig_aliases,
    )

    aliases = load_tsconfig_aliases(ui_root)
    fwd: dict[str, set[str]] = {}
    for rel in sorted(all_files):
        full = ui_root / rel
        if rel.endswith(".css"):
            try:
                text = full.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            deps: set[str] = set()
            for match in CSS_IMPORT_RE.finditer(text):
                spec = match.group(1)
                if spec.startswith("."):
                    cand = posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec))
                    if cand in all_files:
                        deps.add(cand)
            fwd[rel] = deps
        elif rel.endswith(JS_TS_EXTS):
            try:
                text = full.read_text(encoding="utf-8")
                specs = _extract_runtime_specifiers(text)
            except (OSError, UnicodeDecodeError, UiGraphError):
                continue
            deps = set()
            for spec in specs:
                resolved = _resolve_specifier(rel, spec, all_files, aliases)
                if resolved:
                    deps.add(resolved)
            fwd[rel] = deps
    return fwd


def build_fixture_reverse_map(repo_root: Path) -> dict[str, set[tuple[str, str]]]:
    """Build hub-pruned `ui/src/... -> {(suite, spec)}` reverse ownership map."""
    ui_root = repo_root / "ui"
    if not ui_root.is_dir():
        return {}
    all_files = _collect_ui_files(ui_root)
    fwd = _build_runtime_forward_graph(ui_root, all_files)

    file_to_specs: dict[str, set[tuple[str, str]]] = defaultdict(set)
    file_to_groups: dict[str, set[str]] = defaultdict(set)

    for group in FIXTURE_GROUPS:
        roots = [r for r in group.roots if r in all_files]
        if not roots:
            continue
        root_set = set(roots)
        seen: set[str] = set()
        queue = deque(roots)
        while queue:
            cur = queue.popleft()
            if cur in seen:
                continue
            seen.add(cur)
            if cur not in root_set:
                if (
                    cur in GRAPH_STOP_FILES
                    or cur in group.local_stops
                    or cur.startswith(GRAPH_STOP_PREFIXES)
                    or (group.local_stop_prefixes and cur.startswith(group.local_stop_prefixes))
                ):
                    continue
            for nxt in fwd.get(cur, ()):
                if nxt not in seen:
                    queue.append(nxt)

        for rel in seen:
            if not rel.startswith("src/") or VITEST_FILE_RE.search(rel):
                continue
            if rel not in root_set and (
                rel in GRAPH_STOP_FILES
                or rel in group.local_stops
                or rel.startswith(GRAPH_STOP_PREFIXES)
                or (group.local_stop_prefixes and rel.startswith(group.local_stop_prefixes))
            ):
                continue
            repo_rel = f"ui/{rel}"
            file_to_groups[repo_rel].add(group.name)
            for sp in group.specs:
                file_to_specs[repo_rel].add(sp)

    return {
        path: specs
        for path, specs in file_to_specs.items()
        if len(file_to_groups[path]) <= MAX_FIXTURE_GROUP_FANOUT
    }


def _prefix_matches(path: str, prefix: str) -> bool:
    if prefix.endswith("/"):
        return path.startswith(prefix)
    if path == prefix:
        return True
    # Filename stem prefix (e.g. `ui/src/lib/chatScroll` matches `chatScroll.ts`, `chatScrollAnchor.ts`)
    if "." not in Path(prefix).name:
        return path.startswith(prefix) and "/" not in path[len(prefix):]
    return False


def _fixture_file_specs(path: str, repo_root: Path) -> list[tuple[str, str]]:
    specs: list[tuple[str, str]] = []
    for group in FIXTURE_GROUPS:
        if path in group.fixture_files:
            specs.extend(group.specs)
    if specs:
        return specs
    match = re.fullmatch(r"ui/e2e/([^/]+)/([^/]+)", path)
    if not match:
        return []
    suite, filename = match.group(1), match.group(2)
    if suite not in SUITE_CONFIGS or filename.endswith(".spec.ts"):
        return []
    if filename.endswith((".tsx", ".ts", ".html", ".css")):
        return _suite_config_specs(suite, repo_root)
    return []


def _suite_config_specs(suite: str, repo_root: Path) -> list[tuple[str, str]]:
    if suite not in SUITE_CONFIGS:
        return []
    seen: set[tuple[str, str]] = set()
    specs: list[tuple[str, str]] = []

    def append(pair: tuple[str, str]) -> None:
        if pair not in seen:
            seen.add(pair)
            specs.append(pair)

    for group in FIXTURE_GROUPS:
        if group.suite == suite:
            for pair in group.specs:
                append(pair)

    for rule_specs, _ in EXPLICIT_COMPONENT_RULES:
        for pair in rule_specs:
            if pair[0] == suite:
                append(pair)

    if suite == "workbench-general-build":
        for spec_name in sorted(WORKBENCH_BUILD_SPECS):
            append((suite, spec_name))

    if not specs:
        cfg = SUITE_CONFIGS[suite]
        suite_dir = repo_root / "ui" / "e2e" / cfg.spec_dir
        if suite_dir.is_dir():
            for entry in sorted(suite_dir.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_file():
                    continue
                name = entry.name
                if not is_safe_spec_filename(name):
                    continue
                if suite == "workbench-general" and (
                    name in WORKBENCH_BUILD_SPECS or name in WORKBENCH_IGNORED_DIRECT_SPECS
                ):
                    continue
                append((suite, name))

    return specs


def _spec_exists(repo_root: Path, suite: str, spec: str) -> bool:
    cfg = SUITE_CONFIGS.get(suite)
    if cfg is None or not is_safe_spec_filename(spec):
        return False
    spec_path = repo_root / "ui" / "e2e" / cfg.spec_dir / spec
    return spec_path.is_file() and not spec_path.is_symlink()


def select_ui_browser_specs_for_paths(
    paths: tuple[str, ...] | list[str],
    *,
    repo_root: Path,
    ui_browser_checks_route: str = "skip",
    verify_exists: bool = True,
) -> tuple[SelectedBrowserSpec, ...]:
    """Select priority-ordered, budget-capped Playwright specs for a list of repo-relative paths."""
    if not paths:
        return ()

    covered = set(ALWAYS_COVERED_PR_SPECS)
    if ui_browser_checks_route == "run":
        covered |= UI_BROWSER_CHECKS_SPECS

    # Only pay graph build cost if at least one changed file lives under ui/src/.
    has_ui_src_change = any(
        p.startswith("ui/src/") and not VITEST_FILE_RE.search(p)
        for p in paths
    )
    graph_rev = build_fixture_reverse_map(repo_root) if has_ui_src_change else {}

    chosen: dict[tuple[str, str], tuple[int, str]] = {}

    def add(suite: str, spec: str, priority: int, reason: str) -> None:
        if suite not in SUITE_CONFIGS or not is_safe_spec_filename(spec):
            return
        pair = (suite, spec)
        if pair in covered:
            return
        if verify_exists and not _spec_exists(repo_root, suite, spec):
            return
        prev = chosen.get(pair)
        if prev is None or priority < prev[0]:
            chosen[pair] = (priority, reason)

    for path in paths:
        if not isinstance(path, str) or not path.startswith("ui/"):
            continue
        if "\\" in path or "\x00" in path or ".." in path.split("/"):
            continue
        if VITEST_FILE_RE.search(path):
            continue
        if path.startswith("ui/design/frames/") and path.endswith(".design.tsx"):
            continue

        # Layer 1a: Direct E2E spec file edit.
        spec_match = re.fullmatch(r"ui/e2e/([^/]+)/([^/]+\.spec\.ts)", path)
        if spec_match:
            raw_suite, spec_name = spec_match.group(1), spec_match.group(2)
            if raw_suite == "workbench-general":
                if spec_name in WORKBENCH_IGNORED_DIRECT_SPECS:
                    continue
                suite = "workbench-general-build" if spec_name in WORKBENCH_BUILD_SPECS else "workbench-general"
            else:
                suite = raw_suite
            add(suite, spec_name, 1, f"direct-spec:{path}")
            continue

        # Layer 1b: Direct E2E fixture/helper file edit.
        fixture_specs = _fixture_file_specs(path, repo_root)
        if fixture_specs:
            for suite, spec_name in fixture_specs:
                add(suite, spec_name, 1, f"direct-fixture:{path}")
            continue

        # Layer 1c: Direct Playwright config edit.
        cfg_match = re.fullmatch(r"ui/playwright\.([^./]+)\.config\.ts", path)
        if cfg_match:
            suite = cfg_match.group(1)
            for s, spec_name in _suite_config_specs(suite, repo_root):
                add(s, spec_name, 1, f"direct-config:{path}")
            continue

        # Layer 2: Explicit component-prefix -> spec rules.
        for specs, prefixes in EXPLICIT_COMPONENT_RULES:
            for pref in prefixes:
                if _prefix_matches(path, pref):
                    for suite, spec_name in specs:
                        add(suite, spec_name, 2, f"explicit:{pref}")
                    break

        # Layer 3: Hub-pruned runtime static import graph.
        if path in graph_rev:
            for suite, spec_name in sorted(graph_rev[path]):
                add(suite, spec_name, 3, f"graph:{path}")

    if not chosen:
        return ()

    ordered = sorted(
        chosen.items(),
        key=lambda kv: (kv[1][0], SPEC_EST_SEC.get(kv[0], DEFAULT_SPEC_SEC), kv[0][0], kv[0][1]),
    )
    selected: list[SelectedBrowserSpec] = []
    used_sec = 0
    for (suite, spec), (priority, reason) in ordered:
        if len(selected) >= MAX_SELECTED_SPECS:
            break
        est = SPEC_EST_SEC.get((suite, spec), DEFAULT_SPEC_SEC)
        # Always include the very first selected spec; enforce time budget caps
        # on additional specs (including multi-spec P1 direct edits) so a single
        # runner never deterministically self-timeouts fast-gate.
        budget = MAX_P1_EST_SPEC_BUDGET_SEC if priority == 1 else MAX_EST_SPEC_BUDGET_SEC
        if selected and (used_sec + est > budget):
            continue
        selected.append(
            SelectedBrowserSpec(
                suite=suite,
                spec=spec,
                est_sec=est,
                priority=priority,
                reason=reason,
            )
        )
        used_sec += est
    return tuple(selected)


def select_ui_browser_tests(
    *,
    mode: str,
    docs_only: bool,
    scope: Scope | None,
    repo_root: Path,
    ui_browser_checks_route: str = "skip",
) -> UiBrowserTiaPlan:
    """Compute PR-only targeted Playwright plan for `ci_scope.py`."""
    if mode != "PR":
        return UiBrowserTiaPlan(mode="skip", reason=f"non-PR mode ({mode})")
    if docs_only:
        return UiBrowserTiaPlan(mode="skip", reason="docs-only PR")
    if scope is None:
        return UiBrowserTiaPlan(mode="skip", reason="no PR scope")
    paths = scope.verified_paths or (scope.paths if scope.routable else ())
    if not paths:
        return UiBrowserTiaPlan(mode="skip", reason="unroutable or empty PR scope")

    selected = select_ui_browser_specs_for_paths(
        paths,
        repo_root=repo_root,
        ui_browser_checks_route=ui_browser_checks_route,
        verify_exists=True,
    )
    if not selected:
        return UiBrowserTiaPlan(mode="skip", reason="no targeted UI browser specs matched")
    est_total = sum(item.est_sec for item in selected)
    return UiBrowserTiaPlan(
        mode="run",
        reason=f"selected {len(selected)} spec(s) (~{est_total}s est)",
        selected=selected,
    )


def run_selected_specs(
    raw_selection: str,
    *,
    ui_dir: Path,
    dry_run: bool = False,
) -> int:
    """Validate and execute selected Playwright specs without shell interpolation."""
    pairs, problems = validate_selection_entries(raw_selection, require_non_empty=True)
    if problems:
        for problem in problems:
            print(f"::error::Invalid ui-browser-targeted selection: {problem}", file=sys.stderr)
        return 2

    ui_root = ui_dir.resolve()
    if not ui_root.is_dir():
        print(f"::error::UI directory does not exist: {ui_dir}", file=sys.stderr)
        return 2

    # Group specs by suite (preserving priority order) and verify on-disk containment.
    grouped: dict[str, list[str]] = {}
    for suite, spec in pairs:
        cfg = SUITE_CONFIGS[suite]
        raw_cfg_path = ui_root / cfg.config
        cfg_path = raw_cfg_path.resolve()
        if raw_cfg_path.is_symlink() or not cfg_path.is_file() or not cfg_path.is_relative_to(ui_root):
            print(f"::error::Invalid Playwright config path for suite {suite}: {cfg.config}", file=sys.stderr)
            return 2
        suite_dir = (ui_root / "e2e" / cfg.spec_dir).resolve()
        if not suite_dir.is_dir() or not suite_dir.is_relative_to(ui_root):
            print(f"::error::Invalid Playwright suite dir for suite {suite}: {cfg.spec_dir}", file=sys.stderr)
            return 2
        raw_spec_path = suite_dir / spec
        spec_path = raw_spec_path.resolve()
        if raw_spec_path.is_symlink() or not spec_path.is_file() or not spec_path.is_relative_to(suite_dir):
            print(f"::error::Selected spec missing or escapes suite dir: {suite}:{spec}", file=sys.stderr)
            return 2
        grouped.setdefault(suite, []).append(spec)

    for suite, specs in grouped.items():
        cfg = SUITE_CONFIGS[suite]
        spec_args = [f"e2e/{cfg.spec_dir}/{spec}" for spec in specs]
        project_args = [f"--project={project}" for project in cfg.projects]
        cmd = ["npx", "--no-install", "playwright", "test", "--config", cfg.config, *project_args, *spec_args]
        print(f"Running targeted browser suite={suite} config={cfg.config} specs={','.join(specs)}", flush=True)
        if dry_run:
            print("DRY_RUN:", " ".join(cmd), flush=True)
            continue
        started = time.monotonic()
        res = subprocess.run(cmd, cwd=str(ui_root), check=False)
        elapsed = int(round(time.monotonic() - started))
        print(
            f"CI_BROWSER_TARGETED seconds={elapsed} exit={res.returncode} suite={suite} specs={','.join(specs)}",
            flush=True,
        )
        if res.returncode != 0:
            return res.returncode
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="Validate and run targeted Playwright specs.")
    run_parser.add_argument(
        "--selection-json",
        default=None,
        help="JSON array of {suite, spec} objects (defaults to UI_BROWSER_TARGETED_SPECS env var).",
    )
    run_parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path("ui"),
        help="Path to the ui/ directory.",
    )
    run_parser.add_argument("--dry-run", action="store_true", help="Validate and print commands without executing.")

    args = parser.parse_args(argv)
    if args.command == "run":
        raw = args.selection_json if args.selection_json is not None else os.environ.get("UI_BROWSER_TARGETED_SPECS", "")
        return run_selected_specs(raw, ui_dir=args.ui_dir, dry_run=args.dry_run)
    return 2


if __name__ == "__main__":
    sys.exit(main())
