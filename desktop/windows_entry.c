#define WIN32_LEAN_AND_MEAN
#define _WIN32_WINNT 0x0601
#include <windows.h>
#include <strsafe.h>
#include <string.h>

#define CAP 32768
#define LAYOUT_RESOURCE 201

static wchar_t base[CAP], app[CAP], script[CAP], python[CAP], command[CAP], probe[CAP];

static BOOL join_path(wchar_t *out, const wchar_t *directory, const wchar_t *name) {
    return SUCCEEDED(StringCchPrintfW(out, CAP, L"%s\\%s", directory, name));
}

static BOOL plain_file(const wchar_t *path) {
    DWORD attributes = GetFileAttributesW(path);
    return attributes != INVALID_FILE_ATTRIBUTES && !(attributes & FILE_ATTRIBUTE_DIRECTORY);
}

static BOOL use_layout(DWORD layout) {
    if (layout == 3) {
        if (FAILED(StringCchCopyW(app, CAP, base))) return FALSE;
    } else if (!join_path(app, base, layout == 2 ? L"Darwin" : L"Farol")) {
        return FALSE;
    }
    return join_path(script, app, L"iniciar_darwin.py") && plain_file(script);
}

static DWORD layout_hint(const wchar_t *name, BOOL vbs) {
    char data[16385], *line, *end;
    DWORD count = 0, result = 0;
    HANDLE file;
    if (!join_path(probe, base, name)) return 0;
    file = CreateFileW(probe, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                       NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) return 0;
    if (ReadFile(file, data, (DWORD)(sizeof(data)-1), &count, NULL)) {
        data[count] = '\0';
        if (vbs) {
            line = strstr(data, "\napp = ");
            if (line != NULL) {
                line++;
                end = strchr(line, '\n');
                if (end != NULL) *end = '\0';
                if (strstr(line, "\"Darwin\"") != NULL) result = 2;
                else if (strstr(line, "\"Farol\"") != NULL) result = 1;
                else if (strstr(line, "app = base") != NULL) result = 3;
            }
        } else if (strstr(data, "DARWIN_APP_DIR=%~dp0Darwin") != NULL) {
            result = 2;
        } else if (strstr(data, "FAROL_APP_DIR=%~dp0Farol") != NULL) {
            result = 1;
        }
    }
    CloseHandle(file);
    return result;
}

static int error_message(const wchar_t *message) {
    MessageBoxW(NULL, message, L"Farol", MB_OK | MB_ICONERROR);
    return 1;
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR arguments, int show) {
    DWORD length, layout = 0, hint;
    HRSRC resource;
    HGLOBAL loaded;
    const DWORD *stored;
    wchar_t *separator;
    BOOL launcher = FALSE, welcome, started;
    SECURITY_ATTRIBUTES security = { (DWORD)sizeof(SECURITY_ATTRIBUTES), NULL, TRUE };
    HANDLE null_io;
    STARTUPINFOEXW startup;
    PROCESS_INFORMATION process;
    SIZE_T bytes = 0;
    (void)previous; (void)arguments; (void)show;

    length = GetModuleFileNameW(NULL, base, CAP);
    if (length == 0 || length >= CAP) return error_message(L"No pude localizar la carpeta de Farol.");
    separator = wcsrchr(base, L'\\');
    if (separator == NULL) return error_message(L"No pude localizar la carpeta de Farol.");
    *separator = L'\0';
    resource = FindResourceW(instance, MAKEINTRESOURCEW(LAYOUT_RESOURCE), RT_RCDATA);
    if (resource != NULL && SizeofResource(instance, resource) >= sizeof(DWORD)) {
        loaded = LoadResource(instance, resource);
        stored = loaded == NULL ? NULL : (const DWORD *)LockResource(loaded);
        if (stored != NULL && *stored <= 3) layout = *stored;
    }
    if (layout != 0) {
        if (!use_layout(layout)) return error_message(L"No encuentro los archivos de esta instalaci\x00f3n de Farol. Extrae la actualizaci\x00f3n completa en su carpeta.");
    } else {
        hint = layout_hint(L"INICIAR.vbs", TRUE);
        if (!hint || !use_layout(hint)) hint = layout_hint(L"INICIAR.bat", FALSE);
        if ((!hint || !use_layout(hint)) && !use_layout(3) && !use_layout(1) && !use_layout(2)) {
            return error_message(L"No encuentro los archivos de Farol. Extrae el ZIP completo antes de abrirlo.");
        }
    }
    if (!join_path(python, app, L".venv\\Scripts\\pythonw.exe")) return 1;
    if (!plain_file(python)) {
        length = SearchPathW(NULL, L"pyw.exe", NULL, CAP, python, NULL);
        if (length == 0 || length >= CAP) {
            return error_message(L"Instala Python 3.12 de 64 bits con el launcher de Windows para abrir Farol.");
        }
        launcher = TRUE;
    }
    welcome = join_path(probe, app, L"startup_ui.py") && plain_file(probe);
    if (FAILED(StringCchPrintfW(command, CAP, L"\"%s\"%s \"%s\"%s", python,
               launcher ? L" -3.12" : L"", script, welcome ? L" --welcome" : L""))) return 1;

    // Only the NUL handle is inherited: a terminal used by an old caller must
    // never be kept open by the GUI or its Python redirector.
    null_io = CreateFileW(L"NUL", GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                          &security, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (null_io == INVALID_HANDLE_VALUE) return error_message(L"No pude preparar el inicio de Farol.");
    ZeroMemory(&startup, sizeof(startup));
    ZeroMemory(&process, sizeof(process));
    startup.StartupInfo.cb = (DWORD)sizeof(startup);
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    startup.StartupInfo.hStdInput = null_io;
    startup.StartupInfo.hStdOutput = null_io;
    startup.StartupInfo.hStdError = null_io;
    InitializeProcThreadAttributeList(NULL, 1, 0, &bytes);
    startup.lpAttributeList = (LPPROC_THREAD_ATTRIBUTE_LIST)HeapAlloc(GetProcessHeap(), 0, bytes);
    if (startup.lpAttributeList == NULL ||
        !InitializeProcThreadAttributeList(startup.lpAttributeList, 1, 0, &bytes)) {
        if (startup.lpAttributeList != NULL) HeapFree(GetProcessHeap(), 0, startup.lpAttributeList);
        CloseHandle(null_io);
        return error_message(L"No pude preparar el inicio de Farol.");
    }
    started = UpdateProcThreadAttribute(startup.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                         &null_io, sizeof(null_io), NULL, NULL) &&
              CreateProcessW(python, command, NULL, NULL, TRUE,
                             EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW,
                             NULL, app, &startup.StartupInfo, &process);
    DeleteProcThreadAttributeList(startup.lpAttributeList);
    HeapFree(GetProcessHeap(), 0, startup.lpAttributeList);
    CloseHandle(null_io);
    if (!started) return error_message(L"No pude iniciar Python. Revisa que Python 3.12 y la carpeta de Farol est\x00e9n completos.");
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return 0;
}
