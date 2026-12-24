# Vendored package skills

These directories contain package skills, not hand-authored guidance:

- `fastapi/` from FastAPI 0.141.1
- `sqlmodel/` from SQLModel 0.0.47

Keep upstream skills directly under `.claude/skills/<name>/` so package names remain visible to `library-skills --check --claude`. Before importing, compare discovered names with existing skill directories. Stop on a collision and resolve ownership before copying; never overwrite a local skill.

The pinned installer invocation is:

```sh
uvx library-skills@0.0.5 install --claude --yes --copy --all
```

The installer writes both `.claude/skills/<name>/` and universal `.agents/skills/<name>/` copies. Run it from an isolated temporary project, then bring only the Claude copies into this repository. Because `--copy` creates regular files instead of symlinks, `library-skills --check --claude` reports these directories as `hand-authored`; DRIFT-3 defines the source comparison used to refresh them.

Keep template-specific policy in local skills and docs. Do not edit these package-owned directories to reconcile upstream guidance. See DRIFT-3 for the refresh workflow.

## Upstream licenses

MIT License (MIT)

Copyright (c) 2018 Sebastián Ramírez (FastAPI)

Copyright (c) 2021 Sebastián Ramírez (SQLModel)

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
