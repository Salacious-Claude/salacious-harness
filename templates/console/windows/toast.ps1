param([switch]$Register, [string]$Title = 'Salacious Harness', [string]$Body = '')
$ErrorActionPreference = 'Stop'
try {
    $appId = 'HarnessConsole.Console'
    if ($Register) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;
public static class HarnessShortcut {
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")] class ShellLink {}
    [ComImport, Guid("000214F9-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IShellLinkW {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int count, IntPtr data, uint flags);
        void GetIDList(out IntPtr list); void SetIDList(IntPtr list);
        void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int count);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
        void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int count);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string path);
        void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder args, int count);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string args);
        void GetHotkey(out short key); void SetHotkey(short key);
        void GetShowCmd(out int cmd); void SetShowCmd(int cmd);
        void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int count, out int index);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, uint reserved);
        void Resolve(IntPtr window, uint flags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
    }
    [StructLayout(LayoutKind.Sequential, Pack=4)] struct PropertyKey {
        public Guid format; public uint id;
    }
    [StructLayout(LayoutKind.Explicit, Size=24)] struct PropVariant {
        [FieldOffset(0)] public ushort type;
        [FieldOffset(8)] public IntPtr text;
    }
    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyStore {
        void GetCount(out uint count); void GetAt(uint index, out PropertyKey key);
        void GetValue(ref PropertyKey key, out PropVariant value);
        void SetValue(ref PropertyKey key, ref PropVariant value); void Commit();
    }
    public static void Save(string shortcut, string exe, string appId) {
        object link = new ShellLink();
        IntPtr text = IntPtr.Zero;
        try {
            var shell = (IShellLinkW)link;
            shell.SetPath(exe);
            shell.SetWorkingDirectory(System.IO.Path.GetDirectoryName(exe));
            shell.SetDescription("Salacious Harness");
            shell.SetIconLocation(exe, 0);
            var key = new PropertyKey { format = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), id = 5 };
            text = Marshal.StringToCoTaskMemUni(appId);
            var value = new PropVariant { type = 31, text = text };
            var store = (IPropertyStore)link;
            store.SetValue(ref key, ref value); store.Commit();
            ((IPersistFile)link).Save(shortcut, true);
        } finally {
            if (text != IntPtr.Zero) Marshal.FreeCoTaskMem(text);
            Marshal.FinalReleaseComObject(link);
        }
    }
}
'@
        $exe = Join-Path $PSScriptRoot 'HarnessConsole.exe'
        if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'HarnessConsole.exe is absent' }
        $programs = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
        [void][System.IO.Directory]::CreateDirectory($programs)
        Remove-Item -LiteralPath (Join-Path $programs 'Harness Console.lnk') -ErrorAction SilentlyContinue
        [HarnessShortcut]::Save((Join-Path $programs 'Salacious Harness.lnk'), $exe, $appId)
    } else {
        [void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
        [void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
        $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
        $xml.LoadXml(('<toast><visual><binding template="ToastGeneric"><text>{0}</text><text>{1}</text></binding></visual></toast>' -f [System.Security.SecurityElement]::Escape($Title), [System.Security.SecurityElement]::Escape($Body)))
        $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
    }
    exit 0
} catch {
    [Console]::Error.WriteLine(('Salacious Harness toast: ' + $_.Exception.Message) -replace '[\r\n]+', ' ')
    exit 1
}
