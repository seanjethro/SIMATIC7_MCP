"""
Persistent Sub-15ms 32-Bit COM & S7-PLCSIM Worker Daemon for Siemens STEP 7 Classic.

Eliminates the ~1,920 ms SysWOW64 PowerShell cold-spawn tax by maintaining a single
long-lived 32-bit STA COM worker communicating via newline-delimited JSON over stdio pipes.

Transport preference:
  1. Native 32-bit x86 C++ worker binary (native/s7_com_bridge.exe) if present and verified
     as an IMAGE_FILE_MACHINE_I386 (0x014C) PE executable.
  2. Zero-dependency persistent 32-bit SysWOW64 PowerShell STA COM daemon (works out-of-the-box
     on every Windows STEP 7 Classic workstation with no compiler required).

Supports:
  - Simatic.Simatic (S7ABATCX.DLL / S7ABATCX.TLB) in UnattendedServerMode:
      ping, get_pgpc_interface, list_projects, create_project, remove_project,
      browse_project_tree, list_libraries, browse_library, list_blocks,
      export_block, compile_source, copy_block, delete_block,
      import_station_cfg, export_station_cfg, export_symbols, import_symbols,
      download_blocks, upload_station, open_block, compare_online_offline,
      export_program_structure, get_address_priority, set_address_priority,
      compress_plc_memory (alias: compress_memory)
  - S7wspsmx.S7ProSim.1 (S7-PLCSIM):
      plcsim_connect, plcsim_disconnect, plcsim_start_simulation, plcsim_stop_simulation,
      plcsim_get_state, plcsim_set_state, plcsim_set_scan_mode, plcsim_step_scan,
      plcsim_execute_n_scans, plcsim_cold_start, plcsim_hot_start, plcsim_warm_start,
      plcsim_pause, plcsim_continue, plcsim_read, plcsim_write,
      plcsim_batch_read, plcsim_batch_write, plcsim_write_input_image,
      plcsim_read_output_image, plcsim_save_plc, plcsim_load_plc
"""

from __future__ import annotations

import atexit
from collections import deque
import json
import logging
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

IMAGE_FILE_MACHINE_I386 = 0x014C
_REAL_SUBPROCESS_POPEN = subprocess.Popen

_SCRUBBED_ENV_VARS = frozenset({
    "S7_APPROVAL_PRIVATE_KEY",
    "S7_APPROVAL_SIGNING_KEY",
    "S7_AUDIT_HMAC_KEY",
})

NON_IDEMPOTENT_COMMANDS = frozenset({
    "compile_source",
    "delete_block",
    "copy_block",
    "download_blocks",
    "import_symbols",
    "import_station_cfg",
    "create_project",
    "remove_project",
    "set_address_priority",
    "compress_plc_memory",
    "compress_memory",
    "upload_station",
    "plcsim_write",
    "plcsim_batch_write",
    "plcsim_step_scan",
    "plcsim_execute_n_scans",
    "plcsim_write_input_image",
    "plcsim_cold_start",
    "plcsim_hot_start",
    "plcsim_warm_start",
    "plcsim_start_simulation",
    "plcsim_stop_simulation",
    "plcsim_set_state",
    "plcsim_load_plc",
    "plcsim_save_plc",
})


_PERSISTENT_PS32_DAEMON_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# Verified S7ABATCX.TLB constants
$script:S7Project = 1122305
$script:S7Library = 1122306
$script:S7300Station = 1314969
$script:S7400Station = 1314970
$script:S7HStation = 1315650
$script:S7PCStation = 1315651
$script:S7Program = 1327361
$script:S7AWL = 1122309
$script:S7SCL = 1122310
$script:S7GR7 = 1122311
$script:S7OverwriteAsk = 0
$script:S7OverwriteAll = 2
$script:S7OverwriteNone = 4

$script:S7 = $null
$script:PSim = $null
$script:PSimConnected = $false

function Get-S7 {
  if ($null -eq $script:S7) {
    $script:S7 = New-Object -ComObject "Simatic.Simatic"
    try { $script:S7.UnattendedServerMode = $true } catch {}
  }
  return $script:S7
}

function Get-PSim {
  if ($null -eq $script:PSim) {
    $script:PSim = New-Object -ComObject "S7wspsmx.S7ProSim.1"
  }
  return $script:PSim
}

