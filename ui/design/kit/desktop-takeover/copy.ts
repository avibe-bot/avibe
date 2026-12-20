// Words for the Desktop take-over frames (ui/design: desktop/takeover/*). Chinese: the dialog (title,
// body, small line, buttons), the refusals, the restored failure and the Settings row are Product's
// text as the owner read it (2026-12-20), with the section named as the product names it (常规);
// `progress` is the engine writer's proposal; the `offered` lines were new with these frames: the owner
// approved those on the card and the toast (2026-12-21), and Product, to whom he left details of this
// size, approved the managed row and wrote the second instruction of the unrecovered card. English is a
// working translation and needs a copy read. The builder moves all of it into the product's catalogs.
export interface TakeoverCopy {
  title: string;
  body: [string, string];
  declineNote: string;
  accept: string;
  decline: string;
  close: string;
  refusedDatabaseAhead: string;
  failedRestored: string;
  progress: { checking: string; stopping: string; starting: string; updatingCli: string; rollingBack: string };
  offered: {
    keepOpen: string;
    finished: string;
    recovering: string;
    unrecoveredDo: [string, string, string];
    /** When Desktop's own Avibe, or its vibe command, is already in place: a terminal cannot help. */
    unrecoveredDesktopDo: string;
    /** When Desktop's vibe command is in place and the command-line Avibe cannot be started as it is: every
     *  step that makes Try again work, the terminal named once. The install line itself is under it. */
    unrecoveredReinstallDo: [string, string, string];
    /** Chinese gives each sentence its own row; English is one string and wraps at its spaces. */
    unrecoveredWhy: string[];
    managed: string;
    managedDescription: string;
  };
  row: { title: string; description: string; action: string; updateFirst: string };
}

export const takeoverZh: TakeoverCopy = {
  title: '交给 Avibe 桌面端管理？',
  body: [
    '这台电脑上的 Avibe 是用命令行安装的。切换后由桌面端负责启动、停止和更新；数据、会话和终端里的 vibe 命令都保留。',
    '切换时服务会重启一次，正在进行的工作会被中断。以后可以在「设置 › 常规」里再切换。',
  ],
  declineNote: '暂不切换时，桌面端只连接现有服务，不替你启停或更新。',
  accept: '切换到桌面端管理',
  decline: '暂不切换',
  close: '关闭',
  refusedDatabaseAhead: '当前数据版本高于这个桌面应用支持的版本。没有改动任何内容；请先更新 Avibe 桌面应用后再切换。',
  failedRestored: '没能完成切换，已恢复为你原来的命令行版 Avibe（登录自启设置也已保持原样）。你可以继续正常使用，稍后在「设置 › 常规」里再试。',
  progress: {
    checking: '正在检查版本与环境…',
    stopping: '正在停止命令行版 Avibe…',
    starting: '正在启动 Avibe…',
    updatingCli: '正在更新终端里的 vibe 命令…',
    rollingBack: '切换未能完成，正在恢复命令行版 Avibe…',
  },
  offered: {
    keepOpen: '请先不要关闭 Avibe。',
    finished: '已切换到桌面端管理',
    recovering: '上次切换没有完成，正在恢复…',
    unrecoveredDo: ['在终端里运行 ', 'vibe start', '，然后点「重试」。'],
    unrecoveredDesktopDo: '退出 Avibe 桌面端，再重新打开。',
    unrecoveredReinstallDo: ['在终端里重新运行 Avibe 安装脚本，再运行 ', 'vibe start', '，然后点「重试」。'],
    unrecoveredWhy: ['上次切换没有完成，也没能自动恢复。', '数据和会话都还在。'],
    managed: '已启用',
    managedDescription: '启停和更新由桌面端管理，终端里的 vibe 命令照常可用。',
  },
  row: {
    title: '由桌面端管理本机 Avibe',
    description: '桌面端现在连接的是你用命令行安装的 Avibe。切换后，启停和更新由桌面端管理，终端里的 vibe 命令照常可用。',
    action: '切换为桌面端管理',
    updateFirst: '请先更新 Avibe 桌面应用后再切换',
  },
};

export const takeoverEn: TakeoverCopy = {
  title: 'Let Avibe Desktop manage Avibe?',
  body: [
    'Avibe on this computer was installed from the command line. After the switch, Avibe Desktop starts, stops and updates it; your data, your Sessions and the vibe command in your terminal all stay.',
    'The service restarts once during the switch, and work in progress is interrupted. You can switch later in Settings › General.',
  ],
  declineNote: 'If you do not switch, Avibe Desktop only connects to the service you already run; it does not start, stop or update it.',
  accept: 'Switch to Desktop',
  decline: 'Not now',
  close: 'Close',
  refusedDatabaseAhead: 'Your Avibe data uses a newer format than this desktop app supports. Nothing was changed; update Avibe Desktop first, then switch.',
  failedRestored: 'The switch did not finish, and your command-line Avibe is running again as before (its login setting too). You can keep using it and try again later in Settings › General.',
  progress: {
    checking: 'Checking version and environment…',
    stopping: 'Stopping command-line Avibe…',
    starting: 'Starting Avibe…',
    updatingCli: 'Updating the vibe command in your terminal…',
    rollingBack: 'The switch could not finish. Restoring command-line Avibe…',
  },
  offered: {
    keepOpen: 'Please keep Avibe open.',
    finished: 'Avibe Desktop now manages Avibe',
    recovering: 'The last switch did not finish. Restoring…',
    unrecoveredDo: ['Run ', 'vibe start', ' in a terminal, then press Try again.'],
    unrecoveredDesktopDo: 'Quit Avibe Desktop, then open it again.',
    unrecoveredReinstallDo: ['In a terminal, run the Avibe install script again, then run ', 'vibe start', ', and press Try again.'],
    unrecoveredWhy: ['The last switch did not finish and could not be undone by itself. Your data and Sessions are still here.'],
    managed: 'On',
    managedDescription: 'Avibe Desktop starts, stops and updates Avibe; the vibe command in your terminal keeps working.',
  },
  row: {
    title: 'Manage local Avibe with Desktop',
    description: 'Avibe Desktop is connected to the Avibe you installed from the command line. After the switch, Desktop starts, stops and updates it, and the vibe command in your terminal keeps working.',
    action: 'Switch to Desktop',
    updateFirst: 'Update Avibe Desktop before switching',
  },
};

/** The install line as the public install page gives it, word for word. The build reads it from one
 *  constant that the docs check reads too, so the card and the docs cannot drift. */
export const INSTALL_COMMAND = 'curl -fsSL https://avibe.bot/install.sh | bash';

export const takeoverCopy = (language: string): TakeoverCopy => (language.toLowerCase().startsWith('en') ? takeoverEn : takeoverZh);
