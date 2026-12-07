<#
.SYNOPSIS
  Drive the local Vexa meeting bot: send it into a Teams / Meet / Zoom call, follow the
  transcript, stop it, and start or stop the local stack.

.EXAMPLE
  .\vexa.ps1 join "https://teams.microsoft.com/l/meetup-join/..."   # send the bot in
  .\vexa.ps1 transcript -Watch                                        # live transcript of the last meeting
  .\vexa.ps1 transcript -Save                                         # save it as Markdown in .\transcripts
  .\vexa.ps1 stop                                                     # bot leaves the last meeting
  .\vexa.ps1 status                                                   # bots running now
  .\vexa.ps1 recordings                                               # stored audio recordings
  .\vexa.ps1 up | down | open                                         # start / stop the stack, open the web UI
  .\vexa.ps1 watcher                                                  # (re)start the leave-60s-after-everyone-left watcher
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('join', 'status', 'transcript', 'stop', 'recordings', 'up', 'down', 'open', 'watcher')]
    [string]$Command = 'status',

    [Parameter(Position = 1)]
    [string]$MeetingUrl,

    [string]$BotName = $(if ($env:VEXA_BOT_NAME) { $env:VEXA_BOT_NAME } else { 'Atlas Notetaker' }),
    [string]$Language = 'en',
    [string]$Platform,
    [string]$MeetingId,
    [switch]$Watch,
    [switch]$Save
)

$ErrorActionPreference = 'Stop'

$Config = [pscustomobject]@{
    ApiBase       = $(if ($env:VEXA_API_BASE) { $env:VEXA_API_BASE } else { 'http://localhost:18056' })
    UiUrl         = $(if ($env:VEXA_UI_URL) { $env:VEXA_UI_URL } else { 'http://localhost:13000' })
    KeyFile       = Join-Path $PSScriptRoot '.vexa-api-key'
    StateFile     = Join-Path $PSScriptRoot '.last-meeting.json'
    TranscriptDir = Join-Path $PSScriptRoot 'transcripts'
    WslDistro     = 'Ubuntu'
    StackDir      = '~/vexa-012/deploy/compose'
    SttDir        = '~/vexa/deploy/transcription'
    PollSeconds   = 5
}

$AllowedMeetingHosts = @('teams.microsoft.com', 'teams.live.com', 'teams.cloud.microsoft', 'meet.google.com', 'zoom.us')

function Get-ApiKey {
    if (-not (Test-Path $Config.KeyFile)) {
        throw "API key file not found: $($Config.KeyFile). Re-run 'make all' in WSL or mint one with 'make -C deploy/compose provision-token'."
    }
    $key = (Get-Content $Config.KeyFile -Raw).Trim()
    if ($key -notmatch '^vxa_[A-Za-z0-9_-]+$') { throw "The API key in $($Config.KeyFile) does not look like a Vexa key." }
    return $key
}

function Invoke-Vexa {
    param([string]$Method, [string]$Path, [object]$Body)
    $request = @{
        Method  = $Method
        Uri     = "$($Config.ApiBase)$Path"
        Headers = @{ 'X-API-Key' = (Get-ApiKey) }
    }
    if ($null -ne $Body) {
        $request.ContentType = 'application/json'
        $request.Body = ($Body | ConvertTo-Json -Depth 5)
    }
    try {
        return Invoke-RestMethod @request
    } catch {
        $status = $_.Exception.Response.StatusCode.value__
        $detail = $_.ErrorDetails.Message
        if (-not $status) { throw "Cannot reach Vexa at $($Config.ApiBase). Is the stack up? Try: .\vexa.ps1 up" }
        throw "Vexa API $Method $Path failed ($status): $detail"
    }
}

function Assert-MeetingUrl {
    param([string]$Url)
    if ([string]::IsNullOrWhiteSpace($Url)) { throw 'Give the meeting link: .\vexa.ps1 join "<Teams / Meet / Zoom link>"' }
    $uri = $null
    if (-not [Uri]::TryCreate($Url.Trim(), [UriKind]::Absolute, [ref]$uri) -or $uri.Scheme -ne 'https') {
        throw "Not an https link: $Url"
    }
    $hostOk = $AllowedMeetingHosts | Where-Object { $uri.Host -eq $_ -or $uri.Host.EndsWith(".$_") }
    if (-not $hostOk) { throw "Not a Teams, Google Meet or Zoom link: $($uri.Host)" }
    return $uri.AbsoluteUri
}

