# Native smoke test. Requires Windows, WebView2 and Node 22+.
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$listener.Start()
$port = $listener.LocalEndpoint.Port
$listener.Stop()
$oldArgs = $env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS
$oldFolder = $env:WEBVIEW2_USER_DATA_FOLDER
$oldSocket = $env:HARNESS_SMOKE_SOCKET
$env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = "--remote-debugging-port=$port --remote-debugging-address=127.0.0.1"
$env:WEBVIEW2_USER_DATA_FOLDER = Join-Path $env:TEMP "harness-ui-$port"
try {
    $launcher = Start-Process -FilePath $env:ComSpec -WorkingDirectory $root -WindowStyle Hidden -PassThru -ArgumentList '/d /c call "启动 Coding Agent.cmd" < nul'
    $deadline = [DateTime]::UtcNow.AddMinutes(2)
    do {
        try {
            $pages = Invoke-RestMethod "http://127.0.0.1:$port/json/list" -TimeoutSec 2
            $page = $pages | Where-Object url -eq 'https://coding-agent.invalid/index.html' | Select-Object -First 1
        } catch { $page = $null }
        if (-not $page) { Start-Sleep -Milliseconds 300 }
    } until ($page -or [DateTime]::UtcNow -ge $deadline)
    if (-not $page) { throw 'The desktop did not load its bundled console.' }
    $env:HARNESS_SMOKE_SOCKET = $page.webSocketDebuggerUrl
    @'
const socket = new WebSocket(process.env.HARNESS_SMOKE_SOCKET);
const timer = setTimeout(() => process.exit(1), 20000);
async function ready() {
  let reason = 'bridge not ready';
  for (let i=0; i<80; i++) {
    if (typeof window.pywebview?.api?.state === 'function') {
      try {
        const state = await window.pywebview.api.state(-1);
        if (state.settings.total > 0 && document.querySelector('#message') && !document.querySelector('#new').disabled) {
          const list = document.querySelector('#sessions');
          const probe = document.createElement('button');
          probe.className = 'session';
          list.append(probe);
          const style = getComputedStyle(probe);
          const singleLine = style.whiteSpace === 'nowrap' && style.textOverflow === 'ellipsis';
          probe.remove();
          if (!singleLine) throw Error('Single-line session titles did not load.');
          document.querySelector('#rules-open').click();
          for (let attempt=0; attempt<40; attempt++) {
            if (document.querySelector('#rules').open && document.querySelector('#rule-scope').options.length===2) {
              document.querySelector('#rules-cancel').click();
              return true;
            }
            await new Promise(resolve => setTimeout(resolve, 100));
          }
          throw Error('Saved rules dialog did not open through the native bridge.');
        }
        reason = 'composer has not rendered';
      } catch (error) { reason = String(error); }
    }
    await new Promise(resolve => setTimeout(resolve, 150));
  }
  throw Error(reason);
}
function probe() {
  socket.send(JSON.stringify({id:1,method:'Runtime.evaluate',params:{expression:'('+ready.toString()+')()',awaitPromise:true,returnByValue:true}}));
}
socket.onopen = probe;
socket.onmessage = ({data}) => {
  const reply = JSON.parse(data);
  if (reply.id !== 1) return;
  if (reply.error?.code === -32000) { setTimeout(probe, 100); return; }
  clearTimeout(timer);
  if (reply.result?.result?.value !== true) console.error(reply.error || reply.result?.exceptionDetails?.exception?.description || reply.result?.result);
  process.exit(reply.result?.result?.value === true ? 0 : 1);
};
'@ | node -
    if ($LASTEXITCODE -ne 0) { throw 'The console did not connect to the native state bridge.' }
    Write-Output 'Windows launcher, WebView2, desktop state, composer and saved rules ready.'
} finally {
    if ($launcher) {
        $stubs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' AND ParentProcessId=$($launcher.Id)"
        foreach ($stub in $stubs) {
            $children = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' AND ParentProcessId=$($stub.ProcessId)"
            foreach ($item in @($stub) + @($children)) {
                if ($item) {
                    $process = Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue
                    if ($process -and $process.MainWindowHandle) { [void]$process.CloseMainWindow() }
                }
            }
        }
    }
    $env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = $oldArgs
    $env:WEBVIEW2_USER_DATA_FOLDER = $oldFolder
    $env:HARNESS_SMOKE_SOCKET = $oldSocket
}
