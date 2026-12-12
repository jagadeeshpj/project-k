@echo off
rem Demo dataset for manual click-through: fixture market + AI mock + TEMP DB seeded with DEMO_SIMULATED rows. Port 8790. Ctrl+C to stop.
setlocal
set "ROOT=%~dp0.."
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%ROOT%\..\project-k-main\.venv\Scripts\python.exe"
if defined NEXUS_TEST_PYTHON set "PY=%NEXUS_TEST_PYTHON%"
set NEXUS_DEMO_SEED=1
echo Demo server (simulated data, temp database): http://127.0.0.1:8790/#mission
"%PY%" "%ROOT%\scripts\e2e_server.py" --port 8790
