#requires -Version 7.0
# Run in an unelevated PowerShell 7. All device and service operations use in-memory fixtures.
$ErrorActionPreference = 'Stop'
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Run these fixtures unelevated.' }
$source = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../driver-session.ps1')).Path
$tokens = $null
$errors = $null
$null = [Management.Automation.Language.Parser]::ParseFile($source, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw $errors[0].Message }
. $source -Recover

function Assert($Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
function Expect-Failure([scriptblock]$Action, [string]$Pattern) {
    $message = $null
    try { & $Action } catch { $message = $_.Exception.Message }
    Assert ($message -like $Pattern) "Expected failure '$Pattern', got '$message'"
}

# Use a private named mutex to model the two helpers without touching libusb0.
Add-Type -TypeDefinition @'
using System.Threading;
public static class ReimsUsbMutexFixture {
    public static Thread Hold(Mutex mutex, ManualResetEvent ready, ManualResetEvent finish) {
        var thread = new Thread(() => {
            mutex.WaitOne();
            ready.Set();
            if (!finish.WaitOne(10000)) return;
            mutex.ReleaseMutex();
        });
        thread.IsBackground = true;
        thread.Start();
        return thread;
    }
}
'@
$lockName = 'Local\ReimsUsbFixture-' + [guid]::NewGuid().ToString('N')
$peerLock = [Threading.Mutex]::new($false, $lockName)
$ourLock = [Threading.Mutex]::new($false, $lockName)
$lockReady = [Threading.ManualResetEvent]::new($false)
$lockFinish = [Threading.ManualResetEvent]::new($false)
$lockThread = [ReimsUsbMutexFixture]::Hold($peerLock, $lockReady, $lockFinish)
try {
    Assert ($lockReady.WaitOne(2000)) 'peer lock setup did not finish'
    Expect-Failure { Lock-DriverMutex $ourLock 'The shared USB driver lock is busy.' } '*shared USB driver lock is busy*'
    [void]$lockFinish.Set()
    Assert ($lockThread.Join(2000)) 'peer did not release the named lock'
    Lock-DriverMutex $ourLock 'The shared USB driver lock is busy.'
    $ourLock.ReleaseMutex()
} finally {
    [void]$lockFinish.Set()
    [void]$lockThread.Join(2000)
    $lockFinish.Dispose()
    $lockReady.Dispose()
    $ourLock.Dispose()
    $peerLock.Dispose()
}

$originals = [ordered]@{
    UpperFilters = @{ Kind = 'MultiString'; Value = @('existing-upper') }
    LowerFilters = @{ Kind = 'MultiString'; Value = @('first', 'AppleLowerFilter', 'last') }
    OriginalConfigurationValue = @{ Kind = 'ExpandString'; Value = '%example%' }
    AltConfigurationValue = @{ Kind = 'Absent'; Value = $null }
    EnumeratorClass = @{ Kind = 'Binary'; Value = @(12, 0, 255) }
}
$journal = @{
    Version = 2; Cookie = ('a' * 32); Stage = 'device'
    Id = 'USB\VID_1209&PID_0001\COMPOSITE-FIXTURE'; HardwareId = 'USB\VID_1209&PID_0001&REV_0001'
    Driver = '{36fc9e60-c465-11cf-8056-444553540000}\0004'
    Hub = 'USB\ROOT_HUB30\FIXTURE'; Port = 4
    Original = [ordered]@{ UpperFilters = $originals.UpperFilters }
}
function Copy-Object($Value) { [Management.Automation.PSSerializer]::Deserialize([Management.Automation.PSSerializer]::Serialize($Value, 8)) }
$legacyJournal = Copy-Object $journal
$legacyJournal.Version = 1
$legacyJournal.Remove('HardwareId')
$legacyJournal.Id = 'USB\VID_05AC&PID_12AB\FIXTURE'
$legacyJournal.Driver = '{88bae032-5a81-49f0-bc3d-a4ff138216d6}\0001'

class FixtureRegistryKey {
    [hashtable]$Values = @{}
    [hashtable]$Kinds = @{}
    [int]$Flushes = 0

    [string[]] GetValueNames() { return @($this.Values.Keys) }
    [object] GetValueKind([string]$Name) { return $this.Kinds[$Name] }
    [object] GetValue([string]$Name) { return $this.Values[$Name] }
    [object] GetValue([string]$Name, [object]$Default, [object]$Options) {
        if (-not $this.Values.ContainsKey($Name)) { return $Default }
        return $this.Values[$Name]
    }
    [void] SetValue([string]$Name, [object]$Value, [object]$Kind) {
        $this.Values[$Name] = $Value
        $this.Kinds[$Name] = $Kind
    }
    [void] DeleteValue([string]$Name, [bool]$ThrowIfMissing) {
        $this.Values.Remove($Name)
        $this.Kinds.Remove($Name)
    }
    [void] Flush() { $this.Flushes++ }
    [void] Dispose() {}
}

# Round-trip the journal with an in-memory registry double.
function Test-RegistryRoundTrip {
    $journalKey = [FixtureRegistryKey]::new()
    function Open-JournalKey([switch]$Create) { return $journalKey }
    foreach ($sample in @($originals.UpperFilters, @{ Kind = 'Absent'; Value = $null })) {
        Write-KeyValue $journalKey 'Sample' $sample
        Assert (Test-SameValue $sample (Read-KeyValue $journalKey 'Sample')) "registry round-trip $($sample.Kind)"
        $snapshot = Copy-Object $journal
        $snapshot.Original.UpperFilters = $sample
        Save-Journal $snapshot
        $restored = Read-Journal
        Assert (Test-SameValue $restored.Original.UpperFilters $sample) "journal round-trip $($sample.Kind)"
        Assert ($restored.HardwareId -ceq $journal.HardwareId) 'hardware identity was not persisted'
    }
    Save-Journal $legacyJournal
    $legacy = Read-Journal
    Assert ((Get-JournalHardwareId $legacy) -ceq 'USB\VID_05AC&PID_12AB&REV_1503') 'legacy recovery identity'
    $legacyImage = Get-ImagePath $legacy
    Assert ($legacyImage -ceq "System32\drivers\reims-ipad-m3-attach-$($legacy.Cookie).sys") 'legacy recovery image path changed'
    $fake = Copy-Object $legacyJournal
    $fake.Id = $journal.Id
    Save-Journal $fake
    Expect-Failure { Read-Journal } '*unexpected format*'
    Clear-Journal
    Assert ($null -eq (Read-Journal) -and $journalKey.Flushes -eq 5) 'journal clearance or missing flush'
}
Test-RegistryRoundTrip

function Test-ReadOnlyDeviceList {
    $candidate = [pscustomobject]@{ InstanceId = $journal.Id; Status = 'OK'; FriendlyName = 'USB composite fixture' }
    $other = [pscustomobject]@{ InstanceId = 'USB\VID_1209&PID_0001&MI_00\FIXTURE'; Status = 'OK' }
    $fixtureDevices = [Collections.Generic.List[object]]::new()
    $fixtureDevices.Add($candidate)
    $fixtureDevices.Add($other)
    function Get-PnpDevice([switch]$PresentOnly) { Assert $PresentOnly 'listing included disconnected devices'; return $fixtureDevices }
    function Read-DeviceIdentity([string]$Id) {
        if (Test-ParentHardwareId $Id $journal.HardwareId) { return @{ HardwareId = $journal.HardwareId; Driver = $journal.Driver } }
    }
    function Get-PnpDeviceProperty($InstanceId, $KeyName) {
        Assert ($InstanceId -ceq $journal.Id) 'queried an unexpected USB node'
        foreach ($name in $KeyName) {
            $data = switch ($name) {
                'DEVPKEY_Device_Parent' { $journal.Hub }
                'DEVPKEY_Device_Address' { $journal.Port }
                'DEVPKEY_Device_Driver' { $journal.Driver }
                default { throw 'Unexpected device property.' }
            }
            [pscustomobject]@{ KeyName = $name; Data = $data }
        }
    }
    function Save-Journal { throw 'Listing wrote a journal.' }
    function Write-DeviceValue { throw 'Listing changed Windows device state.' }
    function Install-Filter { throw 'Listing installed a filter.' }
    $listing = ConvertFrom-Json -NoEnumerate (Get-UsbDeviceList)
    Assert ($listing.Count -eq 1 -and $listing[0].id -ceq $journal.Id -and $listing[0].name -ceq $candidate.FriendlyName -and
        $listing[0].hardware_id -ceq $journal.HardwareId -and $listing[0].hub_instance -ceq $journal.Hub -and
        $listing[0].hub_port -eq $journal.Port) 'non-M3 composite listing or child exclusion'
    $fixtureDevices.Clear()
    Assert ((Get-UsbDeviceList) -ceq '[]') 'empty listing must remain a JSON array'
}
Test-ReadOnlyDeviceList

function Test-RecoveryIdentity {
    $identity = @{ HardwareId = 'USB\VID_05AC&PID_12AB&REV_1503'; Driver = $legacyJournal.Driver }
    function Read-DeviceIdentity([string]$Id) { if ($Id -ceq $legacyJournal.Id) { return $identity } }
    Assert-DeviceIdentity $legacyJournal
    $identity.HardwareId = 'USB\VID_05AC&PID_12AB&REV_0711'
    Expect-Failure { Assert-DeviceIdentity $legacyJournal } '*no longer matches the saved device*'
}
Test-RecoveryIdentity

$legacyKey = [FixtureRegistryKey]::new()
$probeKey = [FixtureRegistryKey]::new()
$registry = [pscustomobject]@{ LegacyKey = $legacyKey; ProbeKey = $probeKey }
$registry | Add-Member -MemberType ScriptMethod -Name OpenSubKey -Value {
    param($Path)
    switch -CaseSensitive ($Path) {
        'SOFTWARE\Reims.WindowsIpad' { return $this.LegacyKey }
        'SOFTWARE\Reims.WindowsIpadAirM3Lab' { return $this.ProbeKey }
        default { throw 'Unexpected registry path.' }
    }
}
Assert-NoOriginalRecovery $registry
foreach ($key in @($legacyKey, $probeKey)) {
    $key.SetValue('Session', 'pending', 'String')
    Expect-Failure { Assert-NoOriginalRecovery $registry } '*Another Reims iPad driver session is pending recovery*'
    Assert ($key.Values.Session -ceq 'pending') 'foreign journal was touched'
    $key.DeleteValue('Session', $false)
}
Assert ($script:journalName -ceq 'SOFTWARE\Reims.WindowsIpadAirM3AttachLab') 'M3 attach journal must stay separate'
Expect-Failure { Write-DeviceValue $journal 'LowerFilters' $originals.LowerFilters } '*only the selected USB device upper filters*'

# Exercise the real logon ACL, PID check and protocol without launching an elevated process.
function Test-PrivatePipe {
    Initialize-Native
    $owner = [Diagnostics.Process]::GetCurrentProcess()
    $token = [guid]::NewGuid().ToString('N')
    $server = Open-SessionPipe $owner $token
    $client = [IO.Pipes.NamedPipeClientStream]::new('.', "reims-usb-$token", 'InOut', 'Asynchronous')
    try {
        $pending = $server.WaitForConnectionAsync()
        $client.Connect(2000)
        Assert ($pending.Wait(2000) -and [ReimsUsb]::IsClient($server, $PID) -and -not [ReimsUsb]::IsClient($server, 0)) 'pipe client PID'
        $selection = [Text.Encoding]::ASCII.GetBytes($journal.Id + [char]10)
        $client.Write($selection, 0, $selection.Length)
        Assert ((Read-DeviceSelection $server $owner) -ceq $journal.Id) 'selected non-M3 parent on authenticated pipe'
        $client.WriteByte(255)
        Expect-Failure { Read-DeviceSelection $server $owner } '*Invalid USB device selection*'
        $oversize = [Text.Encoding]::ASCII.GetBytes('x' * 257)
        $write = $client.WriteAsync($oversize, 0, $oversize.Length)
        Expect-Failure { Read-DeviceSelection $server $owner } '*USB device selection is too long*'
        Assert ($write.Wait(2000)) 'oversize fixture write did not finish'
        $reader = [IO.StreamReader]::new($client)
        Send-Status $server 'selected' @{ hub_port = 4; hardware_id = $journal.HardwareId }
        $message = ConvertFrom-Json $reader.ReadLine()
        Assert ($message.state -ceq 'selected' -and $message.hub_port -eq 4 -and $message.hardware_id -ceq $journal.HardwareId) 'pipe status'
        $client.WriteByte([byte][char]'B')
        Assert ((Wait-Signal $server $owner 'B') -ceq 'B') 'begin signal'
        $client.WriteByte([byte][char]'X')
        Expect-Failure { Wait-Signal $server $owner 'P' } '*Unexpected USB helper request*'
        $client.WriteByte([byte][char]'R')
        Assert ((Wait-Signal $server $owner 'P') -ceq 'R') 'early release'
        Assert ((Wait-Signal $server @{ HasExited = $true } 'P') -ceq 'R') 'parent exit while waiting'
    } finally { $client.Dispose(); $server.Dispose(); $owner.Dispose() }
}
Test-PrivatePipe

function Test-ManualReplug {
    $owner = [Diagnostics.Process]::GetCurrentProcess()
    $token = [guid]::NewGuid().ToString('N')
    $server = Open-SessionPipe $owner $token
    $client = [IO.Pipes.NamedPipeClientStream]::new('.', "reims-usb-$token", 'InOut', 'Asynchronous')
    $arrivals = [Collections.Generic.Queue[long]]::new()
    $current = Copy-Object $journal
    $stack = [Collections.Generic.List[string]]::new()
    $stack.Add('\Driver\usbccgp')
    $stack.Add('\Driver\libusb0')
    function Get-DeviceArrival($Journal) { $arrivals.Dequeue() }
    function Test-DeviceStarted($Journal) { return $true }
    function Get-SelectedDevice([string]$Id) { Assert ($Id -ceq $journal.Id) 'replug did not recheck the chosen device'; return $current }
    function Get-EffectiveStack($Journal) { return $stack }
    function Assert-FilterStack($Journal, $Expected) {}
    try {
        $pending = $server.WaitForConnectionAsync()
        $client.Connect(2000)
        Assert ($pending.Wait(2000)) 'replug fixture pipe connection'
        $client.WriteByte([byte][char]'R')
        Assert (-not (Wait-ForReplug $server $owner $journal 100)) 'replug ignored cancellation'
        Expect-Failure { Wait-ForReplug $server $owner $journal 100 -TimeoutSeconds 0 } '*Timed out waiting for the USB device*'
        foreach ($arrival in @(100, 0, 101)) { $arrivals.Enqueue($arrival) }
        Assert (Wait-ForReplug $server $owner $journal 100) 'valid replug did not activate'
        $client.WriteByte([byte][char]'P')
        Assert ((Wait-Signal $server $owner 'P') -ceq 'P') 'replug reader consumed next-phase signal'
        $current.Port = 9
        foreach ($arrival in @(0, 102)) { $arrivals.Enqueue($arrival) }
        Expect-Failure { Wait-ForReplug $server $owner $journal 101 } '*original USB port*'
        $current.Port = $journal.Port
        $stack.RemoveAt(1)
        foreach ($arrival in @(0, 103)) { $arrivals.Enqueue($arrival) }
        Expect-Failure { Wait-ForReplug $server $owner $journal 102 } '*did not attach the temporary filter*'
    } finally { $client.Dispose(); $server.Dispose(); $owner.Dispose() }
}
Test-ManualReplug

# An unanswered active wait returns even while a device might remain present.
$owner = [Diagnostics.Process]::GetCurrentProcess()
$token = [guid]::NewGuid().ToString('N')
$server = Open-SessionPipe $owner $token
$client = [IO.Pipes.NamedPipeClientStream]::new('.', "reims-usb-$token", 'InOut', 'Asynchronous')
try {
    $pending = $server.WaitForConnectionAsync()
    $client.Connect(2000)
    Assert ($pending.Wait(2000)) 'timeout fixture pipe connection'
    Assert ((Wait-Signal $server $owner 'R' -DeviceId 'fixture-only' -ActiveTimeoutSeconds 0) -ceq 'R') 'active timeout'
} finally { $client.Dispose(); $server.Dispose(); $owner.Dispose() }

$directory = [IO.Directory]::CreateDirectory([IO.Path]::Combine([IO.Path]::GetTempPath(), 'reims-ipad-test-' + [guid]::NewGuid().ToString('N')))
$file = [IO.Path]::Combine($directory.FullName, 'libusb0.sys')
try {
    [IO.File]::WriteAllBytes($file, [byte[]]::new(99224))
    Expect-Failure { Read-DriverBytes $directory.FullName } '*differs from the released*'
} finally { [IO.File]::Delete($file); $directory.Delete() }
function Reset-Fixture {
    $script:values = Copy-Object $originals
    $script:journal = Copy-Object $journal
    $script:journal.Stage = 'device'
    $script:present = $true
    $script:stack = @('\Driver\usbccgp', '\Driver\AppleLowerFilter')
    $script:unplugs = 0
    $script:hardwareWrites = 0
    $script:removed = $false
    $script:saved = $null
}
function Assert-DeviceIdentity($Journal) {}
function Assert-ExclusiveUse($Journal) {}
function Read-DeviceValue($Journal, $Name) { $script:values[$Name] }
function Write-DeviceValue($Journal, $Name, $Value) {
    $script:hardwareWrites++
    $script:values[$Name] = Copy-Object $Value
}
function Test-DevicePresent($Journal) { return $script:present }
function Get-EffectiveStack($Journal) { return $script:stack }
function Assert-FilterStack($Journal, $Expected, [switch]$AllowAbsent) {}
function Save-Journal($Journal) { $script:saved = Copy-Object $Journal }
function Clear-Journal { $script:saved = $null }

# Exercise real ownership checks with fake SCM/registry and filesystem endpoints.
$realRemove = ${function:Remove-OwnedDriver}
function Remove-OwnedDriver($Journal) { $script:removed = $true }

Reset-Fixture
Set-ProbeFilter $journal
Assert (($values.UpperFilters.Value -join ',') -ceq 'existing-upper,libusb0') 'upper filter was not appended'
foreach ($name in $originals.Keys | Where-Object { $_ -ne 'UpperFilters' }) {
    Assert (Test-SameValue $values[$name] $originals[$name]) "changed untouched value $name"
}
Assert ($hardwareWrites -eq 1) 'probe wrote more than the upper filter'
$script:present = $false
Restore-Transaction $journal
foreach ($name in $originals.Keys) { Assert (Test-SameValue $values[$name] $originals[$name]) "restore $name" }
Assert ($unplugs -eq 0 -and $removed -and $null -eq $saved) 'unplugged rollback did not finish'

# The journal precedes file/service creation and every device mutation. Replay from each cut point.
foreach ($count in 0..1) {
    Reset-Fixture
    $plan = Get-SettingsPlan $journal
    foreach ($name in @($plan.Keys | Select-Object -First $count)) { $values[$name] = $plan[$name] }
    Restore-Transaction (Copy-Object $journal)
    foreach ($name in $originals.Keys) { Assert (Test-SameValue $values[$name] $originals[$name]) "crash after $count/$name" }
    Assert ($removed -and $null -eq $saved) "crash after $count kept resources"
}
Reset-Fixture
$journal.Stage = 'prepared'
Restore-Transaction $journal
Assert ($unplugs -eq 0 -and $hardwareWrites -eq 0 -and $removed) 'preparation touched the device'
Reset-Fixture
Set-ProbeFilter $journal
$values.UpperFilters = @{ Kind = 'MultiString'; Value = @('external-filter') }
Expect-Failure { Restore-Transaction $journal } '*changed outside*'
Assert ($values.UpperFilters.Value[0] -eq 'external-filter' -and -not $removed) 'changed a foreign filter'

Reset-Fixture
Set-ProbeFilter $journal
$values.LowerFilters = @{ Kind = 'MultiString'; Value = @('external-lower-filter') }
$script:stack += '\Driver\libusb0'
Save-Journal $journal
$defaultTimeout = $script:unplugTimeoutSeconds
try {
    $script:unplugTimeoutSeconds = 0
    Expect-Failure { Restore-Transaction $journal { $script:unplugs++ } } '*Timed out waiting for the USB device to be unplugged*'
} finally { $script:unplugTimeoutSeconds = $defaultTimeout }
Assert ((Test-SameValue $values.UpperFilters $originals.UpperFilters) -and $unplugs -eq 1) 'unplug must be requested after restoring the registry'
Assert (-not $removed -and $saved.Stage -ceq 'device') 'timed out cleanup discarded its recovery state'
Restore-Transaction $journal {
    Assert (Test-SameValue $values.UpperFilters $originals.UpperFilters) 'registry not restored before unplug'
    Assert (-not $removed) 'removed a still-attached driver'
    $script:unplugs++
    $script:present = $false
}
Assert ($removed -and $unplugs -eq 2 -and $null -eq $saved) 'timed-out cleanup could not be retried'
Assert ($values.LowerFilters.Value[0] -ceq 'external-lower-filter') 'rollback changed an untouched filter'

Reset-Fixture
$script:stack = @()
Wait-ForFilterRelease $journal { $script:unplugs++; $script:present = $false }
Assert ($unplugs -eq 1) 'unknown live stack treated as proof of detachment'

Set-Item Function:Remove-OwnedDriver $realRemove
$script:service = @{ Type = 1; Start = 3; ImagePath = 'System32\drivers\foreign.sys' }
$script:foreignUse = $false
$script:stopped = $false
$script:deleted = $false
function Read-FilterService { $script:service }
function Assert-ExclusiveUse($Journal) { if ($script:foreignUse) { throw 'fixture shared filter' } }
function Remove-FilterService { $script:stopped = $true; $script:service = $null }
function Remove-SessionImage($Journal) { $script:deleted = $true }
Expect-Failure { Remove-OwnedDriver $journal } '*another installation*'
Assert (-not $stopped -and -not $deleted) 'touched a foreign service'
$service.ImagePath = Get-ImagePath $journal
$script:foreignUse = $true
Expect-Failure { Remove-OwnedDriver $journal } '*shared filter*'
Assert (-not $stopped -and -not $deleted) 'removed a shared service'
$script:foreignUse = $false
Remove-OwnedDriver $journal
Remove-OwnedDriver $journal
Assert ($stopped -and $deleted) 'could not replay owned removal'

Write-Output 'Windows USB device transaction fixtures passed.'
