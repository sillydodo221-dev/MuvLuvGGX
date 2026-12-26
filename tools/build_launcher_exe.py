"""Compile native Win64 MuvStudio.exe launcher using system csc.exe (zero console flash)."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "MuvStudio.exe"
DEFAULT_ICON = ROOT / "resource" / "ui" / "app_icon.ico"

CSC_CANDIDATES = (
    Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"),
    Path(r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"),
)

MANIFEST_XML = """<?xml version="1.0" encoding="utf-8"?>
<assembly manifestVersion="1.0" xmlns="urn:schemas-microsoft-com:asm.v1">
  <assemblyIdentity version="0.2.0.0" name="MuvStudio.Launcher"/>
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v2">
    <security>
      <requestedPrivileges xmlns="urn:schemas-microsoft-com:asm.v3">
        <requestedExecutionLevel level="asInvoker" uiAccess="false"/>
      </requestedPrivileges>
    </security>
  </trustInfo>
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1">
    <application>
      <supportedOS Id="{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}"/>
    </application>
  </compatibility>
  <application xmlns="urn:schemas-microsoft-com:asm.v3">
    <windowsSettings>
      <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true/pm</dpiAware>
      <dpiAwareness xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">PerMonitorV2, PerMonitor</dpiAwareness>
    </windowsSettings>
  </application>
</assembly>
"""

CS_SOURCE = r"""
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Windows.Forms;

[assembly: System.Reflection.AssemblyTitle("Muv-Luv Studio")]
[assembly: System.Reflection.AssemblyProduct("Muv-Luv Studio")]
[assembly: System.Reflection.AssemblyDescription("Standalone launcher for Muv-Luv Studio")]
[assembly: System.Reflection.AssemblyVersion("0.2.0.0")]
[assembly: System.Reflection.AssemblyFileVersion("0.2.0.0")]

