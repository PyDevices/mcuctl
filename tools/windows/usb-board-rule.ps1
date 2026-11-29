# Which USB devices are boards. The one rule behind every elevated USB task.
#
# restart-esp-usb.ps1 (the mcuctl-restart-esp-usb task) and any other elevated
# helper that touches USB devices dot-source this file instead of keeping a list
# of their own, so a board bought next year is covered by changing nothing.
# Install it once with tools/windows/install-restart-esp-usb-task.ps1; it lands
# in an administrator-only folder, because SYSTEM runs it.
#
# A device node is a board when ANY of these holds:
#   1. it presents a serial port: its own class is Ports (CH340/CH343, CP210x,
#      FTDI, Prolific bind to the node itself), or one of its interfaces is
#      Ports (CDC ACM, which is every native-USB board);
#   2. it is a failed enumeration (VID 0000, "Unknown USB Device"), so a board
#      that came back broken can be restarted;
#   3. its vendor makes boards or serial bridges: Espressif (303A, which also
#      covers the ROM download node), Adafruit, Raspberry Pi, Arduino, Seeed,
#      SparkFun, Nordic, Arm DAPLink, SEGGER, and the WCH / Silicon Labs / FTDI /
#      Prolific bridges. This is what lets a UF2 mass-storage bootloader, which
#      has no serial port, be restarted;
#   4. it is a known MCU bootloader product (DFU on STM32, Teensy, NXP, SAM-BA).
#
# Refused whatever else is true: a hub of any kind, and everything else (disks,
# sound cards, cameras, keyboards and mice, phones, ethernet, bluetooth) unless
# one of the four above says it is a board.
#
# A request names the PARENT node, USB\VID_xxxx&PID_xxxx\serial. An &MI_ child,
# a wildcard, a quote, a second line or anything else fails the shape test
# before any device is looked at.
#
# "Boards" are decided by what the device presents, so the rule needs no
# change for a new board. A new board VENDOR whose bootloader has no serial port
# is the one case that needs a name added to $BOARD_VENDORS below, and that
# costs another elevated install, which is the price of the code being
# administrator-only.

$BOARD_ID_SHAPE = '^USB\\VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})\\[0-9A-Za-z&_.:\-]+$'

# Vendors that make boards: Espressif, Adafruit, Raspberry Pi (and Pimoroni),
# Arduino (both ids), Seeed, SparkFun, Nordic, Arm (DAPLink, micro:bit), SEGGER,
# and MicroPython's own id.
$BOARD_VENDORS = @('303A', '239A', '2E8A', '2341', '2A03', '2886', '1B4F', '1915', '0D28', '1366', 'F055')
# USB-serial bridge makers: WCH, Silicon Labs, FTDI, Prolific. Normally caught by
# the Ports test; this is for a bridge whose driver failed to load.
$BRIDGE_VENDORS = @('1A86', '10C4', '0403', '067B')
# ROM or DFU bootloaders of vendors that are not otherwise listed: STM32 DFU,
# Teensy, NXP ROM, Microchip SAM-BA.
$BOOTLOADER_IDS = @('0483:DF11', '16C0:0478', '1FC9:0135', '03EB:6124')

function New-BoardVerdict {
    param([bool]$Allowed, [string]$Reason)
    [pscustomobject]@{ Allowed = $Allowed; Reason = $Reason }
}

function Get-DeviceField {
    # Win32_PnPEntity calls the class PNPClass, Get-PnpDevice calls it Class;
    # either may be missing on a double or an odd node. Never throws.
    param($Device, [string[]]$Names)
    if ($null -eq $Device) { return '' }
    foreach ($n in $Names) {
        $p = $Device.PSObject.Properties[$n]
        if ($p -and $null -ne $p.Value -and "$($p.Value)" -ne '') { return "$($p.Value)" }
    }
    return ''
}

function Get-UsbSnapshot {
    # Every USB node Windows knows, in one query. Interface children
    # (USB\VID_xxxx&PID_xxxx&MI_nn\...) carry the class of what the board
    # presents, which the composite parent does not.
    param([switch]$Refresh)
    if ($Refresh -or $null -eq (Get-Variable -Name UsbSnapshotCache -Scope Script -ValueOnly -ErrorAction SilentlyContinue)) {
        $script:UsbSnapshotCache = @(Get-CimInstance Win32_PnPEntity -Filter "DeviceID LIKE 'USB%'")
    }
    return $script:UsbSnapshotCache
}

