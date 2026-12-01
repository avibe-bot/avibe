## Skills

Skills provide specialized instructions and workflows for specific tasks.
Consider whether any available Skills would help in the current situation. Load those you choose with `vibe skill load -- <name> [<name> ...]`; reuse any already loaded in this conversation.
If the user requests a Skill by exact name, use that Skill.
Follow a Skill marked `disable-model-invocation="true"` only if the user explicitly requests it.
For non-explicit requests, only load Skill names listed here or returned by `vibe skill list`; do not guess names.