function Cleanup-ComObjects {
  if ($null -ne $script:PSim) {
    try { $null = $script:PSim.Disconnect() } catch {}
    try { $null = [System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($script:PSim) } catch {}
    $script:PSim = $null
    $script:PSimConnected = $false
  }
  if ($null -ne $script:S7) {
    try { $null = $script:S7.Close() } catch {}
    try { $null = [System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($script:S7) } catch {}
    $script:S7 = $null
  }
  try {
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
  } catch {}
}

function Stop-HeadlessS7Kafapx {
  try {
    Get-Process S7kafapx -ErrorAction SilentlyContinue |
      Where-Object { $_.MainWindowHandle -eq 0 } |
      Stop-Process -Force -ErrorAction SilentlyContinue
  } catch {}
}

function Assert-ExplicitProjectName([string]$name, [string]$cmdName) {
  if ([string]::IsNullOrWhiteSpace($name)) {
    return @{
      ok = $false
      failure_category = 'validation_error'
      error = "Explicit project_name is required for mutating COM command '$cmdName' to prevent accidental mutation of an unrelated STEP 7 project."
    }
  }
  return $null
}

function New-TempVerbLogPath {
  return [System.IO.Path]::Combine(
    [System.IO.Path]::GetTempPath(),
    "s7_verblog_$([guid]::NewGuid().ToString('N')).log"
  )
}

function Parse-VerbLog([string]$logPath) {
  $lines = @()
  $errorLines = @()
  $warningLines = @()
  $errCount = 0
  $warnCount = 0
  $hasSummary = $false
  if ($logPath -and (Test-Path -LiteralPath $logPath)) {
    try {
      $rawLines = [System.IO.File]::ReadAllLines($logPath, [System.Text.Encoding]::Default)
      foreach ($ln in $rawLines) {
        $t = $ln.TrimEnd()
        if ($t -ne '') { $lines += $t }
        if ($t -match '(?i)Compiler\s+result:\s*(\d+)\s*Error\(s\)(?:,\s*(\d+)\s*Warning\(s\))?') {
          $hasSummary = $true
          $errCount = [int]$Matches[1]
          if ($Matches[2]) { $warnCount = [int]$Matches[2] }
        } elseif ($t -match '(?i)(\d+)\s*Fehler(?:,\s*(\d+)\s*Warnung)') {
          $hasSummary = $true
          $errCount = [int]$Matches[1]
          if ($Matches[2]) { $warnCount = [int]$Matches[2] }
        } elseif ($t -match '^\s*E\s+(?:Ln\s+\d+|Col\s+\d+|[:\-]|\S)' -or $t -match '(?i)\b(?:Syntax error|Fatal error|Error\s*\d*:|Fehler\s*\d*:)') {
          $errorLines += $t
        } elseif ($t -match '^\s*W\s+(?:Ln\s+\d+|Col\s+\d+|[:\-]|\S)' -or $t -match '(?i)\b(?:Warning\s*\d*:|Warnung\s*\d*:)') {
          $warningLines += $t
        }
      }
    } catch {}
  }
  if (-not $hasSummary -and $errorLines.Count -gt 0) {
    $errCount = $errorLines.Count
  }
  if (-not $hasSummary -and $warningLines.Count -gt 0) {
    $warnCount = $warningLines.Count
  }
  return @{
    lines = @($lines)
    error_lines = @($errorLines)
    warning_lines = @($warningLines)
    errors = $errCount
    warnings = $warnCount
    has_summary = $hasSummary
  }
}

function Remove-TempFileQuiet([string]$p) {
  if ($p -and (Test-Path -LiteralPath $p)) {
    try { Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue } catch {}
  }
}

function Invoke-SourceCompileWithLog($s7, $sourceItem) {
  $verbLog = New-TempVerbLogPath
  $prevLog = ''
  try { $prevLog = [string]$s7.VerbLogFile } catch {}
  $compileExc = $null
  $compiledBlocks = @()
  try {
    try { $s7.VerbLogFile = $verbLog } catch {}
    try {
      $retCol = $sourceItem.Compile()
      if ($null -ne $retCol) {
        try {
          foreach ($ci in $retCol) {
            try { $compiledBlocks += [string]$ci.Name } catch {}
          }
        } catch {}
      }
    } catch {
      $compileExc = $_.Exception.Message
    }
    try { $s7.VerbLogFile = $prevLog } catch {}
    $diag = Parse-VerbLog $verbLog
  } finally {
    try { $s7.VerbLogFile = $prevLog } catch {}
    Stop-HeadlessS7Kafapx
    Remove-TempFileQuiet $verbLog
  }

  $ok = ($null -eq $compileExc) -and ($diag.errors -eq 0)
  if ($diag.has_summary -and $diag.errors -gt 0) { $ok = $false }
  if (-not $diag.has_summary -and $diag.error_lines.Count -gt 0) { $ok = $false }

  $errText = $null
  if (-not $ok) {
    $parts = @()
    if ($diag.error_lines.Count -gt 0) {
      $parts += ($diag.error_lines -join ' | ')
    }
    if ($diag.has_summary -and $diag.errors -gt 0) {
      $parts += "Compiler reported $($diag.errors) error(s), $($diag.warnings) warning(s)."
    }
    if ($compileExc) {
      $parts += $compileExc
    }
    if ($parts.Count -eq 0) {
      $parts += 'STEP 7 source compilation failed.'
    }
    $errText = $parts -join ' | '
  }

  return @{
    ok = [bool]$ok
    compile_code = if ($ok) { 0 } else { 1 }
    errors = [int]$diag.errors
    warnings = [int]$diag.warnings
    error_lines = @($diag.error_lines)
    warning_lines = @($diag.warning_lines)
    verb_log = @($diag.lines)
    compiled_blocks = @($compiledBlocks)
    error = $errText
  }
}

function Classify-PgPcDevice($info, [string]$dev) {
  $info.detected = $true
  $info.device_name = $dev
  $up = $dev.ToUpper()
  if ($up -match 'PLCSIM') {
    $info.is_plcsim = $true
    $info.interface_type = 'plcsim'
  } elseif ($up -match 'TCPIP|TCP/IP|ISO|PROFINET|ETH|NIC') {
    $info.is_tcpip = $true
    $info.interface_type = 'tcpip_iso'
  } elseif ($up -match 'MPI|PROFIBUS|PC ADAPTER|CP5|CP56|CP57') {
    $info.is_mpi_profibus = $true
    $info.interface_type = 'mpi_profibus'
  }
}

function Get-XmlParamMap([string]$xmlPath) {
  $map = @{}
  if (-not (Test-Path -LiteralPath $xmlPath)) { return $map }
  try {
    [xml]$doc = [System.IO.File]::ReadAllText($xmlPath, [System.Text.Encoding]::UTF8)
    $nodes = $doc.SelectNodes("//*[local-name()='Parameter']")
    if ($null -ne $nodes) {
      foreach ($n in $nodes) {
        $k = ''
        $v = ''
        foreach ($ch in $n.ChildNodes) {
          if ($ch.LocalName -eq 'Name') { $k = $ch.InnerText.Trim() }
          elseif ($ch.LocalName -eq 'Value') { $v = $ch.InnerText.Trim() }
        }
        if ($k -ne '') { $map[$k] = $v }
      }
    }
  } catch {}
  return $map
}

function Get-PgPcInterface {
  $info = @{
    detected = $false
    source = 'none'
    access_point = 'S7ONLINE'
    device_name = ''
    protocol = ''
    alias = ''
    oam_pgsp_path = ''
    oam_logname_path = ''
    registry_path = ''
    interface_type = 'unknown'
    is_plcsim = $false
    is_tcpip = $false
    is_mpi_profibus = $false
  }

  # 1. Primary on STEP 7 V5.7 / Windows 10-11: Simatic OAM PGSP.xml + LogNames/<AccessPoint>.xml
  $oamDataDir = 'C:\ProgramData\Siemens\Automation\Simatic OAM\data'
  $pgspPath = Join-Path $oamDataDir 'PGSP.xml'
  if (Test-Path -LiteralPath $pgspPath) {
    $pgspParams = Get-XmlParamMap $pgspPath
    $accessPoint = 'S7ONLINE'
    if ($pgspParams.ContainsKey('PGSP_CurrentLogName') -and $pgspParams['PGSP_CurrentLogName']) {
      $accessPoint = $pgspParams['PGSP_CurrentLogName']
    }
    $info.access_point = $accessPoint
    $info.oam_pgsp_path = $pgspPath

    $dev = ''
    foreach ($k in @('LogDevice', 'DeviceName', 'PGSP_CurrentDevice', 'CurrentLogDevice')) {
      if ($pgspParams.ContainsKey($k) -and $pgspParams[$k]) {
        $dev = $pgspParams[$k]
        break
      }
    }
    if ($dev -eq '') {
      $logNameCandidates = @(
        (Join-Path (Join-Path $oamDataDir 'LogNames') "$accessPoint.xml"),
        (Join-Path (Join-Path $oamDataDir 'LogNames') 'S7ONLINE.xml')
      )
      foreach ($lnPath in $logNameCandidates) {
        if (Test-Path -LiteralPath $lnPath) {
          $lnParams = Get-XmlParamMap $lnPath
          if ($lnParams.ContainsKey('LogDevice') -and $lnParams['LogDevice']) {
            $dev = $lnParams['LogDevice']
            $info.oam_logname_path = $lnPath
            if ($lnParams.ContainsKey('Alias')) { $info.alias = $lnParams['Alias'] }
            if ($lnParams.ContainsKey('DefaultNetType')) { $info.protocol = $lnParams['DefaultNetType'] }
            break
          }
        }
      }
    }
    if ($dev -ne '') {
      $devXmlPath = Join-Path (Join-Path $oamDataDir 'LogDevices') "$dev.xml"
      if (Test-Path -LiteralPath $devXmlPath) {
        $devParams = Get-XmlParamMap $devXmlPath
        if ($devParams.ContainsKey('Protocol') -and $devParams['Protocol']) {
          $info.protocol = $devParams['Protocol']
        }
      }
      $info.source = 'simatic_oam_xml'
      Classify-PgPcDevice $info $dev
      return $info
    }
  }

  # 2. Fallback: Legacy SINEC registry keys
  $regPaths = @(
    'HKLM:\SOFTWARE\WOW6432Node\Siemens\SINEC\LogNames\S7ONLINE',
    'HKLM:\SOFTWARE\Siemens\SINEC\LogNames\S7ONLINE'
  )
  foreach ($rp in $regPaths) {
    try {
      if (Test-Path $rp) {
        $props = Get-ItemProperty -Path $rp -ErrorAction Stop
        $dev = ''
        if ($props.PSObject.Properties['DeviceName'] -and $props.DeviceName) {
          $dev = [string]$props.DeviceName
        } elseif ($props.PSObject.Properties['(default)'] -and $props.'(default)') {
          $dev = [string]$props.'(default)'
        } elseif ($props.PSObject.Properties['LogName'] -and $props.LogName) {
          $dev = [string]$props.LogName
        }
        if ($dev -ne '') {
          $info.source = 'registry'
          $info.registry_path = $rp
          Classify-PgPcDevice $info $dev
          break
        }
      }
    } catch {}
  }
  return $info
}

function Find-ProjectAndProgram([string]$targetProj) {
  $s7 = Get-S7
  $matchedProj = $null
  $matchedPrg = $null
  $matchedStation = $null
  $srcContainer = $null
  $blkContainer = $null

  foreach ($p in $s7.Projects) {
    try {
      $pType = [int]$p.Type
      $isUser = ($pType -eq $script:S7Project -or $pType -eq 1)
      if ($targetProj -ne '' -and $p.Name -ine $targetProj) { continue }
      if ($targetProj -eq '' -and -not $isUser) { continue }

      foreach ($candidatePrg in $p.Programs) {
        $foundSrc = $null
        $foundBlk = $null
        foreach ($c in $candidatePrg.Next) {
          if ($c.ConcreteType -eq 1122308 -or $c.Name -ieq 'Sources' -or $c.Name -ieq 'Quellen') {
            $foundSrc = $c
          } elseif ($c.ConcreteType -eq 1138689 -or $c.Name -ieq 'Blocks' -or $c.Name -ieq 'Bausteine') {
            $foundBlk = $c
          }
        }
        if ($null -ne $foundBlk -or $null -ne $foundSrc) {
          $matchedProj = $p
          $matchedPrg = $candidatePrg
          $srcContainer = $foundSrc
          $blkContainer = $foundBlk
          try {
            if ($null -ne $candidatePrg.Parent -and $null -ne $candidatePrg.Parent.Parent) {
              $matchedStation = $candidatePrg.Parent.Parent
            }
          } catch {}
          if ($null -eq $matchedStation) {
            try {
              foreach ($st in $p.Stations) {
                $matchedStation = $st
                break
              }
            } catch {}
          }
          break
        }
      }
      if ($null -ne $matchedProj) { break }
    } catch {}
  }
  return @{
    project = $matchedProj
    station = $matchedStation
    program = $matchedPrg
    sources = $srcContainer
    blocks  = $blkContainer
  }
}

function Find-UserProject([string]$targetProj) {
  $s7 = Get-S7
  foreach ($p in $s7.Projects) {
    try {
      $pType = [int]$p.Type
      $isUser = ($pType -eq $script:S7Project -or $pType -eq 1)
      if ($targetProj -ne '' -and $p.Name -ine $targetProj) { continue }
      if ($targetProj -eq '' -and -not $isUser) { continue }
      return $p
    } catch {}
  }
  return $null
}

function Format-AddressPriority([int]$code) {
  switch ($code) {
    0 { return 'S7AddressPriorityAbsPre52' }
    1 { return 'S7AddressPrioritySymPre52' }
    2 { return 'S7AddressPriorityAbsSince52' }
    3 { return 'S7AddressPrioritySymSince52' }
    default { return "Unknown($code)" }
  }
}

function Resolve-SourceType([string]$srcPath, $rawType) {
  $ext = [System.IO.Path]::GetExtension($srcPath).ToLower()
  if ($null -ne $rawType -and [string]$rawType -ne '') {
    $t = [int]$rawType
    if ($t -eq 65 -or $t -eq $script:S7AWL) { return $script:S7AWL }
    if ($t -eq 66 -or $t -eq $script:S7SCL) { return $script:S7SCL }
    if ($t -eq 67 -or $t -eq $script:S7GR7) { return $script:S7GR7 }
    return $t
  }
  if ($ext -eq '.scl') { return $script:S7SCL }
  if ($ext -eq '.gr7') { return $script:S7GR7 }
  return $script:S7AWL
}

function Format-PSimScanMode($raw) {
  $s = ([string]$raw).Trim()
  if ($s -eq '0' -or $s.ToUpper() -match 'SINGLE') { return 'SINGLE' }
  if ($s -eq '1' -or $s.ToUpper() -match 'CONT') { return 'CONTINUOUS' }
  return $s
}

function Format-PSimPauseState($raw) {
  $s = ([string]$raw).Trim()
  switch ($s) {
    '0' { return 'RUNNING' }
    '1' { return 'PAUSED' }
    '2' { return 'DISABLED' }
    default { return $s }
  }
}

function Format-PSimStartupSwitch($raw) {
  $s = ([string]$raw).Trim()
  switch ($s) {
    '0' { return 'WARM_START' }
    '1' { return 'HOT_START' }
    '2' { return 'COLD_START' }
    default { return $s }
  }
}

function ConvertTo-PlcBool($v) {
  if ($v -is [bool]) { return $v }
  if ($v -is [string]) {
    $s = $v.Trim().ToLower()
    return ($s -in @('1', 'true', 'on', 'high', 'yes'))
  }
  return ([double]$v -ne 0)
}

function Get-PSimStateChecked($psim) {
  $st = ''
  try { $st = ([string]$psim.GetState()).Trim() } catch { $st = '' }
  $alive = ($st -ne '' -and $st.ToUpper() -ne 'ERROR')
  return @{ alive = [bool]$alive; cpu_state = $st }
}

function Ensure-PSimConnected([bool]$forceConnect) {
  $psim = Get-PSim
  if ($forceConnect -or (-not $script:PSimConnected)) {
    # Disconnect stale handle before reconnecting in case PLCSIM was restarted
    try { $null = $psim.Disconnect() } catch {}
    $null = $psim.Connect()
    $script:PSimConnected = $true
  }
  $chk = Get-PSimStateChecked $psim
  if (-not $chk.alive) {
    try { $null = $psim.Disconnect() } catch {}
    $script:PSimConnected = $false
    return @{
      ok = $false
      connected = $false
      cpu_state = $chk.cpu_state
      failure_category = 'plcsim_unavailable'
      error = "S7-PLCSIM is not running or not connected (GetState returned '$($chk.cpu_state)'). Launch S7-PLCSIM (s7wsvapx.exe) first."
    }
  }
  return @{ ok = $true; psim = $psim; cpu_state = $chk.cpu_state }
}

function Handle-Command($req) {
  $cmd = [string]$req.cmd

  if ($cmd -eq 'ping') {
    return @{ ok = $true; worker = 'ps32_persistent'; pid = $PID }
  }
  if ($cmd -eq 'get_pgpc_interface') {
    $pgpc = Get-PgPcInterface
    return @{ ok = $true; pgpc_interface = $pgpc }
  }
  if ($cmd -eq 'shutdown') {
    Cleanup-ComObjects
    return @{ ok = $true; shutting_down = $true }
  }

  # ================= STEP 7 COM (Simatic.Simatic / S7ABATCX.TLB) =================

  if ($cmd -eq 'list_projects') {
    $s7 = Get-S7
    $projs = @()
    foreach ($p in $s7.Projects) {
      try {
        $pType = [int]$p.Type
        $projs += @{
          name = [string]$p.Name
          type = $pType
          is_user_project = [bool]($pType -eq $script:S7Project -or $pType -eq 1)
          is_library = [bool]($pType -eq $script:S7Library)
          project_dir = [string]$p.LogPath
        }
      } catch {}
    }
    return @{ ok = $true; projects = @($projs) }
  }

  if ($cmd -eq 'list_libraries') {
    $s7 = Get-S7
    $libs = @()
    foreach ($p in $s7.Projects) {
      try {
        $pType = [int]$p.Type
        if ($pType -ne $script:S7Library) { continue }
        $prgCount = 0
        try { $prgCount = [int]$p.Programs.Count } catch {}
        $libs += @{
          name = [string]$p.Name
          type = $pType
          library_dir = [string]$p.LogPath
          program_count = $prgCount
        }
      } catch {}
    }
    return @{ ok = $true; libraries = @($libs); count = $libs.Count }
  }

  if ($cmd -eq 'browse_library') {
    $s7 = Get-S7
    $libName = if ($req.library_name) { [string]$req.library_name } else { [string]$req.project_name }
    if ([string]::IsNullOrWhiteSpace($libName)) {
      return @{ ok = $false; failure_category = 'validation_error'; error = 'library_name is required.' }
    }
    $lib = $null
    foreach ($p in $s7.Projects) {
      try {
        if ([int]$p.Type -eq $script:S7Library -and $p.Name -ieq $libName) {
          $lib = $p
          break
        }
      } catch {}
    }
    if ($null -eq $lib) {
      return @{ ok = $false; error = "Library '$libName' not found in STEP 7 COM catalog." }
    }
    $programs = @()
    foreach ($prg in $lib.Programs) {
      try {
        $blocks = @()
        $sources = @()
        foreach ($c in $prg.Next) {
          $ct = [int]$c.ConcreteType
          if ($ct -eq 1138689 -or $c.Name -ieq 'Blocks' -or $c.Name -ieq 'Bausteine') {
            foreach ($b in $c.Next) {
              try {
                $khp = $false; try { $khp = [bool]$b.KnowHowProtection } catch {}
                $enc = $false; try { $enc = [bool]$b.IsEncrypted } catch {}
                $fam = ''; try { $fam = [string]$b.Family } catch {}
                $hname = ''; try { $hname = [string]$b.HeaderName } catch {}
                $cmt = ''; try { $cmt = [string]$b.Comment } catch {}
                $blocks += @{
                  name = [string]$b.Name
                  concrete_type = [int]$b.ConcreteType
                  language = [string]$b.Language
                  symbolic_name = [string]$b.SymbolicName
                  size = [int]$b.Size
                  family = $fam
                  header_name = $hname
                  comment = $cmt
                  know_how_protection = $khp
                  is_encrypted = $enc
                }
              } catch {}
            }
          } elseif ($ct -eq 1122308 -or $c.Name -ieq 'Sources' -or $c.Name -ieq 'Quellen') {
            foreach ($src in $c.Next) {
              try {
                $sEnc = $false; try { $sEnc = [bool]$src.IsEncrypted } catch {}
                $sources += @{ name = [string]$src.Name; file_path = [string]$src.FilePath; is_encrypted = $sEnc }
              } catch {}
            }
          }
        }
        $programs += @{
          name = [string]$prg.Name
          blocks = @($blocks)
          sources = @($sources)
        }
      } catch {}
    }
    return @{
      ok = $true
      library_name = [string]$lib.Name
      library_dir = [string]$lib.LogPath
      programs = @($programs)
    }
  }

  if ($cmd -eq 'create_project') {
    $s7 = Get-S7
    $pName = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $pName $cmd
    if ($null -ne $guard) { return $guard }
    $pDir = if ($req.project_dir) { [string]$req.project_dir } elseif ($req.project_path) { [string]$req.project_path } else { '' }
    foreach ($existing in $s7.Projects) {
      try {
        if ($existing.Name -ieq $pName) {
          return @{
            ok = $false
            failure_category = 'already_exists'
            error = "Project '$pName' already exists in STEP 7."
            project_name = [string]$existing.Name
            project_dir = [string]$existing.LogPath
          }
        }
      } catch {}
    }
    if ($pDir) {
      if (-not (Test-Path -LiteralPath $pDir)) {
        $null = New-Item -ItemType Directory -Path $pDir -Force
      }
      $proj = $s7.Projects.Add($pName, $pDir, $script:S7Project)
    } else {
      $proj = $s7.Projects.Add($pName)
    }

    $createdStation = ''
    $stationError = $null
    if ($req.create_station -and $req.station_name) {
      $stType = ([string]$req.station_type).ToUpper()
      # Verified S7ABATCX.TLB S7StationType enum:
      #   S7300Station=1314969, S7400Station=1314970, S7HStation=1315650, S7PCStation=1315651
      $stCode = if ($stType -match '400H|H[_-]?STATION') {
        $script:S7HStation
      } elseif ($stType -match '400') {
        $script:S7400Station
      } elseif ($stType -match 'WIN|PC') {
        $script:S7PCStation
      } else {
        $script:S7300Station
      }
      try {
        $st = $proj.Stations.Add([string]$req.station_name, $stCode)
        $createdStation = [string]$st.Name
      } catch {
        $stationError = $_.Exception.Message
      }
    }

    $createdProgram = ''
    $programError = $null
    $shouldCreateProgram = if ($null -ne $req.create_program) { [bool]$req.create_program } else { $true }
    if ($shouldCreateProgram) {
      $prgName = if ($req.program_name) { [string]$req.program_name } else { 'S7 Program(1)' }
      try {
        $prg = $proj.Programs.Add($prgName, $script:S7Program)
        $createdProgram = [string]$prg.Name
      } catch {
        $programError = $_.Exception.Message
      }
    }

    return @{
      ok = ($null -eq $stationError -and $null -eq $programError)
      project_name = [string]$proj.Name
      project_dir = [string]$proj.LogPath
      station_name = $createdStation
      station_error = $stationError
      program_name = $createdProgram
      program_error = $programError
      error = if ($stationError -or $programError) {
        (@($stationError, $programError) | Where-Object { $_ }) -join ' | '
      } else { $null }
    }
  }

  if ($cmd -eq 'remove_project') {
    $pName = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $pName $cmd
    if ($null -ne $guard) { return $guard }
    $allowLibrary = if ($null -ne $req.allow_library) { [bool]$req.allow_library } else { $false }
    $s7 = Get-S7

    $target = $null
    foreach ($p in $s7.Projects) {
      try {
        $pType = [int]$p.Type
        if ($p.Name -ieq $pName) {
          if ($pType -eq $script:S7Library -and (-not $allowLibrary)) {
            return @{
              ok = $false
              failure_category = 'validation_error'
              error = "Refusing to remove STEP 7 Library '$pName' without allow_library=true."
            }
          }
          $target = $p
          break
        }
      } catch {}
    }
    if ($null -eq $target) {
      return @{
        ok = $false
        failure_category = 'not_found'
        error = "Project '$pName' not found in STEP 7 COM catalog."
      }
    }

    $logPath = ''
    try { $logPath = [string]$target.LogPath } catch {}
    # Release headless compiler and transient COM wrappers that might lock project DBF files
    Stop-HeadlessS7Kafapx
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()

    $removeWarn = $null
    try {
      $null = $target.Remove()
    } catch {
      $removeWarn = $_.Exception.Message
    }
    $target = $null
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()

    # Verify project is gone from STEP 7 COM catalog
    $stillInCatalog = $false
    foreach ($p in $s7.Projects) {
      try {
        if ($p.Name -ieq $pName) { $stillInCatalog = $true; break }
      } catch {}
    }
    if ($stillInCatalog) {
      return @{
        ok = $false
        project_name = $pName
        project_dir = $logPath
        error = if ($removeWarn) { "Failed to remove project '$pName': $removeWarn" } else { "Project '$pName' remained in STEP 7 catalog after Remove()." }
      }
    }

    # If STEP 7 unregistered the project but failed to rmdir due to a transient lock, clean up the directory
    if ($removeWarn -and $logPath -and (Test-Path -LiteralPath $logPath)) {
      Stop-HeadlessS7Kafapx
      Start-Sleep -Milliseconds 200
      try { Remove-Item -LiteralPath $logPath -Recurse -Force -ErrorAction SilentlyContinue } catch {}
    }
    return @{
      ok = $true
      removed_project = $pName
      project_dir = $logPath
      directory_remaining = [bool]($logPath -and (Test-Path -LiteralPath $logPath))
      warning = $removeWarn
    }
  }

  if ($cmd -eq 'browse_project_tree') {
    $s7 = Get-S7
    $targetProj = [string]$req.project_name
    $tree = @()
    foreach ($p in $s7.Projects) {
      try {
        $pType = [int]$p.Type
        if ($targetProj -ne '' -and $p.Name -ine $targetProj) { continue }
        if ($targetProj -eq '' -and -not ($pType -eq $script:S7Project -or $pType -eq 1)) { continue }
        $stations = @()
        try {
          foreach ($st in $p.Stations) {
            $stations += @{ name = [string]$st.Name; type = [string]$st.Type }
          }
        } catch {}
        $programs = @()
        try {
          foreach ($prg in $p.Programs) {
            $containers = @()
            foreach ($c in $prg.Next) {
              $itemCount = 0
              try { $itemCount = $c.Next.Count } catch {}
              $containers += @{ name = [string]$c.Name; concrete_type = [int]$c.ConcreteType; item_count = $itemCount }
            }
            $hasSyms = $false
            try { $hasSyms = ($null -ne $prg.SymbolTable) } catch {}
            $programs += @{ name = [string]$prg.Name; symbol_table_available = $hasSyms; containers = @($containers) }
          }
        } catch {}
        $tree += @{
          name = [string]$p.Name
          project_dir = [string]$p.LogPath
          stations = @($stations)
          programs = @($programs)
        }
        if ($targetProj -ne '') { break }
      } catch {}
    }
    $firstName = if ($tree.Count -gt 0) { $tree[0].name } else { $targetProj }
    return @{ ok = $true; project_name = $firstName; projects = @($tree) }
  }

  if ($cmd -eq 'list_blocks') {
    $ctx = Find-ProjectAndProgram ([string]$req.project_name)
    if ($null -eq $ctx.project -or $null -eq $ctx.program) {
      return @{ ok = $false; error = "Project not found in STEP 7 COM catalog: $($req.project_name)" }
    }
    $blocks = @()
    $sources = @()
    if ($null -ne $ctx.blocks) {
      foreach ($b in $ctx.blocks.Next) {
        try {
          $bName = [string]$b.Name
          $cType = [int]$b.ConcreteType
          $bLang = [string]$b.Language
          if ($cType -eq 1138947 -or $bName -match '^\s*DB\s*\d+$') {
            $bLang = 'DB'
          } elseif ($cType -eq 1138955 -or $cType -eq 1138949 -or $bName -match '^\s*SDB\s*\d*$') {
            $bLang = 'SDB'
          } elseif ($cType -eq 1138950 -or $bName -match '^\s*UDT\s*\d+$') {
            $bLang = 'UDT'
          }
          $khp = $false; try { $khp = [bool]$b.KnowHowProtection } catch {}
          $enc = $false; try { $enc = [bool]$b.IsEncrypted } catch {}
          $roDb = $false; try { $roDb = [bool]$b.ReadOnlyDB } catch {}
          $fam = ''; try { $fam = [string]$b.Family } catch {}
          $hdrName = ''; try { $hdrName = [string]$b.HeaderName } catch {}
          $hdrVer = ''; try { $hdrVer = [string]$b.HeaderVersion } catch {}
          $blocks += @{
            name = $bName
            concrete_type = $cType
            language = $bLang
            author = [string]$b.Creator
            symbolic_name = [string]$b.SymbolicName
            size = [int]$b.Size
            know_how_protection = $khp
            is_encrypted = $enc
            read_only_db = $roDb
            family = $fam
            header_name = $hdrName
            header_version = $hdrVer
          }
        } catch {}
      }
    }
    if ($null -ne $ctx.sources) {
      foreach ($src in $ctx.sources.Next) {
        try {
          $sEnc = $false; try { $sEnc = [bool]$src.IsEncrypted } catch {}
          $sources += @{
            name = [string]$src.Name
            file_path = [string]$src.FilePath
            is_encrypted = $sEnc
          }
        } catch {}
      }
    }
    return @{
      ok = $true
      project_name = [string]$ctx.project.Name
      project_dir = [string]$ctx.project.LogPath
      program_name = [string]$ctx.program.Name
      blocks = @($blocks)
      sources = @($sources)
    }
  }

  if ($cmd -eq 'export_block') {
    $ctx = Find-ProjectAndProgram ([string]$req.project_name)
    if ($null -eq $ctx.blocks) {
      return @{ ok = $false; error = "Blocks container not found for project '$($req.project_name)'." }
    }
    $blkClean = ([string]$req.block_name) -replace '\s+', ''
    $outFile = [string]$req.output_path
    $found = $null
    foreach ($b in $ctx.blocks.Next) {
      if (($b.Name -replace '\s+', '') -ieq $blkClean) { $found = $b; break }
    }
    if ($null -eq $found) {
      return @{ ok = $false; error = "Block '$blkClean' not found in project '$($ctx.project.Name)'." }
    }

    $khp = $false; try { $khp = [bool]$found.KnowHowProtection } catch {}
    $enc = $false; try { $enc = [bool]$found.IsEncrypted } catch {}
    if ($khp -or $enc) {
      return @{
        ok = $false
        failure_category = 'block_protected'
        project_name = [string]$ctx.project.Name
        block_name = [string]$found.Name
        know_how_protection = $khp
        is_encrypted = $enc
        error = "Block '$($found.Name)' is Know-How Protected (KnowHowProtection=$khp) or Encrypted (IsEncrypted=$enc) and cannot be exported via GenerateSource."
      }
    }

    $null = $found.GenerateSource($outFile, 0)
    Stop-HeadlessS7Kafapx
    return @{
      ok = [bool](Test-Path -LiteralPath $outFile)
      project_name = [string]$ctx.project.Name
      block_name = [string]$found.Name
      know_how_protection = $khp
      is_encrypted = $enc
      output_path = $outFile
    }
  }

  if ($cmd -eq 'compile_source') {
    $targetProj = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $targetProj $cmd
    if ($null -ne $guard) { return $guard }
    $ctx = Find-ProjectAndProgram $targetProj
    if ($null -eq $ctx.sources) {
      return @{ ok = $false; error = "Sources container not found for project '$targetProj'." }
    }
    $s7 = Get-S7
    $srcPath = [string]$req.source_path
    $srcName = [string]$req.source_name
    if ([string]::IsNullOrWhiteSpace($srcPath) -or -not (Test-Path -LiteralPath $srcPath)) {
      return @{ ok = $false; failure_category = 'validation_error'; error = "Source file not found: '$srcPath'." }
    }
    if ([string]::IsNullOrWhiteSpace($srcName)) {
      $srcName = [System.IO.Path]::GetFileNameWithoutExtension($srcPath)
    }

    $srcType = Resolve-SourceType $srcPath $req.source_type
    $targetItem = $null
    foreach ($it in $ctx.sources.Next) {
      if ($it.Name -ieq $srcName) { $targetItem = $it; break }
    }
    if ($null -eq $targetItem) {
      try { $targetItem = $ctx.sources.Next.Add($srcName, $srcType, $srcPath) }
      catch {
        try { $targetItem = $ctx.sources.Next.Add($srcName, 65, $srcPath) }
        catch { $targetItem = $ctx.sources.Next.Add($srcName, $script:S7AWL, $srcPath) }
      }
    }
    if ($targetItem.FilePath -and (Test-Path -LiteralPath (Split-Path -Parent $targetItem.FilePath))) {
      $srcFull = [System.IO.Path]::GetFullPath($srcPath)
      $dstFull = [System.IO.Path]::GetFullPath([string]$targetItem.FilePath)
      if ($srcFull -ine $dstFull) {
        Copy-Item -LiteralPath $srcPath -Destination $targetItem.FilePath -Force
      }
    }

    $res = Invoke-SourceCompileWithLog $s7 $targetItem
    return @{
      ok = [bool]$res.ok
      compile_code = [int]$res.compile_code
      errors = [int]$res.errors
      warnings = [int]$res.warnings
      error_lines = @($res.error_lines)
      warning_lines = @($res.warning_lines)
      verb_log = @($res.verb_log)
      compiled_blocks = @($res.compiled_blocks)
      source_type = $srcType
      project_name = [string]$ctx.project.Name
      project_dir = [string]$ctx.project.LogPath
      source_name = [string]$targetItem.Name
      internal_file = [string]$targetItem.FilePath
      error = $res.error
    }
  }

  if ($cmd -eq 'delete_block') {
    $targetProj = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $targetProj $cmd
    if ($null -ne $guard) { return $guard }
    $ctx = Find-ProjectAndProgram $targetProj
    if ($null -eq $ctx.blocks) { return @{ ok = $false; error = "Blocks container not found for project '$targetProj'." } }
    $blkClean = ([string]$req.block_name) -replace '\s+', ''
    foreach ($b in $ctx.blocks.Next) {
      if (($b.Name -replace '\s+', '') -ieq $blkClean) {
        $null = $b.Remove()
        return @{ ok = $true; project_name = [string]$ctx.project.Name; deleted = $blkClean }
      }
    }
    return @{ ok = $false; error = "Block '$blkClean' not found in project '$($ctx.project.Name)'." }
  }

  if ($cmd -eq 'copy_block') {
    $srcProjName = if ($req.source_project) { [string]$req.source_project } else { [string]$req.project_name }
    $guard = Assert-ExplicitProjectName $srcProjName $cmd
    if ($null -ne $guard) { return $guard }
    $dstProjName = if ($req.target_project) { [string]$req.target_project } else { $srcProjName }
    $guardDst = Assert-ExplicitProjectName $dstProjName $cmd
    if ($null -ne $guardDst) { return $guardDst }

    $srcBlkRaw = if ($req.source_block) { [string]$req.source_block } else { [string]$req.block_name }
    $dstBlkRaw = if ($req.target_block) { [string]$req.target_block } else { $srcBlkRaw }
    $srcCtx = Find-ProjectAndProgram $srcProjName
    $dstCtx = Find-ProjectAndProgram $dstProjName
    if ($null -eq $srcCtx.blocks -or $null -eq $dstCtx.blocks) {
      return @{ ok = $false; error = 'Source or target Blocks container not found.' }
    }
    $blkClean = ($srcBlkRaw -replace '\s+', '').ToUpper()
    $dstClean = ($dstBlkRaw -replace '\s+', '').ToUpper()
    $srcObj = $null
    foreach ($b in $srcCtx.blocks.Next) {
      if (($b.Name -replace '\s+', '') -ieq $blkClean) { $srcObj = $b; break }
    }
    if ($null -eq $srcObj) {
      return @{ ok = $false; error = "Block '$blkClean' not found in source project '$($srcCtx.project.Name)'." }
    }

    $khp = $false; try { $khp = [bool]$srcObj.KnowHowProtection } catch {}
    $enc = $false; try { $enc = [bool]$srcObj.IsEncrypted } catch {}
    # Safe non-modal copy via GenerateSource + header rewrite + Compile (avoids SIMATIC Manager overwrite modal hang)
    if ($null -ne $dstCtx.sources -and (-not $khp) -and (-not $enc)) {
      $s7 = Get-S7
      $tmpAwl = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "mcp_copy_$([guid]::NewGuid().ToString('N')).awl")
      try {
        $null = $srcObj.GenerateSource($tmpAwl, 0)
        Stop-HeadlessS7Kafapx
        if (Test-Path -LiteralPath $tmpAwl) {
          $srcText = [System.IO.File]::ReadAllText($tmpAwl, [System.Text.Encoding]::Default)
          if ($dstClean -ne '' -and $dstClean -ine $blkClean) {
            $mDst = [regex]::Match($dstClean, '^(OB|FC|FB|DB|UDT)(\d+)$')
            if ($mDst.Success) {
              $dstKind = $mDst.Groups[1].Value
              $dstNum = $mDst.Groups[2].Value
              $dstSpaced = "$dstKind $dstNum"
              $srcText = [regex]::Replace(
                $srcText,
                '(?im)^(\s*(?:ORGANIZATION_BLOCK|FUNCTION_BLOCK|FUNCTION|DATA_BLOCK|TYPE)\s+)(?:"[^"]+"|(?:OB|FC|FB|DB|UDT)\s*\d+)',
                "`${1}$dstSpaced",
                1
              )
            }
          }
          [System.IO.File]::WriteAllText($tmpAwl, $srcText, [System.Text.Encoding]::Default)
          $tmpSrcName = "MCP_COPY_$dstClean"
          $srcItem = $null
          foreach ($it in $dstCtx.sources.Next) {
            if ($it.Name -ieq $tmpSrcName) { $srcItem = $it; break }
          }
          if ($null -eq $srcItem) {
            try { $srcItem = $dstCtx.sources.Next.Add($tmpSrcName, $script:S7AWL, $tmpAwl) }
            catch { $srcItem = $dstCtx.sources.Next.Add($tmpSrcName, 65, $tmpAwl) }
          }
          if ($srcItem.FilePath -and (Test-Path -LiteralPath (Split-Path -Parent $srcItem.FilePath))) {
            Copy-Item -LiteralPath $tmpAwl -Destination $srcItem.FilePath -Force
          }
          $cRes = Invoke-SourceCompileWithLog $s7 $srcItem
          try { $null = $srcItem.Remove() } catch {}
          if (-not $cRes.ok) {
            return @{
              ok = $false
              method = 'generate_source_and_compile'
              source_block = $blkClean
              target_block = $dstClean
              source_project = [string]$srcCtx.project.Name
              target_project = [string]$dstCtx.project.Name
              errors = $cRes.errors
              error_lines = @($cRes.error_lines)
              error = $cRes.error
            }
          }
          return @{
            ok = $true
            method = 'generate_source_and_compile'
            source_block = $blkClean
            target_block = $dstClean
            source_project = [string]$srcCtx.project.Name
            target_project = [string]$dstCtx.project.Name
            compiled_blocks = @($cRes.compiled_blocks)
          }
        }
      } finally {
        Remove-TempFileQuiet $tmpAwl
      }
    }
    # Fallback when block is protected/encrypted or no Sources container
    $copiedObj = $srcObj.Copy($dstCtx.blocks)
    if ($dstClean -ne '' -and $dstClean -ine $blkClean -and $null -ne $copiedObj) {
      try { $copiedObj.Name = $dstClean } catch {}
    }
    return @{
      ok = $true
      method = 'com_copy'
      source_block = $blkClean
      target_block = $dstClean
      source_project = [string]$srcCtx.project.Name
      target_project = [string]$dstCtx.project.Name
    }
  }

  if ($cmd -eq 'import_station_cfg') {
    $targetProj = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $targetProj $cmd
    if ($null -ne $guard) { return $guard }
    $cfgPath = [string]$req.cfg_path
    $proj = Find-UserProject $targetProj
    if ($null -eq $proj) { return @{ ok = $false; error = "User project '$targetProj' not found." } }
    $st = $proj.Stations.Import($cfgPath)
    $progs = @()
    try { foreach ($prg in $proj.Programs) { $progs += [string]$prg.Name } } catch {}
    return @{
      ok = $true
      project_name = [string]$proj.Name
      station_name = [string]$st.Name
      programs = @($progs)
      cfg_path = $cfgPath
    }
  }

  if ($cmd -eq 'export_station_cfg') {
    $targetProj = [string]$req.project_name
    $stationName = [string]$req.station_name
    $cfgPath = if ($req.cfg_path) { [string]$req.cfg_path } else { [string]$req.output_path }
    if (-not $cfgPath) { return @{ ok = $false; error = 'cfg_path / output_path is required.' } }
    $proj = Find-UserProject $targetProj
    if ($null -eq $proj) { return @{ ok = $false; error = "User project '$targetProj' not found." } }
    $st = $null
    foreach ($cand in $proj.Stations) {
      if ($stationName -eq '' -or $cand.Name -ieq $stationName) { $st = $cand; break }
    }
    if ($null -eq $st) { return @{ ok = $false; error = "Station '$stationName' not found." } }
    $null = $st.Export($cfgPath)
    return @{ ok = [bool](Test-Path -LiteralPath $cfgPath); project_name = [string]$proj.Name; station_name = [string]$st.Name; cfg_path = $cfgPath }
  }

  if ($cmd -eq 'export_symbols') {
    $ctx = Find-ProjectAndProgram ([string]$req.project_name)
    if ($null -eq $ctx.program -or $null -eq $ctx.program.SymbolTable) {
      return @{ ok = $false; error = 'SymbolTable not found in STEP 7 project.' }
    }
    $outFile = [string]$req.output_path
    $null = $ctx.program.SymbolTable.Export($outFile)
    return @{ ok = [bool](Test-Path -LiteralPath $outFile); project_name = [string]$ctx.project.Name; output_path = $outFile }
  }

  if ($cmd -eq 'import_symbols') {
    $targetProj = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $targetProj $cmd
    if ($null -ne $guard) { return $guard }
    $ctx = Find-ProjectAndProgram $targetProj
    if ($null -eq $ctx.program -or $null -eq $ctx.program.SymbolTable) {
      return @{ ok = $false; error = "SymbolTable not found in STEP 7 project '$targetProj'." }
    }
    $inFile = [string]$req.input_path
    if ([string]::IsNullOrWhiteSpace($inFile) -or -not (Test-Path -LiteralPath $inFile)) {
      return @{ ok = $false; failure_category = 'validation_error'; error = "Symbol file not found: '$inFile'." }
    }
    # Verified S7ABATCX.TLB S7SymImportFlags:
    #   0=S7SymImportInsert, 1=S7SymImportOverwriteNameLeading, 2=S7SymImportOverwriteOperandLeading
    $flags = if ($null -ne $req.flags) { [int]$req.flags } else { 1 }
    $s7 = Get-S7
    $verbLog = New-TempVerbLogPath
    $prevLog = ''
    try { $prevLog = [string]$s7.VerbLogFile } catch {}
    $rc = -1
    $impExc = $null
    try {
      try { $s7.VerbLogFile = $verbLog } catch {}
      try {
        $rc = [int]$ctx.program.SymbolTable.Import($inFile, $flags)
      } catch {
        $impExc = $_.Exception.Message
      }
      try { $s7.VerbLogFile = $prevLog } catch {}
      $diag = Parse-VerbLog $verbLog
    } finally {
      try { $s7.VerbLogFile = $prevLog } catch {}
      Remove-TempFileQuiet $verbLog
    }

    $ok = ($null -eq $impExc) -and ($rc -eq 0) -and ($diag.errors -eq 0)
    $errMsg = $null
    if (-not $ok) {
      $parts = @()
      if ($rc -ne 0) { $parts += "IS7SymbolTable.Import returned code $rc." }
      if ($diag.error_lines.Count -gt 0) { $parts += ($diag.error_lines -join ' | ') }
      if ($impExc) { $parts += $impExc }
      if ($parts.Count -eq 0) { $parts += 'Symbol table import failed.' }
      $errMsg = $parts -join ' | '
    }
    return @{
      ok = [bool]$ok
      return_code = $rc
      flags = $flags
      errors = [int]$diag.errors
      warnings = [int]$diag.warnings
      error_lines = @($diag.error_lines)
      verb_log = @($diag.lines)
      project_name = [string]$ctx.project.Name
      error = $errMsg
    }
  }

  if ($cmd -eq 'download_blocks') {
    $targetProj = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $targetProj $cmd
    if ($null -ne $guard) { return $guard }
    $pgpc = Get-PgPcInterface
    $ctx = Find-ProjectAndProgram $targetProj
    if ($null -eq $ctx.program -or $null -eq $ctx.blocks) {
      return @{
        ok = $false
        error = "Program or Blocks container not found for download in project '$targetProj'."
        pgpc_interface = $pgpc
      }
    }
    # Verified S7ABATCX.TLB S7OverwriteFlags enum:
    #   S7OverwriteAsk  = 0 (BLOCKS headless COM with a modal dialog - NEVER use!)
    #   S7OverwriteAll  = 2
    #   S7OverwriteNone = 4
    $mode = if ($null -eq $req.overwrite -or [bool]$req.overwrite) { $script:S7OverwriteAll } else { $script:S7OverwriteNone }
    $targetScope = if ($req.download_target) { ([string]$req.download_target).Trim().ToLower() } else { 'blocks' }
    $reqBlocks = @()
    if ($null -ne $req.blocks) {
      foreach ($rb in $req.blocks) {
        $c = ([string]$rb) -replace '\s+', ''
        if ($c -ne '') { $reqBlocks += $c.ToUpper() }
      }
    }

    $hint = if ($pgpc.is_plcsim) {
      "Windows PG/PC Interface $($pgpc.access_point) is currently set to '$($pgpc.device_name)' (PLCSIM). For a physical PLC, open 'Set PG/PC Interface' and set S7ONLINE to TCP/IP (Auto) or your MPI/PROFIBUS PC Adapter."
    } else {
      "Verify: (1) S7ONLINE PG/PC Interface matches your physical PLC cable/NIC (currently '$($pgpc.device_name)'), (2) Hardware Config station IP/MPI address matches the CPU, (3) CPU keyswitch is in RUN-P or STOP (not RUN-only), and (4) blocks are compiled."
    }

    if ($targetScope -eq 'station') {
      return @{
        ok = $false
        scope = 'station'
        failure_category = 'unsupported_operation'
        error = "STEP 7 COM (S7ABATCX.TLB) IS7Station and IS7Program do not expose a Download() method. Only IS7BlockContainer (Blocks) and IS7Block support Download(S7OverwriteFlags). Use download_target='blocks' to download compiled blocks, or download hardware config from HW Config."
        pgpc_interface = $pgpc
        troubleshooting_hint = $hint
      }
    }

    $s7 = Get-S7
    $verbLog = New-TempVerbLogPath
    $prevLog = ''
    try { $prevLog = [string]$s7.VerbLogFile } catch {}

    try {
      try { $s7.VerbLogFile = $verbLog } catch {}

      if ($reqBlocks.Count -eq 0 -or ($reqBlocks -contains '*') -or ($reqBlocks -contains 'ALL')) {
        $attemptErrors = @()
        try {
          $null = $ctx.blocks.Download($mode)
          try { $s7.VerbLogFile = $prevLog } catch {}
          $diag = Parse-VerbLog $verbLog
          return @{
            ok = $true
            scope = 'all_blocks'
            method = 'blocks.Download'
            project_name = [string]$ctx.project.Name
            program_name = [string]$ctx.program.Name
            overwrite_mode = $mode
            verb_log = @($diag.lines)
            pgpc_interface = $pgpc
          }
        } catch {
          $attemptErrors += "blocks.Download: $($_.Exception.Message)"
        }

        # Fallback: per-block IS7Block.Download($mode) so partial progress & exact failing block are reported
        $dlOk = @()
        $dlFail = @()
        foreach ($b in $ctx.blocks.Next) {
          $bName = [string]$b.Name
          if ($bName -match '^(SFC|SFB)\d+$') { continue }
          try {
            $null = $b.Download($mode)
            $dlOk += $bName
          } catch {
            $dlFail += @{ block = $bName; error = $_.Exception.Message }
          }
        }
        try { $s7.VerbLogFile = $prevLog } catch {}
        $diag = Parse-VerbLog $verbLog
        if ($dlOk.Count -gt 0 -and $dlFail.Count -eq 0) {
          return @{
            ok = $true
            scope = 'all_blocks_iterated'
            method = 'per_block.Download'
            project_name = [string]$ctx.project.Name
            program_name = [string]$ctx.program.Name
            downloaded_blocks = @($dlOk)
            overwrite_mode = $mode
            verb_log = @($diag.lines)
            pgpc_interface = $pgpc
            fallback_notes = @($attemptErrors)
          }
        }
        return @{
          ok = $false
          scope = 'all_blocks_iterated'
          project_name = [string]$ctx.project.Name
          program_name = [string]$ctx.program.Name
          downloaded_blocks = @($dlOk)
          failed_blocks = @($dlFail)
          overwrite_mode = $mode
          verb_log = @($diag.lines)
          error = ($attemptErrors -join ' | ')
          pgpc_interface = $pgpc
          troubleshooting_hint = $hint
        }
      }

      $downloaded = @()
      $missing = @()
      $failed = @()
      foreach ($want in $reqBlocks) {
        $hit = $null
        foreach ($b in $ctx.blocks.Next) {
          if (($b.Name -replace '\s+', '') -ieq $want) { $hit = $b; break }
        }
        if ($null -ne $hit) {
          try {
            $null = $hit.Download($mode)
            $downloaded += [string]$hit.Name
          } catch {
            $failed += @{ block = [string]$hit.Name; error = $_.Exception.Message }
          }
        } else {
          $missing += $want
        }
      }
      try { $s7.VerbLogFile = $prevLog } catch {}
      $diag = Parse-VerbLog $verbLog
      $errParts = @()
      if ($missing.Count -gt 0) { $errParts += "Blocks not found: $($missing -join ', ')" }
      if ($failed.Count -gt 0) {
        $fNames = ($failed | ForEach-Object { "$($_.block): $($_.error)" }) -join '; '
        $errParts += "COM download errors: $fNames"
      }
      return @{
        ok = ($downloaded.Count -gt 0 -and $missing.Count -eq 0 -and $failed.Count -eq 0)
        scope = 'selective_blocks'
        method = 'per_block.Download'
        project_name = [string]$ctx.project.Name
        program_name = [string]$ctx.program.Name
        overwrite_mode = $mode
        downloaded_blocks = @($downloaded)
        missing_blocks = @($missing)
        failed_blocks = @($failed)
        verb_log = @($diag.lines)
        pgpc_interface = $pgpc
        troubleshooting_hint = if ($errParts.Count -gt 0) { $hint } else { $null }
        error = if ($errParts.Count -gt 0) { $errParts -join ' | ' } else { $null }
      }
    } finally {
      try { $s7.VerbLogFile = $prevLog } catch {}
      Remove-TempFileQuiet $verbLog
    }
  }

  if ($cmd -eq 'upload_station') {
    $targetProj = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $targetProj $cmd
    if ($null -ne $guard) { return $guard }
    $proj = Find-UserProject $targetProj
    if ($null -eq $proj) { return @{ ok = $false; error = "User project '$targetProj' not found." } }
    $rack = if ($null -ne $req.rack) { [int]$req.rack } else { 0 }
    $slot = if ($null -ne $req.slot) { [int]$req.slot } else { 2 }
    $addr = if ($req.address) { [string]$req.address } else { '2' }
    $subType = if ($req.subnet_type) { [string]$req.subnet_type } else { 'MPI' }

    $s7 = Get-S7
    $verbLog = New-TempVerbLogPath
    $prevLog = ''
    try { $prevLog = [string]$s7.VerbLogFile } catch {}
    [int]$rc = -1
    $upExc = $null
    try {
      try { $s7.VerbLogFile = $verbLog } catch {}
      try {
        # Verified S7ABATCX.TLB signature: UploadStationEx(RackNo:I4, SlotNo:I4, Addr:BSTR, AddrType:BSTR, RetCode:PTR(I4)) -> VOID
        $null = $proj.UploadStationEx($rack, $slot, $addr, $subType, [ref]$rc)
      } catch {
        $upExc = $_.Exception.Message
      }
      try { $s7.VerbLogFile = $prevLog } catch {}
      $diag = Parse-VerbLog $verbLog
    } finally {
      try { $s7.VerbLogFile = $prevLog } catch {}
      Remove-TempFileQuiet $verbLog
    }

    $ok = ($null -eq $upExc) -and ($rc -eq 0)
    return @{
      ok = [bool]$ok
      return_code = $rc
      project_name = [string]$proj.Name
      rack = $rack
      slot = $slot
      address = $addr
      subnet_type = $subType
      verb_log = @($diag.lines)
      error = if ($ok) { $null } elseif ($upExc) { $upExc } else { "UploadStationEx failed with return code $rc." }
    }
  }

  if ($cmd -eq 'compare_online_offline') {
    $ctx = Find-ProjectAndProgram ([string]$req.project_name)
    if ($null -eq $ctx.blocks) {
      return @{ ok = $false; error = "Blocks container not found for project '$($req.project_name)'." }
    }
    $wantBlock = if ($req.block_name) { (([string]$req.block_name) -replace '\s+', '').ToUpper() } else { '' }
    $targets = @()
    foreach ($b in $ctx.blocks.Next) {
      $bName = [string]$b.Name
      if ($wantBlock -ne '') {
        if (($bName -replace '\s+', '') -ieq $wantBlock) { $targets += $b; break }
      } else {
        if ($bName -match '^(SFC|SFB|SDB)\d*$') { continue }
        $targets += $b
      }
    }
    if ($targets.Count -eq 0) {
      return @{
        ok = $false
        failure_category = 'not_found'
        error = if ($wantBlock) { "Block '$wantBlock' not found in project '$($ctx.project.Name)'." } else { "No user blocks found in project '$($ctx.project.Name)'." }
      }
    }

    $s7 = Get-S7
    $verbLog = New-TempVerbLogPath
    $prevLog = ''
    try { $prevLog = [string]$s7.VerbLogFile } catch {}
    $results = @()
    $anyFailure = $false
    $firstErr = $null
    try {
      try { $s7.VerbLogFile = $verbLog } catch {}
      foreach ($tb in $targets) {
        [int]$rc = -1
        $methodUsed = 'CompareOnlineOfflineEx'
        $bErr = $null
        try {
          $null = $tb.CompareOnlineOfflineEx([ref]$rc)
        } catch {
          try {
            $methodUsed = 'CompareOnlineOffline'
            $null = $tb.CompareOnlineOffline([ref]$rc)
          } catch {
            $bErr = $_.Exception.Message
          }
        }
        if ($bErr) {
          $anyFailure = $true
          if (-not $firstErr) { $firstErr = $bErr }
          $results += @{
            block_name = [string]$tb.Name
            ok = $false
            method = $methodUsed
            return_code = $rc
            identical = $false
            error = $bErr
          }
        } else {
          $results += @{
            block_name = [string]$tb.Name
            ok = $true
            method = $methodUsed
            return_code = $rc
            identical = [bool]($rc -eq 0)
            error = $null
          }
        }
      }
      try { $s7.VerbLogFile = $prevLog } catch {}
      $diag = Parse-VerbLog $verbLog
    } finally {
      try { $s7.VerbLogFile = $prevLog } catch {}
      Remove-TempFileQuiet $verbLog
    }

    $allIdentical = (-not $anyFailure) -and (($results | Where-Object { -not $_.identical }).Count -eq 0)
    return @{
      ok = (-not $anyFailure)
      failure_category = if ($anyFailure) { 'plc_offline_or_unavailable' } else { $null }
      project_name = [string]$ctx.project.Name
      program_name = [string]$ctx.program.Name
      all_identical = [bool]$allIdentical
      results = @($results)
      verb_log = @($diag.lines)
      error = if ($anyFailure) { "Online/offline comparison failed (PLC may be offline or unreachable): $firstErr" } else { $null }
    }
  }

  if ($cmd -eq 'export_program_structure') {
    $ctx = Find-ProjectAndProgram ([string]$req.project_name)
    if ($null -eq $ctx.program) {
      return @{ ok = $false; error = "Program not found in project '$($req.project_name)'." }
    }
    $userPath = if ($req.output_path) { [string]$req.output_path } else { '' }
    $isTemp = [string]::IsNullOrWhiteSpace($userPath)
    $outFile = if ($isTemp) {
      [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "s7_progstruct_$([guid]::NewGuid().ToString('N')).txt")
    } else {
      $userPath
    }
    $dupCalls = if ($null -ne $req.export_duplicate_calls) { [bool]$req.export_duplicate_calls } else { $false }
    $colFlags = if ($null -ne $req.column_flags) { [int]$req.column_flags } else { 0 }
    try {
      $null = $ctx.program.ExportProgramStructure($outFile, $dupCalls, $colFlags)
      if (-not (Test-Path -LiteralPath $outFile)) {
        return @{ ok = $false; error = "ExportProgramStructure did not produce '$outFile'." }
      }
      $text = [System.IO.File]::ReadAllText($outFile, [System.Text.Encoding]::Default)
      $entries = @()
      foreach ($ln in ($text -split "`r?`n")) {
        if ($ln -match '^"([^"]+)"$' -and $Matches[1] -ne 'S7XREF') {
          $entries += $Matches[1]
        }
      }
      return @{
        ok = $true
        project_name = [string]$ctx.project.Name
        program_name = [string]$ctx.program.Name
        output_path = if ($isTemp) { $null } else { $outFile }
        structure_text = $text
        entries = @($entries)
      }
    } finally {
      if ($isTemp) { Remove-TempFileQuiet $outFile }
    }
  }

  if ($cmd -eq 'get_address_priority') {
    $ctx = Find-ProjectAndProgram ([string]$req.project_name)
    if ($null -eq $ctx.blocks) {
      return @{ ok = $false; error = "Blocks container not found for project '$($req.project_name)'." }
    }
    $code = [int]$ctx.blocks.AddressPriority
    return @{
      ok = $true
      project_name = [string]$ctx.project.Name
      program_name = [string]$ctx.program.Name
      address_priority_code = $code
      address_priority = Format-AddressPriority $code
      symbolic_priority = [bool]($code -eq 1 -or $code -eq 3)
    }
  }

  if ($cmd -eq 'set_address_priority') {
    $targetProj = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $targetProj $cmd
    if ($null -ne $guard) { return $guard }
    $ctx = Find-ProjectAndProgram $targetProj
    if ($null -eq $ctx.blocks) {
      return @{ ok = $false; error = "Blocks container not found for project '$targetProj'." }
    }
    $rawPrio = if ($null -ne $req.address_priority) { $req.address_priority } else { $req.priority }
    if ($null -eq $rawPrio -or [string]$rawPrio -eq '') {
      return @{ ok = $false; failure_category = 'validation_error'; error = 'address_priority (0..3 or absolute/symbolic) is required.' }
    }
    $targetCode = -1
    if ($rawPrio -is [int] -or $rawPrio -is [long] -or ([string]$rawPrio -match '^[0-3]$')) {
      $targetCode = [int]$rawPrio
    } else {
      $pUp = ([string]$rawPrio).Trim().ToUpper()
      $targetCode = switch -Regex ($pUp) {
        '^S7ADDRESSPRIORITYABSPRE52$|^ABS_PRE52$|^ABSOLUTE_PRE52$' { 0 }
        '^S7ADDRESSPRIORITYSYMPRE52$|^SYM_PRE52$|^SYMBOLIC_PRE52$' { 1 }
        '^S7ADDRESSPRIORITYABSSINCE52$|^ABS_SINCE52$|^ABSOLUTE_SINCE52$|^ABSOLUTE$|^ABS$' { 2 }
        '^S7ADDRESSPRIORITYSYMSINCE52$|^SYM_SINCE52$|^SYMBOLIC_SINCE52$|^SYMBOLIC$|^SYM$' { 3 }
        default { -1 }
      }
    }
    if ($targetCode -lt 0 -or $targetCode -gt 3) {
      return @{ ok = $false; failure_category = 'validation_error'; error = "Unsupported address_priority '$rawPrio'. Expected 0..3 or 'absolute'/'symbolic'." }
    }
    $prevCode = [int]$ctx.blocks.AddressPriority
    $ctx.blocks.AddressPriority = $targetCode
    $curCode = [int]$ctx.blocks.AddressPriority
    return @{
      ok = ($curCode -eq $targetCode)
      project_name = [string]$ctx.project.Name
      program_name = [string]$ctx.program.Name
      previous_code = $prevCode
      previous_priority = Format-AddressPriority $prevCode
      address_priority_code = $curCode
      address_priority = Format-AddressPriority $curCode
      symbolic_priority = [bool]($curCode -eq 1 -or $curCode -eq 3)
    }
  }

  if ($cmd -eq 'compress_plc_memory' -or $cmd -eq 'compress_memory') {
    $targetProj = [string]$req.project_name
    $guard = Assert-ExplicitProjectName $targetProj $cmd
    if ($null -ne $guard) { return $guard }
    $ctx = Find-ProjectAndProgram $targetProj
    if ($null -eq $ctx.program) {
      return @{ ok = $false; error = "Program not found for project '$targetProj'." }
    }
    $s7 = Get-S7
    $verbLog = New-TempVerbLogPath
    $prevLog = ''
    try { $prevLog = [string]$s7.VerbLogFile } catch {}
    $cExc = $null
    try {
      try { $s7.VerbLogFile = $verbLog } catch {}
      try {
        $null = $ctx.program.Compress()
      } catch {
        $cExc = $_.Exception.Message
      }
      try { $s7.VerbLogFile = $prevLog } catch {}
      $diag = Parse-VerbLog $verbLog
    } finally {
      try { $s7.VerbLogFile = $prevLog } catch {}
      Remove-TempFileQuiet $verbLog
    }
    $ok = ($null -eq $cExc) -and ($diag.errors -eq 0)
    return @{
      ok = [bool]$ok
      project_name = [string]$ctx.project.Name
      program_name = [string]$ctx.program.Name
      verb_log = @($diag.lines)
      error = if ($ok) { $null } elseif ($cExc) { $cExc } else { ($diag.error_lines -join ' | ') }
    }
  }

  if ($cmd -eq 'open_block') {
    $ctx = Find-ProjectAndProgram ([string]$req.project_name)
    if ($null -eq $ctx.blocks) { return @{ ok = $false; error = 'Blocks container not found.' } }
    $blkClean = ([string]$req.block_name) -replace '\s+', ''
    foreach ($b in $ctx.blocks.Next) {
      if (($b.Name -replace '\s+', '') -ieq $blkClean) {
        $b.Edit()
        return @{ ok = $true; project_name = [string]$ctx.project.Name; block_name = [string]$b.Name }
      }
    }
    return @{ ok = $false; error = "Block '$blkClean' not found." }
  }

  # ================= S7-PLCSIM (S7ProSim COM / s7wspsmx.dll) =================

  if ($cmd -eq 'plcsim_connect') {
    $conn = Ensure-PSimConnected $true
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $scanLabel = ''
    try { $scanLabel = Format-PSimScanMode $psim.GetScanMode() } catch {}
    return @{
      ok = $true
      connected = $true
      com_progid = 'S7wspsmx.S7ProSim.1'
      com_architecture = '32-bit'
      cpu_state = $conn.cpu_state
      scan_mode = $scanLabel
    }
  }

  if ($cmd -eq 'plcsim_disconnect') {
    $psim = Get-PSim
    try { $null = $psim.Disconnect() } catch {}
    $script:PSimConnected = $false
    return @{ ok = $true; connected = $false; com_progid = 'S7wspsmx.S7ProSim.1'; com_architecture = '32-bit' }
  }

  if ($cmd -eq 'plcsim_start_simulation') {
    $autoConnect = if ($null -ne $req.auto_connect) { [bool]$req.auto_connect } else { $true }
    $conn = Ensure-PSimConnected $autoConnect
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $prevState = $conn.cpu_state
    $prevScanLabel = ''
    try { $prevScanLabel = Format-PSimScanMode $psim.GetScanMode() } catch {}

    $reqScan = if ($req.scan_mode) { ([string]$req.scan_mode).Trim().ToUpper() } else { '' }
    if ($reqScan -ne '') {
      $modeVal = if ($reqScan -match 'SINGLE') { 0 } else { 1 }
      $null = $psim.SetScanMode($modeVal)
    }

    $reqRunMode = if ($req.run_mode) { ([string]$req.run_mode).Trim().ToUpper() } else { 'RUN_P' }
    if ($reqRunMode -eq 'RUN-P' -or $reqRunMode -eq 'RUNP') { $reqRunMode = 'RUN_P' }
    if ($reqRunMode -ne 'RUN' -and $reqRunMode -ne 'RUN_P') {
      return @{ ok = $false; error = "Unsupported run_mode '$reqRunMode'. Expected 'RUN_P' or 'RUN'." }
    }

    $null = $psim.SetState($reqRunMode)
    $after = Get-PSimStateChecked $psim
    if (-not $after.alive) {
      $script:PSimConnected = $false
      return @{
        ok = $false
        connected = $false
        cpu_state = $after.cpu_state
        failure_category = 'plcsim_unavailable'
        error = "S7-PLCSIM disconnected or returned '$($after.cpu_state)' after SetState('$reqRunMode')."
      }
    }
    $cpuState = $after.cpu_state
    $curScanLabel = ''
    try { $curScanLabel = Format-PSimScanMode $psim.GetScanMode() } catch {}
    $cpuUpper = $cpuState.Trim().ToUpper().Replace('-', '_')
    $verified = ($cpuUpper -eq $reqRunMode) -or ($reqRunMode -eq 'RUN_P' -and $cpuUpper -eq 'RUN')
    return @{
      ok = $true
      action = 'start'
      com_progid = 'S7wspsmx.S7ProSim.1'
      com_architecture = '32-bit'
      connected = [bool]$script:PSimConnected
      previous_state = $prevState
      target_state = $reqRunMode
      cpu_state = $cpuState
      previous_scan_mode = $prevScanLabel
      scan_mode = $curScanLabel
      verified = [bool]$verified
    }
  }

  if ($cmd -eq 'plcsim_stop_simulation') {
    $autoConnect = if ($null -ne $req.auto_connect) { [bool]$req.auto_connect } else { $true }
    $disconnectAfter = if ($null -ne $req.disconnect) { [bool]$req.disconnect } else { $false }
    $conn = Ensure-PSimConnected $autoConnect
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $prevState = $conn.cpu_state
    $prevScanLabel = ''
    try { $prevScanLabel = Format-PSimScanMode $psim.GetScanMode() } catch {}

    $null = $psim.SetState('STOP')
    $after = Get-PSimStateChecked $psim
    if (-not $after.alive) {
      $script:PSimConnected = $false
      return @{
        ok = $false
        connected = $false
        cpu_state = $after.cpu_state
        failure_category = 'plcsim_unavailable'
        error = "S7-PLCSIM returned '$($after.cpu_state)' after SetState('STOP')."
      }
    }
    $cpuState = $after.cpu_state
    $curScanLabel = ''
    try { $curScanLabel = Format-PSimScanMode $psim.GetScanMode() } catch {}
    $verified = ($cpuState.Trim().ToUpper() -eq 'STOP')

    if ($disconnectAfter) {
      try { $null = $psim.Disconnect() } catch {}
      $script:PSimConnected = $false
    }
    return @{
      ok = $true
      action = 'stop'
      com_progid = 'S7wspsmx.S7ProSim.1'
      com_architecture = '32-bit'
      connected = [bool]$script:PSimConnected
      disconnected = [bool]$disconnectAfter
      previous_state = $prevState
      target_state = 'STOP'
      cpu_state = $cpuState
      previous_scan_mode = $prevScanLabel
      scan_mode = $curScanLabel
      verified = [bool]$verified
    }
  }

  if ($cmd -eq 'plcsim_get_state') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $scanLabel = ''
    try { $scanLabel = Format-PSimScanMode $psim.GetScanMode() } catch {}
    return @{
      ok = $true
      connected = $true
      cpu_state = $conn.cpu_state
      scan_mode = $scanLabel
    }
  }

  if ($cmd -eq 'plcsim_set_state') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $st = ([string]$req.state).ToUpper()
    if ($st -eq 'RUN-P' -or $st -eq 'RUNP') { $st = 'RUN_P' }
    $null = $psim.SetState($st)
    $after = Get-PSimStateChecked $psim
    if (-not $after.alive) {
      $script:PSimConnected = $false
      return @{ ok = $false; connected = $false; cpu_state = $after.cpu_state; error = "S7-PLCSIM returned '$($after.cpu_state)' after SetState('$st')." }
    }
    return @{ ok = $true; connected = $true; cpu_state = $after.cpu_state }
  }

  if ($cmd -eq 'plcsim_set_scan_mode') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $rawMode = if ($req.scan_mode) { [string]$req.scan_mode } else { [string]$req.mode }
    $modeVal = if ($rawMode.ToUpper() -match 'SINGLE' -or $rawMode.Trim() -eq '0') { 0 } else { 1 }
    $null = $psim.SetScanMode($modeVal)
    return @{ ok = $true; connected = $true; scan_mode = Format-PSimScanMode $psim.GetScanMode() }
  }

  if ($cmd -eq 'plcsim_step_scan') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $count = if ($null -ne $req.cycles) { [Math]::Max(1, [int]$req.cycles) } else { 1 }
    for ($k = 0; $k -lt $count; $k++) {
      $null = $psim.ExecuteSingleScan()
    }
    $after = Get-PSimStateChecked $psim
    if (-not $after.alive) {
      $script:PSimConnected = $false
      return @{ ok = $false; connected = $false; cpu_state = $after.cpu_state; error = "S7-PLCSIM lost connection during ExecuteSingleScan." }
    }
    return @{ ok = $true; connected = $true; executed_cycles = $count; cpu_state = $after.cpu_state }
  }

  if ($cmd -eq 'plcsim_execute_n_scans') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $rawN = if ($null -ne $req.scans) { $req.scans } elseif ($null -ne $req.cycles) { $req.cycles } elseif ($null -ne $req.count) { $req.count } else { 1 }
    $nScans = [Math]::Max(1, [int]$rawN)
    $null = $psim.ExecuteNScans($nScans)
    $after = Get-PSimStateChecked $psim
    if (-not $after.alive) {
      $script:PSimConnected = $false
      return @{ ok = $false; connected = $false; cpu_state = $after.cpu_state; error = "S7-PLCSIM lost connection during ExecuteNScans($nScans)." }
    }
    $scanLabel = ''
    try { $scanLabel = Format-PSimScanMode $psim.GetScanMode() } catch {}
    return @{
      ok = $true
      connected = $true
      executed_scans = $nScans
      cpu_state = $after.cpu_state
      scan_mode = $scanLabel
    }
  }

  if ($cmd -eq 'plcsim_cold_start' -or $cmd -eq 'plcsim_hot_start' -or $cmd -eq 'plcsim_warm_start') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    # RestartSwitchPositionConstants: WarmStart=0, HotStart=1, ColdStart=2
    $swPos = if ($cmd -eq 'plcsim_warm_start') { 0 } elseif ($cmd -eq 'plcsim_hot_start') { 1 } else { 2 }
    $runMode = if ($req.run_mode) { ([string]$req.run_mode).Trim().ToUpper() } else { 'RUN_P' }
    if ($runMode -eq 'RUN-P' -or $runMode -eq 'RUNP') { $runMode = 'RUN_P' }
    if ($runMode -ne 'RUN' -and $runMode -ne 'RUN_P') {
      return @{ ok = $false; error = "Unsupported run_mode '$runMode'. Expected 'RUN_P' or 'RUN'." }
    }

    $null = $psim.SetState('STOP')
    $null = $psim.SetStartUpSwitch($swPos)
    if ($cmd -eq 'plcsim_hot_start' -and $null -ne $req.with_saved_values) {
      $null = $psim.HotStartWithSavedValues($(if ([bool]$req.with_saved_values) { 1 } else { 0 }))
    }
    $null = $psim.SetState($runMode)

    $after = Get-PSimStateChecked $psim
    if (-not $after.alive) {
      $script:PSimConnected = $false
      return @{ ok = $false; connected = $false; cpu_state = $after.cpu_state; error = "S7-PLCSIM returned '$($after.cpu_state)' after $cmd." }
    }
    $swCur = ''
    try { $swCur = Format-PSimStartupSwitch $psim.GetStartUpSwitch() } catch {}
    return @{
      ok = $true
      connected = $true
      startup_mode = $swCur
      target_state = $runMode
      cpu_state = $after.cpu_state
    }
  }

  if ($cmd -eq 'plcsim_pause' -or $cmd -eq 'plcsim_continue') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $act = if ($cmd -eq 'plcsim_continue') {
      'continue'
    } elseif ($req.resume -eq $true) {
      'continue'
    } elseif ($req.action) {
      ([string]$req.action).Trim().ToLower()
    } else {
      'pause'
    }
    if ($act -eq 'pause') {
      $null = $psim.Pause()
    } elseif ($act -eq 'continue' -or $act -eq 'resume') {
      $null = $psim.Continue()
    } elseif ($act -ne 'status') {
      return @{ ok = $false; failure_category = 'validation_error'; error = "Unsupported pause action '$act'. Expected 'pause', 'continue', 'resume', or 'status'." }
    }
    $pauseState = ''
    try { $pauseState = Format-PSimPauseState $psim.GetPauseState() } catch {}
    $after = Get-PSimStateChecked $psim
    return @{
      ok = [bool]$after.alive
      connected = [bool]$after.alive
      action = $act
      pause_state = $pauseState
      cpu_state = $after.cpu_state
    }
  }

  if ($cmd -eq 'plcsim_save_plc') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $filePath = [string]$req.file_path
    if ([string]::IsNullOrWhiteSpace($filePath)) {
      return @{ ok = $false; failure_category = 'validation_error'; error = 'file_path is required for plcsim_save_plc.' }
    }
    $null = $psim.SavePLC($filePath)
    return @{ ok = [bool](Test-Path -LiteralPath $filePath); file_path = $filePath; cpu_state = $conn.cpu_state }
  }

  if ($cmd -eq 'plcsim_load_plc') {
    $psim = Get-PSim
    $filePath = [string]$req.file_path
    if ([string]::IsNullOrWhiteSpace($filePath)) {
      return @{ ok = $false; failure_category = 'validation_error'; error = 'file_path is required for plcsim_load_plc.' }
    }
    if (-not (Test-Path -LiteralPath $filePath)) {
      return @{ ok = $false; failure_category = 'not_found'; error = "PLC snapshot file not found: '$filePath'." }
    }
    # IS7ProSim uses StartPLCSim(plcFile) — there is no LoadPLC method in s7wspsmx.dll
    $null = $psim.StartPLCSim($filePath)
    Start-Sleep -Milliseconds 300
    try { $null = $psim.Connect(); $script:PSimConnected = $true } catch {}
    $after = Get-PSimStateChecked $psim
    if (-not $after.alive) {
      $script:PSimConnected = $false
      return @{
        ok = $false
        connected = $false
        file_path = $filePath
        cpu_state = $after.cpu_state
        error = "S7-PLCSIM StartPLCSim('$filePath') left simulator in state '$($after.cpu_state)'."
      }
    }
    $scanLabel = ''
    try { $scanLabel = Format-PSimScanMode $psim.GetScanMode() } catch {}
    return @{
      ok = $true
      connected = $true
      method = 'StartPLCSim'
      file_path = $filePath
      cpu_state = $after.cpu_state
      scan_mode = $scanLabel
    }
  }

  if ($cmd -eq 'plcsim_read') {
    $area = ([string]$req.area).ToUpper()
    if ($area -eq 'I') {
      return @{
        ok = $false
        failure_category = 'unsupported_operation'
        error = "IS7ProSim does not provide a ReadInputPoint API for input area 'I'. Read from 'Q', 'M', or 'DB', or mirror input states to marker memory ('M') in your PLC logic."
      }
    }
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $byteIdx = [int]$req.byte_offset
    $bitIdx = [int]$req.bit_offset
    $dbNum = [int]$req.db_number
    $dsize = ([string]$req.data_size).ToUpper()
    if ($dsize -eq 'BOOL') { $dsize = 'BIT' }
    $dtypeConst = switch ($dsize) {
      'BIT'   { 1 }
      'BYTE'  { 2 }
      'WORD'  { 3 }
      'INT'   { 3 }
      default { 4 }
    }
    $v = $null
    if ($area -eq 'Q') {
      $psim.ReadOutputPoint($byteIdx, $bitIdx, $dtypeConst, [ref]$v)
    } elseif ($area -eq 'M') {
      $psim.ReadFlagValue($byteIdx, $bitIdx, $dtypeConst, [ref]$v)
    } elseif ($area -eq 'DB') {
      $psim.ReadDataBlockValue($dbNum, $byteIdx, $bitIdx, $dtypeConst, [ref]$v)
    } else {
      return @{ ok = $false; failure_category = 'validation_error'; error = "Unsupported PLCSIM area '$area'. Supported read areas: Q, M, DB." }
    }
    if ($null -ne $v) {
      if ($dsize -eq 'REAL') {
        $bytes = [System.BitConverter]::GetBytes([int32]$v)
        $v = [Math]::Round([System.BitConverter]::ToSingle($bytes, 0), 6)
      } elseif ($dsize -eq 'WORD') {
        $v = [int]([System.BitConverter]::ToUInt16([System.BitConverter]::GetBytes([int16]$v), 0))
      } elseif ($dsize -eq 'DWORD') {
        $v = [int64]([System.BitConverter]::ToUInt32([System.BitConverter]::GetBytes([int32]$v), 0))
      } elseif ($dsize -eq 'BYTE') {
        $v = [int]([byte]$v)
      } elseif ($dsize -eq 'BIT') {
        $v = [bool]$v
      }
    }
    return @{ ok = $true; value = $v; cpu_state = $conn.cpu_state }
  }

  if ($cmd -eq 'plcsim_write') {
    $area = ([string]$req.area).ToUpper()
    if ($area -notin @('I', 'M', 'DB')) {
      return @{ ok = $false; failure_category = 'unsupported_operation'; error = "PLCSIM S7ProSim cannot write directly to area '$area'. Supported write areas: I, M, DB." }
    }
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $byteIdx = [int]$req.byte_offset
    $bitIdx = [int]$req.bit_offset
    $dbNum = [int]$req.db_number
    $dsize = ([string]$req.data_size).ToUpper()
    if ($dsize -eq 'BOOL') { $dsize = 'BIT' }

    # IS7ProSim Write* methods take [in] VARIANT BY VALUE (never [ref]!)
    if ($dsize -eq 'BIT') {
      $valObj = ConvertTo-PlcBool $req.value
    } elseif ($dsize -eq 'REAL') {
      $fBytes = [System.BitConverter]::GetBytes([single]$req.value)
      $valObj = [System.BitConverter]::ToInt32($fBytes, 0)
    } elseif ($dsize -eq 'BYTE') {
      $valObj = [byte]([int]$req.value)
    } elseif ($dsize -eq 'WORD') {
      $rawW = [int64]$req.value
      if ($rawW -lt 0) {
        $valObj = [int16]$rawW
      } else {
        $valObj = [System.BitConverter]::ToInt16([System.BitConverter]::GetBytes([uint16]$rawW), 0)
      }
    } elseif ($dsize -eq 'INT') {
      $valObj = [int16]$req.value
    } elseif ($dsize -eq 'DWORD') {
      $rawD = [int64]$req.value
      if ($rawD -lt 0) {
        $valObj = [int32]$rawD
      } else {
        $valObj = [System.BitConverter]::ToInt32([System.BitConverter]::GetBytes([uint32]$rawD), 0)
      }
    } else {
      $valObj = [int32]$req.value
    }

    if ($area -eq 'I') {
      $null = $psim.WriteInputPoint($byteIdx, $bitIdx, $valObj)
    } elseif ($area -eq 'M') {
      $null = $psim.WriteFlagValue($byteIdx, $bitIdx, $valObj)
    } elseif ($area -eq 'DB') {
      $null = $psim.WriteDataBlockValue($dbNum, $byteIdx, $bitIdx, $valObj)
    }
    return @{ ok = $true; cpu_state = $conn.cpu_state }
  }

  if ($cmd -eq 'plcsim_write_input_image') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $startIdx = if ($null -ne $req.start_index) { [int]$req.start_index } else { 0 }
    $rawVals = if ($null -ne $req.values) { @($req.values) } elseif ($null -ne $req.data) { @($req.data) } else { @() }
    if ($rawVals.Count -eq 0) {
      return @{ ok = $false; failure_category = 'validation_error'; error = 'Non-empty values/data array is required for plcsim_write_input_image.' }
    }
    $dsize = if ($req.data_size) { ([string]$req.data_size).ToUpper() } elseif ($req.data_type) { ([string]$req.data_type).ToUpper() } else { 'BYTE' }
    if ($dsize -eq 'BYTE') {
      $arr = New-Object 'byte[]' $rawVals.Count
      for ($i = 0; $i -lt $rawVals.Count; $i++) { $arr[$i] = [byte]([int]$rawVals[$i]) }
    } elseif ($dsize -eq 'WORD' -or $dsize -eq 'INT') {
      $arr = New-Object 'int16[]' $rawVals.Count
      for ($i = 0; $i -lt $rawVals.Count; $i++) {
        $rv = [int64]$rawVals[$i]
        $arr[$i] = if ($rv -lt 0) { [int16]$rv } else { [System.BitConverter]::ToInt16([System.BitConverter]::GetBytes([uint16]$rv), 0) }
      }
    } elseif ($dsize -eq 'DWORD' -or $dsize -eq 'DINT') {
      $arr = New-Object 'int32[]' $rawVals.Count
      for ($i = 0; $i -lt $rawVals.Count; $i++) {
        $rv = [int64]$rawVals[$i]
        $arr[$i] = if ($rv -lt 0) { [int32]$rv } else { [System.BitConverter]::ToInt32([System.BitConverter]::GetBytes([uint32]$rv), 0) }
      }
    } else {
      return @{ ok = $false; failure_category = 'validation_error'; error = "Unsupported image data_size '$dsize'. Expected BYTE, WORD, INT, DWORD, or DINT." }
    }
    $null = $psim.WriteInputImage($startIdx, [object]$arr)
    return @{
      ok = $true
      start_index = $startIdx
      count = $rawVals.Count
      data_size = $dsize
      cpu_state = $conn.cpu_state
    }
  }

  if ($cmd -eq 'plcsim_read_output_image') {
    $conn = Ensure-PSimConnected $false
    if (-not $conn.ok) { return $conn }
    $psim = $conn.psim
    $startIdx = if ($null -ne $req.start_index) { [int]$req.start_index } else { 0 }
    $elemCount = if ($null -ne $req.count) { [int]$req.count } elseif ($null -ne $req.elements_to_read) { [int]$req.elements_to_read } else { 1 }
    if ($elemCount -lt 1) {
      return @{ ok = $false; failure_category = 'validation_error'; error = 'count / elements_to_read must be >= 1.' }
    }
    $dsize = if ($req.data_size) { ([string]$req.data_size).ToUpper() } elseif ($req.data_type) { ([string]$req.data_type).ToUpper() } else { 'BYTE' }
    # ImageDataTypeConstants: S7Byte=2, S7Word=3, S7DoubleWord=4
    $imgType = switch ($dsize) {
      'BYTE'  { 2 }
      'WORD'  { 3 }
      'INT'   { 3 }
      'DWORD' { 4 }
      'DINT'  { 4 }
      default { 0 }
    }
    if ($imgType -eq 0) {
      return @{ ok = $false; failure_category = 'validation_error'; error = "Unsupported image data_size '$dsize'. Expected BYTE, WORD, INT, DWORD, or DINT." }
    }
    $outArr = $null
    $psim.ReadOutputImage($startIdx, $elemCount, $imgType, [ref]$outArr)
    $vals = @()
    if ($null -ne $outArr) {
      foreach ($el in $outArr) {
        if ($dsize -eq 'BYTE') {
          $vals += [int]([byte]$el)
        } elseif ($dsize -eq 'WORD') {
          $vals += [int]([System.BitConverter]::ToUInt16([System.BitConverter]::GetBytes([int16]$el), 0))
        } elseif ($dsize -eq 'INT') {
          $vals += [int]([int16]$el)
        } elseif ($dsize -eq 'DWORD') {
          $vals += [int64]([System.BitConverter]::ToUInt32([System.BitConverter]::GetBytes([int32]$el), 0))
        } else {
          $vals += [int]([int32]$el)
        }
      }
    }
    return @{
      ok = $true
      start_index = $startIdx
      count = $vals.Count
      data_size = $dsize
      values = @($vals)
      cpu_state = $conn.cpu_state
    }
  }

  if ($cmd -eq 'plcsim_batch_read') {
    $results = @()
    $allOk = $true
    $okCount = 0
    $failCount = 0
    foreach ($it in @($req.items)) {
      $subReq = [PSCustomObject]@{
        cmd = 'plcsim_read'
        area = $it.area
        byte_offset = $it.byte_offset
        bit_offset = $it.bit_offset
        db_number = $it.db_number
        data_size = $it.data_size
      }
      try {
        $r = Handle-Command $subReq
      } catch {
        $r = @{ ok = $false; value = $null; error = $_.Exception.Message }
      }
      $itemOk = [bool]$r.ok
      if ($itemOk) { $okCount++ } else { $failCount++; $allOk = $false }
      $results += @{
        address = [string]$it.address
        symbol = $it.symbol
        ok = $itemOk
        value = $r.value
        error = $r.error
      }
    }
    return @{
      ok = [bool]$allOk
      ok_count = $okCount
      failed_count = $failCount
      items = @($results)
      error = if (-not $allOk) { "$failCount of $($results.Count) PLCSIM batch read item(s) failed." } else { $null }
    }
  }

  if ($cmd -eq 'plcsim_batch_write') {
    $results = @()
    $allOk = $true
    $okCount = 0
    $failCount = 0
    foreach ($it in @($req.items)) {
      $subReq = [PSCustomObject]@{
        cmd = 'plcsim_write'
        area = $it.area
        byte_offset = $it.byte_offset
        bit_offset = $it.bit_offset
        db_number = $it.db_number
        data_size = $it.data_size
        value = $it.value
      }
      try {
        $r = Handle-Command $subReq
      } catch {
        $r = @{ ok = $false; error = $_.Exception.Message }
      }
      $itemOk = [bool]$r.ok
      if ($itemOk) { $okCount++ } else { $failCount++; $allOk = $false }
      $results += @{
        address = [string]$it.address
        symbol = $it.symbol
        ok = $itemOk
        written_value = $it.value
        error = $r.error
      }
    }
    return @{
      ok = [bool]$allOk
      ok_count = $okCount
      failed_count = $failCount
      items = @($results)
      error = if (-not $allOk) { "$failCount of $($results.Count) PLCSIM batch write item(s) failed." } else { $null }
    }
  }

  return @{ ok = $false; error = "Unknown COM worker command '$cmd'." }
}

