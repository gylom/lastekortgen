# Lastekort

Internal PDF review and workbook export application. This checkout contains application source only. Keep the repository private. Use a new history for the initial publication.

## Server layout

Place this checkout in a directory named `repo`. The adjacent `private` directory must come from the separate operations package and contain `profile.json` and `resources`. The Python environment lives in the adjacent `.venv` directory. Run `admin_auth.py` with that environment on the server to initialize or change the administrator password. The username is `admin`. Settings, temporary documents, logs and the archive stay outside Git. The administrator must keep the private files and their backups access-controlled.

Use 64-bit Python 3.12. Install `requirements.txt` in the virtual environment. Run `app.py` as one application process on 127.0.0.1 port 8765. The separate OCR process limit is managed in the administrator interface. Use a dedicated machine or a trusted local server. Local processes on that host can access the loopback API.

## Deployment

Follow the separate server guide. The included task registration script expects a restricted installation directory and all-users Python. It creates a startup task and grants the Local Service account modify access to this app's data, log and temporary directories. The provided IIS configuration only forwards requests. Configure TLS, Windows Authentication and group-based URL Authorization for this site before starting it. Only copy the proxy configuration into the IIS web root. The full archive is shared by all allowed operators.

Do not expose the Python port. Keep one server process per installation. The public-facing route /health should be reachable only to authorized users. Apply changes during a quiet period and back up the runtime files with the task stopped. Review changes before installing. The repository excludes new files by default. Review and amend the allowlist when adding source files. Never force-add private inputs or artifacts.
