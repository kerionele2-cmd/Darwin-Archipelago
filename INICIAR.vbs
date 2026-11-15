Option Explicit
Dim fs, sh, base, app, python, command
Set fs = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
base = fs.GetParentFolderName(WScript.ScriptFullName)
app = fs.BuildPath(base, "Farol")
If Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = fs.BuildPath(base, "Darwin")
If Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then app = base
If Not fs.FileExists(fs.BuildPath(app, "iniciar_darwin.py")) Then
  MsgBox "No encontre los archivos de Farol. Extrae el ZIP completo.", 16, "Farol"
  WScript.Quit 1
End If
sh.CurrentDirectory = app
python = fs.BuildPath(app, ".venv\Scripts\pythonw.exe")
If fs.FileExists(python) Then
  command = Q(python)
Else
  command = "pyw.exe -3.12"
End If
command = command & " " & Q(fs.BuildPath(app, "iniciar_darwin.py")) & " --welcome"
On Error Resume Next
sh.Run command, 1, False
If Err.Number <> 0 Then
  MsgBox "No se pudo abrir Farol. Instala Python 3.12 de 64 bits con el launcher de Windows e intentalo otra vez.", 16, "Farol"
  WScript.Quit 1
End If
On Error GoTo 0

Function Q(value)
  Q = Chr(34) & value & Chr(34)
End Function
