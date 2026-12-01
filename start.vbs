Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = fso.GetParentFolderName(WScript.ScriptFullName)
' Installs/updates everything (yt-dlp changes often), then starts the server in a minimized window.
sh.Run "cmd /k ""title Video Downloader && python -m pip install -q -U -r requirements.txt && python app.py""", 7, False
