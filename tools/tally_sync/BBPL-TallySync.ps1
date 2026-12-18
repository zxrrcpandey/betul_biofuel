<#
BBPL Tally Sync - the program beside TallyPrime.

It asks the ERP for work, posts each message to TallyPrime on this computer as it is, and sends Tally's
answer back. It makes no decision of its own except two: it never writes into a Tally company that is not on
its own list, and it reports "not reached" only when Tally refused the connection (nothing was sent).

Windows PowerShell 5.1 (part of Windows Server 2019) is enough. Nothing else is installed.

  -Install -Erp https://erpbbpl.com -Companies "Company A;Company B" -Port 9000
        saves the settings for this Windows user, asks for the key, and starts the program at each log-on
  -SetKey      asks for the key again (kept encrypted for this Windows user only)
  -Test        checks the ERP key and Tally's port, changes nothing
  -Uninstall   removes the start at log-on (settings and logs stay)
  (nothing)    runs until stopped
#>
[CmdletBinding()]
param(
	[switch]$Install,
	[switch]$SetKey,
	[switch]$Test,
	[switch]$Uninstall,
	[string]$Erp,
	[string]$Companies,
	[int]$Port = 0
)

$ErrorActionPreference = "Stop"
$ProgramVersion = "1.0"
$Home_ = Join-Path $env:LOCALAPPDATA "BBPL-TallySync"
$ConfigPath = Join-Path $Home_ "config.json"
$KeyPath = Join-Path $Home_ "key.dat"
$LogDir = Join-Path $Home_ "logs"
$TaskName = "BBPL Tally Sync ($env:USERNAME)"
$Api = "/api/method/trustbit_ethanol.ts_gate_entry.ts_tally_sync."

[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
[Net.ServicePointManager]::Expect100Continue = $false

# ------------------------------------------------------------------ helpers
function Write-Log([string]$Text) {
	if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir -Force | Out-Null }
	$line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Text
	Add-Content -Path (Join-Path $LogDir ("{0}.log" -f (Get-Date -Format "yyyy-MM-dd"))) -Value $line -Encoding UTF8
	Write-Verbose $line
}

function Remove-OldLogs {
	if (Test-Path $LogDir) {
		Get-ChildItem $LogDir -Filter "*.log" | Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } | Remove-Item -Force
	}
}

function Read-Config {
	if (-not (Test-Path $ConfigPath)) { throw "Not installed for this Windows user. Run with -Install first." }
	return Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
}

