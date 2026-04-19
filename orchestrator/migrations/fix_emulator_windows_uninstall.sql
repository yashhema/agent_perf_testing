-- Fix uninstall_command for the Windows emulator member so it kills any
-- running java/emulator processes before Remove-Item. Without the stop
-- step, Remove-Item fails with file-lock errors when emulator is still
-- running under java.exe.
--
-- Uses PostgreSQL dollar-quoting ($EMU$...$EMU$) so the PowerShell
-- command's single and double quotes don't need any escaping.

BEGIN;

UPDATE package_group_members
SET uninstall_command = $EMU$powershell -Command "$ErrorActionPreference='SilentlyContinue'; Stop-Process -Name java -Force; Stop-Process -Name javaw -Force; Get-Process | Where-Object { $_.Path -like 'D:\emulator\*' } | Stop-Process -Force; Start-Sleep -Seconds 3; Remove-Item -Recurse -Force 'D:\emulator'"$EMU$
WHERE id = 3
  AND os_match_regex = '^windows.*$'
  AND root_install_path = 'D:\emulator';

-- Verify before committing.
SELECT id, os_match_regex, root_install_path, uninstall_command
FROM package_group_members
WHERE id = 3;

COMMIT;
