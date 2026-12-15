-- Windows PowerShell 5.1 helpers for bounded, non-following file operations.
local windows = {}
local startup_trace_path = os.getenv("MCP_REAPER_STARTUP_TRACE")
if startup_trace_path and startup_trace_path ~= "" then
    windows._trace_spawns = {
        capture = 0,
        launch = 0,
        native_launch = 0,
        native_publish = 0,
        native_inventory = 0,
    }
end

local digits = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
local pairs64 = {}
for index = 0, 4095 do
    local high, low = (index >> 6) + 1, (index & 63) + 1
    pairs64[index] = digits:sub(high, high) .. digits:sub(low, low)
end

local function base64(value, yield_step)
    local encoded = {}
    local last = #value - #value % 3
    for i = 1, last, 3 do
        if yield_step and i % 4096 == 1 then yield_step() end
        local a, b, c = value:byte(i, i + 2)
        encoded[#encoded + 1] = pairs64[(a << 4) | (b >> 4)] .. pairs64[((b & 15) << 8) | c]
    end
    local a, b = value:byte(last + 1, last + 2)
    if b then
        encoded[#encoded + 1] = pairs64[(a << 4) | (b >> 4)] .. pairs64[(b & 15) << 8]:sub(1, 1) .. "="
    elseif a then
        encoded[#encoded + 1] = pairs64[a << 4] .. "=="
    end
    return table.concat(encoded)
end

-- Full interpreter path, unquoted for cmd.exe transport. The standard Windows
-- directory has no spaces; command strings quote it for CreateProcess instead.
local executable = (os.getenv("SystemRoot") or "C:\\Windows")
    .. "\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
local options = " -NoProfile -NonInteractive -WindowStyle Hidden"

local constants = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
}

local function rotate(value, bits)
    return ((value >> bits) | (value << (32 - bits))) & 0xffffffff
end

local function sha256(bytes, yield_step)
    local state = {0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19}
    bytes = bytes .. "\128" .. ("\0"):rep((55 - #bytes) % 64) .. string.pack(">I8", #bytes * 8)
    local words = {}
    for offset = 1, #bytes, 64 do
        if yield_step and offset % 512 == 1 then yield_step() end
        for i = 1, 16 do words[i] = string.unpack(">I4", bytes, offset + (i - 1) * 4) end
        for i = 17, 64 do
            local x, y = words[i - 15], words[i - 2]
            local low = rotate(x, 7) ~ rotate(x, 18) ~ (x >> 3)
            local high = rotate(y, 17) ~ rotate(y, 19) ~ (y >> 10)
            words[i] = (words[i - 16] + low + words[i - 7] + high) & 0xffffffff
        end
        local a, b, c, d, e, f, g, h = table.unpack(state)
        for i = 1, 64 do
            local t1 = h + (rotate(e, 6) ~ rotate(e, 11) ~ rotate(e, 25))
                + ((e & f) ~ (~e & g)) + constants[i] + words[i]
            local t2 = (rotate(a, 2) ~ rotate(a, 13) ~ rotate(a, 22)) + ((a & b) ~ (a & c) ~ (b & c))
            a, b, c, d, e, f, g, h = (t1 + t2) & 0xffffffff, a, b, c, (d + t1) & 0xffffffff, e, f, g
        end
        local result = {a, b, c, d, e, f, g, h}
        for i = 1, 8 do state[i] = (state[i] + result[i]) & 0xffffffff end
    end
    return ("%08X%08X%08X%08X%08X%08X%08X%08X"):format(table.unpack(state))
end

function windows.hash_file(script_path)
    local pipe = windows.capture("$stream=[IO.File]::OpenRead(" .. windows.literal(script_path) .. ")\n"
        .. "$hash=[Security.Cryptography.SHA256]::Create()\ntry {\n"
        .. "[Console]::Write([BitConverter]::ToString($hash.ComputeHash($stream)).Replace('-',''))\n"
        .. "} finally { $hash.Dispose(); $stream.Dispose() }")
    if not pipe then return nil end
    local digest
    for line in pipe:lines() do
        local value = line:gsub("%s+", ""):lower()
        if #value == 64 and not value:find("[^0-9a-f]") then digest = value; break end
    end
    local ok = pipe:close()
    return (ok == true or ok == 0) and digest or nil
end

function windows.command(script_path, contents, yield_step)
    -- The script lives in the private spool and is written with a protected
    -- DACL. Do not reparse or hash the multi-megabyte supervisor program in the
    -- REAPER callback; --File executes the published private script directly.
    return executable .. options .. ' -ExecutionPolicy Bypass -File "' .. script_path .. '"'
end

function windows.literal(value)
    return "'" .. tostring(value):gsub("'", "''") .. "'"
end

local capture_counter = 0
local function capture_script_path()
    -- REAPER on Windows is built with MSVC 8.0 static CRT, whose tmpnam()
    -- returns a drive-root path ("\s...") that is unwritable for standard
    -- users. Place the self-deleting script in the user's TEMP directory
    -- instead, using only a unique leaf name.
    local temp = os.getenv("TEMP") or os.getenv("TMP")
    if not temp or temp == "" then
        local local_app = os.getenv("LOCALAPPDATA")
        if local_app and local_app ~= "" then temp = local_app .. "\\Temp" end
    end
    local ok, raw = pcall(os.tmpname)
    if not ok then raw = nil end
    if temp and temp ~= "" then
        temp = temp:gsub("[/\\]+$", "")
        local leaf = (raw and raw:match("([^/\\]+)$") or "tmp"):gsub("[^A-Za-z0-9._-]", "")
        if leaf == "" then leaf = "tmp" end
        capture_counter = capture_counter + 1
        local guid = type(reaper) == "table" and type(reaper.genGuid) == "function"
            and tostring(reaper.genGuid()):gsub("[^0-9A-Fa-f]", ""):lower() or ""
        local suffix = (guid ~= "" and (guid .. "-") or "")
            .. string.format("%x-%d-%s", os.time(), capture_counter, leaf)
        return temp .. "\\mcp-reaper-" .. suffix .. ".ps1"
    end
    if raw then os.remove(raw) end
    return (raw or "mcp-reaper-tmp") .. ".ps1"
end

-- ExecProcess captures output without allocating a console when it waits for
-- the child. Keep the existing pipe interface for metadata readers, including
-- the exit status: output alone must never turn a failed secure operation into
-- success. PowerShell's output is text, just as with the old CRT text pipe.
local function captured_pipe(output, status)
    local cursor, closed = 1, false
    output = output:gsub("\r\n", "\n")
    local pipe = {}
    function pipe:read(format)
        assert(not closed, "attempt to use a closed helper pipe")
        if format == "*a" or format == "a" then
            local value = output:sub(cursor)
            cursor = #output + 1
            return value
        end
        if cursor > #output then return nil end
        if type(format) == "number" then
            local value = output:sub(cursor, cursor + format - 1)
            cursor = cursor + #value
            return value
        end
        assert(format == nil or format == "*l" or format == "l", "unsupported helper read format")
        local boundary = output:find("\n", cursor, true)
        local value = output:sub(cursor, boundary and boundary - 1 or #output)
        cursor = boundary and boundary + 1 or #output + 1
        return value
    end
    function pipe:lines()
        return function() return self:read("*l") end
    end
    function pipe:close()
        closed = true
        if status == 0 then return true, "exit", 0 end
        return nil, "exit", status
    end
    return pipe
end

function windows.capture(script)
    -- A script file avoids the Windows command-line length limit. The script
    -- removes itself after the interpreter has read it.
    if windows._trace_spawns then windows._trace_spawns.capture = windows._trace_spawns.capture + 1 end
    local path = capture_script_path()
    local file, open_err = io.open(path, "wb")
    if not file then
        return nil, "temp script open failed (" .. tostring(path) .. "): " .. tostring(open_err)
    end
    local written, write_err = file:write("\239\187\191$ProgressPreference='SilentlyContinue'\n$ErrorActionPreference='Stop'\n$self=$PSCommandPath\ntry {\n"
        .. script .. "\n} finally { Remove-Item -LiteralPath $self -Force -ErrorAction SilentlyContinue }\n")
    local closed, close_err = file:close()
    if not (written and closed) then
        os.remove(path)
        return nil, "temp script write failed: " .. tostring(write_err or close_err)
    end
    local command = windows.command(path)
    if type(reaper) == "table" and type(reaper.ExecProcess) == "function" then
        local ok, reply = pcall(reaper.ExecProcess, command, 30000)
        os.remove(path)
        if not ok or type(reply) ~= "string" then return nil, "hidden Windows helper failed to start" end
        local status, output = reply:match("^(-?%d+)\r?\n(.*)$")
        if not status then return nil, "hidden Windows helper returned no exit status" end
        return captured_pipe(output, tonumber(status))
    end
    -- Standalone Lua fixtures already run in their caller's console. Native
    -- REAPER always supplies ExecProcess; never retry a failed native launch
    -- through this visible shell transport.
    local pipe, popen_err = io.popen(command .. ' 2>NUL', "r")
    if not pipe then
        os.remove(path)
        return nil, "io.popen failed: " .. tostring(popen_err)
    end
    return pipe
end

-- Paths stay PowerShell data, without a cmd.exe stdin transport in REAPER.
function windows.run(script)
    local pipe = windows.capture("try { $ErrorActionPreference='Stop'; & {\n"
        .. script .. "\n}; exit 0 } catch { exit 1 }")
    if not pipe then return false end
    local ok = pipe:close()
    return ok == true or ok == 0
end

-- ExecProcess(..., -1) allocates a console for a console executable. Launch
-- long-lived supervisors through a short, hidden synchronous helper instead.
-- CREATE_NO_WINDOW and non-inherited handles also prevent the detached child
-- from retaining ExecProcess's output pipe and blocking the REAPER callback.
function windows.launch(command)
    if type(command) ~= "string" or command:sub(1, #executable + #options) ~= executable .. options then
        return nil
    end
    if type(reaper) == "table" and type(reaper.MCPReaper_LaunchHidden) == "function" then
        if windows._trace_spawns then
            windows._trace_spawns.native_launch = windows._trace_spawns.native_launch + 1
        end
        local ok = reaper.MCPReaper_LaunchHidden(executable, command)
        return ok == true and "0\n" or nil
    end
    if windows._trace_spawns then windows._trace_spawns.launch = windows._trace_spawns.launch + 1 end
    local pipe = windows.capture([=[
$ErrorActionPreference='Stop'
Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
public static class McpHiddenProcess {
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
    struct Startup {
        public int cb;
        public string reserved, desktop, title;
        public int x, y, width, height, charsX, charsY, fill, flags;
        public short show, reservedBytes;
        public IntPtr reservedData, input, output, error;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct ProcessInfo { public IntPtr process, thread; public int pid, tid; }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateProcessW(string application, StringBuilder command,
        IntPtr processSecurity, IntPtr threadSecurity, bool inherit, uint flags,
        IntPtr environment, string directory, ref Startup startup, out ProcessInfo process);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    public static void Start(string application, string command) {
        var startup = new Startup();
        startup.cb = Marshal.SizeOf(typeof(Startup));
        ProcessInfo process;
        if (!CreateProcessW(application, new StringBuilder(command), IntPtr.Zero,
            IntPtr.Zero, false, 0x08000000, IntPtr.Zero, null, ref startup, out process))
            throw new Win32Exception();
        CloseHandle(process.thread);
        CloseHandle(process.process);
    }
}
'@
try {
]=] .. "[McpHiddenProcess]::Start(" .. windows.literal(executable) .. ","
        .. windows.literal(command) .. ")\nexit 0\n} catch { exit 1 }")
    if not pipe then return nil end
    local ok = pipe:close()
    return (ok == true or ok == 0) and "0\n" or nil
end

local replace = [=[
Add-Type -Name Atomic -Namespace Mcp -MemberDefinition '
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool MoveFileEx(string from, string to, uint flags);'
if (![Mcp.Atomic]::MoveFileEx($from,$to,1)) { throw 'Replacement failed' }
]=]

function windows.replace_file(from, to)
    return windows.run("$from=" .. windows.literal(from) .. "\n$to=" .. windows.literal(to) .. "\n" .. replace)
end

-- Create a private temporary file with a protected current-user/SYSTEM DACL,
-- write its bytes, flush, and atomically publish it in a single PowerShell
-- invocation so degraded-mode heartbeats do not spawn two processes per write.
function windows.private_publish(from, to, bytes)
    if type(reaper) == "table" and type(reaper.MCPReaper_PrivatePublish) == "function"
        and type(bytes) == "string" and not bytes:find("\0", 1, true) then
        if windows._trace_spawns then
            windows._trace_spawns.native_publish = windows._trace_spawns.native_publish + 1
        end
        local ok = reaper.MCPReaper_PrivatePublish(from, to, bytes)
        return ok == true
    end
    return windows.run("$from=" .. windows.literal(from) .. "\n$to=" .. windows.literal(to) .. "\n"
        .. "$bytes=[Convert]::FromBase64String('" .. base64(bytes) .. "')\n" .. [=[
$ErrorActionPreference='Stop'
$user=[Security.Principal.WindowsIdentity]::GetCurrent().User
$acl=New-Object System.Security.AccessControl.FileSecurity
$acl.SetOwner($user)
$acl.SetAccessRuleProtection($true,$false)
foreach ($sid in @($user,(New-Object Security.Principal.SecurityIdentifier('S-1-5-18')))) {
  $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid,'FullControl','Allow')))
}
if ([IO.File]::Exists($from)) { [IO.File]::Delete($from) }
$file=New-Object IO.FileStream($from,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None,4096,[IO.FileOptions]::None,$acl)
try {
  if ($bytes.Length -gt 0) { $file.Write($bytes,0,$bytes.Length) }
  $file.Flush($true)
} finally { $file.Dispose() }
try {
  if (![IO.File]::Exists($to)) {
    [IO.File]::Move($from,$to)
  } else {
]=] .. replace .. [=[
  }
} catch {
  if ([IO.File]::Exists($from)) { [IO.File]::Delete($from) }
  throw
}
]=])
end

function windows.publish_file(from, to, bytes)
    return windows.run("$from=" .. windows.literal(from) .. "\n$to=" .. windows.literal(to) .. "\n"
        .. "$content=[Convert]::FromBase64String('" .. base64(bytes) .. "')\n"
        .. windows.files .. [=[
$files = New-Object McpWindowsFiles
try {
    $files.Publish([IO.Path]::GetDirectoryName($to), [IO.Path]::GetFileName($from),
        [IO.Path]::GetFileName($to), $content, $true)
} finally { $files.Dispose() }
]=])
end

windows.files = [==[
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using Microsoft.Win32.SafeHandles;

public sealed class McpWindowsFiles : IDisposable {
    const uint Read = 0x80000000, ReadIdentity = 0x20080, ShareRead = 1, ShareWrite = 2;
    const uint ListDirectory = 0x1, DeleteAccess = 0x10000, WriteAccess = 0x40000000;
    const uint Attributes = 0x02200000; // BACKUP_SEMANTICS | OPEN_REPARSE_POINT
    static readonly SecurityIdentifier User = WindowsIdentity.GetCurrent().User;
    static readonly SecurityIdentifier SystemUser = new SecurityIdentifier("S-1-5-18");
    static readonly SecurityIdentifier Admin = new SecurityIdentifier("S-1-5-32-544");
    static readonly SecurityIdentifier OwnerRights = new SecurityIdentifier("S-1-3-4");
    readonly Dictionary<string, SafeFileHandle> directories =
        new Dictionary<string, SafeFileHandle>(StringComparer.OrdinalIgnoreCase);

    [StructLayout(LayoutKind.Sequential)]
    public struct FileInfo {
        public uint Attributes;
        public uint CreatedLow, CreatedHigh, AccessLow, AccessHigh, ModifiedLow, ModifiedHigh;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
        public uint ChangeHigh, ChangeLow;
        public long Length { get { return ((long)SizeHigh << 32) | SizeLow; } }
        public string Stamp {
            get { return String.Join(":", Volume, IndexHigh, IndexLow, Links, SizeHigh,
                SizeLow, CreatedHigh, CreatedLow, ModifiedHigh, ModifiedLow, ChangeHigh, ChangeLow); }
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    struct SecurityAttributes {
        public int Length;
        public IntPtr Descriptor;
        public int Inherit;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct Overlapped {
        public UIntPtr Internal, InternalHigh;
        public uint Offset, OffsetHigh;
        public IntPtr Event;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct NtUnicode {
        public ushort Length, MaximumLength;
        public IntPtr Buffer;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct NtObjectAttributes {
        public int Length;
        public IntPtr RootDirectory;
        public IntPtr ObjectName;
        public uint Attributes;
        public IntPtr SecurityDescriptor;
        public IntPtr SecurityQualityOfService;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct NtIoStatus {
        public IntPtr Status, Information;
    }

    [DllImport("ntdll.dll")]
    static extern int NtCreateFile(out SafeFileHandle file, uint access, ref NtObjectAttributes attributes,
        out NtIoStatus status, IntPtr allocation, uint fileAttributes, uint share, uint disposition,
        uint options, IntPtr ea, uint eaLength);
    [DllImport("ntdll.dll")]
    static extern int NtSetInformationFile(SafeFileHandle file, out NtIoStatus status, IntPtr info,
        int length, int informationClass);

    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern SafeFileHandle CreateFile(string path, uint access, uint share, IntPtr security,
        uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", EntryPoint="CreateFileW", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern SafeFileHandle CreateFileSecure(string path, uint access, uint share,
        ref SecurityAttributes security, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateDirectory(string path, ref SecurityAttributes security);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool MoveFileEx(string from, string to, uint flags);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool GetFileInformationByHandle(SafeFileHandle file, out FileInfo info);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool WriteFile(SafeFileHandle file, byte[] buffer, uint count, out uint written, IntPtr overlapped);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int kind, byte[] info, int size);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool SetFileInformationByHandle(SafeFileHandle file, int kind, byte[] info, int size);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool LockFileEx(SafeFileHandle file, uint flags, uint reserved, uint low, uint high, ref Overlapped offset);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern uint GetFinalPathNameByHandle(SafeFileHandle file, StringBuilder path, uint size, uint flags);
    [DllImport("advapi32.dll")]
    static extern uint GetSecurityInfo(SafeFileHandle file, uint type, uint flags,
        out IntPtr owner, out IntPtr group, out IntPtr dacl, out IntPtr sacl, out IntPtr descriptor);
    [DllImport("advapi32.dll")]
    static extern int GetSecurityDescriptorLength(IntPtr descriptor);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool GetSecurityDescriptorDacl(IntPtr descriptor, out bool present,
        out IntPtr dacl, out bool defaulted);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern uint SetSecurityInfo(SafeFileHandle handle, uint type, uint flags,
        IntPtr owner, IntPtr group, IntPtr dacl, IntPtr sacl);
    [DllImport("kernel32.dll")]
    static extern IntPtr LocalFree(IntPtr pointer);

    public static string FullPath(string path) {
        path = path.Replace('/', '\\');
        if (!(Regex.IsMatch(path, @"^[A-Za-z]:\\") || Regex.IsMatch(path, @"^\\\\[^\\]+\\[^\\]+")))
            throw new IOException("Use an absolute DOS or UNC file path.");
        if (path.StartsWith(@"\\?\") || path.StartsWith(@"\\.\"))
            throw new IOException("Win32 device-namespace paths are not permitted.");
        string full = Path.GetFullPath(path);
        string root = Path.GetPathRoot(full);
        foreach (string part in full.Substring(root.Length).Split('\\')) {
            if (part.Length == 0) continue;
            if (part.EndsWith(".") || part.EndsWith(" ") || part.IndexOf(':') >= 0 ||
                Regex.IsMatch(part, @"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(\.|$)",
                    RegexOptions.IgnoreCase | RegexOptions.CultureInvariant))
                throw new IOException("A Windows path component is unsafe.");
        }
        return full.Length == root.Length ? full : full.TrimEnd('\\');
    }

    static FileInfo WithChange(SafeFileHandle file, FileInfo info) {
        byte[] basic = new byte[40];
        if (GetFileInformationByHandleEx(file, 0, basic, basic.Length)) {
            info.ChangeLow = BitConverter.ToUInt32(basic, 24);
            info.ChangeHigh = BitConverter.ToUInt32(basic, 28);
        }
        return info;
    }

    public static FileInfo Identity(SafeFileHandle file, bool directory) {
        FileInfo info;
        if (!GetFileInformationByHandle(file, out info)) throw new Win32Exception();
        info = WithChange(file, info);
        if ((info.Attributes & 0x440) != 0 || ((info.Attributes & 0x10) != 0) != directory ||
            (!directory && info.Links != 1))
            throw new IOException("The path is a reparse point, device, hard link or incompatible file type.");
        return info;
    }

    static bool IsDigest(string value) {
        if (value.Length != 64) return false;
        foreach (char character in value)
            if (!((character >= '0' && character <= '9') || (character >= 'a' && character <= 'f')))
                return false;
        return true;
    }

    public static string DigestMarker(byte[] bytes, string marker) {
        byte[] prefix = Encoding.ASCII.GetBytes(marker + "\n");
        string found = null;
        for (int i = 0; i <= bytes.Length - prefix.Length; ++i) {
            if (bytes[i] != prefix[0]) continue;
            int j = 1;
            while (j < prefix.Length && bytes[i + j] == prefix[j]) ++j;
            if (j != prefix.Length) continue;
            int start = i + prefix.Length;
            int end = Array.IndexOf(bytes, (byte)10, start);
            if (end < 0 || end - start != 64) continue;
            string candidate = Encoding.ASCII.GetString(bytes, start, end - start);
            if (!IsDigest(candidate)) continue;
            if (found != null) throw new IOException("The binary has a duplicate bridge manifest digest.");
            found = candidate;
        }
        return found;
    }

    public static string Marker(byte[] bytes, string marker, bool required) {
        byte[] prefix = Encoding.ASCII.GetBytes(marker + "\n");
        int start = -1;
        for (int i = 0; i <= bytes.Length - prefix.Length; ++i) {
            if (bytes[i] != prefix[0]) continue;
            int j = 1;
            while (j < prefix.Length && bytes[i + j] == prefix[j]) ++j;
            if (j != prefix.Length) continue;
            if (start >= 0) throw new IOException("The binary has a duplicate identity marker.");
            start = i + prefix.Length;
        }
        if (start < 0 && !required) return null;
        int end = start < 0 ? -1 : Array.IndexOf(bytes, (byte)10, start);
        if (end < 0 || end - start > 16384) throw new IOException("The binary has an invalid identity marker.");
        return new UTF8Encoding(false, true).GetString(bytes, start, end - start);
    }

    static SafeFileHandle Open(string path, bool directory, uint access, uint share, bool optional) {
        SafeFileHandle handle = CreateFile(path, access, share, IntPtr.Zero, 3, Attributes, IntPtr.Zero);
        if (handle.IsInvalid) {
            int error = Marshal.GetLastWin32Error();
            handle.Dispose();
            if (optional && (error == 2 || error == 3)) return null;
            throw new Win32Exception(error, "Could not open " + path + ": " + new Win32Exception(error).Message);
        }
        try { Identity(handle, directory); return handle; }
        catch { handle.Dispose(); throw; }
    }

    static void CheckAcl(SafeFileHandle file, bool privateOnly) {
        IntPtr owner, group, dacl, sacl, descriptor;
        uint status = GetSecurityInfo(file, 1, 5, out owner, out group, out dacl, out sacl, out descriptor);
        if (status != 0) throw new Win32Exception((int)status);
        try {
            byte[] binary = new byte[GetSecurityDescriptorLength(descriptor)];
            Marshal.Copy(descriptor, binary, 0, binary.Length);
            var acl = new RawSecurityDescriptor(binary, 0);
            if (acl.DiscretionaryAcl == null ||
                !(User.Equals(acl.Owner) || (!privateOnly && (Admin.Equals(acl.Owner) || SystemUser.Equals(acl.Owner)))))
                throw new IOException("The path does not have the expected Windows owner and DACL.");
            foreach (GenericAce ace in acl.DiscretionaryAcl) {
                var rule = ace as CommonAce;
                if (rule == null || rule.IsCallback)
                    throw new IOException("The path has an unsupported access rule.");
                if (rule.AceQualifier == AceQualifier.AccessDenied) continue;
                if (rule.AceQualifier != AceQualifier.AccessAllowed)
                    throw new IOException("The path has an unsupported access rule.");
                var sid = rule.SecurityIdentifier;
                // Include generic write/all, permission and owner changes, delete,
                // delete-child, file/directory creation and file attribute writes.
                const int mutation = 0x500d0156;
                if (User.Equals(sid) || SystemUser.Equals(sid) ||
                    (!privateOnly && (Admin.Equals(sid) || OwnerRights.Equals(sid) ||
                    (rule.AccessMask & mutation) == 0)))
                    continue;
                throw new IOException("The path grants access to an unexpected Windows principal: " + sid.Value);
            }
        } finally { LocalFree(descriptor); }
    }

    // A source-layout scratch root may be created by the caller with an
    // owner-only Windows mode (SYSTEM/Administrators/OWNER RIGHTS). Tighten
    // that exact owner-owned form to the bridge's strict user/SYSTEM DACL.
    // Any broader principal (for example Users or Authenticated Users) is
    // rejected without touching the descriptor.
    static bool AdoptableRootAcl(SafeFileHandle file) {
        IntPtr owner, group, dacl, sacl, descriptor;
        uint status = GetSecurityInfo(file, 1, 5, out owner, out group, out dacl, out sacl, out descriptor);
        if (status != 0) throw new Win32Exception((int)status);
        try {
            byte[] binary = new byte[GetSecurityDescriptorLength(descriptor)];
            Marshal.Copy(descriptor, binary, 0, binary.Length);
            var acl = new RawSecurityDescriptor(binary, 0);
            if (acl.DiscretionaryAcl == null || !User.Equals(acl.Owner)) return false;
            foreach (GenericAce ace in acl.DiscretionaryAcl) {
                var rule = ace as CommonAce;
                if (rule == null || rule.IsCallback || rule.AceQualifier != AceQualifier.AccessAllowed)
                    return false;
                var sid = rule.SecurityIdentifier;
                if (!(User.Equals(sid) || SystemUser.Equals(sid) ||
                    Admin.Equals(sid) || OwnerRights.Equals(sid))) return false;
            }
            return true;
        } finally { LocalFree(descriptor); }
    }

    static void TightenRootAcl(SafeFileHandle file) {
        var acl = new DirectorySecurity();
        acl.SetAccessRuleProtection(true, false);
        foreach (SecurityIdentifier sid in new[] {User, SystemUser})
            acl.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl,
                InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit,
                PropagationFlags.None, AccessControlType.Allow));
        byte[] binary = acl.GetSecurityDescriptorBinaryForm();
        var binding = GCHandle.Alloc(binary, GCHandleType.Pinned);
        try {
            bool present, defaulted;
            IntPtr dacl;
            if (!GetSecurityDescriptorDacl(binding.AddrOfPinnedObject(), out present, out dacl, out defaulted) || !present)
                throw new IOException("The private directory DACL could not be read.");
            // DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
            uint status = SetSecurityInfo(file, 1, 0x80000004, IntPtr.Zero, IntPtr.Zero, dacl, IntPtr.Zero);
            if (status != 0) throw new Win32Exception((int)status);
        } finally { binding.Free(); }
    }

    static void NoStreams(SafeFileHandle handle) {
        // FileStreamInfo: the only permitted entry is the unnamed ::$DATA.
        byte[] record = new byte[4096];
        if (!GetFileInformationByHandleEx(handle, 7, record, record.Length)) throw new Win32Exception();
        if (BitConverter.ToInt32(record, 0) != 0 || BitConverter.ToInt32(record, 4) != 14 ||
            Encoding.Unicode.GetString(record, 24, 14) != "::$DATA")
            throw new IOException("Alternate data streams are not permitted.");
    }

    static bool NewPrivateDirectory(string path) {
        var acl = new DirectorySecurity();
        acl.SetOwner(User);
        acl.SetAccessRuleProtection(true, false);
        foreach (SecurityIdentifier sid in new[] {User, SystemUser})
            acl.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl,
                InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit,
                PropagationFlags.None, AccessControlType.Allow));
        var binding = GCHandle.Alloc(acl.GetSecurityDescriptorBinaryForm(), GCHandleType.Pinned);
        try {
            var security = new SecurityAttributes {
                Length = Marshal.SizeOf(typeof(SecurityAttributes)), Descriptor = binding.AddrOfPinnedObject()
            };
            if (CreateDirectory(path, ref security)) return true;
            int error = Marshal.GetLastWin32Error();
            if (error == 183 || error == 80) return false;
            throw new Win32Exception(error);
        } finally { binding.Free(); }
    }

    // Keep every path component open without write or delete sharing. A
    // subsequent absolute open cannot walk a replaced or retargeted ancestor.
    public SafeFileHandle Pin(string path, bool optional, bool create, bool exclusive) {
        path = FullPath(path);
        SafeFileHandle handle;
        if (directories.TryGetValue(path, out handle)) return handle;
        string parent = Path.GetDirectoryName(path);
        if (parent != null && Pin(parent, optional, create, false) == null) return null;
        if (create && parent != null && !NewPrivateDirectory(path) && exclusive)
            throw new IOException("The private directory name already exists.");
        handle = Open(path, true, ReadIdentity | ListDirectory, ShareRead, optional);
        if (handle != null) directories.Add(path, handle);
        return handle;
    }

    // The verified helper keeps a writer on instances and its private
    // subdirectories. Share writes only below the pinned private spool.
    // Deny deletion on every component and keep installation pins read-only.
    SafeFileHandle PinSpoolChild(string path, bool optional) {
        SafeFileHandle handle;
        if (directories.TryGetValue(path, out handle)) return handle;
        if (!directories.ContainsKey(Path.GetDirectoryName(path)))
            throw new IOException("Missing pinned spool parent.");
        handle = Open(path, true, ReadIdentity | ListDirectory, ShareRead | ShareWrite, optional);
        if (handle == null) return null;
        try { CheckAcl(handle, true); }
        catch { handle.Dispose(); throw; }
        directories.Add(path, handle);
        return handle;
    }

    public string EnsurePrivateDirectory(string path, string spool, bool exclusive) {
        path = FullPath(path);
        spool = FullPath(spool);
        if (!path.Equals(spool, StringComparison.OrdinalIgnoreCase)) {
            string ancestor = Path.GetDirectoryName(path);
            if (ancestor == null || !path.StartsWith(spool + "\\", StringComparison.OrdinalIgnoreCase))
                throw new IOException("The private directory escapes the spool.");
            EnsurePrivateDirectory(ancestor, spool, false);
            if (!NewPrivateDirectory(path) && exclusive)
                throw new IOException("The private directory name already exists.");
            PinSpoolChild(path, false);
            return path;
        }
        if (path.Equals(spool, StringComparison.OrdinalIgnoreCase)) {
            // Adopt a caller-created owner-only scratch root before the
            // read-only pin is opened. The dedicated handle requests WRITE_DAC
            // so the resulting descriptor remains exactly user+SYSTEM.
            using (var root = Open(path, true, ReadIdentity | ListDirectory | 0x40000,
                ShareRead | 0x2 | 0x4, true)) {
                if (root != null) {
                    try { CheckAcl(root, true); }
                    catch (IOException) {
                        if (!AdoptableRootAcl(root)) throw;
                        TightenRootAcl(root);
                        CheckAcl(root, true);
                    }
                }
            }
        }
        var handle = Pin(path, false, true, exclusive);
        if (handle == null) throw new IOException("The private directory could not be opened.");
        CheckAcl(handle, true);
        return path;
    }

    static string FinalPath(SafeFileHandle handle) {
        var buffer = new StringBuilder(32768);
        uint count = GetFinalPathNameByHandle(handle, buffer, (uint)buffer.Capacity, 0);
        if (count == 0 || count >= buffer.Capacity) throw new Win32Exception();
        string canonical = buffer.ToString();
        return canonical.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase) ?
            @"\\" + canonical.Substring(8) : canonical.Substring(4);
    }

    public string Directory(string path, bool privateOnly, bool optional) {
        var handle = Pin(path, optional, false, false);
        if (handle == null) return null;
        CheckAcl(handle, privateOnly);
        return FinalPath(handle);
    }

    // Validate a directory that a caller will mutate. It deliberately does not
    // retain a read-only chain pin: this process must still be able to rename
    // its own children. Long-lived protection is provided by handle-relative
    // operations or by the separate Directory/Pin guard used for reads.
    public string ValidateDirectory(string path, bool privateOnly, bool optional) {
        path = FullPath(path);
        var handle = Open(path, true, ReadIdentity | ListDirectory, ShareRead | 0x2 | 0x4, optional);
        if (handle == null) return null;
        try { CheckAcl(handle, privateOnly); return FinalPath(handle); }
        finally { handle.Dispose(); }
    }

    public FileStream ReadFile(string path, string basePath, int policy, bool optional) {
        path = FullPath(path);
        basePath = FullPath(basePath);
        for (string parent = Path.GetDirectoryName(path); parent != null; parent = Path.GetDirectoryName(parent)) {
            var directory = Pin(parent, optional, false, false);
            if (directory == null) return null;
            if (policy != 0) CheckAcl(directory, policy == 2);
            if (parent.Equals(basePath, StringComparison.OrdinalIgnoreCase)) {
                var handle = Open(path, false, Read, ShareRead, optional);
                if (handle == null) return null;
                try {
                    if (policy != 0) CheckAcl(handle, policy == 2);
                    NoStreams(handle);
                    return new FileStream(handle, FileAccess.Read, 65536, false);
                } catch { handle.Dispose(); throw; }
            }
        }
        throw new IOException("The file escapes its verified directory.");
    }

    public FileStream ReadFileTransient(string path, string basePath, int policy) {
        path = FullPath(path);
        basePath = FullPath(basePath);
        for (string parent = Path.GetDirectoryName(path); parent != null; parent = Path.GetDirectoryName(parent)) {
            if (policy != 0 && ValidateDirectory(parent, policy == 2, true) == null) return null;
            if (parent.Equals(basePath, StringComparison.OrdinalIgnoreCase)) {
                var handle = Open(path, false, Read, ShareRead, true);
                if (handle == null) return null;
                try {
                    if (policy != 0) CheckAcl(handle, policy == 2);
                    NoStreams(handle);
                    return new FileStream(handle, FileAccess.Read, 65536, false);
                } catch { handle.Dispose(); throw; }
            }
        }
        throw new IOException("The file escapes its verified directory.");
    }

    public FileStream PrivateOutput(string path, bool create) {
        path = FullPath(path);
        ValidateDirectory(Path.GetDirectoryName(path), true, false);
        SafeFileHandle handle;
        if (create) {
            // A new private file carries its own protected descriptor. It never
            // relies on parent inheritance or the current token's default ACL.
            var acl = new FileSecurity();
            acl.SetOwner(User);
            acl.SetAccessRuleProtection(true, false);
            foreach (SecurityIdentifier sid in new[] {User, SystemUser})
                acl.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl,
                    AccessControlType.Allow));
            var bytes = acl.GetSecurityDescriptorBinaryForm();
            var binding = GCHandle.Alloc(bytes, GCHandleType.Pinned);
            try {
                var security = new SecurityAttributes {
                    Length = Marshal.SizeOf(typeof(SecurityAttributes)), Descriptor = binding.AddrOfPinnedObject()
                };
                handle = CreateFileSecure(path, Read | WriteAccess, 0, ref security,
                    1u, Attributes, IntPtr.Zero);
            } finally { binding.Free(); }
        } else {
            handle = CreateFile(path, Read | WriteAccess, 0, IntPtr.Zero, 3u, Attributes, IntPtr.Zero);
        }
        if (handle.IsInvalid) { int error = Marshal.GetLastWin32Error(); handle.Dispose(); throw new Win32Exception(error); }
        try {
            Identity(handle, false);
            CheckAcl(handle, true);
            NoStreams(handle);
            return new FileStream(handle, FileAccess.ReadWrite, 65536, false);
        } catch { handle.Dispose(); throw; }
    }

    public SafeFileHandle ExclusiveLock(string directory, string name) {
        directory = FullPath(directory);
        ValidateDirectory(directory, true, false);
        string path = Path.Combine(directory, name);
        SafeFileHandle handle = CreateFile(path, Read | 0x40010000, 0, IntPtr.Zero, 4, Attributes, IntPtr.Zero);
        if (handle.IsInvalid) { int error = Marshal.GetLastWin32Error(); handle.Dispose(); throw new Win32Exception(error); }
        try {
            if (Identity(handle, false).Length != 0) throw new IOException("The worker lock is contested.");
            CheckAcl(handle, true);
            NoStreams(handle);
            var offset = new Overlapped();
            if (!LockFileEx(handle, 3, 0, 1, 0, ref offset)) throw new Win32Exception();
            return handle;
        } catch { handle.Dispose(); throw; }
    }

    public SafeFileHandle ForDeletion(string path, bool optional) {
        path = FullPath(path);
        ValidateDirectory(Path.GetDirectoryName(path), true, false);
        var handle = Open(path, false, Read | 0x10000, 0, optional);
        if (handle == null) return null;
        try {
            CheckAcl(handle, true);
            NoStreams(handle);
            return handle;
        } catch { handle.Dispose(); throw; }
    }

    public static void Delete(SafeFileHandle file) {
        if (!SetFileInformationByHandle(file, 4, new byte[]{1}, 1)) throw new Win32Exception();
    }

    public void DeleteDirectory(string path) {
        path = FullPath(path);
        SafeFileHandle pinned = Pin(path, false, false, false);
        CheckAcl(pinned, true);
        var before = Identity(pinned, true);
        pinned.Dispose();
        directories.Remove(path);
        using (var handle = Open(path, true, ReadIdentity | 0x10000, 0, false)) {
            var after = Identity(handle, true);
            if (before.Volume != after.Volume || before.IndexHigh != after.IndexHigh || before.IndexLow != after.IndexLow)
                throw new IOException("The directory changed during cleanup.");
            CheckAcl(handle, true);
            Delete(handle);
        }
    }

    static SafeFileHandle OpenEntry(string path, bool optional) {
        SafeFileHandle handle = CreateFile(path, ReadIdentity | ListDirectory, ShareRead, IntPtr.Zero,
            3, Attributes, IntPtr.Zero);
        if (handle.IsInvalid) {
            int error = Marshal.GetLastWin32Error();
            handle.Dispose();
            if (optional && (error == 2 || error == 3)) return null;
            throw new Win32Exception(error);
        }
        try {
            FileInfo info;
            if (!GetFileInformationByHandle(handle, out info)) throw new Win32Exception();
            if ((info.Attributes & 0x440) != 0) throw new IOException("Reparse point");
            return handle;
        } catch { handle.Dispose(); throw; }
    }

    static string Hex(string value) {
        return BitConverter.ToString(Encoding.UTF8.GetBytes(value)).Replace("-", "").ToLowerInvariant();
    }

    // Handle-checked inventory and bounded read used by the Lua journal cache.
    // Identity includes volume, file ID, link count, size and timestamps so a
    // same-size replacement cannot reuse a cached journal identity.
    public string Metadata(string root, string relative, string operation, int limit, string expected) {
        root = FullPath(root);
        string path = FullPath(Path.Combine(root, relative.Replace('/', '\\')));
        if (!path.StartsWith(root + "\\", StringComparison.OrdinalIgnoreCase))
            throw new IOException("The metadata path escapes the private spool.");
        CheckAcl(Pin(root, false, false, false), true);
        string current = root;
        string[] parts = relative.Split('/');
        for (int index = 0; index < parts.Length - 1; ++index) {
            current = Path.Combine(current, parts[index]);
            if (PinSpoolChild(current, true) == null) return "absent";
        }
        if (operation == "inventory") {
            var directory = PinSpoolChild(path, true);
            if (directory == null) return "absent";
            CheckAcl(directory, true);
            var before = Identity(directory, true);
            var lines = new StringBuilder("readable\n");
            int count = 0;
            foreach (string child in System.IO.Directory.EnumerateFileSystemEntries(path)) {
                if (++count > limit) throw new IOException("Too many entries");
                string name = Path.GetFileName(child);
                SafeFileHandle entry = null;
                try {
                    entry = OpenEntry(child, false);
                    var info = IdentityAny(entry);
                    bool directoryEntry = (info.Attributes & 0x10) != 0;
                    if (directoryEntry || info.Links != 1)
                        lines.Append(Hex(name) + " unsafe 0 0\n");
                    else {
                        CheckAcl(entry, true);
                        NoStreams(entry);
                        lines.Append(Hex(name) + " file " + info.Length + " " + info.Stamp + "\n");
                    }
                } catch {
                    lines.Append(Hex(name) + " unsafe 0 0\n");
                } finally { if (entry != null) entry.Dispose(); }
            }
            if (Identity(directory, true).Stamp != before.Stamp) throw new IOException("Directory changed");
            return lines.ToString();
        }
        if (operation != "read") throw new IOException("Unsupported metadata operation.");
        var stream = ReadFile(path, root, 2, true);
        if (stream == null) return "absent";
        try {
            var before = Identity(stream.SafeFileHandle, false);
            if (before.Length > limit) throw new IOException("Metadata record is too large.");
            if (!String.IsNullOrEmpty(expected) && before.Stamp != expected)
                throw new IOException("Metadata identity changed.");
            byte[] bytes = new byte[(int)before.Length];
            int offset = 0;
            while (offset < bytes.Length) {
                int read = stream.Read(bytes, offset, bytes.Length - offset);
                if (read <= 0) throw new IOException("Short metadata read.");
                offset += read;
            }
            if (stream.ReadByte() != -1 || Identity(stream.SafeFileHandle, false).Stamp != before.Stamp)
                throw new IOException("Metadata changed during read.");
            return "readable\n" + BitConverter.ToString(bytes).Replace("-", "").ToLowerInvariant();
        } finally { stream.Dispose(); }
    }

    // Create a private file relative to a checked directory handle and publish
    // it with a handle-relative rename. No absolute child path is reopened, so
    // an ancestor rename cannot redirect publication and a read-only chain pin
    // held by this process does not block the rename.
    public void Publish(string directory, string part, string name, byte[] content, bool replace) {
        directory = FullPath(directory);
        var parent = Open(directory, true, ReadIdentity | ListDirectory | 0x2 | 0x40, 0x7, false);
        try {
            CheckAcl(parent, true);
            IntPtr nameBuffer = Marshal.StringToHGlobalUni(part);
            IntPtr objectName = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(NtUnicode)));
            SafeFileHandle file = null;
            try {
                var unicode = new NtUnicode {
                    Length = (ushort)(part.Length * 2), MaximumLength = (ushort)(part.Length * 2 + 2),
                    Buffer = nameBuffer
                };
                Marshal.StructureToPtr(unicode, objectName, false);
                var security = new FileSecurity();
                security.SetOwner(User);
                security.SetAccessRuleProtection(true, false);
                foreach (SecurityIdentifier sid in new[] {User, SystemUser})
                    security.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl,
                        AccessControlType.Allow));
                byte[] descriptor = security.GetSecurityDescriptorBinaryForm();
                var binding = GCHandle.Alloc(descriptor, GCHandleType.Pinned);
                try {
                    var attributes = new NtObjectAttributes {
                        Length = Marshal.SizeOf(typeof(NtObjectAttributes)),
                        RootDirectory = parent.DangerousGetHandle(), ObjectName = objectName,
                        Attributes = 0x40, SecurityDescriptor = binding.AddrOfPinnedObject()
                    };
                    NtIoStatus status;
                    int result = NtCreateFile(out file, 0x0013019F, ref attributes, out status,
                        IntPtr.Zero, 0x80, 0, 2, 0x60, IntPtr.Zero, 0);
                    if (result < 0) throw new IOException(
                        "Could not create the private publication file (" + result.ToString("X8") + ").");
                } finally { binding.Free(); }
            } finally {
                Marshal.FreeHGlobal(objectName);
                Marshal.FreeHGlobal(nameBuffer);
            }
            try {
                uint count;
                if (!WriteFile(file, content, (uint)content.Length, out count, IntPtr.Zero) ||
                    count != (uint)content.Length)
                    throw new IOException("Could not write the private publication file.");
                CheckAcl(file, true);
                NoStreams(file);
                byte[] encoded = Encoding.Unicode.GetBytes(name);
                int size = 24 + encoded.Length;
                IntPtr info = Marshal.AllocHGlobal(size);
                try {
                    for (int index = 0; index < size; ++index) Marshal.WriteByte(info, index, 0);
                    Marshal.WriteByte(info, 0, (byte)(replace ? 1 : 0));
                    Marshal.WriteIntPtr(info, 8, parent.DangerousGetHandle());
                    Marshal.WriteInt32(info, 16, encoded.Length);
                    Marshal.Copy(encoded, 0, new IntPtr(info.ToInt64() + 20), encoded.Length);
                    NtIoStatus status;
                    int result = NtSetInformationFile(file, out status, info, size, 10);
                    if (result < 0) throw new IOException(
                        "Could not publish the private file (" + result.ToString("X8") + ").");
                } finally { Marshal.FreeHGlobal(info); }
            } finally { file.Dispose(); }
        } finally { parent.Dispose(); }
    }

    static FileInfo IdentityAny(SafeFileHandle file) {
        FileInfo info;
        if (!GetFileInformationByHandle(file, out info)) throw new Win32Exception();
        info = WithChange(file, info);
        if ((info.Attributes & 0x440) != 0) throw new IOException("Reparse point");
        return info;
    }

    public void Dispose() {
        foreach (SafeFileHandle handle in directories.Values) handle.Dispose();
        directories.Clear();
    }
}
'@
]==]

return windows