function Get-BoardVerdict {
    # Allowed + Reason for one parent-node instance id. $Device is the node as
    # Get-PnpDevice or Get-CimInstance returned it, when the caller has it.
    param(
        [Parameter(Mandatory = $true)][string]$InstanceId,
        $Device = $null,
        $Snapshot = $null
    )
    if ($InstanceId -notmatch $BOARD_ID_SHAPE) {
        return New-BoardVerdict $false 'not the parent node of a USB device (no &MI_ child, wildcard or extra text)'
    }
    $vendor = $Matches[1].ToUpper()
    $product = $Matches[2].ToUpper()

    if (-not $Device) { $Device = Get-PnpDevice -PresentOnly -InstanceId $InstanceId -ErrorAction SilentlyContinue }
    $service = Get-DeviceField $Device @('Service')
    $class = Get-DeviceField $Device @('Class', 'PNPClass')

    if ($service -match '(?i)^usbhub') { return New-BoardVerdict $false 'a hub' }
    if ($vendor -eq '0000') { return New-BoardVerdict $true 'failed enumeration' }
    if ($class -eq 'Ports') { return New-BoardVerdict $true 'presents a serial port' }

    if ($null -eq $Snapshot) { $Snapshot = Get-UsbSnapshot }
    $prefix = 'USB\VID_{0}&PID_{1}&MI_' -f $vendor, $product
    foreach ($c in $Snapshot) {
        $id = Get-DeviceField $c @('DeviceID')
        if ($id.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -and
            (Get-DeviceField $c @('PNPClass', 'Class')) -eq 'Ports') {
            return New-BoardVerdict $true 'presents a serial port (CDC)'
        }
    }

    if ($BOARD_VENDORS -contains $vendor) { return New-BoardVerdict $true ('board vendor {0}' -f $vendor) }
    if ($BRIDGE_VENDORS -contains $vendor) { return New-BoardVerdict $true ('serial bridge vendor {0}' -f $vendor) }
    if ($BOOTLOADER_IDS -contains ('{0}:{1}' -f $vendor, $product)) { return New-BoardVerdict $true 'MCU bootloader' }

    $what = if ($class) { "class $class" } else { 'no class' }
    return New-BoardVerdict $false ('not a board: {0}, no serial port, vendor {1} makes no boards' -f $what, $vendor)
}

function Test-BoardVidPid {
    # For a request that names a VID:PID with no device node in hand (usbipd
    # policy, a port's occupant). Known vendors and bootloaders pass; anything
    # else passes only if the attached devices with that id are all boards.
    param([Parameter(Mandatory = $true)][string]$VidPid)
    if ($VidPid -notmatch '^([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})$') { return $false }
    $vendor = $Matches[1].ToUpper(); $product = $Matches[2].ToUpper()
    if ($vendor -eq '0000') { return $true }
    if (($BOARD_VENDORS -contains $vendor) -or ($BRIDGE_VENDORS -contains $vendor) -or
        ($BOOTLOADER_IDS -contains ('{0}:{1}' -f $vendor, $product))) { return $true }
    $snapshot = Get-UsbSnapshot
    $pattern = '^USB\\VID_{0}&PID_{1}\\' -f $vendor, $product
    $nodes = @($snapshot | Where-Object { (Get-DeviceField $_ @('DeviceID')) -match $pattern })
    if ($nodes.Count -eq 0) { return $false }
    foreach ($n in $nodes) {
        if (-not (Get-BoardVerdict (Get-DeviceField $n @('DeviceID')) $n $snapshot).Allowed) { return $false }
    }
    return $true
}

function Get-UsbBoardList {
    # Read-only: every attached USB parent node with the rule's verdict. This is
    # what `mcuctl usb-restart --list` prints.
    $snapshot = Get-UsbSnapshot -Refresh
    foreach ($d in $snapshot) {
        $id = Get-DeviceField $d @('DeviceID')
        if ($id -notmatch $BOARD_ID_SHAPE) { continue }
        $v = Get-BoardVerdict $id $d $snapshot
        '{0}|{1}|{2}|{3}|{4}' -f $id, $v.Allowed, $v.Reason, (Get-DeviceField $d @('Status')), (Get-DeviceField $d @('Name'))
    }
}
