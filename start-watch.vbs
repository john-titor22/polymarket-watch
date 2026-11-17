' Starts the Polymarket Watch server (http://127.0.0.1:7790) hidden, if it isn't running already.
Set sh = CreateObject("WScript.Shell")
Set http = CreateObject("MSXML2.XMLHTTP")
On Error Resume Next
http.Open "GET", "http://127.0.0.1:7790/api/live", False
http.Send
If Err.Number <> 0 Or http.Status <> 200 Then
    sh.CurrentDirectory = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
    sh.Run "cmd /c python serve.py > data\serve.log 2>&1", 0, False
End If
