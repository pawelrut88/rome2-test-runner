# Posted mouse wheel at client pixel X,Y: -N notches, + = up (in battle: zoom in towards the cursor). The real cursor
# is moved there first (the game reads it for wheel zoom). From IA's tests\87_ft\cb\wheel.ps1 (2026-12-07).
# IA 2026-12-07: the wheel zoomed only while the game window had focus (nothing once it lost focus); posted clicks
# still worked then. Not brought to the front here (that would take focus from the user).
#   post_wheel.ps1 -X 960 -Y 540 -N 5
param([int]$X, [int]$Y, [int]$N = 5, [string]$Process = "Rome2", [string]$Title = "Total War: ROME 2")
if (-not ('PWH' -as [type])) { Add-Type @'
using System; using System.Runtime.InteropServices; using System.Threading;
public class PWH { [DllImport("user32.dll")] static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref POINT p);
  public struct POINT { public int X; public int Y; }
  public static void Wheel(IntPtr h, int x, int y, int n) {
    POINT p; p.X = x; p.Y = y; ClientToScreen(h, ref p); SetCursorPos(p.X, p.Y); Thread.Sleep(300);
    IntPtr lp = (IntPtr)((p.Y << 16) | (p.X & 0xFFFF)); int d = n > 0 ? 120 : -120;   // WM_MOUSEWHEEL: screen coordinates
    for (int i = 0; i < Math.Abs(n); i++) { PostMessage(h, 0x20A, (IntPtr)(d << 16), lp); Thread.Sleep(120); } } }
'@ }
$p = Get-Process $Process -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 -and ($Title -eq '*' -or $_.MainWindowTitle -eq $Title) } | Select-Object -First 1
if (-not $p) { throw "no $Process main window" }
[PWH]::Wheel($p.MainWindowHandle, $X, $Y, $N)
