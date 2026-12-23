#!/usr/bin/env bash
# templatize.sh - Convert runnable fastapi_template to copier template
#
# This script transforms the working Python project back into a Copier template
# by replacing hardcoded "fastapi_template" references with Jinja2 template
# variables ({{ project_slug }}).
#
# Usage:
#   ./scripts/templatize.sh [output_dir]
#
# Arguments:
#   output_dir - Target directory for templatized output (default: .templatized)
#
# The script:
# 1. Copies the project excluding dev artifacts (.git, __pycache__, .venv, etc.)
# 2. Renames fastapi_template/ directory to {{ project_slug }}/
# 3. Replaces "fastapi_template" with "{{ project_slug }}" in Python files
# 4. Updates pyproject.toml, alembic.ini, alembic/env.py
# 5. Preserves existing Jinja2 files and the Copier answers template

set -euo pipefail

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Script directory (resolve symlinks)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Default output directory
OUTPUT_DIR="${1:-.templatized}"

# Convert to absolute path if relative
if [[ ! "${OUTPUT_DIR}" = /* ]]; then
    OUTPUT_DIR="${PROJECT_ROOT}/${OUTPUT_DIR}"
fi

echo -e "${GREEN}=== Templatization Script ===${NC}"
echo "Source: ${PROJECT_ROOT}"
echo "Output: ${OUTPUT_DIR}"
echo ""

# Clean output directory if it exists
if [[ -d "${OUTPUT_DIR}" ]]; then
    echo -e "${YELLOW}Removing existing output directory...${NC}"
    rm -rf "${OUTPUT_DIR}"
fi

# Create output directory
mkdir -p "${OUTPUT_DIR}"

# Step 1: Copy project excluding dev artifacts
echo -e "${GREEN}[1/6] Copying project (excluding dev artifacts)...${NC}"

# Files and directories to exclude
EXCLUDE_PATTERNS=(
    ".git"
    ".venv"
    ".python"
    "__pycache__"
    "*.pyc"
    "*.pyo"
    "*.pyd"
    ".pytest_cache"
    ".mypy_cache"
    ".ruff_cache"
    ".coverage"
    "coverage.json"
    "htmlcov"
    ".env"
    ".env.*"
    "*.egg-info"
    "build"
    "dist"
    ".build"
    ".dist"
    ".DS_Store"
    ".devspace"
    # Why: gitignored cw dev-tool artifacts (e.g. .cw/plan.md) leaked into
    # templatized output during agent-driven development, tripping the
    # remaining-references self-check even though it's never present in a
    # fresh CI checkout.
    ".cw"
    ".claude/cw-context.json*"
    ".claude/review-verdict.*"
    "uploads"
    "docs/_build"
    ".templatized"
    "uv.lock"
    # Template infrastructure files (not for generated projects)
    ".github/workflows/publish-template.yml"
    ".github/workflows/validate-template.yml"
    "scripts/templatize.sh"
)

# Build rsync exclude arguments
RSYNC_EXCLUDES=()
for pattern in "${EXCLUDE_PATTERNS[@]}"; do
    RSYNC_EXCLUDES+=("--exclude=${pattern}")
done

# Copy using rsync (preserves symlinks, permissions)
rsync -a "${RSYNC_EXCLUDES[@]}" "${PROJECT_ROOT}/" "${OUTPUT_DIR}/"

echo "  Copied $(find "${OUTPUT_DIR}" -type f | wc -l) files"

# Template variable - the target directory name with Jinja2 syntax
# Use hex codes in sed pattern to avoid brace interpretation issues
TEMPLATE_VAR='{{ project_slug }}'
SED_REPLACEMENT='\x7B\x7B project_slug \x7D\x7D'
DNS_LABEL_REPLACEMENT="{{ (project_slug | lower | replace('_', '-')).strip('-') }}"

# Step 2: Replace fastapi_template references in Python files FIRST (before rename)
# This avoids dealing with curly braces in paths
echo -e "${GREEN}[2/6] Replacing references in Python files...${NC}"

# Find all .py files in fastapi_template directory
if [[ ! -d "${OUTPUT_DIR}/fastapi_template" ]]; then
    echo -e "${RED}ERROR: fastapi_template/ directory not found${NC}"
    exit 1
fi

PY_COUNT=0
while IFS= read -r -d '' file; do
    if grep -q "fastapi_template" "$file" 2>/dev/null; then
        # Replace fastapi_template with {{ project_slug }}
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "$file"
        ((PY_COUNT++)) || true  # Prevent exit on first increment (0 returns false)
    fi
done < <(find "${OUTPUT_DIR}/fastapi_template" -name "*.py" -print0 2>/dev/null)

echo "  Updated ${PY_COUNT} Python files in package"

# The logging YAML holds an ext:// reference to the package settings singleton.
LOGGING_CONFIG="${OUTPUT_DIR}/fastapi_template/core/logging.yaml"
if [[ -f "${LOGGING_CONFIG}" ]]; then
    sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${LOGGING_CONFIG}"
    echo "  Updated: fastapi_template/core/logging.yaml"
fi

# Step 3: Rename fastapi_template/ to {{ project_slug }}/
echo -e "${GREEN}[3/6] Renaming package directory...${NC}"

mv "${OUTPUT_DIR}/fastapi_template" "${OUTPUT_DIR}/${TEMPLATE_VAR}"
echo "  Renamed: fastapi_template/ -> ${TEMPLATE_VAR}/"

# Keep the single-tenant implementation and real-app acceptance test out of
# authenticated and explicitly isolated generated projects.
for conditional_file in \
    "${TEMPLATE_VAR}/services/single_tenant.py" \
    "${TEMPLATE_VAR}/tests/integration/test_public_single_tenant.py"; do
    source_path="${OUTPUT_DIR}/${conditional_file}"
    if [[ -f "${source_path}" ]]; then
        target_path="${OUTPUT_DIR}/${conditional_file%/*}/{% if not auth_enabled and not multi_tenant %}${conditional_file##*/}{% endif %}"
        mv "${source_path}" "${target_path}"
    fi
done

# Step 4: Update configuration files at project root
echo -e "${GREEN}[4/6] Updating configuration files...${NC}"

# pyproject.toml - replace package references
if [[ -f "${OUTPUT_DIR}/pyproject.toml" ]]; then
    sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${OUTPUT_DIR}/pyproject.toml"
    echo "  Updated: pyproject.toml"
fi

# alembic.ini - no changes needed (doesn't reference fastapi_template)
echo "  Checked: alembic.ini (no changes needed)"

# alembic/env.py - replace import references
if [[ -f "${OUTPUT_DIR}/alembic/env.py" ]]; then
    sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${OUTPUT_DIR}/alembic/env.py"
    echo "  Updated: alembic/env.py"
fi

# tests/ directory - replace references in test files
if [[ -d "${OUTPUT_DIR}/tests" ]]; then
    TEST_COUNT=0
    while IFS= read -r -d '' file; do
        if grep -q "fastapi_template" "$file" 2>/dev/null; then
            sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "$file"
            ((TEST_COUNT++)) || true
        fi
    done < <(find "${OUTPUT_DIR}/tests" -name "*.py" -print0 2>/dev/null)
    echo "  Updated ${TEST_COUNT} test files"
fi

# _tasks.py - if it references the package
if [[ -f "${OUTPUT_DIR}/_tasks.py" ]]; then
    if grep -q "fastapi_template" "${OUTPUT_DIR}/_tasks.py" 2>/dev/null; then
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${OUTPUT_DIR}/_tasks.py"
        echo "  Updated: _tasks.py"
    fi
fi

# Dockerfile - COPY command references the package directory
if [[ -f "${OUTPUT_DIR}/Dockerfile" ]]; then
    if grep -q "fastapi_template" "${OUTPUT_DIR}/Dockerfile" 2>/dev/null; then
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${OUTPUT_DIR}/Dockerfile"
        echo "  Updated: Dockerfile"
    fi
fi

# devspace.yaml - container and deployment references
if [[ -f "${OUTPUT_DIR}/devspace.yaml" ]]; then
    if grep -q "fastapi_template" "${OUTPUT_DIR}/devspace.yaml" 2>/dev/null; then
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${OUTPUT_DIR}/devspace.yaml"
        echo "  Updated: devspace.yaml"
    fi
    sed -i "/^name: / s@fastapi-template@${DNS_LABEL_REPLACEMENT}@" "${OUTPUT_DIR}/devspace.yaml"
fi

# Keep the source checkout runnable while deriving generated deployment names
# from the effective Copier slug.
if [[ -f "${OUTPUT_DIR}/scripts/devspace-defaults.sh" ]]; then
    sed -i "/^DEFAULT_DEPLOYMENT_LABEL=/ s@fastapi-template@${DNS_LABEL_REPLACEMENT}@" \
        "${OUTPUT_DIR}/scripts/devspace-defaults.sh"
fi

if [[ -f "${OUTPUT_DIR}/.vscode/mcp.json" ]]; then
    sed -i \
        -e '/"NAMESPACE":/ s@fastapi-template@'"${DNS_LABEL_REPLACEMENT}"'@' \
        -e '/"CLUSTER_NAME":/ s@fastapi-template@'"${DNS_LABEL_REPLACEMENT}"'@' \
        "${OUTPUT_DIR}/.vscode/mcp.json"
fi

# .pre-commit-config.yaml - mypy args reference the package
if [[ -f "${OUTPUT_DIR}/.pre-commit-config.yaml" ]]; then
    if grep -q "fastapi_template" "${OUTPUT_DIR}/.pre-commit-config.yaml" 2>/dev/null; then
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${OUTPUT_DIR}/.pre-commit-config.yaml"
        echo "  Updated: .pre-commit-config.yaml"
    fi
fi

# .github/workflows/ci.yml - references package paths AND contains GitHub Actions expressions
# GitHub Actions uses ${{ }} which conflicts with Jinja2.
# Solution: Wrap ${{ ... }} in {% raw %}...{% endraw %} blocks.
# This keeps the file valid as GitHub Actions syntax while telling Jinja2 to pass it through.
if [[ -f "${OUTPUT_DIR}/.github/workflows/ci.yml" ]]; then
    # First replace package references
    if grep -q "fastapi_template" "${OUTPUT_DIR}/.github/workflows/ci.yml" 2>/dev/null; then
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${OUTPUT_DIR}/.github/workflows/ci.yml"
    fi
    # Wrap GitHub Actions ${{ ... }} expressions in Jinja2 raw blocks
    # This preserves valid GHA syntax while preventing Jinja2 interpretation
    # Pattern: ${{ anything }} -> {% raw %}${{ anything }}{% endraw %}
    if grep -qE '\$\{\{' "${OUTPUT_DIR}/.github/workflows/ci.yml" 2>/dev/null; then
        sed -i 's/\${{[^}]*}}/{% raw %}\0{% endraw %}/g' "${OUTPUT_DIR}/.github/workflows/ci.yml"
    fi
    echo "  Updated: .github/workflows/ci.yml (wrapped GHA expressions in raw blocks)"
fi

# Shell scripts in scripts/ - may reference the project name
for script in "${OUTPUT_DIR}"/scripts/*.sh; do
    if [[ -f "$script" ]] && grep -q "fastapi_template" "$script" 2>/dev/null; then
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "$script"
        echo "  Updated: scripts/$(basename "$script")"
    fi
done

# Markdown documentation files at project root
MD_COUNT=0
for mdfile in "${OUTPUT_DIR}"/*.md; do
    if [[ -f "$mdfile" ]] && grep -q "fastapi_template" "$mdfile" 2>/dev/null; then
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "$mdfile"
        ((MD_COUNT++)) || true
        echo "  Updated: $(basename "$mdfile")"
    fi
done
echo "  Updated ${MD_COUNT} markdown files at root"

# docs/ directory - markdown and rst files
if [[ -d "${OUTPUT_DIR}/docs" ]]; then
    DOCS_COUNT=0
    while IFS= read -r -d '' file; do
        if grep -q "fastapi_template" "$file" 2>/dev/null; then
            sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "$file"
            ((DOCS_COUNT++)) || true
        fi
    done < <(find "${OUTPUT_DIR}/docs" \( -name "*.md" -o -name "*.rst" \) -print0 2>/dev/null)
    echo "  Updated ${DOCS_COUNT} files in docs/"
fi

# .claude/ directory - agent definitions, skills, shared configs
if [[ -d "${OUTPUT_DIR}/.claude" ]]; then
    CLAUDE_COUNT=0
    while IFS= read -r -d '' file; do
        if grep -q "fastapi_template" "$file" 2>/dev/null; then
            sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "$file"
            ((CLAUDE_COUNT++)) || true
        fi
    done < <(find "${OUTPUT_DIR}/.claude" -type f \( -name "*.md" -o -name "*.yaml" -o -name "*.yml" \) -print0 2>/dev/null)
    echo "  Updated ${CLAUDE_COUNT} files in .claude/"
fi

# alembic/CLAUDE.md - references fastapi_template imports
if [[ -f "${OUTPUT_DIR}/alembic/CLAUDE.md" ]]; then
    if grep -q "fastapi_template" "${OUTPUT_DIR}/alembic/CLAUDE.md" 2>/dev/null; then
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${OUTPUT_DIR}/alembic/CLAUDE.md"
        echo "  Updated: alembic/CLAUDE.md"
    fi
fi

# dotenv.example - environment variable defaults
if [[ -f "${OUTPUT_DIR}/dotenv.example" ]]; then
    if grep -q "fastapi_template" "${OUTPUT_DIR}/dotenv.example" 2>/dev/null; then
        sed -i "s/fastapi_template/${SED_REPLACEMENT}/g" "${OUTPUT_DIR}/dotenv.example"
        echo "  Updated: dotenv.example"
    fi

    # Fresh eligible projects opt into the generated shared-actor path. An
    # existing .env remains untouched by _tasks.py during template updates.
    env_tmp="${OUTPUT_DIR}/dotenv.example.tmp"
    awk '
        /^ENFORCE_TENANT_ISOLATION=true$/ {
            print "ENFORCE_TENANT_ISOLATION={{ \"false\" if not auth_enabled and not multi_tenant else \"true\" }}"
            prefix = "{% if not auth_enabled and not multi_tenant %}PUBLIC_SINGLE_TENANT=true\n{% endif %}"
            next
        }
        {
            print prefix $0
            prefix = ""
        }
        END { printf "%s", prefix }
    ' "${OUTPUT_DIR}/dotenv.example" > "${env_tmp}"
    mv "${env_tmp}" "${OUTPUT_DIR}/dotenv.example"
fi

# k8s/ directory - wrap Go template syntax in Jinja2 raw blocks
# Go templates use {{ }} which conflicts with Jinja2
if [[ -d "${OUTPUT_DIR}/k8s" ]]; then
    K8S_COUNT=0
    while IFS= read -r -d '' file; do
        if grep -qE '\{\{.*\}\}' "$file" 2>/dev/null; then
            # Prepend {% raw %} and append {% endraw %} without adding newlines
            # (Jinja2's trim_blocks doesn't strip the newline after {% raw %}, only before {% endraw %})
            sed -i '1s/^/{% raw %}/' "$file"
            printf '%s' '{% endraw %}' >> "$file"
            ((K8S_COUNT++)) || true
        fi
    done < <(find "${OUTPUT_DIR}/k8s" -type f \( -name "*.yaml" -o -name "*.yml" \) -print0 2>/dev/null)
    echo "  Wrapped ${K8S_COUNT} k8s files with Jinja2 raw blocks"
fi

# Convert source-safe markers to Copier blocks after package-name replacement.
# The runnable source keeps ordinary Python comments; only the template copy
# contains these Jinja conditionals.
while IFS= read -r -d '' file; do
    if grep -q '^[[:space:]]*# COPIER:PUBLIC-' "${file}" 2>/dev/null; then
        if grep -q '^# COPIER:PUBLIC-IMPORT-' "${file}" 2>/dev/null; then
            import_tmp="${file}.tmp"
            # A block that imports pytest ends a third-party section, so it
            # needs a blank line after it. When an unconditional third-party
            # import follows, the section continues for projects that keep the
            # block, and only the others need that blank line.
            awk '
                held_end && !/^$/ {
                    held_end = 0
                    if ($0 ~ /^(from|import) / && index($0, "project_slug") == 0) {
                        print "# COPIER:PUBLIC-IMPORT-END-ELSE-BLANK"
                    } else {
                        print "# COPIER:PUBLIC-IMPORT-END"
                        print ""
                    }
                }
                /^# COPIER:PUBLIC-IMPORT-BEGIN$/ {
                    pending_blank_lines = 0
                    in_public_import_block = 1
                    block_uses_pytest = 0
                    print
                    next
                }
                /^# COPIER:PUBLIC-IMPORT-END$/ {
                    pending_blank_lines = 0
                    in_public_import_block = 0
                    if (block_uses_pytest) {
                        held_end = 1
                    } else {
                        print
                    }
                    next
                }
                /^$/ {
                    pending_blank_lines++
                    next
                }
                {
                    if (in_public_import_block && $0 == "import pytest") {
                        block_uses_pytest = 1
                    }
                    while (pending_blank_lines > 0) {
                        print ""
                        pending_blank_lines--
                    }
                    print
                }
                END {
                    if (held_end) {
                        print "# COPIER:PUBLIC-IMPORT-END"
                        print ""
                    }
                    while (pending_blank_lines > 0) {
                        print ""
                        pending_blank_lines--
                    }
                }
            ' "${file}" > "${import_tmp}"
            mv "${import_tmp}" "${file}"
        fi
        # Prefix each tag to the following line instead of giving it a line of
        # its own, so neither branch of the conditional renders extra newlines.
        # This avoids global Jinja whitespace options such as trim_blocks,
        # which also eat the newlines after raw blocks in unrelated files.
        # Separator blank lines around a block are placed so they render once:
        #   - before END: dropped when blank lines or EOF follow the block
        #   - before BEGIN: moved inside the block in the same cases
        join_tmp="${file}.tmp"
        awk '
            function flush() {
                while (blanks > 0) {
                    print prefix
                    prefix = ""
                    blanks--
                }
            }
            # True when blank lines or end of file follow the END marker.
            function separated(end_line) {
                return end_line == NR || line[end_line + 1] == ""
            }
            { line[NR] = $0 }
            END {
                begin = "^[[:space:]]*# COPIER:PUBLIC-(IMPORT-)?BEGIN$"
                finish = "^[[:space:]]*# COPIER:PUBLIC-(IMPORT-)?END(-ELSE-BLANK)?$"
                for (i = 1; i <= NR; i++) {
                    if (line[i] == "") {
                        blanks++
                    } else if (line[i] ~ begin) {
                        for (j = i + 1; j <= NR && line[j] !~ finish; j++) {}
                        inside = separated(j)
                        if (!inside) flush()
                        prefix = prefix "{% if not auth_enabled and not multi_tenant %}"
                        if (inside) flush()
                    } else if (line[i] ~ finish) {
                        if (separated(i)) blanks = 0
                        flush()
                        if (line[i] ~ /-ELSE-BLANK$/) prefix = prefix "{% else %}\n"
                        prefix = prefix "{% endif %}"
                    } else {
                        flush()
                        print prefix line[i]
                        prefix = ""
                    }
                }
                flush()
                printf "%s", prefix
            }
        ' "${file}" > "${join_tmp}"
        cat "${join_tmp}" > "${file}"
        rm "${join_tmp}"
    fi
done < <(find "${OUTPUT_DIR}" -type f \( -name '*.py' -o -name '*.md' -o -name '*.rst' \) -print0)

# Drop template-maintainer-only sections from staged project copies. These
# files stay useful to contributors in the source tree while project output
# keeps only reusable setup, architecture, and lint guidance.
MAINTAINER_MARKED_FILES=(
    "CLAUDE.md"
    "ARCHITECTURE.md"
    "README.md"
    "GETTING-STARTED.md"
    "QUICKSTART.md"
    ".claude/README.md"
    ".claude/RUFF-GUIDE.md"
    "pyproject.toml"
    ".gitignore"
)

for relative_path in "${MAINTAINER_MARKED_FILES[@]}"; do
    file="${OUTPUT_DIR}/${relative_path}"
    [[ -f "${file}" ]] || continue

    case "${file}" in
        *.md) begin_marker='<!-- COPIER:MAINTAINER-BEGIN -->'; end_marker='<!-- COPIER:MAINTAINER-END -->' ;;
        *) begin_marker='# COPIER:MAINTAINER-BEGIN'; end_marker='# COPIER:MAINTAINER-END' ;;
    esac

    file_tmp="${file}.tmp"
    final_byte="$(tail -c 1 "${file}" | od -An -t x1 | tr -d '[:space:]')"
    awk -v begin_marker="${begin_marker}" -v end_marker="${end_marker}" -v file="${relative_path}" '
        $0 == begin_marker {
            if (inside) {
                printf "%s:%d: nested maintainer marker\n", file, NR > "/dev/stderr"
                invalid = 1
            } else {
                inside = 1
            }
            next
        }
        $0 == end_marker {
            if (!inside) {
                printf "%s:%d: unmatched maintainer end marker\n", file, NR > "/dev/stderr"
                invalid = 1
            } else {
                inside = 0
            }
            next
        }
        !inside { print }
        END {
            if (inside) {
                printf "%s:%d: unmatched maintainer begin marker\n", file, NR > "/dev/stderr"
                invalid = 1
            }
            if (invalid) {
                exit 1
            }
        }
    ' "${file}" > "${file_tmp}"
    if [[ "${final_byte}" != "0a" && -s "${file_tmp}" ]]; then
        truncate -s -1 "${file_tmp}"
    fi
    mv "${file_tmp}" "${file}"
done

# The source settings guard includes staging-only paths. Keep the project
# migration and cluster protections while removing only those two rules.
SETTINGS_FILE="${OUTPUT_DIR}/.claude/settings.json"
if [[ -f "${SETTINGS_FILE}" ]]; then
    settings_tmp="${SETTINGS_FILE}.tmp"
    awk '
        function trim(value) {
            sub(/^[[:space:]]+/, "", value)
            sub(/[[:space:]]+$/, "", value)
            return value
        }
        {
            entry = trim($0)
            if (entry == "\"Edit .templatized/alembic/versions/**\",") {
                edit_count++
                next
            }
            if (entry == "\"Write .templatized/alembic/versions/**\",") {
                write_count++
                next
            }
            print
        }
        END {
            if (edit_count != 1 || write_count != 1) {
                printf "settings.json: expected one staging-only migration rule pair, found Edit=%d Write=%d\n", edit_count, write_count > "/dev/stderr"
                exit 1
            }
        }
    ' "${SETTINGS_FILE}" > "${settings_tmp}"
    mv "${settings_tmp}" "${SETTINGS_FILE}"
fi

# Step 5: Normalize and verify Jinja2 templated files
echo -e "${GREEN}[5/6] Preparing and verifying Jinja2 templated files...${NC}"

# Copier renders this post-generation message both for a new project and in a
# temporary directory during updates. Keep the copied config stable between
# those renders so an untouched generated project does not conflict on a path
# that belongs only to Copier's temporary worktree.
COPIER_CONFIG="${OUTPUT_DIR}/copier.yaml"
if [[ -f "${COPIER_CONFIG}" ]]; then
    if ! grep -Fq 'cd {{ _copier_conf.dst_path }}' "${COPIER_CONFIG}"; then
        echo -e "${RED}ERROR: Expected generated-project path in Copier quick-start message was not found${NC}"
        exit 1
    fi
    sed -i 's|cd {{ _copier_conf.dst_path }}|From the generated project directory, run:|' "${COPIER_CONFIG}"
fi

ANSWERS_TEMPLATE='{{_copier_conf.answers_file}}'
if [[ ! -s "${PROJECT_ROOT}/${ANSWERS_TEMPLATE}" ]]; then
    echo -e "${RED}ERROR: Required Copier answers template is missing or empty: ${ANSWERS_TEMPLATE}${NC}"
    exit 1
fi

JINJA_FILES=(
    "QUICKSTART.md"
    "dotenv.example"
    "copier.yaml"
    "${ANSWERS_TEMPLATE}"
)

for file in "${JINJA_FILES[@]}"; do
    if [[ "${file}" == "${ANSWERS_TEMPLATE}" ]]; then
        if [[ ! -f "${OUTPUT_DIR}/${file}" ]] || ! cmp -s "${PROJECT_ROOT}/${file}" "${OUTPUT_DIR}/${file}"; then
            echo -e "${RED}ERROR: Required Copier answers template was not preserved byte-for-byte: ${file}${NC}"
            exit 1
        fi
        echo "  Preserved: ${file} (required Copier answers template)"
        continue
    fi

    if [[ -f "${OUTPUT_DIR}/${file}" ]]; then
        # Check if file contains Jinja2 syntax
        if grep -qE '\{\{|\{%' "${OUTPUT_DIR}/${file}" 2>/dev/null; then
            echo "  Preserved: ${file} (contains Jinja2 syntax)"
        else
            echo -e "${YELLOW}  Warning: ${file} may be missing Jinja2 syntax${NC}"
        fi
    else
        echo -e "${YELLOW}  Warning: ${file} not found${NC}"
    fi
done

# Step 6: Verify no remaining hardcoded references
echo -e "${GREEN}[6/6] Checking for remaining fastapi_template references...${NC}"

# Search for remaining references (excluding expected files)
REMAINING_REFS=$(find "${OUTPUT_DIR}" -type f \
    \( -name "*.py" -o -name "*.yaml" -o -name "*.yml" -o -name "*.md" \
       -o -name "*.toml" -o -name "*.sh" -o -name "*.example" -o -name "*.json" \
       -o -name "*.rst" -o -name "*.txt" -o -name "Dockerfile" \) \
    -not -path "*/.git/*" \
    -not -path "*/__pycache__/*" \
    -exec grep -l "fastapi_template" {} \; 2>/dev/null || true)

if [[ -n "${REMAINING_REFS}" ]]; then
    echo -e "${RED}ERROR: Found remaining fastapi_template references in:${NC}"
    echo "${REMAINING_REFS}" | while read -r file; do
        echo "  - ${file}"
        # Show the lines with references
        grep -n "fastapi_template" "$file" 2>/dev/null | head -3 | sed 's/^/      /'
    done
    echo ""
    echo -e "${YELLOW}These files may need to be added to templatize.sh${NC}"
    exit 1
else
    echo "  No remaining hardcoded references found"
fi

# Summary
echo ""
echo -e "${GREEN}=== Templatization Complete ===${NC}"
echo ""
echo "Output directory: ${OUTPUT_DIR}"
echo ""
echo "Directory structure:"
ls -la "${OUTPUT_DIR}/" | head -20

echo ""
echo "To test the template:"
echo "  copier copy ${OUTPUT_DIR} /tmp/test-project \\"
echo "    --data project_name=\"My Project\" \\"
echo "    --data project_slug=\"my_project\" \\"
echo "    --defaults --trust"
echo ""
echo "To verify the generated project:"
echo "  cd /tmp/test-project"
echo "  uv sync"
echo "  uv run ruff check ."
echo "  uv run mypy ."
echo "  uv run pytest"
