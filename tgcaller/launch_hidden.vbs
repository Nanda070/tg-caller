' Starts the call service with no window at all but with real std handles (cmd.exe redirects them to a file).
' Used by the "Calls - on" shortcut:  wscript.exe launch_hidden.vbs "<python.exe>" "<output file>"
' (pythonw gives the service no std handles and ntgcalls' ffmpeg then has no audio; a plain cmd shortcut
' leaves an empty console window on screen even when minimized.)
Set sh = CreateObject("WScript.Shell")
q = Chr(34)
cmd = sh.ExpandEnvironmentStrings("%ComSpec%") & " /c " & q & q & WScript.Arguments(0) & q & _
      " -m tgcaller.serve --resident > " & q & WScript.Arguments(1) & q & " 2>&1" & q
sh.Run cmd, 0, False