function Save-LastMeeting {
    param([string]$MeetingPlatform, [string]$NativeId, [string]$Url)
    [pscustomobject]@{ platform = $MeetingPlatform; native_meeting_id = $NativeId; meeting_url = $Url; joined_at = (Get-Date).ToString('s') } |
        ConvertTo-Json | Set-Content -Path $Config.StateFile -Encoding utf8
}

function Get-MeetingRef {
    if ($Platform -and $MeetingId) { return [pscustomobject]@{ platform = $Platform; native_meeting_id = $MeetingId } }
    if (-not (Test-Path $Config.StateFile)) { throw 'No meeting yet. Join one first, or pass -Platform teams -MeetingId <id>.' }
    return Get-Content $Config.StateFile -Raw | ConvertFrom-Json
}

function Find-MeetingField {
    param([object]$Response, [string]$Name)
    foreach ($candidate in @($Response, $Response.meeting, $Response.data)) {
        if ($null -ne $candidate -and $candidate.PSObject.Properties[$Name]) { return $candidate.$Name }
    }
    return $null
}

function Invoke-Join {
    $url = Assert-MeetingUrl $MeetingUrl
    $response = Invoke-Vexa -Method Post -Path '/bots' -Body @{ meeting_url = $url; bot_name = $BotName; language = $Language }
    $meetingPlatform = Find-MeetingField $response 'platform'
    $nativeId = Find-MeetingField $response 'native_meeting_id'
    if (-not $meetingPlatform -or -not $nativeId) { throw "Bot requested, but the reply had no meeting id: $($response | ConvertTo-Json -Compress -Depth 4)" }
    Save-LastMeeting -MeetingPlatform $meetingPlatform -NativeId $nativeId -Url $url
    Write-Output "Bot '$BotName' is on its way to $meetingPlatform meeting $nativeId (status: $(Find-MeetingField $response 'status'))."
    Write-Output 'Admit it from the meeting lobby, then follow along with: .\vexa.ps1 transcript -Watch'
}

function Get-Segments {
    param([object]$Ref)
    $result = Invoke-Vexa -Method Get -Path "/transcripts/$($Ref.platform)/$([Uri]::EscapeDataString($Ref.native_meeting_id))"
    return @($result.segments | Where-Object { $_.text })
}

function Format-Segment {
    param([object]$Segment)
    $start = [double]$Segment.start
    # Live Teams segments carry Unix-epoch seconds; others carry seconds from the meeting start.
    $at = if ($start -gt 1e9) { [DateTimeOffset]::FromUnixTimeMilliseconds([long]($start * 1000)).ToLocalTime().ToString('HH:mm:ss') }
          else { [TimeSpan]::FromSeconds($start).ToString('hh\:mm\:ss') }
    return "[$at] $($Segment.speaker): $($Segment.text.Trim())"
}

function Invoke-Transcript {
    $ref = Get-MeetingRef
    if (-not $Watch) {
        $lines = Get-Segments $ref | Where-Object { $_.completed -ne $false } | ForEach-Object { Format-Segment $_ }
        if ($Save) { Save-Transcript -Ref $ref -Lines $lines } else { $lines }
        return
    }
    Write-Output "Live transcript for $($ref.platform) $($ref.native_meeting_id). Ctrl+C to stop watching (the bot stays)."
    $printed = @{}
    while ($true) {
        foreach ($segment in (Get-Segments $ref | Where-Object { $_.completed -ne $false })) {
            $id = if ($segment.segment_id) { $segment.segment_id } else { "$($segment.start)|$($segment.speaker)" }
            if (-not $printed.ContainsKey($id)) { $printed[$id] = $true; Format-Segment $segment }
        }
        Start-Sleep -Seconds $Config.PollSeconds
    }
}

function Save-Transcript {
    param([object]$Ref, [string[]]$Lines)
    New-Item -ItemType Directory -Force -Path $Config.TranscriptDir | Out-Null
    $safeId = ($Ref.native_meeting_id -replace '[^A-Za-z0-9_-]', '_')
    if ($safeId.Length -gt 60) { $safeId = $safeId.Substring(0, 60) }
    $file = Join-Path $Config.TranscriptDir ("{0}_{1}_{2}.md" -f (Get-Date -Format 'yyyy-MM-dd_HHmm'), $Ref.platform, $safeId)
    $header = @("# Transcript: $($Ref.platform) $($Ref.native_meeting_id)", '', "Saved $(Get-Date -Format 's')", '')
    ($header + ($Lines | ForEach-Object { "- $_" })) | Set-Content -Path $file -Encoding utf8
    Write-Output "Saved $($Lines.Count) lines to $file"
}

