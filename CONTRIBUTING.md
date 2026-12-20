# Contributing to Skillbox

Skillbox is a zero-dependency Python 3.11+ CLI for managing local AI coding-agent skill folders across runtimes. Contributions that keep the tool small, deterministic, and safe are welcome.

## Development setup

1. Clone the repository and use Python 3.11 or newer:

   ```sh
   git clone https://github.com/firstbitelabsllc/skillbox.git
   cd skillbox
   python3 --version
   ```

2. Run the full hermetic test suite (never touches your real home directory or skill roots):

   ```sh
   bash tests/run_all.sh
   ```

3. Run lint checks if `ruff` is installed:

   ```sh
   ruff check bin skillbox examples
   ```

4. Verify local packaging in a clean virtual environment:

   ```sh
   python3 -m venv .venv-test
   .venv-test/bin/python -m pip install --no-deps .
   .venv-test/bin/skillbox --version
   rm -rf .venv-test
   ```

## Guidelines

- **Stdlib only:** Keep runtime dependencies at zero (`dependencies = []` in `pyproject.toml`).
- **Hermetic tests:** Every test must isolate state via `SKILLBOX_MANIFEST` and `SKILLBOX_STATE_DIR` (see `tests/lib/sandbox.sh`) and clean up temporary directories on exit.
- **Public-ready gate:** Never commit personal paths, private skill contents, or employer traces (`tests/test_public_ready.sh` enforces this in CI).
- **Safe defaults:** Read-only commands (`list`, `status`, `doctor`, `scrub`, `diff`, `log`, `--dry-run`) must never modify manifests, symlinks, or Git checkouts.

## Pull requests

1. Open an issue or describe the concrete behavior change and reproduction steps in your PR.
2. Include at least one hermetic test covering the new behavior or bug fix.
3. Confirm `bash tests/run_all.sh` passes cleanly before requesting review.
