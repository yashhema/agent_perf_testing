-- Fix uninstall_command for the Windows emulator member so it kills any
-- running java/emulator processes before Remove-Item. Without the stop
-- step, Remove-Item fails with file-lock errors ('The process cannot
-- access the file because it is being used by another process') when
-- the emulator is still running under java.exe.
--
-- Targets PackageGroupMember id=3 of package group 'emulator-default'.
-- Scope is constrained by id AND name/os_match_regex so a misaligned id
-- can't silently overwrite the wrong row.

UPDATE package_group_members
SET uninstall_command =
    'powershell -Command "'
    '$ErrorActionPreference=''SilentlyContinue'';'
    'Stop-Process -Name java -Force;'
    'Stop-Process -Name javaw -Force;'
    'Get-Process | Where-Object { $_.Path -like ''D:\emulator\*'' } | Stop-Process -Force;'
    'Start-Sleep -Seconds 3;'
    'Remove-Item -Recurse -Force ''D:\emulator'''
    '"'
WHERE id = 3
  AND os_match_regex = '^windows.*$'
  AND root_install_path = 'D:\emulator'
  AND package_group_id IN (
      SELECT id FROM package_groups WHERE name = 'emulator-default'
  );

-- Verify the update (should show 1 row changed).
SELECT id, os_match_regex, root_install_path, uninstall_command
FROM package_group_members
WHERE id = 3;
