/*
 * Audiobook Maker — desktop launcher.
 *
 * A tiny Windows GUI executable that starts the app:
 *   <project>\kokoro-tts\.venv\Scripts\pythonw.exe  <project>\audiobook_maker.py
 *
 * Paths are resolved relative to THIS exe's own location, so the .exe can live
 * anywhere inside the project folder (or be pinned/shortcut'd to the desktop)
 * as long as the project directory itself stays intact.
 */
#include <windows.h>
#include <shlwapi.h>

int WINAPI WinMain(HINSTANCE hInst, HINSTANCE hPrev, LPSTR cmd, int show) {
    char exeDir[MAX_PATH];
    char python[MAX_PATH];
    char script[MAX_PATH];
    char cmdline[MAX_PATH * 3];

    /* Directory the launcher .exe lives in. */
    GetModuleFileNameA(NULL, exeDir, MAX_PATH);
    PathRemoveFileSpecA(exeDir);

    /* venv python + the app script, relative to the exe. */
    wsprintfA(python, "%s\\kokoro-tts\\.venv\\Scripts\\pythonw.exe", exeDir);
    wsprintfA(script, "%s\\audiobook_maker.py", exeDir);

    if (!PathFileExistsA(python) || !PathFileExistsA(script)) {
        MessageBoxA(NULL,
            "Could not find the app files.\n\n"
            "Keep this launcher inside the 'epub to audiobook' project folder "
            "(next to audiobook_maker.py and the kokoro-tts folder).",
            "Audiobook Maker", MB_ICONERROR | MB_OK);
        return 1;
    }

    wsprintfA(cmdline, "\"%s\" \"%s\"", python, script);

    STARTUPINFOA si = { sizeof(si) };
    PROCESS_INFORMATION pi = { 0 };

    /* Launch detached; the launcher exits immediately. cwd = project dir. */
    if (!CreateProcessA(NULL, cmdline, NULL, NULL, FALSE,
                        CREATE_NO_WINDOW, NULL, exeDir, &si, &pi)) {
        MessageBoxA(NULL, "Failed to start the app.",
                    "Audiobook Maker", MB_ICONERROR | MB_OK);
        return 1;
    }
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return 0;
}
