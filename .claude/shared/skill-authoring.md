# Skill Authoring

## Entry point

Use lowercase kebab-case for the skill directory and set `name` to the same value. Name the entry file exactly `SKILL.md`.

```yaml
---
name: follow-logs
description: "Use when the user asks to follow, tail, or stream service logs."
argument-hint: "[service-name]" # Optional Claude-specific argument hint.
---
```

`name` identifies the skill. Write `description` as a trigger: say when the skill applies. `argument-hint` is optional and describes expected slash-command arguments.

Keep `SKILL.md` around 50 lines, including frontmatter. It should explain the main workflow and route readers to details.

## References

Move material that pushes the entry past roughly 50 lines, or a distinct topic, to `references/<topic>.md`. Use a lowercase kebab-case topic filename and link it from `SKILL.md` with a relative path. Say when to open each reference.

The [follow-logs skill](../skills/follow-logs/SKILL.md) shows this layout with separate debugging and structured-log references.