internal static class Program
{
    private static string QuoteArg(string arg)
    {
        if (string.IsNullOrEmpty(arg)) return "\"\"";
        bool needsQuote = false;
        foreach (char c in arg)
        {
            if (char.IsWhiteSpace(c) || c == '"') { needsQuote = true; break; }
        }
        if (!needsQuote) return arg;
        var sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        foreach (char c in arg)
        {
            if (c == '\\')
            {
                backslashes++;
            }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                if (backslashes > 0) sb.Append('\\', backslashes);
                backslashes = 0;
                sb.Append(c);
            }
        }
        if (backslashes > 0) sb.Append('\\', backslashes * 2);
        sb.Append('"');
        return sb.ToString();
    }

    private static string FindOnPath(string exeName)
    {
        string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
        foreach (string dir in pathEnv.Split(Path.PathSeparator))
        {
            if (string.IsNullOrWhiteSpace(dir)) continue;
            try
            {
                string full = Path.Combine(dir.Trim(), exeName);
                if (File.Exists(full)) return full;
            }
            catch { }
        }
        return null;
    }

    private static bool TryResolvePyLauncher(out string exePath, out string prefixArgs)
    {
        exePath = null;
        prefixArgs = null;
        string pyExe = FindOnPath("py.exe");
        if (pyExe == null) return false;
        try
        {
            var psi = new ProcessStartInfo
            {
                FileName = pyExe,
                Arguments = "-3.12 -c \"import sys;print(sys.executable)\"",
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                CreateNoWindow = true,
            };
            using (var proc = Process.Start(psi))
            {
                if (proc == null) return false;
                string output = proc.StandardOutput.ReadToEnd().Trim();
                proc.WaitForExit(5000);
                if (proc.ExitCode == 0 && output.Length > 0 && File.Exists(output))
                {
                    string dir = Path.GetDirectoryName(output);
                    string pw = dir == null ? null : Path.Combine(dir, "pythonw.exe");
                    if (pw != null && File.Exists(pw))
                    {
                        exePath = pw;
                        prefixArgs = "";
                    }
                    else
                    {
                        exePath = output;
                        prefixArgs = "";
                    }
                    return true;
                }
            }
        }
        catch { }
        return false;
    }

    private static void ResolvePython(string baseDir, out string exePath, out string sourceLabel)
    {
        string localPyw = Path.Combine(baseDir, "python", "pythonw.exe");
        if (File.Exists(localPyw)) { exePath = localPyw; sourceLabel = "bundled_pythonw"; return; }

        string localPy = Path.Combine(baseDir, "python", "python.exe");
        if (File.Exists(localPy)) { exePath = localPy; sourceLabel = "bundled_python"; return; }

        string envPy = Environment.GetEnvironmentVariable("MUV_PYTHON");
        if (!string.IsNullOrWhiteSpace(envPy) && File.Exists(envPy))
        {
            exePath = envPy;
            sourceLabel = "env_MUV_PYTHON";
            return;
        }

        string launcherPy;
        string dummy;
        if (TryResolvePyLauncher(out launcherPy, out dummy))
        {
            exePath = launcherPy;
            sourceLabel = "py_launcher_3.12";
            return;
        }

        string pathPyw = FindOnPath("pythonw.exe");
        if (pathPyw != null) { exePath = pathPyw; sourceLabel = "path_pythonw"; return; }

        string pathPy = FindOnPath("python.exe");
        if (pathPy != null) { exePath = pathPy; sourceLabel = "path_python"; return; }

        exePath = null;
        sourceLabel = "not_found";
    }

    private static string JsonEscape(string s)
    {
        if (s == null) return "";
        return s.Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("\r", "\\r").Replace("\n", "\\n");
    }

    [STAThread]
    private static int Main(string[] args)
    {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');
        string pyExe;
        string pySource;
        ResolvePython(baseDir, out pyExe, out pySource);

        string devCli = Path.Combine(baseDir, "src", "standalone", "cli.py");
        bool isDevMode = File.Exists(devCli);
        string mode = isDevMode ? "dev" : "portable";

        var forwardArgs = new List<string>();
        string probePath = null;
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--probe-json" && i + 1 < args.Length)
            {
                probePath = args[i + 1];
                i++;
                continue;
            }
            forwardArgs.Add(args[i]);
        }

        if (probePath != null)
        {
            string json = "{"
                + "\"base_dir\":\"" + JsonEscape(baseDir) + "\","
                + "\"python_exe\":\"" + JsonEscape(pyExe ?? "") + "\","
                + "\"python_source\":\"" + JsonEscape(pySource) + "\","
                + "\"mode\":\"" + JsonEscape(mode) + "\","
                + "\"has_src\": " + (isDevMode ? "true" : "false")
                + "}";
            File.WriteAllText(probePath, json, new UTF8Encoding(false));
            return pyExe != null ? 0 : 2;
        }

        if (string.IsNullOrEmpty(pyExe))
        {
            MessageBox.Show(
                "未找到可用的 Python 3.12 运行时。\n请保留同目录的 python\\ 文件夹，或设置 MUV_PYTHON 环境变量。",
                "Muv-Luv Studio 启动失败",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return 2;
        }

        var argParts = new List<string>();
        if (isDevMode)
        {
            // Embedded CPython python312._pth ignores PYTHONPATH, so prepend src explicitly via sys.path.
            string srcDir = Path.Combine(baseDir, "src");
            argParts.Add("-c");
            argParts.Add("import sys; sys.path.insert(0, sys.argv[1]); del sys.argv[1]; from standalone.cli import main; raise SystemExit(main(sys.argv[1:]))");
            argParts.Add(srcDir);
        }
        else
        {
            argParts.Add("-I");
            argParts.Add("-m");
            argParts.Add("standalone");
        }
        if (forwardArgs.Count == 0)
        {
            argParts.Add("studio");
        }
        else
        {
            foreach (string a in forwardArgs) argParts.Add(a);
        }

        var sbArgs = new StringBuilder();
        for (int i = 0; i < argParts.Count; i++)
        {
            if (i > 0) sbArgs.Append(' ');
            sbArgs.Append(QuoteArg(argParts[i]));
        }

        var psi = new ProcessStartInfo
        {
            FileName = pyExe,
            Arguments = sbArgs.ToString(),
            WorkingDirectory = baseDir,
            UseShellExecute = false,
            CreateNoWindow = true,
            WindowStyle = ProcessWindowStyle.Hidden,
        };
        psi.EnvironmentVariables["PYTHONUTF8"] = "1";
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";

        try
        {
            using (var proc = Process.Start(psi))
            {
                if (proc == null)
                {
                    MessageBox.Show("无法拉起 Python 进程。", "Muv-Luv Studio 启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                    return 3;
                }
                if (proc.WaitForExit(1500) && proc.ExitCode != 0)
                {
                    MessageBox.Show(
                        "Studio 启动异常退出 (code " + proc.ExitCode + ")。\n请检查同目录 python\\ 环境与 WebView2 运行时是否完整。",
                        "Muv-Luv Studio 启动失败",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error
                    );
                    return proc.ExitCode;
                }
                return 0;
            }
        }
        catch (Exception ex)
        {
            MessageBox.Show("启动失败: " + ex.Message, "Muv-Luv Studio 启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 4;
        }
    }
}
"""


def find_csc() -> Path:
    for candidate in CSC_CANDIDATES:
        if candidate.is_file():
            return candidate
    found = shutil.which("csc")
    if found:
        return Path(found)
    raise FileNotFoundError("csc.exe not found under .NET Framework 4.x")


def build_launcher(out_path: Path = DEFAULT_OUT, icon_path: Path = DEFAULT_ICON) -> Path:
    csc = find_csc()
    out_path = out_path.resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="muv_launcher_") as tmp:
        tmp_dir = Path(tmp)
        cs_file = tmp_dir / "Program.cs"
        manifest_file = tmp_dir / "app.manifest"
        cs_file.write_text(CS_SOURCE, encoding="utf-8-sig")
        manifest_file.write_text(MANIFEST_XML, encoding="utf-8")

        cmd = [
            str(csc),
            "/nologo",
            "/target:winexe",
            "/platform:x64",
            "/optimize+",
            "/langversion:5",
            f"/out:{out_path}",
            f"/win32manifest:{manifest_file}",
            "/r:System.dll",
            "/r:System.Windows.Forms.dll",
        ]
        if icon_path.is_file():
            cmd.append(f"/win32icon:{icon_path.resolve()}")
        cmd.append(str(cs_file))

        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                f"csc.exe failed (code {proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
            )
    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build native Win64 MuvStudio.exe launcher.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output .exe path")
    parser.add_argument("--icon", type=Path, default=DEFAULT_ICON, help="Path to .ico file")
    args = parser.parse_args(argv)
    built = build_launcher(args.out, args.icon)
    print(f"Built launcher: {built} ({built.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
