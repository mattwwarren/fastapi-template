# FastAPI Template (Copier Branch)

This branch contains the Copier template generated from the main branch.

## Usage

Review the template source before using `--trust`; that flag allows Copier
to execute task code from the template during generation. Without a
`project_name` value, Copier prompts for the human-readable project name
and derives `project_slug` from it.

```bash
copier copy gh:mattwwarren/fastapi-template --vcs-ref copier --trust my-project
```

Or with specific options:

```bash
copier copy gh:mattwwarren/fastapi-template --vcs-ref copier --trust my-project \
  --data project_name="My API Service" \
  --data auth_enabled=true \
  --data auth_provider=ory
```

## Template Variables

See `copier.yaml` for all available configuration options.

## Source and updates

Every push to `main` starts application CI and template validation.
The publisher updates this branch only after both pass and a final check
confirms `main` still points to the validated source commit. Maintainers
can recover a failed or superseded publication by dispatching Publish
Copier Template from `main`; the same checks still apply.

This branch is generated. Do not edit it directly; make changes in `main`.

See the [main branch](https://github.com/mattwwarren/fastapi-template) for
development instructions and contribution guidelines.
