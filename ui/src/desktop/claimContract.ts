// What the Workbench and the App's shell agree on about the claim dialog. The shell's own test reads
// this file (desktop/src-tauri/src/instance_client.rs).

/** The pages with 「开启远程访问」, which ask the shell for its claim dialog. For a page the shell
 *  does not know it opens nothing. */
export const DESKTOP_CLAIM_PAGES = ['/settings/remote-access', '/setup/remote-access'] as const;
/** Whoever asks names the page it stands on, so that a page missing above does not compile. */
export type DesktopClaimPage = (typeof DESKTOP_CLAIM_PAGES)[number];
/** The shell turned a page's request for the claim dialog down. An older shell says nothing. */
export const DESKTOP_CLAIM_REFUSED_EVENT = 'avibe:desktop-claim-refused';
