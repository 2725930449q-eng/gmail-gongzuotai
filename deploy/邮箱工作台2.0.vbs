Option Explicit

Dim fso, shell, root, py, guard, command, exitCode, edge, edgeCommand, logFile, vd, vsub, fallback, title
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

' Title: Mail Workbench 2.0 (Chinese name rendered via ChrW below)
title = ChrW(&H90AE) & ChrW(&H7BB1) & ChrW(&H5DE5) & ChrW(&H4F5C) & ChrW(&H53F0) & "2.0"

' Fallback root built with ChrW (contains non-ASCII segments):
' D:\ + <gongzuo> + \work Buddy\WorkBuddy + <kongjian> + \2026-10-21-17-11-36\outreach-v2
fallback = "D:\" & ChrW(&H5DE5) & ChrW(&H4F5C) & "\work Buddy\WorkBuddy" _
         & ChrW(&H7A7A) & ChrW(&H95F4) & "\2026-10-21-17-11-36\outreach-v2"

root = fso.GetParentFolderName(WScript.ScriptFullName)
guard = root & "\service_guard.py"
If Not fso.FileExists(guard) Then
  root = fallback
  guard = root & "\service_guard.py"
End If
If Not fso.FileExists(guard) Then
  MsgBox "Workbench files not found. Please keep this launcher next to service_guard.py.", 16, title
  WScript.Quit 1
End If

py = shell.ExpandEnvironmentStrings("%USERPROFILE%") & "\.workbuddy\binaries\python\envs\default\Scripts\pythonw.exe"
If Not fso.FileExists(py) Then
  vd = shell.ExpandEnvironmentStrings("%USERPROFILE%") & "\.workbuddy\binaries\python\versions"
  If fso.FolderExists(vd) Then
    For Each vsub In fso.GetFolder(vd).SubFolders
      If fso.FileExists(vsub.Path & "\pythonw.exe") Then py = vsub.Path & "\pythonw.exe"
    Next
  End If
  If Not fso.FileExists(py) Then py = "pythonw.exe"
End If

command = """" & py & """ """ & guard & """ --once"
exitCode = shell.Run(command, 0, True)
If exitCode <> 0 Then
  logFile = root & "\logs\guard.log"
  MsgBox "Workbench services failed to start. Check the guard log for details.", 16, title
  If fso.FileExists(logFile) Then
    shell.Run "notepad.exe """ & logFile & """", 1, False
  End If
  WScript.Quit exitCode
End If

edge = shell.ExpandEnvironmentStrings("%ProgramFiles(x86)%") & "\Microsoft\Edge\Application\msedge.exe"
If Not fso.FileExists(edge) Then
  edge = shell.ExpandEnvironmentStrings("%ProgramFiles%") & "\Microsoft\Edge\Application\msedge.exe"
End If

If fso.FileExists(edge) Then
  edgeCommand = """" & edge & """ --app=http://127.0.0.1:8766 --window-size=1440,900"
  shell.Run edgeCommand, 1, False
Else
  shell.Run "http://127.0.0.1:8766", 1, False
End If
