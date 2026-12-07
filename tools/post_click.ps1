# Click inside the Rome 2 window by posting mouse messages to it (injected mouse input is unreliable in this game).
# Coordinates are client pixels (windowed 1920x1080 at 0,0).   post_click.ps1 -X 35 -Y 575 [-Wait 2] [-Button right] [-Double]
# -Double: down, up, DBLCLK, up (custom battle roster cards add a unit only on a double click; IA 2026-12-07, copied
# from paw-generals tools/dbl_click.ps1)
param([int]$X, [int]$Y, [double]$Wait = 1, [string]$Process = "Rome2", [string]$Title = "Total War: ROME 2",
      [ValidateSet("left", "right")][string]$Button = "left", [switch]$Double)
if (-not ('PCB2' -as [type])) { Add-Type @'
using System; using System.Runtime.InteropServices; using System.Threading;
public class PCB2 { [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  public static void Click(IntPtr h, int x, int y, bool right, bool dbl) { IntPtr lp = (IntPtr)((y << 16) | (x & 0xFFFF));
    uint down = right ? 0x204u : 0x201u; IntPtr mk = (IntPtr)(right ? 2 : 1);
    PostMessage(h, 0x200, IntPtr.Zero, lp); Thread.Sleep(250); PostMessage(h, 0x200, IntPtr.Zero, lp); Thread.Sleep(250);
    if (dbl) {
      PostMessage(h, down, mk, lp); Thread.Sleep(40); PostMessage(h, down + 1, IntPtr.Zero, lp); Thread.Sleep(60);
      PostMessage(h, down + 2, mk, lp); Thread.Sleep(40); PostMessage(h, down + 1, IntPtr.Zero, lp);
    } else {
      PostMessage(h, down, mk, lp); Thread.Sleep(150); PostMessage(h, down + 1, IntPtr.Zero, lp);
    } } }
'@ }
$p = Get-Process $Process -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 -and ($Title -eq '*' -or $_.MainWindowTitle -eq $Title) } | Select-Object -First 1
if (-not $p) { throw "no $Process main window" }
# the real cursor must hover too: campaign list entries ignore posted clicks otherwise. Client -> screen: +8, +31 (windowed at 0,0)
[PCB2]::SetCursorPos($X + 8, $Y + 31) | Out-Null; Start-Sleep -Milliseconds 400
[PCB2]::Click($p.MainWindowHandle, $X, $Y, $Button -eq "right", [bool]$Double)
Start-Sleep -Seconds $Wait
