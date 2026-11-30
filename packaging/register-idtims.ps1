# Run explicitly after installing the app; per-user registration, no elevation.
param([Parameter(Mandatory=$true)][string]$Executable)
$key = 'HKCU:\Software\Classes\idtims'
New-Item -Path $key -Force | Out-Null
Set-Item -Path $key -Value 'URL:ID-TIMS Reduction'
New-ItemProperty -Path $key -Name 'URL Protocol' -Value '' -Force | Out-Null
New-Item -Path "$key\shell\open\command" -Force | Out-Null
Set-Item -Path "$key\shell\open\command" -Value ('"' + (Resolve-Path $Executable).Path + '" "%1"')
