# FastAPI Template Deployment Guide

Documentation for deploying projects from the fastapi-template using the runnable-first workflow.

## Overview: Runnable-First Template

This template uses a **runnable-first** architecture:

- **Main branch** contains runnable Python code (`{{ project_slug }}/`)
- **`copier` branch** contains the Copier template, generated from `main` after
  application CI and template validation pass and a final check confirms the
  source commit is still the current `main` tip

This approach provides several benefits:
- Developers can work directly on main branch with full IDE support
- No need to generate test instances during development
- CI/CD runs against real Python code
- Template generation is automated and consistent

---

## Deployment Workflow

### For External Users (Recommended)

Generate a new project from the latest validated `main` snapshot:

Review the template source before using `--trust`; it allows Copier to execute
task code from the template. Without `--data project_name=...`, Copier prompts
for the human-readable project name and derives `project_slug` from it.

```bash
# Create a new service from the template
copier copy gh:mattwwarren/fastapi-template --vcs-ref copier --trust my-service

# Answer the prompts for project configuration
# Project name, auth settings, storage provider, etc.

# Navigate to your new project
cd my-service

# Install dependencies
uv sync

# Run initial verification
uv run ruff check .
uv run mypy .
uv run pytest
```

**Note**: The `--vcs-ref copier` flag ensures you're using the templatized version, not the runnable main branch.

### For Local Testing (Contributors)

If you're contributing to the template and want to test generation locally:

```bash
# Step 1: Generate the template from runnable code
cd /path/to/fastapi-template
./scripts/templatize.sh

# Step 2: Generate a test project from the local template
copier copy .templatized/ /path/to/test-project --trust

# Step 3: Verify the generated project
cd /path/to/test-project
uv sync
uv run ruff check .
uv run mypy .
uv run pytest
```

---

## For Contributors

### Development Workflow

1. **Clone the repository**
   ```bash
   git clone https://github.com/mattwwarren/fastapi-template.git
   cd fastapi-template
   ```

2. **Work directly on main branch**
   ```bash
   # Make your changes to {{ project_slug }}/
   vim {{ project_slug }}/services/user_service.py

   # Run verification
   uv run ruff check .
   uv run mypy .
   uv run pytest
   ```

3. **Use git worktrees for parallel development** (optional)
   ```bash
   # Create a worktree for a feature branch
   git worktree add ../fastapi-template-feature feature-branch
   cd ../fastapi-template-feature
   ```

4. **Test template generation** (before merge)
   ```bash
   # Generate templatized version
   ./scripts/templatize.sh

   # Test generation
   copier copy .templatized/ /tmp/test-project --trust
   cd /tmp/test-project
   uv run pytest
   ```

### Automatic Publication and Recovery

Every push to `main` starts independent application CI and template validation.
Only after both pass does the serialized publisher compare live `main` with the
validated commit and update `copier` using a lease on its previously observed
tip. A failed check, stale source, or competing `copier` update leaves the
published branch unchanged.

To recover a failed or superseded publication, a maintainer can dispatch
**Publish Copier Template** from the `main` branch in GitHub Actions. The
dispatch still runs both checks and the final `main` freshness check.

### File Structure

```
fastapi-template/
├── {{ project_slug }}/         # Runnable Python package (main branch)
│   ├── api/
│   ├── models/
│   ├── services/
│   └── main.py
├── tests/                    # Tests for the template
├── scripts/
│   ├── templatize.sh        # Generate template from runnable code
│   └── ...
├── copier.yaml              # Copier configuration
├── _tasks.py                # Post-generation tasks
└── .github/workflows/       # CI/CD including templatization
```

---

## Instance Management (For Generated Projects)

Once you've generated a project, you can track and update it:

### Tracking Template Versions

Generated projects contain a `.copier-answers.yml` file that tracks:
- Source template location
- Template revision (`_commit`), which belongs to the template repository
- Configuration choices made during generation

### Updating a Generated Project

The published `copier` branch is replaced with an untagged snapshot. Its old
commit can disappear, and Copier may reject the downgrade before showing the
template warning. Follow the isolated preview and selective adoption procedure
in [Updating from Template](GETTING-STARTED.md#updating-from-template). Review
the exact template commit before using `--trust`; never force regeneration in
the working project.

### Drift Checking

Use `_commit` in `.copier-answers.yml` to identify the template revision used
for generation. It is not a commit in the generated project's Git history, so
do not compare it with `git log` in that project. For a published snapshot,
capture and review the new template SHA before regenerating an isolated
candidate.

```bash
# Review the saved source and template revision
grep -E '^(_src_path|_commit):' .copier-answers.yml
```

Only use `copier update` with a trusted, versioned source whose history is
reachable, and pin the same tag or commit for preview and application.

---

## Handling Updates and Conflicts

### Standard Update (Backward-Compatible Changes)

Use this path only for trusted, versioned sources with reachable history and
an ordered target. Preview in a disposable project copy, then use the exact
same pinned target in the clean original project:

```bash
target="v2.0.0"
# In a disposable copy:
copier update --trust --skip-tasks --defaults --vcs-ref "$target"

# After reviewing the disposable copy, in the original project:
copier update --trust --defaults --vcs-ref "$target"
```

### Conflict Resolution

If `copier update` detects conflicts, keep the working tree and answers file
intact while resolving them. For the moving published snapshot, stop and use
the isolated regeneration procedure in the generated-project guide instead.

**Tips**:
- Template often has best practices - prefer template version
- Document why project customization is needed
- Consider contributing customizations back to template

---

## Update Schedule

Recommended update cadence for generated projects:

| Update Type | Frequency | Urgency | Example |
|-------------|-----------|---------|---------|
| Security patches | Within 1 week | Critical | Auth bypass, SQL injection |
| Bug fixes | Within 2 weeks | High | Validation bug, logic error |
| Features | Within 1 month | Medium | New utility, performance improvement |
| Breaking changes | As needed | High | Major dependency upgrade, API redesign |

---

## Contributing Back

If you discover a bug or pattern in your project that would help others:

1. **Verify it's general** - Not specific to your business domain
2. **Create a PR against main branch** - Work directly on the runnable code
3. **Test thoroughly** - Run full test suite
4. **Document the change** - Update docs if needed

Example: If you improve email validation:

```python
# In your project: my_service/models/validators.py
def validate_email(email: str) -> bool:
    """Handle international domains and plus-addressing."""
    # ... your implementation

# Contribute to template: {{ project_slug }}/models/validators.py
# Same implementation, contributes to the runnable code
```

---

## Resources

- **Setup Guide**: See template [README.md](README.md)
- **Configuration**: See [CONFIGURATION-GUIDE.md](CONFIGURATION-GUIDE.md)
- **Quick Start**: See [QUICKSTART.md](QUICKSTART.md)
- **Python Patterns**: See [PYTHON-PATTERNS.md](PYTHON-PATTERNS.md)
