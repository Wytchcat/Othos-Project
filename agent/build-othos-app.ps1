# Builds app\Othos.exe from app\Othos.cs with the C# compiler that comes with
# Windows, then puts one "Othos" shortcut in the Start menu (replacing the old separate
# Start Othos / Stop Othos shortcuts). The Desktop gets one only on the first install or when
# Othos has moved: a rebuild never puts back one the user deleted.
# Run again after changing Othos.cs. Close the Othos window first.
$A   = $PSScriptRoot
$csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"

# The app's icon: personal.json's assistant.logo if it's an .ico file, else Othos's own.
# (The window also shows a PNG logo; the .exe and shortcut icon needs an .ico.)
$ico = "$A\icons\othos-tray.ico"
try {
    $logo = (Get-Content "$A\personal.json" -Raw -Encoding UTF8 | ConvertFrom-Json).assistant.logo
    if ($logo) {
        if (-not [IO.Path]::IsPathRooted($logo)) { $logo = Join-Path $A $logo }
        if ($logo -like "*.ico" -and (Test-Path $logo)) { $ico = $logo; "icon: $ico" }
    }
} catch { }

# The owner's private build also has "Install on another PC..." (app\InstallKit.cs, make-private-kit.ps1): it is compiled
# in only when InstallKit.cs is here, and that file is left out of the public copy.
$src = @("$A\app\Othos.cs", "$A\app\WindowFit.cs", "$A\app\OwnerPin.cs"); $defs = @()   # OwnerPin.cs: the owner PIN box
if (Test-Path "$A\app\InstallKit.cs") { $src += "$A\app\InstallKit.cs"; $defs += "/define:PRIVATEKIT" }
& $csc /nologo /target:winexe /optimize+ "/win32icon:$ico" "/out:$A\app\Othos.exe" @defs `
    /r:System.Windows.Forms.dll /r:System.Drawing.dll @src
if ($LASTEXITCODE -ne 0) { throw "Build failed" }
"built $A\app\Othos.exe"

$ws = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop'); $programs = [Environment]::GetFolderPath('Programs')
$first = -not (Test-Path "$programs\Othos.lnk")     # CreateShortcut only reads one that is there already
$moved = (-not $first) -and ($ws.CreateShortcut("$programs\Othos.lnk").TargetPath -ne "$A\app\Othos.exe")
foreach ($dir in @($desktop, $programs)) {
    foreach ($old in "Start Othos.lnk", "Stop Othos.lnk") {
        if (Test-Path "$dir\$old") { Remove-Item "$dir\$old"; "removed $dir\$old" }
    }
    if ($dir -eq $desktop -and -not ($first -or $moved)) { continue }
    $lnk = $ws.CreateShortcut("$dir\Othos.lnk")
    $lnk.TargetPath = "$A\app\Othos.exe"
    $lnk.WorkingDirectory = $A
    $lnk.IconLocation = "$A\app\Othos.exe,0"
    $lnk.Description = "Start Othos; close its window to stop it"
    $lnk.Save()
    "made $dir\Othos.lnk"
}