function Save-Key {
	$key = Read-Host "API key of the ERP user for this program"
	$secret = Read-Host "API secret" -AsSecureString
	$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
	$plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
	[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
	if (-not $key.Trim() -or -not $plain) { throw "Key and secret are both needed." }
	$both = ConvertTo-SecureString ("{0}:{1}" -f $key.Trim(), $plain) -AsPlainText -Force
	# DPAPI, current Windows user: another Windows user on this computer cannot read it
	ConvertFrom-SecureString $both | Set-Content -Path $KeyPath -Encoding ASCII
	Write-Host "Key saved for Windows user $env:USERNAME."
}

function Get-AuthHeader {
	if (-not (Test-Path $KeyPath)) { throw "No key saved. Run with -SetKey." }
	$secure = (Get-Content $KeyPath -Raw).Trim() | ConvertTo-SecureString  # the file ends with a line break
	$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
	try { return "token " + [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
	finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}

function Invoke-Erp([object]$Config, [string]$Method, [hashtable]$Body, [int]$Seconds = 60) {
	$json = $Body | ConvertTo-Json -Compress -Depth 4
	$bytes = [Text.Encoding]::UTF8.GetBytes($json)
	$reply = Invoke-RestMethod -Uri ($Config.erp + $Api + $Method) -Method Post -Body $bytes `
		-ContentType "application/json; charset=utf-8" -Headers @{ Authorization = (Get-AuthHeader); Accept = "application/json" } `
		-TimeoutSec $Seconds -UseBasicParsing
	return $reply.message
}

function Test-Allowed([object]$Config, [byte[]]$Body) {
	# The message is read as XML (no DTD, no comments, no CDATA). It must name exactly one company on this
	# program's own list; only the fixed "open companies" question may name none.
	# Only plain UTF-8 as the ERP builds it: no byte-order mark, no namespaces, no CDATA.
	if ($Body.Length -lt 1 -or $Body[0] -ne 0x3C) { return $false }
	try { $text = (New-Object Text.UTF8Encoding($false, $true)).GetString($Body) } catch { return $false }
	if ($text.Contains("<![CDATA[") -or $text -match "(?i)xmlns") { return $false }
	$named = [regex]::Matches($text, "(?i)<\s*SVCURRENTCOMPANY\b").Count
	$settings = New-Object Xml.XmlReaderSettings
	$settings.DtdProcessing = [Xml.DtdProcessing]::Prohibit
	$settings.XmlResolver = $null
	try {
		$reader = [Xml.XmlReader]::Create((New-Object IO.StringReader($text)), $settings)
		$doc = New-Object Xml.XmlDocument
		$doc.XmlResolver = $null
		$doc.Load($reader)
	} catch { return $false }
	if ($doc.SelectNodes("//comment() | //processing-instruction()").Count -gt 0) { return $false }
	if ($doc.SelectNodes("//TALLYREQUEST").Count -ne 1) { return $false }
	$kind = $doc.SelectSingleNode("/ENVELOPE/HEADER/TALLYREQUEST")
	if ($null -eq $kind) { return $false }
	$all = $doc.SelectNodes("//SVCURRENTCOMPANY")
	$placed = $doc.SelectNodes("/ENVELOPE/BODY/DESC/STATICVARIABLES/SVCURRENTCOMPANY")
	if ($all.Count -eq 0) {
		if ($named -ne 0) { return $false }
		$id = $doc.SelectSingleNode("/ENVELOPE/HEADER/ID")
		return ($kind.InnerText -eq "Export") -and ($null -ne $id) -and ($id.InnerText -eq "BBPL Open Companies")
	}
	if ($all.Count -ne 1 -or $placed.Count -ne 1 -or $named -ne 1) { return $false }
	if ($kind.InnerText -ne "Export" -and $kind.InnerText -ne "Import") { return $false }
	return $Config.companies -contains $placed[0].InnerText
}

function Send-Tally([object]$Config, [byte[]]$Body, [int]$Seconds) {
	# Returns @{ outcome; status; reply }. Only a refused connection is "not_reached": nothing was sent.
	$request = [Net.HttpWebRequest]::Create("http://127.0.0.1:{0}/" -f $Config.port)
	$request.Method = "POST"
	$request.Proxy = $null
	$request.ContentType = "text/xml; charset=utf-8"
	$request.Timeout = $Seconds * 1000
	$request.ReadWriteTimeout = $Seconds * 1000
	$request.KeepAlive = $false
	try {
		$stream = $request.GetRequestStream()
	} catch [Net.WebException] {
		if ($_.Exception.Status -eq [Net.WebExceptionStatus]::ConnectFailure) { return @{ outcome = "not_reached"; status = 0; reply = [byte[]]@() } }
		return @{ outcome = "unknown"; status = 0; reply = [byte[]]@() }
	}
	try {
		$stream.Write($Body, 0, $Body.Length)
		$stream.Close()
		$response = $request.GetResponse()
	} catch [Net.WebException] {
		$response = $_.Exception.Response
		if ($null -eq $response) { return @{ outcome = "unknown"; status = 0; reply = [byte[]]@() } }
	} catch {
		return @{ outcome = "unknown"; status = 0; reply = [byte[]]@() }
	}
	try {
		$memory = New-Object IO.MemoryStream
		$response.GetResponseStream().CopyTo($memory)
		return @{ outcome = "replied"; status = [int]$response.StatusCode; reply = $memory.ToArray() }
	} catch {
		return @{ outcome = "unknown"; status = 0; reply = [byte[]]@() }
	} finally {
		$response.Close()
	}
}

function Send-Report([object]$Config, [string]$Lease, [string]$Id, [hashtable]$Result, [string]$Note = "") {
	$body = @{
		lease = $Lease; id = $Id; outcome = $Result.outcome; http_status = $Result.status
		reply_b64 = [Convert]::ToBase64String([byte[]]$Result.reply); error = $Note
	}
	for ($try = 1; $try -le 3; $try++) {
		try {
			Invoke-Erp $Config "report_result" $body 120 | Out-Null
			return
		} catch {
			Write-Log ("report {0} failed ({1}), try {2} of 3" -f $Id, $_.Exception.Message, $try)
			Start-Sleep -Seconds (5 * $try)
		}
	}
	# The ERP finds out by itself: the entry goes to Checking and Tally is asked.
}

# ------------------------------------------------------------------- modes
function Do-Install {
	if (-not $Erp -or -not $Erp.StartsWith("https://")) { throw "Give -Erp with https://, for example -Erp https://erpbbpl.com" }
	$list = @($Companies -split ";" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
	if ($list.Count -eq 0) { throw 'Give -Companies, the Tally company names separated by ";"' }
	if ($Port -lt 1 -or $Port -gt 65535) { throw "Give -Port, the port Tally listens on for this Windows user (for example 9000)." }
	New-Item -ItemType Directory -Path $Home_ -Force | Out-Null
	@{ erp = $Erp.TrimEnd("/"); companies = $list; port = $Port } | ConvertTo-Json | Set-Content $ConfigPath -Encoding UTF8
	Save-Key
	# The task runs a copy in this user's own folder, never the file from wherever it was installed.
	$copy = Join-Path $Home_ "BBPL-TallySync.ps1"
	if ($PSCommandPath -ne $copy) { Copy-Item -Path $PSCommandPath -Destination $copy -Force }
	$action = New-ScheduledTaskAction -Execute "powershell.exe" `
		-Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $copy)
	$trigger = New-ScheduledTaskTrigger -AtLogOn -User ("{0}\{1}" -f $env:USERDOMAIN, $env:USERNAME)
	$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
		-RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
	Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
	Write-Host "Installed. It starts at each log-on of $env:USERNAME. Run -Test now."
}

function Do-Test {
	$config = Read-Config
	Write-Host ("ERP:   {0}" -f $config.erp)
	try {
		$who = Invoke-RestMethod -Uri ($config.erp + "/api/method/frappe.auth.get_logged_user") -Headers @{ Authorization = (Get-AuthHeader) } -UseBasicParsing -TimeoutSec 30
		Write-Host ("       key works, ERP user {0}" -f $who.message)
	} catch { Write-Host ("       NOT OK: {0}" -f $_.Exception.Message) }
	Write-Host ("Tally: http://127.0.0.1:{0}/" -f $config.port)
	try {
		$page = Invoke-WebRequest -Uri ("http://127.0.0.1:{0}/" -f $config.port) -UseBasicParsing -TimeoutSec 10
		Write-Host ("       answers: {0}" -f ($page.Content -replace "<[^>]+>", "").Trim())
	} catch { Write-Host ("       NOT OK: {0}  (is TallyPrime open for this Windows user, with this port?)" -f $_.Exception.Message) }
	Write-Host ("Companies it may write into: {0}" -f ($config.companies -join "; "))
}

function Do-Run {
	$config = Read-Config
	New-Item -ItemType Directory -Path $Home_ -Force | Out-Null
	# One copy per Windows user: the second one cannot open the lock file and ends.
	try {
		$lock = [IO.File]::Open((Join-Path $Home_ "running.lock"), "OpenOrCreate", "ReadWrite", "None")
	} catch {
		Write-Log "Another copy is running. This one ends."
		return
	}
	$machine = "{0}\{1}" -f $env:COMPUTERNAME, $env:USERNAME
	$lease = ""
	Write-Log ("started, version {0}, {1}, port {2}" -f $ProgramVersion, $machine, $config.port)
	while ($true) {
		Remove-OldLogs
		$wait = 60
		try {
			$batch = Invoke-Erp $config "next_batch" @{ program_version = $ProgramVersion; machine = $machine; finished_lease = $lease }
			$lease = [string]$batch.lease
			$wait = [int]$batch.wait_seconds
			if ($batch.note) { Write-Log ("ERP: {0}" -f $batch.note) }
			$deadline = (Get-Date).AddSeconds([int]$batch.lease_seconds - 30)
			$down = $false
			foreach ($m in @($batch.messages)) {
				if ($null -eq $m) { continue }
				$body = [Convert]::FromBase64String($m.body_b64)
				$seconds = [int]$m.timeout_seconds
				if ($down) {
					Send-Report $config $lease $m.id @{ outcome = "not_reached"; status = 0; reply = [byte[]]@() }
					continue
				}
				if (-not (Test-Allowed $config $body)) {
					Write-Log ("{0}: company not on this program's list, not sent" -f $m.id)
					Send-Report $config $lease $m.id @{ outcome = "refused_by_pc"; status = 0; reply = [byte[]]@() }
					continue
				}
				if ((Get-Date).AddSeconds($seconds) -gt $deadline) {
					# Too little time left in this round: the rest waits; the ERP asks Tally about them first.
					Write-Log "round time used up, rest left for the ERP to check"
					break
				}
				$result = Send-Tally $config $body $seconds
				Write-Log ("{0}: {1} {2} ({3} bytes)" -f $m.id, $result.outcome, $result.status, $result.reply.Length)
				if ($result.outcome -eq "not_reached") { $down = $true }
				Send-Report $config $lease $m.id $result
			}
		} catch {
			Write-Log ("ERP call failed: {0}" -f $_.Exception.Message)
			$wait = 60
		}
		Start-Sleep -Seconds ([Math]::Max(5, [Math]::Min($wait, 900)))
	}
}

if ($Install) { Do-Install }
elseif ($SetKey) { Save-Key }
elseif ($Test) { Do-Test }
elseif ($Uninstall) { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false; Write-Host "Start at log-on removed." }
else { Do-Run }
