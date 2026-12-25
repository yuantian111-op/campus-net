' boot-guard.vbs - runs right after logon, hidden, exits after ~5 minutes.
'
' Two jobs:
'   1) run keepalive.ps1 (clears a dead local proxy, re-auths campus portal if needed)
'   2) watch the system proxy registry for 5 minutes; every time it changes, log the
'      new value plus the processes that started in the last 3 minutes, so the app
'      that keeps installing a broken proxy can be identified.
'
' No window, no resident process. Log: ../logs/boot-guard.log

Option Explicit

Dim sh, fso, root, ps1, logPath, cmd, i, lastV, cur
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
ps1 = root & "\keepalive.ps1"
logPath = fso.GetParentFolderName(root) & "\logs\boot-guard.log"
If Not fso.FileExists(ps1) Then WScript.Quit 0

cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File """ & ps1 & """"

Sub LogLine(msg)
  Dim f
  On Error Resume Next
  Set f = fso.OpenTextFile(logPath, 8, True)
  f.WriteLine "[" & Now & "] " & msg
  f.Close
  On Error GoTo 0
End Sub

Function RegVal(nm)
  On Error Resume Next
  RegVal = ""
  RegVal = sh.RegRead("HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings\" & nm)
  On Error GoTo 0
End Function

Function Stamp(d)
  Stamp = Year(d) & Right("0" & Month(d), 2) & Right("0" & Day(d), 2) & _
          Right("0" & Hour(d), 2) & Right("0" & Minute(d), 2) & Right("0" & Second(d), 2)
End Function

Function RecentProcs()
  Dim svc, p, s, cut, t
  s = ""
  On Error Resume Next
  cut = Stamp(DateAdd("n", -3, Now))
  Set svc = GetObject("winmgmts:")
  For Each p In svc.ExecQuery("Select Name, CreationDate from Win32_Process")
    t = CStr(p.CreationDate)
    If Len(t) >= 14 Then
      If Left(t, 14) >= cut Then
        If Len(s) < 400 Then s = s & p.Name & "@" & Mid(t, 9, 2) & ":" & Mid(t, 11, 2) & ":" & Mid(t, 13, 2) & ", "
      End If
    End If
  Next
  On Error GoTo 0
  RecentProcs = s
End Function

' pass 0: immediate check
sh.Run cmd, 0, True

lastV = RegVal("ProxyEnable") & "|" & RegVal("ProxyServer")
LogLine "boot-guard start; proxy=" & lastV

For i = 1 To 150            ' 150 x 2s = 5 minutes
  WScript.Sleep 2000
  cur = RegVal("ProxyEnable") & "|" & RegVal("ProxyServer")
  If cur <> lastV Then
    LogLine "PROXY CHANGED -> " & cur & " ; recent: " & RecentProcs()
    lastV = cur
    sh.Run cmd, 0, True
  ElseIf (i Mod 15) = 0 Then
    sh.Run cmd, 0, True     ' every 30s, normal check
  End If
Next

LogLine "boot-guard done"
WScript.Quit 0
