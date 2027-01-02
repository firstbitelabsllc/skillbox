# Contributing to Skillbox

Skillbox is a zero-dependency Python 3.11+ CLI for managing local AI coding-agent skill folders across runtimes. Contributions that keep the tool small, deterministic, and fail-closed are welcome.

## Development setup

1. Clone the repository with Python 3.11 or newer:

   ```sh
   git clone https://github.com/firstbitelabsllc/skillbox.git
   cd skillbox
   python3 --version
   ```

2. Run the full hermetic test suite (never touches your real skill roots or manifest). One test installs the package into a fresh environment and types in the README quickstart; pip downloads `setuptools` to build it, and offline your Python needs `setuptools` 77 or newer:

   ```sh
   bash tests/run_all.sh
   ```

   The public-ready gate fails without a private word list. If you do not have one, run it as `SKILLBOX_PRIVATE_NAMES_OPTIONAL=1 bash tests/run_all.sh`.

3. Run lint and syntax checks:

   ```sh
   ruff check bin skillbox examples tests
   python3 -m py_compile bin/skillbox.py skillbox/*.py examples/demo.py tests/test_unit.py
   ```

4. Run the self-contained sandbox demo:

   ```sh
   python3 examples/demo.py
   ```

5. Verify local packaging in a clean virtual environment:

   ```sh
   python3 -m venv .venv-test
   .venv-test/bin/python -m pip install --no-deps .
   .venv-test/bin/skillbox --version
   rm -rf .venv-test
   ```

## Engineering guidelines

- **Stdlib only:** Keep runtime dependencies at zero (`dependencies = []` in `pyproject.toml`).
- **Hermetic tests:** Every test must isolate state via `SKILLBOX_MANIFEST` and `SKILLBOX_STATE_DIR` (see `tests/lib/sandbox.sh`), avoid writing build artifacts into the repository checkout, and clean up temporary directories on exit.
- **Public-ready gate:** Never commit personal paths, private skill contents, internal hostnames, or employer traces (`tests/test_public_ready.sh` enforces this).
- **Safe defaults:** Read-only commands (`list`, `status`, `doctor`, `scrub`, `diff`, `log`, `--dry-run`, `--version`, `--help`) must never modify manifests, symlinks, or Git checkouts.

## Pull requests

1. Open an issue or describe the concrete behavior change and reproduction steps in your PR.
2. Include at least one deterministic test covering the new behavior or bug fix.
3. Confirm `bash tests/run_all.sh` and `ruff check bin skillbox examples tests` pass cleanly before requesting review.
