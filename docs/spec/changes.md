# What an agent may change

The [validator](../../src/outpost/adapters/git.py) applies these rules to every
result and checkpoint, for every repository. Some files decide what CI, a host,
an editor or a later agent does. A change to one of them could run code or
reach secrets before the owner reviews the draft, so the owner makes those
edits by hand. The worker is never trusted to apply the rules itself.

| ID | Behavior | Verification |
| --- | --- | --- |
| CHANGE-1 | Refuse a change that adds, edits, deletes or renames a [protected file](#protected-files) at any depth. Check both names of a rename. Accept ordinary source, tests and docs. | [test_protected_path, test_normal_edits_pass](../../tests/test_change_rules.py) |
| CHANGE-2 | Compare names after Unicode NFKC, case folding, removal of accents and replacement of the common Cyrillic and Greek letters that look Latin. Refuse a name that is not UTF-8, holds a hidden or control character, a colon, a backslash or a Windows short name such as `GITHUB~1`, or has a part that starts with a space or ends with a space or dot. | [test_lookalike, test_name_must_be_utf8](../../tests/test_change_rules.py) |
| CHANGE-3 | Refuse to add, change or remove a symbolic link or submodule. Refuse a new executable file or executable bit. An existing script stays editable, but renaming it counts as a new executable. | [test_links, test_executable_bit](../../tests/test_change_rules.py) |
| CHANGE-4 | Accept at most 20 files, counting deletions and both names of a rename. Accept at most 256 KiB in each new or edited file and 1 MiB in all of them. | [test_file_count, test_sizes](../../tests/test_change_rules.py) |
| CHANGE-5 | Require each new or edited file to be UTF-8 without control characters, except tab and line endings, and without text-direction characters. A binary file can only be deleted. | [test_plain_text_only](../../tests/test_change_rules.py) |
| CHANGE-6 | In any `package.json`, refuse a change to a dependency, `overrides`, `resolutions`, `pnpm`, `packageManager`, `devEngines`, `workspaces`, `catalog` or `catalogs` field. Dependency fields include `trustedDependencies` and `patchedDependencies`. Accept other edits. Refuse a file that is not valid JSON, repeats a field or nests more than 100 levels, before or after the change. Tools read the first two differently. The fixed depth keeps the answer the same in the worker and the core, whose interpreters stop at different depths. | [test_package_dependencies, test_package_must_be_readable, test_package_depth_has_a_fixed_limit](../../tests/test_change_rules.py) |
| CHANGE-7 | Accept exactly one commit with Outpost's fixed author, committer and message and no other header, because GitHub acts on some commit text. | [test_commit_text_is_fixed, test_one_commit](../../tests/test_change_rules.py) |
| CHANGE-8 | On a refusal end the task as FAILED, revoke the worker's access and keep neither a result nor a checkpoint from it. Name the file and the rule in the reason. A limit on the whole change, or a refusal that the worker finds first (REAL-12), names only the rule. Write unusual characters in the name as escapes and cut it at 200 characters. | [test_refusal_ends_the_task, test_lookalike](../../tests/test_change_rules.py) |

## Protected files

| Kind | Names |
| --- | --- |
| CI | `.github/`, `.circleci/`, `.buildkite/`, `.gitlab-ci.yml`, `.travis.yml`, `azure-pipelines.yml`, `Jenkinsfile` |
| Git and ownership | `.gitmodules`, `.gitattributes`, `.gitignore`, `CODEOWNERS` |
| Hosting | `vercel.json`, `vercel.toml`, `vercel.ts`, `render.yaml`, `netlify.toml`, `fly.toml`, `railway.json`, `railway.toml`, `Procfile` |
| Dependencies | `package-lock.json`, `npm-shrinkwrap.json`, `yarn.lock`, `pnpm-lock.yaml`, `pnpm-workspace.yaml`, `bun.lock`, `bun.lockb`, `.npmrc`, `requirements*.txt`, `requirements*.in`, `uv.lock`, `poetry.lock`, `package.yaml`, `package.json5`, `pyproject.toml`, `setup.py`, `setup.cfg`, `Pipfile` |
| Editors and agents | `.vscode/`, `.idea/`, `.claude/`, `.cursor/`, `.cursorrules`, `.codex/`, `.gemini/`, `.opencode/`, `opencode.json`, `opencode.jsonc`, `.mcp.json`, `.husky/`, `.envrc`, `.devcontainer/`, `.devcontainer.json` |
| Agent instructions | `AGENTS.md`, `CLAUDE.md`, `CLAUDE.local.md`, `GEMINI.md`, `CONTEXT.md` |
| Anything else that starts with a dot | Every file and folder, except files named `.env.example`, `.prettierrc*`, `.prettierignore`, `.eslintrc*`, `.editorconfig` and `.nvmrc` |

The whole `pyproject.toml` is protected, even its version and linter settings.
Any build backend or tool can define its own table that names packages or code
to run, so no list of dependency fields would be complete. `setup.py` is code
that an install runs, and `setup.cfg` and `Pipfile` name packages. pnpm reads
`package.yaml` and `package.json5` in place of `package.json`.

Latin letters that resemble each other, such as `I` and `l`, stay different.
No tool reads such a name as the protected one.

Git first checks the transfer itself ([BUNDLE-2](bundles.md)). It refuses damaged
objects and some hostile names or `.gitmodules` contents before these rules run.
That refusal releases nothing, but it names no file and leaves the task to its
normal timeouts.
