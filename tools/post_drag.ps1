# Posted mouse drag from client X1,Y1 to X2,Y2 in 20 steps, moving the real cursor along. -Button right (default): in a
# battle this places the selected unit along the line (right-to-left turns its front towards the camera). From IA's
# tests\87_ft\cb\rdrag.ps1 (2026-12-07).   post_drag.ps1 -X1 800 -Y1 600 -X2 1000 -Y2 600 [-Button left]
param([int]$X1, [int]$Y1, [int]$X2, [int]$Y2, [ValidateSet("left", "right")][string]$Button = "right",
      [string]$Process = "Rome2", [string]$Title = "Total War: ROME 2")
if (-not ('PDR' -as [type])) { Add-Type @'
using System; using System.Runtime.InteropServices; using System.Threading;
public class PDR { [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref POINT p);
  public struct POINT { public int X; public int Y; }
  static IntPtr L(int x, int y) { return (IntPtr)((y << 16) | (x & 0xFFFF)); }
  static void Cur(IntPtr h, int x, int y) { POINT p; p.X = x; p.Y = y; ClientToScreen(h, ref p); SetCursorPos(p.X, p.Y); }
  public static void Drag(IntPtr h, int x1, int y1, int x2, int y2, bool right) {
    uint down = right ? 0x204u : 0x201u; IntPtr mk = (IntPtr)(right ? 2 : 1);
    Cur(h, x1, y1); PostMessage(h, 0x200, IntPtr.Zero, L(x1, y1)); Thread.Sleep(200);
    PostMessage(h, down, mk, L(x1, y1)); Thread.Sleep(150);
    for (int i = 1; i <= 20; i++) { int x = x1 + (x2 - x1) * i / 20, y = y1 + (y2 - y1) * i / 20;
      Cur(h, x, y); PostMessage(h, 0x200, mk, L(x, y)); Thread.Sleep(40); }
    PostMessage(h, down + 1, IntPtr.Zero, L(x2, y2)); } }
'@ }
$p = Get-Process $Process -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 -and ($Title -eq '*' -or $_.MainWindowTitle -eq $Title) } | Select-Object -First 1
if (-not $p) { throw "no $Process main window" }
[PDR]::Drag($p.MainWindowHandle, $X1, $Y1, $X2, $Y2, $Button -eq "right")
