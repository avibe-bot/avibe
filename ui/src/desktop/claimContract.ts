// What the Workbench and the App's shell agree on about the claim dialog. The shell's own test reads
// this file (desktop/src-tauri/src/instance_client.rs); claimRequestPages.test.ts holds the pages to it.

/** The pages with 「开启远程访问」, which ask the shell for its claim dialog. For a page the shell
 *  does not know it opens nothing. */
export const DESKTOP_CLAIM_PAGES = ['/settings/remote-access', '/setup/remote-access'];
/** The shell turned a page's request for the claim dialog down. An older shell says nothing. */
export const DESKTOP_CLAIM_REFUSED_EVENT = 'avibe:desktop-claim-refused';
