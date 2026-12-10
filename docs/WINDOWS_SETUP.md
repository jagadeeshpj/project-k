# Windows setup

Run the [README setup commands](../README.md#start) in PowerShell from the project folder. They use the virtual environment directly.

If virtual environment creation was interrupted at `ensurepip`, check whether pip is available:

```powershell
.\.venv\Scripts\python.exe -m pip --version
```

If it reports a version, continue with dependency installation. If Python runs but pip is missing, run `.\.venv\Scripts\python.exe -m ensurepip --upgrade --default-pip`. If the virtual environment's Python is missing, rerun `python -m venv .venv`.

If Uvicorn reports `WinError 10013`, first check whether NEXUS PRO is already running at http://127.0.0.1:8001/api/health. If it returns a healthy PAPER service, open the dashboard directly. If another service needs port 8001, use a free port:

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port 8002
```

Then open http://127.0.0.1:8002. Stop a server started in your terminal with Ctrl+C. Install the pinned npm packages with `npm ci` before opening the chart.
