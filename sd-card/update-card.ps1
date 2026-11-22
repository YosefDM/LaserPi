# Writes the laserpi setup files onto the SD card's bootfs drive.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$boot = (Get-Volume | Where-Object FileSystemLabel -eq 'bootfs').DriveLetter
if (-not $boot) { Write-Host "Could not find the bootfs drive. Is the SD card plugged in?" -ForegroundColor Red; exit 1 }
$boot = "$($boot):"
Write-Host "bootfs is $boot"
$pipw = Read-Host "Type the Pi password (the one you log in with)"
$enc = New-Object System.Text.UTF8Encoding($false)
$ud = [IO.File]::ReadAllText("$here\user-data.template").Replace('PIPW_HERE', $pipw) -replace "`r`n", "`n"
[IO.File]::WriteAllText("$boot\user-data", $ud, $enc)
$md = [IO.File]::ReadAllText("$boot\meta-data") -replace '(?m)^instance-id:.*$', 'instance-id: laserpi-4'
[IO.File]::WriteAllText("$boot\meta-data", $md, $enc)
Select-String -Path "$boot\meta-data" -Pattern 'instance-id'
Select-String -Path "$boot\user-data" -Pattern 'webcmd.service' | Select-Object -First 1
Write-Host "Done. Eject the card and put it back in the Pi." -ForegroundColor Green
