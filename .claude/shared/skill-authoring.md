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

## Ownership and upstream imports

List every hand-authored skill directory in `.claude/skills/hand-authored.txt`. The initial package list in `.claude/skills/README.md` records upstream-owned names. The collision checker validates those claims against installed entries and can inspect an isolated incoming skills directory before transfer:

```sh
uv run --with pyyaml python scripts/check_skill_collisions.py --incoming /path/to/project/.claude/skills
```

The same read-only check runs in pre-commit and CI. Hand-authored skills have precedence. On collision, keep the local file untouched, skip the upstream candidate, omit it from the transferred files and package list, then rerun the check against the remaining candidates. Once an upstream skill has overwritten a local file at the identical path without a recorded ownership claim, the two sources cannot be distinguished from the copied file alone.