[Console]::Out.WriteLine((@{ ok = $true; ready = $true; pid = $PID } | ConvertTo-Json -Compress))
[Console]::Out.Flush()

try {
  while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $trimmed = $line.Trim()
    if (-not $trimmed) { continue }
    try {
      $req = $trimmed | ConvertFrom-Json
      $resp = Handle-Command $req
      if ($resp -is [System.Array]) {
        $dictResp = $resp | Where-Object { $_ -is [hashtable] } | Select-Object -Last 1
        if ($null -ne $dictResp) { $resp = $dictResp }
      }
      $jsonOut = ($resp | ConvertTo-Json -Compress -Depth 8)
      [Console]::Out.WriteLine($jsonOut)
      [Console]::Out.Flush()
      if ($resp -is [hashtable] -and $resp.shutting_down) { break }
    } catch {
      $errOut = (@{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress)
      [Console]::Out.WriteLine($errOut)
      [Console]::Out.Flush()
    }
  }
} finally {
  Cleanup-ComObjects
}
"""


def _is_x86_pe_binary(path: Path) -> bool:
    """Verify a Windows PE executable has Machine == IMAGE_FILE_MACHINE_I386 (0x014C)."""
    try:
        if not path.is_file():
            return False
        with path.open("rb") as fh:
            dos_hdr = fh.read(64)
            if len(dos_hdr) < 64 or dos_hdr[:2] != b"MZ":
                return False
            (pe_offset,) = struct.unpack_from("<I", dos_hdr, 0x3C)
            fh.seek(pe_offset)
            pe_hdr = fh.read(6)
            if len(pe_hdr) < 6 or pe_hdr[:4] != b"PE\x00\x00":
                return False
            (machine,) = struct.unpack_from("<H", pe_hdr, 4)
            return machine == IMAGE_FILE_MACHINE_I386
    except (OSError, struct.error, ValueError):
        return False


def _build_child_env() -> Dict[str, str]:
    """Return a sanitized copy of os.environ with sensitive signing/audit keys removed."""
    return {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in _SCRUBBED_ENV_VARS
    }


class PersistentComWorker:
    """
    Thread-safe persistent 32-bit COM & S7ProSim worker manager.
    Maintains a single child process over stdin/stdout JSON-RPC lines with stderr draining,
    process-tree cleanup, non-idempotent retry protection, timeout enforcement, and telemetry.
    """

    # Strictly 32-bit SysWOW64 PowerShell ONLY (never fall back to 64-bit System32 PowerShell)
    PS32_CANDIDATES = (
        Path(r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe"),
    )
    NON_IDEMPOTENT_COMMANDS = NON_IDEMPOTENT_COMMANDS

    def __init__(
        self,
        native_exe_path: Optional[Path] = None,
        mock_handler: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        prefer_native: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._stderr_ring: Deque[str] = deque(maxlen=200)
        self._stderr_lock = threading.Lock()
        self._temp_script_path: Optional[Path] = None
        self._fallback_ps_worker: Optional["PersistentComWorker"] = None
        self._mock_handler = mock_handler
        self._prefer_native = prefer_native
        self._native_exe = native_exe_path or (Path(__file__).resolve().parents[1] / "native" / "s7_com_bridge.exe")
        self._ps32_exe: Optional[Path] = next((p for p in self.PS32_CANDIDATES if p.is_file()), None)
        self._backend_name: str = "unavailable"
        self._request_count: int = 0
        self._restart_count: int = 0
        atexit.register(self.stop)

    @property
    def backend_name(self) -> str:
        if self._mock_handler is not None:
            return "mock_worker"
        if self._prefer_native and sys.platform == "win32" and _is_x86_pe_binary(self._native_exe):
            return "native_cpp_x86"
        if sys.platform == "win32" and self._ps32_exe is not None:
            return "ps32_persistent_daemon"
        return "unavailable"

    def is_available(self) -> bool:
        return self.backend_name != "unavailable"

    def recent_stderr(self, limit: int = 20) -> List[str]:
        with self._stderr_lock:
            items = list(self._stderr_ring)
        return items[-limit:] if limit > 0 else items

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            alive = self._proc is not None and self._proc.poll() is None
            return {
                "backend": self.backend_name,
                "available": self.is_available(),
                "running": alive or (self._mock_handler is not None),
                "pid": self._proc.pid if alive and self._proc else None,
                "request_count": self._request_count,
                "restart_count": self._restart_count,
                "native_bridge_present": self._native_exe.is_file(),
                "native_bridge_valid_x86": _is_x86_pe_binary(self._native_exe),
                "hybrid_fallback_active": self._fallback_ps_worker is not None,
                "stderr_buffered_lines": len(self._stderr_ring),
            }

    def _start_stderr_drainer(self, proc: subprocess.Popen) -> None:
        stderr_pipe = getattr(proc, "stderr", None)
        if stderr_pipe is None:
            return

        def _drain() -> None:
            while True:
                try:
                    line = stderr_pipe.readline()
                except (OSError, ValueError):
                    break
                if not isinstance(line, str) or line == "":
                    break
                cleaned = line.rstrip("\r\n")
                if cleaned:
                    with self._stderr_lock:
                        self._stderr_ring.append(cleaned)

        t = threading.Thread(target=_drain, name="s7-com-stderr-drain", daemon=True)
        t.start()
        self._stderr_thread = t

    def _start_locked(self) -> Tuple[bool, Optional[str]]:
        if self._proc is not None and self._proc.poll() is None:
            return True, None
        if not self.is_available():
            return False, "32-bit Windows COM host is not available on this platform."

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
        if self._prefer_native and sys.platform == "win32" and _is_x86_pe_binary(self._native_exe):
            cmd = [str(self._native_exe)]
            self._backend_name = "native_cpp_x86"
        else:
            if self._prefer_native and self._native_exe.is_file() and not _is_x86_pe_binary(self._native_exe):
                logger.warning(
                    "Ignoring native COM bridge '%s': not a valid 32-bit x86 (0x014C) PE executable.",
                    self._native_exe,
                )
            assert self._ps32_exe is not None
            # Write daemon script to a temp .ps1 file to avoid Windows 32,767-char CreateProcess limit ([WinError 206])
            fd, tmp_name = tempfile.mkstemp(prefix="s7_com_worker_", suffix=".ps1")
            os.close(fd)
            script_path = Path(tmp_name)
            script_path.write_text(_PERSISTENT_PS32_DAEMON_SCRIPT, encoding="utf-8-sig")
            self._temp_script_path = script_path
            cmd = [
                str(self._ps32_exe),
                "-STA",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ]
            self._backend_name = "ps32_persistent_daemon"

        try:
            with self._stderr_lock:
                self._stderr_ring.clear()
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=_build_child_env(),
                creationflags=creationflags,
            )
            self._start_stderr_drainer(self._proc)
            ready_line = self._readline_with_timeout(self._proc, timeout=12.0)
            if not ready_line:
                tail = " | ".join(self.recent_stderr(5))
                self._kill_locked()
                suffix = f" stderr: {tail}" if tail else ""
                return False, f"Persistent 32-bit COM worker did not send ready banner.{suffix}"
            banner = json.loads(ready_line)
            if not isinstance(banner, dict) or not banner.get("ok"):
                self._kill_locked()
                return False, f"COM worker failed startup: {banner}"
            return True, None
        except Exception as exc:
            self._kill_locked()
            return False, f"Failed to spawn persistent 32-bit COM worker: {exc}"

    @staticmethod
    def _readline_with_timeout(proc: subprocess.Popen, timeout: float) -> Optional[str]:
        result: List[Optional[str]] = [None]

        def _reader() -> None:
            try:
                if proc.stdout:
                    result[0] = proc.stdout.readline()
            except (OSError, ValueError):
                result[0] = None

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            return None
        return result[0]

    def _kill_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
            try:
                if proc.poll() is None:
                    # Terminate full child process tree on Windows so S7kafapx/s7sclapx/s7acmgrx are never orphaned
                    if sys.platform == "win32" and isinstance(proc, _REAL_SUBPROCESS_POPEN) and proc.pid:
                        try:
                            subprocess.run(
                                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=5.0,
                                creationflags=creationflags,
                            )
                        except (OSError, subprocess.SubprocessError) as exc:
                            logger.debug("taskkill for COM worker pid=%s failed: %s", proc.pid, exc)
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=1.5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            try:
                                proc.wait(timeout=1.5)
                            except subprocess.TimeoutExpired:
                                logger.debug("COM worker process did not exit promptly after kill().")
            except OSError as exc:
                logger.debug("Error while terminating COM worker process: %s", exc)
            finally:
                for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError as exc:
                            logger.debug("Error closing COM worker pipe: %s", exc)
        if self._temp_script_path is not None:
            try:
                self._temp_script_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Failed to remove temporary COM worker script '%s': %s", self._temp_script_path, exc)
            finally:
                self._temp_script_path = None

    def stop(self) -> None:
        with self._lock:
            if self._fallback_ps_worker is not None:
                try:
                    self._fallback_ps_worker.stop()
                except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                    logger.debug("Error stopping fallback PS32 COM worker: %s", exc)
                self._fallback_ps_worker = None
            if self._proc is not None and self._proc.poll() is None:
                try:
                    if self._proc.stdin:
                        self._proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                        self._proc.stdin.flush()
                    self._proc.wait(timeout=2.5)
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    logger.debug("Graceful COM worker shutdown signal failed: %s", exc)
            self._kill_locked()

    def close(self) -> None:
        self.stop()

    def call(
        self,
        cmd: str,
        params: Optional[Dict[str, Any]] = None,
        timeout_s: float = 20.0,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"cmd": cmd}
        if params:
            payload.update(params)
        return self.request(payload, timeout=timeout_s)

    def _delegate_to_ps32_fallback(self, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        if self._fallback_ps_worker is None:
            self._fallback_ps_worker = PersistentComWorker(
                native_exe_path=self._native_exe,
                prefer_native=False,
            )
        return self._fallback_ps_worker.request(payload, timeout=timeout)

    def request(self, payload: Dict[str, Any], timeout: float = 20.0) -> Dict[str, Any]:
        """Executes a single serialized command against the persistent 32-bit COM worker."""
        t0 = time.perf_counter()
        with self._lock:
            self._request_count += 1
            if self._mock_handler is not None:
                res = dict(self._mock_handler(payload))
                if res.get("fallback_required") and self._fallback_ps_worker is not None:
                    return self._fallback_ps_worker.request(payload, timeout=timeout)
                res.setdefault("latency_ms", round((time.perf_counter() - t0) * 1000.0, 2))
                return res

            cmd_name = str(payload.get("cmd") or "").strip().lower()
            max_attempts = 1 if cmd_name in self.NON_IDEMPOTENT_COMMANDS else 2

            for attempt in range(max_attempts):
                ok_start, start_err = self._start_locked()
                if not ok_start or self._proc is None or not self._proc.stdin:
                    return {
                        "ok": False,
                        "error": start_err or "32-bit COM worker unavailable.",
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
                try:
                    self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                    self._proc.stdin.flush()
                    line = self._readline_with_timeout(self._proc, timeout=timeout)
                    if line is None:
                        self._kill_locked()
                        self._restart_count += 1
                        return {
                            "ok": False,
                            "timed_out": True,
                            "error": f"32-bit COM command '{payload.get('cmd')}' timed out after {timeout}s.",
                            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        }
                    if not line.strip():
                        tail = " | ".join(self.recent_stderr(5))
                        self._kill_locked()
                        self._restart_count += 1
                        if attempt + 1 < max_attempts:
                            continue
                        suffix = f" stderr: {tail}" if tail else ""
                        return {
                            "ok": False,
                            "error": f"Persistent 32-bit COM worker exited without response.{suffix}",
                            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        }
                    parsed = json.loads(line.strip())
                    if isinstance(parsed, list):
                        dict_items = [item for item in parsed if isinstance(item, dict)]
                        parsed = dict_items[-1] if dict_items else {
                            "ok": False,
                            "error": f"Unexpected list response from 32-bit COM worker: {parsed!r}",
                        }
                    if not isinstance(parsed, dict):
                        parsed = {
                            "ok": False,
                            "error": f"Unexpected non-object JSON response from 32-bit COM worker: {type(parsed).__name__}",
                        }
                    if parsed.get("fallback_required") and self._backend_name == "native_cpp_x86" and self._ps32_exe is not None:
                        return self._delegate_to_ps32_fallback(payload, timeout=timeout)
                    parsed["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
                    return parsed
                except Exception as exc:
                    self._kill_locked()
                    self._restart_count += 1
                    if attempt + 1 < max_attempts:
                        continue
                    return {
                        "ok": False,
                        "error": f"32-bit COM worker communication failed: {exc}",
                        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }

            return {
                "ok": False,
                "error": "Persistent 32-bit COM worker failed after retry.",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