function Invoke-Stop {
    $ref = Get-MeetingRef
    $response = Invoke-Vexa -Method Delete -Path "/bots/$($ref.platform)/$([Uri]::EscapeDataString($ref.native_meeting_id))"
    Write-Output "Bot leaving $($ref.platform) $($ref.native_meeting_id): $($response.status)"
}

function Invoke-Status {
    $result = Invoke-Vexa -Method Get -Path '/bots/status'
    if (-not $result.count) { Write-Output 'No bots running.'; return }
    $result.running_bots | Select-Object platform, native_meeting_id, status, bot_name, created_at | Format-Table -AutoSize
}

function Invoke-Recordings {
    $result = Invoke-Vexa -Method Get -Path '/recordings'
    $items = if ($result.recordings) { $result.recordings } else { $result }
    if (-not $items) { Write-Output 'No recordings yet.'; return }
    $items | Select-Object id, meeting_id, status, created_at | Format-Table -AutoSize
}

function Invoke-Wsl {
    param([string]$Script)
    # Ship the script base64-encoded: wsl.exe re-parses quotes, $ and parentheses in plain arguments.
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Script))
    wsl.exe -d $Config.WslDistro -- bash -lc "echo $encoded | base64 -d | bash"
    if ($LASTEXITCODE -ne 0) { throw "WSL command failed (exit $LASTEXITCODE)." }
}

function Get-WatcherPath {
    $drive = $PSScriptRoot.Substring(0, 1).ToLower()
    return "/mnt/$drive" + ($PSScriptRoot.Substring(2) -replace '\\', '/') + '/auto_leave_watcher.py'
}

function Start-AutoLeaveWatcher {
    # Removes a Teams bot ~60 s after everyone else has left (see auto_leave_watcher.py).
    $script = Get-WatcherPath
    # '[a]uto' so pgrep never matches this bash command line itself.
    Invoke-Wsl "pgrep -f '[a]uto_leave_watcher.py' >/dev/null || (setsid nohup python3 '$script' >> ~/vexa-auto-leave.log 2>&1 < /dev/null &) ; sleep 2; pgrep -f '[a]uto_leave_watcher.py' >/dev/null && echo 'auto-leave watcher running (log: ~/vexa-auto-leave.log in WSL)'"
}

function Invoke-Up {
    docker info *> $null
    if ($LASTEXITCODE -ne 0) { throw 'Docker is not running. Start Docker Desktop first.' }
    wsl.exe -d $Config.WslDistro -- docker version *> $null
    if ($LASTEXITCODE -ne 0) {
        throw 'Ubuntu cannot reach Docker Desktop. In Docker Desktop: Settings > Resources > WSL integration > turn Ubuntu off and on > Apply & restart.'
    }
    # dashboard.override.yml turns on the Dashboard (http://localhost:13001) with local direct login.
    $stack = 'docker compose -p vexa-v012 -f docker-compose.yml -f dashboard.override.yml --profile dashboard'
    Invoke-Wsl "cd $($Config.SttDir) && docker compose up -d && cd $($Config.StackDir) && $stack up -d"
    Start-AutoLeaveWatcher
    Write-Output "Vexa is starting. Portal: $($Config.UiUrl)  Dashboard: http://localhost:13001  API: $($Config.ApiBase)"
}

function Invoke-Down {
    $stack = 'docker compose -p vexa-v012 -f docker-compose.yml -f dashboard.override.yml --profile dashboard'
    Invoke-Wsl "pkill -f '[a]uto_leave_watcher.py' || true; cd $($Config.StackDir) && $stack stop && cd $($Config.SttDir) && docker compose stop"
    Write-Output 'Vexa stopped. Data, recordings and transcripts are kept.'
}

switch ($Command) {
    'join'       { Invoke-Join }
    'status'     { Invoke-Status }
    'transcript' { Invoke-Transcript }
    'stop'       { Invoke-Stop }
    'recordings' { Invoke-Recordings }
    'up'         { Invoke-Up }
    'down'       { Invoke-Down }
    'open'       { Start-Process $Config.UiUrl }
    'watcher'    { Start-AutoLeaveWatcher }
}
