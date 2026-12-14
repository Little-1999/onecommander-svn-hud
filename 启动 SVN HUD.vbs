' Start SvnHud from source (dev / quick try).
' Normal use: run the packaged SvnHud.exe instead.
Option Explicit

Dim fso, sh, here, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

here = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = here

If fso.FileExists(here & "\SvnHud.exe") Then
  sh.Run """" & here & "\SvnHud.exe""", 0, False
Else
  ' Prefer pythonw from PATH, fall back to the py launcher.
  On Error Resume Next
  cmd = "pythonw.exe """ & here & "\svn_hud.py"""
  sh.Run cmd, 0, False
  If Err.Number <> 0 Then
    Err.Clear
    sh.Run "pyw -3 """ & here & "\svn_hud.py""", 0, False
  End If
  On Error GoTo 0
End If
