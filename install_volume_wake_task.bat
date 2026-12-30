@echo off
echo Installing scheduled task VolumeWakeUnlockGuard ...
schtasks /Create /TN "VolumeWakeUnlockGuard" /XML "%~dp0volume_wake_task.xml" /F
if errorlevel 1 (
  echo.
  echo FAILED. You can also import manually:
  echo   Task Scheduler - Action - Import Task - select:
  echo   %~dp0volume_wake_task.xml
) else (
  echo.
  echo SUCCESS: VolumeWakeUnlockGuard installed.
  schtasks /Query /TN "VolumeWakeUnlockGuard" /FO LIST
)
echo.
pause
