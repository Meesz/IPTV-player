# STATUS

## Current goal
Full audit and fix on branch `chore/defusedxml` (needs a new PR against `main`; PR #45 is merged).

## Done
- Fixes for loading, saved data, guide, logos, playback, keyboard use, appearance, dead code and docs.
- No defusedxml: expat's own protection plus a version guard and tests.
- `mypy --check-untyped-defs app core infra ui` is clean.

## Next steps
1. Open a PR for the pushed branch.
2. Optional: add `--check-untyped-defs` to CI.
3. Larger: move Xtream passwords to the OS keychain (see `docs/roadmap.md` Medium-Term).

## Open decisions
- Packaging strategy (source-only vs PyInstaller etc.) is undecided.
- Logo disk cache and Xtream catalogue cache are deferred by the user.

## Gotchas
- Use `.venv/bin/python`, `.venv/bin/ruff`, `.venv/bin/mypy`; the system python lacks PyQt6/ruff/mypy.
- Merged local branches (`chore/mypy-zero`) are not deleted unless asked.

## Verify
```
.venv/bin/ruff check . && .venv/bin/ruff format --check .
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
.venv/bin/mypy app core infra ui   # expect "Success: no issues found"
```
