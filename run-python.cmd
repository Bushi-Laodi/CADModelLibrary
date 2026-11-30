@echo off
setlocal

where conda >nul 2>&1
if errorlevel 1 (
    >&2 echo Conda was not found. Run this launcher from Anaconda Prompt.
    exit /b 1
)

pushd "%~dp0" || exit /b 1
call conda run --no-capture-output -n AgentLearning python "tests\manual\test.py"
set "result=%errorlevel%"
popd
exit /b %result%
