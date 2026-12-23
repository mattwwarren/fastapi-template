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
- Template version (commit hash)
- Configuration choices made during generation

### Updating a Generated Project

To pull in template improvements:

```bash
cd /path/to/your-project

# Check current status
git status  # Should be clean

# Pull template changes
copier update --trust

# Run verification
uv run ruff check .
uv run mypy .
uv run pytest

# Commit the update
git commit -m "Merge template improvements"
```

### Drift Checking

Monitor if your project is behind the template by comparing the `_commit` in `.copier-answers.yml` against the current template HEAD:

```bash
# Check what commit your project was generated from
grep "_commit:" /path/to/your-project/.copier-answers.yml

# See what changed since then
git log --oneline <that-commit>..HEAD
```

To update: `cd /path/to/your-project && copier update --trust`

---

## Handling Updates and Conflicts

### Standard Update (Backward-Compatible Changes)

```bash
cd /path/to/your-project

# Check current status
git status  # Should be clean

# Pull template changes
copier update --trust

# Run verification
uv run ruff check .
uv run mypy .
uv run pytest

# Commit the update
git commit -m "Merge template improvements"
```

### Conflict Resolution

If `copier update` detects conflicts:

```bash
cd /path/to/your-project
copier update --trust
# Conflict detected!

# Check status
git status

# Resolve conflicts
vim <conflicted-file>
# Edit conflict markers (<<<<<<<, =======, >>>>>>>)

# Mark as resolved
git add <conflicted-file>

# Complete merge
git commit -m "Merge template changes, resolve conflicts"

# Verify
uv run pytest
```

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
