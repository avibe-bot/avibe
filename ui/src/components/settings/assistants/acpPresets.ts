export type AcpAssistantPreset = {
  id: string;
  name: string;
  command: string;
  publisher?: string;
};

/**
 * Bundled common ACP assistants derived from the ACP Registry
 * (https://agentclientprotocol.com/get-started/registry), excluding backends
 * Avibe ships natively (Claude Code, Codex, OpenCode, Antigravity).
 *
 * Every preset prefills a local CLI command only — Avibe never auto-downloads
 * or executes packages via npx/uvx on the user's behalf.
 */
export const ACP_ASSISTANT_PRESETS: readonly AcpAssistantPreset[] = [
  // Featured popular assistants first
  { id: 'gemini', name: 'Gemini CLI', command: 'gemini --acp', publisher: 'Google' },
  { id: 'cursor', name: 'Cursor', command: 'cursor-agent acp' },
  { id: 'github-copilot-cli', name: 'GitHub Copilot', command: 'copilot --acp' },
  { id: 'kimi', name: 'Kimi', command: 'kimi acp', publisher: 'Moonshot AI' },
  { id: 'cline', name: 'Cline', command: 'cline --acp' },
  { id: 'goose', name: 'Goose', command: 'goose acp', publisher: 'Block' },
  { id: 'qwen-code', name: 'Qwen Code', command: 'qwen --acp', publisher: 'Alibaba' },
  { id: 'kiro', name: 'Kiro CLI', command: 'kiro-cli acp', publisher: 'AWS' },
  { id: 'devin', name: 'Devin', command: 'devin acp', publisher: 'Cognition' },
  { id: 'junie', name: 'Junie', command: 'junie --acp=true', publisher: 'JetBrains' },
  { id: 'grok-build', name: 'Grok Build', command: 'grok agent stdio', publisher: 'xAI' },
  { id: 'mistral-vibe', name: 'Mistral Vibe', command: 'vibe-acp', publisher: 'Mistral' },
  // Full ACP registry catalog (alphabetical)
  { id: 'agoragentic-acp', name: 'Agoragentic', command: 'agoragentic-mcp --acp' },
  { id: 'amp-acp', name: 'Amp', command: 'amp-acp', publisher: 'Sourcegraph' },
  { id: 'auggie', name: 'Auggie CLI', command: 'auggie --acp', publisher: 'Augment' },
  { id: 'autohand', name: 'Autohand Code', command: 'autohand --acp' },
  { id: 'bob', name: 'Bob', command: 'bob acp', publisher: 'IBM' },
  { id: 'codebuddy-code', name: 'Codebuddy Code', command: 'codebuddy-code --acp', publisher: 'Tencent' },
  { id: 'cortex-code', name: 'Cortex Code', command: 'cortex acp serve', publisher: 'Snowflake' },
  { id: 'corust-agent', name: 'Corust Agent', command: 'corust-agent-acp' },
  { id: 'crow-cli', name: 'crow-cli', command: 'crow-cli acp' },
  { id: 'deepagents', name: 'DeepAgents', command: 'deepagents-acp' },
  { id: 'dimcode', name: 'DimCode', command: 'dimcode acp' },
  { id: 'dirac', name: 'Dirac', command: 'dirac-cli --acp' },
  { id: 'factory-droid', name: 'Factory Droid', command: 'droid exec --output-format acp-daemon', publisher: 'Factory' },
  { id: 'fast-agent', name: 'fast-agent', command: 'fast-agent-acp -x' },
  { id: 'glm-acp-agent', name: 'GLM Agent', command: 'glm-acp-agent', publisher: 'Zhipu AI' },
  { id: 'harn', name: 'Harn', command: 'harn serve acp' },
  { id: 'kilo', name: 'Kilo', command: 'kilo acp' },
  { id: 'kimchi', name: 'Kimchi', command: 'kimchi --mode acp' },
  { id: 'kimi-code', name: 'Kimi Code', command: 'kimi-code acp', publisher: 'Moonshot AI' },
  { id: 'minimax-code', name: 'MiniMax Code', command: 'minimax-code acp', publisher: 'MiniMax' },
  { id: 'minion-code', name: 'Minion Code', command: 'minion-code acp' },
  { id: 'muse-code', name: 'Muse Code', command: 'muse acp' },
  { id: 'nova', name: 'Nova', command: 'nova acp' },
  { id: 'pi-acp', name: 'pi ACP', command: 'pi-acp' },
  { id: 'poolside', name: 'Poolside', command: 'pool acp' },
  { id: 'qoder', name: 'Qoder CLI', command: 'qodercli --acp' },
  { id: 'sigit', name: 'siGit Code', command: 'sigit' },
  { id: 'stakpak', name: 'Stakpak', command: 'stakpak acp' },
  { id: 'vtcode', name: 'VT Code', command: 'vtcode acp' },
];
