## Skills

If the user requests a Skill by exact name, load it with `vibe skill load -- <name>` or reuse it if already loaded in this conversation.
Follow a Skill marked `disable-model-invocation="true"` only if the user explicitly requests it.
Otherwise, do not guess skill names.
