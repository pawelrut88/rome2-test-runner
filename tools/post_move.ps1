# Mouse move only (no click) inside the Rome 2 window: real cursor to client pixel X,Y (Y -18 = the title bar)
# and two posted WM_MOUSEMOVE. Over a UI component this fires ComponentMouseOn, which lets the bridge run one tick in a
# battle whose timer stands still (paused, or after the end: tested 2026-12-07 with a posted click on the results panel).
#   post_move.ps1 -X 960 -Y 540
param([int]$X, [int]$Y, [string]$Process = "Rome2", [string]$Title = "Total War: ROME 2")
if (-not ('PMV' -as [type])) { Add-Type @'
using System; using System.Runtime.InteropServices; using System.Threading;
public class PMV { [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref POINT p);
  public struct POINT { public int X; public int Y; }
  public static void Move(IntPtr h, int x, int y) {
    POINT p; p.X = x; p.Y = y; ClientToScreen(h, ref p); SetCursorPos(p.X, p.Y); Thread.Sleep(200);
    IntPtr lp = (IntPtr)((y << 16) | (x & 0xFFFF));
    PostMessage(h, 0x200, IntPtr.Zero, lp); Thread.Sleep(150); PostMessage(h, 0x200, IntPtr.Zero, lp); } }
'@ }
$p = Get-Process $Process -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 -and ($Title -eq '*' -or $_.MainWindowTitle -eq $Title) } | Select-Object -First 1
if (-not $p) { throw "no $Process main window" }
[PMV]::Move($p.MainWindowHandle, $X, $Y)
