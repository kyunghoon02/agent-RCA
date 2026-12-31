@echo off
setlocal
if not defined AGENT_RCA_PYTHON set "AGENT_RCA_PYTHON=python"
"%AGENT_RCA_PYTHON%" "%~dp0tools\agent_rca_cli.py" %*
exit /b %ERRORLEVEL%
